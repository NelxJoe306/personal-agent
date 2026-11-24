from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pi_python import (
    Agent,
    AssistantMessage,
    CancelToken,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolInvocation,
    ToolResultMessage,
)
from pi_python.providers import OpenAICompletionsProvider
from pi_python.providers.transport import HTTPTransport
from textual.widgets import Collapsible, Input, Select

from personal_agent.config import ModelProfile, build_provider_and_model
from personal_agent.paths import AgentPaths
from personal_agent.provider_router import FailoverProvider, ProviderTarget
from personal_agent.runtime import AgentRuntime
from personal_agent.tools import create_coding_tools
from personal_agent.tui.app import PersonalAgentApp


@pytest.mark.asyncio
async def test_setup_modal_enter_does_not_leak_api_key_to_chat_and_clears_on_switch(
    tmp_path: Path,
) -> None:
    """PR #8 P1 #1: Pressing Enter in SetupModal must not bubble to main chat or persist API keys in SQLite."""
    seen_prompts: list[str] = []

    class SpyProvider:
        async def stream(
            self, request: ModelRequest, cancel: CancelToken
        ) -> AsyncIterator[ModelEvent]:
            seen_prompts.append(str(request.messages[-1].content))
            inner = ScriptedProvider([AssistantMessage.text("reply")])
            async for ev in inner.stream(request, cancel):
                yield ev

    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=SpyProvider(), model="mock")
    app = PersonalAgentApp(runtime)

    async with app.run_test() as pilot:
        app.action_open_setup()
        await pilot.pause()

        screen = app.screen
        api_input = screen.query_one("#apikey-input", Input)
        api_input.value = "sk-test-secret-do-not-leak"
        api_input.focus()
        await pilot.press("enter")
        await pilot.pause()

        # Enter inside SetupModal must NEVER trigger a model prompt or write to ledger_messages
        assert seen_prompts == []
        assert runtime.store.list_sessions(include_empty=False) == []

        # Re-open SetupModal and switch provider -> API key input must be cleared
        app.action_open_setup()
        await pilot.pause()
        screen2 = app.screen
        screen2.query_one("#apikey-input", Input).value = "sk-old-provider-key"
        provider_select = screen2.query_one("#provider-select", Select)
        provider_select.value = "anthropic"
        await pilot.pause()
        assert screen2.query_one("#apikey-input", Input).value == ""


@pytest.mark.asyncio
async def test_tui_collapsible_thinking_and_throttled_streaming(tmp_path: Path) -> None:
    """PR #8 TUI: Thinking renders in a collapsible block distinct from reply and toggles via Ctrl+T."""

    class ThinkingStreamProvider:
        async def stream(
            self, request: ModelRequest, cancel: CancelToken
        ) -> AsyncIterator[ModelEvent]:
            msg = AssistantMessage(
                content=[
                    ThinkingContent(thinking="Step 1: inspect workspace.\nStep 2: summarize."),
                    TextContent(text="Final **markdown** answer."),
                ],
                stop_reason="stop",
                provider="magpie",
                model="mock",
            )
            inner = ScriptedProvider([msg])
            async for ev in inner.stream(request, cancel):
                yield ev

    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ThinkingStreamProvider(), model="mock")
    app = PersonalAgentApp(runtime)

    async with app.run_test() as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "analyze"
        composer.focus()
        await pilot.press("enter")
        await pilot.pause(0.3)

        boxes = list(app.query(".thinking-box"))
        assert len(boxes) == 1
        box = boxes[0]
        assert isinstance(box, Collapsible)
        # Collapsed automatically after response finishes
        assert box.collapsed is True

        # Ctrl+T toggles the thinking block open
        await pilot.press("ctrl+t")
        await pilot.pause()
        assert box.collapsed is False


