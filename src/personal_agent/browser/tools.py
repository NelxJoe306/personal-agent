from __future__ import annotations

import asyncio
import json
import os
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pi_python import tool

from ..permissions import PermissionGate
from ..tools import (
    MAX_BASH_CAPTURE_BYTES,
    MAX_BASH_CHARS,
    _StreamIdleTimeoutError,
    _read_bounded_tail,
    _stop_posix_group,
    _truncate,
    _windows_job,
    scrub_subprocess_env,
)
from .base import BrowserAdapter, BrowserConfig, BrowserStatus
from .ego_lite import EgoLiteBrowserAdapter


class BrowserRegistry:
    """Registry of pluggable BrowserAdapter backends."""

    def __init__(self) -> None:
        self._adapters: dict[str, BrowserAdapter] = {}
        self.register(EgoLiteBrowserAdapter())

    def register(self, adapter: BrowserAdapter) -> None:
        self._adapters[adapter.name.strip().lower()] = adapter

    def get(self, name: str = "ego_lite") -> BrowserAdapter:
        key = (name or "ego_lite").strip().lower()
        adapter = self._adapters.get(key)
        if adapter is None:
            available = ", ".join(sorted(self._adapters))
            raise ValueError(f"Unknown browser adapter '{name}'. Available: {available}")
        return adapter

    def list_adapters(self) -> list[str]:
        return sorted(self._adapters)


def ensure_binary_dir_on_path(binary_dir: str) -> None:
    """Append a connected browser binary directory to current process PATH without shadowing system binaries."""
    clean = binary_dir.strip()
    if not clean:
        return
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    norm_clean = os.path.normcase(os.path.normpath(clean))
    if any(os.path.normcase(os.path.normpath(p)) == norm_clean for p in parts):
        return
    os.environ["PATH"] = f"{current}{os.pathsep}{clean}" if current else clean


_BROWSER_RUN_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def get_browser_run_lock() -> asyncio.Lock:
    """Return the process-wide browser_run mutex for the active event loop (shared across Router & Workers)."""
    loop = asyncio.get_running_loop()
    lock = _BROWSER_RUN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _BROWSER_RUN_LOCKS[loop] = lock
    return lock


