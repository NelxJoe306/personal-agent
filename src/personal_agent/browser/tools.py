from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any, Literal

from pi_python import tool

from ..permissions import PermissionGate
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
    """Prepend a connected browser binary directory to current process PATH so it works without restarting shell."""
    clean = binary_dir.strip()
    if not clean:
        return
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    norm_clean = os.path.normcase(os.path.normpath(clean))
    if any(os.path.normcase(os.path.normpath(p)) == norm_clean for p in parts):
        return
    os.environ["PATH"] = f"{clean}{os.pathsep}{current}" if current else clean


def create_browser_tools(
    *,
    registry: BrowserRegistry,
    get_config: Callable[[], BrowserConfig | None],
    on_connect: Callable[[BrowserConfig], BrowserStatus],
    on_disconnect: Callable[[], BrowserStatus],
    permission_gate: PermissionGate | None = None,
) -> list[Any]:
    """Create the `manage_browser` tool for probing and connecting pluggable browser backends."""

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
    return [manage_browser]
