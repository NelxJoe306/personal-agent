from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..herdr import HerdrClient, HerdrConfig, validate_herdr_target
from ..permissions import _is_hard_denied_shell
from ..runtime import AgentRuntime
from .bot_pool import BotPool
from .serializers import _json_error, _parse_int_param, _read_json_object

logger = logging.getLogger(__name__)

HerdrClientFactory = Callable[[str, Path | None], Any]


def _default_client_factory(hc_path: str, cwd: Path | None) -> HerdrClient:
    return HerdrClient(hc_path, cwd=cwd)


def build_herdr_routes(
    *,
    runtime: AgentRuntime,
    bot_pool: BotPool,
    require_auth: Callable[[Request], JSONResponse | None],
    client_factory: HerdrClientFactory | None = None,
) -> list[Route]:
    """Optional Herdr (`herdr-core` / `hc`) management and live pane routes."""
    make_client = client_factory or _default_client_factory

    def _active_client() -> tuple[Any | None, JSONResponse | None]:
        status = runtime.probe_herdr_status()
        if not status.connected or not status.hc_path:
            return None, _json_error(409, "Herdr 尚未连接，请先在设置中连接 Herdr。", code="herdr_not_connected")
        return make_client(status.hc_path, runtime.cwd), None

    async def api_herdr_status(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        check_daemon = request.query_params.get("check_daemon", "").lower() in {"1", "true", "yes"}
        status = await asyncio.to_thread(
            runtime.probe_herdr_status, force_refresh=True, check_daemon=check_daemon
        )
        return JSONResponse(status.to_dict())

    async def api_herdr_connect(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        raw_path = str(body.get("path", "")).strip()
        try:
            if raw_path:
                resolved = runtime.herdr_adapter.resolve_user_path(raw_path)
            else:
                probed = runtime.herdr_adapter.probe(runtime.config.herdr)
                if not probed.installed:
                    return _json_error(
                        400,
                        "未检测到本机 Herdr。请先安装 Herdr，或手动填入 hc / herdr 安装路径。",
                        code="herdr_not_installed",
                    )
                target = probed.hc_path or probed.herdr_path or probed.skill_path
                resolved = runtime.herdr_adapter.resolve_user_path(target)
        except ValueError as exc:
            return _json_error(400, str(exc), code="invalid_herdr_path")

        cfg = HerdrConfig(
            binary_dir=str(resolved.binary_dir) if resolved.binary_dir is not None else "",
            hc_path=str(resolved.hc_path) if resolved.hc_path is not None else "",
            herdr_path=str(resolved.herdr_path) if resolved.herdr_path is not None else "",
            skill_path=str(resolved.skill_path) if resolved.skill_path is not None else "",
        )
        status = runtime.connect_herdr(cfg)
        bot_pool.refresh_all_tools()
        return JSONResponse(status.to_dict())

    async def api_herdr_disconnect(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        status = runtime.disconnect_herdr()
        bot_pool.refresh_all_tools()
        return JSONResponse(status.to_dict())

    async def api_herdr_panes(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        status = runtime.probe_herdr_status()
        if not status.connected or not status.hc_path:
            return JSONResponse({"connected": False, "daemon_running": False, "panes": []})
        include_all = request.query_params.get("include_all", "").lower() in {"1", "true", "yes"}
        client = make_client(status.hc_path, runtime.cwd)
        try:
            panes = await client.list_panes(include_all=include_all)
        except Exception as exc:
            logger.debug("Herdr list_panes unavailable: %s", exc)
            return JSONResponse(
                {
                    "connected": True,
                    "daemon_running": False,
                    "panes": [],
                    "error": f"暂无法读取 Herdr 终端列表（可能尚未启动后台服务）：{exc}",
                }
            )
        return JSONResponse(
            {
                "connected": True,
                "daemon_running": True,
                "panes": [p.to_dict() for p in panes],
            }
        )

    async def api_herdr_pane_output(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        client, err_resp = _active_client()
        if err_resp is not None or client is None:
            return err_resp  # type: ignore[return-value]
        try:
            target = validate_herdr_target(request.path_params["target"])
            lines = _parse_int_param(request, "lines", 120, min_val=1, max_val=500)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        try:
            output = await client.read_pane(target, lines=lines)
        except Exception as exc:
            return _json_error(502, f"读取 Herdr 终端输出失败：{exc}", code="herdr_error")
        return JSONResponse({"target": target, "output": output})

    async def api_herdr_pane_send(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        client, err_resp = _active_client()
        if err_resp is not None or client is None:
            return err_resp  # type: ignore[return-value]
        try:
            target = validate_herdr_target(request.path_params["target"])
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        text = str(body.get("text", ""))
        if not text.strip():
            return _json_error(400, "发送内容不能为空。", code="bad_request")
        hard_reason = _is_hard_denied_shell(text)
        if hard_reason is not None:
            return _json_error(403, f"已拦截高危指令：{hard_reason}", code="forbidden")
        try:
            output = await client.send_input(target, text)
        except Exception as exc:
            return _json_error(502, f"向 Herdr 终端发送指令失败：{exc}", code="herdr_error")
        return JSONResponse({"ok": True, "target": target, "output": output})

    async def api_herdr_pane_kill(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        client, err_resp = _active_client()
        if err_resp is not None or client is None:
            return err_resp  # type: ignore[return-value]
        try:
            target = validate_herdr_target(request.path_params["target"])
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        try:
            output = await client.kill_pane(target)
        except Exception as exc:
            return _json_error(502, f"结束 Herdr 终端失败：{exc}", code="herdr_error")
        return JSONResponse({"ok": True, "target": target, "output": output})

    return [
        Route("/api/herdr/status", api_herdr_status, methods=["GET"]),
        Route("/api/herdr/connect", api_herdr_connect, methods=["POST"]),
        Route("/api/herdr/disconnect", api_herdr_disconnect, methods=["POST"]),
        Route("/api/herdr/panes", api_herdr_panes, methods=["GET"]),
        Route("/api/herdr/panes/{target:path}/output", api_herdr_pane_output, methods=["GET"]),
        Route("/api/herdr/panes/{target:path}/send", api_herdr_pane_send, methods=["POST"]),
        Route("/api/herdr/panes/{target:path}/kill", api_herdr_pane_kill, methods=["POST"]),
    ]
