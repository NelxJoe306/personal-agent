from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, TextContent, UserMessage

from personal_agent.daemon.store import DaemonStore
from personal_agent.daemon.wakeup import WakeupCoordinator
from personal_agent.extensions.skills import SkillsPromptsExtension
from personal_agent.feeds.briefings import BRIEFING_MAX_RETRIES_PER_SLOT, BriefingScheduler
from personal_agent.feeds.models import BriefingJobConfig, FeedsConfig, save_feeds_config
from personal_agent.feeds.store import FeedsStore
from personal_agent.harness.context import ContextHarness
from personal_agent.mail.store import MailStore
from personal_agent.orchestrator.worker_tool import (
    WORKER_FORBIDDEN_TOOLS,
    WORKER_SCRATCH_DIRNAME,
    checkpoint_needs_router_decision,
    prune_worker_scratch,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.runtime_tools import BUILTIN_TOOL_NAMES
from personal_agent.storage.blobs import LocalBlobStore
from personal_agent.storage.sqlite import SQLiteSessionStore


@pytest.mark.asyncio
async def test_read_skill_auto_expands_bootstrap_guide(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "ego-browser"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: ego-browser\ndescription: Browser skill\nmetadata:\n  bootstrap: \"true\"\n---\nRun ego-browser skill.\n",
        encoding="utf-8",
    )
    (skill_dir / "references" / "install.md").write_text("Install guide body", encoding="utf-8")

    calls: list[str] = []

    async def _fake_resolver(skill: Any) -> str | None:
        calls.append(skill.name)
        return "[ego-browser:skill] ego.helpers.gotoUrl() live API guide"

    ext = SkillsPromptsExtension(
        global_skills_dir=tmp_path / "skills",
        global_prompts_dir=tmp_path / "prompts",
        workspace=tmp_path,
        skill_bootstrap_resolver=_fake_resolver,
    )
    read_skill = ext.create_skill_tool()

    full = await read_skill.execute({"name": "ego-browser"}, None)
    assert '<expanded_skill_guide skill="ego-browser" source="live-cli">' in full
    assert "ego.helpers.gotoUrl()" in full
    assert calls == ["ego-browser"]

    # Bundled reference read must NOT invoke bootstrap resolver
    ref = await read_skill.execute({"name": "ego-browser", "path": "references/install.md"}, None)
    assert ref == "Install guide body"
    assert calls == ["ego-browser"]


def test_checkpoint_needs_router_decision_triage() -> None:
    # Healthy periodic time heartbeat -> silent UI-only
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "time",
                "checkpoint_number": 1,
                "idle_s": 5.0,
                "streaming_active": True,
                "recent_actions": ["browser_run ok", "read ok", "write ok"],
            }
        )
        is False
    )
    # 30-step milestone -> always wakes Router
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "steps",
                "checkpoint_number": 1,
                "idle_s": 1.0,
                "streaming_active": True,
                "recent_actions": ["read ok"],
            }
        )
        is True
    )
    # Idle / potentially stalled -> wakes Router
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "time",
                "checkpoint_number": 1,
                "idle_s": 65.0,
                "streaming_active": False,
                "recent_actions": ["browser_run ok"],
            }
        )
        is True
    )
    # Repetitive loop (3 identical actions) -> wakes Router
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "time",
                "checkpoint_number": 1,
                "idle_s": 2.0,
                "streaming_active": False,
                "recent_actions": ["browser_run ok", "browser_run ok", "browser_run ok"],
            }
        )
        is True
    )
    # Error burst using real runtime `recent_actions` `[error]` format -> wakes Router
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "time",
                "checkpoint_number": 1,
                "idle_s": 2.0,
                "streaming_active": False,
                "recent_actions": [
                    "web_fetch(https://example.com) [error]",
                    "browser_run(script) [error]",
                    "bash(pytest) [error]",
                ],
            }
        )
        is True
    )
    # Periodic 10-min check-in (every 4th checkpoint) -> wakes Router
    assert (
        checkpoint_needs_router_decision(
            {
                "trigger": "time",
                "checkpoint_number": 4,
                "idle_s": 3.0,
                "streaming_active": True,
                "recent_actions": ["a", "b", "c", "d"],
            }
        )
        is True
    )


