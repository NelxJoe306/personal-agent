from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from typing import Any, Literal
from uuid import uuid4

from .models import (
    MemoryJobRecord,
    MemoryReceiptRecord,
    SemanticFactRecord,
    _utc_now,
)

_FACT_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]+|\d+[.)、])\s*")
_TOPIC_SAFE_RE = re.compile(r"[^a-z0-9_-]+")


def _normalize_fact_key(text: str) -> str:
    stripped = _FACT_BULLET_PREFIX_RE.sub("", text.strip())
    return " ".join(stripped.lower().split())


def _normalize_topic(topic: str) -> str:
    clean = _TOPIC_SAFE_RE.sub("-", topic.strip().lower()).strip("-")
    return clean[:40] or "general"


class _SemanticMemoryMixin:
    """Semantic facts, background memory distillation jobs, and receipts."""

    workspace: str | None
    _connect: Any
    _workspace_filter: Any
    _has_revoked_source: Any

    @staticmethod
    def _insert_memory_job(
        conn: sqlite3.Connection, session_id: str, message_ids: Sequence[str], now: str
    ) -> MemoryJobRecord:
        jid = f"mjob_{uuid4().hex[:12]}"
        clean_ids = tuple(dict.fromkeys(mid.strip() for mid in message_ids if mid and mid.strip()))
        conn.execute(
            """
            INSERT INTO memory_jobs(id, session_id, message_ids_json, status, attempts, error, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', 0, '', ?, ?);
            """,
            (jid, session_id, json.dumps(list(clean_ids)), now, now),
        )
        return MemoryJobRecord(
            id=jid,
            session_id=session_id,
            message_ids=clean_ids,
            status="pending",
            attempts=0,
            error="",
            created_at=now,
        )

    def enqueue_memory_job(self, session_id: str, message_ids: Sequence[str]) -> MemoryJobRecord:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                job = self._insert_memory_job(conn, session_id, message_ids, _utc_now())
                conn.execute("COMMIT;")
                return job
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_pending_memory_jobs(self, *, limit: int = 32) -> list[MemoryJobRecord]:
        ws_sql, ws_params = self._workspace_filter("session_id")
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, session_id, message_ids_json, status, attempts, error, created_at
                FROM memory_jobs
                WHERE status = 'pending'{ws_sql}
                ORDER BY attempts ASC, created_at ASC
                LIMIT ?;
                """,
                (*ws_params, max(1, min(limit, 100))),
            ).fetchall()
            return [
                MemoryJobRecord(
                    id=str(r["id"]),
                    session_id=str(r["session_id"]),
                    message_ids=tuple(json.loads(str(r["message_ids_json"]))),
                    status="pending",
                    attempts=int(r["attempts"]),
                    error=str(r["error"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def commit_memory_job_facts(
        self,
        *,
        job_id: str,
        session_id: str,
        processed_msg_ids: Sequence[str],
        facts: Sequence[tuple[str, str, str, Sequence[str]]],
    ) -> MemoryReceiptRecord:
        """Atomically commit validated semantic facts + receipt + job completion; blocks facts from revoked sources."""
        now = _utc_now()
        ws = self.workspace or ""
        committed = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing_rcpt = conn.execute(
                    "SELECT * FROM memory_receipts WHERE job_id = ?;",
                    (job_id,),
                ).fetchone()
                if existing_rcpt is not None:
                    conn.execute(
                        "UPDATE memory_jobs SET status = 'done', updated_at = ? WHERE id = ? AND status != 'done';",
                        (now, job_id),
                    )
                    conn.execute("COMMIT;")
                    return MemoryReceiptRecord(
                        job_id=str(existing_rcpt["job_id"]),
                        session_id=str(existing_rcpt["session_id"]),
                        processed_msg_ids=tuple(json.loads(str(existing_rcpt["processed_msg_ids_json"]))),
                        facts_committed=int(existing_rcpt["facts_committed"]),
                        committed_at=str(existing_rcpt["committed_at"]),
                    )

                existing_rows = conn.execute(
                    "SELECT fact_text FROM semantic_facts WHERE workspace = ? AND status = 'active';",
                    (ws,),
                ).fetchall()
                existing_norm_keys = {
                    _normalize_fact_key(str(r["fact_text"]))
                    for r in existing_rows
                    if str(r["fact_text"]).strip()
                }

                for topic, fact_text, source_msg_id, source_bindings in facts:
                    clean_fact = fact_text.strip()
                    if not clean_fact or not source_msg_id:
                        continue
                    b_tuple = tuple(dict.fromkeys(b for b in source_bindings if b))
                    if self._has_revoked_source(conn, b_tuple):
                        continue
                    norm_key = _normalize_fact_key(clean_fact)
                    if not norm_key or norm_key in existing_norm_keys:
                        continue
                    fid = f"fact_{uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO semantic_facts(
                            id, topic, fact_text, workspace, source_msg_id, source_binding_ids_json,
                            status, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?);
                        """,
                        (fid, _normalize_topic(topic), clean_fact, ws, source_msg_id, json.dumps(list(b_tuple)), now, now),
                    )
                    existing_norm_keys.add(norm_key)
                    committed += 1

                conn.execute(
                    """
                    INSERT INTO memory_receipts(job_id, session_id, processed_msg_ids_json, facts_committed, committed_at)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (job_id, session_id, json.dumps(list(processed_msg_ids)), committed, now),
                )
                conn.execute(
                    "UPDATE memory_jobs SET status = 'done', attempts = attempts + 1, updated_at = ? WHERE id = ?;",
                    (now, job_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return MemoryReceiptRecord(
            job_id=job_id,
            session_id=session_id,
            processed_msg_ids=tuple(processed_msg_ids),
            facts_committed=committed,
            committed_at=now,
        )

    def record_memory_job_failure(
        self, job_id: str, error: str, *, max_attempts: int = 3
    ) -> MemoryJobRecord | None:
        now = _utc_now()
        err_text = error[:500]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT id, session_id, message_ids_json, status, attempts, error, created_at FROM memory_jobs WHERE id = ?;",
                    (job_id,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                next_attempts = int(row["attempts"]) + 1
                next_status: Literal["pending", "done", "failed"] = (
                    "failed" if next_attempts >= max_attempts else "pending"
                )
                conn.execute(
                    "UPDATE memory_jobs SET status = ?, attempts = ?, error = ?, updated_at = ? WHERE id = ?;",
                    (next_status, next_attempts, err_text, now, job_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return MemoryJobRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            message_ids=tuple(json.loads(str(row["message_ids_json"]))),
            status=next_status,
            attempts=next_attempts,
            error=err_text,
            created_at=str(row["created_at"]),
        )

    def get_memory_job(self, job_id: str) -> MemoryJobRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, session_id, message_ids_json, status, attempts, error, created_at FROM memory_jobs WHERE id = ?;",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            return MemoryJobRecord(
                id=str(row["id"]),
                session_id=str(row["session_id"]),
                message_ids=tuple(json.loads(str(row["message_ids_json"]))),
                status=str(row["status"]),  # type: ignore[arg-type]
                attempts=int(row["attempts"]),
                error=str(row["error"]),
                created_at=str(row["created_at"]),
            )

    def list_semantic_facts(
        self, *, topic: str | None = None, active_only: bool = True, limit: int | None = 30
    ) -> list[SemanticFactRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if self.workspace is not None:
            clauses.append("workspace = ?")
            params.append(self.workspace)
        if topic:
            clauses.append("topic = ?")
            params.append(topic.strip().lower())
        if active_only:
            clauses.append("status = 'active'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(max(1, limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM semantic_facts {where} ORDER BY created_at DESC{limit_sql};",
                tuple(params),
            ).fetchall()
            return [
                SemanticFactRecord(
                    id=str(r["id"]),
                    topic=str(r["topic"]),
                    fact_text=str(r["fact_text"]),
                    workspace=str(r["workspace"]),
                    source_msg_id=str(r["source_msg_id"]),
                    source_binding_ids=tuple(json.loads(str(r["source_binding_ids_json"]))),
                    status=str(r["status"]),  # type: ignore[arg-type]
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def add_semantic_fact(
        self,
        *,
        topic: str = "general",
        fact_text: str,
        source_msg_id: str = "manual",
        source_binding_ids: Sequence[str] = (),
    ) -> tuple[SemanticFactRecord, bool]:
        """Insert a durable semantic fact (deduplicated by normalized text within the active workspace)."""
        clean_fact = " ".join(fact_text.strip().split())
        if not clean_fact:
            raise ValueError("fact_text cannot be empty")
        if len(clean_fact) > 500:
            clean_fact = clean_fact[:500].rstrip()
        norm_topic = _normalize_topic(topic)
        norm_key = _normalize_fact_key(clean_fact)
        now = _utc_now()
        ws = self.workspace or ""
        b_tuple = tuple(dict.fromkeys(b for b in source_binding_ids if b))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rows = conn.execute(
                    "SELECT * FROM semantic_facts WHERE workspace = ? AND status = 'active';",
                    (ws,),
                ).fetchall()
                for r in rows:
                    if _normalize_fact_key(str(r["fact_text"])) == norm_key:
                        conn.execute(
                            "UPDATE semantic_facts SET updated_at = ? WHERE id = ?;",
                            (now, r["id"]),
                        )
                        conn.execute("COMMIT;")
                        return (
                            SemanticFactRecord(
                                id=str(r["id"]),
                                topic=str(r["topic"]),
                                fact_text=str(r["fact_text"]),
                                workspace=str(r["workspace"]),
                                source_msg_id=str(r["source_msg_id"]),
                                source_binding_ids=tuple(json.loads(str(r["source_binding_ids_json"]))),
                                status="active",
                                created_at=str(r["created_at"]),
                            ),
                            False,
                        )
                fid = f"fact_{uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO semantic_facts(
                        id, topic, fact_text, workspace, source_msg_id, source_binding_ids_json,
                        status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?);
                    """,
                    (fid, norm_topic, clean_fact, ws, source_msg_id or "manual", json.dumps(list(b_tuple)), now, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return (
            SemanticFactRecord(
                id=fid,
                topic=norm_topic,
                fact_text=clean_fact,
                workspace=ws,
                source_msg_id=source_msg_id or "manual",
                source_binding_ids=b_tuple,
                status="active",
                created_at=now,
            ),
            True,
        )

    def delete_semantic_fact(self, fact_id: str) -> bool:
        """Soft-revoke an active semantic fact by ID within the current workspace."""
        clean_id = fact_id.strip()
        if not clean_id:
            return False
        now = _utc_now()
        clauses = ["id = ?", "status = 'active'"]
        params: list[Any] = [clean_id]
        if self.workspace is not None:
            clauses.append("workspace = ?")
            params.append(self.workspace)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    f"UPDATE semantic_facts SET status = 'revoked', updated_at = ? WHERE {' AND '.join(clauses)};",
                    (now, *params),
                )
                conn.execute("COMMIT;")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_memory_receipt(self, job_id: str) -> MemoryReceiptRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_receipts WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            return MemoryReceiptRecord(
                job_id=str(row["job_id"]),
                session_id=str(row["session_id"]),
                processed_msg_ids=tuple(json.loads(str(row["processed_msg_ids_json"]))),
                facts_committed=int(row["facts_committed"]),
                committed_at=str(row["committed_at"]),
            )