@pytest.mark.asyncio
async def test_revoke_by_binding_id_preserves_tool_call_history_and_other_sessions(
    tmp_path: Path,
) -> None:
    """PR #8 P1 #3 & #4: Revoking after reading by binding_id must not corrupt ToolCall pairing or other sessions."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        doc = tmp_path / "secret.md"
        doc.write_text("SHARED_SECRET_CONTENT_42\n", encoding="utf-8")

        # Session A attaches and reads by binding_id
        b_a = runtime.attach_file(doc)
        sess_a = runtime.session.id
        out_a = runtime.harness.read_bound_file(b_a.id)
        runtime.store.append_messages(
            sess_a,
            [
                AssistantMessage(
                    content=[ToolCall(id="call_a", name="read_attached_file", arguments={"ref": b_a.id})]
                ),
                ToolResultMessage(
                    call_id="call_a",
                    name="read_attached_file",
                    content=[TextContent(text=out_a)],
                ),
            ],
        )

        # Unrelated Session B attaches the exact same file content
        await runtime.new_session(title="Session B")
        b_b = runtime.attach_file(doc)
        sess_b = runtime.session.id
        out_b = runtime.harness.read_bound_file(b_b.id)
        runtime.store.append_messages(
            sess_b,
            [
                AssistantMessage(
                    content=[ToolCall(id="call_b", name="read_attached_file", arguments={"ref": b_b.id})]
                ),
                ToolResultMessage(
                    call_id="call_b",
                    name="read_attached_file",
                    content=[TextContent(text=out_b)],
                ),
            ],
        )

        # Switch back to Session A and revoke by binding_id
        await runtime.resume_session(sess_a)
        runtime.revoke_files(b_a.id)

        # Session A history MUST still decode cleanly without Unmatched tool result!
        loaded_a = runtime.store.load_messages(sess_a)
        assert len(loaded_a) == 2
        assert isinstance(loaded_a[0], AssistantMessage)
        assert any(isinstance(b, ToolCall) for b in loaded_a[0].content)
        assert "[REDACTED:" in str(loaded_a[1].content[0].text)  # type: ignore[union-attr]

        # Session B's valid record MUST NOT be redacted by Session A's revocation!
        loaded_b = runtime.store.load_messages(sess_b)
        assert "SHARED_SECRET_CONTENT_42" in str(loaded_b[1].content[0].text)  # type: ignore[union-attr]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_failover_provider_handles_real_openai_http_429_error_event() -> None:
    """PR #8 P1 #5: Real OpenAICompletionsProvider turns HTTP 429 into ModelEvent(type='error'); FailoverProvider must switch."""
    primary_calls = 0
    backup_calls = 0

    def primary_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal primary_calls
        primary_calls += 1
        return httpx.Response(429, json={"error": {"message": "Rate limit exceeded (429)"}})

    def backup_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal backup_calls
        backup_calls += 1
        sse = (
            'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"backup-m",'
            '"choices":[{"index":0,"delta":{"role":"assistant","content":"from-backup"},"finish_reason":null}]}\n\n'
            'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"backup-m",'
            '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    p1 = OpenAICompletionsProvider(
        base_url="http://primary.local/v1",
        name="primary",
        api_key="k1",
        transport=HTTPTransport(
            client=httpx.AsyncClient(transport=httpx.MockTransport(primary_handler)),
            max_retries=0,
        ),
    )
    p2 = OpenAICompletionsProvider(
        base_url="http://backup.local/v1",
        name="backup",
        api_key="k2",
        transport=HTTPTransport(
            client=httpx.AsyncClient(transport=httpx.MockTransport(backup_handler)),
            max_retries=0,
        ),
    )
    m1 = p1.model("primary-m")
    m2 = p2.model("backup-m")

    router = FailoverProvider(
        [
            ProviderTarget(name="primary", provider=p1, model=m1),
            ProviderTarget(name="backup", provider=p2, model=m2),
        ],
        cooldown_seconds=60.0,
        request_timeout=5.0,
    )
    try:
        from pi_python import UserMessage

        req = ModelRequest([UserMessage("hi")], [], "primary-m", {}, model_info=m1)
        events = [ev async for ev in router.stream(req, CancelToken())]
        assert primary_calls == 1
        assert backup_calls == 1
        assert router.failover_count == 1
        assert router.last_served_target == "backup"
        health = {h.name: h for h in router.health_snapshot()}
        assert health["primary"].in_cooldown is True
        assert health["primary"].failure_count == 1
        assert any(ev.type == "done" for ev in events)
    finally:
        await router.aclose()


