from __future__ import annotations

from pathlib import Path

import pytest
from pi_python import AssistantMessage, ScriptedProvider, ToolCall
from textual.widgets import Input, Markdown, Static

from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.tui import ModelPickerModal, PersonalAgentApp, ResumeSessionModal, SetupModal


@pytest.mark.asyncio
async def test_tui_mounts_runs_tool_persists_and_opens_modals(tmp_path: Path) -> None:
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

    async with app.run_test(size=(110, 34)) as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "请写入 note.txt"
        await pilot.press("enter")
        for _ in range(60):
            await pilot.pause(0.05)
            if (
                (tmp_path / "note.txt").is_file()
                and len(runtime.store.load_messages(runtime.session.id)) >= 2
                and len(list(app.query(Markdown))) >= 1
            ):
                break

        assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello from tui"
        assert len(list(app.query(Markdown))) >= 1
        # Verify messages persisted into SQLite ledger
        assert len(runtime.store.load_messages(runtime.session.id)) >= 2

        # Slash autocomplete suggestion bar appears when typing /
        composer.value = "/res"
        await pilot.pause(0.1)
        sugg = app.query_one("#slash-suggestions", Static)
        assert sugg.has_class("visible")

        # Open /setup modal via F2
        composer.value = ""
        await pilot.press("f2")
        await pilot.pause(0.1)
        assert isinstance(app.screen, SetupModal)
        await pilot.press("escape")
        await pilot.pause(0.1)

        # Open /model picker modal
        composer.value = "/model"
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ModelPickerModal)
        await pilot.press("escape")
        await pilot.pause(0.1)

        # Open /resume session picker modal
        composer.value = "/resume"
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ResumeSessionModal)
        await pilot.press("escape")
        await pilot.pause(0.1)

        # When _busy is True, state-mutating slash commands (/new, /model, /resume) must be blocked
        sid_before_busy = runtime.session.id
        app._busy = True
        composer.value = "/new 忙时切会话"
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert runtime.session.id == sid_before_busy
        app._busy = False
