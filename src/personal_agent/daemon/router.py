from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from .models import (
    DaemonConfig,
    EventPriority,
    EventRecord,
    InboundEventSpec,
    NotificationLevel,
    RouteAction,
    RouterRule,
)
from .notifiers import DeliveryResult, Notifier
from .store import DaemonStore, _now_utc

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RouterDecision:
    action: RouteAction
    level: NotificationLevel
    title: str
    body: str
    session_id: str = ""
    approval_kind: str = ""
    approval_payload: dict[str, Any] = field(default_factory=dict)
    artifact_ids: tuple[str, ...] = ()


class EventIngestor(Protocol):
    """Plugin interface for any inbound event source (IMAP IDLE, Gmail API, ego-browser poller, webhooks)."""

    name: str

    async def run(
        self,
        stop_event: asyncio.Event,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]],
    ) -> None: ...


class ApprovalExecutor(Protocol):
    """Plugin interface executed idempotently by the daemon ONLY after human approval."""

    kind: str

    async def execute(self, approval: Any) -> str: ...


class RouterSessionHandler(Protocol):
    """Optional semantic triage/tracking hook backed by the dedicated low-privilege `ses_router` session."""

    async def handle_event(self, event: EventRecord) -> RouterDecision: ...


def is_in_dnd_window(dnd_window: str, now_local: datetime) -> bool:
    """Return True if `now_local` falls inside `HH:MM-HH:MM` (supports overnight wrap like 23:00-08:00)."""
    clean = dnd_window.strip()
    if not clean or "-" not in clean:
        return False
    start_str, end_str = clean.split("-", 1)
    sh, sm = (int(x) for x in start_str.split(":"))
    eh, em = (int(x) for x in end_str.split(":"))
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    cur_m = now_local.hour * 60 + now_local.minute
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def _match_rule(rule: RouterRule, event: EventRecord) -> bool:
    if rule.source and rule.source.lower() != event.source.lower():
        return False
    if rule.event_type and rule.event_type.lower() != event.event_type.lower():
        return False
    if rule.match_text:
        haystack = f"{event.title}\n{event.summary}"
        if not re.search(rule.match_text, haystack, flags=re.IGNORECASE):
            return False
    return True


def _default_level_for_priority(priority: EventPriority, action: RouteAction) -> NotificationLevel:
    if action == RouteAction.APPROVAL:
        return NotificationLevel.APPROVAL
    if action == RouteAction.DIGEST:
        return NotificationLevel.DIGEST
    if priority == EventPriority.URGENT:
        return NotificationLevel.URGENT
    return NotificationLevel.INFO