def create_browser_tools(
    *,
    registry: BrowserRegistry,
    get_config: Callable[[], BrowserConfig | None],
    on_connect: Callable[[BrowserConfig], BrowserStatus],
    on_disconnect: Callable[[], BrowserStatus],
    permission_gate: PermissionGate | None = None,
    include_manage_tool: bool = True,
    include_run_tool: bool = False,
    cwd: Path | None = None,
    get_status: Callable[..., BrowserStatus] | None = None,
    run_default_timeout: float = 300.0,
    run_idle_timeout: float = 60.0,
    run_lock: asyncio.Lock | None = None,
) -> list[Any]:
    """Create `manage_browser` and (when shell-enabled) native `browser_run` tools."""

    @tool
    async def manage_browser(
        action: Literal["status", "connect", "disconnect"] = "status",
        path: str = "",
        adapter: str = "ego_lite",
    ) -> str:
        """Inspect, connect, or disconnect an external browser integration (default: ego_lite / Ego Lite) in place.

        Args:
            action: 'status' to check installation/connection, 'connect' to bind a user-pasted path (or auto-detected install) without moving files, or 'disconnect' to detach.
            path: User-pasted install directory, executable path, or skill directory (used with action='connect'; optional if already installed in a standard path).
            adapter: Browser adapter name (default: 'ego_lite').
        """
        act = action.strip().lower()
        if act not in {"status", "connect", "disconnect"}:
            raise ValueError("action must be one of: status, connect, disconnect")

        current_cfg = get_config()
        target_name = adapter.strip().lower() or (current_cfg.adapter if current_cfg else "ego_lite")
        impl = registry.get(target_name)

        if act == "status":
            if permission_gate is not None:
                await permission_gate.authorize("manage_browser", "read-only", {"action": "status", "adapter": impl.name})
            status = impl.probe(current_cfg)
            return json.dumps(status.to_dict(), ensure_ascii=False, indent=2)

        if act == "disconnect":
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_browser",
                    "browser-config",
                    {"action": "disconnect", "adapter": impl.name},
                    detail_title=f"解绑浏览器集成：{impl.display_name}",
                    detail_body="仅从 Personal Agent 配置中解除关联，不会删除你本机安装的浏览器。",
                )
            status = on_disconnect()
            return json.dumps({"status": "disconnected", **status.to_dict()}, ensure_ascii=False, indent=2)

        # action == "connect"
        raw_path = path.strip()
        if not raw_path:
            probed = impl.probe(current_cfg)
            if probed.skill_path:
                raw_path = probed.skill_path
            else:
                return json.dumps(
                    {
                        "status": "not_installed",
                        **probed.to_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )

        resolved = impl.resolve_user_path(raw_path)
        new_cfg = BrowserConfig(
            adapter=impl.name,
            skill_path=str(resolved.skill_path),
            binary_dir=str(resolved.binary_dir) if resolved.binary_dir is not None else "",
        )
        if permission_gate is not None:
            detail_lines = [
                f"适配器: {impl.display_name} ({impl.name})",
                f"Skill 路径 (原位挂载，不移动文件): {new_cfg.skill_path}",
                f"CLI 目录: {new_cfg.binary_dir or '(使用系统 PATH)'}",
            ]
            await permission_gate.authorize(
                "manage_browser",
                "browser-config",
                {"action": "connect", "adapter": impl.name, "path": new_cfg.skill_path},
                detail_title=f"接入浏览器：{impl.display_name}",
                detail_body="\n".join(detail_lines),
            )

        status = on_connect(new_cfg)
        return json.dumps({"status": "connected", **status.to_dict()}, ensure_ascii=False, indent=2)

    setattr(manage_browser, "permission_tier", "browser-config")
    tools_out: list[Any] = [manage_browser] if include_manage_tool else []

    if not include_run_tool:
        return tools_out

    default_run_timeout_s = max(1, int(round(run_default_timeout)))
    workspace_dir = (cwd or Path.cwd()).resolve()

    def _resolve_status(*, force_refresh: bool = False) -> BrowserStatus:
        if get_status is not None:
            try:
                return get_status(force_refresh=force_refresh)
            except TypeError:
                return get_status()
        cfg = get_config()
        target_name = cfg.adapter if cfg else "ego_lite"
        return registry.get(target_name).probe(cfg)

    @tool
    async def browser_run(script: str, timeout_seconds: int = default_run_timeout_s) -> str:
        """Execute an ego-browser Node.js ESM script directly via stdin (native UTF-8, quotes, and top-level await).

        ALWAYS prefer this tool over write(*.mjs) + bash('ego-browser nodejs ...') — no temporary .mjs files needed.
        The runtime exposes the `ego` global (NOT Playwright `browser`/`page`); if unsure of `ego.*` / `ego.helpers.*`
        methods, call `read_skill(name="ego-browser")` once first instead of probing globals by trial and error.
        """
        if not isinstance(script, str) or not script.strip():
            raise ValueError("script cannot be empty")
        if permission_gate is not None:
            await permission_gate.authorize("browser_run", "shell-exec", {"script": script})

        status = _resolve_status(force_refresh=False)
        if not status.connected or not status.binary_path:
            status = _resolve_status(force_refresh=True)
        if not status.connected or not status.binary_path:
            return (
                f"exit_code=1\nBrowser '{status.display_name}' is not connected or executable not found. "
                'Call manage_browser(action="status") or manage_browser(action="connect", path=...) first.'
            )
        binary = Path(status.binary_path)
        if not binary.is_file():
            status = _resolve_status(force_refresh=True)
            binary = Path(status.binary_path) if status.binary_path else binary
            if not status.connected or not status.binary_path or not binary.is_file():
                return (
                    f"exit_code=1\nBrowser executable not found at '{status.binary_path or binary}'. "
                    'Call manage_browser(action="status") to reconnect.'
                )

        effective_timeout = max(1, int(timeout_seconds))
        effective_idle = (
            min(float(effective_timeout), float(run_idle_timeout))
            if run_idle_timeout > 0
            else None
        )
        # Serialize live ego-browser script execution across Router and concurrent Workers so tabs never collide.
        active_lock = run_lock if run_lock is not None else get_browser_run_lock()
        async with active_lock:
            # Note: `ego-browser nodejs` writes `console.log(...)` to stderr, so merging
            # stderr into stdout is required to capture script output reliably.
            proc = await asyncio.create_subprocess_exec(
                str(binary),
                "nodejs",
                cwd=str(workspace_dir),
                env=scrub_subprocess_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **({"start_new_session": True} if os.name != "nt" else {}),
            )
            stop_job = None
            if os.name == "nt":
                try:
                    stop_job = _windows_job(proc.pid)
                except OSError:
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        await proc.communicate()
                        raise

            terminated = False
            dropped_prefix = False
            payload_bytes = script.encode("utf-8")

            async def _feed_stdin() -> None:
                if proc.stdin is None:
                    return
                try:
                    proc.stdin.write(payload_bytes)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            async def _collect_output() -> tuple[bytes, bool]:
                # Feed stdin concurrently with draining stdout/stderr to avoid pipe deadlocks on large scripts.
                feeder = asyncio.create_task(_feed_stdin())
                try:
                    data, was_dropped = await _read_bounded_tail(
                        proc.stdout,
                        max_bytes=MAX_BASH_CAPTURE_BYTES,
                        idle_timeout=effective_idle,
                    )
                finally:
                    if not feeder.done():
                        feeder.cancel()
                    await asyncio.gather(feeder, return_exceptions=True)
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
            api_hint = ""
            if proc.returncode != 0 and any(
                marker in output
                for marker in (
                    "ReferenceError:",
                    "TypeError:",
                    "is not defined",
                    "is not a function",
                    "Cannot read properties of undefined",
                )
            ):
                api_hint = (
                    '\n[Hint] Script failed with a JS API/symbol error. Do NOT guess ego-browser globals or helper names — '
                    'call read_skill(name="ego-browser") once to check the exact API before calling browser_run again.'
                )
            return f"exit_code={proc.returncode}\n{body}{api_hint}"

    setattr(browser_run, "permission_tier", "shell-exec")
    tools_out.append(browser_run)
    return tools_out
