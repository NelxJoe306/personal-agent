from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pi_python import AssistantMessage, ModelEvent, ScriptedProvider, ToolCall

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
    assert "不要为此去 grep 仓库源码" in prompt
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
async def test_orchestrator_worker_runs_multiple_worktree_tasks_concurrently(
    tmp_path: Path, init_git_repo: Any
) -> None:
    """OrchestratorWorker.run_forever() executes up to max_concurrency tasks simultaneously."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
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

