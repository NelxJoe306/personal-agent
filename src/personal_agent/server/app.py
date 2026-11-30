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
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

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
    PersonalAgentDaemon,
    StatelessTriageRouterHandler,
    build_notifiers_from_config,
    load_daemon_config,
)
from ..daemon.router import EventRouter
from ..documents import IMAGE_SUFFIX_BY_MIME, MAX_IMAGE_BYTES, detect_image_mime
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


def _serialize_message(
    msg: Any,
    *,
    message_id: str = "",
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
        payload: dict[str, Any] = {
            "role": "user",
            "text": text,
            "images": images,
            "timestamp": getattr(msg, "timestamp", 0),
        }
        if message_id:
            payload["id"] = message_id
        return payload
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
        raw_usage = getattr(msg, "usage", None)
        usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
        payload = {
            "role": "assistant",
            "text": text,
            "thinking": thinking,
            "tool_calls": tool_calls,
            "timestamp": getattr(msg, "timestamp", 0),
            "provider": str(getattr(msg, "provider", "") or ""),
            "model": str(getattr(msg, "model", "") or ""),
            "duration_ms": int(getattr(msg, "duration_ms", 0) or 0),
            "usage": usage,
            "thinking_level": str(getattr(msg, "thinking_level", "") or ""),
            "stop_reason": str(getattr(msg, "stop_reason", "") or ""),
            "error": str(getattr(msg, "error", "") or ""),
        }
        if message_id:
            payload["id"] = message_id
        if telemetry:
            payload["telemetry"] = telemetry
        return payload
    if isinstance(msg, ToolResultMessage):
        text = "\n".join(b.text for b in msg.content if isinstance(b, TextContent))
        payload = {
            "role": "tool_result",
            "tool_name": getattr(msg, "tool_name", ""),
            "tool_call_id": getattr(msg, "tool_call_id", ""),
            "is_error": bool(getattr(msg, "is_error", False)),
            "text": text,
            "timestamp": getattr(msg, "timestamp", 0),
        }
        if message_id:
            payload["id"] = message_id
        return payload
    return {"role": getattr(msg, "role", "unknown"), "text": str(getattr(msg, "content", ""))}


def _compute_turn_telemetry(
    rt: AgentRuntime,
    result_messages: list[Any],
    *,
    elapsed_ms: int,
    ttft_ms: int,
    tool_calls_count: int,
) -> dict[str, Any]:
    in_tok = 0
    out_tok = 0
    cache_read = 0
    cache_write = 0
    for msg in result_messages:
        if isinstance(msg, AssistantMessage) and isinstance(getattr(msg, "usage", None), dict):
            u = msg.usage
            in_tok += int(u.get("input") or 0)
            out_tok += int(u.get("output") or 0)
            cache_read += int(u.get("cache_read") or 0)
            cache_write += int(u.get("cache_write") or 0)
    total_prompt = in_tok + cache_read + cache_write
    cache_hit_rate = round((cache_read / total_prompt) * 100.0, 1) if total_prompt > 0 else -1.0
    stats = rt.get_stats()
    return {
        "duration_ms": elapsed_ms,
        "ttft_ms": max(0, int(ttft_ms)),
        "model_calls": stats.model_calls,
        "estimated_tokens": stats.estimated_tokens,
        "context_window": rt.harness.context_window,
        "tool_calls": tool_calls_count,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cache_hit_rate": cache_hit_rate,
        "provider": rt.active_provider_name,
        "model": rt.resolved_model_name or rt.active_model_name,
        "thinking_level": rt._thinking_level,
    }


def _extract_turn_outcome(result: Any) -> tuple[str, list[str]]:
    final_text = ""
    collected_errors: list[str] = [str(e) for e in (getattr(result, "errors", None) or []) if str(e).strip()]
    for msg in reversed(getattr(result, "messages", None) or []):
        if isinstance(msg, AssistantMessage):
            msg_err = getattr(msg, "error", None)
            if msg_err and str(msg_err).strip() and str(msg_err).strip() not in collected_errors:
                collected_errors.append(str(msg_err).strip())
            text = "".join(b.text for b in msg.content if isinstance(b, TextContent)).strip()
            if text and not final_text:
                final_text = text
    return final_text, collected_errors


def _friendly_tool_status(tool_name: str, short_arg: str = "") -> str:
    n = tool_name.lower()
    arg = short_arg.lower()
    if n == "share_image":
        return "正在整理截图..."
    if "email" in n or "mail" in n or n == "list_threads":
        return "正在查阅邮件..."
    if n in {"web_fetch", "manage_browser"} or "ego-browser" in arg:
        return "正在查看网页..."
    if n in {"run_subagents", "dispatch_coding_task"}:
        return "正在协同处理..."
    if n in {"search_ledger", "fetch_messages"}:
        return "正在回忆记忆..."
    if n in {"read", "read_attached_file"}:
        return "正在查阅内容..."
    return "正在处理..."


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


def _serialize_notification(n: NotificationRecord, *, bot_id: str = "") -> dict[str, Any]:
    payload: dict[str, Any] = {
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
    if bot_id:
        payload["bot_id"] = bot_id
    return payload


def _serialize_email_summary(m: Any) -> dict[str, Any]:
    return {
        "id": m.id,
        "thread_id": m.thread_id,
        "account_id": m.account_id,
        "from": m.from_addr,
        "subject": m.subject,
        "snippet": m.snippet,
        "received_at": m.received_at,
        "is_outbound": m.is_outbound,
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
        self._hub.publish("notification", _serialize_notification(notification, bot_id=push_bot_id))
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

    @dataclass(slots=True)
    class _BotSlot:
        bot_id: str
        runtime: AgentRuntime
        owns_runtime: bool = False
        busy: bool = False
        active_turn_id: str = ""
        live_status: str = ""
        task: asyncio.Task[None] | None = None
        event_sink: Callable[[Event], None] | None = None
        pending_steers: list[str] = field(default_factory=list)
        needs_config_sync: bool = False
        needs_tools_sync: bool = False
        send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

        def dispatch(self, event: Event) -> None:
            if self.event_sink is not None:
                self.event_sink(event)

    class _BotPool:
        """Per-Bot runtime pool allowing concurrent multi-Bot chats and non-blocking switching."""

        def __init__(self) -> None:
            self.slots: dict[str, _BotSlot] = {}
            self._primary_owner_bot_id: str | None = None
            self._lock = asyncio.Lock()

        def is_primary_busy(self) -> bool:
            if chat_busy[0]:
                return True
            if self._primary_owner_bot_id and self._primary_owner_bot_id in self.slots:
                return self.slots[self._primary_owner_bot_id].busy
            return False

        def slot_for(self, bot_id: str) -> _BotSlot | None:
            return self.slots.get(bot_id)

        async def ensure_slot(self, bot: Any) -> _BotSlot:
            async with self._lock:
                existing = self.slots.get(bot.id)
                if existing is not None:
                    return existing
                # In unit tests with injected ScriptedProvider, reuse primary runtime so mocks stay deterministic.
                if runtime._injected_provider is not None or self._primary_owner_bot_id is None:
                    if self._primary_owner_bot_id is None:
                        self._primary_owner_bot_id = bot.id
                    slot = _BotSlot(bot_id=bot.id, runtime=runtime, owns_runtime=False)
                    self.slots[bot.id] = slot
                    return slot
                child = AgentRuntime(
                    cwd=runtime.cwd,
                    paths=runtime.paths,
                    session_id=bot.session_id,
                    allow_shell=runtime.allow_shell,
                    permission_mode=runtime.permissions.mode,
                    shared_mcp_ext=runtime.mcp_ext,
                    sandbox_mode=runtime.sandbox_mode,
                    docker_image=runtime._docker_image,
                    orchestrator_store=runtime.orchestrator_store,
                    auto_start_orchestrator=False,
                    on_orchestrator_task_ready=lambda _tid: runtime.ensure_orchestrator_running(),
                    restore_model=False,
                    mail_store=runtime.mail_store,
                    mail_config=runtime.mail_config,
                    mail_adapters=runtime.get_mail_adapters(),
                )
                child.set_approval_handler(broker.make_handler(bot.id))
                child.set_active_bot_persona(bot.name, bot.persona)
                slot = _BotSlot(bot_id=bot.id, runtime=child, owns_runtime=True, needs_config_sync=True)
                child.subscribe(slot.dispatch)
                self.slots[bot.id] = slot
                return slot

        async def sync_slot_config(self, slot: _BotSlot, bot: Any | None = None) -> None:
            if slot.busy:
                slot.needs_config_sync = True
                return
            rt = slot.runtime
            if rt is not runtime:
                if rt.permissions.mode != runtime.permissions.mode:
                    rt.set_permission_mode(runtime.permissions.mode, persist=False)
                # Always work on an isolated copy of AppConfig so per-Bot overrides never mutate global config
                rt.config = deepcopy(runtime.config)
            if bot is not None:
                rt.set_active_bot_persona(bot.name, bot.persona)

            # Determine target profile/model for this slot without persisting local Bot overrides globally
            pref_prof = (bot.preferred_profile if bot is not None else "") or ""
            pref_model = (bot.preferred_model if bot is not None else "") or ""
            if pref_prof and pref_prof in rt.config.profiles:
                target_name = pref_prof
                target_prof = rt.config.profiles[target_name]
                desired_model = pref_model or target_prof.model
                desired_thinking = target_prof.thinking_level
            else:
                target_name = runtime.config.active_profile or ""
                target_prof = rt.config.profiles.get(target_name) if target_name else None
                desired_model = target_prof.model if target_prof is not None else ""
                desired_thinking = target_prof.thinking_level if target_prof is not None else rt._thinking_level

            if target_name and target_name in rt.config.profiles and target_prof is not None:
                need_switch = (
                    rt.config.active_profile != target_name
                    or (desired_model and rt.active_model_name != desired_model)
                    or rt._thinking_level != desired_thinking
                )
                # Only apply non-persisting local switch when this slot is isolated OR explicitly using a Bot override
                if need_switch and (rt is not runtime or bool(pref_prof)):
                    try:
                        await rt.select_profile(
                            target_name,
                            model=desired_model or None,
                            thinking_level=desired_thinking,
                            persist=False,
                        )
                    except Exception:
                        logger.debug("Bot slot model sync skipped", exc_info=True)
            slot.needs_config_sync = False

        async def sync_all_idle(self) -> None:
            for slot in list(self.slots.values()):
                if slot.runtime is runtime:
                    continue
                if slot.busy:
                    slot.needs_config_sync = True
                else:
                    bot = await asyncio.to_thread(bot_store.get_bot, slot.bot_id)
                    await self.sync_slot_config(slot, bot)

        def refresh_all_tools(self) -> None:
            for slot in list(self.slots.values()):
                if slot.runtime is runtime:
                    continue
                if slot.busy:
                    slot.needs_tools_sync = True
                else:
                    slot.runtime.skills_ext.reload()
                    slot.runtime._rebuild_agent_tools()
                    slot.needs_tools_sync = False

        async def drop_slot(self, bot_id: str) -> None:
            slot = self.slots.pop(bot_id, None)
            if slot is None:
                return
            if self._primary_owner_bot_id == bot_id:
                self._primary_owner_bot_id = None
            if slot.task is not None and not slot.task.done():
                broker.deny_for_bot(bot_id)
                slot.runtime.abort()
                try:
                    await asyncio.wait_for(asyncio.shield(slot.task), timeout=2.0)
                except (TimeoutError, asyncio.CancelledError, Exception):
                    slot.task.cancel()
            if slot.owns_runtime:
                try:
                    await slot.runtime.aclose()
                except Exception:
                    pass

        async def aclose(self) -> None:
            for bid in list(self.slots.keys()):
                await self.drop_slot(bid)

    bot_pool = _BotPool()

    def _broadcast_approval(name: str, payload: dict[str, Any]) -> None:
        bid = str(payload.get("bot_id", "")).strip()
        if bid:
            slot = bot_pool.slot_for(bid)
            ev_name = f"bot_{name}"
            enriched = {**payload, "turn_id": slot.active_turn_id if slot else ""}
            if slot and name == "approval_required":
                slot.live_status = "等待你确认..."
            event_hub.publish(ev_name, enriched)

    broker.set_broadcast_callback(_broadcast_approval)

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
        bot_id = request.query_params.get("bot_id", "").strip()
        target_rt = runtime
        if bot_id:
            slot = bot_pool.slot_for(bot_id)
            if slot is not None:
                target_rt = slot.runtime
        stats = target_rt.get_stats()
        browser = runtime.probe_browser_status().to_dict()
        try:
            daemon_counts = runtime.daemon_store.summary_counts()
        except Exception:
            daemon_counts = {"unread_notifications": 0, "pending_approvals": 0}
        return JSONResponse(
            {
                "workspace": str(runtime.cwd),
                "home": str(runtime.paths.home),
                "provider": target_rt.active_provider_name,
                "model": target_rt.active_model_name,
                "resolved_model": target_rt.resolved_model_name,
                "thinking_level": target_rt._thinking_level,
                "permission_mode": runtime.permissions.mode,
                "sandbox_mode": runtime.sandbox_mode,
                "is_ready": target_rt.is_ready,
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
        if err := _require_auth(request):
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
        if bot_pool.is_primary_busy():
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
        if err := _require_auth(request):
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
        return JSONResponse({"deleted": name})

    async def api_select_model(request: Request) -> JSONResponse:
        if err := _require_auth(request):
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
        await bot_pool.sync_all_idle()
        return JSONResponse({"permission_mode": new_mode, "available_modes": list(PERMISSION_MODES)})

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
        if err := _require_auth(request):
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
        if err := _require_auth(request):
            return err
        summary = await runtime.reload_extensions()
        bot_pool.refresh_all_tools()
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
        try:
            body = await _read_json_object(request)
        except ValueError:
            body = {}
        target_bot_id = str(body.get("bot_id", "")).strip()
        if target_bot_id:
            slot = bot_pool.slot_for(target_bot_id)
            if slot is not None:
                denied = broker.deny_for_bot(target_bot_id)
                slot.pending_steers.clear()
                slot.runtime.abort()
                return JSONResponse({"aborted": True, "bot_id": target_bot_id, "denied_approvals": denied})
        denied = broker.deny_all()
        runtime.abort()
        return JSONResponse({"aborted": True, "denied_approvals": denied})

    async def api_chat_send(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        message = str(body.get("message", "")).strip()
        if not message:
            return _json_error(400, "message cannot be empty.", code="bad_request")
        bot_id = str(body.get("bot_id", "")).strip()
        if not bot_id:
            return _json_error(400, "bot_id is required.", code="bad_request")
        bot = await asyncio.to_thread(bot_store.get_bot, bot_id)
        if bot is None:
            return _json_error(404, f"Bot not found: {bot_id}", code="not_found")
        slot = await bot_pool.ensure_slot(bot)

        async with slot.send_lock:
            # If this Bot is already actively running a turn, steer (mid-turn interjection) without aborting!
            if slot.busy:
                steered_now = slot.runtime.steer(message)
                if not steered_now:
                    slot.pending_steers.append(message)
                event_hub.publish(
                    "bot_steered",
                    {
                        "bot_id": bot.id,
                        "turn_id": slot.active_turn_id,
                        "text": message,
                        "timestamp": int(time.time() * 1000),
                    },
                )
                return JSONResponse(
                    {"status": "steered", "bot_id": bot.id, "turn_id": slot.active_turn_id},
                    status_code=202,
                )

            # Prepare slot runtime for this Bot (serialized per-slot under send_lock; non-blocking across Bots)
            if slot.runtime is runtime and chat_busy[0]:
                return _json_error(409, "Primary stream is currently busy.", code="busy")
            if slot.runtime.session.id != bot.session_id:
                try:
                    await slot.runtime.resume_session(bot.session_id, restore_model=False)
                except KeyError:
                    bot = await asyncio.to_thread(bot_store.reset_bot_session, bot.id)
                    await slot.runtime.resume_session(bot.session_id, restore_model=False)
            await bot_pool.sync_slot_config(slot, bot)

            turn_id = f"turn_{uuid4().hex[:12]}"
            slot.busy = True
            slot.active_turn_id = turn_id
            slot.live_status = "思考中..."
            slot.pending_steers.clear()

            async def _run_bot_turn() -> None:
                rt = slot.runtime
                started_at = time.monotonic()
                first_token_at: float | None = None
                tool_calls_count = 0
                tool_names_by_call: dict[str, str] = {}

                def _pub(ev_name: str, payload: dict[str, Any]) -> None:
                    event_hub.publish(ev_name, {"bot_id": bot.id, "turn_id": turn_id, **payload})

                def _flush_pending_steers() -> None:
                    if not slot.pending_steers:
                        return
                    remaining: list[str] = []
                    for queued in slot.pending_steers:
                        if not rt.steer(queued):
                            remaining.append(queued)
                    slot.pending_steers = remaining

                def _on_agent_event(event: Event) -> None:
                    nonlocal first_token_at, tool_calls_count
                    if event.type == "turn_start":
                        _flush_pending_steers()
                    elif event.type == "message_update":
                        delta_type = event.data.get("delta_type")
                        delta = event.data.get("delta", "")
                        if delta_type == "thinking_delta" and delta:
                            if first_token_at is None:
                                first_token_at = time.monotonic()
                            slot.live_status = "思考中..."
                            _pub("bot_thinking_delta", {"delta": str(delta)})
                        elif delta_type == "text_delta" and delta:
                            if first_token_at is None:
                                first_token_at = time.monotonic()
                            slot.live_status = "正在输入..."
                            _pub("bot_text_delta", {"delta": str(delta)})
                    elif event.type == "tool_execution_start":
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        tool_calls_count += 1
                        name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
                        call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
                        if call_id:
                            tool_names_by_call[call_id] = name
                        args = event.data.get("arguments") if "arguments" in event.data else event.data.get("args")
                        short_arg = _short_arg_preview(args)
                        slot.live_status = _friendly_tool_status(name, short_arg)
                        _pub(
                            "bot_tool_start",
                            {"call_id": call_id, "tool_name": name, "short_arg": short_arg},
                        )
                    elif event.type == "tool_execution_end":
                        call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
                        name = str(
                            event.data.get("tool_name")
                            or event.data.get("name")
                            or tool_names_by_call.pop(call_id, "")
                            or "tool"
                        )
                        result_obj = event.data.get("result") or {}
                        blocks = result_obj.get("content") or []
                        full_out = "\n".join(
                            str(b.get("text", "[image]")) for b in blocks if isinstance(b, dict)
                        ).strip()
                        is_err = bool(
                            event.data.get("is_error") or (isinstance(result_obj, dict) and result_obj.get("is_error"))
                        )
                        artifact_ids = list(dict.fromkeys(_ARTIFACT_ID_INLINE_RE.findall(full_out)))
                        slot.live_status = "思考中..."
                        _pub(
                            "bot_tool_end",
                            {
                                "call_id": call_id,
                                "tool_name": name,
                                "is_error": is_err,
                                "preview": redact_audit_text(" ".join(full_out.split()))[:160],
                                "artifact_ids": artifact_ids,
                            },
                        )

                def _on_subagent(ev: SubagentEvent) -> None:
                    slot.live_status = "正在协同处理..."
                    _pub(
                        "bot_subagent_event",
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

                if rt is runtime:
                    active_event_sink[0] = _on_agent_event
                    rt.set_approval_handler(broker.make_handler(bot.id))
                else:
                    slot.event_sink = _on_agent_event
                unsub_subagent = rt.subscribe_subagent(_on_subagent)

                try:
                    _pub("bot_turn_start", {"session_id": rt.session.id, "user_message": message})
                    result = await rt.prompt(message)
                    final_text, collected_errors = _extract_turn_outcome(result)
                    elapsed_ms = int((time.monotonic() - started_at) * 1000)
                    ttft_ms = int((first_token_at - started_at) * 1000) if first_token_at is not None else 0
                    telemetry = _compute_turn_telemetry(
                        rt,
                        list(getattr(result, "messages", None) or []),
                        elapsed_ms=elapsed_ms,
                        ttft_ms=ttft_ms,
                        tool_calls_count=tool_calls_count,
                    )
                    if rt.last_persisted_assistant_id:
                        try:
                            await asyncio.to_thread(
                                rt.store.save_turn_telemetry,
                                rt.session.id,
                                rt.last_persisted_assistant_id,
                                telemetry,
                            )
                        except Exception:
                            logger.debug("Failed persisting turn telemetry", exc_info=True)
                    _pub("bot_telemetry", telemetry)
                    _pub(
                        "bot_turn_end",
                        {
                            "status": getattr(result, "status", "completed"),
                            "final_text": final_text,
                            "errors": collected_errors,
                            "session_id": rt.session.id,
                        },
                    )
                except Exception as exc:
                    _pub("bot_error", {"message": str(exc)})
                finally:
                    if rt is runtime:
                        active_event_sink[0] = None
                        rt.set_approval_handler(broker.handle_approval)
                    else:
                        slot.event_sink = None
                    unsub_subagent()
                    slot.busy = False
                    slot.active_turn_id = ""
                    slot.live_status = ""
                    slot.task = None
                    if slot.needs_config_sync:
                        try:
                            latest_bot = await asyncio.to_thread(bot_store.get_bot, bot.id)
                            await bot_pool.sync_slot_config(slot, latest_bot)
                        except Exception:
                            logger.debug("Deferred Bot slot config sync failed for %s", bot.id, exc_info=True)
                    if slot.needs_tools_sync and slot.runtime is not runtime:
                        try:
                            slot.runtime.skills_ext.reload()
                            slot.runtime._rebuild_agent_tools()
                            slot.needs_tools_sync = False
                        except Exception:
                            logger.warning("Deferred Bot slot tools sync failed for %s", bot.id, exc_info=True)

            slot.task = asyncio.create_task(_run_bot_turn(), name=f"server:bot-turn:{bot.id}")
            return JSONResponse(
                {"status": "started", "bot_id": bot.id, "turn_id": turn_id},
                status_code=202,
            )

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
        if bot_pool.is_primary_busy():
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
                first_token_at: float | None = None

                def _emit(name: str, payload: dict[str, Any]) -> None:
                    queue.put_nowait((name, payload))

                def _on_agent_event(event: Event) -> None:
                    nonlocal tool_calls_count, first_token_at
                    if event.type == "message_update":
                        delta_type = event.data.get("delta_type")
                        delta = event.data.get("delta", "")
                        if delta_type == "thinking_delta" and delta:
                            if first_token_at is None:
                                first_token_at = time.monotonic()
                            _emit("thinking_delta", {"delta": str(delta)})
                        elif delta_type == "text_delta" and delta:
                            if first_token_at is None:
                                first_token_at = time.monotonic()
                            _emit("text_delta", {"delta": str(delta)})
                    elif event.type == "tool_execution_start":
                        if first_token_at is None:
                            first_token_at = time.monotonic()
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
                        final_text, collected_errors = _extract_turn_outcome(result)
                        elapsed_ms = int((time.monotonic() - started_at) * 1000)
                        ttft_ms = int((first_token_at - started_at) * 1000) if first_token_at is not None else 0
                        telemetry = _compute_turn_telemetry(
                            runtime,
                            list(getattr(result, "messages", None) or []),
                            elapsed_ms=elapsed_ms,
                            ttft_ms=ttft_ms,
                            tool_calls_count=tool_calls_count,
                        )
                        if runtime.last_persisted_assistant_id:
                            try:
                                await asyncio.to_thread(
                                    runtime.store.save_turn_telemetry,
                                    runtime.session.id,
                                    runtime.last_persisted_assistant_id,
                                    telemetry,
                                )
                            except Exception:
                                logger.debug("Failed persisting stream turn telemetry", exc_info=True)
                        _emit("telemetry", telemetry)
                        _emit(
                            "turn_end",
                            {
                                "status": result.status,
                                "final_text": final_text,
                                "errors": collected_errors,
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
        return JSONResponse({"notifications": [_serialize_notification(n) for n in notifs]})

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
        for item in bots:
            slot = bot_pool.slot_for(str(item.get("id", "")))
            item["busy"] = bool(slot and slot.busy)
            item["live_status"] = slot.live_status if slot and slot.busy else ""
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
        slot = bot_pool.slot_for(bot_id)
        if slot is not None:
            slot.runtime.set_active_bot_persona(bot.name, bot.persona)
            if "preferred_profile" in body or "preferred_model" in body:
                await bot_pool.sync_slot_config(slot, bot)
        elif bot.session_id == runtime.session.id:
            runtime.set_active_bot_persona(bot.name, bot.persona)
        return JSONResponse({"bot": bot_store.enrich_bot(bot)})

    async def api_delete_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        slot = bot_pool.slot_for(bot_id)
        if (slot is not None and slot.busy) or (slot is None and chat_busy[0]):
            return _json_error(409, "Cannot delete a Bot while a chat turn is running.", code="busy")
        existing = await asyncio.to_thread(bot_store.get_bot, bot_id)
        try:
            await asyncio.to_thread(bot_store.delete_bot, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        await bot_pool.drop_slot(bot_id)
        if existing is not None and existing.session_id == runtime.session.id:
            runtime.set_active_bot_persona("", "")
        return JSONResponse({"deleted": bot_id})

    async def api_activate_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        bot = await asyncio.to_thread(bot_store.get_bot, bot_id)
        if bot is None:
            return _json_error(404, f"Bot not found: {bot_id}", code="not_found")
        slot = await bot_pool.ensure_slot(bot)
        if not slot.busy and not slot.runtime._prompt_running and not (slot.runtime is runtime and chat_busy[0]):
            if slot.runtime.session.id != bot.session_id:
                try:
                    await slot.runtime.resume_session(bot.session_id, restore_model=False)
                except KeyError:
                    bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
                    await slot.runtime.resume_session(bot.session_id, restore_model=False)
            await bot_pool.sync_slot_config(slot, bot)
        msgs_with_ids = await asyncio.to_thread(runtime.store.load_messages_with_ids, bot.session_id)
        telemetry_map = await asyncio.to_thread(runtime.store.list_turn_telemetry, bot.session_id)
        enriched_bot = bot_store.enrich_bot(bot)
        enriched_bot["busy"] = slot.busy
        enriched_bot["live_status"] = slot.live_status if slot.busy else ""
        return JSONResponse(
            {
                "bot": enriched_bot,
                "context_window": slot.runtime.harness.context_window,
                "busy": slot.busy,
                "active_turn_id": slot.active_turn_id,
                "live_status": slot.live_status if slot.busy else "",
                "messages": [
                    _serialize_message(m, message_id=mid, telemetry=telemetry_map.get(mid))
                    for mid, m in msgs_with_ids[-200:]
                ],
            }
        )

    async def api_reset_bot(request: Request) -> JSONResponse:
        if err := _require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        slot = bot_pool.slot_for(bot_id)
        if (slot is not None and slot.busy) or (slot is None and chat_busy[0]):
            return _json_error(409, "Cannot reset Bot while a chat turn is running.", code="busy")
        try:
            bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        if slot is not None:
            await slot.runtime.resume_session(bot.session_id, restore_model=False)
            slot.runtime.set_active_bot_persona(bot.name, bot.persona)
        else:
            await runtime.resume_session(bot.session_id, restore_model=False)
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
            suffix=IMAGE_SUFFIX_BY_MIME[mime],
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
        notifs = await asyncio.to_thread(runtime.daemon_store.list_notifications, limit=10)
        counts = await asyncio.to_thread(runtime.daemon_store.summary_counts)
        return JSONResponse(
            {
                "workspace": str(runtime.cwd),
                "user_profile": user.to_dict(),
                "mail_configured": bool(runtime.mail_config.accounts),
                "recent_emails": [_serialize_email_summary(m) for m in recent_emails_raw],
                "notifications": [_serialize_notification(n) for n in notifs],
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
                "recent_emails": [_serialize_email_summary(m) for m in recent],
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
        Route("/api/chat/send", api_chat_send, methods=["POST"]),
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
                                    _serialize_notification(n, bot_id=push_bot_id),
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
                    def _resolve_push_session_id() -> str:
                        push_bot = bot_store.get_push_bot()
                        if push_bot is not None and push_bot.session_id:
                            return push_bot.session_id
                        return runtime.session.id

                    router_handler = StatelessTriageRouterHandler(
                        get_provider_and_model=runtime.active_provider_and_model,
                        get_target_session_id=_resolve_push_session_id,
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
            await bot_pool.aclose()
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
