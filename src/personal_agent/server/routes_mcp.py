from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..extensions.mcp import (
    MCP_PRESET_TEMPLATES,
    delete_mcp_secret,
    delete_mcp_server_entry,
    extract_secret_refs,
    list_mcp_secret_names,
    load_mcp_configs,
    redact_mcp_mapping_for_display,
    save_mcp_secret,
    save_mcp_server_entry,
    validate_mcp_secret_name,
)
from ..runtime import AgentRuntime
from .bot_pool import BotPool
from .serializers import _json_error, _read_json_object


def _build_mcp_snapshot(runtime: AgentRuntime) -> dict[str, Any]:
    configs, parse_diagnostics = load_mcp_configs(runtime.paths.mcp_config_path)
    secret_names = list_mcp_secret_names(runtime.paths.mcp_secrets_path)
    secret_set = set(secret_names)
    status_by_name = {s.name: s for s in runtime.mcp_ext.statuses}

    servers_payload: list[dict[str, Any]] = []
    for cfg in configs:
        st = status_by_name.get(cfg.name)
        env_display, env_inline = redact_mcp_mapping_for_display(cfg.env)
        headers_display, headers_inline = redact_mcp_mapping_for_display(cfg.headers)
        refs = extract_secret_refs(cfg)
        servers_payload.append(
            {
                "name": cfg.name,
                "transport": cfg.transport,
                "command": cfg.command,
                "args": list(cfg.args),
                "cwd": cfg.cwd,
                "url": cfg.url,
                "env": env_display,
                "headers": headers_display,
                "prefix": cfg.prefix or cfg.name,
                "names": list(cfg.names) if cfg.names is not None else None,
                "enabled": cfg.enabled,
                "init_timeout": cfg.init_timeout,
                "has_inline_secret": bool(env_inline or headers_inline),
                "secret_refs": [
                    {"name": ref, "configured": ref in secret_set}
                    for ref in refs
                ],
                "state": st.state if st is not None else ("disabled" if not cfg.enabled else "not_loaded"),
                "tool_names": list(st.tool_names) if st is not None else [],
                "detail": st.detail if st is not None else "",
            }
        )

    all_diagnostics: list[str] = []
    for diag in [*parse_diagnostics, *runtime.mcp_ext.diagnostics]:
        if diag not in all_diagnostics:
            all_diagnostics.append(diag)

    return {
        "config_path": str(runtime.paths.mcp_config_path),
        "secrets_path": str(runtime.paths.mcp_secrets_path),
        "servers": servers_payload,
        "secrets": [{"name": name, "configured": True} for name in secret_names],
        "diagnostics": all_diagnostics,
        "presets": list(MCP_PRESET_TEMPLATES),
    }


