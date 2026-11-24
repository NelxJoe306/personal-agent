from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import signal
import sys
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pi_python import tool

from .permissions import PermissionGate, is_sensitive_workspace_path
from .storage.blobs import LocalBlobStore

MAX_READ_CHARS = 32_000
MAX_BASH_CHARS = 24_000
MAX_GREP_FILE_BYTES = 1_048_576  # 1 MiB per file cap for grep
MAX_UNDO_ENTRIES = 50

_IGNORED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
})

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


@dataclass(frozen=True, slots=True)
class UndoEntry:
    rel_path: str
    existed: bool
    object_key: str
    sha256: str
    tool_name: str


class WorkspaceUndoStack:
    """Bounded per-session file edit undo stack backed by LocalBlobStore (namespace='undo')."""

    def __init__(self, workspace: Path, blobs: LocalBlobStore, *, max_entries: int = MAX_UNDO_ENTRIES) -> None:
        self.workspace = workspace.resolve()
        self.blobs = blobs
        self._stack: deque[UndoEntry] = deque(maxlen=max_entries)

    @property
    def depth(self) -> int:
        return len(self._stack)

    def clear(self) -> None:
        self._stack.clear()

    def record_before_write(self, target: Path, *, tool_name: str) -> UndoEntry:
        rel_posix = target.resolve().relative_to(self.workspace).as_posix()
        if target.is_file():
            stored = self.blobs.put_bytes(target.read_bytes(), namespace="undo", suffix=target.suffix)
            entry = UndoEntry(
                rel_path=rel_posix,
                existed=True,
                object_key=stored.object_key,
                sha256=stored.sha256,
                tool_name=tool_name,
            )
        else:
            entry = UndoEntry(
                rel_path=rel_posix,
                existed=False,
                object_key="",
                sha256="",
                tool_name=tool_name,
            )
        self._stack.append(entry)
        return entry

    def undo_last(self) -> UndoEntry:
        if not self._stack:
            raise IndexError("当前会话没有可回滚的文件修改记录。")
        entry = self._stack.pop()
        target = (self.workspace / entry.rel_path).resolve()
        target.relative_to(self.workspace)
        if entry.existed:
            raw = self.blobs.get_bytes(entry.object_key, expected_sha256=entry.sha256)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        elif target.exists():
            target.unlink()
        return entry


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


def _resolve_in_workspace(cwd: Path, raw_path: str, private_dir: Path | None) -> tuple[Path, str]:
    """Resolve raw_path strictly inside cwd and return (resolved_path, canonical_posix_rel_path)."""
    base = cwd.resolve()
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    try:
        rel = resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path escapes workspace root ({base}): {raw_path}") from exc
    if private_dir is not None and resolved.is_relative_to(private_dir):
        raise PermissionError("Agent state is unavailable to workspace tools")
    rel_posix = rel.as_posix()
    return resolved, "." if rel_posix == "" else rel_posix


