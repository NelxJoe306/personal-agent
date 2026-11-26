from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pi_python import AssistantMessage, ScriptedProvider, TextContent, ThinkingContent, ToolCall
from textual.widgets import Collapsible, Input, Markdown, Static

from personal_agent.orchestrator import (
    AcceptanceCheck,
    AcceptanceCriteria,
    CodingExecResult,
    OrchestratorStore,
    OrchestratorWorker,
    SubprocessCodingExecutor,
    TaskSpec,
    WorktreeHandle,
)
from personal_agent.orchestrator.executor import EVENT_LINE_PREFIX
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


@pytest.mark.asyncio
async def test_tui_folds_turn_thoughts_and_tools_into_single_collapsible_group(tmp_path: Path) -> None:
    """All thoughts and tool calls of a turn collapse into ONE default-collapsed .activity-group."""
    provider = ScriptedProvider(
        [
            AssistantMessage(
                [
                    ThinkingContent(thinking="First, create alpha.txt."),
                    ToolCall("call-1", "write", {"path": "alpha.txt", "content": "one"}),
                ],
                stop_reason="tool_use",
            ),
            AssistantMessage(
                [
                    ThinkingContent(thinking="Second, create beta.txt."),
                    ToolCall("call-2", "write", {"path": "beta.txt", "content": "two"}),
                ],
                stop_reason="tool_use",
            ),
            AssistantMessage(
                [
                    ThinkingContent(thinking="All files written, summarize."),
                    TextContent(text="两个文件已全部写入完成。"),
                ],
                stop_reason="stop",
            ),
        ]
    )
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="mock")
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(120, 36)) as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "请写入 alpha.txt 和 beta.txt"
        await pilot.press("enter")
        await pilot.pause(0.4)

        assert (tmp_path / "alpha.txt").read_text(encoding="utf-8") == "one"
        assert (tmp_path / "beta.txt").read_text(encoding="utf-8") == "two"

        groups = list(app.query(".activity-group"))
        assert len(groups) == 1
        group = groups[0]
        assert isinstance(group, Collapsible)
        assert group.collapsed is True
        assert "Worked for" in group.title
        assert "2 tools" in group.title

        # Thoughts and tool cards live inside the single collapsed group, not flat in #transcript
        nested_tools = list(group.query(".tool-card"))
        nested_thoughts = list(group.query(".thinking-box"))
        assert len(nested_tools) == 2
        assert len(nested_thoughts) >= 1
        assert len(list(app.query(Markdown))) >= 1

        # Ctrl+O toggles the unified activity group open and closed
        await pilot.press("ctrl+o")
        await pilot.pause(0.1)
        assert group.collapsed is False
        await pilot.press("ctrl+o")
        await pilot.pause(0.1)
        assert group.collapsed is True

        # Replaying the persisted session also groups thoughts & tools into one collapsed activity-group
        session_id = runtime.session.id
        await app._clear_transcript_widgets()
        messages = runtime.store.load_messages(session_id)
        app._render_messages(messages)
        await pilot.pause(0.1)

        replayed_groups = list(app.query(".activity-group"))
        assert len(replayed_groups) == 1
        assert isinstance(replayed_groups[0], Collapsible)
        assert replayed_groups[0].collapsed is True
        assert "2 tools" in replayed_groups[0].title


class _FakeStreamingExecutor:
    """Fake CodingExecutor that emits thinking_delta + tool events and writes a target file."""

    async def execute(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        prompt: str,
        *,
        timeout_seconds: int = 300,
        on_event: Any = None,
    ) -> CodingExecResult:
        del run, prompt, timeout_seconds
        if on_event is not None:
            on_event({"type": "thinking_delta", "delta": f"Planning {task.spec.title}...\n"})
            on_event({"type": "thinking_delta", "delta": "Editing workspace file cleanly."})
            on_event({"type": "tool_start", "tool_name": "write", "short_arg": task.spec.scope_paths[0]})
            on_event({"type": "tool_end", "tool_name": "write", "is_error": False})
        target = handle.path / task.spec.scope_paths[0]
        target.write_text(f"done:{task.spec.title}\n", encoding="utf-8")
        return CodingExecResult(exit_code=0, output="ok", timed_out=False)


