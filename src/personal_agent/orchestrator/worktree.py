from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..tools import scrub_subprocess_env
from .models import ExecutionEvidence, WorktreeError, validate_safe_identifier

_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "production", "release"})
_SAFE_BASE_REF_RE = re.compile(r"^[A-Za-z0-9._/@^{}~-]{1,128}$")
_GIT_TIMEOUT_SECONDS = 30.0
_MAX_HASH_FILE_BYTES = 20 * 1024 * 1024  # 20 MiB per-file hash safety cap


@dataclass(frozen=True, slots=True)
class WorktreeHandle:
    run_id: str
    task_id: str
    attempt: int
    path: Path
    branch: str
    base_ref: str
    base_commit: str


async def _run_git(
    args: list[str],
    *,
    cwd: Path,
    timeout: float = _GIT_TIMEOUT_SECONDS,
    check: bool = True,
) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        env=scrub_subprocess_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise WorktreeError(f"git {' '.join(args[:3])} timed out after {timeout:g}s") from exc

    code = proc.returncode if proc.returncode is not None else -1
    if check and code != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"git {' '.join(args)} failed (exit={code}): {err_text}")
    return code, stdout, stderr


def _validate_base_ref(base_ref: str) -> str:
    clean = base_ref.strip()
    if not clean or clean.startswith("-") or not _SAFE_BASE_REF_RE.fullmatch(clean) or ".." in clean:
        raise WorktreeError(f"Invalid git base_ref: {base_ref!r}")
    return clean


