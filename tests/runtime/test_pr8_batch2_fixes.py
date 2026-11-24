from __future__ import annotations

from pathlib import Path

import pytest
from pi_python import (
    AssistantMessage,
    Message,
    ScriptedProvider,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from textual.widgets import Input, OptionList, Select

from personal_agent.commands import create_default_command_registry
from personal_agent.config import ModelProfile
from personal_agent.harness import ContextHarness, MemoryPreferencesStore
from personal_agent.harness.context import _is_probable_text
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import CheckpointItem, LocalBlobStore, SQLiteSessionStore
from personal_agent.tui.app import PersonalAgentApp


def test_utf8_boundary_text_detection_and_memory_md_keeps_newest(tmp_path: Path) -> None:
    """PR #8 Batch 2: multi-byte Chinese UTF-8 split at byte 4096 is still text; MEMORY.md keeps newest entries."""
    # Construct valid UTF-8 whose 4096th byte lands in the middle of a 3-byte Chinese char
    raw = (b"a" * 4095) + "中文字".encode("utf-8") + (b"b" * 100)
    assert _is_probable_text(raw) is True
    assert _is_probable_text(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") is False

    mem = MemoryPreferencesStore(tmp_path / "MEMORY.md", max_chars=200)
    for i in range(15):
        mem.add_preference(f"older preference number {i} with padding text")
    mem.add_preference("NEWEST_PREF_MUST_APPEAR")
    loaded = mem.load_text()
    assert "NEWEST_PREF_MUST_APPEAR" in loaded


def test_fts5_mixed_long_and_short_terms_and_single_oversized_msg_budget(tmp_path: Path) -> None:
    """PR #8 Batch 2: mixed FTS query keeps short terms, and single oversized user msg is truncated to hard_limit."""
    store = SQLiteSessionStore(tmp_path / "agent.db")
    blobs = LocalBlobStore(tmp_path / "blobs")
    s1 = store.create_session(tmp_path, title="fts-mixed")
    store.append_messages(s1.id, [UserMessage("本项目使用 uv 管理依赖")])

    # Mixed query: long term '不存在的长词' + short term 'uv' must still match via short term!
    hits = store.search_ledger_fts("不存在的长词 uv", limit=5)
    assert len(hits) == 1

    # Single oversized UserMessage must be truncated to stay within hard_limit
    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=tmp_path / "MEMORY.md",
        context_window=3_000,
        output_reserve=500,
        safety_margin=450,
    )
    huge_user = UserMessage("W" * 15_000)
    assembled = harness.build_context(
        [huge_user],
        base_system_prompt="base",
        session_id=s1.id,
    )
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.estimated_tokens <= harness.last_budget_decision.hard_limit
    assert "truncated to fit system token budget" in str(assembled[1].content)

    # Atomic turn grouping keeps triggering UserMessage together with its ToolCall + ToolResult
    msgs: list[Message] = [
        UserMessage("first turn " + "a" * 8000),
        UserMessage("trigger tool"),
        AssistantMessage(content=[ToolCall(id="c1", name="read", arguments={"path": "a"})]),
        ToolResultMessage(call_id="c1", name="read", content=[TextContent(text="ok")]),
    ]
    assembled2 = harness.build_context(msgs, base_system_prompt="base", session_id=s1.id)
    non_sys = assembled2[1:]
    assert isinstance(non_sys[0], UserMessage)
    assert "trigger tool" in str(non_sys[0].content)


@pytest.mark.asyncio
async def test_resume_strict_id_task_reset_unconfigured_session_and_checkpoint_preserve(
    tmp_path: Path,
) -> None:
    """PR #8 Batch 2: strict --resume, task_id reset on switch, unconfigured session keeps provider, /checkpoint save preserves progress."""
    paths = AgentPaths(home=tmp_path / "pa-home")

    # 1. require_existing_session=True rejects unknown session_id
    with pytest.raises(KeyError, match="未找到会话"):
        AgentRuntime(
            cwd=tmp_path,
            paths=paths,
            provider=ScriptedProvider([]),
            model="mock",
            session_id="ses_does_not_exist",
            require_existing_session=True,
        )

    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock",
    )
    commands = create_default_command_registry()
    try:
        # 2. /checkpoint save preserves existing confirmed_progress and next_steps
        runtime.save_task_checkpoint(
            task_id="t-keep",
            goal="initial goal",
            confirmed_progress=[CheckpointItem(text="step 1 done")],
            next_steps=[CheckpointItem(text="step 2 next")],
        )
        res = await commands.execute(runtime, "/checkpoint save t-keep updated goal")
        assert not res.is_error
        cp = runtime.get_active_checkpoint("t-keep")
        assert cp is not None
        assert cp.goal == "updated goal"
        assert [i.text for i in cp.confirmed_progress] == ["step 1 done"]
        assert [i.text for i in cp.next_steps] == ["step 2 next"]

        # 3. Switching to a new session resets active_task_id
        assert runtime.active_task_id == "t-keep"
        await runtime.new_session(title="fresh")
        assert runtime.active_task_id == ""

        # 3b. In a fresh session with no active task, save_checkpoint tool MUST NOT bind to another session's existing task_id
        from pi_python import ToolInvocation

        assert runtime._agent is not None
        res_cross = await runtime._agent.execute_tools(
            [ToolInvocation("save_checkpoint", {"task_id": "t-keep", "goal": "steal"})],
            source="test",
        )
        assert res_cross.tool_outcomes[0].execution_status == "failed"
        assert runtime.active_task_id == ""

        # 4. Resuming a named session created before any model was configured keeps runtime.is_ready == True
        unconfigured_sess = runtime.store.create_session(
            tmp_path, title="pre-setup", provider="", model=""
        )
        assert runtime.is_ready is True
        await runtime.resume_session(unconfigured_sess.id)
        assert runtime.is_ready is True
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_tui_tab_preserves_args_model_picker_keeps_target_thinking_and_setup_scrolls(
    tmp_path: Path,
) -> None:
    """PR #8 Batch 2 TUI: Tab with args doesn't wipe input; ModelPicker updates thinking on highlight; SetupModal fits 80x24."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock"
    )
    runtime.config.upsert_profile(
        "fast",
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", thinking_level="off"),
        activate=True,
    )
    runtime.config.upsert_profile(
        "deep",
        ModelProfile(provider="magpie", model="deepseek/deepseek-chat", thinking_level="high"),
        activate=False,
    )
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(80, 24)) as pilot:
        # 1. Tab completion must NOT wipe arguments when space is already present
        composer = app.query_one("#composer", Input)
        composer.value = "/attach README.md"
        composer.focus()
        await pilot.press("tab")
        await pilot.pause()
        assert composer.value == "/attach README.md"

        # 2. ModelPicker highlighting 'deep' switches thinking Select to 'high' (deep's own thinking level)
        app._open_model_picker()
        await pilot.pause()
        picker = app.screen
        ol = picker.query_one("#model-option-list", OptionList)
        ol.highlighted = 1  # 'deep'
        await pilot.pause()
        assert picker.query_one("#picker-thinking", Select).value == "high"
        await pilot.press("escape")
        await pilot.pause()

        # 3. SetupModal on 80x24 keeps #save-btn visible on screen thanks to #setup-form VerticalScroll
        app.action_open_setup()
        await pilot.pause()
        modal = app.screen
        save_btn = modal.query_one("#save-btn")
        assert save_btn.region.y < 24
