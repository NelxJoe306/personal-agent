from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any, Literal
from uuid import uuid4

from .models import (
    FtsHit,
    MemoryJobRecord,
    MemoryReceiptRecord,
    SemanticFactRecord,
    _utc_now,
)


class _SemanticMemoryMixin:
    """Dense vector indexing, associative completion graph, semantic facts, memory jobs, and receipts."""

    workspace: str | None
    _connect: Any
    _workspace_filter: Any
    _has_revoked_source: Any

    @staticmethod
    def _index_semantic_structures(
        conn: sqlite3.Connection, message_id: str, session_id: str, full_text: str, now: str
    ) -> None:
        from ..harness.semantic import embed_text, extract_salient_terms

        vec = embed_text(full_text)
        # Always persist a sentinel "[]" for zero-vector messages so startup backfill never re-scans them forever.
        vec_json = json.dumps(vec) if any(v != 0.0 for v in vec) else "[]"
        conn.execute(
            """
            INSERT OR REPLACE INTO ledger_embeddings(message_id, session_id, vector_json, updated_at)
            VALUES (?, ?, ?, ?);
            """,
            (message_id, session_id, vec_json, now),
        )
        terms = extract_salient_terms(full_text, max_terms=14)
        for i in range(len(terms)):
            for j in range(i + 1, min(len(terms), i + 6)):
                a, b = terms[i], terms[j]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO memory_graph_edges(src_term, dst_term, message_id, session_id, weight, created_at)
                    VALUES (?, ?, ?, ?, 1.0, ?);
                    """,
                    (a, b, message_id, session_id, now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO memory_graph_edges(src_term, dst_term, message_id, session_id, weight, created_at)
                    VALUES (?, ?, ?, ?, 1.0, ?);
                    """,
                    (b, a, message_id, session_id, now),
                )

    def search_dense(
        self,
        query: str,
        *,
        exclude_message_ids: set[str] | frozenset[str] = frozenset(),
        limit: int = 5,
        min_score: float = 0.35,
    ) -> list[FtsHit]:
        from ..harness.semantic import cosine_similarity, embed_text

        q_vec = embed_text(query)
        if not any(v != 0.0 for v in q_vec):
            return []
        excluded = {mid.strip() for mid in exclude_message_ids if mid and mid.strip()}
        ws_sql, ws_params = self._workspace_filter("e.session_id")
        scan_cap = max(2000, limit * 50)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT e.message_id, e.session_id, e.vector_json, e.updated_at, m.seq, m.role, m.text_preview, m.created_at
                FROM ledger_embeddings e
                JOIN ledger_messages m ON m.id = e.message_id
                WHERE e.vector_json != '[]'{ws_sql}
                ORDER BY m.created_at DESC
                LIMIT ?;
                """,
                (*ws_params, scan_cap),
            ).fetchall()

        vec_cache: dict[tuple[str, str], list[float]] | None = getattr(self, "_dense_vec_cache", None)
        if vec_cache is None:
            vec_cache = {}
            setattr(self, "_dense_vec_cache", vec_cache)

        scored: list[FtsHit] = []
        for r in rows:
            mid = str(r["message_id"])
            if mid in excluded:
                continue
            preview = str(r["text_preview"])
            if preview.startswith("[REDACTED:"):
                continue
            cache_key = (mid, str(r["updated_at"]))
            vec = vec_cache.get(cache_key)
            if vec is None:
                vec = json.loads(str(r["vector_json"]))
                if len(vec_cache) >= 2000:
                    vec_cache.clear()
                vec_cache[cache_key] = vec
            if not vec:
                continue
            sim = cosine_similarity(q_vec, vec)
            if sim >= min_score:
                scored.append(
                    FtsHit(
                        message_id=mid,
                        session_id=str(r["session_id"]),
                        seq=int(r["seq"]),
                        role=str(r["role"]),
                        preview=preview,
                        score=round(sim, 4),
                        created_at=str(r["created_at"]),
                    )
                )
        scored.sort(key=lambda h: (h.score, h.created_at), reverse=True)
        return scored[:limit]

    def search_completion(
        self,
        query: str,
        *,
        recent_context: str = "",
        exclude_message_ids: set[str] | frozenset[str] = frozenset(),
        limit: int = 5,
    ) -> list[FtsHit]:
        from ..harness.semantic import extract_salient_terms

        seed_terms = extract_salient_terms(f"{query} {recent_context}".strip(), max_terms=16)
        if not seed_terms:
            return []
        excluded = sorted({mid.strip() for mid in exclude_message_ids if mid and mid.strip()})
        excl_sql = ""
        excl_params: list[Any] = []
        if excluded:
            excl_ph = ",".join("?" for _ in excluded)
            excl_sql = f" AND g.message_id NOT IN ({excl_ph})"
            excl_params.extend(excluded)
        term_ph = ",".join("?" for _ in seed_terms)
        ws_sql, ws_params = self._workspace_filter("g.session_id")
        with self._connect() as conn:
            # 1-hop associative expansion: seed terms + neighbor terms linked via memory_graph_edges
            neighbor_rows = conn.execute(
                f"""
                SELECT dst_term, SUM(weight) AS total_w
                FROM memory_graph_edges g
                WHERE g.src_term IN ({term_ph}){ws_sql}
                GROUP BY dst_term
                ORDER BY total_w DESC
                LIMIT 16;
                """,
                (*seed_terms, *ws_params),
            ).fetchall()
            expanded_terms = list(dict.fromkeys([*seed_terms, *(str(r["dst_term"]) for r in neighbor_rows)]))
            exp_ph = ",".join("?" for _ in expanded_terms)
            rows = conn.execute(
                f"""
                SELECT g.message_id, g.session_id, m.seq, m.role, m.text_preview, m.created_at,
                       SUM(CASE WHEN g.src_term IN ({term_ph}) THEN g.weight ELSE g.weight * 0.4 END) AS graph_score
                FROM memory_graph_edges g
                JOIN ledger_messages m ON m.id = g.message_id
                WHERE g.src_term IN ({exp_ph}){ws_sql}{excl_sql}
                  AND m.text_preview NOT LIKE '[REDACTED:%'
                GROUP BY g.message_id
                ORDER BY graph_score DESC, m.created_at DESC
                LIMIT ?;
                """,
                (*seed_terms, *expanded_terms, *ws_params, *excl_params, max(limit * 2, 10)),
            ).fetchall()

        hits: list[FtsHit] = []
        for r in rows:
            mid = str(r["message_id"])
            if mid in excluded:
                continue
            preview = str(r["text_preview"])
            if preview.startswith("[REDACTED:"):
                continue
            hits.append(
                FtsHit(
                    message_id=mid,
                    session_id=str(r["session_id"]),
                    seq=int(r["seq"]),
                    role=str(r["role"]),
                    preview=preview,
                    score=float(r["graph_score"]),
                    created_at=str(r["created_at"]),
                )
            )
            if len(hits) >= limit:
                break
        return hits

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

                for topic, fact_text, source_msg_id, source_bindings in facts:
                    clean_fact = fact_text.strip()
                    if not clean_fact or not source_msg_id:
                        continue
                    b_tuple = tuple(dict.fromkeys(b for b in source_bindings if b))
                    if self._has_revoked_source(conn, b_tuple):
                        continue
                    dup = conn.execute(
                        "SELECT 1 FROM semantic_facts WHERE workspace = ? AND topic = ? AND fact_text = ? AND status = 'active' LIMIT 1;",
                        (ws, topic, clean_fact),
                    ).fetchone()
                    if dup is not None:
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
                        (fid, topic, clean_fact, ws, source_msg_id, json.dumps(list(b_tuple)), now, now),
                    )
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