def build_mcp_routes(
    *,
    runtime: AgentRuntime,
    bot_pool: BotPool,
    require_auth: Callable[[Request], JSONResponse | None],
) -> list[Route]:
    """Routes for managing MCP server configs (mcp.json), isolated secrets (mcp_secrets.json), and hot reload."""

    async def _maybe_reload(should_reload: bool) -> tuple[bool, bool]:
        """Return (reloaded, reload_deferred)."""
        if not should_reload:
            return False, False
        if bot_pool.is_primary_busy():
            return False, True
        await runtime.reload_extensions()
        bot_pool.refresh_all_tools()
        return True, False

    async def api_get_mcp(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        return JSONResponse(snapshot)

    async def api_upsert_mcp_server(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")

        name = str(body.get("name", "")).strip()
        raw_secrets = body.get("secrets")
        secrets_to_save: list[tuple[str, str]] = []
        if raw_secrets is not None:
            if not isinstance(raw_secrets, dict):
                return _json_error(400, "'secrets' must be a JSON object mapping secret names to values.", code="bad_request")
            for sk, sv in raw_secrets.items():
                try:
                    clean_sk = validate_mcp_secret_name(str(sk))
                except ValueError as exc:
                    return _json_error(400, str(exc), code="bad_request")
                clean_sv = str(sv or "").strip()
                if clean_sv:
                    secrets_to_save.append((clean_sk, clean_sv))

        def _persist() -> None:
            # Validate and persist config first? Validate secrets already passed name/non-empty checks;
            # save secrets first so a subsequent reload immediately finds them, then write mcp.json.
            # Validate server entry before writing secrets so invalid server payload does not partially write secrets.
            save_mcp_server_entry(runtime.paths.mcp_config_path, name, body)
            for sec_name, sec_val in secrets_to_save:
                save_mcp_secret(runtime.paths.mcp_secrets_path, sec_name, sec_val)

        try:
            await asyncio.to_thread(_persist)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")

        should_reload = bool(body.get("reload", True))
        reloaded, reload_deferred = await _maybe_reload(should_reload)
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        snapshot["reloaded"] = reloaded
        snapshot["reload_deferred"] = reload_deferred
        return JSONResponse(snapshot)

    async def api_delete_mcp_server(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        name = request.path_params["server_name"]
        try:
            deleted = await asyncio.to_thread(
                delete_mcp_server_entry, runtime.paths.mcp_config_path, name
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        if not deleted:
            return _json_error(404, f"MCP server not found: {name}", code="not_found")

        should_reload = request.query_params.get("reload", "true").strip().lower() not in {"0", "false", "no"}
        reloaded, reload_deferred = await _maybe_reload(should_reload)
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        snapshot["deleted"] = name
        snapshot["reloaded"] = reloaded
        snapshot["reload_deferred"] = reload_deferred
        return JSONResponse(snapshot)

    async def api_upsert_mcp_secret(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
            sec_name = str(body.get("name", "")).strip()
            sec_value = str(body.get("value", ""))
            saved_name = await asyncio.to_thread(
                save_mcp_secret, runtime.paths.mcp_secrets_path, sec_name, sec_value
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")

        should_reload = bool(body.get("reload", True))
        reloaded, reload_deferred = await _maybe_reload(should_reload)
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        snapshot["saved_secret"] = saved_name
        snapshot["reloaded"] = reloaded
        snapshot["reload_deferred"] = reload_deferred
        return JSONResponse(snapshot)

    async def api_delete_mcp_secret(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        sec_name = request.path_params["secret_name"]
        try:
            deleted = await asyncio.to_thread(
                delete_mcp_secret, runtime.paths.mcp_secrets_path, sec_name
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        if not deleted:
            return _json_error(404, f"MCP secret not found: {sec_name}", code="not_found")

        should_reload = request.query_params.get("reload", "true").strip().lower() not in {"0", "false", "no"}
        reloaded, reload_deferred = await _maybe_reload(should_reload)
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        snapshot["deleted_secret"] = sec_name
        snapshot["reloaded"] = reloaded
        snapshot["reload_deferred"] = reload_deferred
        return JSONResponse(snapshot)

    async def api_reload_mcp(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot reload MCP while a chat turn is running.", code="busy")
        await runtime.reload_extensions()
        bot_pool.refresh_all_tools()
        snapshot = await asyncio.to_thread(_build_mcp_snapshot, runtime)
        snapshot["reloaded"] = True
        snapshot["reload_deferred"] = False
        return JSONResponse(snapshot)

    return [
        Route("/api/mcp", api_get_mcp, methods=["GET"]),
        Route("/api/mcp/servers", api_upsert_mcp_server, methods=["POST"]),
        Route("/api/mcp/servers/{server_name}", api_delete_mcp_server, methods=["DELETE"]),
        Route("/api/mcp/secrets", api_upsert_mcp_secret, methods=["POST"]),
        Route("/api/mcp/secrets/{secret_name}", api_delete_mcp_secret, methods=["DELETE"]),
        Route("/api/mcp/reload", api_reload_mcp, methods=["POST"]),
    ]