class WorktreeManager:
    """Manages isolated per-run git worktrees, deterministic artifact hashing, patch export, and cleanup."""

    def __init__(
        self,
        repo_root: Path,
        *,
        worktrees_root: Path | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        # Default sibling directory (.pa-worktrees/<repo>) stays OUTSIDE ~/.personal-agent so Docker sandbox can mount it.
        default_root = self.repo_root.parent / ".pa-worktrees" / self.repo_root.name
        self.worktrees_root = (worktrees_root or default_root).resolve()
        if self.worktrees_root == self.repo_root or self.repo_root in self.worktrees_root.parents:
            raise WorktreeError(
                f"worktrees_root '{self.worktrees_root}' must lie outside repo_root '{self.repo_root}'."
            )

    async def verify_repo(self) -> None:
        code, _out, _err = await _run_git(
            ["rev-parse", "--is-inside-work-tree"], cwd=self.repo_root, check=False
        )
        if code != 0:
            raise WorktreeError(f"Not a git repository: {self.repo_root}")

    async def create_worktree(
        self,
        *,
        run_id: str,
        task_id: str,
        attempt: int,
        base_ref: str = "HEAD",
    ) -> WorktreeHandle:
        clean_run = validate_safe_identifier(run_id, field_name="run_id")
        clean_task = validate_safe_identifier(task_id, field_name="task_id")
        if attempt < 1:
            raise WorktreeError(f"attempt must be >= 1, got {attempt}")
        clean_ref = _validate_base_ref(base_ref)
        branch = f"task/{clean_task}/{attempt}"
        if branch.lower() in _PROTECTED_BRANCHES:
            raise WorktreeError(f"Refusing to use protected branch name: {branch}")

        await self.verify_repo()
        # Resolve exact base commit SHA so later commits on the task branch never mask diffs against HEAD.
        _c, sha_bytes, _e = await _run_git(["rev-parse", "--verify", f"{clean_ref}^{{commit}}"], cwd=self.repo_root)
        base_commit = sha_bytes.decode("ascii").strip()

        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        wt_path = (self.worktrees_root / f"wt-{clean_run}").resolve()
        try:
            wt_path.relative_to(self.worktrees_root)
        except ValueError as exc:
            raise WorktreeError(f"Worktree path escaped worktrees_root: {wt_path}") from exc
        if wt_path.exists():
            raise WorktreeError(f"Worktree directory already exists: {wt_path}")

        await _run_git(
            ["worktree", "add", "-b", branch, str(wt_path), base_commit],
            cwd=self.repo_root,
        )
        return WorktreeHandle(
            run_id=clean_run,
            task_id=clean_task,
            attempt=attempt,
            path=wt_path,
            branch=branch,
            base_ref=clean_ref,
            base_commit=base_commit,
        )

    async def inspect_artifacts(
        self,
        wt_path: Path,
        *,
        started_at_epoch: float,
        base_ref: str = "HEAD",
        exit_code: int = 0,
    ) -> ExecutionEvidence:
        """Collect diff stat, freshness (mtime >= started_at_epoch), and commit/index-invariant SHA-256 artifacts_hash."""
        resolved = wt_path.resolve()
        if not resolved.is_dir():
            raise WorktreeError(f"Worktree directory not found: {wt_path}")
        clean_ref = _validate_base_ref(base_ref)

        # 1. All tracked changes relative to base_ref (covers committed, staged, and unstaged working-tree edits).
        _c1, tracked_raw, _e1 = await _run_git(
            ["diff", "--name-only", "-z", clean_ref],
            cwd=resolved,
        )
        # 2. All untracked (non-ignored) new files in the worktree.
        _c2, untracked_raw, _e2 = await _run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            cwd=resolved,
        )

        _EPHEMERAL_CACHE_PREFIXES = (
            ".pytest_cache/",
            ".ruff_cache/",
            ".mypy_cache/",
            "__pycache__/",
        )
        _EPHEMERAL_CACHE_NAMES = frozenset({".coverage", ".pytest_cache", ".ruff_cache", ".mypy_cache"})

        def _is_ephemeral_cache_path(rel_path: str) -> bool:
            parts = rel_path.split("/")
            if any(p in {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"} for p in parts):
                return True
            return rel_path.startswith(_EPHEMERAL_CACHE_PREFIXES) or parts[-1] in _EPHEMERAL_CACHE_NAMES

        tracked_set = {
            tok.decode("utf-8", errors="replace").replace("\\", "/")
            for tok in tracked_raw.split(b"\x00")
            if tok
        }
        untracked_set = {
            rel
            for tok in untracked_raw.split(b"\x00")
            if tok
            for rel in (tok.decode("utf-8", errors="replace").replace("\\", "/"),)
            if not _is_ephemeral_cache_path(rel)
        }
        changed_files = sorted(tracked_set | untracked_set)

        fresh_files: list[str] = []
        hasher = hashlib.sha256()
        hasher.update(b"ARTIFACTS-V1\0")

        for rel in changed_files:
            fpath = resolved / rel
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")

            # Never follow symlinks outside the worktree when computing artifact hashes.
            if fpath.is_symlink():
                target = os.readlink(fpath)
                hasher.update(b"SYMLINK\0")
                hasher.update(target.encode("utf-8", errors="replace"))
                hasher.update(b"\0")
                try:
                    if fpath.lstat().st_mtime + 0.001 >= started_at_epoch:
                        fresh_files.append(rel)
                except OSError:
                    pass
                continue

            if fpath.is_file():
                try:
                    st = fpath.stat()
                    if st.st_mtime + 0.001 >= started_at_epoch:
                        fresh_files.append(rel)
                    if st.st_size > _MAX_HASH_FILE_BYTES:
                        raise WorktreeError(
                            f"Artifact '{rel}' exceeds max hash size ({st.st_size} > {_MAX_HASH_FILE_BYTES} bytes)."
                        )
                    hasher.update(b"FILE\0")
                    with fpath.open("rb") as fh:
                        while True:
                            chunk = fh.read(65_536)
                            if not chunk:
                                break
                            hasher.update(chunk)
                    hasher.update(b"\0")
                except OSError as exc:
                    raise WorktreeError(f"Failed to read artifact '{rel}': {exc}") from exc
            else:
                hasher.update(b"DELETED\0")

        _c3, raw_stat, _e3 = await _run_git(["diff", "--stat", clean_ref], cwd=resolved)
        diff_stat = raw_stat.decode("utf-8", errors="replace").strip()
        only_untracked = sorted(untracked_set - tracked_set)
        if only_untracked:
            extra = "\n".join(f" {f} | (new untracked file)" for f in only_untracked)
            diff_stat = f"{diff_stat}\n{extra}".strip() if diff_stat else extra

        return ExecutionEvidence(
            diff_stat=diff_stat or "(no changes)",
            changed_files=tuple(changed_files),
            fresh_files=tuple(fresh_files),
            artifacts_hash=hasher.hexdigest(),
            exit_code=exit_code,
        )

    async def export_patch(
        self,
        wt_path: Path,
        dest_patch_path: Path,
        *,
        base_ref: str = "HEAD",
    ) -> Path:
        """Export all tracked, committed, and untracked worktree changes relative to base_ref into a unified patch."""
        resolved = wt_path.resolve()
        if not resolved.is_dir():
            raise WorktreeError(f"Worktree directory not found: {wt_path}")
        clean_ref = _validate_base_ref(base_ref)

        # Intent-to-add untracked files ONLY inside this isolated worktree so git diff includes them cleanly.
        await _run_git(["add", "-N", "--", "."], cwd=resolved)
        _c, patch_bytes, _e = await _run_git(["diff", "--binary", clean_ref], cwd=resolved)
        dest = dest_patch_path.resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(patch_bytes)
        return dest

    async def check_patch_applies_cleanly(self, patch_path: Path) -> tuple[bool, str]:
        """Dry-run check whether a patch applies cleanly onto repo_root without modifying any files."""
        resolved_patch = patch_path.resolve()
        if not resolved_patch.is_file():
            raise WorktreeError(f"Patch file not found: {patch_path}")
        code, stdout, stderr = await _run_git(
            ["apply", "--check", str(resolved_patch)],
            cwd=self.repo_root,
            check=False,
        )
        detail = (stderr or stdout).decode("utf-8", errors="replace").strip()
        return code == 0, detail

    async def cleanup_worktree(
        self,
        wt_path: Path,
        *,
        branch: str | None = None,
        delete_branch: bool = False,
    ) -> None:
        """Remove an isolated worktree cleanly and prune metadata (never deletes protected branches)."""
        resolved = wt_path.resolve()
        if resolved == self.worktrees_root or self.worktrees_root not in resolved.parents:
            raise WorktreeError(
                f"Refusing to remove worktrees_root or directory outside it: {resolved}"
            )

        if resolved.exists():
            code, _out, _err = await _run_git(
                ["worktree", "remove", "--force", str(resolved)],
                cwd=self.repo_root,
                check=False,
            )
            if code != 0 and resolved.exists():
                shutil.rmtree(resolved, ignore_errors=True)
        await _run_git(["worktree", "prune"], cwd=self.repo_root, check=False)

        if delete_branch and branch:
            clean_branch = branch.strip()
            if clean_branch.lower() in _PROTECTED_BRANCHES or not clean_branch.startswith("task/"):
                raise WorktreeError(f"Refusing to delete non-task/protected branch: {branch!r}")
            await _run_git(["branch", "-D", clean_branch], cwd=self.repo_root, check=False)
