from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider

from personal_agent.bots import BotStore, default_bots
from personal_agent.orchestrator import AcceptanceCheck, AcceptanceCriteria, TaskSpec, TaskStatus
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.server import ServerConfig, create_server_app
from personal_agent.storage import SQLiteSessionStore


def test_default_bots_seeds_single_piro_bot_and_preserves_legacy_bots_json(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    seeded = default_bots()
    assert len(seeded) == 1
    assert seeded[0].id == "bot_chief"
    assert seeded[0].name == "Piro-bot"
    assert seeded[0].pinned is True
    assert seeded[0].receives_push is True

    # Existing users with legacy multi-bot bots.json retain all legacy bot sessions cleanly (zero data loss)
    store = SQLiteSessionStore(agent_paths.database_path, workspace=tmp_path)
    ses_chief = store.create_session(tmp_path, title="Piro-bot", session_id="ses_chief_keep")
    ses_coder = store.create_session(tmp_path, title="编码助手", session_id="ses_coder_keep")
    store.append_messages(ses_coder.id, [AssistantMessage.text("legacy coder reply")])
    agent_paths.bots_config_path.parent.mkdir(parents=True, exist_ok=True)
    agent_paths.bots_config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "user_profile": {"name": "你"},
                "bots": [
                    {"id": "bot_chief", "name": "Piro-bot", "session_id": ses_chief.id, "pinned": True, "receives_push": True},
                    {"id": "bot_coder", "name": "编码助手", "session_id": ses_coder.id, "pinned": False, "receives_push": False},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bot_store = BotStore(agent_paths.bots_config_path, store, cwd=tmp_path)
    _user, loaded = bot_store.load()
    assert [b.id for b in loaded] == ["bot_chief", "bot_coder"]
    assert any("legacy coder reply" in str(m.content) for m in store.load_messages(ses_coder.id))


@pytest.mark.asyncio
async def test_tasks_api_lists_filters_and_resumes_needs_human_tasks(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    ready_calls: list[str] = []
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock-model",
        auto_start_orchestrator=False,
        on_orchestrator_task_ready=ready_calls.append,
    )
    try:
        # Seed one planning_done (active) task and one needs_human task
        t1 = rt.orchestrator_store.create_task(
            spec=TaskSpec(
                title="修复构建脚本",
                goal="修复 CI 构建报错并跑通单测",
                repo_path=str(tmp_path),
                scope_paths=("scripts/build.py",),
                max_attempts=1,
            ),
            acceptance=AcceptanceCriteria(
                checks=(AcceptanceCheck(name="pytest", command="pytest -q"),),
            ),
            auto_plan_done=True,
        )
        t2 = rt.orchestrator_store.create_task(
            spec=TaskSpec(
                title="重构缓存层",
                goal="排查并发锁冲突",
                repo_path=str(tmp_path),
                max_attempts=1,
            ),
            acceptance=AcceptanceCriteria(
                checks=(AcceptanceCheck(name="pytest", command="pytest -q"),),
            ),
            auto_plan_done=True,
        )
        # Transition t2 -> running -> needs_human (exhausting max_attempts=1)
        claimed = rt.orchestrator_store.claim_next_run("w-test", lease_seconds=60)
        assert claimed is not None
        # Claim until we grab t2 (FIFO creates t1 first, then t2)
        if claimed[0].id != t2.id:
            claimed2 = rt.orchestrator_store.claim_next_run("w-test", lease_seconds=60)
            assert claimed2 is not None and claimed2[0].id == t2.id
            t2_run = claimed2[1]
        else:
            t2_run = claimed[1]
        rt.orchestrator_store.mark_run_failed(t2_run.id, "w-test", error="simulated test failure")
        t2_after = rt.orchestrator_store.get_task(t2.id)
        assert t2_after is not None and t2_after.status == TaskStatus.NEEDS_HUMAN

        app = create_server_app(rt, config=ServerConfig(token="tasks-api-token"))
        headers = {"Authorization": "Bearer tasks-api-token"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8765",
        ) as client:
            # Unauthorized blocked
            assert (await client.get("/api/tasks")).status_code == 401

            # List all tasks
            resp = await client.get("/api/tasks", headers=headers)
            assert resp.status_code == 200
            data = resp.json()
            assert len(data["tasks"]) == 2
            assert data["active_count"] == 1
            assert data["needs_human_count"] == 1
            by_id = {row["task_id"]: row for row in data["tasks"]}
            assert by_id[t1.id]["goal"] == "修复 CI 构建报错并跑通单测"
            assert by_id[t1.id]["scope_paths"] == ["scripts/build.py"]
            assert by_id[t2.id]["status"] == "needs_human"

            # Filter by status
            nh = await client.get("/api/tasks?status=needs_human", headers=headers)
            assert nh.status_code == 200
            assert [row["task_id"] for row in nh.json()["tasks"]] == [t2.id]

            # Invalid status rejected
            bad = await client.get("/api/tasks?status=bogus", headers=headers)
            assert bad.status_code == 400

            # Invalid extra_attempts rejected
            bad_res = await client.post(
                f"/api/tasks/{t2.id}/resume",
                headers=headers,
                json={"guidance": "retry", "extra_attempts": 9},
            )
            assert bad_res.status_code == 400

            # Missing task returns 404
            missing = await client.post(
                "/api/tasks/task_missing/resume",
                headers=headers,
                json={"guidance": "retry", "extra_attempts": 1},
            )
            assert missing.status_code == 404

            # Resume needs_human task cleanly
            resumed = await client.post(
                f"/api/tasks/{t2.id}/resume",
                headers=headers,
                json={"guidance": "请先检查锁顺序再提交", "extra_attempts": 2},
            )
            assert resumed.status_code == 200
            resumed_task = resumed.json()["task"]
            assert resumed_task["status"] == "planning_done"
            assert resumed_task["attempts"] == "1/3"
            assert t2.id in ready_calls
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_reset_unactivated_bot_does_not_hijack_primary_runtime_and_push_uses_system_metadata(
    tmp_path: Path,
) -> None:
    """Resetting an un-activated secondary Bot must leave primary Piro-bot's runtime untouched."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=False,
        tool_role="chief_router",
    )
    try:
        token = "reset-iso-token"
        app = create_server_app(rt, config=ServerConfig(token=token, embedded_daemon=False))
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8765",
        ) as client:
            # Activate primary Piro-bot first
            act_chief = await client.post("/api/bots/bot_chief/activate", headers=headers)
            assert act_chief.status_code == 200
            chief_session_before = rt.session.id
            assert rt.active_bot_name == "Piro-bot"

            # Create a second Bot (never activated) and reset it
            created = await client.post("/api/bots", headers=headers, json={"name": "旧分身"})
            assert created.status_code == 201
            other_bot = created.json()["bot"]
            old_other_sid = other_bot["session_id"]

            reset_resp = await client.post(f"/api/bots/{other_bot['id']}/reset", headers=headers)
            assert reset_resp.status_code == 200
            assert reset_resp.json()["bot"]["session_id"] != old_other_sid

            # Primary runtime MUST still point to Piro-bot's session & identity
            assert rt.session.id == chief_session_before
            assert rt.active_bot_name == "Piro-bot"

        # Proactive daemon push messages record provider="system", model="daemon_push" (not "mock")
        bot_store = BotStore(paths.home / "bots.json", rt.store, cwd=tmp_path)
        pushed_id = bot_store.append_push_to_bot("告警", "详情")
        assert pushed_id == "bot_chief"
        chief = bot_store.get_bot("bot_chief")
        assert chief is not None
        loaded = rt.store.load_messages(chief.session_id)
        assert loaded[-1].provider == "system"
        assert loaded[-1].model == "daemon_push"
    finally:
        await rt.aclose()
