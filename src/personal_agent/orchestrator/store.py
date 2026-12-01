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
    AcceptanceCriteria,
    DeliveryReceipt,
    EventRecord,
    ExecutionEvidence,
    InvalidStateTransitionError,
    LeaseLostError,
    ReworkFeedback,
    RunRecord,
    RunStatus,
    TaskRecord,
    TaskSpec,
    TaskStatus,
    VerificationVerdict,
    assert_run_transition,
    assert_task_transition,
    validate_safe_identifier,
)

ORCHESTRATOR_SCHEMA_VERSION = 1
DEFAULT_LEASE_SECONDS = 90


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _fmt_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw).astimezone(UTC)


class OrchestratorStore:
    """SQLite WAL authoritative state machine, lease table, and idempotent event log for Multi-Agent orchestration.

    Schema and transactional claim/renew semantics are intentionally designed to mirror Postgres asyncpg migration.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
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
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS orch_schema_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS orch_tasks (
                        id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        spec_json TEXT NOT NULL,
                        acceptance_json TEXT NOT NULL,
                        max_attempts INTEGER NOT NULL,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        rework_feedback_json TEXT NOT NULL DEFAULT '',
                        verdict_json TEXT NOT NULL DEFAULT '',
                        receipt_json TEXT NOT NULL DEFAULT '',
                        resume_note TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                task_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(orch_tasks);").fetchall()}
                if "resume_note" not in task_cols:
                    conn.execute("ALTER TABLE orch_tasks ADD COLUMN resume_note TEXT NOT NULL DEFAULT '';")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_orch_tasks_status_created ON orch_tasks(status, created_at);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS orch_runs (
                        id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL REFERENCES orch_tasks(id) ON DELETE CASCADE,
                        attempt INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        worktree_path TEXT NOT NULL DEFAULT '',
                        branch TEXT NOT NULL DEFAULT '',
                        base_commit TEXT NOT NULL DEFAULT '',
                        lease_owner TEXT NOT NULL DEFAULT '',
                        lease_expires_at TEXT NOT NULL DEFAULT '',
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL DEFAULT '',
                        artifacts_hash TEXT NOT NULL DEFAULT '',
                        evidence_json TEXT NOT NULL DEFAULT '',
                        error TEXT NOT NULL DEFAULT '',
                        UNIQUE(task_id, attempt)
                    );
                    """
                )
                run_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(orch_runs);").fetchall()}
                if "base_commit" not in run_cols:
                    conn.execute("ALTER TABLE orch_runs ADD COLUMN base_commit TEXT NOT NULL DEFAULT '';")
                # Enforce at most ONE active run per task at the database constraint layer.
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_orch_runs_one_active_per_task
                    ON orch_runs(task_id)
                    WHERE status IN ('claimed', 'executing', 'artifact_ready');
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_orch_runs_lease ON orch_runs(status, lease_expires_at);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS orch_events (
                        id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL REFERENCES orch_tasks(id) ON DELETE CASCADE,
                        run_id TEXT NOT NULL DEFAULT '',
                        type TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        idempotency_key TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL,
                        consumed_at TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_orch_events_unconsumed ON orch_events(consumed_at, created_at);"
                )
                conn.execute(
                    "INSERT OR REPLACE INTO orch_schema_meta(key, value) VALUES ('schema_version', ?);",
                    (str(ORCHESTRATOR_SCHEMA_VERSION),),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Row decoders ---

    @staticmethod
    def _decode_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            id=str(row["id"]),
            status=TaskStatus(str(row["status"])),
            spec=TaskSpec.model_validate_json(str(row["spec_json"])),
            acceptance=AcceptanceCriteria.model_validate_json(str(row["acceptance_json"])),
            max_attempts=int(row["max_attempts"]),
            attempt_count=int(row["attempt_count"]),
            rework_feedback=(
                ReworkFeedback.model_validate_json(str(row["rework_feedback_json"]))
                if str(row["rework_feedback_json"])
                else None
            ),
            verdict=(
                VerificationVerdict.model_validate_json(str(row["verdict_json"]))
                if str(row["verdict_json"])
                else None
            ),
            receipt=(
                DeliveryReceipt.model_validate_json(str(row["receipt_json"]))
                if str(row["receipt_json"])
                else None
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            resume_note=str(row["resume_note"]),
        )

    @staticmethod
    def _decode_run(row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            id=str(row["id"]),
            task_id=str(row["task_id"]),
            attempt=int(row["attempt"]),
            status=RunStatus(str(row["status"])),
            worktree_path=str(row["worktree_path"]),
            branch=str(row["branch"]),
            base_commit=str(row["base_commit"]),
            lease_owner=str(row["lease_owner"]),
            lease_expires_at=str(row["lease_expires_at"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]),
            artifacts_hash=str(row["artifacts_hash"]),
            evidence=(
                ExecutionEvidence.model_validate_json(str(row["evidence_json"]))
                if str(row["evidence_json"])
                else None
            ),
            error=str(row["error"]),
        )

    @staticmethod
    def _decode_event(row: sqlite3.Row) -> EventRecord:
        return EventRecord(
            id=str(row["id"]),
            task_id=str(row["task_id"]),
            run_id=str(row["run_id"]),
            type=str(row["type"]),
            payload=json.loads(str(row["payload_json"])),
            idempotency_key=str(row["idempotency_key"]),
            created_at=str(row["created_at"]),
            consumed_at=str(row["consumed_at"]),
        )

    @staticmethod
    def _insert_event_tx(
        conn: sqlite3.Connection,
        *,
        task_id: str,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        idempotency_key: str,
        now_iso: str,
    ) -> EventRecord | None:
        eid = f"evt_{uuid4().hex[:14]}"
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO orch_events(
                id, task_id, run_id, type, payload_json, idempotency_key, created_at, consumed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, '');
            """,
            (eid, task_id, run_id, event_type, payload_json, idempotency_key, now_iso),
        )
        if cur.rowcount == 0:
            return None
        return EventRecord(
            id=eid,
            task_id=task_id,
            run_id=run_id,
            type=event_type,
            payload=payload,
            idempotency_key=idempotency_key,
            created_at=now_iso,
            consumed_at="",
        )

    # --- Tasks ---

    def create_task(
        self,
        spec: TaskSpec,
        acceptance: AcceptanceCriteria,
        *,
        auto_plan_done: bool = False,
        task_id: str | None = None,
        now: datetime | None = None,
    ) -> TaskRecord:
        """Persist a Pydantic-validated task and its initial event atomically."""
        tid = validate_safe_identifier(task_id, field_name="task_id") if task_id else f"tsk_{uuid4().hex[:12]}"
        now_iso = _fmt_ts(_now_utc(now))
        initial_status = TaskStatus.PLANNING_DONE if auto_plan_done else TaskStatus.PENDING
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO orch_tasks(
                        id, status, spec_json, acceptance_json, max_attempts, attempt_count,
                        rework_feedback_json, verdict_json, receipt_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 0, '', '', '', ?, ?);
                    """,
                    (
                        tid,
                        initial_status.value,
                        spec.model_dump_json(),
                        acceptance.model_dump_json(),
                        spec.max_attempts,
                        now_iso,
                        now_iso,
                    ),
                )
                self._insert_event_tx(
                    conn,
                    task_id=tid,
                    run_id="",
                    event_type="task.created",
                    payload={"status": initial_status.value, "title": spec.title},
                    idempotency_key=f"{tid}:task.created",
                    now_iso=now_iso,
                )
                row = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (tid,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert row is not None
        return self._decode_task(row)

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
        return self._decode_task(row) if row is not None else None

    def list_tasks(
        self, *, status: TaskStatus | None = None, limit: int = 50
    ) -> list[TaskRecord]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM orch_tasks WHERE status = ? ORDER BY created_at DESC LIMIT ?;",
                    (status.value, max(1, limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM orch_tasks ORDER BY created_at DESC LIMIT ?;",
                    (max(1, limit),),
                ).fetchall()
        return [self._decode_task(r) for r in rows]

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
        return self._decode_run(row) if row is not None else None

    def list_runs(self, task_id: str) -> list[RunRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orch_runs WHERE task_id = ? ORDER BY attempt ASC;",
                (task_id,),
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def transition_task(
        self,
        task_id: str,
        to_status: TaskStatus,
        *,
        event_type: str = "",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        now: datetime | None = None,
    ) -> TaskRecord:
        """Apply a validated task state transition atomically with an audit event.

        Direct transitions to DONE are forbidden here; tasks reach DONE only via verified verdict + delivery receipt.
        """
        if to_status == TaskStatus.DONE:
            raise InvalidStateTransitionError(
                "Cannot transition task directly to 'done'; pass record_verification_and_route + record_delivery_receipt."
            )
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Task not found: {task_id}")
                task = self._decode_task(row)
                if (task.status == TaskStatus.RUNNING and to_status == TaskStatus.VERIFYING) or (
                    task.status == TaskStatus.VERIFYING and to_status == TaskStatus.RUNNING
                ):
                    raise InvalidStateTransitionError(
                        f"Transition {task.status.value} -> {to_status.value} requires dedicated "
                        "evidence/verdict methods (mark_run_artifact_ready / record_verification_and_route)."
                    )
                assert_task_transition(task.status, to_status)
                if to_status in {TaskStatus.REJECTED, TaskStatus.NEEDS_HUMAN}:
                    conn.execute(
                        """
                        UPDATE orch_runs
                        SET status = ?, lease_owner = '', lease_expires_at = '', finished_at = ?,
                            error = CASE WHEN error = '' THEN ? ELSE error END
                        WHERE task_id = ? AND status IN ('claimed', 'executing', 'artifact_ready');
                        """,
                        (
                            RunStatus.ABANDONED.value,
                            now_iso,
                            f"Task transitioned to {to_status.value}",
                            task_id,
                        ),
                    )
                conn.execute(
                    "UPDATE orch_tasks SET status = ?, updated_at = ? WHERE id = ?;",
                    (to_status.value, now_iso, task_id),
                )
                ev_type = event_type or f"task.{to_status.value}"
                ev_key = idempotency_key or f"{task_id}:{ev_type}:{uuid4().hex[:8]}"
                self._insert_event_tx(
                    conn,
                    task_id=task_id,
                    run_id="",
                    event_type=ev_type,
                    payload={"from": task.status.value, "to": to_status.value, **(payload or {})},
                    idempotency_key=ev_key,
                    now_iso=now_iso,
                )
                updated = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert updated is not None
        return self._decode_task(updated)

    # --- Atomic Lease Claiming, Heartbeat Renewal & Execution Lifecycle ---

    def _expire_stale_leases_tx(self, conn: sqlite3.Connection, *, now_dt: datetime) -> int:
        now_iso = _fmt_ts(now_dt)
        stale_rows = conn.execute(
            """
            SELECT * FROM orch_runs
            WHERE status IN ('claimed', 'executing', 'artifact_ready')
              AND lease_expires_at != ''
              AND lease_expires_at < ?;
            """,
            (now_iso,),
        ).fetchall()
        expired_count = 0
        for rrow in stale_rows:
            run = self._decode_run(rrow)
            assert_run_transition(run.status, RunStatus.ABANDONED)
            conn.execute(
                """
                UPDATE orch_runs
                SET status = ?, finished_at = ?, error = ?
                WHERE id = ?;
                """,
                (
                    RunStatus.ABANDONED.value,
                    now_iso,
                    f"Lease expired for worker '{run.lease_owner}' at {run.lease_expires_at}",
                    run.id,
                ),
            )
            self._insert_event_tx(
                conn,
                task_id=run.task_id,
                run_id=run.id,
                event_type="run.lease_expired",
                payload={"attempt": run.attempt, "previous_owner": run.lease_owner, "previous_status": run.status.value},
                idempotency_key=f"{run.id}:run.lease_expired",
                now_iso=now_iso,
            )
            trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (run.task_id,)).fetchone()
            if trow is not None:
                task = self._decode_task(trow)
                if task.status in {TaskStatus.RUNNING, TaskStatus.VERIFYING}:
                    if task.attempt_count >= task.max_attempts:
                        assert_task_transition(task.status, TaskStatus.NEEDS_HUMAN)
                        conn.execute(
                            "UPDATE orch_tasks SET status = ?, updated_at = ? WHERE id = ?;",
                            (TaskStatus.NEEDS_HUMAN.value, now_iso, task.id),
                        )
                        self._insert_event_tx(
                            conn,
                            task_id=task.id,
                            run_id=run.id,
                            event_type="task.needs_human",
                            payload={"reason": "lease_expired_max_attempts", "attempts": task.attempt_count},
                            idempotency_key=f"{task.id}:needs_human:attempt-{task.attempt_count}",
                            now_iso=now_iso,
                        )
                    elif task.status == TaskStatus.VERIFYING:
                        assert_task_transition(task.status, TaskStatus.RUNNING)
                        conn.execute(
                            "UPDATE orch_tasks SET status = ?, updated_at = ? WHERE id = ?;",
                            (TaskStatus.RUNNING.value, now_iso, task.id),
                        )
                        self._insert_event_tx(
                            conn,
                            task_id=task.id,
                            run_id=run.id,
                            event_type="task.requeued_from_verifying",
                            payload={"reason": "verifying_lease_expired", "attempt": run.attempt},
                            idempotency_key=f"{run.id}:task.requeued_from_verifying",
                            now_iso=now_iso,
                        )
            expired_count += 1
        return expired_count

    def claim_next_run(
        self,
        worker_id: str,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        now: datetime | None = None,
    ) -> tuple[TaskRecord, RunRecord] | None:
        """Atomically expire stale leases and claim the oldest runnable task for worker_id."""
        clean_worker = validate_safe_identifier(worker_id, field_name="worker_id")
        if lease_seconds < 5:
            raise ValueError("lease_seconds must be >= 5")
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        expires_iso = _fmt_ts(now_dt + timedelta(seconds=lease_seconds))

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._expire_stale_leases_tx(conn, now_dt=now_dt)
                candidate = conn.execute(
                    """
                    SELECT t.*
                    FROM orch_tasks t
                    WHERE t.status IN ('planning_done', 'running')
                      AND t.attempt_count < t.max_attempts
                      AND NOT EXISTS (
                          SELECT 1 FROM orch_runs r
                          WHERE r.task_id = t.id
                            AND r.status IN ('claimed', 'executing', 'artifact_ready')
                      )
                    ORDER BY t.created_at ASC
                    LIMIT 1;
                    """
                ).fetchone()
                if candidate is None:
                    conn.execute("COMMIT;")
                    return None

                task = self._decode_task(candidate)
                if task.status != TaskStatus.RUNNING:
                    assert_task_transition(task.status, TaskStatus.RUNNING)

                next_attempt = task.attempt_count + 1
                run_id = f"run_{uuid4().hex[:12]}"
                conn.execute(
                    """
                    UPDATE orch_tasks
                    SET status = ?, attempt_count = ?, verdict_json = '', updated_at = ?
                    WHERE id = ?;
                    """,
                    (TaskStatus.RUNNING.value, next_attempt, now_iso, task.id),
                )
                conn.execute(
                    """
                    INSERT INTO orch_runs(
                        id, task_id, attempt, status, worktree_path, branch, base_commit,
                        lease_owner, lease_expires_at, started_at, finished_at,
                        artifacts_hash, evidence_json, error
                    )
                    VALUES (?, ?, ?, ?, '', '', '', ?, ?, ?, '', '', '', '');
                    """,
                    (
                        run_id,
                        task.id,
                        next_attempt,
                        RunStatus.CLAIMED.value,
                        clean_worker,
                        expires_iso,
                        now_iso,
                    ),
                )
                self._insert_event_tx(
                    conn,
                    task_id=task.id,
                    run_id=run_id,
                    event_type="run.claimed",
                    payload={"worker_id": clean_worker, "attempt": next_attempt, "lease_expires_at": expires_iso},
                    idempotency_key=f"{run_id}:run.claimed",
                    now_iso=now_iso,
                )
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task.id,)).fetchone()
                rrow = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow is not None and rrow is not None
        return self._decode_task(trow), self._decode_run(rrow)

    def renew_lease(
        self,
        run_id: str,
        worker_id: str,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        now: datetime | None = None,
    ) -> bool:
        """Heartbeat lease renewal; returns False if lease was lost/expired (caller MUST abort immediately)."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        new_expiry = _fmt_ts(now_dt + timedelta(seconds=max(5, lease_seconds)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE orch_runs
                    SET lease_expires_at = ?
                    WHERE id = ?
                      AND lease_owner = ?
                      AND status IN ('claimed', 'executing', 'artifact_ready')
                      AND lease_expires_at >= ?;
                    """,
                    (new_expiry, run_id, worker_id, now_iso),
                )
                conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def _assert_active_lease_tx(
        self, conn: sqlite3.Connection, run_id: str, worker_id: str, *, now_dt: datetime
    ) -> RunRecord:
        row = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        run = self._decode_run(row)
        if run.lease_owner != worker_id:
            raise LeaseLostError(
                f"Run '{run_id}' is owned by '{run.lease_owner}', not '{worker_id}'."
            )
        if run.status not in {RunStatus.CLAIMED, RunStatus.EXECUTING}:
            raise LeaseLostError(
                f"Run '{run_id}' is no longer active for lease holder (status={run.status.value})."
            )
        if not run.lease_expires_at or _parse_ts(run.lease_expires_at) < now_dt:
            raise LeaseLostError(
                f"Lease for run '{run_id}' owned by '{worker_id}' expired at {run.lease_expires_at}."
            )
        return run

    def mark_run_executing(
        self,
        run_id: str,
        worker_id: str,
        *,
        worktree_path: str,
        branch: str,
        base_commit: str = "",
        now: datetime | None = None,
    ) -> RunRecord:
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        clean_commit = base_commit.strip()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                run = self._assert_active_lease_tx(conn, run_id, worker_id, now_dt=now_dt)
                assert_run_transition(run.status, RunStatus.EXECUTING)
                conn.execute(
                    """
                    UPDATE orch_runs
                    SET status = ?, worktree_path = ?, branch = ?, base_commit = ?
                    WHERE id = ?;
                    """,
                    (RunStatus.EXECUTING.value, worktree_path, branch, clean_commit, run_id),
                )
                self._insert_event_tx(
                    conn,
                    task_id=run.task_id,
                    run_id=run_id,
                    event_type="run.executing",
                    payload={
                        "worktree_path": worktree_path,
                        "branch": branch,
                        "base_commit": clean_commit,
                        "worker_id": worker_id,
                    },
                    idempotency_key=f"{run_id}:run.executing",
                    now_iso=now_iso,
                )
                rrow = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert rrow is not None
        return self._decode_run(rrow)

    def mark_run_artifact_ready(
        self,
        run_id: str,
        worker_id: str,
        *,
        evidence: ExecutionEvidence,
        verify_lease_seconds: int = DEFAULT_LEASE_SECONDS * 3,
        now: datetime | None = None,
    ) -> tuple[TaskRecord, RunRecord]:
        """Record execution proof and move run -> artifact_ready, task -> verifying (NEVER directly to done)."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        verify_expires_iso = _fmt_ts(now_dt + timedelta(seconds=max(30, verify_lease_seconds)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                run = self._assert_active_lease_tx(conn, run_id, worker_id, now_dt=now_dt)
                assert_run_transition(run.status, RunStatus.ARTIFACT_READY)
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (run.task_id,)).fetchone()
                assert trow is not None
                task = self._decode_task(trow)
                assert_task_transition(task.status, TaskStatus.VERIFYING)

                # Keep a bounded verification lease so a crash before record_verification_and_route is recoverable.
                conn.execute(
                    """
                    UPDATE orch_runs
                    SET status = ?, lease_owner = ?, lease_expires_at = ?,
                        finished_at = ?, artifacts_hash = ?, evidence_json = ?
                    WHERE id = ?;
                    """,
                    (
                        RunStatus.ARTIFACT_READY.value,
                        worker_id,
                        verify_expires_iso,
                        now_iso,
                        evidence.artifacts_hash,
                        evidence.model_dump_json(),
                        run_id,
                    ),
                )
                conn.execute(
                    "UPDATE orch_tasks SET status = ?, verdict_json = '', updated_at = ? WHERE id = ?;",
                    (TaskStatus.VERIFYING.value, now_iso, task.id),
                )
                self._insert_event_tx(
                    conn,
                    task_id=task.id,
                    run_id=run_id,
                    event_type="run.artifact_ready",
                    payload={
                        "attempt": run.attempt,
                        "artifacts_hash": evidence.artifacts_hash,
                        "changed_files": list(evidence.changed_files),
                        "exit_code": evidence.exit_code,
                    },
                    idempotency_key=f"{run_id}:run.artifact_ready",
                    now_iso=now_iso,
                )
                trow_out = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task.id,)).fetchone()
                rrow_out = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow_out is not None and rrow_out is not None
        return self._decode_task(trow_out), self._decode_run(rrow_out)

    def mark_run_failed(
        self,
        run_id: str,
        worker_id: str,
        *,
        error: str,
        now: datetime | None = None,
    ) -> tuple[TaskRecord, RunRecord]:
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        clean_err = error.strip()[:2000] or "run failed"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                run = self._assert_active_lease_tx(conn, run_id, worker_id, now_dt=now_dt)
                assert_run_transition(run.status, RunStatus.FAILED)
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (run.task_id,)).fetchone()
                assert trow is not None
                task = self._decode_task(trow)

                conn.execute(
                    """
                    UPDATE orch_runs
                    SET status = ?, lease_owner = '', lease_expires_at = '',
                        finished_at = ?, error = ?
                    WHERE id = ?;
                    """,
                    (RunStatus.FAILED.value, now_iso, clean_err, run_id),
                )
                self._insert_event_tx(
                    conn,
                    task_id=task.id,
                    run_id=run_id,
                    event_type="run.failed",
                    payload={"attempt": run.attempt, "error": clean_err},
                    idempotency_key=f"{run_id}:run.failed",
                    now_iso=now_iso,
                )
                if task.attempt_count >= task.max_attempts:
                    assert_task_transition(task.status, TaskStatus.NEEDS_HUMAN)
                    conn.execute(
                        "UPDATE orch_tasks SET status = ?, updated_at = ? WHERE id = ?;",
                        (TaskStatus.NEEDS_HUMAN.value, now_iso, task.id),
                    )
                    self._insert_event_tx(
                        conn,
                        task_id=task.id,
                        run_id=run_id,
                        event_type="task.needs_human",
                        payload={"reason": "execution_failed_max_attempts", "error": clean_err},
                        idempotency_key=f"{task.id}:needs_human:attempt-{task.attempt_count}",
                        now_iso=now_iso,
                    )
                else:
                    conn.execute(
                        "UPDATE orch_tasks SET updated_at = ? WHERE id = ?;",
                        (now_iso, task.id),
                    )
                trow_out = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task.id,)).fetchone()
                rrow_out = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow_out is not None and rrow_out is not None
        return self._decode_task(trow_out), self._decode_run(rrow_out)

    # --- Independent Verification, Bounded Rework, Delivery Receipt & Human Resume ---

    def record_verification_and_route(
        self,
        run_id: str,
        verdict: VerificationVerdict,
        *,
        now: datetime | None = None,
    ) -> tuple[TaskRecord, RunRecord]:
        """Apply independent verifier verdict, verifying artifacts_hash equality, and route rework or acceptance."""
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rrow = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                if rrow is None:
                    raise KeyError(f"Run not found: {run_id}")
                run = self._decode_run(rrow)
                if run.status != RunStatus.ARTIFACT_READY:
                    raise InvalidStateTransitionError(
                        f"Cannot verify run '{run_id}' in status '{run.status.value}'; expected 'artifact_ready'."
                    )
                if run.artifacts_hash != verdict.artifacts_hash:
                    raise ValueError(
                        f"Artifacts hash mismatch on run '{run_id}': "
                        f"run={run.artifacts_hash} vs verdict={verdict.artifacts_hash}"
                    )
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (run.task_id,)).fetchone()
                assert trow is not None
                task = self._decode_task(trow)
                if task.status != TaskStatus.VERIFYING:
                    raise InvalidStateTransitionError(
                        f"Task '{task.id}' is in status '{task.status.value}', expected 'verifying'."
                    )

                if verdict.passed:
                    assert_run_transition(run.status, RunStatus.ACCEPTED)
                    conn.execute(
                        "UPDATE orch_runs SET status = ? WHERE id = ?;",
                        (RunStatus.ACCEPTED.value, run_id),
                    )
                    if task.acceptance.require_delivery_receipt:
                        # Task stays in 'verifying' until record_delivery_receipt verifies external delivery.
                        conn.execute(
                            "UPDATE orch_tasks SET verdict_json = ?, rework_feedback_json = '', updated_at = ? WHERE id = ?;",
                            (verdict.model_dump_json(), now_iso, task.id),
                        )
                        self._insert_event_tx(
                            conn,
                            task_id=task.id,
                            run_id=run_id,
                            event_type="run.accepted",
                            payload={
                                "attempt": run.attempt,
                                "artifacts_hash": verdict.artifacts_hash,
                                "awaiting_delivery_receipt": True,
                            },
                            idempotency_key=f"{run_id}:run.accepted",
                            now_iso=now_iso,
                        )
                    else:
                        assert_task_transition(task.status, TaskStatus.DONE)
                        conn.execute(
                            "UPDATE orch_tasks SET status = ?, verdict_json = ?, rework_feedback_json = '', updated_at = ? WHERE id = ?;",
                            (TaskStatus.DONE.value, verdict.model_dump_json(), now_iso, task.id),
                        )
                        self._insert_event_tx(
                            conn,
                            task_id=task.id,
                            run_id=run_id,
                            event_type="task.done",
                            payload={"attempt": run.attempt, "artifacts_hash": verdict.artifacts_hash},
                            idempotency_key=f"{run_id}:task.done",
                            now_iso=now_iso,
                        )
                else:
                    assert_run_transition(run.status, RunStatus.FAILED)
                    feedback = ReworkFeedback(
                        attempt=run.attempt,
                        failed_checks=verdict.failed_checks,
                        verifier_summary=verdict.summary,
                        evidence=verdict.evidence,
                    )
                    conn.execute(
                        "UPDATE orch_runs SET status = ?, error = ? WHERE id = ?;",
                        (RunStatus.FAILED.value, verdict.summary, run_id),
                    )
                    if task.attempt_count >= task.max_attempts:
                        next_task_status = TaskStatus.NEEDS_HUMAN
                        event_type = "task.needs_human"
                    else:
                        next_task_status = TaskStatus.RUNNING
                        event_type = "task.rework_scheduled"
                    assert_task_transition(task.status, next_task_status)
                    conn.execute(
                        """
                        UPDATE orch_tasks
                        SET status = ?, verdict_json = ?, rework_feedback_json = ?, updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            next_task_status.value,
                            verdict.model_dump_json(),
                            feedback.model_dump_json(),
                            now_iso,
                            task.id,
                        ),
                    )
                    self._insert_event_tx(
                        conn,
                        task_id=task.id,
                        run_id=run_id,
                        event_type=event_type,
                        payload={
                            "attempt": run.attempt,
                            "failed_checks": list(verdict.failed_checks),
                            "max_attempts": task.max_attempts,
                        },
                        idempotency_key=f"{run_id}:{event_type}",
                        now_iso=now_iso,
                    )

                trow_out = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task.id,)).fetchone()
                rrow_out = conn.execute("SELECT * FROM orch_runs WHERE id = ?;", (run_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow_out is not None and rrow_out is not None
        return self._decode_task(trow_out), self._decode_run(rrow_out)

    def record_delivery_receipt(
        self,
        task_id: str,
        receipt: DeliveryReceipt,
        *,
        now: datetime | None = None,
    ) -> TaskRecord:
        """Finalize task -> done ONLY after verified verdict + matching delivery receipt artifacts_hash."""
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                if trow is None:
                    raise KeyError(f"Task not found: {task_id}")
                task = self._decode_task(trow)
                if task.status != TaskStatus.VERIFYING:
                    raise InvalidStateTransitionError(
                        f"Cannot record delivery receipt for task '{task_id}' in status '{task.status.value}'."
                    )
                if task.verdict is None or not task.verdict.passed:
                    raise InvalidStateTransitionError(
                        f"Cannot complete task '{task_id}' without a passed VerificationVerdict."
                    )
                latest_run_row = conn.execute(
                    "SELECT * FROM orch_runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1;",
                    (task_id,),
                ).fetchone()
                if latest_run_row is None:
                    raise InvalidStateTransitionError(
                        f"Cannot complete task '{task_id}' without an accepted run."
                    )
                latest_run = self._decode_run(latest_run_row)
                if latest_run.status != RunStatus.ACCEPTED:
                    raise InvalidStateTransitionError(
                        f"Cannot record delivery receipt for task '{task_id}': latest run "
                        f"'{latest_run.id}' is in status '{latest_run.status.value}', expected 'accepted'."
                    )
                if latest_run.artifacts_hash != task.verdict.artifacts_hash:
                    raise ValueError(
                        f"Stale verdict mismatch for task '{task_id}': "
                        f"latest_run={latest_run.artifacts_hash} vs verdict={task.verdict.artifacts_hash}"
                    )
                if receipt.artifacts_hash != task.verdict.artifacts_hash:
                    raise ValueError(
                        f"Delivery receipt artifacts_hash mismatch for task '{task_id}': "
                        f"verdict={task.verdict.artifacts_hash} vs receipt={receipt.artifacts_hash}"
                    )
                assert_task_transition(task.status, TaskStatus.DONE)
                conn.execute(
                    """
                    UPDATE orch_tasks
                    SET status = ?, receipt_json = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (TaskStatus.DONE.value, receipt.model_dump_json(), now_iso, task_id),
                )
                self._insert_event_tx(
                    conn,
                    task_id=task_id,
                    run_id="",
                    event_type="task.delivered",
                    payload={
                        "kind": receipt.kind,
                        "ref": receipt.ref,
                        "artifacts_hash": receipt.artifacts_hash,
                    },
                    idempotency_key=f"{task_id}:delivered:{receipt.kind}:{receipt.ref}",
                    now_iso=now_iso,
                )
                trow_out = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow_out is not None
        return self._decode_task(trow_out)

    def resume_task(
        self,
        task_id: str,
        *,
        note: str = "",
        extra_attempts: int = 1,
        now: datetime | None = None,
    ) -> TaskRecord:
        """Human takeover recovery: move a needs_human task back to planning_done with fresh attempt quota."""
        if extra_attempts < 1 or extra_attempts > 5:
            raise ValueError("extra_attempts must be between 1 and 5")
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                trow = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                if trow is None:
                    raise KeyError(f"Task not found: {task_id}")
                task = self._decode_task(trow)
                if task.status != TaskStatus.NEEDS_HUMAN:
                    raise InvalidStateTransitionError(
                        f"resume_task only applies to 'needs_human' tasks (current={task.status.value})."
                    )
                # Abandon any stray non-terminal runs before reopening the task.
                conn.execute(
                    """
                    UPDATE orch_runs
                    SET status = ?, lease_owner = '', lease_expires_at = '', finished_at = ?
                    WHERE task_id = ? AND status IN ('claimed', 'executing', 'artifact_ready');
                    """,
                    (RunStatus.ABANDONED.value, now_iso, task_id),
                )
                new_max = max(task.max_attempts, task.attempt_count + extra_attempts)
                assert_task_transition(task.status, TaskStatus.PLANNING_DONE)
                conn.execute(
                    """
                    UPDATE orch_tasks
                    SET status = ?, max_attempts = ?, verdict_json = '', resume_note = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (TaskStatus.PLANNING_DONE.value, new_max, note.strip()[:2000], now_iso, task_id),
                )
                self._insert_event_tx(
                    conn,
                    task_id=task_id,
                    run_id="",
                    event_type="task.resumed",
                    payload={"note": note.strip(), "new_max_attempts": new_max},
                    idempotency_key=f"{task_id}:resumed:{task.attempt_count}:{new_max}",
                    now_iso=now_iso,
                )
                trow_out = conn.execute("SELECT * FROM orch_tasks WHERE id = ?;", (task_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert trow_out is not None
        return self._decode_task(trow_out)

    # --- Idempotent Event Queue ---

    def append_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
        run_id: str = "",
        now: datetime | None = None,
    ) -> EventRecord | None:
        """Append an idempotent event; returns None silently when idempotency_key already exists."""
        clean_key = idempotency_key.strip()
        if not clean_key:
            raise ValueError("idempotency_key must not be empty")
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                ev = self._insert_event_tx(
                    conn,
                    task_id=task_id,
                    run_id=run_id,
                    event_type=event_type,
                    payload=payload,
                    idempotency_key=clean_key,
                    now_iso=now_iso,
                )
                conn.execute("COMMIT;")
                return ev
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def pull_unconsumed_events(self, *, limit: int = 50) -> list[EventRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM orch_events
                WHERE consumed_at = ''
                ORDER BY created_at ASC
                LIMIT ?;
                """,
                (max(1, limit),),
            ).fetchall()
        return [self._decode_event(r) for r in rows]

    def ack_event(self, event_id: str, *, now: datetime | None = None) -> bool:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "UPDATE orch_events SET consumed_at = ? WHERE id = ? AND consumed_at = '';",
                    (now_iso, event_id),
                )
                conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_events(self, task_id: str) -> list[EventRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orch_events WHERE task_id = ? ORDER BY created_at ASC;",
                (task_id,),
            ).fetchall()
        return [self._decode_event(r) for r in rows]
