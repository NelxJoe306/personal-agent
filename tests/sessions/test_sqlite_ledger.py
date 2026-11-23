from __future__ import annotations

from pathlib import Path

import pytest
from pi_python import AssistantMessage, ScriptedProvider, UserMessage

from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import SQLiteSessionStore


def test_sqlite_ledger_session_lifecycle(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "personal_agent.db")
    assert store.schema_version() == 1

    rec = store.create_session(tmp_path, provider="magpie", model="deepseek/deepseek-chat")
    assert rec.message_count == 0

    inserted = store.append_messages(
        rec.id,
        [UserMessage("帮我检查部署脚本"), AssistantMessage.text("好的，我来看一下。")],
    )
    assert len(inserted) == 2
    assert [m.seq for m in inserted] == [1, 2]

    loaded_rec = store.get_session(rec.id)
    assert loaded_rec is not None
    assert loaded_rec.message_count == 2
    assert "帮我检查部署脚本" in loaded_rec.title

    renamed = store.rename_session(rec.id, "部署排查")
    assert renamed.title == "部署排查"

    messages = store.load_messages(rec.id)
    assert len(messages) == 2


@pytest.mark.asyncio
async def test_runtime_persists_and_resumes_across_restarts(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")

    # First process run
    rt1 = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("第一轮回复完成。")]),
        model="mock",
    )
    try:
        res = await rt1.prompt("记住我们正在做 M1")
        assert res.status == "completed"
        sid = rt1.session.id
    finally:
        await rt1.aclose()

    # Simulated restart: new AgentRuntime resumes same session_id
    rt2 = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("第二轮继续。")]),
        model="mock",
        session_id=sid,
    )
    try:
        stats_before = rt2.get_stats()
        assert stats_before.session_id == sid
        assert stats_before.message_count == 2

        res2 = await rt2.prompt("继续下一步")
        assert res2.status == "completed"
        stats_after = rt2.get_stats()
        assert stats_after.message_count == 4
    finally:
        await rt2.aclose()


@pytest.mark.asyncio
async def test_runtime_syncs_api_resolved_model_into_identity(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    provider = ScriptedProvider(
        [AssistantMessage.text("我是 DeepSeek。", model="deepseek-chat-2026")]
    )
    rt = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="group/daily")
    try:
        assert "Configured Model: group/daily" in rt.effective_system_prompt()
        await rt.prompt("你是哪个模型？")
        assert rt.resolved_model_name == "deepseek-chat-2026"
        assert "Active Model (API): deepseek-chat-2026" in rt.effective_system_prompt()
        assert rt.get_stats().resolved_model == "deepseek-chat-2026"
    finally:
        await rt.aclose()
