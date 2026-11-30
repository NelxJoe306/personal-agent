from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pi_python import AssistantMessage, Event, ImageContent, TextContent, ToolResultMessage, UserMessage
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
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
from ..daemon import (
    DaemonAlreadyRunningError,
    DeliveryResult,
    NotificationRecord,
    PersistentRouterSessionHandler,
    PersonalAgentDaemon,
    build_notifiers_from_config,
    load_daemon_config,
)
from ..daemon.router import EventRouter
from ..documents import MAX_IMAGE_BYTES, detect_image_mime
from ..mail import MailEventIngestor
from ..orchestrator.models import SubagentEvent
from ..permissions import PERMISSION_MODES, is_sensitive_workspace_path, redact_audit_text
from ..runtime import AgentRuntime
from .approvals import ApprovalBroker
from .artifacts import ArtifactRevokedError, resolve_artifact
from .auth import (
    DEFAULT_ALLOWED_ORIGINS,
    generate_server_token,
    normalize_allowed_origins,
    validate_loopback_host,
    verify_bearer_header,
)
from .webhooks import (
    WebhookAuthError,
    WebhookDeliveryStore,
    WebhookProcessor,
    WebhookSourceConfig,
)

SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

MAX_WEBHOOK_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB hard cap on inbound signed webhook payloads
MAX_UPLOAD_BODY_BYTES = 14 * 1024 * 1024  # ~10 MiB raw file after base64 overhead
_ARTIFACT_ID_INLINE_RE = re.compile(r"\bart_[0-9a-f]{16}\b")


def format_loopback_url(host: str, port: int) -> str:
    clean = host.strip()
    if ":" in clean and not clean.startswith("["):
        return f"http://[{clean}]:{port}"
    return f"http://{clean}:{port}"


def _parse_int_param(
    request: Request,
    name: str,
    default: int,
    *,
    min_val: int,
    max_val: int,
) -> int:
    raw = request.query_params.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Query parameter '{name}' must be an integer (got '{raw}').") from exc
    return max(min_val, min(parsed, max_val))


