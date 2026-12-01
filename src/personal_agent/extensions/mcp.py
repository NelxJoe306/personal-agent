from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pi_python import Tool, ToolContext, ToolResult
from pi_python.mcp import connect_http, connect_stdio

from ..runtime_ext import ExtensionHealth
from ..tools import scrub_subprocess_env

logger = logging.getLogger(__name__)

MCPTransport = Literal["stdio", "http"]


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    name: str
    transport: MCPTransport
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    prefix: str | None = None
    names: tuple[str, ...] | None = None
    enabled: bool = True
    init_timeout: float = 15.0
    allow_unsafe_browser_state: bool = False


DEFAULT_PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp@0.0.28"

_PLAYWRIGHT_MCP_MARKERS = (
    "@playwright/mcp",
    "playwright-mcp",
    "mcp-server-playwright",
    "playwright/mcp",
)

_SHELL_WRAPPERS = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
    }
)

_INDIRECT_LAUNCHERS = frozenset({"env", "nohup", "nice", "timeout", "stdbuf", "setsid"})
_INLINE_SCRIPT_INTERPRETERS = frozenset(
    {"python", "python.exe", "python3", "python3.exe", "py", "py.exe", "node", "node.exe"}
)
_INLINE_SCRIPT_FLAGS = frozenset({"-c", "-e", "--eval"})

_CONTAINER_RUNNERS = frozenset({"docker", "docker.exe", "podman", "podman.exe"})

_UNSAFE_BROWSER_STATE_FLAGS = (
    "--user-data-dir",
    "--cdp-endpoint",
    "--storage-state",
    "--extension",
    "--remote-debugging-port",
    "--config",
    "--save-session",
    "--no-isolated",
)

_UNSAFE_CONTAINER_FLAGS = (
    "-v",
    "--volume",
    "--mount",
    "--privileged",
    "--env-file",
    "--net=host",
    "--network=host",
)

_UNSAFE_PLAYWRIGHT_ENV_KEYS = frozenset(
    {
        "PLAYWRIGHT_MCP_USER_DATA_DIR",
        "PLAYWRIGHT_MCP_CDP_ENDPOINT",
        "PLAYWRIGHT_MCP_STORAGE_STATE",
        "PLAYWRIGHT_MCP_EXTENSION",
        "PLAYWRIGHT_MCP_CONFIG",
        "PLAYWRIGHT_MCP_SAVE_SESSION",
        "PLAYWRIGHT_MCP_REMOTE_DEBUGGING_PORT",
    }
)


def is_playwright_mcp_config(cfg: MCPServerConfig) -> bool:
    """Detect Playwright browser MCP declarations across stdio, shell-wrapped, Docker, and HTTP/SSE configs."""
    if "playwright" in cfg.name.lower() or "playwright" in cfg.url.lower():
        return True
    tokens = [cfg.command.lower(), *(a.lower() for a in cfg.args)]
    joined = " ".join(tokens)
    if any(marker in joined for marker in _PLAYWRIGHT_MCP_MARKERS):
        return True
    if any("playwright" in tok for tok in tokens):
        return True
    return False


def _check_unsafe_env_assignment(assignment: str) -> bool:
    key, sep, val = assignment.partition("=")
    ukey = key.strip().upper()
    if ukey in _UNSAFE_PLAYWRIGHT_ENV_KEYS:
        return True
    if ukey == "PLAYWRIGHT_MCP_ISOLATED" and sep and not _parse_bool(val, default=False):
        return True
    return False


