from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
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
_EVENT_PREFIX_BYTES = EVENT_LINE_PREFIX.encode("utf-8")
_MAX_STREAM_BYTES = 2 * 1024 * 1024  # 2 MiB bounded tail buffer per stream
_MAX_EVENT_LINE_BYTES = 64 * 1024  # 64 KiB cap for a single stderr line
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
        is_frozen_self = bool(getattr(sys, "frozen", False)) and (
            self.python_executable == sys.executable
        )
        if is_frozen_self:
            argv = [self.python_executable]
        else:
            argv = [self.python_executable, "-m", "personal_agent.cli"]
        argv.extend([
            "--print",
            "-",
            "--cwd",
            str(handle.path),
            "--role",
            "coding_worker",
            "--allow-shell",
            "--sandbox",
            self.sandbox_mode,
        ])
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

        stdout_chunks: deque[bytes] = deque()
        stdout_size = 0
        stderr_plain: deque[str] = deque()
        stderr_size = 0

        def _append_stdout(chunk: bytes) -> None:
            nonlocal stdout_size
            if len(chunk) > _MAX_STREAM_BYTES:
                chunk = chunk[-_MAX_STREAM_BYTES:]
            stdout_chunks.append(chunk)
            stdout_size += len(chunk)
            while stdout_size > _MAX_STREAM_BYTES and len(stdout_chunks) > 1:
                stdout_size -= len(stdout_chunks.popleft())

        def _append_stderr(text: str) -> None:
            nonlocal stderr_size
            if len(text) > _MAX_STREAM_BYTES:
                text = text[-_MAX_STREAM_BYTES:]
            stderr_plain.append(text)
            stderr_size += len(text)
            while stderr_size > _MAX_STREAM_BYTES and len(stderr_plain) > 1:
                stderr_size -= len(stderr_plain.popleft())

        def _handle_stderr_line(raw_line: bytes) -> None:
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
                _append_stderr(line)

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
                _append_stdout(chunk)

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            buf = bytearray()
            discarding_long_line = False
            while True:
                chunk = await proc.stderr.read(16_384)
                if not chunk:
                    break
                if discarding_long_line:
                    nl = chunk.find(b"\n")
                    if nl == -1:
                        continue
                    chunk = chunk[nl + 1 :]
                    discarding_long_line = False
                    if not chunk:
                        continue
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    raw_line = bytes(buf[: nl + 1])
                    del buf[: nl + 1]
                    _handle_stderr_line(raw_line)
                if len(buf) > _MAX_EVENT_LINE_BYTES:
                    if not bytes(buf[: len(_EVENT_PREFIX_BYTES)]).startswith(_EVENT_PREFIX_BYTES):
                        snippet = bytes(buf[:4096]).decode("utf-8", errors="replace")
                        _append_stderr(f"{snippet}... [oversized stderr line truncated]\n")
                    buf.clear()
                    discarding_long_line = True
            if buf and not discarding_long_line:
                _handle_stderr_line(bytes(buf))

        async def _kill_and_reap() -> None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

        try:
            async with asyncio.timeout(max(5, timeout_seconds)):
                await asyncio.gather(_feed_stdin(), _drain_stdout(), _drain_stderr())
                await proc.wait()
        except TimeoutError:
            await _kill_and_reap()
            return CodingExecResult(exit_code=None, output="", timed_out=True)
        except BaseException:
            await _kill_and_reap()
            raise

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
