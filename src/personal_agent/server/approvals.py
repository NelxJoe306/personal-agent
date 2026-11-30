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

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.id,
            "tool_name": self.request.tool_name,
            "tier": self.request.tier,
            "summary": self.request.summary,
            "allow_session": bool(self.request.session_key),
            "detail_title": self.request.detail_title,
            "detail_body": self.request.detail_body,
        }


class ApprovalBroker:
    """Bridges AgentRuntime interactive approval callbacks to HTTP POST + SSE streams (fail-closed)."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._on_event = on_event
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._pending: dict[str, PendingApproval] = {}

    def set_event_callback(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        self._on_event = callback

    def list_pending(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._pending.values() if not item.future.done()]

    async def handle_approval(self, req: ApprovalRequest) -> ApprovalOutcome:
        loop = asyncio.get_running_loop()
        approval_id = f"apr_{uuid4().hex[:12]}"
        fut: asyncio.Future[ApprovalOutcome] = loop.create_future()
        entry = PendingApproval(id=approval_id, request=req, future=fut)
        self._pending[approval_id] = entry
        if self._on_event is not None:
            self._on_event("approval_required", entry.to_dict())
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
        payload = {"approval_id": clean_id, "decision": outcome}
        if self._on_event is not None:
            self._on_event("approval_resolved", payload)
        return payload

    def deny_all(self) -> int:
        count = 0
        for approval_id, entry in list(self._pending.items()):
            if not entry.future.done():
                entry.future.set_result("deny")
                if self._on_event is not None:
                    self._on_event("approval_resolved", {"approval_id": approval_id, "decision": "deny"})
                count += 1
        self._pending.clear()
        return count
