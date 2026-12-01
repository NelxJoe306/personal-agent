from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

import pytest
from pi_python import AssistantMessage, ScriptedProvider, TextContent, ToolCall, UserMessage

from personal_agent import config as config_module
from personal_agent.config import AppConfig, ModelProfile, load_config, save_config, update_config
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules
from personal_agent.runtime import AgentRuntime


@pytest.mark.asyncio
async def test_config_identity_and_resume_preserve_concurrent_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    save_config(AppConfig(active_profile="first", profiles={"first": ModelProfile(model="first-model")}), paths)
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([]))
    original = config_module._save_config
    writer_ready = Event()
    writer_done = Event()
    failures: list[Exception] = []

    def writer() -> None:
        def add(config: AppConfig) -> bool:
            config.upsert_profile("second", ModelProfile(model="second-model"), activate=True)
            return True

        try:
            writer_ready.set()
            update_config(paths, add)
        except Exception as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    worker = Thread(target=writer)

    def save_while_writer_waits(config: AppConfig, resolved: AgentPaths) -> None:
        if config.active_profile == "first" and not writer_ready.is_set():
            with closing(sqlite3.connect(paths.home / ".config.lock", timeout=0.0)) as competing:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    competing.execute("BEGIN IMMEDIATE")
            worker.start()
            assert writer_ready.wait(3)
            assert not writer_done.is_set()
        original(config, resolved)

    monkeypatch.setattr(config_module, "_save_config", save_while_writer_waits)
    try:
        runtime._apply_resolved_model("resolved-first")
        worker.join(timeout=5)
        assert writer_done.is_set()
        assert not failures
        fresh = load_config(paths)
        assert fresh.active_profile == "second"
        assert fresh.profiles["first"].resolved_model == "resolved-first"

        session = runtime.store.create_session(
            tmp_path, profile_name="first", provider="magpie", model="first-model"
        )
        await runtime.resume_session(session.id)
        assert set(load_config(paths).profiles) == {"first", "second"}

        latest = load_config(paths)
        latest.upsert_profile("first", ModelProfile(model="replacement"), activate=True)
        save_config(latest, paths)
        runtime._apply_resolved_model("stale-first")
        assert load_config(paths).profiles["first"].resolved_model == ""
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_abort_during_extension_setup_never_sends_or_saves_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("reply")]))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_setup(_):
        entered.set()
        await release.wait()

    monkeypatch.setattr(runtime.extensions, "setup_all", slow_setup)
    try:
        prompt = asyncio.create_task(runtime.prompt("Cancel this fixture"))
        await asyncio.wait_for(entered.wait(), timeout=3)
        runtime.abort()
        with pytest.raises(RuntimeError, match="中止"):
            await asyncio.wait_for(prompt, timeout=3)
        assert runtime.store.get_session(runtime.session.id) is None
        release.set()
        assert (await runtime.prompt("Send the next fixture")).status == "completed"
        assert runtime.session.message_count == 2
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_actual_plan_audit_redacts_nested_sensitive_fields(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    provider = ScriptedProvider([
        AssistantMessage(content=[ToolCall("plan", "update_plan", {"items": [{
            "title": "Review fixture",
            "metadata": {"apiKey": "fixture-key-value", "access_token": "fixture-token-value"},
        }]})]),
        AssistantMessage(content=[TextContent("Done")]),
    ])
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider)
    try:
        assert (await runtime.prompt("Make a checklist")).status == "completed"
        row = next(row for row in runtime.store.list_tool_audit() if row.tool_name == "update_plan")
        assert "Review fixture" in row.args_preview
        assert row.args_preview.count("[REDACTED]") == 2
        assert "fixture-key-value" not in row.args_preview
        assert "fixture-token-value" not in row.args_preview
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_queued_approval_uses_live_grant_and_explicit_ask_cannot_cache() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def approve(request):
        requests.append(request)
        started.set()
        await release.wait()
        return "allow_session"

    gate = PermissionGate(mode="strict", approval_handler=approve)
    first = asyncio.create_task(gate.authorize("write", "workspace-write", {"path": "fixture.txt"}))
    await asyncio.wait_for(started.wait(), timeout=3)
    second = asyncio.create_task(gate.authorize("write", "workspace-write", {"path": "fixture.txt"}))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=3)
    assert len(requests) == 1

    gate.rules = PermissionRules(ask=("write",))
    await gate.authorize("write", "workspace-write", {"path": "fixture.txt"})
    assert len(requests) == 2
    assert requests[1].session_key == ""


@pytest.mark.asyncio
async def test_prompt_memory_job_survives_exit_before_worker_scheduling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("Reply")]))
    monkeypatch.setattr(runtime, "_schedule_background_distill", lambda: None)
    try:
        result = await runtime.prompt("The staging gateway listens on port 19876.")
        assert result.status == "completed"
        assert runtime.session.message_count == 2
        assert len(runtime.store.list_pending_memory_jobs()) == 1
    finally:
        await runtime.aclose()

    restarted = AgentRuntime(cwd=tmp_path, paths=paths)
    try:
        await restarted.ensure_extensions_setup()
        await restarted.wait_background_distill()
        assert restarted.store.list_pending_memory_jobs() == []
        assert any("19876" in fact.fact_text for fact in restarted.list_semantic_facts())
    finally:
        await restarted.aclose()


@pytest.mark.asyncio
async def test_retry_batch_does_not_starve_already_attempted_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = AgentRuntime(cwd=tmp_path, paths=AgentPaths(home=tmp_path / "state"))
    try:
        session = runtime.store.create_session(tmp_path)
        bad_ids = set()
        for i in range(33):
            record = runtime.store.append_messages(session.id, [UserMessage(f"Gateway listens on port {18000+i}.")])[0]
            job = runtime.store.enqueue_memory_job(session.id, [record.id])
            runtime.store.record_memory_job_failure(job.id, "previous failure")
            if i < 32:
                bad_ids.add(job.id)
        with runtime.store._connect() as conn:
            conn.execute("UPDATE memory_jobs SET created_at = ? WHERE id != ?", ("2026-01-01T00:00:00Z", job.id))

        original = runtime.harness.distill_job

        def distill(candidate):
            if candidate.id in bad_ids:
                raise OSError("fixture failure")
            return original(candidate)

        monkeypatch.setattr(runtime.harness, "distill_job", distill)
        await asyncio.wait_for(runtime._run_background_distill(), timeout=20)
        assert runtime.store.get_memory_job(job.id).status == "done"
        assert runtime.store.list_pending_memory_jobs() == []
    finally:
        await runtime.aclose()