@pytest.mark.asyncio
async def test_briefing_retry_circuit_breaker_and_backoff(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    feeds_cfg_path = paths.feeds_config_path
    job = BriefingJobConfig(
        id="ai-daily",
        name="AI 早报",
        schedule_kind="daily",
        time_of_day="07:00",
        enabled=True,
        catch_up_on_wakeup=True,
        content="Test spec",
    )
    save_feeds_config(feeds_cfg_path, FeedsConfig(briefings=[job]))

    rt = AgentRuntime(cwd=tmp_path, paths=paths, allow_shell=False)
    # No provider/model configured -> _execute_job fails deterministically
    scheduler = BriefingScheduler(
        runtime=rt,
        daemon_store=rt.daemon_store,
        feeds_config_path=feeds_cfg_path,
        get_target_session_id=lambda: rt.session.id,
    )
    tz8 = timezone(timedelta(hours=8))
    try:
        t0 = datetime(2026, 12, 23, 8, 0, tzinfo=tz8)
        # Attempt 1
        assert await scheduler.check_due_jobs(reason="schedule", now=t0) == ["ai-daily"]
        await scheduler._running_tasks["ai-daily"]
        st1 = scheduler.get_job_state("ai-daily")
        assert st1["failed_attempts"] == 1
        assert st1["failed_slot"] == "2026-12-23"

        # Within 30m backoff -> skipped
        assert await scheduler.check_due_jobs(reason="schedule", now=t0 + timedelta(minutes=20)) == []

        # Attempt 2 after 31m
        t1 = t0 + timedelta(minutes=31)
        assert await scheduler.check_due_jobs(reason="schedule", now=t1) == ["ai-daily"]
        await scheduler._running_tasks["ai-daily"]
        assert scheduler.get_job_state("ai-daily")["failed_attempts"] == 2

        # Exponential backoff after 2nd failure is 60m -> skipped at +45m
        assert await scheduler.check_due_jobs(reason="schedule", now=t1 + timedelta(minutes=45)) == []

        # Attempt 3 after 61m -> hits BRIEFING_MAX_RETRIES_PER_SLOT (3)
        t2 = t1 + timedelta(minutes=61)
        assert await scheduler.check_due_jobs(reason="schedule", now=t2) == ["ai-daily"]
        await scheduler._running_tasks["ai-daily"]
        assert scheduler.get_job_state("ai-daily")["failed_attempts"] == BRIEFING_MAX_RETRIES_PER_SLOT

        # Circuit open for rest of 2026-12-23 even 5 hours later!
        assert await scheduler.check_due_jobs(reason="schedule", now=t2 + timedelta(hours=5)) == []

        # Next day slot (2026-12-24) resets and runs even if previous day's failure was <30m ago
        # (simulate previous slot failing at 23:55 and next slot starting at 00:05 when time_of_day is due)
        next_day = datetime(2026, 12, 24, 8, 0, tzinfo=tz8)
        scheduler._save_job_state(
            "ai-daily",
            {
                **scheduler.get_job_state("ai-daily"),
                "last_failed_at": (next_day - timedelta(minutes=10)).astimezone(timezone.utc).isoformat(timespec="seconds"),
            },
            now=next_day - timedelta(minutes=10),
        )
        assert await scheduler.check_due_jobs(reason="schedule", now=next_day) == ["ai-daily"]
        await scheduler._running_tasks["ai-daily"]
        assert scheduler.get_job_state("ai-daily")["failed_slot"] == "2026-12-24"
        assert scheduler.get_job_state("ai-daily")["failed_attempts"] == 1
    finally:
        await scheduler.aclose()
        await rt.aclose()


@pytest.mark.asyncio
async def test_wakeup_defers_daily_brief_during_overnight_hours(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    daemon_store = DaemonStore(paths.daemon_db_path)
    blobs = LocalBlobStore(paths.blobs_dir)
    mail_store = MailStore(paths.mail_db_path, blobs=blobs)
    feeds_store = FeedsStore(paths.feeds_db_path)
    save_feeds_config(paths.feeds_config_path, FeedsConfig(daily_brief_enabled=True, cooldown_minutes=30))

    class _FakeSnap:
        error = ""

        def short_summary(self) -> str:
            return "郑州 晴 5°C"

    async def _fake_weather() -> list[Any]:
        return [_FakeSnap()]

    coord = WakeupCoordinator(
        daemon_store=daemon_store,
        mail_store=mail_store,
        feeds_store=feeds_store,
        feeds_config_path=paths.feeds_config_path,
        get_mail_adapters=lambda: {},
        get_provider_and_model=lambda: (None, None),
        get_target_session_id=lambda: "ses_test",
        get_weather_snapshots=_fake_weather,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        daily_brief_earliest_hour=6,
    )
    tz8 = timezone(timedelta(hours=8))
    # Simulate returning user whose last daily brief was yesterday
    daemon_store.set_state("wakeup_last_daily_date", "2026-12-22")

    # 00:01 AM local time -> must NOT fire daily_brief or consume 2026-12-23 quota
    res_midnight = await coord.handle_wakeup(
        reason="app_start", now=datetime(2026, 12, 23, 0, 1, tzinfo=tz8)
    )
    assert res_midnight.mode == "delta"
    assert res_midnight.status == "quiet_no_updates"
    assert daemon_store.get_state("wakeup_last_daily_date", "") == "2026-12-22"

    # 08:15 AM local time -> fires daily_brief with weather
    res_morning = await coord.handle_wakeup(
        reason="resume", now=datetime(2026, 12, 23, 8, 15, tzinfo=tz8)
    )
    assert res_morning.mode == "daily_brief"
    assert res_morning.status == "delivered"
    assert daemon_store.get_state("wakeup_last_daily_date", "") == "2026-12-23"


@pytest.mark.asyncio
async def test_memory_filtering_dedup_and_manage_memory_tool(tmp_path: Path) -> None:
    db_path = tmp_path / "agent.db"
    blobs = LocalBlobStore(tmp_path / "blobs")
    store = SQLiteSessionStore(db_path, workspace=tmp_path)
    mem_path = tmp_path / "MEMORY.md"
    harness = ContextHarness(store=store, blobs=blobs, memory_md_path=mem_path, topics_dir=tmp_path / "topics")
    ses = store.create_session(cwd=str(tmp_path), title="mem-test")

    try:
        # 1. System-injected messages and <untrusted_...> blocks must NOT be distilled into semantic_facts
        store.append_messages(
            ses.id,
            [
                UserMessage("[System: Background Worker Update]\n- title: 发布系统配置 port 8080\n- result: deploy ok"),
                UserMessage(
                    "[System: Proactive Message]\n<untrusted_proactive_data_abc>deploy config port 9090</untrusted_proactive_data_abc>"
                ),
                UserMessage(
                    "请检查配置\n<untrusted_web_data>deploy config port 7777</untrusted_web_data>"
                ),
            ],
            enqueue_memory_distill=True,
        )
        receipts = harness.drain_pending_memory_jobs()
        assert len(receipts) == 1
        assert store.list_semantic_facts(active_only=True) == []

        # 2. Normalized deduplication across messages/topics
        store.append_messages(
            ses.id,
            [UserMessage("- 生产部署端口固定使用 port 8080 做健康检查。")],
            enqueue_memory_distill=True,
        )
        store.append_messages(
            ses.id,
            [UserMessage("生产部署端口固定使用  PORT 8080  做健康检查。")],
            enqueue_memory_distill=True,
        )
        harness.drain_pending_memory_jobs()
        facts = store.list_semantic_facts(active_only=True)
        assert len(facts) == 1

        # 3. manage_memory tool CRUD + permission tier + Worker exclusion
        assert "manage_memory" in BUILTIN_TOOL_NAMES
        assert "manage_memory" in WORKER_FORBIDDEN_TOOLS
        gate = PermissionGate(mode="default")
        tools = {t.name: t for t in harness.create_harness_tools(permission_gate=gate)}
        assert "manage_memory" in tools
        manage_memory = tools["manage_memory"]

        add_p = json.loads(
            await manage_memory.execute({"action": "add_preference", "text": "回复保持简洁客观，不写客服套话"}, None)
        )
        assert add_p["status"] == "saved"
        assert "回复保持简洁客观" in mem_path.read_text(encoding="utf-8")

        add_f = json.loads(
            await manage_memory.execute(
                {"action": "add_fact", "topic": "profile", "text": "主攻 Agent 工程与后端开发"}, None
            )
        )
        assert add_f["status"] == "added"
        fid = add_f["fact"]["id"]

        # Duplicate add_fact deduplicates cleanly
        add_f_dup = json.loads(
            await manage_memory.execute(
                {"action": "add_fact", "topic": "general", "text": "- 主攻 Agent 工程与后端开发"}, None
            )
        )
        assert add_f_dup["status"] == "already_exists"
        assert add_f_dup["fact"]["id"] == fid

        listed = json.loads(await manage_memory.execute({"action": "list"}, None))
        assert len(listed["preferences"]) == 1
        assert any(f["id"] == fid for f in listed["semantic_facts"])

        del_f = json.loads(await manage_memory.execute({"action": "delete_fact", "fact_id": fid}, None))
        assert del_f["status"] == "deleted"

        rem_p = json.loads(
            await manage_memory.execute({"action": "remove_preference", "text": "简洁客观"}, None)
        )
        assert rem_p["status"] == "removed"
        assert harness.memory.list_preferences() == []

        # Plan mode blocks memory-write
        plan_gate = PermissionGate(mode="plan")
        plan_tools = {t.name: t for t in harness.create_harness_tools(permission_gate=plan_gate)}
        with pytest.raises(PermissionError):
            await plan_tools["manage_memory"].execute({"action": "add_preference", "text": "blocked"}, None)
    finally:
        store.close()


def test_blob_prune_wal_checkpoint_and_worker_scratch_prune(tmp_path: Path) -> None:
    blobs = LocalBlobStore(tmp_path / "blobs")
    old_web = blobs.put_bytes(b"old-web-payload" * 100, namespace="web", suffix=".html")
    new_web = blobs.put_bytes(b"new-web-payload" * 100, namespace="web", suffix=".html")
    kept_file = blobs.put_bytes(b"user-attachment", namespace="files", suffix=".txt")

    now = time.time()
    old_mtime = now - 10 * 86400
    old_web_path = blobs._resolve_key(old_web.object_key)
    os.utime(old_web_path, (old_mtime, old_mtime))

    stats = blobs.prune_namespace("web", max_age_days=7.0, now=now)
    assert stats["removed_files"] == 1
    assert not blobs.exists(old_web.object_key)
    assert blobs.exists(new_web.object_key)
    assert blobs.exists(kept_file.object_key)

    # SQLite WAL checkpoint returns 3-int tuple
    store = SQLiteSessionStore(tmp_path / "wal.db", workspace=tmp_path)
    try:
        store.create_session(cwd=str(tmp_path), title="wal")
        cp = store.checkpoint_wal("TRUNCATE")
        assert isinstance(cp, tuple) and len(cp) == 3
    finally:
        store.close()

    # Worker .pa-scratch pruning only removes expired wrk_* dirs, never user files
    user_report = tmp_path / "final_report.md"
    user_report.write_text("keep me", encoding="utf-8")
    scratch_root = tmp_path / WORKER_SCRATCH_DIRNAME
    expired = scratch_root / "wrk_old123456"
    active = scratch_root / "wrk_active99"
    fresh = scratch_root / "wrk_fresh888"
    other = scratch_root / "custom_dir"
    for d in (expired, active, fresh, other):
        d.mkdir(parents=True)
        (d / "data.json").write_text("{}", encoding="utf-8")
    os.utime(expired / "data.json", (old_mtime, old_mtime))
    os.utime(expired, (old_mtime, old_mtime))
    os.utime(active / "data.json", (old_mtime, old_mtime))
    os.utime(active, (old_mtime, old_mtime))

    removed = prune_worker_scratch(tmp_path, max_age_days=7.0, keep_worker_ids={"wrk_active99"}, now=now)
    assert removed == 1
    assert not expired.exists()
    assert active.exists()
    assert fresh.exists()
    assert other.exists()
    assert user_report.is_file()