@pytest.mark.asyncio
async def test_prompt_locks_target_session_and_persists_even_if_config_save_fails(
    tmp_path: Path,
) -> None:
    """PR #8 P1 #6: Mid-flight session switch must not cross-write, and config write error must not lose messages."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    started = asyncio.Event()
    proceed = asyncio.Event()

    class SlowProvider:
        async def stream(
            self, request: ModelRequest, cancel: CancelToken
        ) -> AsyncIterator[ModelEvent]:
            started.set()
            await proceed.wait()
            msg = AssistantMessage(
                content=[TextContent(text="answer for A")],
                stop_reason="stop",
                provider="magpie",
                model="req-m",
                response_model="real-api-m",
            )
            inner = ScriptedProvider([msg])
            async for ev in inner.stream(request, cancel):
                yield ev

    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=SlowProvider(), model="req-m")
    try:
        sess_a_id = runtime.session.id
        task = asyncio.create_task(runtime.prompt("question in A"))
        await started.wait()

        # Simulate switching session mid-flight
        sess_b = runtime.store.create_session(tmp_path, title="Session B")
        runtime.session = sess_b
        proceed.set()

        with patch("personal_agent.runtime.save_config", side_effect=OSError("disk full")):
            await task

        # Messages MUST land in Session A, NOT Session B, even when save_config raised OSError!
        assert len(runtime.store.load_messages(sess_a_id)) == 2
        assert len(runtime.store.load_messages(sess_b.id)) == 0
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_reasoning_enabled_bash_guard_cancel_and_memory_tools(tmp_path: Path) -> None:
    """PR #8: Magpie reasoning flag, bash destructive guard + cancel kill, memory tools & System Prompt tiers."""
    # 1. Magpie model enables reasoning when thinking_level != 'off'
    _, mdl_on = build_provider_and_model(
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", thinking_level="high")
    )
    _, mdl_off = build_provider_and_model(
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", thinking_level="off")
    )
    assert mdl_on.reasoning is True
    assert mdl_off.reasoning is False

    # 2. Bash dangerous command guard & permission tiers
    tools_list = create_coding_tools(tmp_path)
    tools = {t.name: t for t in tools_list}
    assert getattr(tools["read"], "permission_tier") == "read-only"
    assert getattr(tools["write"], "permission_tier") == "workspace-write"
    assert getattr(tools["bash"], "permission_tier") == "shell-exec"

    async with Agent(provider=ScriptedProvider([]), tools=tools_list) as agent:
        res_block = await agent.execute_tools(
            [ToolInvocation("bash", {"command": "rm -rf /"})],
            source="test",
        )
        assert res_block.tool_outcomes[0].execution_status == "failed"
        assert "Blocked high-risk" in str(res_block.tool_outcomes[0].result.content[0].text)

    # 3. Runtime exposes remember_preference & save_checkpoint tools and permission manifest in System Prompt
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        prompt_text = runtime.effective_system_prompt()
        assert "Available Tools & Permission Tiers:" in prompt_text
        assert "remember_preference [memory-write]" in prompt_text
        assert "save_checkpoint [memory-write]" in prompt_text
        assert "bash [shell-exec]" in prompt_text

        assert runtime._agent is not None
        # Without explicit user confirmation, remember_preference must be rejected
        res_mem_deny = await runtime._agent.execute_tools(
            [ToolInvocation("remember_preference", {"preference": "总是使用 uv 运行测试"})],
            source="test",
        )
        assert res_mem_deny.tool_outcomes[0].execution_status == "failed"

        res_mem = await runtime._agent.execute_tools(
            [
                ToolInvocation(
                    "remember_preference",
                    {"preference": "总是使用 uv 运行测试", "user_explicitly_requested": True},
                )
            ],
            source="test",
        )
        assert res_mem.tool_outcomes[0].execution_status == "succeeded"
        assert "MEMORY.md" in str(res_mem.tool_outcomes[0].result.content[0].text)
        assert "总是使用 uv 运行测试" in runtime.read_memory_preferences()

        res_cp = await runtime._agent.execute_tools(
            [
                ToolInvocation(
                    "save_checkpoint",
                    {
                        "task_id": "t-pr8",
                        "goal": "完成第一批 P1 修复",
                        "confirmed_progress": ["已修 SetupModal 回车泄漏"],
                        "next_steps": ["提 PR #8"],
                    },
                )
            ],
            source="test",
        )
        assert res_cp.tool_outcomes[0].execution_status == "succeeded"
        cp = runtime.get_active_checkpoint("t-pr8")
        assert cp is not None and cp.goal == "完成第一批 P1 修复"

        # Attempting to hijack active_task_id to a different task_id from a tool call must fail
        res_hijack = await runtime._agent.execute_tools(
            [ToolInvocation("save_checkpoint", {"task_id": "other-task", "goal": "hijack"})],
            source="test",
        )
        assert res_hijack.tool_outcomes[0].execution_status == "failed"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_pr8_review_fixes_process_tree_guard_assistant_redact_regex_and_baseurl(
    tmp_path: Path,
) -> None:
    """Verify GrokBot PR #8 review items: bash guard/tree-kill, assistant text redaction, 500 regex, base_url key clear."""
    from personal_agent.provider_router import is_failover_error_text
    from personal_agent.tools import _guard_shell_command

    # 1. Bash guard: allow normal 'grep reboot notes.txt', block 'rm -fr /'
    _guard_shell_command("grep reboot notes.txt")
    with pytest.raises(PermissionError):
        _guard_shell_command("rm -fr /")

    # 2. Failover error text regex must NOT match 'exceeds 500 tokens', MUST match 'Error: 500'
    assert is_failover_error_text("Prompt exceeds 500 tokens limit") is False
    assert is_failover_error_text("Error: 500 Internal Server Error") is True
    assert is_failover_error_text("HTTP 429 Too Many Requests") is True
    assert is_failover_error_text("Rate limit exceeded (429)") is True
    assert is_failover_error_text("status 503 service unavailable") is True

    # 3. Revocation redacts assistant text echoing revoked binding while preserving ToolCall
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        doc = tmp_path / "env.md"
        doc.write_text("DB_PASS=secret_9911\n", encoding="utf-8")
        binding = runtime.attach_file(doc)
        runtime.store.append_messages(
            runtime.session.id,
            [
                AssistantMessage(
                    content=[
                        TextContent(text=f"From {binding.id}, DB_PASS=secret_9911"),
                        ToolCall(id="c_env", name="read_attached_file", arguments={"ref": binding.id}),
                    ]
                ),
                ToolResultMessage(
                    call_id="c_env",
                    name="read_attached_file",
                    content=[TextContent(text=runtime.harness.read_bound_file(binding.id))],
                ),
            ],
        )
        assert len(runtime.search_ledger("secret_9911")) >= 1
        runtime.revoke_files(binding.id)
        assert runtime.search_ledger("secret_9911") == []
        loaded = runtime.store.load_messages(runtime.session.id)
        assert len(loaded) == 2
        assert any(isinstance(b, ToolCall) for b in loaded[0].content)  # type: ignore[union-attr]
        assert "secret_9911" not in str(loaded[0].content)
    finally:
        await runtime.aclose()

    # 4. Changing base_url in SetupModal clears inherited api_key
    runtime2 = AgentRuntime(
        cwd=tmp_path, paths=AgentPaths(home=tmp_path / "pa-home-2"), provider=ScriptedProvider([]), model="mock"
    )
    runtime2.config.upsert_profile(
        "custom",
        ModelProfile(
            provider="openai-compatible",
            model="m1",
            base_url="https://old.example.com/v1",
            api_key="sk-old-endpoint-secret",
        ),
        activate=True,
    )
    app = PersonalAgentApp(runtime2)
    async with app.run_test() as pilot:
        app.action_open_setup()
        await pilot.pause()
        modal = app.screen
        assert modal.query_one("#apikey-input", Input).value == "sk-old-endpoint-secret"
        modal.query_one("#baseurl-input", Input).value = "https://new.example.com/v1"
        await pilot.pause()
        assert modal.query_one("#apikey-input", Input).value == ""
