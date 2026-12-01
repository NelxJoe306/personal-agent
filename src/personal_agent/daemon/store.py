from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .models import (
    ApprovalRecord,
    ApprovalStatus,
    CronJobRecord,
    EventPriority,
    EventRecord,
    EventStatus,
    IllegalApprovalTransitionError,
    InboundEventSpec,
    NotificationLevel,
    NotificationRecord,
    assert_approval_transition,
    validate_extra_attempts,
)

DAEMON_SCHEMA_VERSION = 2
DEFAULT_EVENT_LEASE_SECONDS = 120


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


def _fmt_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _parse_ts(raw: str) -> datetime:
    clean = raw.strip()
    if clean.endswith("Z") or clean.endswith("z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    return _now_utc(dt)


def _is_expired(expires_at: str, now_dt: datetime) -> bool:
    clean = expires_at.strip()
    if not clean:
        return False
    try:
        return _parse_ts(clean) <= now_dt
    except ValueError:
        return False


class DaemonStore:
    """SQLite WAL durable state store for EventRouter, pending_approvals, notifications, and Cron jobs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                    CREATE TABLE IF NOT EXISTS daemon_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS daemon_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS event_queue (
                        id TEXT PRIMARY KEY,
                        source TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        dedupe_key TEXT NOT NULL UNIQUE,
                        priority TEXT NOT NULL,
                        title TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        artifact_ids_json TEXT NOT NULL DEFAULT '[]',
                        requires_router_llm INTEGER NOT NULL DEFAULT 0,
                        approval_kind TEXT NOT NULL DEFAULT '',
                        approval_payload_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 3,
                        lease_owner TEXT NOT NULL DEFAULT '',
                        lease_expires_at TEXT NOT NULL DEFAULT '',
                        next_retry_at TEXT NOT NULL DEFAULT '',
                        route_action TEXT NOT NULL DEFAULT '',
                        session_id TEXT NOT NULL DEFAULT '',
                        error TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        processed_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_event_queue_status_retry
                        ON event_queue(status, next_retry_at, created_at);

                    CREATE TABLE IF NOT EXISTS pending_approvals (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        source_event_id TEXT NOT NULL DEFAULT '',
                        session_id TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        artifact_ids_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL,
                        decision_note TEXT NOT NULL DEFAULT '',
                        decided_at TEXT NOT NULL DEFAULT '',
                        executed_at TEXT NOT NULL DEFAULT '',
                        execution_result TEXT NOT NULL DEFAULT '',
                        expires_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_source_kind
                        ON pending_approvals(source_event_id, kind)
                        WHERE source_event_id != '';
                    CREATE INDEX IF NOT EXISTS idx_approvals_status
                        ON pending_approvals(status, created_at DESC);

                    CREATE TABLE IF NOT EXISTS notifications (
                        id TEXT PRIMARY KEY,
                        event_id TEXT NOT NULL DEFAULT '',
                        approval_id TEXT NOT NULL DEFAULT '',
                        session_id TEXT NOT NULL DEFAULT '',
                        level TEXT NOT NULL,
                        title TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        artifact_ids_json TEXT NOT NULL DEFAULT '[]',
                        channels_json TEXT NOT NULL DEFAULT '[]',
                        read_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_event_id
                        ON notifications(event_id)
                        WHERE event_id != '';
                    CREATE INDEX IF NOT EXISTS idx_notifications_unread
                        ON notifications(read_at, created_at DESC);

                    CREATE TABLE IF NOT EXISTS cron_jobs (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL UNIQUE,
                        cron_expr TEXT NOT NULL,
                        timezone TEXT NOT NULL DEFAULT 'local',
                        event_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        priority TEXT NOT NULL DEFAULT 'normal',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        last_run_at TEXT NOT NULL DEFAULT '',
                        next_run_at TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    """
            )
            row = conn.execute(
                "SELECT value FROM daemon_meta WHERE key = 'schema_version';"
            ).fetchone()
            current_version = int(row["value"]) if row is not None and str(row["value"]).isdigit() else 0

            # Migration v1 -> v2: add cron_jobs.timezone column (idempotent check for pre-existing v1 DBs)
            if current_version < 2:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(cron_jobs);").fetchall()}
                if "timezone" not in cols:
                    conn.execute("ALTER TABLE cron_jobs ADD COLUMN timezone TEXT NOT NULL DEFAULT 'local';")

            if current_version < DAEMON_SCHEMA_VERSION:
                conn.execute(
                    "INSERT OR REPLACE INTO daemon_meta(key, value) VALUES ('schema_version', ?);",
                    (str(DAEMON_SCHEMA_VERSION),),
                )

    def schema_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM daemon_meta WHERE key = 'schema_version';"
            ).fetchone()
            return int(row["value"]) if row is not None and str(row["value"]).isdigit() else 0

    # --- Key-Value Daemon State (router_session_id, router_paused, ingestor cursors) ---

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM daemon_state WHERE key = ?;", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_state(self, key: str, value: str, *, now: datetime | None = None) -> None:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO daemon_state(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                    """,
                    (key, value, now_iso),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def record_router_session(self, session_id: str, *, now: datetime | None = None) -> None:
        """Persist active router_session_id and append to immutable router_session_ids history for safe resume isolation."""
        sid = session_id.strip()
        if not sid:
            return
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT value FROM daemon_state WHERE key = 'router_session_ids';"
                ).fetchone()
                known: list[str] = json.loads(str(row["value"])) if row is not None and row["value"] else []
                if sid not in known:
                    known.append(sid)
                conn.execute(
                    """
                    INSERT INTO daemon_state(key, value, updated_at)
                    VALUES ('router_session_id', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                    """,
                    (sid, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO daemon_state(key, value, updated_at)
                    VALUES ('router_session_ids', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                    """,
                    (json.dumps(known[-200:], ensure_ascii=False), now_iso),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def is_router_session(self, session_id: str) -> bool:
        """Return True if session_id is the active or any historical Router session."""
        sid = session_id.strip()
        if not sid:
            return False
        if self.get_state("router_session_id") == sid:
            return True
        raw = self.get_state("router_session_ids")
        if not raw:
            return False
        try:
            known = json.loads(raw)
            return isinstance(known, list) and sid in known
        except Exception:
            return False

    # --- Event Queue ---

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> EventRecord:
        return EventRecord(
            id=str(row["id"]),
            source=str(row["source"]),
            event_type=str(row["event_type"]),
            dedupe_key=str(row["dedupe_key"]),
            priority=EventPriority(str(row["priority"])),
            title=str(row["title"]),
            summary=str(row["summary"]),
            payload=json.loads(str(row["payload_json"]) or "{}"),
            artifact_ids=tuple(json.loads(str(row["artifact_ids_json"]) or "[]")),
            requires_router_llm=bool(row["requires_router_llm"]),
            approval_kind=str(row["approval_kind"]),
            approval_payload=json.loads(str(row["approval_payload_json"]) or "{}"),
            status=EventStatus(str(row["status"])),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]),
            lease_owner=str(row["lease_owner"]),
            lease_expires_at=str(row["lease_expires_at"]),
            next_retry_at=str(row["next_retry_at"]),
            route_action=str(row["route_action"]),
            session_id=str(row["session_id"]),
            error=str(row["error"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            processed_at=str(row["processed_at"]),
        )

    def enqueue_event(
        self,
        spec: InboundEventSpec,
        *,
        max_attempts: int = 3,
        now: datetime | None = None,
    ) -> tuple[EventRecord, bool]:
        """Atomically enqueue an event with UNIQUE(dedupe_key) idempotency. Returns (record, created)."""
        now_iso = _fmt_ts(_now_utc(now))
        eid = f"evq_{uuid4().hex[:14]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO event_queue(
                        id, source, event_type, dedupe_key, priority, title, summary,
                        payload_json, artifact_ids_json, requires_router_llm,
                        approval_kind, approval_payload_json,
                        status, attempt_count, max_attempts,
                        lease_owner, lease_expires_at, next_retry_at,
                        route_action, session_id, error, created_at, updated_at, processed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '', '', '', '', '', '', ?, ?, '');
                    """,
                    (
                        eid,
                        spec.source,
                        spec.event_type,
                        spec.dedupe_key,
                        spec.priority.value,
                        spec.title,
                        spec.summary,
                        json.dumps(spec.payload, ensure_ascii=False, sort_keys=True),
                        json.dumps(list(spec.artifact_ids), ensure_ascii=False),
                        1 if spec.requires_router_llm else 0,
                        spec.approval_kind,
                        json.dumps(spec.approval_payload, ensure_ascii=False, sort_keys=True),
                        EventStatus.PENDING.value,
                        max(1, max_attempts),
                        now_iso,
                        now_iso,
                    ),
                )
                created = cur.rowcount > 0
                row = conn.execute(
                    "SELECT * FROM event_queue WHERE dedupe_key = ?;",
                    (spec.dedupe_key,),
                ).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_event(row), created
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_event(self, event_id: str) -> EventRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM event_queue WHERE id = ?;", (event_id,)).fetchone()
            return self._row_to_event(row) if row is not None else None

    def list_events(self, *, status: EventStatus | None = None, limit: int = 20) -> list[EventRecord]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM event_queue WHERE status = ? ORDER BY created_at DESC LIMIT ?;",
                    (status.value, max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM event_queue ORDER BY created_at DESC LIMIT ?;",
                    (max(1, min(limit, 200)),),
                ).fetchall()
            return [self._row_to_event(r) for r in rows]

    def reclaim_stale_events(
        self,
        *,
        now: datetime | None = None,
        force_all_processing: bool = False,
    ) -> int:
        """Crash recovery: return expired/orphaned processing events to pending (or dead if attempts exhausted)."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        reclaimed = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if force_all_processing:
                    rows = conn.execute(
                        "SELECT id, attempt_count, max_attempts FROM event_queue WHERE status = ?;",
                        (EventStatus.PROCESSING.value,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT id, attempt_count, max_attempts FROM event_queue
                        WHERE status = ? AND (lease_expires_at = '' OR lease_expires_at <= ?);
                        """,
                        (EventStatus.PROCESSING.value, now_iso),
                    ).fetchall()
                for row in rows:
                    attempts = int(row["attempt_count"])
                    max_att = int(row["max_attempts"])
                    next_status = EventStatus.DEAD.value if attempts >= max_att else EventStatus.PENDING.value
                    err = (
                        "Exhausted attempts after crash recovery"
                        if next_status == EventStatus.DEAD.value
                        else "Reclaimed after stale lease / crash recovery"
                    )
                    conn.execute(
                        """
                        UPDATE event_queue
                        SET status = ?, lease_owner = '', lease_expires_at = '',
                            next_retry_at = '', error = ?, updated_at = ?
                        WHERE id = ?;
                        """,
                        (next_status, err, now_iso, str(row["id"])),
                    )
                    reclaimed += 1
                conn.execute("COMMIT;")
                return reclaimed
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def claim_next_event(
        self,
        worker_id: str,
        *,
        lease_seconds: int = DEFAULT_EVENT_LEASE_SECONDS,
        now: datetime | None = None,
    ) -> EventRecord | None:
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        lease_iso = _fmt_ts(now_dt + timedelta(seconds=max(10, lease_seconds)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT * FROM event_queue
                    WHERE status = ? AND (next_retry_at = '' OR next_retry_at <= ?)
                    ORDER BY
                        CASE priority
                            WHEN 'urgent' THEN 0
                            WHEN 'high' THEN 1
                            WHEN 'normal' THEN 2
                            ELSE 3
                        END ASC,
                        created_at ASC
                    LIMIT 1;
                    """,
                    (EventStatus.PENDING.value, now_iso),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                eid = str(row["id"])
                conn.execute(
                    """
                    UPDATE event_queue
                    SET status = ?, attempt_count = attempt_count + 1,
                        lease_owner = ?, lease_expires_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (EventStatus.PROCESSING.value, worker_id, lease_iso, now_iso, eid),
                )
                updated = conn.execute("SELECT * FROM event_queue WHERE id = ?;", (eid,)).fetchone()
                conn.execute("COMMIT;")
                assert updated is not None
                return self._row_to_event(updated)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def claim_event_by_id(
        self,
        event_id: str,
        worker_id: str,
        *,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> EventRecord | None:
        """Atomically claim a specific pending event by ID so concurrent daemon/webhook workers never double-route it."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        lease_iso = _fmt_ts(now_dt + timedelta(seconds=max(10, lease_seconds)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE event_queue
                    SET status = ?, attempt_count = attempt_count + 1,
                        lease_owner = ?, lease_expires_at = ?, updated_at = ?
                    WHERE id = ? AND status = ?;
                    """,
                    (
                        EventStatus.PROCESSING.value,
                        worker_id,
                        lease_iso,
                        now_iso,
                        event_id,
                        EventStatus.PENDING.value,
                    ),
                )
                if cur.rowcount != 1:
                    conn.execute("COMMIT;")
                    return None
                updated = conn.execute("SELECT * FROM event_queue WHERE id = ?;", (event_id,)).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_event(updated) if updated is not None else None
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def mark_event_done(
        self,
        event_id: str,
        *,
        route_action: str,
        session_id: str = "",
        now: datetime | None = None,
    ) -> EventRecord:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE event_queue
                    SET status = ?, route_action = ?, session_id = ?,
                        lease_owner = '', lease_expires_at = '', error = '',
                        updated_at = ?, processed_at = ?
                    WHERE id = ?;
                    """,
                    (EventStatus.DONE.value, route_action, session_id, now_iso, now_iso, event_id),
                )
                row = conn.execute("SELECT * FROM event_queue WHERE id = ?;", (event_id,)).fetchone()
                conn.execute("COMMIT;")
                if row is None:
                    raise KeyError(f"Event not found: {event_id}")
                return self._row_to_event(row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def mark_event_failed(
        self,
        event_id: str,
        *,
        error: str,
        now: datetime | None = None,
        base_backoff_seconds: float = 5.0,
    ) -> EventRecord:
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT attempt_count, max_attempts FROM event_queue WHERE id = ?;",
                    (event_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Event not found: {event_id}")
                attempts = int(row["attempt_count"])
                max_att = int(row["max_attempts"])
                if attempts >= max_att:
                    next_status = EventStatus.DEAD.value
                    retry_iso = ""
                else:
                    next_status = EventStatus.PENDING.value
                    delay = min(300.0, max(0.1, base_backoff_seconds) * (2 ** max(0, attempts - 1)))
                    retry_iso = _fmt_ts(now_dt + timedelta(seconds=delay))
                conn.execute(
                    """
                    UPDATE event_queue
                    SET status = ?, lease_owner = '', lease_expires_at = '',
                        next_retry_at = ?, error = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (next_status, retry_iso, error[:1000], now_iso, event_id),
                )
                updated = conn.execute("SELECT * FROM event_queue WHERE id = ?;", (event_id,)).fetchone()
                conn.execute("COMMIT;")
                assert updated is not None
                return self._row_to_event(updated)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Pending Approvals (Strict State Machine + Atomic CAS Execution) ---

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            id=str(row["id"]),
            kind=str(row["kind"]),
            source_event_id=str(row["source_event_id"]),
            session_id=str(row["session_id"]),
            title=str(row["title"]),
            summary=str(row["summary"]),
            payload=json.loads(str(row["payload_json"]) or "{}"),
            artifact_ids=tuple(json.loads(str(row["artifact_ids_json"]) or "[]")),
            status=ApprovalStatus(str(row["status"])),
            decision_note=str(row["decision_note"]),
            decided_at=str(row["decided_at"]),
            executed_at=str(row["executed_at"]),
            execution_result=str(row["execution_result"]),
            expires_at=str(row["expires_at"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def create_approval(
        self,
        *,
        kind: str,
        title: str,
        summary: str = "",
        payload: dict[str, Any] | None = None,
        source_event_id: str = "",
        session_id: str = "",
        artifact_ids: tuple[str, ...] = (),
        expires_at: str = "",
        now: datetime | None = None,
    ) -> tuple[ApprovalRecord, bool]:
        clean_kind = kind.strip()
        clean_payload = dict(payload or {})
        if clean_kind == "task_resume" and "extra_attempts" in clean_payload:
            clean_payload["extra_attempts"] = validate_extra_attempts(clean_payload["extra_attempts"])
        normalized_expires = _fmt_ts(_parse_ts(expires_at)) if expires_at.strip() else ""
        now_iso = _fmt_ts(_now_utc(now))
        aid = f"apr_{uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if source_event_id:
                    existing = conn.execute(
                        "SELECT * FROM pending_approvals WHERE source_event_id = ? AND kind = ?;",
                        (source_event_id, clean_kind),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("COMMIT;")
                        return self._row_to_approval(existing), False
                conn.execute(
                    """
                    INSERT INTO pending_approvals(
                        id, kind, source_event_id, session_id, title, summary,
                        payload_json, artifact_ids_json, status,
                        decision_note, decided_at, executed_at, execution_result,
                        expires_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', '', ?, ?, ?);
                    """,
                    (
                        aid,
                        clean_kind,
                        source_event_id.strip(),
                        session_id.strip(),
                        title.strip()[:200],
                        summary.strip()[:4000],
                        json.dumps(clean_payload, ensure_ascii=False, sort_keys=True),
                        json.dumps(list(artifact_ids), ensure_ascii=False),
                        ApprovalStatus.PENDING.value,
                        normalized_expires,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (aid,)).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_approval(row), True
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (approval_id,)).fetchone()
            return self._row_to_approval(row) if row is not None else None

    def list_approvals(
        self,
        *,
        status: ApprovalStatus | None = None,
        limit: int = 20,
    ) -> list[ApprovalRecord]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM pending_approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?;",
                    (status.value, max(1, min(limit, 100))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pending_approvals ORDER BY created_at DESC LIMIT ?;",
                    (max(1, min(limit, 100)),),
                ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    def expire_stale_approvals(self, *, now: datetime | None = None) -> int:
        """Transition all pending approvals whose expires_at <= now to `expired`."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        expired_count = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rows = conn.execute(
                    "SELECT id, expires_at FROM pending_approvals WHERE status = ? AND expires_at != '';",
                    (ApprovalStatus.PENDING.value,),
                ).fetchall()
                for row in rows:
                    if _is_expired(str(row["expires_at"]), now_dt):
                        assert_approval_transition(ApprovalStatus.PENDING, ApprovalStatus.EXPIRED)
                        conn.execute(
                            "UPDATE pending_approvals SET status = ?, updated_at = ? WHERE id = ?;",
                            (ApprovalStatus.EXPIRED.value, now_iso, str(row["id"])),
                        )
                        expired_count += 1
                conn.execute("COMMIT;")
                return expired_count
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def decide_approval(
        self,
        approval_id: str,
        *,
        approve: bool,
        note: str = "",
        now: datetime | None = None,
    ) -> ApprovalRecord:
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        target = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
        expired_at = ""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (approval_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Approval not found: {approval_id}")
                current = ApprovalStatus(str(row["status"]))
                if current == ApprovalStatus.PENDING and _is_expired(str(row["expires_at"]), now_dt):
                    assert_approval_transition(ApprovalStatus.PENDING, ApprovalStatus.EXPIRED)
                    conn.execute(
                        "UPDATE pending_approvals SET status = ?, updated_at = ? WHERE id = ?;",
                        (ApprovalStatus.EXPIRED.value, now_iso, approval_id),
                    )
                    conn.execute("COMMIT;")
                    expired_at = str(row["expires_at"])
                else:
                    assert_approval_transition(current, target)
                    conn.execute(
                        """
                        UPDATE pending_approvals
                        SET status = ?, decision_note = ?, decided_at = ?, updated_at = ?
                        WHERE id = ?;
                        """,
                        (target.value, note.strip()[:1000], now_iso, now_iso, approval_id),
                    )
                    updated = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (approval_id,)).fetchone()
                    conn.execute("COMMIT;")
                    assert updated is not None
                    return self._row_to_approval(updated)
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        raise IllegalApprovalTransitionError(
            f"Approval {approval_id} expired at {expired_at}; cannot transition to {target.value}"
        )

    def claim_approval_for_execution(
        self,
        approval_id: str,
        *,
        now: datetime | None = None,
    ) -> ApprovalRecord | None:
        """Atomically CAS one specific `approved` record by ID to `executing` without touching other approvals."""
        return self.claim_next_approved_for_execution(approval_id=approval_id, now=now)

    def claim_next_approved_for_execution(
        self,
        *,
        approval_id: str | None = None,
        now: datetime | None = None,
    ) -> ApprovalRecord | None:
        """Atomically CAS one `approved` record to `executing` so external side effects run at most once."""
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if approval_id is not None:
                    row = conn.execute(
                        "SELECT * FROM pending_approvals WHERE id = ? AND status = ?;",
                        (approval_id.strip(), ApprovalStatus.APPROVED.value),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT * FROM pending_approvals
                        WHERE status = ?
                        ORDER BY decided_at ASC, created_at ASC
                        LIMIT 1;
                        """,
                        (ApprovalStatus.APPROVED.value,),
                    ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                aid = str(row["id"])
                assert_approval_transition(ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING)
                conn.execute(
                    "UPDATE pending_approvals SET status = ?, updated_at = ? WHERE id = ?;",
                    (ApprovalStatus.EXECUTING.value, now_iso, aid),
                )
                updated = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (aid,)).fetchone()
                conn.execute("COMMIT;")
                assert updated is not None
                return self._row_to_approval(updated)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def reclaim_stale_executing_approvals(
        self,
        *,
        force_all_executing: bool = False,
        stale_after_seconds: int = 300,
        now: datetime | None = None,
    ) -> int:
        """Recover orphaned 'executing' approvals after a daemon crash/restart without blind side-effect replay."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        cutoff_iso = _fmt_ts(now_dt - timedelta(seconds=max(10, stale_after_seconds)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if force_all_executing:
                    rows = conn.execute(
                        "SELECT id FROM pending_approvals WHERE status = ?;",
                        (ApprovalStatus.EXECUTING.value,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id FROM pending_approvals WHERE status = ? AND updated_at < ?;",
                        (ApprovalStatus.EXECUTING.value, cutoff_iso),
                    ).fetchall()
                count = 0
                for row in rows:
                    assert_approval_transition(ApprovalStatus.EXECUTING, ApprovalStatus.FAILED)
                    conn.execute(
                        """
                        UPDATE pending_approvals
                        SET status = ?, execution_result = ?, updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            ApprovalStatus.FAILED.value,
                            "Interrupted during execution (daemon restart or crash); please verify external state before retrying.",
                            now_iso,
                            str(row["id"]),
                        ),
                    )
                    count += 1
                conn.execute("COMMIT;")
                return count
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def mark_approval_executed(
        self,
        approval_id: str,
        *,
        result: str = "",
        success: bool = True,
        now: datetime | None = None,
    ) -> ApprovalRecord:
        now_iso = _fmt_ts(_now_utc(now))
        target = ApprovalStatus.EXECUTED if success else ApprovalStatus.FAILED
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (approval_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Approval not found: {approval_id}")
                current = ApprovalStatus(str(row["status"]))
                assert_approval_transition(current, target)
                conn.execute(
                    """
                    UPDATE pending_approvals
                    SET status = ?, executed_at = ?, execution_result = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (target.value, now_iso, result[:2000], now_iso, approval_id),
                )
                updated = conn.execute("SELECT * FROM pending_approvals WHERE id = ?;", (approval_id,)).fetchone()
                conn.execute("COMMIT;")
                assert updated is not None
                return self._row_to_approval(updated)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Notifications Inbox ---

    @staticmethod
    def _row_to_notification(row: sqlite3.Row) -> NotificationRecord:
        return NotificationRecord(
            id=str(row["id"]),
            event_id=str(row["event_id"]),
            approval_id=str(row["approval_id"]),
            session_id=str(row["session_id"]),
            level=NotificationLevel(str(row["level"])),
            title=str(row["title"]),
            body=str(row["body"]),
            artifact_ids=tuple(json.loads(str(row["artifact_ids_json"]) or "[]")),
            channels=tuple(json.loads(str(row["channels_json"]) or "[]")),
            read_at=str(row["read_at"]),
            created_at=str(row["created_at"]),
        )

    def create_notification(
        self,
        *,
        level: NotificationLevel,
        title: str,
        body: str = "",
        event_id: str = "",
        approval_id: str = "",
        session_id: str = "",
        artifact_ids: tuple[str, ...] = (),
        channels: list[dict[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> tuple[NotificationRecord, bool]:
        now_iso = _fmt_ts(_now_utc(now))
        nid = f"ntf_{uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if event_id:
                    existing = conn.execute(
                        "SELECT * FROM notifications WHERE event_id = ?;",
                        (event_id,),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("COMMIT;")
                        return self._row_to_notification(existing), False
                conn.execute(
                    """
                    INSERT INTO notifications(
                        id, event_id, approval_id, session_id, level, title, body,
                        artifact_ids_json, channels_json, read_at, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?);
                    """,
                    (
                        nid,
                        event_id.strip(),
                        approval_id.strip(),
                        session_id.strip(),
                        level.value,
                        title.strip()[:200],
                        body.strip()[:4000],
                        json.dumps(list(artifact_ids), ensure_ascii=False),
                        json.dumps(channels or [], ensure_ascii=False),
                        now_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM notifications WHERE id = ?;", (nid,)).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_notification(row), True
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def update_notification_channels(self, notification_id: str, channels: list[dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "UPDATE notifications SET channels_json = ? WHERE id = ?;",
                    (json.dumps(channels, ensure_ascii=False), notification_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_notifications(
        self,
        *,
        unread_only: bool = False,
        level: NotificationLevel | None = None,
        limit: int = 20,
    ) -> list[NotificationRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("read_at = ''")
        if level is not None:
            clauses.append("level = ?")
            params.append(level.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 100)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM notifications {where} ORDER BY created_at DESC LIMIT ?;",
                params,
            ).fetchall()
            return [self._row_to_notification(r) for r in rows]

    def mark_notifications_read(
        self,
        notification_ids: list[str] | None = None,
        *,
        now: datetime | None = None,
    ) -> int:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not notification_ids:
                    cur = conn.execute(
                        "UPDATE notifications SET read_at = ? WHERE read_at = '';",
                        (now_iso,),
                    )
                else:
                    placeholders = ",".join("?" for _ in notification_ids)
                    cur = conn.execute(
                        f"UPDATE notifications SET read_at = ? WHERE read_at = '' AND id IN ({placeholders});",
                        [now_iso, *notification_ids],
                    )
                conn.execute("COMMIT;")
                return cur.rowcount
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Cron Jobs ---

    @staticmethod
    def _row_to_cron(row: sqlite3.Row) -> CronJobRecord:
        return CronJobRecord(
            id=str(row["id"]),
            name=str(row["name"]),
            cron_expr=str(row["cron_expr"]),
            timezone=str(row["timezone"]) if "timezone" in row.keys() and row["timezone"] else "local",
            event_type=str(row["event_type"]),
            title=str(row["title"]),
            payload=json.loads(str(row["payload_json"]) or "{}"),
            priority=EventPriority(str(row["priority"])),
            enabled=bool(row["enabled"]),
            last_run_at=str(row["last_run_at"]),
            next_run_at=str(row["next_run_at"]),
            updated_at=str(row["updated_at"]),
        )

    def upsert_cron_job(
        self,
        *,
        name: str,
        cron_expr: str,
        event_type: str,
        title: str,
        next_run_at: str,
        timezone: str = "local",
        payload: dict[str, Any] | None = None,
        priority: EventPriority = EventPriority.NORMAL,
        enabled: bool = True,
        now: datetime | None = None,
    ) -> CronJobRecord:
        now_iso = _fmt_ts(_now_utc(now))
        cid = f"crn_{uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO cron_jobs(
                        id, name, cron_expr, timezone, event_type, title, payload_json,
                        priority, enabled, last_run_at, next_run_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        cron_expr = excluded.cron_expr,
                        timezone = excluded.timezone,
                        event_type = excluded.event_type,
                        title = excluded.title,
                        payload_json = excluded.payload_json,
                        priority = excluded.priority,
                        enabled = excluded.enabled,
                        next_run_at = excluded.next_run_at,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        cid,
                        name.strip(),
                        cron_expr.strip(),
                        timezone.strip() or "local",
                        event_type.strip(),
                        title.strip()[:200],
                        json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                        priority.value,
                        1 if enabled else 0,
                        next_run_at,
                        now_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM cron_jobs WHERE name = ?;", (name.strip(),)).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_cron(row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_cron_jobs(self, *, enabled_only: bool = False) -> list[CronJobRecord]:
        with self._connect() as conn:
            if enabled_only:
                rows = conn.execute("SELECT * FROM cron_jobs WHERE enabled = 1 ORDER BY name ASC;").fetchall()
            else:
                rows = conn.execute("SELECT * FROM cron_jobs ORDER BY name ASC;").fetchall()
            return [self._row_to_cron(r) for r in rows]

    def advance_cron_job(
        self,
        job_id: str,
        *,
        last_run_at: str,
        next_run_at: str,
        now: datetime | None = None,
    ) -> None:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE cron_jobs
                    SET last_run_at = ?, next_run_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (last_run_at, next_run_at, now_iso, job_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Diagnostics / Summary ---

    def summary_counts(self, *, now: datetime | None = None) -> dict[str, Any]:
        now_dt = _now_utc(now)
        with self._connect() as conn:
            pending_events = int(
                conn.execute(
                    "SELECT COUNT(*) FROM event_queue WHERE status IN ('pending', 'processing');"
                ).fetchone()[0]
            )
            dead_events = int(
                conn.execute("SELECT COUNT(*) FROM event_queue WHERE status = 'dead';").fetchone()[0]
            )
            unread_notifications = int(
                conn.execute("SELECT COUNT(*) FROM notifications WHERE read_at = '';").fetchone()[0]
            )
            pending_rows = conn.execute(
                "SELECT expires_at FROM pending_approvals WHERE status = 'pending';"
            ).fetchall()
            pending_approvals = sum(1 for r in pending_rows if not _is_expired(str(r["expires_at"]), now_dt))
            approved_waiting = int(
                conn.execute(
                    "SELECT COUNT(*) FROM pending_approvals WHERE status = 'approved';"
                ).fetchone()[0]
            )
            cron_enabled = int(
                conn.execute("SELECT COUNT(*) FROM cron_jobs WHERE enabled = 1;").fetchone()[0]
            )
        return {
            "pending_events": pending_events,
            "dead_events": dead_events,
            "unread_notifications": unread_notifications,
            "pending_approvals": pending_approvals,
            "approved_waiting": approved_waiting,
            "cron_enabled": cron_enabled,
            "router_session_id": self.get_state("router_session_id"),
            "router_paused": self.get_state("router_paused") == "1",
        }
