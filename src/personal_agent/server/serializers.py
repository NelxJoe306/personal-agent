from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from pi_python import AssistantMessage, Event, ImageContent, TextContent, ToolResultMessage, UserMessage
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..daemon import NotificationRecord
from ..orchestrator.models import SubagentEvent
from ..permissions import redact_audit_text, redact_structured_fields
from ..runtime import AgentRuntime

logger = logging.getLogger(__name__)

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
            {
                "id": getattr(b, "id", ""),
                "name": getattr(b, "name", ""),
                "arguments": redact_structured_fields(getattr(b, "arguments", {})),
            }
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
    if n in {"web_fetch", "manage_browser", "browser_run"} or "ego-browser" in arg:
        return "正在查看网页..."
    if n in {"run_worker", "run_subagents", "dispatch_coding_task"}:
        return "正在协同处理..."
    if n in {"search_ledger", "fetch_messages"}:
        return "正在回忆记忆..."
    if n in {"read", "read_attached_file"}:
        return "正在查阅内容..."
    return "正在处理..."


def _short_arg_preview(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "command", "pattern", "query", "url", "action", "subject", "to", "name", "task_id", "script"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return redact_audit_text(" ".join(val.split()))[:80]
    return ""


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


class TurnEventTracker:
    """Shared agent/subagent event translator + telemetry emitter used by both /api/chat/send and /api/chat/stream."""

    def __init__(
        self,
        *,
        emit: Callable[[str, dict[str, Any]], None],
        event_prefix: str = "",
        on_status: Callable[[str], None] | None = None,
        on_turn_start: Callable[[], None] | None = None,
    ) -> None:
        self._emit = emit
        self._prefix = event_prefix
        self._on_status = on_status
        self._on_turn_start = on_turn_start
        self.started_at = time.monotonic()
        self.first_token_at: float | None = None
        self.tool_calls_count = 0
        self._tool_names_by_call: dict[str, str] = {}

    def _ev(self, name: str, payload: dict[str, Any]) -> None:
        self._emit(f"{self._prefix}{name}", payload)

    def _set_status(self, status: str) -> None:
        if self._on_status is not None:
            self._on_status(status)

    def on_agent_event(self, event: Event) -> None:
        if event.type == "turn_start":
            if self._on_turn_start is not None:
                self._on_turn_start()
        elif event.type == "message_update":
            delta_type = event.data.get("delta_type")
            delta = event.data.get("delta", "")
            if delta_type == "thinking_delta" and delta:
                if self.first_token_at is None:
                    self.first_token_at = time.monotonic()
                self._set_status("思考中...")
                self._ev("thinking_delta", {"delta": str(delta)})
            elif delta_type == "text_delta" and delta:
                if self.first_token_at is None:
                    self.first_token_at = time.monotonic()
                self._set_status("正在输入...")
                self._ev("text_delta", {"delta": str(delta)})
        elif event.type == "tool_execution_start":
            if self.first_token_at is None:
                self.first_token_at = time.monotonic()
            self.tool_calls_count += 1
            name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
            call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
            if call_id:
                self._tool_names_by_call[call_id] = name
            args = event.data.get("arguments") if "arguments" in event.data else event.data.get("args")
            short_arg = _short_arg_preview(args)
            self._set_status(_friendly_tool_status(name, short_arg))
            self._ev("tool_start", {"call_id": call_id, "tool_name": name, "short_arg": short_arg})
        elif event.type == "tool_execution_end":
            call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
            name = str(
                event.data.get("tool_name")
                or event.data.get("name")
                or self._tool_names_by_call.pop(call_id, "")
                or "tool"
            )
            result_obj = event.data.get("result") or {}
            blocks = result_obj.get("content") or []
            full_out = "\n".join(str(b.get("text", "[image]")) for b in blocks if isinstance(b, dict)).strip()
            is_err = bool(
                event.data.get("is_error") or (isinstance(result_obj, dict) and result_obj.get("is_error"))
            )
            artifact_ids: list[str] = []
            if not is_err:
                if name == "run_worker":
                    try:
                        parsed_rows = json.loads(full_out)
                        if isinstance(parsed_rows, list):
                            for row in parsed_rows:
                                if isinstance(row, dict) and row.get("status") == "done":
                                    for aid in row.get("artifact_ids") or []:
                                        if isinstance(aid, str) and aid not in artifact_ids:
                                            artifact_ids.append(aid)
                    except Exception:
                        artifact_ids = []
                else:
                    artifact_ids = list(dict.fromkeys(_ARTIFACT_ID_INLINE_RE.findall(full_out)))
            self._set_status("思考中...")
            self._ev(
                "tool_end",
                {
                    "call_id": call_id,
                    "tool_name": name,
                    "is_error": is_err,
                    "preview": redact_audit_text(" ".join(full_out.split()))[:160],
                    "artifact_ids": artifact_ids,
                },
            )

    def on_subagent(self, ev: SubagentEvent) -> None:
        if ev.kind == "tool_start" and ev.text:
            self._set_status(f"Worker #{ev.subagent_index} · {ev.title[:22]} · {ev.text[:32]}")
        elif ev.kind == "compacted":
            self._set_status(f"Worker #{ev.subagent_index} · 正在压缩上下文...")
        elif ev.kind == "finished":
            self._set_status("正在汇总结果...")
        else:
            self._set_status(f"Worker #{ev.subagent_index} · {ev.title[:26]}...")
        self._ev(
            "subagent_event",
            {
                "subagent_index": ev.subagent_index,
                "task_id": ev.task_id,
                "run_id": ev.run_id,
                "title": ev.title,
                "attempt": ev.attempt,
                "kind": ev.kind,
                "text": redact_audit_text(ev.text) if ev.text else "",
                "status": ev.status,
            },
        )

    async def finish_and_emit(self, rt: AgentRuntime, result: Any) -> None:
        final_text, collected_errors = _extract_turn_outcome(result)
        elapsed_ms = int((time.monotonic() - self.started_at) * 1000)
        ttft_ms = int((self.first_token_at - self.started_at) * 1000) if self.first_token_at is not None else 0
        telemetry = _compute_turn_telemetry(
            rt,
            list(getattr(result, "messages", None) or []),
            elapsed_ms=elapsed_ms,
            ttft_ms=ttft_ms,
            tool_calls_count=self.tool_calls_count,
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
        total_tok = (
            int(telemetry.get("input_tokens") or 0)
            + int(telemetry.get("output_tokens") or 0)
            + int(telemetry.get("cache_read_tokens") or 0)
            + int(telemetry.get("cache_write_tokens") or 0)
        )
        if total_tok > 0:
            try:
                await asyncio.to_thread(
                    rt.store.record_usage,
                    role="router",
                    session_id=rt.session.id,
                    ref_id=rt.last_persisted_assistant_id or "",
                    title=rt.session.title or "",
                    provider=str(telemetry.get("provider") or ""),
                    model=str(telemetry.get("model") or ""),
                    thinking_level=str(telemetry.get("thinking_level") or ""),
                    input_tokens=int(telemetry.get("input_tokens") or 0),
                    output_tokens=int(telemetry.get("output_tokens") or 0),
                    cache_read_tokens=int(telemetry.get("cache_read_tokens") or 0),
                    cache_write_tokens=int(telemetry.get("cache_write_tokens") or 0),
                    requests=max(1, sum(1 for m in (getattr(result, "messages", None) or []) if isinstance(m, AssistantMessage))),
                    tool_calls=self.tool_calls_count,
                    duration_ms=elapsed_ms,
                    status=str(getattr(result, "status", "completed") or "completed"),
                )
            except Exception:
                logger.debug("Failed recording router usage_ledger", exc_info=True)
        self._ev("telemetry", telemetry)
        self._ev(
            "turn_end",
            {
                "status": getattr(result, "status", "completed"),
                "final_text": final_text,
                "errors": collected_errors,
                "session_id": rt.session.id,
            },
        )
