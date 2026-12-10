from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    ModelEvent,
    ScriptedProvider,
    SystemMessage,
    TextContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    tool,
)

from personal_agent.browser.base import BrowserConfig, BrowserStatus
from personal_agent.browser.tools import BrowserRegistry, create_browser_tools
from personal_agent.extensions import MCPServerConfig
from personal_agent.orchestrator import (
    WORKER_FORBIDDEN_TOOLS,
    SubagentEvent,
    WorkerCompactionState,
    create_general_worker_tool,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import ApprovalRequest, PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.server.serializers import TurnEventTracker


def _fake_mcp_tool(name: str) -> Tool:
    @tool
    async def _stub(q: str = "") -> str:
        """Fake MCP tool."""
        return f"mcp:{name}:{q}"

    return replace(_stub, name=name, description=f"Fake MCP tool {name}")


def test_worker_compaction_triggers_every_threshold_and_preserves_tool_pairs() -> None:
    state = WorkerCompactionState(
        threshold_tokens=1_500,
        keep_recent_steps=2,
        summary_budget_tokens=450,
    )
    events: list[tuple[int, int, int]] = []

    def _on_compact(count: int, before: int, after: int) -> None:
        events.append((count, before, after))

    sys_msg = SystemMessage("You are Worker #1.")
    init_user = UserMessage("Inspect 6 files and summarize findings.")
    msgs: list[Any] = [sys_msg, init_user]

    # Build 6 atomic assistant+tool_result steps exceeding 1,500 tokens
    for i in range(1, 7):
        call_id = f"call_{i}"
        msgs.append(
            AssistantMessage(
                [
                    TextContent(f"Step {i} checking doc_{i}.md"),
                    ToolCall(call_id, "read", {"path": f"doc_{i}.md"}),
                ],
                stop_reason="tool_use",
            )
        )
        msgs.append(
            ToolResultMessage(
                call_id=call_id,
                name="read",
                content=[TextContent(f"doc_{i} content " + ("x" * 1000) + (f" art_{i:016x}" if i == 2 else ""))],
                is_error=(i == 3),
            )
        )

    out1 = state.transform(msgs, on_compacted=_on_compact)
    assert state.compaction_count == 1
    assert len(events) == 1
    assert events[0][1] > 1_500
    assert out1[0] is sys_msg
    assert out1[1] is init_user
    assert isinstance(out1[2], UserMessage)
    assert "Worker Context Compaction #1" in str(out1[2].content)
    assert "read [ok]" in str(out1[2].content)
    assert "art_0000000000000002" in str(out1[2].content)
    assert "[ERROR]" in str(out1[2].content)

    # Verify tool_call / tool_result pairing in surviving tail is 100% balanced
    tail = out1[3:]
    pending: set[str] = set()
    for m in tail:
        if isinstance(m, AssistantMessage):
            for b in m.content:
                if getattr(b, "type", "") == "tool_call":
                    pending.add(b.id)
        elif isinstance(m, ToolResultMessage):
            assert m.call_id in pending
            pending.remove(m.call_id)
    assert pending == set()
    assert len([m for m in tail if isinstance(m, AssistantMessage)]) == 2

    # Next small step stays under threshold -> KV cache prefix stays byte-for-byte identical (no re-compaction)
    summary_snapshot = str(out1[2].content)
    msgs.append(AssistantMessage([ToolCall("call_7", "read", {"path": "tiny.txt"})], stop_reason="tool_use"))
    msgs.append(ToolResultMessage(call_id="call_7", name="read", content=[TextContent("tiny")], is_error=False))
    out2 = state.transform(msgs, on_compacted=_on_compact)
    assert state.compaction_count == 1
    assert str(out2[2].content) == summary_snapshot

    # Push post-compaction window over threshold AGAIN -> triggers Compaction #2
    for i in range(8, 13):
        cid = f"call_{i}"
        msgs.append(AssistantMessage([ToolCall(cid, "read", {"path": f"big_{i}.md"})], stop_reason="tool_use"))
        msgs.append(ToolResultMessage(call_id=cid, name="read", content=[TextContent("y" * 1200)], is_error=False))
    out3 = state.transform(msgs, on_compacted=_on_compact)
    assert state.compaction_count == 2
    assert len(events) == 2
    assert "Worker Context Compaction #2" in str(out3[2].content)


@pytest.mark.asyncio
async def test_chief_router_toolset_and_append_only_mcp_summary_kv_stability(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    agent_paths.mcp_config_path.parent.mkdir(parents=True, exist_ok=True)
    agent_paths.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {"transport": "stdio", "command": "echo", "args": ["stub"], "prefix": "notion"},
                }
            }
        ),
        encoding="utf-8",
    )

    @asynccontextmanager
    async def _fake_connector(cfg: MCPServerConfig):
        yield [_fake_mcp_tool(f"{cfg.prefix}_search"), _fake_mcp_tool(f"{cfg.prefix}_update")]

    seen_requests: list[Any] = []

    class _RecordingProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            seen_requests.append(request)
            yield ModelEvent.done(AssistantMessage.text(f"reply-{len(seen_requests)}"))

    rt = AgentRuntime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=_RecordingProvider(),
        model="mock-model",
        allow_shell=True,
        tool_role="chief_router",
        mcp_connector=_fake_connector,
    )
    try:
        await rt.ensure_extensions_setup()
        router_tools = {name for name, _ in rt.list_tools()}
        # Router keeps conversation/memory, email, manage_browser (status/connect), manage_feeds, read, share_image, and Worker dispatch
        assert {"read", "manage_browser", "manage_feeds", "share_image", "run_worker", "dispatch_coding_task"}.issubset(
            router_tools
        )
        assert {"search_emails", "get_email", "list_threads", "send_email", "reply_email", "manage_mail_account"}.issubset(
            router_tools
        )
        # Heavy execution tools (including browser_run) & ALL MCP tools stay off Router so raw DOM never bloats main chat
        for excluded in ("bash", "write", "edit", "glob", "grep", "web_fetch", "browser_run", "run_subagents", "notion_search"):
            assert excluded not in router_tools

        prompt_text = rt.effective_system_prompt()
        assert "Router + Worker Mode" in prompt_text
        assert "run_worker" in prompt_text
        assert "only hold `manage_browser`" in prompt_text
        # When browser is connected, chief_router must delegate via run_worker (never told to use browser CLI)
        orig_probe = rt.probe_browser_status
        rt.probe_browser_status = lambda *_a, **_kw: BrowserStatus(  # type: ignore[method-assign]
            adapter="ego_lite",
            display_name="Ego Lite",
            installed=True,
            connected=True,
            skill_name="ego-browser",
            skill_path="/fake/skill",
            binary_path="/fake/ego-browser",
            install_url="https://example.invalid",
            hint="connected",
        )
        connected_prompt = rt.effective_system_prompt()
        rt.probe_browser_status = orig_probe  # type: ignore[method-assign]
        assert "delegate via `run_worker(...)`" in connected_prompt
        assert "use the browser CLI" not in connected_prompt

        # Turn 1: append-only reference includes notion connector summary
        await rt.prompt("你好")
        req1_msgs = list(seen_requests[0].messages)
        req1_tool_names = [t.name for t in seen_requests[0].tools]
        assert "notion_search" not in req1_tool_names
        assert any("Connected MCP connectors" in str(getattr(m, "content", "")) and "notion" in str(getattr(m, "content", "")) for m in req1_msgs)

        # Turn 2 (MCP unchanged): Turn 1 prefix is unchanged AND Turn 2 does not duplicate MCP summary
        await rt.prompt("再聊一句")
        req2_msgs = list(seen_requests[1].messages)
        assert [str(getattr(m, "content", "")) for m in req2_msgs[: len(req1_msgs)]] == [
            str(getattr(m, "content", "")) for m in req1_msgs
        ]
        mcp_notes_t2 = [
            m for m in req2_msgs if isinstance(m, UserMessage) and "Connected MCP connectors" in str(m.content)
        ]
        assert len(mcp_notes_t2) == 1

        # Hot-add github MCP server -> reload -> Turn 3 sees updated MCP summary WITHOUT mutating prior turns or tools!
        agent_paths.mcp_config_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "notion": {"transport": "stdio", "command": "echo", "args": ["stub"], "prefix": "notion"},
                        "github": {"transport": "stdio", "command": "echo", "args": ["stub"], "prefix": "github"},
                    }
                }
            ),
            encoding="utf-8",
        )
        await rt.reload_extensions()
        await rt.prompt("帮我查一下 GitHub")
        req3_msgs = list(seen_requests[2].messages)
        req3_tool_names = [t.name for t in seen_requests[2].tools]
        # Router tools array & system prompt did not gain MCP schemas -> 0 KV cache bust!
        assert req3_tool_names == req1_tool_names
        assert [str(getattr(m, "content", "")) for m in req3_msgs[: len(req2_msgs)]] == [
            str(getattr(m, "content", "")) for m in req2_msgs
        ]
        assert any(
            isinstance(m, UserMessage) and "github" in str(m.content) and "Connected MCP connectors" in str(m.content)
            for m in req3_msgs[len(req2_msgs) :]
        )
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_general_worker_capabilities_mcp_filtering_approval_tag_and_continuation(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    agent_paths.mcp_config_path.parent.mkdir(parents=True, exist_ok=True)
    agent_paths.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {"transport": "stdio", "command": "echo", "args": ["stub"], "prefix": "notion"},
                    "github": {"transport": "stdio", "command": "echo", "args": ["stub"], "prefix": "github"},
                }
            }
        ),
        encoding="utf-8",
    )

    @asynccontextmanager
    async def _fake_connector(cfg: MCPServerConfig):
        yield [_fake_mcp_tool(f"{cfg.prefix}_query")]

    worker_tools_seen: list[set[str]] = []
    worker_msg_counts: list[int] = []
    approval_titles: list[str] = []
    sub_events: list[SubagentEvent] = []

    class _WorkerScenarioProvider:
        def __init__(self) -> None:
            self._worker_calls = 0

        async def stream(self, request: Any, cancel: Any = None) -> Any:
            msgs = list(getattr(request, "messages", []) or [])
            sys_prompt = str(getattr(request, "system_prompt", "") or "")
            tools = list(getattr(request, "tools", []) or [])
            if not sys_prompt and msgs and isinstance(msgs[0], SystemMessage):
                sys_prompt = str(msgs[0].content)

            if "isolated execution Worker" in sys_prompt:
                self._worker_calls += 1
                worker_tools_seen.append({t.name for t in tools})
                non_sys = [m for m in msgs if not isinstance(m, SystemMessage)]
                worker_msg_counts.append(len(non_sys))
                if self._worker_calls == 1:
                    # Call the Notion MCP tool to verify approval tagging + MCP execution inside Worker
                    yield ModelEvent.done(
                        AssistantMessage(
                            [ToolCall("mc1", "notion_query", {"q": "2026 roadmap"})],
                            stop_reason="tool_use",
                        )
                    )
                    return
                if self._worker_calls == 2:
                    yield ModelEvent.done(
                        AssistantMessage.text("Notion 查完了，截图已保存 art_0123456789abcdef。")
                    )
                    return
                # Continued Worker call sees previous conversation history!
                yield ModelEvent.done(AssistantMessage.text(f"续跑完成，共看到 {len(non_sys)} 条历史消息。"))
                return

            yield ModelEvent.done(AssistantMessage.text("router ok"))

    rt = AgentRuntime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=_WorkerScenarioProvider(),
        model="mock-model",
        allow_shell=True,
        permission_mode="default",
        tool_role="chief_router",
        mcp_connector=_fake_connector,
    )

    async def _approve(req: ApprovalRequest) -> str:
        approval_titles.append(req.detail_title)
        return "allow_once"

    rt.set_approval_handler(_approve)
    rt.subscribe_subagent(sub_events.append)

    try:
        await rt.ensure_extensions_setup()
        run_worker_tool = next(t for t in rt._tools if t.name == "run_worker")

        # 1. Dispatch Worker targeting ONLY "notion" MCP server
        raw_res = await run_worker_tool.execute(
            {
                "tasks": [
                    {
                        "title": "查 Notion 路线图",
                        "prompt": "用 notion_query 查 2026 roadmap",
                        "mcp_servers": ["notion"],
                    }
                ]
            },
            None,
        )
        raw_res_text = raw_res if isinstance(raw_res, str) else str(raw_res.content[0].text)
        parsed = json.loads(raw_res_text)
        assert len(parsed) == 1
        row = parsed[0]
        assert row["status"] == "done"
        assert row["worker_id"].startswith("wrk_")
        assert row["artifact_ids"] == ["art_0123456789abcdef"]
        assert "Notion 查完了" in row["result"]

        # Verify Worker tools: full execution + ONLY notion MCP, ZERO forbidden recursion/email tools
        seen = worker_tools_seen[0]
        assert {"read", "glob", "grep", "write", "edit", "bash", "web_fetch", "browser_run", "share_image", "read_skill", "notion_query"}.issubset(
            seen
        )
        assert "github_query" not in seen
        assert seen.isdisjoint(WORKER_FORBIDDEN_TOOLS)

        # Verify approval card tagged with Worker identity
        assert len(approval_titles) == 1
        assert approval_titles[0].startswith("[Worker #1: 查 Notion 路线图]")

        # Verify live SubagentEvent stream fired started -> tool_start -> tool_end -> finished
        kinds = [e.kind for e in sub_events]
        assert "started" in kinds and "tool_start" in kinds and "tool_end" in kinds and "finished" in kinds

        # 2. Continue the same Worker via continue_worker_id -> preserves prior context!
        raw_cont = await run_worker_tool.execute(
            {
                "tasks": [
                    {
                        "title": "追问 Notion 细节",
                        "prompt": "顺便总结成三点",
                        "continue_worker_id": row["worker_id"],
                    }
                ]
            },
            None,
        )
        raw_cont_text = raw_cont if isinstance(raw_cont, str) else str(raw_cont.content[0].text)
        cont_parsed = json.loads(raw_cont_text)
        assert cont_parsed[0]["status"] == "done"
        assert cont_parsed[0]["worker_id"] == row["worker_id"]
        # Prior turn had [User, Assistant(ToolCall), ToolResult, Assistant(final)] + new [User] = 5 messages
        assert worker_msg_counts[-1] >= 5

        # Duplicate continue_worker_id in one batch is rejected cleanly
        with pytest.raises(ValueError, match="Duplicate continue_worker_id"):
            await run_worker_tool.execute(
                {
                    "tasks": [
                        {"title": "A", "prompt": "p1", "continue_worker_id": row["worker_id"]},
                        {"title": "B", "prompt": "p2", "continue_worker_id": row["worker_id"]},
                    ]
                },
                None,
            )
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_browser_run_shared_lock_serializes_router_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "ego-browser.exe"
    fake_bin.write_text("stub", encoding="utf-8")

    fake_status = BrowserStatus(
        adapter="ego_lite",
        display_name="Ego Lite",
        installed=True,
        connected=True,
        skill_name="ego-browser",
        skill_path=str(tmp_path),
        binary_path=str(fake_bin),
        install_url="https://example.com",
        hint="",
    )

    in_flight = 0
    peak_in_flight = 0

    class _FakeStdin:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStdout:
        def __init__(self, payload: bytes) -> None:
            self._buf = payload

        async def read(self, _n: int = -1) -> bytes:
            out = self._buf
            self._buf = b""
            return out

    class _FakeProc:
        def __init__(self, label: str) -> None:
            self.pid = 99999
            self.returncode = 0
            self.stdin = _FakeStdin()
            self.stdout = _FakeStdout(f"ok:{label}\n".encode("utf-8"))

        async def wait(self) -> int:
            nonlocal in_flight
            await asyncio.sleep(0.08)
            in_flight -= 1
            return 0

    async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
        nonlocal in_flight, peak_in_flight
        del args, kwargs
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        return _FakeProc("run")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("personal_agent.browser.tools._windows_job", lambda _pid: (lambda _term: None))

    reg = BrowserRegistry()
    gate = PermissionGate(mode="turbo")
    router_tools = create_browser_tools(
        registry=reg,
        get_config=lambda: BrowserConfig(adapter="ego_lite", skill_path=str(tmp_path)),
        on_connect=lambda _cfg: fake_status,
        on_disconnect=lambda: fake_status,
        permission_gate=gate,
        include_manage_tool=True,
        include_run_tool=True,
        cwd=tmp_path,
        get_status=lambda **_kw: fake_status,
    )
    worker_tools = create_browser_tools(
        registry=reg,
        get_config=lambda: BrowserConfig(adapter="ego_lite", skill_path=str(tmp_path)),
        on_connect=lambda _cfg: fake_status,
        on_disconnect=lambda: fake_status,
        permission_gate=gate,
        include_manage_tool=False,
        include_run_tool=True,
        cwd=tmp_path,
        get_status=lambda **_kw: fake_status,
    )
    assert [t.name for t in worker_tools] == ["browser_run"]
    router_browser_run = next(t for t in router_tools if t.name == "browser_run")
    worker_browser_run = worker_tools[0]

    res1, res2 = await asyncio.gather(
        router_browser_run.execute({"script": "console.log('a')"}, None),
        worker_browser_run.execute({"script": "console.log('b')"}, None),
    )
    res1_text = res1 if isinstance(res1, str) else str(res1.content[0].text)
    res2_text = res2 if isinstance(res2, str) else str(res2.content[0].text)
    assert "exit_code=0" in res1_text
    assert "exit_code=0" in res2_text
    assert peak_in_flight == 1  # Strictly serialized via shared per-loop mutex!


