from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from ..permissions import ApprovalOutcome, ApprovalRequest


@dataclass(slots=True)
class PendingApproval:
    id: str
    request: ApprovalRequest
    future: asyncio.Future[ApprovalOutcome]
    bot_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "approval_id": self.id,
            "tool_name": self.request.tool_name,
            "tier": self.request.tier,
            "summary": self.request.summary,
            "allow_session": bool(self.request.session_key),
            "detail_title": self.request.detail_title,
            "detail_body": self.request.detail_body,
        }
        if self.bot_id:
            payload["bot_id"] = self.bot_id
        return payload


class ApprovalBroker:
    """Bridges AgentRuntime interactive approval callbacks to HTTP POST + SSE streams (fail-closed)."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._on_event = on_event
        self._broadcast_event: Callable[[str, dict[str, Any]], None] | None = None
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._pending: dict[str, PendingApproval] = {}

    def set_event_callback(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        self._on_event = callback

    def set_broadcast_callback(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        self._broadcast_event = callback

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(name, payload)
        if self._broadcast_event is not None:
            self._broadcast_event(name, payload)

    def make_handler(self, bot_id: str) -> Callable[[ApprovalRequest], Any]:
        async def _handler(req: ApprovalRequest) -> ApprovalOutcome:
            return await self.handle_approval(req, bot_id=bot_id)

        return _handler

    def list_pending(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._pending.values() if not item.future.done()]

    async def handle_approval(self, req: ApprovalRequest, *, bot_id: str = "") -> ApprovalOutcome:
        loop = asyncio.get_running_loop()
        approval_id = f"apr_{uuid4().hex[:12]}"
        fut: asyncio.Future[ApprovalOutcome] = loop.create_future()
        entry = PendingApproval(id=approval_id, request=req, future=fut, bot_id=bot_id)
        self._pending[approval_id] = entry
        self._emit("approval_required", entry.to_dict())
        try:
            return await asyncio.wait_for(fut, timeout=self._timeout_seconds)
        except (TimeoutError, asyncio.CancelledError):
            return "deny"
        finally:
            self._pending.pop(approval_id, None)

    def resolve(self, approval_id: str, decision: str) -> dict[str, Any]:
        clean_id = approval_id.strip()
        entry = self._pending.get(clean_id)
        if entry is None or entry.future.done():
            raise KeyError(f"No pending approval with id '{clean_id}'")
        norm = decision.strip().lower()
        if norm not in {"allow_once", "allow_session", "deny"}:
            raise ValueError("decision must be one of: allow_once, allow_session, deny")
        outcome: ApprovalOutcome = norm  # type: ignore[assignment]
        if outcome == "allow_session" and not entry.request.session_key:
            # Enforce security invariant: tools with empty session_key (mail/browser/orchestrator) cannot bulk-allow
            outcome = "allow_once"
        entry.future.set_result(outcome)
        payload: dict[str, Any] = {"approval_id": clean_id, "decision": outcome}
        if entry.bot_id:
            payload["bot_id"] = entry.bot_id
        self._emit("approval_resolved", payload)
        return payload

    def deny_for_bot(self, bot_id: str) -> int:
        count = 0
        for approval_id, entry in list(self._pending.items()):
            if entry.bot_id == bot_id and not entry.future.done():
                entry.future.set_result("deny")
                self._emit(
                    "approval_resolved",
                    {"approval_id": approval_id, "decision": "deny", "bot_id": bot_id},
                )
                self._pending.pop(approval_id, None)
                count += 1
        return count

    def deny_all(self) -> int:
        count = 0
        for approval_id, entry in list(self._pending.items()):
            if not entry.future.done():
                entry.future.set_result("deny")
                payload: dict[str, Any] = {"approval_id": approval_id, "decision": "deny"}
                if entry.bot_id:
                    payload["bot_id"] = entry.bot_id
                self._emit("approval_resolved", payload)
                count += 1
        self._pending.clear()
        return count