@pytest.mark.asyncio
async def test_tui_renders_numbered_subagent_cards_with_live_thinking_without_polluting_parent(
    tmp_path: Path,
) -> None:
    """Background subagents render as collapsed Subagent #1, #2 cards with streamed thinking & zero parent leakage."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(cwd=repo, paths=paths, provider=ScriptedProvider([]), model="mock")

    worker = OrchestratorWorker(
        store=runtime.orchestrator_store,
        executor=_FakeStreamingExecutor(),
        worker_id="test-worker",
        poll_interval_seconds=0.05,
    )
    runtime._orchestrator_worker = worker
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(120, 36)) as pilot:
        runtime.ensure_orchestrator_running()

        t1 = runtime.orchestrator_store.create_task(
            spec=TaskSpec(
                title="Add alpha module",
                goal="Create alpha.txt",
                repo_path=str(repo),
                scope_paths=("alpha.txt",),
                base_ref="HEAD",
            ),
            acceptance=AcceptanceCriteria(
                checks=(AcceptanceCheck(name="check-alpha", command="python -c \"assert open('alpha.txt').read()\""),),
                required_artifacts=("alpha.txt",),
            ),
            auto_plan_done=True,
        )
        t2 = runtime.orchestrator_store.create_task(
            spec=TaskSpec(
                title="Add beta module",
                goal="Create beta.txt",
                repo_path=str(repo),
                scope_paths=("beta.txt",),
                base_ref="HEAD",
            ),
            acceptance=AcceptanceCriteria(
                checks=(AcceptanceCheck(name="check-beta", command="python -c \"assert open('beta.txt').read()\""),),
                required_artifacts=("beta.txt",),
            ),
            auto_plan_done=True,
        )

        # Wait until both tasks reach terminal state
        for _ in range(120):
            r1 = runtime.orchestrator_store.get_task(t1.id)
            r2 = runtime.orchestrator_store.get_task(t2.id)
            if r1 is not None and r2 is not None and r1.status.value == "done" and r2.status.value == "done":
                break
            await asyncio.sleep(0.05)
        await pilot.pause(0.2)

        r1 = runtime.orchestrator_store.get_task(t1.id)
        r2 = runtime.orchestrator_store.get_task(t2.id)
        assert r1 is not None and r1.status.value == "done"
        assert r2 is not None and r2.status.value == "done"

        cards = list(app.query(".subagent-card"))
        assert len(cards) == 2
        # Subagent cards are folded inside the collapsed .activity-group container
        groups = list(app.query(".activity-group"))
        assert len(groups) == 1
        assert isinstance(groups[0], Collapsible)
        assert groups[0].collapsed is True
        assert "2 subagents" in groups[0].title
        assert len(list(groups[0].query(".subagent-card"))) == 2
        c1, c2 = cards[0], cards[1]
        assert isinstance(c1, Collapsible) and isinstance(c2, Collapsible)
        assert c1.collapsed is True
        assert c2.collapsed is True
        assert "Subagent #1" in c1.title and "Add alpha module" in c1.title
        assert "Subagent #2" in c2.title and "Add beta module" in c2.title

        # Expanding Subagent #1 exposes its streamed thinking & tool steps
        thinking_1 = str(c1.query_one(".subagent-thinking", Static).render())
        steps_1 = str(c1.query_one(".subagent-steps", Static).render())
        assert "Planning Add alpha module" in thinking_1
        assert "Editing workspace file cleanly." in thinking_1
        assert "write(alpha.txt)" in steps_1
        assert "verifier" in steps_1.lower()

        thinking_2 = str(c2.query_one(".subagent-thinking", Static).render())
        assert "Planning Add beta module" in thinking_2

        # Parent Agent SQLite conversation ledger MUST remain completely unpolluted
        assert runtime.store.load_messages(runtime.session.id) == []

        await runtime.aclose()


@pytest.mark.asyncio
async def test_subprocess_executor_streams_pa_events_from_stderr_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SubprocessCodingExecutor parses __PA_EVENT__: lines in real time while preserving stdout & normal stderr."""
    executor = SubprocessCodingExecutor(agent_home=tmp_path / "home")
    handle = WorktreeHandle(
        task_id="task-1",
        run_id="run-1",
        attempt=1,
        path=tmp_path,
        branch="pa/task-1/run-1",
        base_ref="HEAD",
        base_commit="0" * 40,
    )
    cmd = executor.build_command(handle, emit_events=True)
    assert "--emit-events" in cmd
    assert "--role" in cmd and "coding_worker" in cmd

    helper_script = tmp_path / "emit_worker.py"
    helper_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "prompt = sys.stdin.read()",
                f"prefix = {EVENT_LINE_PREFIX!r}",
                "sys.stderr.write(prefix + json.dumps({'type': 'thinking_delta', 'delta': 'step 1'}) + '\\n')",
                "sys.stderr.write('regular stderr line\\n')",
                "sys.stderr.write(prefix + json.dumps({'type': 'tool_start', 'tool_name': 'read', 'short_arg': 'a.py'}) + '\\n')",
                "sys.stderr.flush()",
                "sys.stdout.write('FINAL_OUT:' + prompt.strip() + '\\n')",
                "sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        executor,
        "build_command",
        lambda _h, *, emit_events=True: [sys.executable, str(helper_script)],
    )

    received: list[dict[str, Any]] = []
    store = OrchestratorStore(tmp_path / "orch.db")
    store.create_task(
        spec=TaskSpec(title="t", goal="g", repo_path=str(tmp_path)),
        acceptance=AcceptanceCriteria(required_artifacts=("a.txt",)),
        auto_plan_done=True,
    )
    claimed = store.claim_next_run(worker_id="w1")
    assert claimed is not None
    fake_task, fake_run = claimed

    res = await executor.execute(fake_task, fake_run, handle, "hello-worker", on_event=received.append)
    assert res.exit_code == 0
    assert res.timed_out is False
    assert "FINAL_OUT:hello-worker" in res.output
    assert "regular stderr line" in res.output
    assert EVENT_LINE_PREFIX not in res.output
    assert received == [
        {"type": "thinking_delta", "delta": "step 1"},
        {"type": "tool_start", "tool_name": "read", "short_arg": "a.py"},
    ]


