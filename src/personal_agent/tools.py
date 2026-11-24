from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pi_python import tool

MAX_READ_CHARS = 32_000
MAX_BASH_CHARS = 24_000

_CMD_START = r"(?:^|[;&|\n]\s*)(?:sudo\s+)?"
_DANGEROUS_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        _CMD_START
        + r"rm\s+(?:-[a-z]*(?:r[a-z]*f|f[a-z]*r)[a-z]*|(?:-r\s+-f|-f\s+-r)|(?:--recursive\s+--force|--force\s+--recursive))\s+(?:/(?:\s|$|\*)|~(?:/|\s|$))",
        re.IGNORECASE,
    ),
    re.compile(_CMD_START + r"find\s+/(?:\s|$)[^\n]*-delete\b", re.IGNORECASE),
    re.compile(_CMD_START + r"(?:del|erase|rd|rmdir)\s+/[sqf\s]+(?:[a-z]:\\|/)", re.IGNORECASE),
    re.compile(_CMD_START + r"remove-item\b[^\n]*-recurse[^\n]*-force[^\n]*(?:[a-z]:\\|/)", re.IGNORECASE),
    re.compile(_CMD_START + r"(?:mkfs(?:\.[a-z0-9]+)?|format\s+[a-z]:|diskpart|shutdown\b|reboot\b)", re.IGNORECASE),
    re.compile(_CMD_START + r"dd\b[^\n]*\bof=/dev/", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:"),
)


def _guard_shell_command(command: str) -> None:
    """Best-effort guardrail for obvious destructive commands (not a full OS sandbox)."""
    for pattern in _DANGEROUS_SHELL_PATTERNS:
        if pattern.search(command):
            raise PermissionError(
                f"Blocked high-risk destructive shell command: {command!r}"
            )


# The wrapper waits until the parent has assigned it to a job before launching the shell.
_WINDOWS_SHELL_GATE = (
    "import subprocess, sys; "
    "raise SystemExit(subprocess.call(sys.argv[1], shell=True, stdin=subprocess.DEVNULL) "
    "if sys.stdin.buffer.read(1) == b'1' else 1)"
)


def _windows_job(pid: int) -> Callable[[bool], None]:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process_set_quota_and_terminate = 0x0100 | 0x0001
    try:
        process = kernel.OpenProcess(process_set_quota_and_terminate, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(process)
    except OSError:
        kernel.CloseHandle(job)
        raise

    def stop(terminate: bool) -> None:
        try:
            if terminate and not kernel.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(job)

    return stop


async def _stop_posix_group(proc: asyncio.subprocess.Process) -> None:
    # The process group can still exist after its shell exits.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        pass


def _resolve_in_workspace(cwd: Path, raw_path: str, private_dir: Path | None) -> Path:
    base = cwd.resolve()
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path escapes workspace root ({base}): {raw_path}") from exc
    if private_dir is not None and resolved.is_relative_to(private_dir):
        raise PermissionError("Agent state is unavailable to workspace tools")
    return resolved


def _truncate(text: str, limit: int, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if tail:
        return f"... [truncated {omitted} leading chars] ...\n{text[-limit:]}"
    return f"{text[:limit]}\n... [truncated {omitted} trailing chars] ..."


def create_coding_tools(cwd: Path, *, private_dir: Path | None = None) -> list[Any]:
    workspace = cwd.resolve()
    private = private_dir.resolve() if private_dir is not None else None

    @tool
    def read(path: str, offset: int = 1, limit: int = 400) -> str:
        """Read a UTF-8 text file inside the current workspace with 1-based line offset and line limit."""
        target = _resolve_in_workspace(workspace, path, private)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        if target.is_dir():
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
            return "\n".join(entries) if entries else "(empty directory)"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, offset)
        end = min(len(lines), start + max(1, limit) - 1)
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
        header = f"# {target.relative_to(workspace)} (lines {start}-{end} of {len(lines)})\n"
        return _truncate(header + "\n".join(numbered), MAX_READ_CHARS)

    @tool
    def write(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 text file inside the current workspace."""
        target = _resolve_in_workspace(workspace, path, private)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} chars to {target.relative_to(workspace)}"

    @tool
    def edit(path: str, old_text: str, new_text: str) -> str:
        """Replace a single unique occurrence of old_text with new_text in a workspace file."""
        target = _resolve_in_workspace(workspace, path, private)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        source = target.read_text(encoding="utf-8")
        count = source.count(old_text)
        if count == 0:
            raise ValueError("old_text not found in file")
        if count > 1:
            raise ValueError(f"old_text matched {count} times; provide more surrounding context")
        updated = source.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"Updated {target.relative_to(workspace)}"

    @tool
    async def bash(command: str, timeout_seconds: int = 60) -> str:
        """Run a shell command in the workspace root (best-effort destructive guard only; confirm risky commands with user)."""
        _guard_shell_command(command)
        options = {
            "cwd": str(workspace),
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        stop_job = None
        if os.name == "nt":
            proc = await asyncio.create_subprocess_exec(
                getattr(sys, "_base_executable", sys.executable), "-I", "-c", _WINDOWS_SHELL_GATE, command,
                stdin=asyncio.subprocess.PIPE, **options,
            )
            try:
                stop_job = _windows_job(proc.pid)
            except OSError:
                if proc.stdin is not None:
                    proc.stdin.close()
                await proc.communicate()
                raise
        else:
            proc = await asyncio.create_subprocess_shell(
                command, start_new_session=True, stdin=asyncio.subprocess.DEVNULL, **options,
            )
        terminated = False
        try:
            raw_out, _ = await asyncio.wait_for(
                proc.communicate(b"1" if stop_job is not None else None),
                timeout=max(1, timeout_seconds),
            )
        except (TimeoutError, asyncio.CancelledError) as exc:
            terminated = True
            if stop_job is None:
                await _stop_posix_group(proc)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return f"exit_code=timeout ({timeout_seconds}s)"
        finally:
            if stop_job is not None:
                stop_job(terminated)
                if terminated:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
        output = raw_out.decode("utf-8", errors="replace").strip()
        body = _truncate(output, MAX_BASH_CHARS, tail=True) if output else "(no output)"
        return f"exit_code={proc.returncode}\n{body}"

    setattr(read, "permission_tier", "read-only")
    setattr(write, "permission_tier", "workspace-write")
    setattr(edit, "permission_tier", "workspace-write")
    setattr(bash, "permission_tier", "shell-exec")

    return [read, write, edit, bash]