def _sse_frame(event_name: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")


def _serialize_message(msg: Any) -> dict[str, Any]:
    if isinstance(msg, UserMessage):
        content = msg.content
        if isinstance(content, str):
            text = content
            images: list[dict[str, str]] = []
        else:
            text_parts: list[str] = []
            images = []
            for block in content:
                if isinstance(block, TextContent):
                    text_parts.append(block.text)
                elif isinstance(block, ImageContent):
                    images.append({"media_type": block.media_type})
            text = "\n".join(text_parts)
        return {"role": "user", "text": text, "images": images, "timestamp": getattr(msg, "timestamp", 0)}
    if isinstance(msg, AssistantMessage):
        text = "".join(b.text for b in msg.content if isinstance(b, TextContent))
        thinking = "".join(
            getattr(b, "thinking", "") for b in msg.content if getattr(b, "type", "") == "thinking"
        )
        tool_calls = [
            {"id": getattr(b, "id", ""), "name": getattr(b, "name", ""), "arguments": getattr(b, "arguments", {})}
            for b in msg.content
            if getattr(b, "type", "") == "tool_call"
        ]
        return {
            "role": "assistant",
            "text": text,
            "thinking": thinking,
            "tool_calls": tool_calls,
            "timestamp": getattr(msg, "timestamp", 0),
        }
    if isinstance(msg, ToolResultMessage):
        text = "\n".join(b.text for b in msg.content if isinstance(b, TextContent))
        return {
            "role": "tool_result",
            "tool_name": getattr(msg, "tool_name", ""),
            "tool_call_id": getattr(msg, "tool_call_id", ""),
            "is_error": bool(getattr(msg, "is_error", False)),
            "text": text,
            "timestamp": getattr(msg, "timestamp", 0),
        }
    return {"role": getattr(msg, "role", "unknown"), "text": str(getattr(msg, "content", ""))}


def _short_arg_preview(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "command", "pattern", "query", "url", "action", "subject", "to", "name", "task_id"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return redact_audit_text(" ".join(val.split()))[:80]
    return ""


class _GlobalEventHub:
    """In-memory pub/sub fan-out for /api/events global SSE subscribers (tray notifications, webhooks, inbox)."""

    def __init__(self, *, max_queue: int = 128) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._max_queue = max_queue

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((event_name, payload))
            except asyncio.QueueFull:
                pass


logger = logging.getLogger(__name__)


_AVATAR_SUFFIX_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class _ServerEventHubNotifier:
    """Notifier plugin that broadcasts routed daemon notifications directly to /api/events SSE clients and pushes to the push Bot."""

    name = "desktop_sse"

    def __init__(self, hub: _GlobalEventHub, bot_store: BotStore | None = None) -> None:
        self._hub = hub
        self._bot_store = bot_store

    async def send(self, notification: NotificationRecord) -> DeliveryResult:
        push_bot_id = ""
        if self._bot_store is not None:
            try:
                push_bot_id = await asyncio.to_thread(
                    self._bot_store.append_push_to_bot,
                    notification.title,
                    notification.body,
                    artifact_ids=notification.artifact_ids,
                )
            except Exception:
                logger.debug("Failed appending notification to push Bot", exc_info=True)
        self._hub.publish(
            "notification",
            {
                "id": notification.id,
                "event_id": notification.event_id,
                "approval_id": notification.approval_id,
                "session_id": notification.session_id,
                "bot_id": push_bot_id,
                "level": notification.level.value,
                "title": notification.title,
                "body": notification.body,
                "artifact_ids": list(notification.artifact_ids),
                "created_at": notification.created_at,
            },
        )
        return DeliveryResult(channel=self.name, ok=True, detail="broadcast to desktop SSE")


@dataclass(slots=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = field(default_factory=generate_server_token)
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS
    approval_timeout_seconds: float = 300.0
    webhook_sources: dict[str, WebhookSourceConfig] = field(default_factory=dict)
    webhooks_db_path: Path | None = None
    event_router: EventRouter | None = None
    embedded_daemon: bool = False
    clock: Callable[[], float] = time.time


def _json_error(status_code: int, message: str, *, code: str = "error") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status_code)


async def _read_json_object(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    return data


def create_server_app(
    runtime: AgentRuntime,
    *,
    config: ServerConfig | None = None,
    close_runtime_on_shutdown: bool = False,
    on_startup: Callable[[], None] | None = None,
) -> Starlette:
    """Create the M6-A headless Starlette HTTP + SSE application wrapping an AgentRuntime."""
    cfg = config or ServerConfig()
    validate_loopback_host(cfg.host)
    token = cfg.token.strip() or generate_server_token()
    allowed_origins = normalize_allowed_origins(cfg.allowed_origins)

    event_hub = _GlobalEventHub()
    bot_store = BotStore(runtime.paths.bots_config_path, runtime.store, cwd=runtime.cwd)
    broker = ApprovalBroker(timeout_seconds=cfg.approval_timeout_seconds)
    runtime.set_approval_handler(broker.handle_approval)

    # Single persistent dispatcher avoids leaking per-turn subscriptions on runtime._agent
    active_event_sink: list[Callable[[Event], None] | None] = [None]

    def _dispatch_agent_event(event: Event) -> None:
        sink = active_event_sink[0]
        if sink is not None:
            sink(event)

    runtime.subscribe(_dispatch_agent_event)

    webhooks_db = cfg.webhooks_db_path or (runtime.paths.home / "webhooks.db")
    webhook_store = WebhookDeliveryStore(webhooks_db)
    webhook_processor = WebhookProcessor(
        sources=cfg.webhook_sources,
        delivery_store=webhook_store,
        daemon_store=runtime.daemon_store,
        router=cfg.event_router,
        clock=cfg.clock,
        on_delivery_event=lambda rec: event_hub.publish("webhook_delivery", rec),
    )

    # Synchronous busy flag eliminates TOCTOU race between HTTP handler entry and StreamingResponse iteration
    chat_busy: list[bool] = [False]

    def _require_auth(request: Request) -> JSONResponse | None:
        if not verify_bearer_header(request.headers.get("authorization"), token):
            return _json_error(401, "Missing or invalid Bearer token.", code="unauthorized")
        return None

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    async def api_status(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        stats = runtime.get_stats()
        browser = runtime.probe_browser_status().to_dict()
        try:
            daemon_counts = runtime.daemon_store.summary_counts()
        except Exception:
            daemon_counts = {"unread_notifications": 0, "pending_approvals": 0}
        return JSONResponse(
            {
                "workspace": str(runtime.cwd),
                "home": str(runtime.paths.home),
                "provider": runtime.active_provider_name,
                "model": runtime.active_model_name,
                "resolved_model": runtime.resolved_model_name,
                "thinking_level": runtime._thinking_level,
                "permission_mode": runtime.permissions.mode,
                "sandbox_mode": runtime.sandbox_mode,
                "is_ready": runtime.is_ready,
                "session": {
                    "id": stats.session_id,
                    "title": stats.title,
                    "message_count": stats.message_count,
                    "estimated_tokens": stats.estimated_tokens,
                    "model_calls": stats.model_calls,
                    "total_duration_ms": stats.total_duration_ms,
                },
                "browser": browser,
                "unread_notifications": int(daemon_counts.get("unread_notifications", 0)),
                "pending_approvals": len(broker.list_pending()),
            }
        )

    async def api_list_sessions(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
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
        if err := _require_auth(request):
            return err
        session_id = request.path_params["session_id"]
        if runtime.store.get_session(session_id) is None and session_id != runtime.session.id:
            return _json_error(404, f"Session not found: {session_id}", code="not_found")
        try:
            offset = _parse_int_param(request, "offset", 0, min_val=0, max_val=1_000_000)
            limit = _parse_int_param(request, "limit", 50, min_val=1, max_val=500)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        msgs = runtime.store.load_messages(session_id)
        sliced = msgs[offset : offset + limit]
        return JSONResponse(
            {
                "session_id": session_id,
                "total": len(msgs),
                "offset": offset,
                "limit": limit,
                "messages": [_serialize_message(m) for m in sliced],
            }
        )

    async def api_resume_session(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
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
        if err := _require_auth(request):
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
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
            return _json_error(409, "Cannot clear session while a chat turn is running.", code="busy")
        rec = await runtime.new_session()
        return JSONResponse({"status": "cleared", "new_session_id": rec.id})

    async def api_list_models(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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
        if err := _require_auth(request):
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
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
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
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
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
        return JSONResponse({"deleted": name})

    async def api_select_model(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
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
        except (KeyError, ValueError) as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "active_profile": runtime.config.active_profile,
                "model": runtime.active_model_name,
                "resolved_model": runtime.resolved_model_name,
                "thinking_level": runtime._thinking_level,
            }
        )

    async def api_set_mode(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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
        return JSONResponse({"permission_mode": new_mode, "available_modes": list(PERMISSION_MODES)})

    async def api_list_files(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        active_only = request.query_params.get("active_only", "true").lower() not in {"0", "false", "no"}
        files = runtime.list_attached_files(active_only=active_only)
        return JSONResponse(
            {
                "files": [
                    {
                        "id": f.id,
                        "filename": f.filename,
                        "version": f.version,
                        "artifact_id": f.artifact_id,
                        "size_bytes": f.size_bytes,
                        "sha256": f.sha256,
                        "status": f.status,
                    }
                    for f in files
                ]
            }
        )

    async def api_attach_file(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        rel_path = str(body.get("path", "")).strip()
        if not rel_path:
            return _json_error(400, "path is required.", code="bad_request")
        # Confine attachable files strictly inside workspace and block L3 sensitive secret files
        candidate = (runtime.cwd / rel_path).resolve() if not Path(rel_path).is_absolute() else Path(rel_path).resolve()
        try:
            rel_posix = candidate.relative_to(runtime.cwd).as_posix()
        except ValueError:
            return _json_error(403, f"Path escapes workspace root ({runtime.cwd}).", code="forbidden")
        if is_sensitive_workspace_path(rel_posix):
            return _json_error(403, f"Hard-denied sensitive secret path: {rel_posix}", code="forbidden")
        try:
            binding = runtime.attach_file(candidate)
        except (FileNotFoundError, ValueError, PermissionError) as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "id": binding.id,
                "filename": binding.filename,
                "version": binding.version,
                "artifact_id": binding.artifact_id,
                "size_bytes": binding.size_bytes,
                "status": binding.status,
            },
            status_code=201,
        )

    async def api_upload_file(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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
        mime_hint = str(payload.get("mime", "")).strip() or None
        try:
            binding = runtime.attach_bytes(clean_name, raw_bytes, mime=mime_hint)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "id": binding.id,
                "filename": binding.filename,
                "version": binding.version,
                "artifact_id": binding.artifact_id,
                "size_bytes": binding.size_bytes,
                "sha256": binding.sha256,
                "status": binding.status,
            },
            status_code=201,
        )

    async def api_revoke_file(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        ref = request.path_params["binding_id"]
        try:
            revoked = runtime.revoke_files(ref)
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse({"revoked": [r.id for r in revoked], "count": len(revoked)})

    async def api_get_artifact(request: Request) -> Response:
        if err := _require_auth(request):
            return err
        artifact_id = request.path_params["artifact_id"]
        try:
            art = resolve_artifact(runtime, artifact_id)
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
        if err := _require_auth(request):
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
                        "tools": list(s.tools),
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
        if err := _require_auth(request):
            return err
        summary = await runtime.reload_extensions()
        return JSONResponse(summary)

    async def api_list_approvals(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        return JSONResponse({"approvals": broker.list_pending()})

    async def api_resolve_approval(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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

    async def api_chat_abort(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        denied = broker.deny_all()
        runtime.abort()
        return JSONResponse({"aborted": True, "denied_approvals": denied})

    async def api_chat_stream(request: Request) -> Response:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        message = str(body.get("message", "")).strip()
        if not message:
            return _json_error(400, "message cannot be empty.", code="bad_request")
        requested_sid = str(body.get("session_id", "")).strip()
        requested_bot_id = str(body.get("bot_id", "")).strip()
        if chat_busy[0]:
            return _json_error(409, "Another chat turn is currently running.", code="busy")
        chat_busy[0] = True

        async def _stream() -> AsyncIterator[bytes]:
            try:
                if requested_bot_id:
                    bot = bot_store.get_bot(requested_bot_id)
                    if bot is None:
                        yield _sse_frame("error", {"message": f"Bot not found: {requested_bot_id}"})
                        return
                    runtime.set_active_bot_persona(bot.name, bot.persona)
                    requested_sid_eff = bot.session_id
                else:
                    requested_sid_eff = requested_sid
                if requested_sid_eff and requested_sid_eff != runtime.session.id:
                    try:
                        await runtime.resume_session(requested_sid_eff)
                    except KeyError as exc:
                        yield _sse_frame("error", {"message": str(exc)})
                        return

                queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
                tool_calls_count = 0
                tool_names_by_call: dict[str, str] = {}
                started_at = time.monotonic()

                def _emit(name: str, payload: dict[str, Any]) -> None:
                    queue.put_nowait((name, payload))

                def _on_agent_event(event: Event) -> None:
                    nonlocal tool_calls_count
                    if event.type == "message_update":
                        delta_type = event.data.get("delta_type")
                        delta = event.data.get("delta", "")
                        if delta_type == "thinking_delta" and delta:
                            _emit("thinking_delta", {"delta": str(delta)})
                        elif delta_type == "text_delta" and delta:
                            _emit("text_delta", {"delta": str(delta)})
                    elif event.type == "tool_execution_start":
                        tool_calls_count += 1
                        name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
                        call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
                        if call_id:
                            tool_names_by_call[call_id] = name
                        args = event.data.get("arguments") if "arguments" in event.data else event.data.get("args")
                        _emit(
                            "tool_start",
                            {
                                "call_id": call_id,
                                "tool_name": name,
                                "short_arg": _short_arg_preview(args),
                            },
                        )
                    elif event.type == "tool_execution_end":
                        call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
                        name = str(
                            event.data.get("tool_name")
                            or event.data.get("name")
                            or tool_names_by_call.pop(call_id, "")
                            or "tool"
                        )
                        result = event.data.get("result") or {}
                        blocks = result.get("content") or []
                        full_out = "\n".join(
                            str(b.get("text", "[image]")) for b in blocks if isinstance(b, dict)
                        ).strip()
                        is_err = bool(
                            event.data.get("is_error") or (isinstance(result, dict) and result.get("is_error"))
                        )
                        artifact_ids = list(dict.fromkeys(_ARTIFACT_ID_INLINE_RE.findall(full_out)))
                        _emit(
                            "tool_end",
                            {
                                "call_id": call_id,
                                "tool_name": name,
                                "is_error": is_err,
                                "preview": redact_audit_text(" ".join(full_out.split()))[:160],
                                "artifact_ids": artifact_ids,
                            },
                        )

                def _on_subagent(ev: SubagentEvent) -> None:
                    _emit(
                        "subagent_event",
                        {
                            "subagent_index": ev.subagent_index,
                            "task_id": ev.task_id,
                            "run_id": ev.run_id,
                            "title": ev.title,
                            "attempt": ev.attempt,
                            "kind": ev.kind,
                            "delta": ev.delta,
                            "tool_name": ev.tool_name,
                            "short_arg": ev.short_arg,
                            "status": ev.status,
                            "is_error": ev.is_error,
                        },
                    )

                broker.set_event_callback(_emit)
                active_event_sink[0] = _on_agent_event
                unsub_subagent = runtime.subscribe_subagent(_on_subagent)

                async def _runner() -> None:
                    try:
                        _emit("turn_start", {"session_id": runtime.session.id, "user_message": message})
                        result = await runtime.prompt(message)
                        final_text = ""
                        for msg in reversed(result.messages):
                            if isinstance(msg, AssistantMessage):
                                text = "".join(b.text for b in msg.content if isinstance(b, TextContent)).strip()
                                if text:
                                    final_text = text
                                    break
                        stats = runtime.get_stats()
                        elapsed_ms = int((time.monotonic() - started_at) * 1000)
                        _emit(
                            "telemetry",
                            {
                                "duration_ms": elapsed_ms,
                                "model_calls": stats.model_calls,
                                "estimated_tokens": stats.estimated_tokens,
                                "context_window": runtime.harness.context_window,
                                "tool_calls": tool_calls_count,
                                "provider": runtime.active_provider_name,
                                "model": runtime.resolved_model_name or runtime.active_model_name,
                                "thinking_level": runtime._thinking_level,
                            },
                        )
                        _emit(
                            "turn_end",
                            {
                                "status": result.status,
                                "final_text": final_text,
                                "errors": [str(e) for e in (result.errors or [])],
                                "session_id": runtime.session.id,
                            },
                        )
                    except Exception as exc:
                        _emit("error", {"message": str(exc)})
                    finally:
                        queue.put_nowait(None)

                task = asyncio.create_task(_runner())
                try:
                    while True:
                        item = await queue.get()
                        if item is None:
                            break
                        yield _sse_frame(item[0], item[1])
                except asyncio.CancelledError:
                    broker.deny_all()
                    runtime.abort()
                    raise
                finally:
                    broker.set_event_callback(None)
                    active_event_sink[0] = None
                    unsub_subagent()
                    if not task.done():
                        broker.deny_all()
                        runtime.abort()
                        try:
                            await asyncio.wait_for(task, timeout=2.0)
                        except (TimeoutError, asyncio.CancelledError):
                            task.cancel()
            finally:
                chat_busy[0] = False

        try:
            return StreamingResponse(_stream(), media_type="text/event-stream", headers=SSE_HEADERS)
        except Exception:
            chat_busy[0] = False
            raise

    async def api_inbox(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        unread_only = request.query_params.get("unread_only", "").lower() in {"1", "true", "yes"}
        try:
            limit = _parse_int_param(request, "limit", 30, min_val=1, max_val=200)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        notifs = runtime.daemon_store.list_notifications(unread_only=unread_only, limit=limit)
        return JSONResponse(
            {
                "notifications": [
                    {
                        "id": n.id,
                        "event_id": n.event_id,
                        "approval_id": n.approval_id,
                        "session_id": n.session_id,
                        "level": n.level.value,
                        "title": n.title,
                        "body": n.body,
                        "artifact_ids": list(n.artifact_ids),
                        "read_at": n.read_at,
                        "created_at": n.created_at,
                    }
                    for n in notifs
                ]
            }
        )

    async def api_inbox_read(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        nid = str(body.get("notification_id", "")).strip()
        if nid:
            count = runtime.daemon_store.mark_notifications_read([nid])
            return JSONResponse({"marked": count, "notification_id": nid})
        count = runtime.daemon_store.mark_notifications_read()
        return JSONResponse({"marked": count})

    async def api_global_events(request: Request) -> Response:
        if err := _require_auth(request):
            return err
        once = request.query_params.get("once", "").lower() in {"1", "true", "yes"}

        async def _stream() -> AsyncIterator[bytes]:
            q = event_hub.subscribe()
            try:
                counts = runtime.daemon_store.summary_counts()
                yield _sse_frame(
                    "ready",
                    {
                        "unread_notifications": int(counts.get("unread_notifications", 0)),
                        "pending_approvals": len(broker.list_pending()),
                    },
                )
                if once:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        name, payload = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield _sse_frame(name, payload)
                    except TimeoutError:
                        yield b": heartbeat\n\n"
            finally:
                event_hub.unsubscribe(q)

        return StreamingResponse(_stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    async def api_webhook_ingest(request: Request) -> JSONResponse:
        source = request.path_params["source"]
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_WEBHOOK_BODY_BYTES:
                return _json_error(
                    413,
                    f"Webhook payload exceeds maximum allowed size ({MAX_WEBHOOK_BODY_BYTES} bytes).",
                    code="payload_too_large",
                )
        raw_body = bytes(buf)
        try:
            record, is_dup = await webhook_processor.handle(
                source=source,
                raw_body=raw_body,
                headers=dict(request.headers),
            )
        except KeyError as exc:
            return _json_error(404, str(exc), code="unknown_webhook_source")
        except WebhookAuthError as exc:
            return _json_error(401, str(exc), code="invalid_signature")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(
            {
                "idempotent": is_dup,
                "status": "duplicate" if is_dup else record.status.value,
                "delivery": record.to_dict(),
            },
            status_code=200 if is_dup else 202,
        )

    async def api_webhook_deliveries(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        source = request.query_params.get("source")
        try:
            limit = _parse_int_param(request, "limit", 50, min_val=1, max_val=200)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        items = webhook_store.list_deliveries(source=source, limit=limit)
        return JSONResponse({"deliveries": [d.to_dict() for d in items]})

    # --- Bot Identities, User Profile/Avatar & Home Dashboard ---

    async def api_list_bots(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        user, bots = await asyncio.to_thread(bot_store.list_bots_enriched)
        return JSONResponse({"user_profile": user.to_dict(), "bots": bots})

    async def api_create_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
            bot = await asyncio.to_thread(
                bot_store.create_bot,
                name=str(body.get("name", "")),
                tagline=str(body.get("tagline", "")),
                avatar_shape=str(body.get("avatar_shape", "blob")),
                avatar_color=str(body.get("avatar_color", "#3b82f6")),
                persona=str(body.get("persona", "")),
                pinned=bool(body.get("pinned", False)),
                receives_push=bool(body.get("receives_push", False)),
                preferred_profile=str(body.get("preferred_profile", "")),
                preferred_model=str(body.get("preferred_model", "")),
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse({"bot": bot_store.enrich_bot(bot)}, status_code=201)

    async def api_update_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        try:
            body = await _read_json_object(request)
            bot = await asyncio.to_thread(bot_store.update_bot, bot_id, body)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        if bot.session_id == runtime.session.id:
            runtime.set_active_bot_persona(bot.name, bot.persona)
        return JSONResponse({"bot": bot_store.enrich_bot(bot)})

    async def api_delete_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
            return _json_error(409, "Cannot delete a Bot while a chat turn is running.", code="busy")
        bot_id = request.path_params["bot_id"]
        existing = await asyncio.to_thread(bot_store.get_bot, bot_id)
        try:
            await asyncio.to_thread(bot_store.delete_bot, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        if existing is not None and existing.session_id == runtime.session.id:
            runtime.set_active_bot_persona("", "")
        return JSONResponse({"deleted": bot_id})

    async def api_activate_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
            return _json_error(409, "Cannot switch Bot while a chat turn is running.", code="busy")
        bot_id = request.path_params["bot_id"]
        bot = await asyncio.to_thread(bot_store.get_bot, bot_id)
        if bot is None:
            return _json_error(404, f"Bot not found: {bot_id}", code="not_found")
        try:
            _rec, msgs = await runtime.resume_session(bot.session_id)
        except KeyError:
            bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
            _rec, msgs = await runtime.resume_session(bot.session_id)
        runtime.set_active_bot_persona(bot.name, bot.persona)
        # Switch to Bot's preferred model profile if configured and valid
        if bot.preferred_profile and bot.preferred_profile in runtime.config.profiles:
            need_profile = runtime.config.active_profile != bot.preferred_profile
            need_model = bool(bot.preferred_model and runtime.active_model_name != bot.preferred_model)
            if need_profile or need_model:
                try:
                    await runtime.select_profile(
                        bot.preferred_profile,
                        model=bot.preferred_model or None,
                    )
                except Exception:
                    logger.debug("Bot preferred model switch skipped", exc_info=True)
        return JSONResponse(
            {
                "bot": bot_store.enrich_bot(bot),
                "messages": [_serialize_message(m) for m in msgs[-200:]],
            }
        )

    async def api_reset_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        if chat_busy[0]:
            return _json_error(409, "Cannot reset Bot while a chat turn is running.", code="busy")
        bot_id = request.path_params["bot_id"]
        try:
            bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        await runtime.resume_session(bot.session_id)
        runtime.set_active_bot_persona(bot.name, bot.persona)
        return JSONResponse({"bot": bot_store.enrich_bot(bot)})

    async def api_get_profile(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        user, _ = await asyncio.to_thread(bot_store.load)
        return JSONResponse({"user_profile": user.to_dict()})

    async def api_update_profile(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
            user = await asyncio.to_thread(
                bot_store.update_user_profile,
                name=str(body["name"]) if "name" in body else None,
                avatar_artifact_id=str(body["avatar_artifact_id"]) if "avatar_artifact_id" in body else None,
                avatar_color=str(body["avatar_color"]) if "avatar_color" in body else None,
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse({"user_profile": user.to_dict()})

    async def api_upload_avatar(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_UPLOAD_BODY_BYTES:
                return _json_error(413, "Avatar upload exceeds maximum allowed size.", code="payload_too_large")
        try:
            body = json.loads(bytes(buf).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_error(400, f"Invalid JSON body: {exc}", code="bad_request")
        if not isinstance(body, dict):
            return _json_error(400, "JSON body must be an object.", code="bad_request")
        b64_data = str(body.get("content_base64", "")).strip()
        if not b64_data:
            return _json_error(400, "content_base64 is required.", code="bad_request")
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, ValueError):
            return _json_error(400, "Invalid base64 image data.", code="bad_request")
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            return _json_error(413, f"Avatar image exceeds {MAX_IMAGE_BYTES} bytes.", code="payload_too_large")
        mime = detect_image_mime(raw_bytes)
        if mime is None:
            return _json_error(400, "Avatar must be a valid PNG, JPEG, WebP, or GIF image.", code="bad_request")
        stored = await asyncio.to_thread(
            runtime.blobs.put_bytes,
            raw_bytes,
            namespace="avatars",
            suffix=_AVATAR_SUFFIX_BY_MIME[mime],
        )
        target = str(body.get("target", "user")).strip() or "user"
        if target == "user":
            user = await asyncio.to_thread(bot_store.update_user_profile, avatar_artifact_id=stored.artifact_id)
            return JSONResponse({"artifact_id": stored.artifact_id, "user_profile": user.to_dict()}, status_code=201)
        try:
            bot = await asyncio.to_thread(bot_store.update_bot, target, {"avatar_artifact_id": stored.artifact_id})
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse({"artifact_id": stored.artifact_id, "bot": bot_store.enrich_bot(bot)}, status_code=201)

    async def api_home_dashboard(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        user, _ = await asyncio.to_thread(bot_store.load)
        recent_emails_raw = await asyncio.to_thread(runtime.mail_store.search_messages, "", limit=5)
        recent_emails = [
            {
                "id": m.id,
                "thread_id": m.thread_id,
                "account_id": m.account_id,
                "from": m.from_addr,
                "subject": m.subject,
                "snippet": m.snippet,
                "received_at": m.received_at,
                "is_outbound": m.is_outbound,
            }
            for m in recent_emails_raw
        ]
        notifs = await asyncio.to_thread(runtime.daemon_store.list_notifications, limit=10)
        counts = await asyncio.to_thread(runtime.daemon_store.summary_counts)
        return JSONResponse(
            {
                "workspace": str(runtime.cwd),
                "user_profile": user.to_dict(),
                "mail_configured": bool(runtime.mail_config.accounts),
                "recent_emails": recent_emails,
                "notifications": [
                    {
                        "id": n.id,
                        "title": n.title,
                        "body": n.body,
                        "level": n.level.value,
                        "read_at": n.read_at,
                        "created_at": n.created_at,
                        "artifact_ids": list(n.artifact_ids),
                    }
                    for n in notifs
                ],
                "unread_notifications": int(counts.get("unread_notifications", 0)),
                "pending_approvals": len(broker.list_pending()),
                "browser": runtime.probe_browser_status().to_dict(),
            }
        )

    async def api_mail_sync_now(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        adapters = runtime.get_mail_adapters()
        synced_total = 0
        errors: list[str] = []
        for aid, ad in adapters.items():
            if getattr(getattr(ad, "account", None), "adapter", "") != "imap_smtp":
                continue
            try:
                new_msgs = await asyncio.wait_for(ad.sync_and_enqueue(runtime.mail_store, None), timeout=15.0)
                synced_total += len(new_msgs)
            except Exception as exc:
                errors.append(f"{aid}: {type(exc).__name__}: {exc}")
        recent = await asyncio.to_thread(runtime.mail_store.search_messages, "", limit=5)
        return JSONResponse(
            {
                "synced_count": synced_total,
                "errors": errors,
                "recent_emails": [
                    {
                        "id": m.id,
                        "thread_id": m.thread_id,
                        "account_id": m.account_id,
                        "from": m.from_addr,
                        "subject": m.subject,
                        "snippet": m.snippet,
                        "received_at": m.received_at,
                        "is_outbound": m.is_outbound,
                    }
                    for m in recent
                ],
            }
        )

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
        Route("/api/home", api_home_dashboard, methods=["GET"]),
        Route("/api/mail/sync", api_mail_sync_now, methods=["POST"]),
        Route("/api/bots", api_list_bots, methods=["GET"]),
        Route("/api/bots", api_create_bot, methods=["POST"]),
        Route("/api/bots/{bot_id}", api_update_bot, methods=["PATCH"]),
        Route("/api/bots/{bot_id}", api_delete_bot, methods=["DELETE"]),
        Route("/api/bots/{bot_id}/activate", api_activate_bot, methods=["POST"]),
        Route("/api/bots/{bot_id}/reset", api_reset_bot, methods=["POST"]),
        Route("/api/profile", api_get_profile, methods=["GET"]),
        Route("/api/profile", api_update_profile, methods=["PATCH"]),
        Route("/api/profile/avatar", api_upload_avatar, methods=["POST"]),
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
        Route("/api/files", api_list_files, methods=["GET"]),
        Route("/api/files/attach", api_attach_file, methods=["POST"]),
        Route("/api/files/upload", api_upload_file, methods=["POST"]),
        Route("/api/files/{binding_id}/revoke", api_revoke_file, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}", api_get_artifact, methods=["GET"]),
        Route("/api/extensions", api_extensions, methods=["GET"]),
        Route("/api/extensions/reload", api_reload_extensions, methods=["POST"]),
        Route("/api/approvals", api_list_approvals, methods=["GET"]),
        Route("/api/approvals/{approval_id}", api_resolve_approval, methods=["POST"]),
        Route("/api/chat/stream", api_chat_stream, methods=["POST"]),
        Route("/api/chat/abort", api_chat_abort, methods=["POST"]),
        Route("/api/inbox", api_inbox, methods=["GET"]),
        Route("/api/inbox/read", api_inbox_read, methods=["POST"]),
        Route("/api/events", api_global_events, methods=["GET"]),
        Route("/api/webhooks/deliveries", api_webhook_deliveries, methods=["GET"]),
        Route("/api/webhooks/{source}", api_webhook_ingest, methods=["POST"]),
    ]

    @asynccontextmanager
    async def _lifespan(_app: Starlette) -> AsyncIterator[None]:
        daemon_stop: asyncio.Event | None = None
        daemon_task: asyncio.Task[None] | None = None

        if cfg.embedded_daemon:
            daemon_stop = asyncio.Event()

            async def _tail_notifications(stop_ev: asyncio.Event) -> None:
                seen_ids = {n.id for n in runtime.daemon_store.list_notifications(limit=100)}
                while not stop_ev.is_set():
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=2.0)
                        break
                    except TimeoutError:
                        pass
                    try:
                        latest = await asyncio.to_thread(runtime.daemon_store.list_notifications, limit=30)
                        for n in reversed(latest):
                            if n.id not in seen_ids:
                                seen_ids.add(n.id)
                                push_bot_id = ""
                                try:
                                    push_bot_id = await asyncio.to_thread(
                                        bot_store.append_push_to_bot,
                                        n.title,
                                        n.body,
                                        artifact_ids=n.artifact_ids,
                                    )
                                except Exception:
                                    logger.debug("Notification tailer failed appending to push Bot", exc_info=True)
                                event_hub.publish(
                                    "notification",
                                    {
                                        "id": n.id,
                                        "event_id": n.event_id,
                                        "approval_id": n.approval_id,
                                        "session_id": n.session_id,
                                        "bot_id": push_bot_id,
                                        "level": n.level.value,
                                        "title": n.title,
                                        "body": n.body,
                                        "artifact_ids": list(n.artifact_ids),
                                        "created_at": n.created_at,
                                    },
                                )
                    except Exception:
                        logger.debug("Notification tailer poll error", exc_info=True)

            async def _run_embedded_daemon(stop_ev: asyncio.Event) -> None:
                try:
                    daemon_cfg = load_daemon_config(runtime.paths.daemon_config_path)
                    adapters = runtime.get_mail_adapters()
                    mail_ingestors = [
                        MailEventIngestor(ad, runtime.mail_store)
                        for ad in adapters.values()
                        if ad.account.adapter == "imap_smtp"
                    ]
                    router_handler = PersistentRouterSessionHandler(
                        daemon_store=runtime.daemon_store,
                        session_title=daemon_cfg.router_session_title,
                        runtime_factory=lambda sid: AgentRuntime(
                            cwd=runtime.cwd,
                            paths=runtime.paths,
                            session_id=sid,
                            allow_shell=False,
                            permission_mode="default",
                            tool_role="router",
                            auto_start_orchestrator=False,
                            mail_store=runtime.mail_store,
                            mail_config=runtime.mail_config,
                            mail_adapters=adapters,
                        ),
                    )
                    base_notifiers = build_notifiers_from_config(
                        desktop_toast=False,
                        webhooks=daemon_cfg.webhooks,
                    )
                    daemon_runner = PersonalAgentDaemon(
                        paths=runtime.paths,
                        config=daemon_cfg,
                        store=runtime.daemon_store,
                        router_handler=router_handler,
                        ingestors=mail_ingestors,
                        notifiers=[*base_notifiers, _ServerEventHubNotifier(event_hub, bot_store)],
                    )
                    await daemon_runner.run_forever(stop_ev)
                except DaemonAlreadyRunningError:
                    logger.info(
                        "Standalone personal-agent --daemon already holds lock; relaying notifications to desktop SSE."
                    )
                    await _tail_notifications(stop_ev)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Embedded daemon exited unexpectedly", exc_info=True)

            daemon_task = asyncio.create_task(_run_embedded_daemon(daemon_stop), name="server:embedded-daemon")

        if on_startup is not None:
            on_startup()
        try:
            yield
        finally:
            if daemon_stop is not None:
                daemon_stop.set()
            if daemon_task is not None:
                if not daemon_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(daemon_task), timeout=3.0)
                    except TimeoutError:
                        daemon_task.cancel()
                        await asyncio.gather(daemon_task, return_exceptions=True)
                    except Exception:
                        pass
            broker.deny_all()
            if close_runtime_on_shutdown:
                await runtime.aclose()

    app = Starlette(routes=routes, lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["Content-Disposition"],
    )
    app.state.token = token
    app.state.runtime = runtime
    app.state.approval_broker = broker
    app.state.webhook_store = webhook_store
    app.state.event_hub = event_hub
    app.state.bot_store = bot_store
    return app


def run_server(
    runtime: AgentRuntime,
    *,
    config: ServerConfig | None = None,
    emit_handshake: bool = True,
) -> None:
    """Bind the local loopback socket, start Uvicorn, and emit JSON handshake only after bind + ASGI startup."""
    import uvicorn

    cfg = config or ServerConfig()
    host = validate_loopback_host(cfg.host)
    bind_host = "127.0.0.1" if host == "localhost" else host
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((bind_host, cfg.port))
        sock.listen(64)
        actual_port = int(sock.getsockname()[1])
        url = format_loopback_url(host, actual_port)
        token_holder: list[str] = []

        def _emit_ready() -> None:
            if emit_handshake:
                handshake = {
                    "ready": True,
                    "url": url,
                    "token": token_holder[0],
                    "workspace": str(runtime.cwd),
                }
                print(json.dumps(handshake, ensure_ascii=False), flush=True)

        app = create_server_app(
            runtime,
            config=cfg,
            close_runtime_on_shutdown=True,
            on_startup=_emit_ready,
        )
        token_holder.append(app.state.token)
        uv_server = uvicorn.Server(
            uvicorn.Config(app, host=bind_host, port=actual_port, log_level="warning")
        )
        uv_server.run(sockets=[sock])
    finally:
        sock.close()