class EventRouter:
    """Deterministic Rule-First Event Router with DND gating, rate-limit coalescing, and dedicated ses_router hook."""

    def __init__(
        self,
        store: DaemonStore,
        *,
        config: DaemonConfig | None = None,
        notifiers: list[Notifier] | None = None,
        router_handler: RouterSessionHandler | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.config = config or DaemonConfig()
        self.notifiers: list[Notifier] = list(notifiers or [])
        self.router_handler = router_handler
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._last_notified_by_key: dict[tuple[str, str], float] = {}

    async def _dispatch_notifiers(self, notification: Any) -> list[dict[str, Any]]:
        if not self.notifiers:
            return [{"channel": "inbox", "ok": True, "detail": "stored"}]

        async def _safe_send(notifier: Notifier) -> DeliveryResult:
            try:
                return await notifier.send(notification)
            except Exception as exc:
                return DeliveryResult(channel=notifier.name, ok=False, detail=f"{type(exc).__name__}: {exc}"[:200])

        results = await asyncio.gather(*(_safe_send(n) for n in self.notifiers))
        receipts = [{"channel": "inbox", "ok": True, "detail": "stored"}]
        receipts.extend(r.to_dict() for r in results)
        return receipts

    async def route_event(self, event: EventRecord) -> RouterDecision:
        now_local = self._clock()
        now_utc = _now_utc(now_local)
        effective_priority = event.priority

        # Stage 1: Deterministic pre-filter rules (first match wins, ZERO LLM cost)
        matched_rule: RouterRule | None = None
        for rule in self.config.rules:
            if _match_rule(rule, event):
                matched_rule = rule
                if rule.priority_override is not None:
                    effective_priority = rule.priority_override
                break

        if matched_rule is not None and matched_rule.action == RouteAction.ARCHIVE:
            decision = RouterDecision(
                action=RouteAction.ARCHIVE,
                level=NotificationLevel.DIGEST,
                title=event.title,
                body=event.summary,
                artifact_ids=event.artifact_ids,
            )
            self.store.mark_event_done(event.id, route_action=RouteAction.ARCHIVE.value, now=now_utc)
            return decision

        # Stage 2: Determine action (deterministic fast-path OR dedicated ses_router semantic triage)
        decision: RouterDecision | None = None
        if matched_rule is not None:
            action = matched_rule.action
            decision = RouterDecision(
                action=action,
                level=_default_level_for_priority(effective_priority, action),
                title=event.title,
                body=event.summary or event.title,
                approval_kind=event.approval_kind if action == RouteAction.APPROVAL else "",
                approval_payload=dict(event.approval_payload) if action == RouteAction.APPROVAL else {},
                artifact_ids=event.artifact_ids,
            )
        elif event.requires_router_llm and self.router_handler is not None:
            decision = await self.router_handler.handle_event(event)
        elif event.approval_kind:
            decision = RouterDecision(
                action=RouteAction.APPROVAL,
                level=NotificationLevel.APPROVAL,
                title=event.title,
                body=event.summary or event.title,
                approval_kind=event.approval_kind,
                approval_payload=dict(event.approval_payload),
                artifact_ids=event.artifact_ids,
            )
        else:
            default_action = RouteAction.DIGEST if effective_priority == EventPriority.LOW else RouteAction.NOTIFY
            decision = RouterDecision(
                action=default_action,
                level=_default_level_for_priority(effective_priority, default_action),
                title=event.title,
                body=event.summary or event.title,
                artifact_ids=event.artifact_ids,
            )

        # Stage 3: DND (Do-Not-Disturb) gate — non-urgent NOTIFY downgrades to DIGEST during quiet hours
        if (
            decision.action == RouteAction.NOTIFY
            and effective_priority != EventPriority.URGENT
            and decision.level != NotificationLevel.URGENT
            and is_in_dnd_window(self.config.dnd_window, now_local)
        ):
            decision = RouterDecision(
                action=RouteAction.DIGEST,
                level=NotificationLevel.DIGEST,
                title=decision.title,
                body=decision.body,
                session_id=decision.session_id,
                artifact_ids=decision.artifact_ids,
            )

        # Stage 4: Short-window rate-limit coalescing (prevents alert storms for repeated non-urgent events)
        if (
            decision.action == RouteAction.NOTIFY
            and effective_priority != EventPriority.URGENT
            and decision.level != NotificationLevel.URGENT
            and self.config.rate_limit_seconds > 0
        ):
            rl_key = (event.source, event.event_type)
            now_ts = now_utc.timestamp()
            last_ts = self._last_notified_by_key.get(rl_key)
            if last_ts is not None and (now_ts - last_ts) < self.config.rate_limit_seconds:
                decision = RouterDecision(
                    action=RouteAction.DIGEST,
                    level=NotificationLevel.DIGEST,
                    title=decision.title,
                    body=decision.body,
                    session_id=decision.session_id,
                    artifact_ids=decision.artifact_ids,
                )
            else:
                self._last_notified_by_key[rl_key] = now_ts

        # Stage 5: Persist action & deliver notifications
        if decision.action == RouteAction.ARCHIVE:
            self.store.mark_event_done(
                event.id,
                route_action=RouteAction.ARCHIVE.value,
                session_id=decision.session_id,
                now=now_utc,
            )
            return decision

        if decision.action == RouteAction.DIGEST:
            self.store.create_notification(
                level=NotificationLevel.DIGEST,
                title=decision.title,
                body=decision.body,
                event_id=event.id,
                session_id=decision.session_id,
                artifact_ids=decision.artifact_ids,
                channels=[{"channel": "inbox", "ok": True, "detail": "digest"}],
                now=now_utc,
            )
            self.store.mark_event_done(
                event.id,
                route_action=RouteAction.DIGEST.value,
                session_id=decision.session_id,
                now=now_utc,
            )
            return decision

        approval_id = ""
        if decision.action == RouteAction.APPROVAL:
            kind = decision.approval_kind or event.approval_kind or "custom"
            approval, _created = self.store.create_approval(
                kind=kind,
                title=decision.title,
                summary=decision.body,
                payload=decision.approval_payload or event.approval_payload or event.payload,
                source_event_id=event.id,
                session_id=decision.session_id,
                artifact_ids=decision.artifact_ids,
                now=now_utc,
            )
            approval_id = approval.id

        notif, _created = self.store.create_notification(
            level=decision.level,
            title=decision.title,
            body=decision.body,
            event_id=event.id,
            approval_id=approval_id,
            session_id=decision.session_id,
            artifact_ids=decision.artifact_ids,
            now=now_utc,
        )
        channels = await self._dispatch_notifiers(notif)
        self.store.update_notification_channels(notif.id, channels)
        self.store.mark_event_done(
            event.id,
            route_action=decision.action.value,
            session_id=decision.session_id,
            now=now_utc,
        )
        return decision
