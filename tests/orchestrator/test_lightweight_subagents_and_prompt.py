from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pi_python import AssistantMessage, ModelEvent, ScriptedProvider, TextContent, ThinkingContent, ToolCall
from textual.widgets import Collapsible, Input, Static

from personal_agent.orchestrator import (
    AcceptanceCheck,
    AcceptanceCriteria,
    CodingExecResult,
    OrchestratorStore,
    OrchestratorWorker,
    TaskSpec,
    WorktreeHandle,
)
from personal_agent.orchestrator.models import RunRecord, TaskRecord
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.tui import PersonalAgentApp


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_system_prompt_includes_os_subagent_ui_channel_and_role_isolation(tmp_path: Path) -> None:
    """System prompt explicitly states OS/Shell, TUI Subagent #N streaming, two-tier subagents, and isolates worker roles."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    # Put a local skill so skills_index_prompt() is non-empty
    skill_dir = paths.skills_dir / "unslop"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: unslop\ndescription: Style guide\n---\nBody\n",
        encoding="utf-8",
    )

    rt_interactive = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock")
    prompt = rt_interactive.effective_system_prompt()
    assert "OS / Shell:" in prompt
    assert "Subagent UI & Observability" in prompt
    assert "run_subagents" in prompt
    assert "dispatch_coding_task" in prompt
    assert "without grepping repository source code" in prompt
    assert "do NOT load generic writing/style skills" in prompt

    interactive_tool_names = {name for name, _ in rt_interactive.list_tools()}
    assert "run_subagents" in interactive_tool_names
    assert "dispatch_coding_task" in interactive_tool_names

    # Coding worker & verifier MUST NOT receive run_subagents or dispatch_coding_task (zero recursion)
    rt_worker = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock", tool_role="coding_worker"
    )
    rt_verifier = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock", tool_role="verifier"
    )
    assert "run_subagents" not in {name for name, _ in rt_worker.list_tools()}
    assert "run_subagents" not in {name for name, _ in rt_verifier.list_tools()}


@pytest.mark.asyncio
async def test_run_subagents_executes_concurrently_streams_tui_cards_and_isolates_parent_context(
    tmp_path: Path,
) -> None:
    """Parent calls run_subagents with 3 tasks -> runs concurrently, renders Subagent #1..#3 cards with thinking, parent stays clean."""
    (tmp_path / "hello.txt").write_text("workspace-data\n", encoding="utf-8")

    # Track concurrent in-flight subagent calls inside a custom async provider
    active_children = 0
    max_concurrent_children = 0
    child_tool_names_seen: list[set[str]] = []

    class _ConcurrentMockProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            nonlocal active_children, max_concurrent_children
            msgs = list(getattr(request, "messages", []) or [])
            sys_prompt = str(getattr(request, "system_prompt", "") or "")
            tools = list(getattr(request, "tools", []) or [])
            if not sys_prompt and msgs and type(msgs[0]).__name__ == "SystemMessage":
                sys_prompt = str(getattr(msgs[0], "content", "") or "")

            # Parent turn 1: dispatch 3 lightweight subagents
            if "isolated lightweight read-only subagent" not in sys_prompt:
                has_tool_result = any(type(m).__name__ == "ToolResultMessage" for m in msgs)
                if not has_tool_result:
                    msg = AssistantMessage(
                        [
                            ToolCall(
                                "call-sub",
                                "run_subagents",
                                {
                                    "tasks": [
                                        {"title": "Cat 1", "prompt": "Say meow 1 in thinking"},
                                        {"title": "Cat 2", "prompt": "Say meow 2 in thinking"},
                                        {"title": "Cat 3", "prompt": "Say meow 3 in thinking"},
                                    ]
                                },
                            )
                        ],
                        stop_reason="tool_use",
                    )
                else:
                    msg = AssistantMessage.text("3 个轻量并发子 Agent 已完成。")
                yield ModelEvent.done(msg)
                return

            # Child subagent call: prove concurrent overlap & read-only tools only
            child_tool_names_seen.append({t.name for t in tools})
            active_children += 1
            max_concurrent_children = max(max_concurrent_children, active_children)
            try:
                await asyncio.sleep(0.08)
                user_text = str(getattr(msgs[-1], "content", ""))
                thinking_secret = f"SUBAGENT_PRIVATE_THOUGHT: 你好喵 ({user_text})"
                msg = AssistantMessage(
                    [
                        ThinkingContent(thinking=thinking_secret),
                        TextContent(text=f"Compact reply for {user_text}"),
                    ],
                    stop_reason="stop",
                )
                yield ModelEvent.done(msg)
            finally:
                active_children -= 1

    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=_ConcurrentMockProvider(), model="mock")
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(120, 36)) as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "请派发 3 个子 agent 跟我说你好喵"
        await pilot.press("enter")
        await pilot.pause(0.05)
        async with asyncio.timeout(10):
            await app.workers.wait_for_complete()
        await pilot.pause(0.1)

        # True concurrency proven (all 3 overlapped)
        assert max_concurrent_children >= 2

        # Every child had strictly read-only tools (no write/edit/bash/run_subagents/dispatch_coding_task)
        assert len(child_tool_names_seen) == 3
        for tset in child_tool_names_seen:
            assert tset <= {"read", "glob", "grep"}
            assert "write" not in tset and "bash" not in tset and "run_subagents" not in tset

        # TUI shows 3 default-collapsed numbered Subagent #1..#3 cards with their thinking
        cards = list(app.query(".subagent-card"))
        assert len(cards) == 3
        for idx, card in enumerate(cards, start=1):
            assert isinstance(card, Collapsible)
            assert card.collapsed is True
            assert f"Subagent #{idx}" in card.title
            thinking_rendered = str(card.query_one(".subagent-thinking", Static).render())
            assert "SUBAGENT_PRIVATE_THOUGHT: 你好喵" in thinking_rendered

        # Parent tool result MUST NOT leak child's raw thinking text into parent LLM context
        parent_msgs = runtime.store.load_messages(runtime.session.id)
        tool_results = [m for m in parent_msgs if type(m).__name__ == "ToolResultMessage"]
        assert len(tool_results) == 1
        tool_text = "".join(getattr(b, "text", "") for b in tool_results[0].content)
        parsed = json.loads(tool_text)
        assert [row["subagent"] for row in parsed] == [1, 2, 3]
        assert "SUBAGENT_PRIVATE_THOUGHT" not in tool_text