@pytest.mark.asyncio
async def test_subprocess_executor_handles_oversized_stderr_line_above_64kib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #21 fix #1: >64 KiB stderr line must not trigger StreamReader.readline() ValueError or leak process."""
    executor = SubprocessCodingExecutor(agent_home=tmp_path / "home")
    handle = WorktreeHandle(
        task_id="task-big",
        run_id="run-big",
        attempt=1,
        path=tmp_path,
        branch="pa/task-big/run-big",
        base_ref="HEAD",
        base_commit="0" * 40,
    )
    helper_script = tmp_path / "big_stderr_worker.py"
    helper_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "sys.stdin.read()",
                f"prefix = {EVENT_LINE_PREFIX!r}",
                "sys.stderr.write('X' * 120_000 + '\\n')",
                "sys.stderr.write(prefix + json.dumps({'type': 'thinking_delta', 'delta': 'after-big-line'}) + '\\n')",
                "sys.stderr.flush()",
                "sys.stdout.write('OK_DONE\\n')",
                "sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        executor,
        "build_command",
        lambda _h, *, emit_events=True: [sys.executable, str(helper_script)],
    )
    store = OrchestratorStore(tmp_path / "orch-big.db")
    store.create_task(
        spec=TaskSpec(title="big", goal="g", repo_path=str(tmp_path)),
        acceptance=AcceptanceCriteria(required_artifacts=("a.txt",)),
        auto_plan_done=True,
    )
    claimed = store.claim_next_run(worker_id="w1")
    assert claimed is not None
    fake_task, fake_run = claimed

    received: list[dict[str, Any]] = []
    res = await executor.execute(fake_task, fake_run, handle, "go", on_event=received.append)
    assert res.exit_code == 0
    assert "OK_DONE" in res.output
    assert "oversized stderr line truncated" in res.output
    assert received == [{"type": "thinking_delta", "delta": "after-big-line"}]