def test_turn_event_tracker_formats_worker_compacted_and_tool_events() -> None:
    emitted: list[tuple[str, dict[str, Any]]] = []
    statuses: list[str] = []
    tracker = TurnEventTracker(
        emit=lambda name, payload: emitted.append((name, payload)),
        event_prefix="bot_",
        on_status=statuses.append,
    )
    tracker.on_subagent(
        SubagentEvent(
            subagent_index=1,
            task_id="wrk_abc123",
            run_id="wrk_abc123",
            attempt=1,
            title="调研任务",
            kind="tool_start",
            text="browser_run(script)",
        )
    )
    tracker.on_subagent(
        SubagentEvent(
            subagent_index=1,
            task_id="wrk_abc123",
            run_id="wrk_abc123",
            attempt=1,
            title="调研任务",
            kind="compacted",
            text="上下文压缩 #1（205.0k → 14.2k tokens）",
            status="compacted",
        )
    )
    assert [name for name, _ in emitted] == ["bot_subagent_event", "bot_subagent_event"]
    assert emitted[1][1]["kind"] == "compacted"
    assert "Worker #1" in statuses[0]
    assert "压缩上下文" in statuses[1]


@pytest.mark.asyncio
async def test_worker_prompt_shares_static_prefix_and_isolates_read_images_and_failure_reasons(
    tmp_path: Path,
) -> None:
    """Workers share an identical static system prompt (KV cache), ignore `read` image IDs, and surface stop reasons."""
    from personal_agent.orchestrator.worker_tool import _collect_artifact_ids, create_general_worker_tool

    # 1. _collect_artifact_ids ignores `read` tool results, keeps `share_image`, and deduplicates same-source overwrites
    msgs = [
        ToolResultMessage(
            call_id="c1",
            name="read",
            content=[TextContent("# Image: resume.png (image/png, 268 KB, artifact_id=art_bab17b7eb593576c)")],
        ),
        ToolResultMessage(
            call_id="c2",
            name="share_image",
            content=[
                TextContent(
                    "Shared image for inline Desktop preview: artifact_id=art_aaac893f8d1b8309 "
                    "(source=shots/page.png, mime=image/png, bytes=1000)."
                )
            ],
        ),
        ToolResultMessage(
            call_id="c3",
            name="share_image",
            content=[
                TextContent(
                    "Shared image for inline Desktop preview: artifact_id=art_1111222233334444 "
                    "(source=shots/page.png, mime=image/png, bytes=2000)."
                )
            ],
        ),
        ToolResultMessage(
            call_id="c4",
            name="share_image",
            content=[
                TextContent(
                    "Shared image for inline Desktop preview: artifact_id=art_5555666677778888 "
                    "(source=shots/other.png, mime=image/png, bytes=1500)."
                )
            ],
        ),
    ]
    assert _collect_artifact_ids(msgs, "Replaced art_aaac893f8d1b8309 with art_1111222233334444.") == [
        "art_1111222233334444",
        "art_5555666677778888",
    ]
    assert _collect_artifact_ids(msgs[:1], "Scanned files.") == []

    # 1b. chief_router downgrades cleanly to read-only verifier under plan mode (no run_worker / send_email)
    plan_rt = AgentRuntime(
        cwd=tmp_path,
        paths=AgentPaths(home=tmp_path / "pa-plan"),
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=True,
        permission_mode="plan",
        tool_role="chief_router",
    )
    try:
        assert plan_rt.effective_tool_role == "verifier"
        plan_tool_names = {t.name for t in plan_rt._tools}
        assert "run_worker" not in plan_tool_names
        assert "dispatch_coding_task" not in plan_tool_names
        assert "send_email" not in plan_tool_names
        assert "read" in plan_tool_names
        assert "search_emails" in plan_tool_names
    finally:
        plan_rt.store.close()

    # 2. Concurrent Workers share identical static system_prompt (OS/Shell included; dynamic title in user prompt)
    seen_system_prompts: list[str] = []
    seen_user_prompts: list[str] = []

    class _InspectPromptProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            sys_p = str(getattr(request, "system_prompt", "") or "")
            msgs_req = list(getattr(request, "messages", []) or [])
            if not sys_p and msgs_req and type(msgs_req[0]).__name__ == "SystemMessage":
                sys_p = str(getattr(msgs_req[0], "content", "") or "")
            seen_system_prompts.append(sys_p)
            seen_user_prompts.append(str(getattr(msgs_req[-1], "content", "")))
            yield ModelEvent.done(AssistantMessage.text("ok"))

    seq = 0

    def _next_idx() -> int:
        nonlocal seq
        seq += 1
        return seq

    @tool
    async def dummy_read(path: str) -> str:
        return f"read:{path}"

    run_worker_tool = create_general_worker_tool(
        cwd=tmp_path,
        get_provider_and_model=lambda: (_InspectPromptProvider(), "mock", "off"),
        next_subagent_index=_next_idx,
        on_subagent_event=lambda _ev: None,
        build_worker_tools=lambda _gate, _mcp: [dummy_read],
    )
    raw = await run_worker_tool.execute(
        {
            "tasks": [
                {"title": "任务甲", "prompt": "查 A"},
                {"title": "任务乙", "prompt": "查 B"},
            ]
        },
        None,
    )
    rows = json.loads(raw)
    assert all(r["status"] == "done" for r in rows)
    assert len(seen_system_prompts) == 2
    assert seen_system_prompts[0] == seen_system_prompts[1]
    assert "OS / Shell:" in seen_system_prompts[0]
    assert "任务甲" not in seen_system_prompts[0]
    assert any("[Task: 任务甲]" in u for u in seen_user_prompts)
    assert any("[Task: 任务乙]" in u for u in seen_user_prompts)

    # 3. Worker hitting max_model_requests=1 mid-narration preserves failure reason AND drops artifact_ids
    class _OverLimitProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            yield ModelEvent.done(
                AssistantMessage(
                    [
                        TextContent("Two more precision fixes."),
                        ToolCall("tc_over", "dummy_read", {"path": "x.md"}),
                    ],
                    stop_reason="tool_use",
                )
            )

    limited_worker = create_general_worker_tool(
        cwd=tmp_path,
        get_provider_and_model=lambda: (_OverLimitProvider(), "mock", "off"),
        next_subagent_index=_next_idx,
        on_subagent_event=lambda _ev: None,
        build_worker_tools=lambda _gate, _mcp: [dummy_read],
        max_model_requests=1,
    )
    raw_fail = await limited_worker.execute(
        {"tasks": [{"title": "刷步测试", "prompt": "无限改报告"}]},
        None,
    )
    fail_row = json.loads(raw_fail)[0]
    assert fail_row["status"] == "failed"
    assert fail_row["artifact_ids"] == []
    assert "[Worker stopped early (" in fail_row["result"]
    assert "Two more precision fixes." in fail_row["result"]

    # 4. TurnEventTracker filters run_worker tool_end artifact_ids strictly to status=="done" rows
    from pi_python import Event as PiEvent

    emitted: list[tuple[str, dict[str, Any]]] = []
    tracker = TurnEventTracker(emit=lambda name, payload: emitted.append((name, payload)))
    payload_json = json.dumps(
        [
            {"worker_id": "wrk_1", "status": "failed", "artifact_ids": ["art_bab17b7eb593576c"], "result": "fail"},
            {"worker_id": "wrk_2", "status": "done", "artifact_ids": ["art_abcdef0123456789"], "result": "ok"},
        ]
    )
    tracker.on_agent_event(
        PiEvent(
            run_id="r1",
            turn_id="t1",
            sequence=1,
            type="tool_execution_end",
            data={
                "tool_name": "run_worker",
                "is_error": False,
                "result": {"content": [{"type": "text", "text": payload_json}]},
            },
        )
    )
    tool_ends = [p for ev, p in emitted if ev == "tool_end"]
    assert len(tool_ends) == 1
    assert tool_ends[0]["artifact_ids"] == ["art_abcdef0123456789"]