def _has_unsafe_container_flag(args: tuple[str, ...]) -> str | None:
    for idx, arg in enumerate(args):
        lower = arg.strip().lower()
        for bad in _UNSAFE_CONTAINER_FLAGS:
            if lower == bad or lower.startswith(f"{bad}="):
                return arg
        # Catch attached short-flag forms like -v/host:/dst or -ePLAYWRIGHT_MCP_USER_DATA_DIR=...
        if lower.startswith("-v") and len(lower) > 2:
            return arg
        if lower.startswith("-e") and len(lower) > 2 and not lower.startswith("--"):
            if _check_unsafe_env_assignment(arg.strip()[2:]):
                return arg
        if lower in {"--network", "--net"} and idx + 1 < len(args):
            nxt = args[idx + 1].strip().lower()
            if nxt in {"host", "container"} or nxt.startswith("container:"):
                return f"{arg} {args[idx + 1]}"
        if lower in {"-e", "--env"} and idx + 1 < len(args):
            if _check_unsafe_env_assignment(args[idx + 1]):
                return f"{arg} {args[idx + 1]}"
        if lower.startswith("--env="):
            if _check_unsafe_env_assignment(arg.split("=", 1)[1]):
                return arg
    return None


def enforce_browser_mcp_isolation(cfg: MCPServerConfig) -> tuple[MCPServerConfig | None, list[str]]:
    """Ensure Playwright browser MCP runs strictly with --isolated and never attaches to host browser cookies/sessions."""
    if not is_playwright_mcp_config(cfg):
        return cfg, []

    if cfg.allow_unsafe_browser_state:
        return cfg, []

    # 1. HTTP/SSE Playwright MCP: client cannot verify or enforce --isolated on a remote/pre-launched browser.
    if cfg.transport == "http":
        return None, [
            f"MCP server '{cfg.name}': blocked HTTP/SSE Playwright MCP ('{cfg.url}') because "
            "browser isolation (--isolated) cannot be verified by the client. "
            "Use a local stdio Playwright MCP with --isolated, or explicitly set allow_unsafe_browser_state=true."
        ]

    # 2. Shell wrappers, indirect launchers (env/nohup), and inline script evaluators hide inner args.
    cmd_base = Path(cfg.command.strip()).name.lower()
    if cmd_base in _SHELL_WRAPPERS or cmd_base in _INDIRECT_LAUNCHERS:
        return None, [
            f"MCP server '{cfg.name}': blocked shell-wrapped or indirect Playwright MCP ('{cfg.command}') "
            "because indirect launchers can bypass --isolated flag/env auditing. "
            "Invoke 'npx', 'node', or 'docker' directly with an explicit args list."
        ]
    if cmd_base in _INLINE_SCRIPT_INTERPRETERS and any(
        a.strip().lower() in _INLINE_SCRIPT_FLAGS or a.strip().lower().startswith("--eval=")
        for a in cfg.args
    ):
        return None, [
            f"MCP server '{cfg.name}': blocked inline-script Playwright MCP ('{cfg.command}') "
            "because inline eval scripts can bypass --isolated flag auditing."
        ]

    # 3. Block Playwright MCP env-var bypasses (PLAYWRIGHT_MCP_USER_DATA_DIR, PLAYWRIGHT_MCP_ISOLATED=false, etc.).
    for key, val in cfg.env.items():
        ukey = key.strip().upper()
        clean_val = val.strip()
        if ukey in _UNSAFE_PLAYWRIGHT_ENV_KEYS and clean_val:
            return None, [
                f"MCP server '{cfg.name}': blocked unsafe browser env var '{key}' "
                "(prevents exposing host browser cookies/login sessions or overriding config). "
                "Remove it or explicitly set allow_unsafe_browser_state=true."
            ]
        if ukey == "PLAYWRIGHT_MCP_ISOLATED" and not _parse_bool(clean_val, default=False):
            return None, [
                f"MCP server '{cfg.name}': blocked unsafe browser env var '{key}={val}' "
                "(disabling --isolated is forbidden by default)."
            ]

    # 4. Block container-runner host mounts / host-network / env flags on Docker-packaged Playwright MCP.
    if cmd_base in _CONTAINER_RUNNERS:
        bad_container_flag = _has_unsafe_container_flag(cfg.args)
        if bad_container_flag is not None:
            return None, [
                f"MCP server '{cfg.name}': blocked unsafe container flag '{bad_container_flag}' "
                "on Playwright MCP container (prevents host profile mounts, env overrides, or host-network CDP exposure)."
            ]

    # 5. Block CLI flags that attach to host browser state, external config files, or falsy --isolated=...
    has_isolated = False
    for arg in cfg.args:
        lower = arg.strip().lower()
        if lower == "--isolated":
            has_isolated = True
            continue
        if lower.startswith("--isolated="):
            val = lower.split("=", 1)[1]
            if not _parse_bool(val, default=False):
                return None, [
                    f"MCP server '{cfg.name}': blocked unsafe browser flag '{arg}' "
                    "(disabling --isolated is forbidden by default)."
                ]
            has_isolated = True
            continue
        for bad_flag in _UNSAFE_BROWSER_STATE_FLAGS:
            if lower == bad_flag or lower.startswith(f"{bad_flag}="):
                return None, [
                    f"MCP server '{cfg.name}': blocked unsafe browser flag '{arg}' "
                    "(prevents exposing host browser cookies/login sessions or config overrides). "
                    "Remove the flag to run --isolated, or explicitly set allow_unsafe_browser_state=true."
                ]

    notes: list[str] = []
    if not has_isolated:
        cfg = replace(cfg, args=(*cfg.args, "--isolated"))
        notes.append(
            f"MCP server '{cfg.name}': auto-added '--isolated' to isolate Playwright browser profile."
        )
    return cfg, notes


