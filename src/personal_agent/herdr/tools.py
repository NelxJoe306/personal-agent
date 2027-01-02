from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pi_python import tool

from ..permissions import PermissionGate
from .adapter import HerdrAdapter, HerdrClient, validate_herdr_target
from .base import HerdrConfig, HerdrStatus


def _split_command_argv(command: str) -> list[str]:
    clean = str(command or "").strip()
    if not clean:
        raise ValueError("command 不能为空。")
    try:
        argv = shlex.split(clean, posix=(sys.platform != "win32"))
    except ValueError as exc:
        raise ValueError(f"命令引号不匹配：{exc}") from None
    if sys.platform == "win32":
        cleaned: list[str] = []
        for tok in argv:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {'"', "'"}:
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        argv = cleaned
    if not argv:
        raise ValueError("command 解析后为空。")
    return argv


def create_herdr_tools(
    *,
    adapter: HerdrAdapter,
    get_config: Callable[[], HerdrConfig | None],
    get_status: Callable[..., HerdrStatus],
    on_connect: Callable[[HerdrConfig], HerdrStatus],
    on_disconnect: Callable[[], HerdrStatus],
    permission_gate: PermissionGate | None = None,
    cwd: Path | None = None,
    include_manage_tool: bool = True,
    include_exec_tools: bool = False,
) -> list[Any]:
    """Create `manage_herdr` and (only when connected + shell-enabled) Herdr terminal control tools."""
    tools_out: list[Any] = []

    if include_manage_tool:

        @tool
        async def manage_herdr(
            action: Literal["status", "connect", "disconnect"] = "status",
            path: str = "",
        ) -> str:
            """Inspect, connect, or disconnect the optional local Herdr (`herdr-core` / `hc`) plugin in place.

            Args:
                action: 'status' to check detection/connection, 'connect' to bind an existing install (auto-detect if path empty), or 'disconnect' to detach.
                path: Optional path to Herdr install directory, `hc`/`herdr` executable, or `SKILL.md`.
            """
            act = action.strip().lower()
            if act not in {"status", "connect", "disconnect"}:
                raise ValueError("action must be one of: status, connect, disconnect")

            if act == "status":
                if permission_gate is not None:
                    await permission_gate.authorize("manage_herdr", "read-only", {"action": "status"})
                status = get_status(force_refresh=True)
                return json.dumps(status.to_dict(), ensure_ascii=False, indent=2)

            if act == "disconnect":
                if permission_gate is not None:
                    await permission_gate.authorize(
                        "manage_herdr",
                        "herdr-config",
                        {"action": "disconnect"},
                        detail_title="解绑可选插件：Herdr",
                        detail_body="仅从 Personal Agent 配置中解除关联，不会删除你本机安装的 Herdr 或运行中的终端。",
                    )
                status = on_disconnect()
                return json.dumps({"status": "disconnected", **status.to_dict()}, ensure_ascii=False, indent=2)

            raw_path = path.strip()
            if raw_path:
                resolved = adapter.resolve_user_path(raw_path)
            else:
                probed = adapter.probe(get_config())
                if not probed.installed:
                    return json.dumps({"status": "not_installed", **probed.to_dict()}, ensure_ascii=False, indent=2)
                resolved_target = probed.hc_path or probed.herdr_path or probed.skill_path
                resolved = adapter.resolve_user_path(resolved_target)

            new_cfg = HerdrConfig(
                binary_dir=str(resolved.binary_dir) if resolved.binary_dir is not None else "",
                hc_path=str(resolved.hc_path) if resolved.hc_path is not None else "",
                herdr_path=str(resolved.herdr_path) if resolved.herdr_path is not None else "",
                skill_path=str(resolved.skill_path) if resolved.skill_path is not None else "",
            )
            if permission_gate is not None:
                detail_lines = [
                    f"hc 路径: {new_cfg.hc_path or '(未找到)'}",
                    f"herdr 路径: {new_cfg.herdr_path or '(未找到)'}",
                    f"Skill 路径: {new_cfg.skill_path or '(未找到)'}",
                ]
                await permission_gate.authorize(
                    "manage_herdr",
                    "herdr-config",
                    {"action": "connect", "path": new_cfg.hc_path or new_cfg.binary_dir},
                    detail_title="接入可选插件：Herdr 常驻终端",
                    detail_body="\n".join(detail_lines),
                )
            status = on_connect(new_cfg)
            return json.dumps({"status": "connected", **status.to_dict()}, ensure_ascii=False, indent=2)

        setattr(manage_herdr, "permission_tier", "herdr-config")
        tools_out.append(manage_herdr)

    if not include_exec_tools:
        return tools_out

    def _client() -> HerdrClient:
        status = get_status()
        if not status.connected or not status.hc_path:
            raise RuntimeError("Herdr 尚未连接，请先在设置页「MCP / 连接器」或通过 manage_herdr 连接。")
        return HerdrClient(status.hc_path, cwd=cwd)

    @tool
    async def herdr_list(include_all: bool = False) -> str:
        """List persistent Herdr terminals/panes and their live agent states (`hc ls --json`)."""
        if permission_gate is not None:
            await permission_gate.authorize("herdr_list", "read-only", {"include_all": include_all})
        panes = await _client().list_panes(include_all=include_all)
        return json.dumps([p.to_dict() for p in panes], ensure_ascii=False, indent=2)

    setattr(herdr_list, "permission_tier", "read-only")

    @tool
    async def herdr_read(target: str, lines: int = 120) -> str:
        """Read recent output lines from a Herdr terminal/pane (`hc read`)."""
        safe_target = validate_herdr_target(target)
        if permission_gate is not None:
            await permission_gate.authorize(
                "herdr_read", "read-only", {"target": safe_target, "lines": lines}
            )
        return await _client().read_pane(safe_target, lines=lines)

    setattr(herdr_read, "permission_tier", "read-only")

    @tool
    async def herdr_wait(target: str, timeout_seconds: int = 60) -> str:
        """Wait until a Herdr background terminal finishes or changes state (`hc wait`)."""
        safe_target = validate_herdr_target(target)
        clamped = max(2, min(int(timeout_seconds), 300))
        if permission_gate is not None:
            await permission_gate.authorize(
                "herdr_wait", "read-only", {"target": safe_target, "timeout_seconds": clamped}
            )
        return await _client().wait_pane(safe_target, timeout=float(clamped))

    setattr(herdr_wait, "permission_tier", "read-only")

    @tool
    async def herdr_run(
        command: str,
        name: str = "",
        background: bool = True,
        timeout_seconds: int = 120,
    ) -> str:
        """Run a program or external coding agent inside a persistent Herdr terminal (`hc run`)."""
        argv = _split_command_argv(command)
        safe_name = validate_herdr_target(name) if name.strip() else ""
        clamped = max(5, min(int(timeout_seconds), 300))
        if permission_gate is not None:
            await permission_gate.authorize(
                "herdr_run",
                "shell-exec",
                {"command": command.strip(), "name": safe_name, "background": bool(background)},
                detail_title="在 Herdr 常驻终端运行命令",
                detail_body=f"命令: {command.strip()}\n名称: {safe_name or '(自动)'}\n后台运行: {'是' if background else '否'}",
            )
        res = await _client().run_command(
            argv,
            name=safe_name,
            background=bool(background),
            cwd=cwd,
            timeout=float(clamped),
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    setattr(herdr_run, "permission_tier", "shell-exec")

    @tool
    async def herdr_send(target: str, text: str) -> str:
        """Send text/instructions into a running Herdr terminal/pane (`hc send`)."""
        safe_target = validate_herdr_target(target)
        if not isinstance(text, str) or not text:
            raise ValueError("text 不能为空。")
        if permission_gate is not None:
            await permission_gate.authorize(
                "herdr_send",
                "shell-exec",
                {"target": safe_target, "text": text},
                detail_title=f"向 Herdr 终端发送指令：{safe_target}",
                detail_body=text[:400],
            )
        out = await _client().send_input(safe_target, text)
        return out or f"Sent input to {safe_target}."

    setattr(herdr_send, "permission_tier", "shell-exec")

    @tool
    async def herdr_kill(target: str) -> str:
        """Stop/kill a running Herdr terminal/pane (`hc kill`)."""
        safe_target = validate_herdr_target(target)
        if permission_gate is not None:
            await permission_gate.authorize(
                "herdr_kill",
                "shell-exec",
                {"target": safe_target},
                detail_title=f"结束 Herdr 终端：{safe_target}",
                detail_body=f"将向终端 `{safe_target}` 发送终止信号。",
            )
        out = await _client().kill_pane(safe_target)
        return out or f"Killed {safe_target}."

    setattr(herdr_kill, "permission_tier", "shell-exec")

    tools_out.extend([herdr_list, herdr_read, herdr_wait, herdr_run, herdr_send, herdr_kill])
    return tools_out
