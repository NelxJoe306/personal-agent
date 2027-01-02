from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..tools import (
    MAX_BASH_CHARS,
    _stop_posix_group,
    _truncate,
    _windows_job,
    scrub_subprocess_env,
)
from .base import (
    HERDR_INSTALL_CMD_POSIX,
    HERDR_INSTALL_CMD_WINDOWS,
    HERDR_INSTALL_URL,
    HerdrConfig,
    HerdrPaneSummary,
    HerdrStatus,
    ResolvedHerdrPaths,
)

_SKILL_NAME_RE = re.compile(r"(?m)^\s*name\s*:\s*['\"]?([^'\"\r\n#]+?)['\"]?\s*$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_TARGET_LEN = 128


def _default_install_command() -> str:
    return HERDR_INSTALL_CMD_WINDOWS if sys.platform == "win32" else HERDR_INSTALL_CMD_POSIX


def _strip_user_path(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    return text


def _bin_names(stem: str) -> tuple[str, ...]:
    return (f"{stem}.exe", stem) if sys.platform == "win32" else (stem,)


def _find_binary_in_dir(directory: Path, stem: str) -> Path | None:
    if not directory.is_dir():
        return None
    for name in _bin_names(stem):
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _has_matching_skill_md(directory: Path, expected_skill_name: str = "herdr") -> bool:
    skill_md = directory / "SKILL.md"
    if not (directory.is_dir() and skill_md.is_file()):
        return False
    try:
        head = skill_md.read_text(encoding="utf-8")[:2048]
    except OSError:
        return False
    if not head.lstrip().startswith("---"):
        return False
    parts = head.split("---", 2)
    if len(parts) < 3:
        return False
    match = _SKILL_NAME_RE.search(parts[1])
    return match is not None and match.group(1).strip().lower() == expected_skill_name.lower()


def validate_herdr_target(target: str) -> str:
    """Validate a Herdr pane/terminal identifier and reject flag injection or control chars."""
    clean = str(target or "").strip()
    if not clean:
        raise ValueError("Herdr target pane/terminal name cannot be empty.")
    if len(clean) > _MAX_TARGET_LEN:
        raise ValueError(f"Herdr target name is too long (max {_MAX_TARGET_LEN} chars).")
    if clean.startswith("-"):
        raise ValueError("Herdr target name cannot start with '-'.")
    if _CONTROL_CHAR_RE.search(clean):
        raise ValueError("Herdr target name contains invalid control characters.")
    return clean


def _normalize_pane_state(raw_state: Any, *, alive: bool = True) -> str:
    text = str(raw_state or "").strip().lower()
    if not text:
        return "idle" if alive else "done"
    if text in {"working", "running", "busy", "active"}:
        return "working"
    if text in {"blocked", "waiting", "needs_input", "needs_you", "attention", "approval"}:
        return "blocked"
    if text in {"done", "completed", "exited", "finished", "stopped"}:
        return "done"
    if text in {"idle", "ready", "sleeping"}:
        return "idle"
    return "unknown"


def _pane_from_dict(item: dict[str, Any]) -> HerdrPaneSummary | None:
    raw_id = str(item.get("id") or item.get("pane_id") or item.get("address") or item.get("name") or "").strip()
    raw_name = str(item.get("name") or item.get("title") or raw_id).strip()
    if not raw_id and not raw_name:
        return None
    if not raw_id:
        raw_id = raw_name
    if "alive" in item:
        alive = bool(item.get("alive"))
    elif "exit_code" in item and item.get("exit_code") is not None:
        alive = False
    else:
        alive = str(item.get("state") or "").strip().lower() not in {"exited", "stopped", "finished"}
    state = _normalize_pane_state(item.get("state") or item.get("status"), alive=alive)
    turn_val = item.get("turn")
    return HerdrPaneSummary(
        id=raw_id,
        name=raw_name,
        address=str(item.get("address") or "").strip(),
        agent=str(item.get("agent") or item.get("kind") or "").strip(),
        state=state,
        cwd=str(item.get("cwd") or "").strip(),
        turn="" if turn_val is None else str(turn_val).strip(),
        alive=alive,
    )


def parse_herdr_ls_output(raw_stdout: str) -> list[HerdrPaneSummary]:
    """Defensively parse `hc ls --json` output across array or wrapped object schemas."""
    text = str(raw_stdout or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []

    items: list[Any] = []
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        for key in ("terminals", "panes", "items", "agents"):
            candidate = parsed.get(key)
            if isinstance(candidate, list):
                items = candidate
                break

    result: list[HerdrPaneSummary] = []
    for entry in items:
        if isinstance(entry, dict):
            summary = _pane_from_dict(entry)
            if summary is not None:
                result.append(summary)
    return result


class HerdrAdapter:
    """In-place detector and path resolver for an optional local Herdr (`hc`/`herdr`) install."""

    skill_name: str = "herdr"
    install_url: str = HERDR_INSTALL_URL

    def __init__(self, *, home_dir: Path | None = None) -> None:
        self._home_dir = home_dir

    @property
    def _home(self) -> Path:
        return self._home_dir or Path.home()

    def _default_binary_dirs(self) -> list[Path]:
        home = self._home
        dirs: list[Path] = [
            home / ".local" / "bin",
            home / ".cargo" / "bin",
            home / ".herdr" / "bin",
        ]
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app:
                dirs.append(Path(local_app) / "herdr" / "bin")
                dirs.append(Path(local_app) / "Programs" / "herdr")
        return dirs

    def _default_skill_candidates(self) -> list[Path]:
        home = self._home
        return [
            home / ".agents" / "skills" / "herdr",
            home / ".claude" / "skills" / "herdr",
            home / ".config" / "herdr-app" / "skills" / "herdr",
        ]

    def _detect_binary(
        self,
        stem: str,
        *,
        explicit_path: str = "",
        extra_dirs: list[Path] | None = None,
    ) -> Path | None:
        clean_explicit = _strip_user_path(explicit_path)
        if clean_explicit:
            cand = Path(clean_explicit).expanduser()
            if cand.is_file():
                return cand
            if cand.is_dir():
                found = _find_binary_in_dir(cand, stem)
                if found is not None:
                    return found
        for directory in extra_dirs or []:
            found = _find_binary_in_dir(directory, stem)
            if found is not None:
                return found
        which = shutil.which(stem)
        if which:
            return Path(which)
        for directory in self._default_binary_dirs():
            found = _find_binary_in_dir(directory, stem)
            if found is not None:
                return found
        return None

    def _detect_skill_dir(
        self,
        *,
        explicit_path: str = "",
        extra_candidates: list[Path] | None = None,
        bin_dirs: list[Path] | None = None,
        include_defaults: bool = True,
    ) -> Path | None:
        pool: list[Path] = []
        clean_explicit = _strip_user_path(explicit_path)
        if clean_explicit:
            exp = Path(clean_explicit).expanduser()
            pool.append(exp.parent if exp.is_file() else exp)
        if extra_candidates:
            pool.extend(extra_candidates)
        for bdir in bin_dirs or []:
            pool.append(bdir / "skills" / self.skill_name)
            pool.append(bdir.parent / "skills" / self.skill_name)
        if include_defaults:
            pool.extend(self._default_skill_candidates())
        for candidate in pool:
            if _has_matching_skill_md(candidate, self.skill_name):
                return candidate
        return None

    def resolve_user_path(self, raw_path: str) -> ResolvedHerdrPaths:
        cleaned = _strip_user_path(raw_path)
        if not cleaned:
            raise ValueError(
                f"路径不能为空。请先安装 Herdr（{self.install_url}），再填入安装目录、hc/herdr 可执行文件或 skill 目录。"
            )
        candidate = Path(cleaned).expanduser()
        if not candidate.exists():
            raise ValueError(f"路径不存在：{candidate}")

        extra_bin_dirs: list[Path] = []
        extra_skill_dirs: list[Path] = []
        hc_explicit = ""
        herdr_explicit = ""

        if candidate.is_file():
            lower_name = candidate.name.lower()
            if lower_name == "skill.md":
                skill_dir = candidate.parent
                extra_skill_dirs.append(skill_dir)
                for anc in (skill_dir.parent, skill_dir.parent.parent):
                    extra_bin_dirs.append(anc)
                    extra_bin_dirs.append(anc / "bin")
            elif lower_name in {n.lower() for n in _bin_names("hc")}:
                hc_explicit = str(candidate)
                extra_bin_dirs.append(candidate.parent)
            elif lower_name in {n.lower() for n in _bin_names("herdr")}:
                herdr_explicit = str(candidate)
                extra_bin_dirs.append(candidate.parent)
            else:
                raise ValueError(
                    f"不支持的文件 '{candidate.name}'。请选择 hc / herdr 可执行文件、安装目录或 Herdr 的 SKILL.md。"
                )
        else:
            extra_bin_dirs.extend([candidate, candidate / "bin"])
            extra_skill_dirs.extend(
                [
                    candidate,
                    candidate / "skills" / "herdr",
                    candidate / "herdr",
                ]
            )

        hc_path = self._detect_binary("hc", explicit_path=hc_explicit, extra_dirs=extra_bin_dirs)
        herdr_path = self._detect_binary("herdr", explicit_path=herdr_explicit, extra_dirs=extra_bin_dirs)
        bin_dirs_for_skill = [p.parent for p in (hc_path, herdr_path) if p is not None]
        skill_path = self._detect_skill_dir(
            extra_candidates=extra_skill_dirs,
            bin_dirs=bin_dirs_for_skill,
            include_defaults=True,
        )

        if hc_path is None and herdr_path is None and skill_path is None:
            raise ValueError(
                f"未在 '{candidate}' 中找到 Herdr（hc / herdr）可执行文件或 SKILL.md。"
            )

        resolved_bin_dir: Path | None = None
        if hc_path is not None:
            resolved_bin_dir = hc_path.parent
        elif herdr_path is not None:
            resolved_bin_dir = herdr_path.parent

        return ResolvedHerdrPaths(
            hc_path=hc_path,
            herdr_path=herdr_path,
            binary_dir=resolved_bin_dir,
            skill_path=skill_path,
        )

    def _check_daemon_sync(self, hc_path: Path, *, timeout: float = 2.5) -> bool:
        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
            "env": scrub_subprocess_env(),
            "timeout": timeout,
            "check": False,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run([str(hc_path), "ls", "--json"], **kwargs)
            return proc.returncode == 0
        except Exception:
            return False

    def probe(self, config: HerdrConfig | None = None, *, check_daemon: bool = False) -> HerdrStatus:
        extra_dirs: list[Path] = []
        if config is not None and config.binary_dir.strip():
            extra_dirs.append(Path(config.binary_dir.strip()).expanduser())

        hc_path = self._detect_binary(
            "hc",
            explicit_path=config.hc_path if config is not None else "",
            extra_dirs=extra_dirs,
        )
        herdr_path = self._detect_binary(
            "herdr",
            explicit_path=config.herdr_path if config is not None else "",
            extra_dirs=extra_dirs,
        )
        bin_dirs_for_skill = [p.parent for p in (hc_path, herdr_path) if p is not None]
        skill_path = self._detect_skill_dir(
            explicit_path=config.skill_path if config is not None else "",
            bin_dirs=bin_dirs_for_skill,
            include_defaults=True,
        )

        installed = bool(hc_path is not None or herdr_path is not None)
        connected = bool(config is not None and config.is_configured and hc_path is not None)
        daemon_running = (
            self._check_daemon_sync(hc_path)
            if (check_daemon and hc_path is not None)
            else False
        )

        if connected:
            detail = (
                "已连接并检测到运行中的 herdr-core"
                if (check_daemon and daemon_running)
                else "已连接（启动任务或运行 hc 时自动拉起后台终端）"
            )
        elif installed:
            detail = "已检测到本机 Herdr，点击连接即可启用常驻终端与外部 Agent 控制"
        else:
            detail = "未检测到本机 Herdr（可选插件，未安装不影响任何日常功能）"

        return HerdrStatus(
            connected=connected,
            installed=installed,
            daemon_running=daemon_running,
            hc_path=str(hc_path) if hc_path is not None else "",
            herdr_path=str(herdr_path) if herdr_path is not None else "",
            skill_path=str(skill_path) if skill_path is not None else "",
            install_command=_default_install_command(),
            install_url=self.install_url,
            detail=detail,
        )


class HerdrClient:
    """Async CLI wrapper around `hc` (herdr-core) with scrubbed env and safe argv execution."""

    def __init__(self, hc_path: str | Path, *, cwd: Path | None = None) -> None:
        self.hc_path = str(hc_path)
        self.cwd = cwd

    async def _exec(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str, str]:
        argv = [self.hc_path, *args]
        run_cwd = str((cwd or self.cwd).resolve()) if (cwd or self.cwd) is not None else None
        kwargs: dict[str, Any] = {
            "cwd": run_cwd,
            "env": scrub_subprocess_env(),
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
        stop_job: Any = None
        job_closed = False

        def _close_job(terminate: bool) -> None:
            nonlocal job_closed
            if stop_job is not None and not job_closed:
                job_closed = True
                try:
                    stop_job(terminate)
                except Exception:
                    pass

        if sys.platform == "win32":
            try:
                stop_job = _windows_job(proc.pid)
            except Exception:
                stop_job = None

        try:
            async with asyncio.timeout(max(1.0, timeout)):
                stdout_b, stderr_b = await proc.communicate()
        except TimeoutError:
            _close_job(True)
            await self._terminate(proc)
            raise TimeoutError(f"Herdr command timed out after {timeout:.0f}s: hc {' '.join(args[:2])}") from None
        except BaseException:
            _close_job(True)
            await self._terminate(proc)
            raise
        finally:
            _close_job(False)

        stdout_text = stdout_b.decode("utf-8", errors="replace")
        stderr_text = stderr_b.decode("utf-8", errors="replace")
        return proc.returncode if proc.returncode is not None else -1, stdout_text, stderr_text

    @staticmethod
    async def _terminate(proc: asyncio.subprocess.Process) -> None:
        if sys.platform != "win32":
            await _stop_posix_group(proc)
            return
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass

    async def list_panes(
        self,
        *,
        include_all: bool = False,
        timeout: float = 8.0,
    ) -> list[HerdrPaneSummary]:
        args = ["ls", "--json"]
        if include_all:
            args.append("--all")
        rc, out, err = await self._exec(args, timeout=timeout)
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc ls failed (exit {rc})")
        return parse_herdr_ls_output(out)

    async def read_pane(
        self,
        target: str,
        *,
        lines: int = 120,
        timeout: float = 8.0,
    ) -> str:
        safe_target = validate_herdr_target(target)
        clamped_lines = max(1, min(int(lines), 500))
        rc, out, err = await self._exec(
            ["read", "--lines", str(clamped_lines), safe_target],
            timeout=timeout,
        )
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc read failed (exit {rc})")
        return _truncate(out, MAX_BASH_CHARS)

    async def run_command(
        self,
        argv: list[str],
        *,
        name: str = "",
        background: bool = False,
        cwd: Path | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        if not argv:
            raise ValueError("Command argv cannot be empty.")
        args = ["run"]
        if background:
            args.append("--bg")
        if name.strip():
            safe_name = validate_herdr_target(name)
            args.extend(["--name", safe_name])
        args.append("--")
        args.extend(argv)
        rc, out, err = await self._exec(args, cwd=cwd, timeout=timeout)
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc run failed (exit {rc})")
        return {
            "exit_code": rc,
            "name": name.strip(),
            "background": background,
            "output": _truncate(out.strip(), MAX_BASH_CHARS),
        }

    async def send_input(
        self,
        target: str,
        text: str,
        *,
        timeout: float = 10.0,
    ) -> str:
        safe_target = validate_herdr_target(target)
        if not isinstance(text, str) or not text:
            raise ValueError("Input text cannot be empty.")
        rc, out, err = await self._exec(["send", "--", safe_target, text], timeout=timeout)
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc send failed (exit {rc})")
        return _truncate(out.strip(), MAX_BASH_CHARS)

    async def wait_pane(
        self,
        target: str,
        *,
        timeout: float = 60.0,
    ) -> str:
        safe_target = validate_herdr_target(target)
        rc, out, err = await self._exec(["wait", safe_target], timeout=max(2.0, timeout))
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc wait failed (exit {rc})")
        return _truncate(out.strip(), MAX_BASH_CHARS)

    async def kill_pane(
        self,
        target: str,
        *,
        timeout: float = 10.0,
    ) -> str:
        safe_target = validate_herdr_target(target)
        rc, out, err = await self._exec(["kill", "--json", safe_target], timeout=timeout)
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"hc kill failed (exit {rc})")
        return _truncate(out.strip(), MAX_BASH_CHARS)
