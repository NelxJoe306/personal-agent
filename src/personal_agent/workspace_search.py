from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

from .permissions import is_sensitive_workspace_path


MAX_GREP_FILE_BYTES = 1_048_576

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


def iter_workspace_files(root: Path, workspace: Path, private_dir: Path | None) -> Iterator[tuple[Path, str]]:
    """Walk workspace files skipping ignored/heavy directories, symlinks/junctions, and sensitive files."""
    if root.is_file():
        resolved = root.resolve()
        if resolved.is_relative_to(workspace) and (private_dir is None or not resolved.is_relative_to(private_dir)):
            rel = resolved.relative_to(workspace).as_posix()
            if not is_sensitive_workspace_path(rel):
                yield resolved, rel
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d.lower() not in _IGNORED_DIR_NAMES
            and (current_dir / d) != private_dir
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
            yield resolved, rel


def glob_matches(rel_path: str, pattern: str) -> bool:
    """Match POSIX relative path against a glob pattern, allowing '**/' to match zero directories."""
    if fnmatch.fnmatchcase(rel_path, pattern):
        return True
    if "**/" in pattern:
        collapsed = pattern
        while "**/" in collapsed:
            collapsed = collapsed.replace("**/", "", 1)
            if fnmatch.fnmatchcase(rel_path, collapsed):
                return True
    return False


def grep_workspace(
    *,
    root: str,
    workspace: str,
    private_dir: str | None,
    rel_path: str,
    pattern: str,
    glob_filter: str,
    case_sensitive: bool,
    limit: int,
    max_files: int,
) -> str:
    regex = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    norm_glob = glob_filter.strip().replace("\\", "/")
    hits: list[str] = []
    files = iter_workspace_files(Path(root), Path(workspace), Path(private_dir) if private_dir else None)
    for file_number, (path, rel) in enumerate(files, start=1):
        if file_number > max_files:
            notice = f"Search reached the {max_files}-file limit. Narrow the search path."
            return "\n".join([*hits, notice])
        if norm_glob and not (glob_matches(rel, norm_glob) or fnmatch.fnmatchcase(path.name, norm_glob)):
            continue
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_GREP_FILE_BYTES:
                continue
            with path.open("rb") as handle:
                raw = handle.read(MAX_GREP_FILE_BYTES + 1)
        except OSError:
            continue
        if len(raw) > MAX_GREP_FILE_BYTES or b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{rel}:{line_number}: {line[:200]}")
                if len(hits) >= limit:
                    return "\n".join(hits)
    return "\n".join(hits) if hits else f"No matches for /{pattern}/ under '{rel_path}'."


def main() -> None:
    try:
        response = {"output": grep_workspace(**json.load(sys.stdin.buffer))}
    except re.error as exc:
        response = {"regex_error": str(exc)}
    sys.stdout.buffer.write(json.dumps(response).encode("utf-8"))


if __name__ == "__main__":
    main()
