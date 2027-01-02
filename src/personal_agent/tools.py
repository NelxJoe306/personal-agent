from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from pi_python import ToolResult, tool

from .documents import (
    RICH_DOCUMENT_EXTENSIONS,
    check_rich_document_size,
    read_rich_document,
)
from .permissions import PermissionGate, is_sensitive_workspace_path
from .sandbox import ShellRunner
from .storage.blobs import LocalBlobStore
from .workspace_search import glob_matches, grep_workspace, iter_workspace_files

MAX_READ_CHARS = 32_000
MAX_READ_STREAM_BYTES = 2 * 1024 * 1024
MAX_BASH_CHARS = 24_000
MAX_BASH_CAPTURE_BYTES = 2 * 1024 * 1024
MAX_GREP_FILES = 2_000
GREP_TIMEOUT_SECONDS = 3.0
MAX_UNDO_ENTRIES = 50
logger = logging.getLogger(__name__)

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
    written_sha256: str
    tool_name: str


def _write_bytes_atomically(
    target: Path, data: bytes, *, before_replace: Callable[[], None] | None = None
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".pa-write-{uuid4().hex}.tmp")
    handle = staging.open("xb")
    try:
        with handle:
            handle.write(data)
        if target.is_file():
            shutil.copymode(target, staging)
        if before_replace is not None:
            before_replace()
        os.replace(staging, target)
    finally:
        try:
            staging.unlink(missing_ok=True)
        except PermissionError:
            if os.name != "nt":
                raise
            staging.chmod(stat.S_IWRITE)
            staging.unlink(missing_ok=True)


def _text_file_bytes(text: str, *, preserve_crlf: bool = False) -> bytes:
    normalized = text.replace("\r\n", "\n")
    if preserve_crlf:
        normalized = normalized.replace("\n", "\r\n")
    return normalized.encode("utf-8")


class WorkspaceUndoStack:
    """Bounded file undo history, with snapshots owned by this session."""

    def __init__(self, workspace: Path, blobs: LocalBlobStore, *, max_entries: int = MAX_UNDO_ENTRIES) -> None:
        self.workspace = workspace.resolve()
        self.blobs = blobs
        self._stack: deque[UndoEntry] = deque(maxlen=max_entries)
        self._lock = RLock()
        self._snapshot_dir: tempfile.TemporaryDirectory[str] | None = None
        self._snapshots: LocalBlobStore | None = None

    @property
    def depth(self) -> int:
        with self._lock:
            return len(self._stack)

    def clear(self) -> None:
        with self._lock:
            self._stack.clear()
            if self._snapshot_dir is not None:
                self._snapshot_dir.cleanup()
                self._snapshot_dir = None
                self._snapshots = None

    def _snapshot_store(self) -> LocalBlobStore:
        if self._snapshots is None:
            root = self.blobs.root / "undo"
            root.mkdir(exist_ok=True)
            self._snapshot_dir = tempfile.TemporaryDirectory(dir=root, ignore_cleanup_errors=True)
            self._snapshots = LocalBlobStore(Path(self._snapshot_dir.name), max_bytes=self.blobs.max_bytes)
        return self._snapshots

    def _release_snapshot(self, object_key: str) -> None:
        if not object_key or any(entry.object_key == object_key for entry in self._stack):
            return
        try:
            self._snapshot_store().delete(object_key)
        except OSError as exc:
            logger.warning("Could not remove an undo snapshot: %s", exc)

    def write(self, target: Path, *, tool_name: str, render: Callable[[], str]) -> bool:
        """Write a file and add its undo entry only after the write succeeds."""
        with self._lock:
            rel_path = target.relative_to(self.workspace).as_posix()
            if target.resolve() != target:
                raise ValueError(f"Workspace file path changed before writing: {rel_path}")
            data = _text_file_bytes(render())
            existed = target.is_file()
            previous = b""
            if existed:
                with target.open("rb") as handle:
                    previous = handle.read(self.blobs.max_bytes + 1)
            can_undo = len(previous) <= self.blobs.max_bytes and bool(self._stack.maxlen)
            stored = self._snapshot_store().put_bytes(previous) if existed and can_undo else None
            try:
                _write_bytes_atomically(target, data)
            except BaseException:
                if stored is not None:
                    self._release_snapshot(stored.object_key)
                raise
            if not can_undo:
                stale = [entry for entry in self._stack if entry.rel_path == rel_path]
                for entry in stale:
                    self._stack.remove(entry)
                    self._release_snapshot(entry.object_key)
                return False
            evicted = self._stack[0] if len(self._stack) == self._stack.maxlen else None
            self._stack.append(UndoEntry(
                rel_path=rel_path,
                existed=existed,
                object_key=stored.object_key if stored else "",
                sha256=stored.sha256 if stored else "",
                written_sha256=hashlib.sha256(data).hexdigest(),
                tool_name=tool_name,
            ))
            if evicted is not None:
                self._release_snapshot(evicted.object_key)
            return True

    def undo_last(self) -> UndoEntry:
        with self._lock:
            if not self._stack:
                raise IndexError("当前会话没有可回滚的文件修改记录。")
            entry = self._stack[-1]
            target = self.workspace / entry.rel_path
            conflict = f"文件 {entry.rel_path} 在 Agent 写入后已变更，已保留当前内容。"
            if target.resolve() != target or not target.is_file():
                raise ValueError(conflict)

            def verify_current() -> None:
                if target.resolve() != target or not target.is_file():
                    raise ValueError(conflict)
                with target.open("rb") as handle:
                    current_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
                if current_sha256 != entry.written_sha256:
                    raise ValueError(conflict)

            if entry.existed:
                raw = self._snapshot_store().get_bytes(entry.object_key, expected_sha256=entry.sha256)
                _write_bytes_atomically(target, raw, before_replace=verify_current)
            else:
                verify_current()
                target.unlink()
            self._stack.pop()
            self._release_snapshot(entry.object_key)
            return entry


