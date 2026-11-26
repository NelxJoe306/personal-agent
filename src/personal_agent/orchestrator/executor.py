from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..sandbox import SandboxMode
from ..tools import MAX_BASH_CHARS, scrub_subprocess_env
from .models import RunRecord, TaskRecord
from .worktree import WorktreeHandle

DEFAULT_EXEC_TIMEOUT_SECONDS = 300
EVENT_LINE_PREFIX = "__PA_EVENT__:"
RawSubagentEventSink = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, slots=True)
class CodingExecResult:
    exit_code: int | None
    output: str
    timed_out: bool = False


class CodingExecutor(Protocol):
    async def execute(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        prompt: str,
        *,
        timeout_seconds: int = DEFAULT_EXEC_TIMEOUT_SECONDS,
    ) -> CodingExecResult: ...


def build_coding_worker_prompt(task: TaskRecord, handle: WorktreeHandle) -> str:
    """Build a minimal, strictly scoped worker brief (no parent chat logs; rework carries ONLY failed checks)."""
    lines: list[str] = [
        f"# Coding Task: {task.spec.title} (task={task.id}, attempt={handle.attempt}/{task.max_attempts})",
        f"- Worktree: {handle.path}",
        f"- Branch: {handle.branch} (base commit {handle.base_commit[:12]})",
        "",
        "## Goal",
        task.spec.goal,
    ]
    if task.spec.scope_paths:
        lines.append("\n## Target Scope Paths")
        lines.extend(f"- {p}" for p in task.spec.scope_paths)
    if task.spec.constraints:
        lines.append("\n## Constraints")
        lines.extend(f"- {c}" for c in task.spec.constraints)

    lines.append("\n## Acceptance Criteria (will be verified independently after you exit)")
    for chk in task.acceptance.checks:
        lines.append(f"- Check `{chk.name}`: `{chk.command}` (timeout {chk.timeout_seconds}s)")
    if task.acceptance.required_artifacts:
        lines.append("- Required files: " + ", ".join(task.acceptance.required_artifacts))

    if task.rework_feedback is not None:
        fb = task.rework_feedback
        lines.extend(
            [
                "",
                f"## Rework Feedback (prior attempt #{fb.attempt} FAILED verification — fix ONLY these failures)",
                f"- Failed checks: {', '.join(fb.failed_checks)}",
                f"- Verifier summary: {fb.verifier_summary}",
            ]
        )
        if fb.evidence:
            lines.append("- Failure evidence:")
            for k, v in sorted(fb.evidence.items()):
                snippet = v.strip()[:1200]
                lines.append(f"  - [{k}]: {snippet}")

    if task.resume_note:
        lines.extend(["", "## Human Guidance", task.resume_note])

    lines.extend(
        [
            "",
            "## Rules",
            "- Modify files strictly inside this worktree.",
            "- Do NOT push to any remote or touch main/master.",
            "- Verify your changes before exiting; an independent read-only verifier will re-run all checks.",
        ]
    )
    return "\n".join(lines)


def _worker_subprocess_env(*, agent_home: Path | None = None) -> dict[str, str]:
    env = scrub_subprocess_env()
    if agent_home is not None:
        env["PERSONAL_AGENT_HOME"] = str(agent_home.resolve())
    elif "PERSONAL_AGENT_HOME" in os.environ:
        env["PERSONAL_AGENT_HOME"] = os.environ["PERSONAL_AGENT_HOME"]
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class SubprocessCodingExecutor:
    """Runs an isolated headless `personal-agent` subprocess (`--role coding_worker`) inside the run's git worktree."""

    def __init__(
        self,
        *,
        agent_home: Path | None = None,
        sandbox_mode: SandboxMode = "host",
        docker_image: str | None = None,
        python_executable: str | None = None,
    ) -> None:
        self.agent_home = agent_home.resolve() if agent_home is not None else None
        self.sandbox_mode = sandbox_mode
        self.docker_image = docker_image
        self.python_executable = python_executable or sys.executable

    def build_command(self, handle: WorktreeHandle, *, emit_events: bool = True) -> list[str]:
        argv = [
            self.python_executable,
            "-m",
            "personal_agent.cli",
            "--print",
            "-",
            "--cwd",
            str(handle.path),
            "--role",
            "coding_worker",
            "--allow-shell",
            "--sandbox",
            self.sandbox_mode,
        ]
        if emit_events:
            argv.append("--emit-events")
        if self.sandbox_mode == "docker" and self.docker_image:
            argv.extend(["--docker-image", self.docker_image])
        return argv

    async def execute(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        prompt: str,
        *,
        timeout_seconds: int = DEFAULT_EXEC_TIMEOUT_SECONDS,
        on_event: RawSubagentEventSink | None = None,
    ) -> CodingExecResult:
        del task, run
        argv = self.build_command(handle, emit_events=on_event is not None)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(handle.path),
            env=_worker_subprocess_env(agent_home=self.agent_home),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout_chunks: list[bytes] = []
        stderr_plain: list[str] = []

        async def _feed_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        async def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            while True:
                chunk = await proc.stdout.read(16_384)
                if not chunk:
                    break
                stdout_chunks.append(chunk)

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            while True:
                raw_line = await proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace")
                if line.startswith(EVENT_LINE_PREFIX):
                    if on_event is not None:
                        try:
                            parsed = json.loads(line[len(EVENT_LINE_PREFIX) :].strip())
                            if isinstance(parsed, dict):
                                on_event(parsed)
                        except Exception:
                            pass
                else:
                    stderr_plain.append(line)

        try:
            async with asyncio.timeout(max(5, timeout_seconds)):
                await asyncio.gather(_feed_stdin(), _drain_stdout(), _drain_stderr())
                await proc.wait()
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            return CodingExecResult(exit_code=None, output="", timed_out=True)

        combined = b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
        err_tail = "".join(stderr_plain).strip()
        text = f"{combined}\n{err_tail}".strip() if err_tail else combined
        if len(text) > MAX_BASH_CHARS:
            text = "... [truncated]\n" + text[-MAX_BASH_CHARS:]
        return CodingExecResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            output=text,
            timed_out=False,
        )


def format_rework_evidence_json(evidence: dict[str, str]) -> str:
    return json.dumps(evidence, ensure_ascii=False, sort_keys=True)
