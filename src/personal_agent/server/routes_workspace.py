from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..bots import BotStore
from ..config import (
    DEFAULT_CONTEXT_WINDOW,
    PROVIDER_DEFAULTS,
    THINKING_LEVELS,
    ModelProfile,
    update_config,
    validate_thinking_level,
)
from ..permissions import PERMISSION_MODES, is_sensitive_workspace_path
from ..runtime import AgentRuntime
from .approvals import ApprovalBroker
from .artifacts import ArtifactRevokedError, resolve_artifact
from .bot_pool import BotPool
from .serializers import (
    MAX_UPLOAD_BODY_BYTES,
    _json_error,
    _parse_int_param,
    _read_json_object,
    _serialize_message,
)

logger = logging.getLogger(__name__)


def build_workspace_routes(
    *,
    runtime: AgentRuntime,
    bot_store: BotStore,
    bot_pool: BotPool,
    broker: ApprovalBroker,
    require_auth: Callable[[Request], JSONResponse | None],
) -> list[Route]:
    """Routes for sessions, model profiles/modes, file attachments/artifacts, extensions, and approvals."""

    async def api_list_sessions(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            limit = _parse_int_param(request, "limit", 30, min_val=1, max_val=200)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        include_empty = request.query_params.get("include_empty", "").lower() in {"1", "true", "yes"}
        sessions = runtime.list_sessions(limit=limit, include_empty=include_empty)
        return JSONResponse(
            {
                "active_session_id": runtime.session.id,
                "sessions": [
                    {
                        "id": s.id,
                        "title": s.title,
                        "cwd": s.cwd,
                        "provider": s.provider,
                        "model": s.model,
                        "resolved_model": s.resolved_model,
                        "created_at": s.created_at,
                        "updated_at": s.updated_at,
                    }
                    for s in sessions
                ],
            }
        )

    async def api_create_session(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot create or switch session while a chat turn is running.", code="busy")
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        title = str(body.get("title", "")).strip()
        rec = await runtime.new_session(title=title)
        return JSONResponse(
            {"id": rec.id, "title": rec.title, "cwd": rec.cwd, "created_at": rec.created_at},
            status_code=201,
        )

    async def api_session_messages(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        session_id = request.path_params["session_id"]
        if runtime.store.get_session(session_id) is None and session_id != runtime.session.id:
            return _json_error(404, f"Session not found: {session_id}", code="not_found")
        try:
            offset = _parse_int_param(request, "offset", 0, min_val=0, max_val=1_000_000)
            limit = _parse_int_param(request, "limit", 50, min_val=1, max_val=500)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        msgs_with_ids = runtime.store.load_messages_with_ids(session_id)
        telemetry_map = runtime.store.list_turn_telemetry(session_id)
        sliced = msgs_with_ids[offset : offset + limit]
        return JSONResponse(
            {
                "session_id": session_id,
                "total": len(msgs_with_ids),
                "offset": offset,
                "limit": limit,
                "context_window": runtime.harness.context_window,
                "messages": [
                    _serialize_message(m, message_id=mid, telemetry=telemetry_map.get(mid))
                    for mid, m in sliced
                ],
            }
        )

    async def api_resume_session(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot resume another session while a chat turn is running.", code="busy")
        session_id = request.path_params["session_id"]
        try:
            rec, msgs = await runtime.resume_session(session_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse(
            {
                "session": {"id": rec.id, "title": rec.title, "cwd": rec.cwd},
                "message_count": len(msgs),
            }
        )

    async def api_rename_session(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        session_id = request.path_params["session_id"]
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        title = str(body.get("title", "")).strip()
        if not title:
            return _json_error(400, "title cannot be empty.", code="bad_request")
        if session_id != runtime.session.id:
            if runtime.store.get_session(session_id) is None:
                return _json_error(404, f"Session not found: {session_id}", code="not_found")
            runtime.store.rename_session(session_id, title)
            updated = runtime.store.get_session(session_id)
            assert updated is not None
            return JSONResponse({"id": updated.id, "title": updated.title})
        rec = runtime.rename_session(title)
        return JSONResponse({"id": rec.id, "title": rec.title})

    async def api_clear_session(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot clear session while a chat turn is running.", code="busy")
        rec = await runtime.new_session()
        return JSONResponse({"status": "cleared", "new_session_id": rec.id})

    async def api_list_models(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        profiles = {
            name: {
                "provider": p.provider,
                "model": p.model,
                "base_url": p.base_url,
                "has_api_key": bool(p.effective_api_key()),
                "resolved_model": p.resolved_model,
                "thinking_level": p.thinking_level,
                "context_window": p.context_window,
            }
            for name, p in runtime.config.profiles.items()
        }
        providers_meta = {
            k: {
                "label": k,
                "default_model": v["model"],
                "default_base_url": v["base_url"],
                "requires_key": bool(v.get("env_var")) and k != "magpie",
            }
            for k, v in PROVIDER_DEFAULTS.items()
        }
        return JSONResponse(
            {
                "active_profile": runtime.config.active_profile,
                "active_model": runtime.active_model_name,
                "resolved_model": runtime.resolved_model_name,
                "thinking_level": runtime._thinking_level,
                "thinking_levels": list(THINKING_LEVELS),
                "profiles": profiles,
                "providers": providers_meta,
            }
        )

    async def api_model_catalog(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        profile_name = request.query_params.get("profile", "").strip()
        target_profile = (
            runtime.config.profiles.get(profile_name)
            if profile_name
            else runtime.config.active
        )
        if target_profile is None:
            return _json_error(404, f"Model profile not found: '{profile_name}'", code="not_found")
        try:
            models_list = await asyncio.wait_for(
                runtime.fetch_available_models(target_profile),
                timeout=15.0,
            )
        except Exception as exc:
            return _json_error(502, f"Failed to fetch model catalog: {exc}", code="upstream_error")
        return JSONResponse(
            {
                "profile": profile_name or runtime.config.active_profile or "",
                "provider": target_profile.provider,
                "models": models_list,
            }
        )

    async def api_upsert_model_profile(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot modify model profiles while a chat turn is running.", code="busy")
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        name = str(body.get("name", "")).strip()
        provider = str(body.get("provider", "")).strip().lower()
        model_id = str(body.get("model", "")).strip()
        if not name or not model_id:
            return _json_error(400, "Profile name and model are required.", code="bad_request")
        if provider not in PROVIDER_DEFAULTS:
            return _json_error(
                400,
                f"Unsupported provider '{provider}'. Choose one of: {', '.join(PROVIDER_DEFAULTS)}.",
                code="bad_request",
            )
        existing = runtime.config.profiles.get(name)
        base_url = str(body.get("base_url", "")).strip() or (
            existing.base_url if existing is not None else PROVIDER_DEFAULTS[provider]["base_url"]
        )
        api_key = str(body.get("api_key", "")).strip()
        if not api_key and existing is not None:
            api_key = existing.api_key
        thinking_raw = str(body.get("thinking_level", existing.thinking_level if existing else "medium")).strip()
        try:
            thinking = validate_thinking_level(thinking_raw)
            ctx_raw = body.get("context_window", existing.context_window if existing else DEFAULT_CONTEXT_WINDOW)
            ctx_window = max(4096, min(int(ctx_raw), 10_000_000))
        except (TypeError, ValueError) as exc:
            return _json_error(400, str(exc), code="bad_request")

        prof = ModelProfile(
            provider=provider,  # type: ignore[arg-type]
            model=model_id,
            base_url=base_url,
            api_key=api_key,
            thinking_level=thinking,
            context_window=ctx_window,
        )
        try:
            saved_name = await runtime.apply_profile(prof, name=name)
        except Exception as exc:
            return _json_error(400, str(exc), code="bad_request")
        bot_pool.record_global_active_profile(runtime.config.active_profile)
        await bot_pool.sync_all_idle()
        return JSONResponse(
            {
                "name": saved_name,
                "provider": prof.provider,
                "model": runtime.active_model_name,
                "resolved_model": runtime.resolved_model_name,
                "thinking_level": runtime._thinking_level,
                "context_window": prof.context_window,
                "has_api_key": bool(prof.effective_api_key()),
            },
            status_code=201,
        )

    async def api_delete_model_profile(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot delete a model profile while a chat turn is running.", code="busy")
        name = request.path_params["profile_name"]
        if name not in runtime.config.profiles:
            return _json_error(404, f"Profile not found: {name}", code="not_found")
        if len(runtime.config.profiles) <= 1:
            return _json_error(400, "Cannot delete the last remaining model profile.", code="bad_request")
        if runtime.config.active_profile == name:
            return _json_error(400, "Switch to another profile before deleting the active one.", code="bad_request")

        def _remove(cfg: Any) -> bool:
            cfg.profiles.pop(name, None)
            return True

        runtime.config = update_config(runtime.paths, _remove, initial=runtime.config)
        await bot_pool.sync_all_idle()
        return JSONResponse({"deleted": name})

    async def api_select_model(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        if bot_pool.is_primary_busy():
            return _json_error(409, "Cannot switch model while a chat turn is running.", code="busy")
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        profile_name = str(body.get("profile", "")).strip()
        model_override = str(body.get("model", "")).strip() or None
        thinking_raw = body.get("thinking_level")
        target = profile_name or (runtime.config.active_profile or "")
        if not target:
            return _json_error(400, "No profile specified and no active profile configured.", code="bad_request")
        try:
            thinking_override = validate_thinking_level(str(thinking_raw)) if thinking_raw is not None else None
            await runtime.select_profile(target, model=model_override, thinking_level=thinking_override)
        except (KeyError, ValueError, RuntimeError) as exc:
            return _json_error(400, str(exc), code="bad_request")
        except Exception as exc:
            logger.warning("Unexpected error switching model profile '%s'", target, exc_info=True)
            return _json_error(500, f"Failed to switch model profile: {exc}", code="internal_error")
        bot_pool.record_global_active_profile(runtime.config.active_profile)
        await bot_pool.sync_all_idle()
        return JSONResponse(
            {
                "active_profile": runtime.config.active_profile,
                "model": runtime.active_model_name,
                "resolved_model": runtime.resolved_model_name,
                "thinking_level": runtime._thinking_level,
            }
        )

    async def api_set_mode(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        mode = str(body.get("mode", "")).strip()
        persist = bool(body.get("persist", True))
        try:
            new_mode = runtime.set_permission_mode(mode, persist=persist)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        await bot_pool.sync_all_idle()
        return JSONResponse({"permission_mode": new_mode, "available_modes": list(PERMISSION_MODES)})

    async def api_set_network(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        raw_allow = body.get("allow_fake_ip")
        if not isinstance(raw_allow, bool):
            return _json_error(400, "allow_fake_ip must be a boolean.", code="bad_request")
        raw_persist = body.get("persist", True)
        if not isinstance(raw_persist, bool):
            return _json_error(400, "persist must be a boolean.", code="bad_request")
        val = runtime.set_allow_fake_ip(raw_allow, persist=raw_persist)
        await bot_pool.sync_all_idle()
        return JSONResponse({"allow_fake_ip": val})

    async def _resolve_file_target(bot_id: str) -> tuple[AgentRuntime, str]:
        clean_bid = bot_id.strip()
        if not clean_bid:
            return runtime, runtime.session.id
        bot = await asyncio.to_thread(bot_store.get_bot, clean_bid)
        if bot is None:
            raise KeyError(f"Bot not found: {clean_bid}")
        slot = await bot_pool.ensure_slot(bot)
        return slot.runtime, bot.session_id

    async def api_list_files(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        active_only = request.query_params.get("active_only", "true").lower() not in {"0", "false", "no"}
        bot_id = request.query_params.get("bot_id", "").strip()
        try:
            target_rt, target_sid = await _resolve_file_target(bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        files = target_rt.store.list_file_bindings(session_id=target_sid, active_only=active_only)
        return JSONResponse(
            {
                "files": [
                    {
                        "id": f.id,
                        "filename": f.filename,
                        "version": f.version,
                        "artifact_id": f.artifact_id,
                        "mime": f.mime,
                        "size_bytes": f.size_bytes,
                        "sha256": f.sha256,
                        "status": f.status,
                    }
                    for f in files
                ]
            }
        )

    async def api_attach_file(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        rel_path = str(body.get("path", "")).strip()
        if not rel_path:
            return _json_error(400, "path is required.", code="bad_request")
        bot_id = str(body.get("bot_id", "")).strip()
        try:
            target_rt, target_sid = await _resolve_file_target(bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        # Confine attachable files strictly inside workspace and block L3 sensitive secret files
        candidate = (runtime.cwd / rel_path).resolve() if not Path(rel_path).is_absolute() else Path(rel_path).resolve()
        try:
            rel_posix = candidate.relative_to(runtime.cwd).as_posix()
        except ValueError:
            return _json_error(403, f"Path escapes workspace root ({runtime.cwd}).", code="forbidden")
        if is_sensitive_workspace_path(rel_posix):
            return _json_error(403, f"Hard-denied sensitive secret path: {rel_posix}", code="forbidden")
        try:
            if bot_id:
                binding = target_rt.harness.attach_file(candidate, session_id=target_sid, task_id=target_rt.active_task_id)
            else:
                binding = target_rt.attach_file(candidate)
        except (FileNotFoundError, ValueError, PermissionError) as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "id": binding.id,
                "filename": binding.filename,
                "version": binding.version,
                "artifact_id": binding.artifact_id,
                "mime": binding.mime,
                "size_bytes": binding.size_bytes,
                "status": binding.status,
            },
            status_code=201,
        )

    async def api_upload_file(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_UPLOAD_BODY_BYTES:
                return _json_error(
                    413,
                    f"Upload payload exceeds maximum allowed size ({MAX_UPLOAD_BODY_BYTES} bytes).",
                    code="payload_too_large",
                )
        try:
            payload = json.loads(bytes(buf).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_error(400, f"Invalid JSON upload body: {exc}", code="bad_request")
        if not isinstance(payload, dict):
            return _json_error(400, "JSON body must be an object.", code="bad_request")

        raw_name = str(payload.get("filename", "")).strip()
        clean_name = Path(raw_name.replace("\\", "/")).name.strip()
        if not clean_name or clean_name in {".", ".."} or "\x00" in clean_name:
            return _json_error(400, "A valid filename is required.", code="bad_request")
        if is_sensitive_workspace_path(clean_name):
            return _json_error(403, f"Hard-denied sensitive secret filename: {clean_name}", code="forbidden")

        b64_data = str(payload.get("content_base64", "")).strip()
        if not b64_data:
            return _json_error(400, "content_base64 is required.", code="bad_request")
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, ValueError):
            return _json_error(400, "Invalid base64 file content.", code="bad_request")
        if len(raw_bytes) > runtime.blobs.max_bytes:
            return _json_error(
                413,
                f"Uploaded file '{clean_name}' ({len(raw_bytes)} bytes) exceeds max allowed ({runtime.blobs.max_bytes} bytes).",
                code="payload_too_large",
            )
        bot_id = str(payload.get("bot_id", "")).strip()
        try:
            target_rt, target_sid = await _resolve_file_target(bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        mime_hint = str(payload.get("mime", "")).strip() or None
        try:
            if bot_id:
                binding = target_rt.harness.attach_bytes(
                    clean_name,
                    raw_bytes,
                    session_id=target_sid,
                    task_id=target_rt.active_task_id,
                    mime=mime_hint,
                )
            else:
                binding = target_rt.attach_bytes(clean_name, raw_bytes, mime=mime_hint)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "id": binding.id,
                "filename": binding.filename,
                "version": binding.version,
                "artifact_id": binding.artifact_id,
                "mime": binding.mime,
                "size_bytes": binding.size_bytes,
                "sha256": binding.sha256,
                "status": binding.status,
            },
            status_code=201,
        )

    async def api_revoke_file(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        ref = request.path_params["binding_id"]
        bot_id = request.query_params.get("bot_id", "").strip()
        if not bot_id:
            try:
                body = await _read_json_object(request)
                bot_id = str(body.get("bot_id", "")).strip()
            except ValueError:
                bot_id = ""
        try:
            target_rt, target_sid = await _resolve_file_target(bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        try:
            if bot_id:
                revoked = target_rt.harness.revoke_files(ref, session_id=target_sid)
                if not target_rt._prompt_running and target_rt.session.id == target_sid:
                    target_rt._revocation_revision = target_rt.store.revocation_revision()
                    target_rt._reload_history()
            else:
                revoked = target_rt.revoke_files(ref)
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse({"revoked": [r.id for r in revoked], "count": len(revoked)})

    async def api_get_artifact(request: Request) -> Response:
        if err := require_auth(request):
            return err
        artifact_id = request.path_params["artifact_id"]
        req_session_id = request.query_params.get("session_id", "").strip() or None
        try:
            art = await asyncio.to_thread(resolve_artifact, runtime, artifact_id, session_id=req_session_id)
        except ValueError as exc:
            return _json_error(400, str(exc), code="invalid_artifact_id")
        except ArtifactRevokedError as exc:
            return _json_error(410, str(exc), code="revoked")
        except FileNotFoundError as exc:
            return _json_error(404, str(exc), code="not_found")
        safe_filename = re.sub(r'[^A-Za-z0-9._-]', "_", Path(art.filename).name) or f"{art.artifact_id}"
        return Response(
            content=art.data,
            media_type=art.media_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Content-Disposition": f'inline; filename="{safe_filename}"',
                "Cache-Control": "private, no-store",
                "ETag": f'"{art.sha256}"',
            },
        )

    async def api_extensions(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        return JSONResponse(
            {
                "skills": [
                    {"name": s.name, "plugin": s.plugin, "description": s.description, "path": str(s.path)}
                    for s in runtime.skills_ext.skills
                ],
                "prompts": [
                    {"name": p.name, "plugin": p.plugin, "description": p.description}
                    for p in runtime.skills_ext.prompts
                ],
                "mcp_servers": [
                    {
                        "name": s.name,
                        "state": s.state,
                        "tools": list(s.tool_names),
                        "detail": s.detail,
                    }
                    for s in runtime.mcp_ext.statuses
                ],
                "browser": runtime.probe_browser_status().to_dict(),
                "tools": [
                    {"name": n, "tier": t, "description": d.splitlines()[0] if d else ""}
                    for n, t, d in runtime.list_tools_with_tiers()
                ],
            }
        )

    async def api_reload_extensions(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        summary = await runtime.reload_extensions()
        bot_pool.refresh_all_tools()
        return JSONResponse(summary)

    async def api_list_approvals(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        return JSONResponse({"approvals": broker.list_pending()})

    async def api_resolve_approval(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        approval_id = request.path_params["approval_id"]
        try:
            body = await _read_json_object(request)
            decision = str(body.get("decision", "")).strip()
            result = broker.resolve(approval_id, decision)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(result)

    return [
        Route("/api/sessions", api_list_sessions, methods=["GET"]),
        Route("/api/sessions", api_create_session, methods=["POST"]),
        Route("/api/sessions/{session_id}/messages", api_session_messages, methods=["GET"]),
        Route("/api/sessions/{session_id}/resume", api_resume_session, methods=["POST"]),
        Route("/api/sessions/{session_id}", api_rename_session, methods=["PATCH"]),
        Route("/api/sessions/{session_id}/clear", api_clear_session, methods=["POST"]),
        Route("/api/models", api_list_models, methods=["GET"]),
        Route("/api/models/catalog", api_model_catalog, methods=["GET"]),
        Route("/api/models/select", api_select_model, methods=["POST"]),
        Route("/api/models/profiles", api_upsert_model_profile, methods=["POST"]),
        Route("/api/models/profiles/{profile_name}", api_delete_model_profile, methods=["DELETE"]),
        Route("/api/mode", api_set_mode, methods=["POST"]),
        Route("/api/network", api_set_network, methods=["POST"]),
        Route("/api/files", api_list_files, methods=["GET"]),
        Route("/api/files/attach", api_attach_file, methods=["POST"]),
        Route("/api/files/upload", api_upload_file, methods=["POST"]),
        Route("/api/files/{binding_id}/revoke", api_revoke_file, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}", api_get_artifact, methods=["GET"]),
        Route("/api/extensions", api_extensions, methods=["GET"]),
        Route("/api/extensions/reload", api_reload_extensions, methods=["POST"]),
        Route("/api/approvals", api_list_approvals, methods=["GET"]),
        Route("/api/approvals/{approval_id}", api_resolve_approval, methods=["POST"]),
    ]