# The wrapper waits until the parent has assigned it to a job before launching the shell.
# Prefers PowerShell 7 (pwsh, which supports && and globs) when installed; otherwise uses cmd.exe.
_WINDOWS_SHELL_GATE = (
    "import shutil, subprocess, sys; "
    "pwsh = shutil.which('pwsh'); "
    "cmd = [pwsh, '-NoProfile', '-NonInteractive', '-Command', sys.argv[1]] if pwsh else sys.argv[1]; "
    "raise SystemExit(subprocess.call(cmd, shell=(pwsh is None), stdin=subprocess.DEVNULL) "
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


class _StreamIdleTimeoutError(TimeoutError):
    """Raised when a subprocess produces no stdout/stderr output for idle_timeout seconds."""

    def __init__(self, partial: bytes, dropped: bool, idle_seconds: float) -> None:
        super().__init__(f"No output received for {idle_seconds:g}s")
        self.partial = partial
        self.dropped = dropped
        self.idle_seconds = idle_seconds


async def _read_bounded_tail(
    stream: asyncio.StreamReader | None,
    *,
    max_bytes: int = MAX_BASH_CAPTURE_BYTES,
    idle_timeout: float | None = None,
) -> tuple[bytes, bool]:
    """Drain an async subprocess stdout stream while retaining only the trailing max_bytes in memory.

    When ``idle_timeout`` is set, resets the silence timer on every received chunk and raises
    ``_StreamIdleTimeoutError`` (carrying all captured partial bytes) if no bytes arrive within
    ``idle_timeout`` seconds.
    """
    if stream is None:
        return b"", False
    chunks: deque[bytes] = deque()
    buffered = 0
    dropped = False
    while True:
        try:
            if idle_timeout is not None and idle_timeout > 0:
                chunk = await asyncio.wait_for(stream.read(65536), timeout=idle_timeout)
            else:
                chunk = await stream.read(65536)
        except TimeoutError as exc:
            assert idle_timeout is not None
            raise _StreamIdleTimeoutError(b"".join(chunks), dropped, idle_timeout) from exc
        if not chunk:
            break
        if len(chunk) >= max_bytes:
            chunks.clear()
            chunks.append(chunk[-max_bytes:])
            buffered = max_bytes
            dropped = True
            continue
        chunks.append(chunk)
        buffered += len(chunk)
        while buffered > max_bytes and chunks:
            excess = buffered - max_bytes
            head = chunks[0]
            if len(head) <= excess:
                chunks.popleft()
                buffered -= len(head)
            else:
                chunks[0] = head[excess:]
                buffered -= excess
            dropped = True
    return b"".join(chunks), dropped


def _read_text_file_lines(
    target: Path,
    rel_posix: str,
    *,
    offset: int,
    limit: int,
    max_chars: int = MAX_READ_CHARS,
) -> str:
    """Stream text file lines with bounded memory so huge files never OOM or stall the event loop."""
    start = max(1, offset)
    want_limit = max(1, limit)
    stop_line = start + want_limit - 1
    file_size = target.stat().st_size
    large_file = file_size > MAX_READ_STREAM_BYTES
    numbered: list[str] = []
    acc_chars = 0
    max_collect_chars = max_chars + 4096
    total_lines = 0
    last_collected = start - 1
    stopped_early = False
    line_cap = max_chars + 1024

    def _read_one_line_bounded(fh: Any) -> tuple[str | None, bool]:
        part = fh.readline(line_cap)
        if not part:
            return None, False
        if part.endswith("\n") or part.endswith("\r"):
            return part.rstrip("\r\n"), False
        # Drain remainder of an extraordinarily long line in small chunks without buffering it all.
        was_clipped = False
        while True:
            extra = fh.readline(65536)
            if not extra:
                break
            was_clipped = True
            if extra.endswith("\n") or extra.endswith("\r"):
                break
        return part.rstrip("\r\n"), was_clipped

    with target.open("r", encoding="utf-8", errors="replace") as fh:
        while True:
            line, was_clipped = _read_one_line_bounded(fh)
            if line is None:
                break
            total_lines += 1
            if total_lines < start:
                continue
            if total_lines <= stop_line:
                if acc_chars < max_collect_chars:
                    suffix = " ... [line clipped]" if was_clipped else ""
                    entry = f"{total_lines}: {line}{suffix}"
                    numbered.append(entry)
                    acc_chars += len(entry) + 1
                last_collected = total_lines
            elif large_file:
                stopped_early = True
                break

    if total_lines == 0:
        header = f"# {rel_posix} (lines 1-0 of 0)\n"
        return header
    if start > total_lines:
        header = f"# {rel_posix} (lines {start}-{total_lines} of {total_lines})\n"
        return header
    end = min(total_lines, stop_line) if not stopped_early else last_collected
    if stopped_early:
        size_mb = file_size / (1024 * 1024)
        header = f"# {rel_posix} (lines {start}-{end}, more lines in {size_mb:.1f} MiB file)\n"
    else:
        header = f"# {rel_posix} (lines {start}-{end} of {total_lines})\n"
    return _truncate(header + "\n".join(numbered), max_chars)


def _find_glob_matches(
    target: Path,
    workspace: Path,
    private: Path | None,
    rel_posix: str,
    norm_pat: str,
    cap: int,
) -> list[str]:
    matched: list[str] = []
    for _fpath, rel in iter_workspace_files(target, workspace, private):
        rel_from_target = rel if rel_posix == "." else rel.removeprefix(f"{rel_posix}/")
        if glob_matches(rel_from_target, norm_pat) or glob_matches(rel, norm_pat):
            matched.append(rel)
            if len(matched) >= cap:
                break
    return matched


def _truncate(text: str, limit: int, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if tail:
        return f"... [truncated {omitted} leading chars] ...\n{text[-limit:]}"
    return f"{text[:limit]}\n... [truncated {omitted} trailing chars] ..."


def _is_potential_redos(pattern: str) -> bool:
    """AST-based check for regexes that could cause catastrophic/polynomial backtracking.

    Raises re.error on invalid syntax so callers report regex syntax errors immediately.
    Fail-closed (returns True -> run in killable subprocess) for atomic groups, possessive
    repeats, backreferences, lookarounds, any ANY-repeat (.*, .+ ), nested repeats, repeats
    containing alternation, or patterns with >= 2 multi-repeats (including large bounded ranges
    like \\d{1,100}\\d{1,100}). Only literal/simple patterns with at most one non-ANY repeat
    stay on the in-thread fast path.
    """
    if len(pattern) > 160:
        return True
    try:
        parser = getattr(re, "_parser", None)
        if parser is None:
            import sre_parse as parser  # type: ignore[no-redef]
        parsed = parser.parse(pattern)
    except re.error:
        raise
    except Exception:
        return True

    op_repeats = {parser.MAX_REPEAT, parser.MIN_REPEAT}
    if hasattr(parser, "POSSESSIVE_REPEAT"):
        op_repeats.add(parser.POSSESSIVE_REPEAT)
    op_subpattern = parser.SUBPATTERN
    op_branch = parser.BRANCH
    op_any = parser.ANY
    op_unsafe = {
        parser.GROUPREF,
        parser.GROUPREF_EXISTS,
        parser.ASSERT,
        parser.ASSERT_NOT,
    }
    for extra in ("GROUPREF_IGNORE", "ATOMIC_GROUP", "POSSESSIVE_REPEAT"):
        if hasattr(parser, extra):
            op_unsafe.add(getattr(parser, extra))

    def _contains_any(seq: Any) -> bool:
        for op, av in seq:
            if op == op_any:
                return True
            if op == op_subpattern and _contains_any(av[3]):
                return True
            if op == op_branch and any(_contains_any(br) for br in av[1]):
                return True
            if op in op_repeats and _contains_any(av[2]):
                return True
        return False

    multi_repeat_count = 0

    def _walk(seq: Any, *, in_repeat: bool) -> bool:
        nonlocal multi_repeat_count
        for op, av in seq:
            if op in op_unsafe:
                return True
            if op in op_repeats:
                _min_r, max_r, sub = av
                is_multi = max_r > 1
                if in_repeat and is_multi:
                    return True
                if is_multi:
                    if _contains_any(sub):
                        return True
                    multi_repeat_count += 1
                    if multi_repeat_count >= 2:
                        return True
                if _walk(sub, in_repeat=in_repeat or is_multi):
                    return True
            elif op == op_subpattern:
                if _walk(av[3], in_repeat=in_repeat):
                    return True
            elif op == op_branch:
                if in_repeat:
                    return True
                for br in av[1]:
                    if _walk(br, in_repeat=in_repeat):
                        return True
        return False

    return _walk(parsed, in_repeat=False)


async def _run_grep(query: dict[str, Any]) -> str:
    # Simple linear patterns run fast in-thread (~5ms vs ~900ms Windows Python cold-start).
    # In frozen PyInstaller builds sys.executable is the Typer CLI binary, so skip `-I -B -c`.
    # Potentially backtracking/ReDoS patterns run in an isolated killable subprocess when unfrozen.
    pat = str(query.get("pattern", ""))
    if not _is_potential_redos(pat) or getattr(sys, "frozen", False):
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(grep_workspace, **query),
                timeout=GREP_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return f"Search timed out after {GREP_TIMEOUT_SECONDS:g}s. Narrow the path or simplify the pattern."

    # A timed-out re.search can hold the GIL. A process can be terminated without
    # leaving a blocked thread or freezing the event loop.
    # Prefer importing from the installed package directly (works for both wheel & editable installs),
    # falling back to sys.argv[1] only for un-installed source-tree runs.
    runner = (
        "import sys\n"
        "try:\n"
        "    from personal_agent.workspace_search import main\n"
        "except ImportError:\n"
        "    sys.path.insert(0, sys.argv[1])\n"
        "    from personal_agent.workspace_search import main\n"
        "main()\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", "-c", runner, str(Path(__file__).resolve().parents[1]),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=scrub_subprocess_env(),
    )
    try:
        raw, _ = await asyncio.wait_for(
            proc.communicate(json.dumps(query).encode("utf-8")),
            timeout=GREP_TIMEOUT_SECONDS,
        )
    except (TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return f"Search timed out after {GREP_TIMEOUT_SECONDS:g}s. Narrow the path or simplify the pattern."
    if proc.returncode != 0:
        raise RuntimeError("Workspace grep worker failed")
    result = json.loads(raw)
    if "regex_error" in result:
        raise re.error(result["regex_error"])
    return result["output"]


_EGO_BROWSER_NODEJS_RE = re.compile(
    r"(?:^|[\s&|;('\"])(?:\S*[\\/])?ego-browser(?:\.exe)?['\"]?\s+nodejs(?:\s|<|$)",
    re.IGNORECASE,
)
_EGO_BROWSER_SKILL_RE = re.compile(
    r"(?:^|[\s&|;('\"])(?:\S*[\\/])?ego-browser(?:\.exe)?['\"]?\s+skill(?:\s|>|$)",
    re.IGNORECASE,
)
_BROWSER_SKILL_RUNTIME_NOTE = (
    "\n\n[Runtime note: On this runtime, execute all ego-browser scripts directly with "
    "`browser_run(script=...)` — ignore the PowerShell `.mjs` file workaround above; "
    "do NOT write `round-*.mjs` files or invoke `ego-browser nodejs` via `bash`.]"
)


def create_coding_tools(
    cwd: Path,
    *,
    private_dir: Path | None = None,
    permission_gate: PermissionGate | None = None,
    undo_stack: WorkspaceUndoStack | None = None,
    blobs: LocalBlobStore | None = None,
    shell_runner: ShellRunner | None = None,
    bash_default_timeout: float = 300.0,
    bash_idle_timeout: float = 60.0,
    browser_run_available: Callable[[], bool] | None = None,
) -> list[Any]:
    workspace = cwd.resolve()
    private = private_dir.resolve() if private_dir is not None else None
    default_bash_timeout_s = max(1, int(round(bash_default_timeout)))

    def save_file(target: Path, tool_name: str, render: Callable[[], str]) -> str:
        if undo_stack is None:
            _write_bytes_atomically(target, _text_file_bytes(render()))
        elif not undo_stack.write(target, tool_name=tool_name, render=render):
            return " (undo snapshot unavailable for this write)"
        return ""

    @tool
    async def read(
        path: str,
        offset: int = 1,
        limit: int = 400,
        pages: str = "",
        as_images: bool = False,
    ) -> ToolResult | str:
        """Read a workspace file: UTF-8 text (offset/limit), image (png/jpg/webp/gif as ImageContent), Office (.docx/.pptx/.xlsx -> Markdown), or PDF (pages='1-5', optional as_images=True)."""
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
        if target.suffix.lower() in RICH_DOCUMENT_EXTENSIONS:
            check_rich_document_size(target.stat().st_size, filename=target.name, label=rel_posix)
            raw = await asyncio.to_thread(target.read_bytes)
            rich = await asyncio.to_thread(
                read_rich_document,
                raw,
                filename=target.name,
                label=rel_posix,
                offset=offset,
                limit=limit,
                max_chars=MAX_READ_CHARS,
                pages=pages,
                as_images=as_images,
                blobs=blobs,
                register_screenshot_artifact=True,
            )
            if rich is not None:
                return rich
        return await asyncio.to_thread(
            _read_text_file_lines,
            target,
            rel_posix,
            offset=offset,
            limit=limit,
            max_chars=MAX_READ_CHARS,
        )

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
        matched = await asyncio.to_thread(
            _find_glob_matches,
            target,
            workspace,
            private,
            rel_posix,
            norm_pat,
            cap,
        )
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
        query = {
            "root": str(target),
            "workspace": str(workspace),
            "private_dir": str(private) if private else None,
            "rel_path": rel_posix,
            "pattern": pattern,
            "glob_filter": glob_filter,
            "case_sensitive": case_sensitive,
            "limit": max(1, min(limit, 200)),
            "max_files": MAX_GREP_FILES,
        }
        return await _run_grep(query)


    @tool
    async def write(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 text file inside the current workspace (snapshots prior content for /undo)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("write", "workspace-write", {"path": rel_posix})
        status = save_file(target, "write", lambda: content)
        return f"Wrote {len(content)} chars to {rel_posix}{status}"

    @tool
    async def edit(path: str, old_text: str, new_text: str) -> str:
        """Replace a single unique occurrence of old_text with new_text in a workspace file (snapshots prior content for /undo)."""
        target, rel_posix = _resolve_in_workspace(workspace, path, private)
        if permission_gate is not None:
            await permission_gate.authorize("edit", "workspace-write", {"path": rel_posix})
        def render() -> str:
            if not target.is_file():
                raise FileNotFoundError(f"File not found: {path}")
            source = target.read_text(encoding="utf-8")
            count = source.count(old_text)
            if count == 0:
                raise ValueError("old_text not found in file")
            if count > 1:
                raise ValueError(f"old_text matched {count} times; provide more surrounding context")
            return source.replace(old_text, new_text, 1)

        status = save_file(target, "edit", render)
        return f"Updated {rel_posix}{status}"

    @tool
    async def bash(command: str, timeout_seconds: int = default_bash_timeout_s) -> str:
        """Run a shell command in the workspace root (scrubbed env, Job Object/process-group or optional Docker sandbox, governed by PermissionGate; for ego-browser nodejs scripts, use browser_run instead)."""
        if permission_gate is not None:
            await permission_gate.authorize("bash", "shell-exec", {"command": command})
        if (
            shell_runner is None
            and browser_run_available is not None
            and _EGO_BROWSER_NODEJS_RE.search(command)
            and browser_run_available()
        ):
            return (
                "exit_code=1\n"
                "Use the native `browser_run(script=...)` tool directly instead of running "
                "`ego-browser nodejs` via `bash`. Pass the complete ESM script directly to "
                "`browser_run(script=...)` (UTF-8, quotes, and top-level await are natively "
                "supported via stdin; do NOT write temporary round-*.mjs files)."
            )
        effective_timeout = max(1, timeout_seconds)
        if shell_runner is not None:
            res = await shell_runner.run(
                command,
                workspace=workspace,
                timeout_seconds=effective_timeout,
            )
            if res.timed_out:
                return f"exit_code=timeout ({effective_timeout}s)"
            body = _truncate(res.output, MAX_BASH_CHARS, tail=True) if res.output else "(no output)"
            return f"exit_code={res.exit_code}\n{body}"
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
        dropped_prefix = False
        effective_idle = min(float(effective_timeout), float(bash_idle_timeout)) if bash_idle_timeout > 0 else None

        async def _collect_output() -> tuple[bytes, bool]:
            if stop_job is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(b"1")
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            data, was_dropped = await _read_bounded_tail(
                proc.stdout,
                max_bytes=MAX_BASH_CAPTURE_BYTES,
                idle_timeout=effective_idle,
            )
            await proc.wait()
            return data, was_dropped

        try:
            raw_out, dropped_prefix = await asyncio.wait_for(
                _collect_output(),
                timeout=effective_timeout,
            )
        except _StreamIdleTimeoutError as idle_exc:
            terminated = True
            if stop_job is None:
                await _stop_posix_group(proc)
            partial_out = idle_exc.partial.decode("utf-8", errors="replace").strip()
            if partial_out:
                partial_body = _truncate(partial_out, MAX_BASH_CHARS, tail=True)
                return f"exit_code=idle_timeout (no output for {idle_exc.idle_seconds:g}s)\n{partial_body}"
            return f"exit_code=idle_timeout (no output for {idle_exc.idle_seconds:g}s)"
        except (TimeoutError, asyncio.CancelledError) as exc:
            terminated = True
            if stop_job is None:
                await _stop_posix_group(proc)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return f"exit_code=timeout ({effective_timeout}s)"
        finally:
            if stop_job is not None:
                stop_job(terminated)
                if terminated:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
        output = raw_out.decode("utf-8", errors="replace").strip()
        if dropped_prefix and output and len(output) <= MAX_BASH_CHARS:
            output = "[earlier output truncated to memory cap]\n" + output
        body = _truncate(output, MAX_BASH_CHARS, tail=True) if output else "(no output)"
        if (
            proc.returncode == 0
            and browser_run_available is not None
            and _EGO_BROWSER_SKILL_RE.search(command)
            and browser_run_available()
        ):
            body += _BROWSER_SKILL_RUNTIME_NOTE
        return f"exit_code={proc.returncode}\n{body}"

    setattr(read, "permission_tier", "read-only")
    setattr(glob, "permission_tier", "read-only")
    setattr(grep, "permission_tier", "read-only")
    setattr(write, "permission_tier", "workspace-write")
    setattr(edit, "permission_tier", "workspace-write")
    setattr(bash, "permission_tier", "shell-exec")

    return [read, glob, grep, write, edit, bash]
