from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ..daemon.models import EventPriority, InboundEventSpec
from ..daemon.router import EventRouter
from ..daemon.store import DaemonStore

DEFAULT_MAX_SKEW_SECONDS = 300
logger = logging.getLogger(__name__)


class PublishStatus(StrEnum):
    """Deterministic state machine for signed webhook / content-publish notifications."""

    RECEIVED = "received"
    VALIDATED = "validated"
    DISPATCHING = "dispatching"
    DELIVERED = "delivered"
    DUPLICATE = "duplicate"
    FAILED = "failed"


PUBLISH_TRANSITIONS: dict[PublishStatus, frozenset[PublishStatus]] = {
    PublishStatus.RECEIVED: frozenset({PublishStatus.VALIDATED, PublishStatus.DUPLICATE, PublishStatus.FAILED}),
    PublishStatus.VALIDATED: frozenset({PublishStatus.DISPATCHING, PublishStatus.FAILED}),
    PublishStatus.DISPATCHING: frozenset({PublishStatus.DELIVERED, PublishStatus.FAILED}),
    PublishStatus.DELIVERED: frozenset(),
    PublishStatus.DUPLICATE: frozenset(),
    PublishStatus.FAILED: frozenset(),
}


class WebhookError(Exception):
    """Base error for signed webhook ingestion."""


class WebhookAuthError(WebhookError):
    """Raised when HMAC signature or timestamp replay validation fails."""


class IllegalPublishTransitionError(WebhookError):
    """Raised on an illegal webhook publish state transition."""


def assert_publish_transition(src: PublishStatus, dst: PublishStatus) -> None:
    if dst not in PUBLISH_TRANSITIONS[src]:
        raise IllegalPublishTransitionError(f"Illegal publish state transition: {src.value} -> {dst.value}")