@pytest.mark.asyncio
async def test_orchestrator_worker_runs_multiple_worktree_tasks_concurrently(tmp_path: Path) -> None:
    """OrchestratorWorker.run_forever() executes up to max_concurrency tasks simultaneously."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = OrchestratorStore(tmp_path / "orch.db")

    for i in (1, 2):
        store.create_task(
            spec=TaskSpec(
                title=f"Parallel job {i}",
                goal=f"Write file_{i}.txt",
                repo_path=str(repo),
                scope_paths=(f"file_{i}.txt",),
            ),
            acceptance=AcceptanceCriteria(
                checks=(AcceptanceCheck(name=f"chk-{i}", command=f"python -c \"assert open('file_{i}.txt').read()\""),),
                required_artifacts=(f"file_{i}.txt",),
            ),
            auto_plan_done=True,
        )

    both_started = asyncio.Event()
    in_flight = 0
    peak_in_flight = 0

    class _BarrierExecutor:
        async def execute(
            self,
            task: TaskRecord,
            run: RunRecord,
            handle: WorktreeHandle,
            prompt: str,
            *,
            timeout_seconds: int = 300,
        ) -> CodingExecResult:
            nonlocal in_flight, peak_in_flight
            del run, prompt, timeout_seconds
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            if in_flight >= 2:
                both_started.set()
            try:
                await asyncio.wait_for(both_started.wait(), timeout=5.0)
                fname = task.spec.scope_paths[0]
                (handle.path / fname).write_text(f"ok:{fname}\n", encoding="utf-8")
                return CodingExecResult(exit_code=0, output="ok", timed_out=False)
            finally:
                in_flight -= 1

    seq = 10

    def _alloc() -> int:
        nonlocal seq
        seq += 1
        return seq

    seen_indices: list[int] = []
    worker = OrchestratorWorker(
        worker_id="w-parallel",
        store=store,
        executor=_BarrierExecutor(),
        poll_interval_seconds=0.05,
        max_concurrency=2,
        index_allocator=_alloc,
        on_subagent_event=lambda ev: seen_indices.append(ev.subagent_index) if ev.kind == "started" else None,
    )
    stop = asyncio.Event()
    loop_task = asyncio.create_task(worker.run_forever(stop))
    try:
        for _ in range(120):
            tasks = store.list_tasks(limit=10)
            if all(t.status.value == "done" for t in tasks):
                break
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        await asyncio.wait_for(loop_task, timeout=5.0)

    assert peak_in_flight == 2
    assert sorted(seen_indices) == [11, 12]
    assert all(t.status.value == "done" for t in store.list_tasks(limit=10))


@pytest.mark.asyncio
async def test_pr22_review_fixes_timeout_cancel_and_inherited_deny_rules(tmp_path: Path) -> None:
    """PR #22 fixes #1 & #2: graceful per-subagent timeout, CancelledError emits finished, and parent deny rules apply."""
    from personal_agent.orchestrator import SubagentEvent, create_lightweight_subagent_tool
    from personal_agent.permissions import PermissionGate, PermissionRules

    # 1. Partial timeout: 1 slow subagent times out cleanly without losing the fast subagent's result
    class _FastAndSlowProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            msgs = list(getattr(request, "messages", []) or [])
            prompt_text = str(getattr(msgs[-1], "content", ""))
            if "SLOW" in prompt_text:
                await asyncio.sleep(5.0)
            yield ModelEvent.done(AssistantMessage.text(f"ok:{prompt_text}"))

    events_timeout: list[SubagentEvent] = []
    seq = 0

    def _next_idx() -> int:
        nonlocal seq
        seq += 1
        return seq

    tool_timeout = create_lightweight_subagent_tool(
        cwd=tmp_path,
        private_dir=tmp_path / "home",
        get_provider_and_model=lambda: (_FastAndSlowProvider(), "mock", "off"),
        next_subagent_index=_next_idx,
        on_subagent_event=events_timeout.append,
        timeout_seconds=1.0,
    )
    raw_res = await tool_timeout.execute(
        {
            "tasks": [
                {"title": "Fast", "prompt": "FAST"},
                {"title": "Slow", "prompt": "SLOW"},
            ],
            "allow_read_tools": False,
        },
        None,
    )
    parsed = json.loads(raw_res)
    by_title = {row["title"]: row for row in parsed}
    assert by_title["Fast"]["status"] == "done"
    assert "ok:FAST" in by_title["Fast"]["result"]
    assert by_title["Slow"]["status"] == "failed"
    assert "timed out" in by_title["Slow"]["result"].lower()
    assert len([e for e in events_timeout if e.kind == "finished"]) == 2

    # 2. External cancellation (e.g. Esc abort) MUST emit kind="finished", status="cancelled"
    started_ev = asyncio.Event()

    class _HangingProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            started_ev.set()
            await asyncio.sleep(30.0)
            yield ModelEvent.done(AssistantMessage.text("never"))

    events_cancel: list[SubagentEvent] = []
    tool_cancel = create_lightweight_subagent_tool(
        cwd=tmp_path,
        private_dir=tmp_path / "home",
        get_provider_and_model=lambda: (_HangingProvider(), "mock", "off"),
        next_subagent_index=_next_idx,
        on_subagent_event=events_cancel.append,
        timeout_seconds=30.0,
    )
    running_task = asyncio.create_task(
        tool_cancel.execute({"tasks": [{"title": "Hung", "prompt": "wait"}], "allow_read_tools": False}, None)
    )
    await asyncio.wait_for(started_ev.wait(), timeout=2.0)
    running_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running_task
    finished_cancel = [e for e in events_cancel if e.kind == "finished"]
    assert len(finished_cancel) == 1
    assert finished_cancel[0].status == "cancelled"

    # 3. Inherited parent PermissionGate deny rules MUST block forbidden reads inside lightweight subagents
    secret_dir = tmp_path / "private_notes"
    secret_dir.mkdir(parents=True, exist_ok=True)
    (secret_dir / "diary.txt").write_text("TOP_SECRET_DIARY_TEXT", encoding="utf-8")

    audit_records: list[tuple[str, str, str, str]] = []
    parent_gate = PermissionGate(
        mode="default",
        rules=PermissionRules(deny=("Read(private_notes/*)",)),
        audit_callback=lambda tool_name, preview, decision, mode: audit_records.append(
            (tool_name, preview, decision, mode)
        ),
    )

    class _ReadForbiddenProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            msgs = list(getattr(request, "messages", []) or [])
            tool_results = [m for m in msgs if type(m).__name__ == "ToolResultMessage"]
            if not tool_results:
                yield ModelEvent.done(
                    AssistantMessage(
                        [ToolCall("c1", "read", {"path": "private_notes/diary.txt"})],
                        stop_reason="tool_use",
                    )
                )
            else:
                res_txt = "".join(getattr(b, "text", "") for b in tool_results[-1].content)
                yield ModelEvent.done(AssistantMessage.text(f"saw:{res_txt}"))

    tool_denied = create_lightweight_subagent_tool(
        cwd=tmp_path,
        private_dir=tmp_path / "home",
        get_provider_and_model=lambda: (_ReadForbiddenProvider(), "mock", "off"),
        next_subagent_index=_next_idx,
        on_subagent_event=lambda _ev: None,
        permission_gate=parent_gate,
    )
    denied_text = await tool_denied.execute(
        {"tasks": [{"title": "TryRead", "prompt": "read private_notes/diary.txt"}], "allow_read_tools": True},
        None,
    )
    assert "TOP_SECRET_DIARY_TEXT" not in denied_text
    assert any(t == "read" and "deny" in d for t, _p, d, _m in audit_records)

