from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pi_python import tool

from .permissions import PermissionGate

MAX_READ_CHARS = 32_000
MAX_BASH_CHARS = 24_000

_SENSITIVE_ENV_RE = re.compile(
    r"(?:^|_)(?:API_KEY|KEY|TOKEN|PAT|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|AUTH|COOKIE|PRIVATE_KEY)(?:$)|"
    r"^(?:AWS_|AZURE_|GCP_|GOOGLE_APPLICATION_|CLOUDFLARE_|OPENAI_|ANTHROPIC_|DEEPSEEK_|GEMINI_|GOOGLE_API|"
    r"GH_|GITHUB_|MAGPIE_GATEWAY_KEY|DATABASE_URL|REDIS_URL|PGPASSWORD|MYSQL_PWD)",
    re.IGNORECASE,
)
_URL_CRED_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^:/\s]+:[^@\s]+@")


def scrub_subprocess_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Strip API keys, tokens, PATs, passwords, and credentialed URLs before spawning child shells."""
    source = os.environ if base_env is None else base_env
    return {
        k: v
        for k, v in source.items()
        if not _SENSITIVE_ENV_RE.search(k) and not _URL_CRED_RE.search(v)
    }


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


def create_coding_tools(
    cwd: Path,
    *,
    private_dir: Path | None = None,
    permission_gate: PermissionGate | None = None,
) -> list[Any]:
    workspace = cwd.resolve()
    private = private_dir.resolve() if private_dir is not None else None

    @tool
    async def read(path: str, offset: int = 1, limit: int = 400) -> str:
        """Read a UTF-8 text file inside the current workspace with 1-based line offset and line limit."""
        if permission_gate is not None:
            await permission_gate.authorize("read", "read-only", {"path": path})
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
    async def write(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 text file inside the current workspace."""
        if permission_gate is not None:
            await permission_gate.authorize("write", "workspace-write", {"path": path})
        target = _resolve_in_workspace(workspace, path, private)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} chars to {target.relative_to(workspace)}"

    @tool
    async def edit(path: str, old_text: str, new_text: str) -> str:
        """Replace a single unique occurrence of old_text with new_text in a workspace file."""
        if permission_gate is not None:
            await permission_gate.authorize("edit", "workspace-write", {"path": path})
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
        """Run a shell command in the workspace root (scrubbed env, Job Object/process-group cleanup, governed by PermissionGate)."""
        if permission_gate is not None:
            await permission_gate.authorize("bash", "shell-exec", {"command": command})
        options = {
            "cwd": str(workspace),
            "env": scrub_subprocess_env(),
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