def _iter_workspace_files(root: Path, workspace: Path, private_dir: Path | None) -> list[tuple[Path, str]]:
    """Walk workspace files skipping ignored/heavy directories, symlinks/junctions, and sensitive files."""
    results: list[tuple[Path, str]] = []
    if root.is_file():
        rel = root.resolve().relative_to(workspace).as_posix()
        if not is_sensitive_workspace_path(rel):
            results.append((root, rel))
        return results
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _IGNORED_DIR_NAMES
            and not (current_dir / d).is_symlink()
            and not (current_dir / d).is_junction()
        )
        for fname in sorted(filenames):
            fpath = current_dir / fname
            if fpath.is_symlink():
                continue
            try:
                resolved = fpath.resolve()
                rel = resolved.relative_to(workspace).as_posix()
            except (OSError, ValueError):
                continue
            if private_dir is not None and resolved.is_relative_to(private_dir):
                continue
            if is_sensitive_workspace_path(rel):
                continue
            results.append((resolved, rel))
    return results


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
    undo_stack: WorkspaceUndoStack | None = None,
) -> list[Any]:
    workspace = cwd.resolve()
    private = private_dir.resolve() if private_dir is not None else None

    @tool
    async def read(path: str, offset: int = 1, limit: int = 400) -> str:
        """Read a UTF-8 text file inside the current workspace with 1-based line offset and line limit."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("read", "read-only", {"path": rel_posix})
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        if target.is_dir():
            entries = sorted(
                p.name + ("/" if p.is_dir() else "")
                for p in target.iterdir()
                if not is_sensitive_workspace_path(
                    (f"{rel_posix}/{p.name}" if rel_posix != "." else p.name)
                )
            )
            return "\n".join(entries) if entries else "(empty directory)"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, offset)
        end = min(len(lines), start + max(1, limit) - 1)
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
        header = f"# {rel_posix} (lines {start}-{end} of {len(lines)})\n"
        return _truncate(header + "\n".join(numbered), MAX_READ_CHARS)

    @tool
    async def glob(pattern: str, path: str = ".", limit: int = 100) -> str:
        """Find files inside the workspace matching a glob pattern (skips .git, .venv, node_modules, and secret files)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("glob", "read-only", {"path": rel_posix, "pattern": pattern})
        if not target.exists():
            raise FileNotFoundError(f"Directory not found: {path}")
        cap = max(1, min(limit, 500))
        norm_pat = pattern.strip().replace("\\", "/")
        matched: list[str] = []
        for _fpath, rel in _iter_workspace_files(target, workspace, private):
            rel_from_target = rel if rel_posix == "." else rel.removeprefix(f"{rel_posix}/")
            if (
                fnmatch.fnmatchcase(rel_from_target, norm_pat)
                or fnmatch.fnmatchcase(rel, norm_pat)
                or (norm_pat.startswith("**/") and fnmatch.fnmatchcase(rel_from_target, norm_pat[3:]))
            ):
                matched.append(rel)
                if len(matched) >= cap:
                    break
        if not matched:
            return f"No files matched pattern '{pattern}' under '{rel_posix}'."
        return "\n".join(matched)

    @tool
    async def grep(
        pattern: str,
        path: str = ".",
        glob_filter: str = "",
        case_sensitive: bool = True,
        limit: int = 50,
    ) -> str:
        """Search UTF-8 workspace files with a regular expression (skips binaries, ignored dirs, and secret files)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("grep", "read-only", {"path": rel_posix, "pattern": pattern})
        if not target.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        flags = 0 if case_sensitive else re.IGNORECASE
        regex = re.compile(pattern, flags)
        cap = max(1, min(limit, 200))
        norm_glob = glob_filter.strip().replace("\\", "/")
        hits: list[str] = []
        for fpath, rel in _iter_workspace_files(target, workspace, private):
            if norm_glob and not (
                fnmatch.fnmatchcase(rel, norm_glob) or fnmatch.fnmatchcase(fpath.name, norm_glob)
            ):
                continue
            try:
                if fpath.stat().st_size > MAX_GREP_FILE_BYTES:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    hits.append(f"{rel}:{idx}: {line[:200]}")
                    if len(hits) >= cap:
                        return "\n".join(hits)
        if not hits:
            return f"No matches for /{pattern}/ under '{rel_posix}'."
        return "\n".join(hits)

    @tool
    async def write(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 text file inside the current workspace (snapshots prior content for /undo)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("write", "workspace-write", {"path": rel_posix})
        if undo_stack is not None:
            undo_stack.record_before_write(target, tool_name="write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} chars to {rel_posix}"

    @tool
    async def edit(path: str, old_text: str, new_text: str) -> str:
        """Replace a single unique occurrence of old_text with new_text in a workspace file (snapshots prior content for /undo)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("edit", "workspace-write", {"path": rel_posix})
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        source = target.read_text(encoding="utf-8")
        count = source.count(old_text)
        if count == 0:
            raise ValueError("old_text not found in file")
        if count > 1:
            raise ValueError(f"old_text matched {count} times; provide more surrounding context")
        if undo_stack is not None:
            undo_stack.record_before_write(target, tool_name="edit")
        updated = source.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"Updated {rel_posix}"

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
    setattr(glob, "permission_tier", "read-only")
    setattr(grep, "permission_tier", "read-only")
    setattr(write, "permission_tier", "workspace-write")
    setattr(edit, "permission_tier", "workspace-write")
    setattr(bash, "permission_tier", "shell-exec")

    return [read, glob, grep, write, edit, bash]
