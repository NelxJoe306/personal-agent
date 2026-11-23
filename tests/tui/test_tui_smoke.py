from __future__ import annotations

from pathlib import Path

import pytest
from pi_python import AssistantMessage, ScriptedProvider, ToolCall
from textual.widgets import Input, Markdown

from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.tui import PersonalAgentApp, SetupModal


@pytest.mark.asyncio
async def test_tui_mounts_runs_tool_and_opens_setup(tmp_path: Path) -> None:
    provider = ScriptedProvider(
        [
            AssistantMessage(
                [ToolCall("call-1", "write", {"path": "note.txt", "content": "hello from tui"})],
                stop_reason="tool_use",
            ),
            AssistantMessage.text("已写入 note.txt。"),
        ]
    )
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="mock")
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(100, 32)) as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "请写入 note.txt"
        await pilot.press("enter")
        await pilot.pause(0.3)

        assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello from tui"
        markdowns = list(app.query(Markdown))
        assert len(markdowns) >= 1

        # Open /setup modal via F2 and dismiss with Escape
        await pilot.press("f2")
        await pilot.pause(0.1)
        assert isinstance(app.screen, SetupModal)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, SetupModal)