@pytest.mark.asyncio
async def test_rework_emits_rework_status_redacts_cli_events_and_flushes_on_expand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """PR #21 fixes #2, #3, #4: rework status != 'running', secret redaction in _emit_print_event, deferred TUI flush."""
    from pi_python import Event
    from personal_agent.cli import _emit_print_event
    from personal_agent.orchestrator import SubagentEvent

    # Fix #3: _emit_print_event redacts secrets in short_arg
    _emit_print_event(
        Event(
            type="tool_execution_start",
            run_id="r1",
            turn_id="t1",
            sequence=1,
            data={
                "tool_name": "bash",
                "arguments": {"command": "curl -H 'Authorization: Bearer sk-1234567890abcdef1234' https://api.test"},
            },
        )
    )
    err_out = capsys.readouterr().err
    assert EVENT_LINE_PREFIX in err_out
    assert "sk-1234567890abcdef1234" not in err_out

    # Fix #2: Failing attempt with rework budget emits status='rework', NOT 'running'
    repo = tmp_path / "repo-rework"
    _init_git_repo(repo)
    store = OrchestratorStore(tmp_path / "orch-rework.db")
    store.create_task(
        spec=TaskSpec(
            title="Rework task",
            goal="Fail first attempt",
            repo_path=str(repo),
            scope_paths=("out.txt",),
            max_attempts=2,
        ),
        acceptance=AcceptanceCriteria(required_artifacts=("out.txt",)),
        auto_plan_done=True,
    )

    class _FailOnceExecutor:
        async def execute(self, *args: Any, **kwargs: Any) -> CodingExecResult:
            return CodingExecResult(exit_code=1, output="boom", timed_out=False)

    events: list[SubagentEvent] = []
    worker = OrchestratorWorker(
        worker_id="w-rework",
        store=store,
        executor=_FailOnceExecutor(),
        on_subagent_event=events.append,
    )
    outcome = await worker.run_once()
    assert outcome is not None
    finished_events = [e for e in events if e.kind == "finished"]
    assert len(finished_events) == 1
    assert finished_events[0].status == "rework"

    # Fix #4: Collapsed subagent card defers thinking DOM redraw until expanded (or finished)
    paths = AgentPaths(home=tmp_path / "pa-home-throttle")
    runtime = AgentRuntime(cwd=repo, paths=paths, provider=ScriptedProvider([]), model="mock")
    app = PersonalAgentApp(runtime)
    async with app.run_test(size=(120, 36)) as pilot:
        app._on_subagent_event(
            SubagentEvent(subagent_index=1, task_id="t1", run_id="r1", attempt=1, title="Demo", kind="started")
        )
        app._on_subagent_event(
            SubagentEvent(
                subagent_index=1,
                task_id="t1",
                run_id="r1",
                attempt=1,
                title="Demo",
                kind="thinking_delta",
                text="deep reasoning...",
            )
        )
        await pilot.pause(0.05)
        state = app._subagent_cards[1]
        assert state.card.collapsed is True
        assert state.thinking_dirty is True
        assert "waiting for thoughts" in str(state.thinking_widget.render())

        # Expanding the card immediately flushes buffered thinking text
        state.card.collapsed = False
        await pilot.pause(0.05)
        assert state.thinking_dirty is False
        assert "deep reasoning..." in str(state.thinking_widget.render())

        # PR #25 fix: finishing a standalone background subagent stops the activity timer so idle time is NOT counted
        app._on_subagent_event(
            SubagentEvent(
                subagent_index=1,
                task_id="t1",
                run_id="r1",
                attempt=1,
                title="Demo",
                kind="finished",
                status="done",
            )
        )
        await pilot.pause(0.05)
        assert app._active_activity_started_at is None
        title_at_finish = app._active_activity_group.title  # type: ignore[union-attr]
        # Simulate long idle time before next prompt finalizes the previous group
        await asyncio.sleep(0.25)
        app._finalize_activity_group()
        assert app._last_activity_group is not None
        assert app._last_activity_group.title == title_at_finish