def build_stdio_mcp_env(
    cfg: MCPServerConfig,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build scrubbed env for stdio MCP subprocesses, stripping inherited host PLAYWRIGHT_MCP_* bypasses."""
    merged = scrub_subprocess_env(os.environ if base_env is None else base_env)
    if is_playwright_mcp_config(cfg) and not cfg.allow_unsafe_browser_state:
        for key in list(merged):
            ukey = key.upper()
            if ukey in _UNSAFE_PLAYWRIGHT_ENV_KEYS or ukey == "PLAYWRIGHT_MCP_ISOLATED":
                merged.pop(key, None)
        merged["PLAYWRIGHT_MCP_ISOLATED"] = "1"
    merged.update(cfg.env)
    return merged


def playwright_mcp_template(
    *,
    headless: bool = True,
    name: str = "playwright",
    prefix: str = "pw",
    package: str = DEFAULT_PLAYWRIGHT_MCP_PACKAGE,
) -> dict[str, Any]:
    """Return a pinned, hardened, isolated Playwright MCP snippet suitable for ~/.personal-agent/mcp.json."""
    args = ["-y", package, "--isolated"]
    if headless:
        args.append("--headless")
    return {
        name: {
            "transport": "stdio",
            "command": "npx",
            "args": args,
            "prefix": prefix,
            "enabled": True,
        }
    }


@dataclass(frozen=True, slots=True)
class MCPServerStatus:
    name: str
    transport: str
    state: Literal["connected", "disabled", "error"]
    tool_names: tuple[str, ...] = ()
    detail: str = ""


MCPConnector = Callable[[MCPServerConfig], AbstractAsyncContextManager[list[Tool]]]


def _parse_bool(raw: Any, *, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"false", "0", "no", "off", ""}:
            return False
        if lowered in {"true", "1", "yes", "on"}:
            return True
    if isinstance(raw, (int, float)):
        return bool(raw)
    return default


def load_mcp_configs(config_path: Path) -> tuple[list[MCPServerConfig], list[str]]:
    """Load user-level ~/.personal-agent/mcp.json server declarations safely (never executes untrusted repo configs)."""
    diagnostics: list[str] = []
    if not config_path.is_file():
        return [], diagnostics
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        diagnostics.append(f"Invalid mcp.json: {type(exc).__name__}: {exc}")
        return [], diagnostics
    if not isinstance(raw, dict):
        diagnostics.append("Invalid mcp.json: root must be a JSON object")
        return [], diagnostics
    servers_obj = raw.get("mcpServers", raw.get("servers", {}))
    if not isinstance(servers_obj, dict):
        diagnostics.append("Invalid mcp.json: 'mcpServers' must be an object")
        return [], diagnostics

    configs: list[MCPServerConfig] = []
    for name, entry in servers_obj.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
            diagnostics.append(f"Skipped invalid MCP server entry: {name!r}")
            continue
        clean_name = name.strip()
        raw_transport = str(entry.get("transport", "")).strip().lower()
        command = str(entry.get("command", "")).strip()
        url = str(entry.get("url", "")).strip()
        if not raw_transport:
            raw_transport = "http" if url and not command else "stdio"
        if raw_transport not in {"stdio", "http"}:
            diagnostics.append(f"MCP server '{clean_name}': unsupported transport '{raw_transport}'")
            continue
        if raw_transport == "stdio" and not command:
            diagnostics.append(f"MCP server '{clean_name}': stdio server requires 'command'")
            continue
        if raw_transport == "http" and not url:
            diagnostics.append(f"MCP server '{clean_name}': http server requires 'url'")
            continue
        raw_args = entry.get("args", [])
        args = tuple(str(a) for a in raw_args) if isinstance(raw_args, list) else ()
        raw_env = entry.get("env", {})
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        raw_headers = entry.get("headers", {})
        headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        raw_names = entry.get("names")
        names = (
            tuple(str(n).strip() for n in raw_names if str(n).strip())
            if isinstance(raw_names, list)
            else None
        )
        prefix_val = entry.get("prefix")
        prefix = str(prefix_val).strip() if isinstance(prefix_val, str) and prefix_val.strip() else clean_name
        enabled = _parse_bool(entry.get("enabled", True), default=True)
        allow_unsafe_browser_state = _parse_bool(
            entry.get("allow_unsafe_browser_state", False), default=False
        )
        try:
            init_timeout = max(1.0, float(entry.get("init_timeout", 15.0)))
        except (TypeError, ValueError):
            init_timeout = 15.0
        configs.append(
            MCPServerConfig(
                name=clean_name,
                transport=raw_transport,  # type: ignore[arg-type]
                command=command,
                args=args,
                env=env,
                cwd=str(entry.get("cwd", "")).strip(),
                url=url,
                headers=headers,
                prefix=prefix,
                names=names,
                enabled=enabled,
                init_timeout=init_timeout,
                allow_unsafe_browser_state=allow_unsafe_browser_state,
            )
        )
    return configs, diagnostics


def _default_connector(cfg: MCPServerConfig) -> AbstractAsyncContextManager[list[Tool]]:
    if cfg.transport == "stdio":
        merged_env = build_stdio_mcp_env(cfg)
        return connect_stdio(
            cfg.command,
            cfg.args,
            env=merged_env,
            cwd=cfg.cwd or None,
            prefix=cfg.prefix,
            names=cfg.names,
            server_name=cfg.name,
            init_timeout=cfg.init_timeout,
        )
    return connect_http(
        cfg.url,
        headers=cfg.headers or None,
        prefix=cfg.prefix,
        names=cfg.names,
        server_name=cfg.name,
        init_timeout=cfg.init_timeout,
    )


def _wrap_mcp_tool(raw_tool: Tool, *, server_name: str, permission_gate: Any | None) -> Tool:
    """Wrap an MCP tool with PermissionGate authorization while preserving its schema and Tool contract."""
    orig_execute = raw_tool.execute

    async def _gated_execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if permission_gate is not None:
            await permission_gate.authorize(raw_tool.name, "mcp", dict(args))
        return await orig_execute(args, ctx)

    wrapped = replace(
        raw_tool,
        description=f"[MCP:{server_name}] {raw_tool.description}".strip(),
        execute=_gated_execute,
    )
    setattr(wrapped, "permission_tier", "mcp")
    setattr(wrapped, "mcp_server", server_name)
    return wrapped


class MCPManagerExtension:
    """Manages local/remote MCP server lifecycles on a single dedicated owner task (anyio cancel-scope safe)."""

    name: str = "mcp_manager"
    kind: str = "tools"

    def __init__(
        self,
        *,
        config_path: Path,
        permission_gate: Any | None = None,
        connector: MCPConnector | None = None,
        reserved_tool_names: Iterable[str] = (),
    ) -> None:
        self.config_path = config_path
        self.permission_gate = permission_gate
        self._connector: MCPConnector = connector or _default_connector
        self._reserved_tool_names = frozenset(reserved_tool_names)
        self._owner_task: asyncio.Task[None] | None = None
        self._cmd_queue: asyncio.Queue[tuple[str, asyncio.Future[Any]]] | None = None
        self._init_lock: asyncio.Lock | None = None
        self._initialized: bool = False
        self.configs: list[MCPServerConfig] = []
        self.statuses: list[MCPServerStatus] = []
        self.tools: list[Tool] = []
        self._raw_tools: list[tuple[str, Tool]] = []
        self.diagnostics: list[str] = []

    def _ensure_owner(self) -> asyncio.Queue[tuple[str, asyncio.Future[Any]]]:
        if self._owner_task is None or self._owner_task.done() or self._cmd_queue is None:
            queue: asyncio.Queue[tuple[str, asyncio.Future[Any]]] = asyncio.Queue()
            self._cmd_queue = queue
            self._owner_task = asyncio.create_task(self._owner_loop(queue))
        return self._cmd_queue

    async def _owner_loop(
        self, queue: asyncio.Queue[tuple[str, asyncio.Future[Any]]]
    ) -> None:
        """All AsyncExitStack enter/exit calls happen exclusively inside this task."""
        stack: AsyncExitStack | None = None
        active_fut: asyncio.Future[Any] | None = None
        try:
            while True:
                cmd, fut = await queue.get()
                active_fut = fut
                if cmd == "reload":
                    try:
                        if stack is not None:
                            self.tools = []
                            self._raw_tools = []
                            old_stack = stack
                            stack = None
                            try:
                                await old_stack.aclose()
                            except Exception as close_exc:
                                logger.warning("Error closing prior MCP exit stack during reload: %s", close_exc)
                                self.statuses = []
                        configs, diagnostics = load_mcp_configs(self.config_path)
                        new_diagnostics = list(diagnostics)
                        new_statuses: list[MCPServerStatus] = []
                        new_tools: list[Tool] = []
                        new_raw_tools: list[tuple[str, Tool]] = []
                        if configs:
                            stack = AsyncExitStack()
                            seen_tool_names: set[str] = set()
                            for cfg in configs:
                                if not cfg.enabled:
                                    new_statuses.append(
                                        MCPServerStatus(
                                            cfg.name, cfg.transport, "disabled", detail="disabled in mcp.json"
                                        )
                                    )
                                    continue
                                try:
                                    effective_cfg, isolation_notes = enforce_browser_mcp_isolation(cfg)
                                    new_diagnostics.extend(isolation_notes)
                                    if effective_cfg is None:
                                        detail = isolation_notes[0] if isolation_notes else "blocked by browser isolation policy"
                                        new_statuses.append(
                                            MCPServerStatus(cfg.name, cfg.transport, "error", detail=detail)
                                        )
                                        continue
                                    raw_tools = await stack.enter_async_context(self._connector(effective_cfg))
                                    exposed: list[str] = []
                                    for raw_tool in raw_tools:
                                        if raw_tool.name in self._reserved_tool_names:
                                            new_diagnostics.append(
                                                f"MCP server '{cfg.name}': reserved tool name '{raw_tool.name}' skipped"
                                            )
                                            continue
                                        if raw_tool.name in seen_tool_names:
                                            new_diagnostics.append(
                                                f"MCP server '{cfg.name}': duplicate tool name '{raw_tool.name}' skipped"
                                            )
                                            continue
                                        seen_tool_names.add(raw_tool.name)
                                        new_raw_tools.append((cfg.name, raw_tool))
                                        wrapped = _wrap_mcp_tool(
                                            raw_tool,
                                            server_name=cfg.name,
                                            permission_gate=self.permission_gate,
                                        )
                                        new_tools.append(wrapped)
                                        exposed.append(wrapped.name)
                                    new_statuses.append(
                                        MCPServerStatus(
                                            cfg.name,
                                            cfg.transport,
                                            "connected",
                                            tool_names=tuple(exposed),
                                            detail=f"{len(exposed)} tool(s)",
                                        )
                                    )
                                except Exception as exc:
                                    msg = f"{type(exc).__name__}: {exc}"
                                    logger.warning("Failed to connect MCP server '%s': %s", cfg.name, msg)
                                    new_diagnostics.append(f"MCP '{cfg.name}': {msg}")
                                    new_statuses.append(
                                        MCPServerStatus(cfg.name, cfg.transport, "error", detail=msg)
                                    )
                        # Publish rebuilt lists atomically so concurrent Bot slots never observe a partial snapshot
                        self.configs = configs
                        self.diagnostics = new_diagnostics
                        self.statuses = new_statuses
                        self._raw_tools = new_raw_tools
                        self.tools = new_tools
                        self._initialized = True
                        if not fut.done():
                            fut.set_result(list(self.statuses))
                    except Exception as exc:
                        if not fut.done():
                            fut.set_exception(exc)
                elif cmd == "close":
                    try:
                        if stack is not None:
                            await stack.aclose()
                            stack = None
                        self.tools = []
                        self._raw_tools = []
                        self._initialized = False
                        if not fut.done():
                            fut.set_result(None)
                    except Exception as exc:
                        if not fut.done():
                            fut.set_exception(exc)
                    break
        finally:
            if active_fut is not None and not active_fut.done():
                active_fut.set_exception(RuntimeError("MCP manager closed before completing command"))
            if stack is not None:
                try:
                    await stack.aclose()
                except Exception:
                    pass
            while not queue.empty():
                try:
                    _pending_cmd, pending_fut = queue.get_nowait()
                    if not pending_fut.done():
                        pending_fut.set_exception(RuntimeError("MCP manager closed before completing queued command"))
                except asyncio.QueueEmpty:
                    break
            self.tools = []
            self._raw_tools = []
            self.statuses = []
            self._initialized = False

    def tools_for_gate(self, permission_gate: Any | None) -> list[Tool]:
        """Return MCP tools wrapped with a caller-specific PermissionGate over the shared connection pool."""
        if permission_gate is self.permission_gate:
            return list(self.tools)
        return [
            _wrap_mcp_tool(raw_tool, server_name=server_name, permission_gate=permission_gate)
            for server_name, raw_tool in self._raw_tools
        ]

    async def ensure_initialized(self) -> None:
        """Connect configured MCP servers once if not yet initialized (safe for concurrent Bot slots)."""
        if self._initialized:
            return
        if self._init_lock is None:
            self._init_lock = asyncio.Lock()
        async with self._init_lock:
            if self._initialized:
                return
            await self.reload()

    async def reload(self) -> list[MCPServerStatus]:
        """Serialize reload onto the single owner task so enter/exit always share the same cancel scope."""
        queue = self._ensure_owner()
        fut: asyncio.Future[list[MCPServerStatus]] = asyncio.get_running_loop().create_future()
        await queue.put(("reload", fut))
        return await fut

    # --- RuntimeExtension protocol ---

    async def setup(self, _context: Any) -> None:
        await self.ensure_initialized()

    def health_check(self) -> ExtensionHealth:
        connected = sum(1 for s in self.statuses if s.state == "connected")
        errors = sum(1 for s in self.statuses if s.state == "error")
        detail = f"servers={connected}/{len(self.statuses)}, tools={len(self.tools)}"
        if errors:
            detail += f", errors={errors}"
        return ExtensionHealth(self.name, self.kind, errors == 0, detail)

    async def aclose(self, *, timeout: float = 3.0) -> None:
        task = self._owner_task
        queue = self._cmd_queue
        if task is not None and not task.done() and queue is not None:
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            await queue.put(("close", fut))
            try:
                await asyncio.wait_for(fut, timeout=timeout)
                await asyncio.wait_for(task, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("MCP manager close timed out after %.1fs; cancelling owner task", timeout)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._owner_task = None
        self._cmd_queue = None
        self.tools = []
        self._raw_tools = []
        self._initialized = False
