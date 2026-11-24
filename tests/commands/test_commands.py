from __future__ import annotations

from pathlib import Path

import pytest
from pi_python import AssistantMessage, ScriptedProvider

from personal_agent.commands import create_default_command_registry
from personal_agent.config import ModelProfile, save_config
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime


@pytest.mark.asyncio
async def test_command_registry_suggestions_and_execution(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    registry = create_default_command_registry()

    assert len(registry.suggest("/")) >= 5
    assert [c.name for c in registry.suggest("/res")] == ["resume"]
    assert registry.suggest("hello") == []

    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock",
    )
    try:
        # Save a magpie profile so /model <name> can switch to it
        runtime.config.upsert_profile(
            "magpie",
            ModelProfile(
                provider="magpie",
                model="deepseek/deepseek-chat",
                base_url="http://127.0.0.1:3425/v1",
            ),
            activate=False,
        )
        save_config(runtime.config, paths)

        r_tools = await registry.execute(runtime, "/tools")
        assert not r_tools.is_error
        assert "read" in r_tools.output and "bash" not in r_tools.output

        r_sys = await registry.execute(runtime, "/system")
        assert "Workspace:" in r_sys.output

        r_name = await registry.execute(runtime, "/name 架构重构")
        assert "架构重构" in r_name.output

        r_sess = await registry.execute(runtime, "/session")
        assert runtime.session.id in r_sess.output
        assert "架构重构" in r_sess.output

        old_id = runtime.session.id
        r_new = await registry.execute(runtime, "/new 第二会话")
        assert r_new.action == "clear_transcript"
        assert runtime.session.id != old_id

        r_res = await registry.execute(runtime, f"/resume {old_id}")
        assert r_res.action == "reload_transcript"
        assert runtime.session.id == old_id

        r_model = await registry.execute(runtime, "/model magpie high")
        assert not r_model.is_error
        assert "high" in runtime.active_label

        # Invalid thinking level must fail immediately without mutating runtime or config
        r_bad_level = await registry.execute(runtime, "/model magpie not-a-level")
        assert r_bad_level.is_error
        assert "high" in runtime.active_label
        assert "not-a-level" not in paths.config_path.read_text(encoding="utf-8")

        r_unknown = await registry.execute(runtime, "/doesnotexist")
        assert r_unknown.is_error
    finally:
        await runtime.aclose()