def sign_webhook_payload(secret: str, raw_body: bytes, *, timestamp: int | None = None) -> tuple[str, str]:
    """Compute (X-PA-Timestamp, X-PA-Signature) using HMAC-SHA256 over `<ts>.<raw_body>`."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = f"{ts}.".encode("ascii") + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return str(ts), f"sha256={digest}"


def verify_webhook_signature(
    *,
    secret: str,
    raw_body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    now_ts: float | None = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
) -> int:
    """Verify HMAC-SHA256 signature and timestamp freshness (replay defense); returns parsed timestamp."""
    if not secret:
        raise WebhookAuthError("Webhook source secret is not configured.")
    if not timestamp_header or not signature_header:
        raise WebhookAuthError("Missing X-PA-Timestamp or X-PA-Signature header.")
    try:
        ts = int(timestamp_header.strip())
    except ValueError as exc:
        raise WebhookAuthError("Invalid X-PA-Timestamp header.") from exc

    now = time.time() if now_ts is None else float(now_ts)
    if abs(now - ts) > max_skew_seconds:
        raise WebhookAuthError(
            f"Webhook timestamp outside allowed replay window (+/-{max_skew_seconds}s)."
        )

    sig_clean = signature_header.strip()
    if sig_clean.lower().startswith("sha256="):
        sig_hex = sig_clean[7:].strip().lower()
    else:
        raise WebhookAuthError("X-PA-Signature must use 'sha256=<hex>' format.")

    expected_hex = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("ascii") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_hex, expected_hex):
        raise WebhookAuthError("Invalid webhook HMAC signature.")
    return ts


class WebhookSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    secret: str = Field(min_length=1, repr=False)
    default_event_type: str = "content.published"
    max_skew_seconds: int = Field(default=DEFAULT_MAX_SKEW_SECONDS, ge=10, le=3600)


@dataclass(frozen=True, slots=True)
class WebhookDeliveryRecord:
    id: str
    source: str
    delivery_id: str
    event_type: str
    title: str
    status: PublishStatus
    event_queue_id: str
    body_sha256: str
    receipts: tuple[dict[str, Any], ...]
    error: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "delivery_id": self.delivery_id,
            "event_type": self.event_type,
            "title": self.title,
            "status": self.status.value,
            "event_queue_id": self.event_queue_id,
            "body_sha256": self.body_sha256,
            "receipts": list(self.receipts),
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class WebhookDeliveryStore:
    """SQLite WAL store enforcing persistent webhook deduplication and deterministic publish state transitions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    event_queue_id TEXT NOT NULL DEFAULT '',
                    body_sha256 TEXT NOT NULL,
                    receipts_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source, delivery_id)
                );
                CREATE INDEX IF NOT EXISTS idx_wh_created ON webhook_deliveries(created_at DESC);
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> WebhookDeliveryRecord:
        try:
            receipts_raw = json.loads(row["receipts_json"] or "[]")
            receipts = tuple(r for r in receipts_raw if isinstance(r, dict))
        except Exception:
            receipts = ()
        return WebhookDeliveryRecord(
            id=row["id"],
            source=row["source"],
            delivery_id=row["delivery_id"],
            event_type=row["event_type"],
            title=row["title"],
            status=PublishStatus(row["status"]),
            event_queue_id=row["event_queue_id"],
            body_sha256=row["body_sha256"],
            receipts=receipts,
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_or_get(
        self,
        *,
        source: str,
        delivery_id: str,
        event_type: str,
        title: str,
        body_sha256: str,
    ) -> tuple[WebhookDeliveryRecord, bool]:
        """Atomically insert a new delivery record or return the existing one if duplicate."""
        now = _utc_now_iso()
        rec_id = f"whd_{uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM webhook_deliveries WHERE source = ? AND delivery_id = ?;",
                (source, delivery_id),
            ).fetchone()
            if existing is not None:
                return self._row_to_record(existing), False
            conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    id, source, delivery_id, event_type, title, status,
                    event_queue_id, body_sha256, receipts_json, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '', ?, '[]', '', ?, ?);
                """,
                (
                    rec_id,
                    source,
                    delivery_id,
                    event_type,
                    title,
                    PublishStatus.RECEIVED.value,
                    body_sha256,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM webhook_deliveries WHERE id = ?;", (rec_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row), True

    def transition(
        self,
        record_id: str,
        target: PublishStatus,
        *,
        event_queue_id: str | None = None,
        receipts: list[dict[str, Any]] | None = None,
        error: str | None = None,
    ) -> WebhookDeliveryRecord:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM webhook_deliveries WHERE id = ?;", (record_id,)).fetchone()
            if row is None:
                raise KeyError(f"Webhook delivery not found: {record_id}")
            current = PublishStatus(row["status"])
            assert_publish_transition(current, target)
            next_ev_id = row["event_queue_id"] if event_queue_id is None else event_queue_id
            next_receipts = row["receipts_json"] if receipts is None else json.dumps(receipts, ensure_ascii=False)
            next_error = row["error"] if error is None else error
            conn.execute(
                """
                UPDATE webhook_deliveries
                SET status = ?, event_queue_id = ?, receipts_json = ?, error = ?, updated_at = ?
                WHERE id = ?;
                """,
                (target.value, next_ev_id, next_receipts, next_error, now, record_id),
            )
            updated = conn.execute("SELECT * FROM webhook_deliveries WHERE id = ?;", (record_id,)).fetchone()
            assert updated is not None
            return self._row_to_record(updated)

    def list_deliveries(self, *, source: str | None = None, limit: int = 50) -> list[WebhookDeliveryRecord]:
        with self._connect() as conn:
            if source:
                rows = conn.execute(
                    "SELECT * FROM webhook_deliveries WHERE source = ? ORDER BY created_at DESC LIMIT ?;",
                    (source, max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM webhook_deliveries ORDER BY created_at DESC LIMIT ?;",
                    (max(1, min(limit, 200)),),
                ).fetchall()
            return [self._row_to_record(r) for r in rows]


class WebhookProcessor:
    """Validates signed webhooks, deduplicates persistently, drives the publish state machine & records real receipts."""

    def __init__(
        self,
        *,
        sources: dict[str, WebhookSourceConfig],
        delivery_store: WebhookDeliveryStore,
        daemon_store: DaemonStore,
        router: EventRouter | None = None,
        clock: Callable[[], float] = time.time,
        on_delivery_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.sources = {k.strip().lower(): v for k, v in sources.items()}
        self.delivery_store = delivery_store
        self.daemon_store = daemon_store
        self.router = router
        self._clock = clock
        self._on_delivery_event = on_delivery_event

    async def handle(
        self,
        *,
        source: str,
        raw_body: bytes,
        headers: dict[str, str],
    ) -> tuple[WebhookDeliveryRecord, bool]:
        """Process one inbound signed webhook. Returns (record, is_duplicate)."""
        src_key = source.strip().lower()
        cfg = self.sources.get(src_key)
        if cfg is None:
            raise KeyError(f"Unknown webhook source: '{source}'")

        lower_headers = {k.lower(): v for k, v in headers.items()}
        verify_webhook_signature(
            secret=cfg.secret,
            raw_body=raw_body,
            timestamp_header=lower_headers.get("x-pa-timestamp"),
            signature_header=lower_headers.get("x-pa-signature"),
            now_ts=self._clock(),
            max_skew_seconds=cfg.max_skew_seconds,
        )

        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except Exception as exc:
            raise ValueError(f"Webhook body must be valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("Webhook JSON payload must be an object.")

        body_sha = hashlib.sha256(raw_body).hexdigest()
        delivery_id = (
            lower_headers.get("x-pa-delivery-id", "").strip()
            or str(payload.get("delivery_id", "")).strip()
            or f"sha256:{body_sha[:24]}"
        )
        event_type = str(payload.get("event_type") or cfg.default_event_type).strip()
        title = str(payload.get("title") or f"[{cfg.name}] {event_type}").strip()[:200]
        summary = str(payload.get("summary") or payload.get("url") or "").strip()[:1000]
        raw_prio = str(payload.get("priority") or "normal").strip().lower()
        priority = EventPriority(raw_prio) if raw_prio in {p.value for p in EventPriority} else EventPriority.NORMAL
        raw_artifacts = payload.get("artifact_ids")
        artifact_ids = (
            tuple(str(a).strip() for a in raw_artifacts if isinstance(a, str) and a.strip())
            if isinstance(raw_artifacts, list)
            else ()
        )

        rec, created = self.delivery_store.create_or_get(
            source=src_key,
            delivery_id=delivery_id,
            event_type=event_type,
            title=title,
            body_sha256=body_sha,
        )
        if not created:
            return rec, True

        rec = self.delivery_store.transition(rec.id, PublishStatus.VALIDATED)
        try:
            # External webhooks are strictly untrusted sources: never allow forged approval_kind
            ev, _ = self.daemon_store.enqueue_event(
                InboundEventSpec(
                    source=f"webhook:{src_key}",
                    event_type=event_type,
                    dedupe_key=f"wh:{src_key}:{delivery_id}",
                    title=title,
                    summary=summary,
                    payload=payload,
                    priority=priority,
                    artifact_ids=artifact_ids,
                )
            )
            rec = self.delivery_store.transition(
                rec.id,
                PublishStatus.DISPATCHING,
                event_queue_id=ev.id,
            )

            receipts: list[dict[str, Any]] = [
                {
                    "channel": "event_queue",
                    "ok": True,
                    "detail": f"enqueued:{ev.id}",
                    "at": _utc_now_iso(),
                }
            ]
            if self.router is not None:
                # Atomically claim this exact event ID before routing so a concurrent --daemon cannot double-route it.
                claimed = self.daemon_store.claim_event_by_id(ev.id, f"webhook-{src_key}")
                if claimed is not None:
                    decision = await self.router.route_event(claimed)
                    receipts.append(
                        {
                            "channel": "event_router",
                            "ok": True,
                            "detail": f"action={decision.action.value}",
                            "at": _utc_now_iso(),
                        }
                    )
                    notifs = self.daemon_store.list_notifications(limit=100)
                    matched = next((n for n in notifs if n.event_id == ev.id), None)
                    if matched is not None:
                        for item in matched.channels:
                            if isinstance(item, dict):
                                receipts.append(dict(item))

            rec = self.delivery_store.transition(rec.id, PublishStatus.DELIVERED, receipts=receipts)
            if self._on_delivery_event is not None:
                try:
                    self._on_delivery_event(rec.to_dict())
                except Exception:
                    logger.warning("Webhook delivery event callback failed for %s", rec.id, exc_info=True)
            return rec, False
        except Exception as exc:
            if rec.status != PublishStatus.DELIVERED:
                self.delivery_store.transition(rec.id, PublishStatus.FAILED, error=f"{type(exc).__name__}: {exc}")
            raise
