from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from pi_python import tool

MAX_READ_CHARS = 32_000
MAX_BASH_CHARS = 24_000

_DANGEROUS_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/(?:\s|$|\*)|~(?:\s|$))", re.IGNORECASE),
    re.compile(r"\b(?:del|erase|rd|rmdir)\s+/[sqf\s]+(?:[a-z]:\\|/)", re.IGNORECASE),
    re.compile(r"\bremove-item\b[^\n]*-recurse[^\n]*-force[^\n]*(?:[a-z]:\\|/)", re.IGNORECASE),
    re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|format\s+[a-z]:|diskpart|shutdown\s+-[hrsf]|reboot)\b", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:"),
)


def _guard_shell_command(command: str) -> None:
    for pattern in _DANGEROUS_SHELL_PATTERNS:
        if pattern.search(command):
            raise PermissionError(
                f"Blocked high-risk destructive shell command: {command!r}"
            )


def _resolve_in_workspace(cwd: Path, raw_path: str) -> Path:
    base = cwd.resolve()
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path escapes workspace root ({base}): {raw_path}") from exc
    return resolved


def _truncate(text: str, limit: int, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if tail:
        return f"... [truncated {omitted} leading chars] ...\n{text[-limit:]}"
    return f"{text[:limit]}\n... [truncated {omitted} trailing chars] ..."


def create_coding_tools(cwd: Path) -> list[Any]:
    workspace = cwd.resolve()

    @tool
    def read(path: str, offset: int = 1, limit: int = 400) -> str:
        """Read a UTF-8 text file inside the current workspace with 1-based line offset and line limit."""
        target = _resolve_in_workspace(workspace, path)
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
        target = _resolve_in_workspace(workspace, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} chars to {target.relative_to(workspace)}"

    @tool
    def edit(path: str, old_text: str, new_text: str) -> str:
        """Replace a single unique occurrence of old_text with new_text in a workspace file."""
        target = _resolve_in_workspace(workspace, path)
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
        """Run a shell command in the workspace root (inherits local user env; destructive system commands blocked)."""
        _guard_shell_command(command)
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(workspace),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=max(1, timeout_seconds))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return f"exit_code=timeout ({timeout_seconds}s)"
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        output = raw_out.decode("utf-8", errors="replace").strip()
        body = _truncate(output, MAX_BASH_CHARS, tail=True) if output else "(no output)"
        return f"exit_code={proc.returncode}\n{body}"

    setattr(read, "permission_tier", "read-only")
    setattr(write, "permission_tier", "workspace-write")
    setattr(edit, "permission_tier", "workspace-write")
    setattr(bash, "permission_tier", "shell-exec")

    return [read, write, edit, bash]
