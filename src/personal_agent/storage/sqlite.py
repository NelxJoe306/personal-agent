from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import weakref
from collections.abc import Iterator, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from pi_python import (
    Message,
    SystemMessage,
    decode_messages,
    encode_messages,
)

from .files_mixin import _FileAndAuditMixin
from .memory_mixin import _SemanticMemoryMixin
from .models import (
    REVOKED_FILE_NOTICE,
    SCHEMA_VERSION,
    CheckpointItem,
    CompactionRecord,
    FileBindingRecord,
    FtsHit,
    LedgerMessageRecord,
    MemoryJobRecord,
    MemoryReceiptRecord,
    SemanticFactRecord,
    SessionRecord,
    TaskCheckpointRecord,
    ToolAuditRecord,
    _compact_images_for_ledger,
    _extract_fts_and_short_terms,
    _extract_full_text,
    _extract_preview,
    _extract_query_terms,
    _fts_trigram_expr,
    _utc_now,
)
from .schema import init_sqlite_schema


def _close_tracked_connections(
    conns: set[sqlite3.Connection], lock: threading.Lock
) -> None:
    with lock:
        snapshot = list(conns)
        conns.clear()
    for conn in snapshot:
        try:
            conn.close()
        except Exception:
            pass

__all__ = [
    "REVOKED_FILE_NOTICE",
    "SCHEMA_VERSION",
    "CheckpointItem",
    "CompactionRecord",
    "FileBindingRecord",
    "FtsHit",
    "LedgerMessageRecord",
    "MemoryJobRecord",
    "MemoryReceiptRecord",
    "SQLiteSessionStore",
    "SemanticFactRecord",
    "SessionRecord",
    "TaskCheckpointRecord",
    "ToolAuditRecord",
]


class SQLiteSessionStore(_FileAndAuditMixin, _SemanticMemoryMixin):
    """SQLite WAL authoritative ledger for sessions, FTS5 search, checkpoints, compaction, and file bindings."""

    def __init__(self, db_path: Path, *, workspace: Path | None = None) -> None:
        self.db_path = db_path
        self.workspace = str(workspace.resolve()) if workspace is not None else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn_local = threading.local()
        self._conn_lock = threading.Lock()
        self._open_conns: set[sqlite3.Connection] = set()
        self._finalizer = weakref.finalize(
            self, _close_tracked_connections, self._open_conns, self._conn_lock
        )
        self._init_schema()

    def _workspace_filter(self, session_column: str = "session_id") -> tuple[str, tuple[str, ...]]:
        if self.workspace is None:
            return "", ()
        return f" AND {session_column} IN (SELECT id FROM sessions WHERE cwd = ?)", (self.workspace,)

    def _get_thread_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._conn_local, "conn", None)
        if conn is not None:
            with self._conn_lock:
                still_tracked = conn in self._open_conns
            if still_tracked:
                return conn
            self._conn_local.conn = None
        # Each connection is strictly bound to one thread via threading.local during use;
        # check_same_thread=False allows close() on shutdown to cleanly release worker-thread connections.
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        with self._conn_lock:
            self._open_conns.add(conn)
        self._conn_local.conn = conn
        return conn

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> tuple[int, int, int]:
        """Run a SQLite WAL checkpoint (`PASSIVE`, `FULL`, `RESTART`, or `TRUNCATE`)."""
        clean_mode = mode.strip().upper()
        if clean_mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
        with self._connect() as conn:
            row = conn.execute(f"PRAGMA wal_checkpoint({clean_mode});").fetchone()
            if row is None:
                return (0, 0, 0)
            return (int(row[0]), int(row[1]), int(row[2]))

    def _discard_thread_connection(self, conn: sqlite3.Connection) -> None:
        if getattr(self._conn_local, "conn", None) is conn:
            self._conn_local.conn = None
        with self._conn_lock:
            self._open_conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_thread_connection()
        try:
            yield conn
        except Exception:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
            except sqlite3.Error:
                self._discard_thread_connection(conn)
            raise

    def close(self) -> None:
        """Close all cached per-thread SQLite WAL connections owned by this store."""
        self._conn_local.conn = None
        _close_tracked_connections(self._open_conns, self._conn_lock)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            init_sqlite_schema(conn)

    def schema_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version';"
            ).fetchone()
            return int(row["value"]) if row is not None else 0

    # --- Sessions ---

    def create_session(
        self,
        cwd: Path | str,
        *,
        title: str = "",
        profile_name: str = "",
        provider: str = "",
        model: str = "",
        resolved_model: str = "",
        session_id: str | None = None,
    ) -> SessionRecord:
        sid = session_id or f"ses_{uuid4().hex[:12]}"
        now = _utc_now()
        cwd_str = str(Path(cwd).resolve()) if isinstance(cwd, Path) else cwd
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO sessions(
                        id, title, cwd, profile_name, provider, model, resolved_model, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (sid, title.strip(), cwd_str, profile_name, provider, model, resolved_model, now, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return SessionRecord(
            id=sid,
            title=title.strip(),
            cwd=cwd_str,
            profile_name=profile_name,
            provider=provider,
            model=model,
            resolved_model=resolved_model,
            created_at=now,
            updated_at=now,
            message_count=0,
        )

    def get_session(self, session_id: str) -> SessionRecord | None:
        scope, params = self._workspace_filter("s.id")
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT s.id, s.title, s.cwd, s.profile_name, s.provider, s.model, s.resolved_model,
                       s.created_at, s.updated_at, COUNT(m.id) AS message_count
                FROM sessions s
                LEFT JOIN ledger_messages m ON m.session_id = s.id
                WHERE s.id = ?{scope}
                GROUP BY s.id;
                """,
                (session_id, *params),
            ).fetchone()
            return self._row_to_session(row) if row is not None else None

    def list_sessions(
        self, *, cwd: Path | str | None = None, limit: int = 50, include_empty: bool = True
    ) -> list[SessionRecord]:
        having_clause = "" if include_empty else "HAVING COUNT(m.id) > 0 OR s.title != ''"
        with self._connect() as conn:
            if cwd is not None:
                cwd_str = str(Path(cwd).resolve()) if isinstance(cwd, Path) else cwd
                rows = conn.execute(
                    f"""
                    SELECT s.id, s.title, s.cwd, s.profile_name, s.provider, s.model, s.resolved_model,
                           s.created_at, s.updated_at, COUNT(m.id) AS message_count
                    FROM sessions s
                    LEFT JOIN ledger_messages m ON m.session_id = s.id
                    WHERE s.cwd = ?
                    GROUP BY s.id
                    {having_clause}
                    ORDER BY s.updated_at DESC, s.id DESC
                    LIMIT ?;
                    """,
                    (cwd_str, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT s.id, s.title, s.cwd, s.profile_name, s.provider, s.model, s.resolved_model,
                           s.created_at, s.updated_at, COUNT(m.id) AS message_count
                    FROM sessions s
                    LEFT JOIN ledger_messages m ON m.session_id = s.id
                    GROUP BY s.id
                    {having_clause}
                    ORDER BY s.updated_at DESC, s.id DESC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def rename_session(self, session_id: str, title: str) -> SessionRecord:
        clean = title.strip()
        if not clean:
            raise ValueError("Session title cannot be empty")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?;",
                    (clean, now, session_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"Session not found: {session_id}")
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        record = self.get_session(session_id)
        assert record is not None
        return record

    def update_session_model(
        self,
        session_id: str,
        *,
        provider: str,
        model: str,
        profile_name: str | None = None,
        resolved_model: str | None = None,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET provider = ?,
                        model = ?,
                        profile_name = COALESCE(?, profile_name),
                        resolved_model = COALESCE(?, resolved_model),
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (provider, model, profile_name, resolved_model, now, session_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def update_session_resolved_model(self, session_id: str, resolved_model: str) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "UPDATE sessions SET resolved_model = ?, updated_at = ? WHERE id = ?;",
                    (resolved_model, now, session_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Immutable Ledger Messages + FTS5 ---

    def append_messages(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        source_binding_ids: Sequence[str] = (),
        enqueue_memory_distill: bool = False,
    ) -> list[LedgerMessageRecord]:
        """Append ledger records and, when requested, queue their distillation in the same transaction."""
        filtered = _compact_images_for_ledger(
            [m for m in messages if not isinstance(m, SystemMessage)]
        )
        if not filtered:
            return []
        from ..permissions import redact_structured_fields

        envelope = json.loads(encode_messages(filtered))
        schema_ver = envelope.get("schema_version")
        serialized_items: list[dict[str, Any]] = list(envelope["messages"])
        for item_dict in serialized_items:
            content_blocks = item_dict.get("content")
            if isinstance(content_blocks, list):
                for block in content_blocks:
                    if isinstance(block, dict) and block.get("type") == "tool_call" and isinstance(block.get("arguments"), dict):
                        block["arguments"] = redact_structured_fields(block["arguments"])

        sources = tuple(dict.fromkeys(source_binding_ids))
        now = _utc_now()
        inserted: list[LedgerMessageRecord] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM ledger_messages WHERE session_id = ?;",
                    (session_id,),
                ).fetchone()
                next_seq = int(row["max_seq"]) + 1 if row is not None else 1
                source_revoked = self._has_revoked_source(conn, sources)

                for msg, item_dict in zip(filtered, serialized_items, strict=True):
                    mid = f"msg_{uuid4().hex[:14]}"
                    role = str(getattr(msg, "role", type(msg).__name__.lower()))
                    full_text = _extract_full_text(msg)
                    preview = _extract_preview(msg)
                    generated = role in {"assistant", "tool_result"}
                    item = {"schema_version": schema_ver, "message": item_dict}
                    if generated and source_revoked:
                        preview = REVOKED_FILE_NOTICE
                        full_text = ""
                        self._redact_payload(item)
                    payload = json.dumps(item, ensure_ascii=False)
                    conn.execute(
                        """
                        INSERT INTO ledger_messages(id, session_id, seq, role, text_preview, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (mid, session_id, next_seq, role, preview, payload, now),
                    )
                    if generated and sources:
                        conn.executemany(
                            "INSERT INTO ledger_file_sources(message_id, binding_id) VALUES (?, ?);",
                            ((mid, binding_id) for binding_id in sources),
                        )
                    if full_text:
                        conn.execute(
                            "INSERT INTO ledger_fts(message_id, session_id, role, body) VALUES (?, ?, ?, ?);",
                            (mid, session_id, role, full_text),
                        )
                    inserted.append(
                        LedgerMessageRecord(
                            id=mid,
                            session_id=session_id,
                            seq=next_seq,
                            role=role,
                            text_preview=preview,
                            payload_json=payload,
                            created_at=now,
                        )
                    )
                    next_seq += 1

                first_user = next((r.text_preview for r in inserted if r.role == "user" and r.text_preview), "")
                if first_user:
                    auto_title = first_user[:48] + ("…" if len(first_user) > 48 else "")
                    conn.execute(
                        "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ? AND title = '';",
                        (auto_title, now, session_id),
                    )
                conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?;",
                    (now, session_id),
                )
                if enqueue_memory_distill:
                    self._insert_memory_job(conn, session_id, [record.id for record in inserted], now)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def load_messages(self, session_id: str) -> list[Message]:
        return [msg for _mid, msg in self.load_messages_with_ids(session_id)]

    def load_messages_with_ids(self, session_id: str) -> list[tuple[str, Message]]:
        records = self.list_ledger_records(session_id, limit=100_000, offset=0)
        if not records:
            return []
        schema_ver: int | None = None
        items: list[dict[str, Any]] = []
        ids: list[str] = []
        for rec in records:
            parsed = json.loads(rec.payload_json)
            if "message" in parsed:
                schema_ver = parsed.get("schema_version", schema_ver)
                items.append(parsed["message"])
                ids.append(rec.id)
            elif "messages" in parsed:
                schema_ver = parsed.get("schema_version", schema_ver)
                for m in parsed["messages"]:
                    items.append(m)
                    ids.append(rec.id)
        envelope = {"schema_version": schema_ver, "messages": items}
        decoded = decode_messages(json.dumps(envelope, ensure_ascii=False))
        return list(zip(ids, decoded, strict=True))

    def save_turn_telemetry(
        self,
        session_id: str,
        message_id: str,
        telemetry: dict[str, Any],
    ) -> None:
        if not session_id or not message_id:
            return
        now = _utc_now()
        payload = json.dumps(telemetry, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO turn_telemetry(session_id, message_id, telemetry_json, created_at)
                    VALUES (?, ?, ?, ?);
                    """,
                    (session_id, message_id, payload, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_turn_telemetry(self, session_id: str) -> dict[str, dict[str, Any]]:
        if not session_id:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT message_id, telemetry_json FROM turn_telemetry WHERE session_id = ?;",
                (session_id,),
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                try:
                    parsed = json.loads(str(r["telemetry_json"]))
                    if isinstance(parsed, dict):
                        out[str(r["message_id"])] = parsed
                except (TypeError, ValueError):
                    continue
            return out

    def record_usage(
        self,
        *,
        role: str,
        session_id: str = "",
        ref_id: str = "",
        title: str = "",
        provider: str = "",
        model: str = "",
        thinking_level: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        requests: int = 1,
        tool_calls: int = 0,
        duration_ms: int = 0,
        status: str = "done",
        created_at: str | None = None,
    ) -> str:
        """Persist one Router / Worker / Briefing token usage entry into `usage_ledger`."""
        uid = f"usg_{uuid4().hex[:14]}"
        now = created_at or _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO usage_ledger(
                        id, role, session_id, ref_id, title, provider, model, thinking_level,
                        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                        requests, tool_calls, duration_ms, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        uid,
                        role.strip().lower() or "router",
                        session_id.strip(),
                        ref_id.strip(),
                        title.strip()[:160],
                        provider.strip(),
                        model.strip(),
                        thinking_level.strip(),
                        max(0, int(input_tokens)),
                        max(0, int(output_tokens)),
                        max(0, int(cache_read_tokens)),
                        max(0, int(cache_write_tokens)),
                        max(0, int(requests)),
                        max(0, int(tool_calls)),
                        max(0, int(duration_ms)),
                        status.strip() or "done",
                        now,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return uid

    def list_usage_records(
        self,
        *,
        role: str | None = None,
        since_iso: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if role:
            clauses.append("role = ?")
            params.append(role.strip().lower())
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM usage_ledger {where} ORDER BY created_at DESC LIMIT ?;",
                (*params, max(1, min(limit, 50_000))),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_ledger_records(
        self, session_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[LedgerMessageRecord]:
        scope, params = self._workspace_filter()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, session_id, seq, role, text_preview, payload_json, created_at
                FROM ledger_messages
                WHERE session_id = ?{scope}
                ORDER BY seq ASC
                LIMIT ? OFFSET ?;
                """,
                (session_id, *params, limit, offset),
            ).fetchall()
            return [self._row_to_ledger(r) for r in rows]

    def get_latest_message_preview(self, session_id: str) -> tuple[str, str] | None:
        """Return (text_preview, created_at) of the most recent user/assistant message in a session."""
        scope, params = self._workspace_filter()
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT text_preview, created_at
                FROM ledger_messages
                WHERE session_id = ?{scope}
                  AND role IN ('assistant', 'user')
                  AND TRIM(text_preview) != ''
                ORDER BY seq DESC
                LIMIT 1;
                """,
                (session_id, *params),
            ).fetchone()
            if row is None:
                return None
            return str(row["text_preview"] or ""), str(row["created_at"] or "")

    def get_messages_by_ids(self, message_ids: Sequence[str]) -> list[LedgerMessageRecord]:
        clean_ids = [mid.strip() for mid in message_ids if mid and mid.strip()]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        scope, params = self._workspace_filter()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, session_id, seq, role, text_preview, payload_json, created_at
                FROM ledger_messages
                WHERE id IN ({placeholders}){scope}
                ORDER BY created_at ASC, seq ASC;
                """,
                (*clean_ids, *params),
            ).fetchall()
            return [self._row_to_ledger(r) for r in rows]

    def search_ledger_fts(
        self,
        query: str,
        *,
        session_id: str | None = None,
        exclude_message_ids: set[str] | frozenset[str] = frozenset(),
        limit: int = 10,
    ) -> list[FtsHit]:
        fts_terms, short_terms = _extract_fts_and_short_terms(query)
        if not fts_terms and not short_terms:
            return []
        excluded = sorted({mid.strip() for mid in exclude_message_ids if mid and mid.strip()})
        excl_sql = ""
        excl_params: list[Any] = []
        if excluded:
            placeholders = ",".join("?" for _ in excluded)
            excl_sql = f" AND f.message_id NOT IN ({placeholders})"
            excl_params.extend(excluded)

        sess_sql = " AND f.session_id = ?" if session_id is not None else ""
        sess_params: list[Any] = [session_id] if session_id is not None else []
        workspace_sql, workspace_params = self._workspace_filter("f.session_id")
        sess_sql += workspace_sql
        sess_params.extend(workspace_params)

        match_expr = _fts_trigram_expr(fts_terms)
        rows: list[sqlite3.Row] = []
        with self._connect() as conn:
            if match_expr:
                sql_fts = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    "       m.created_at, bm25(ledger_fts) AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ledger_fts MATCH ?{sess_sql}{excl_sql} "
                    "ORDER BY rank ASC, m.created_at DESC "
                    "LIMIT ?;"
                )
                rows = list(conn.execute(sql_fts, tuple([match_expr, *sess_params, *excl_params, limit])).fetchall())
            if short_terms and len(rows) < limit:
                # Top up with parameterized LIKE for 1-2 char tokens (e.g. "uv", "端口", "邮件")
                # which cannot be indexed by FTS5 trigram directly.
                remaining = limit - len(rows)
                like_clauses = " OR ".join("LOWER(f.body) LIKE ? ESCAPE '\\'" for _ in short_terms)
                like_params = [
                    "%"
                    + t.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    + "%"
                    for t in short_terms
                ]
                like_rank = -0.5 if match_expr else -1.0
                sql_like = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    f"       m.created_at, {like_rank} AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ({like_clauses}){sess_sql}{excl_sql} "
                    "ORDER BY m.created_at DESC, m.seq DESC "
                    "LIMIT ?;"
                )
                like_rows = conn.execute(
                    sql_like,
                    tuple([*like_params, *sess_params, *excl_params, max(remaining * 2, limit)]),
                ).fetchall()
                rows.extend(like_rows)

        hits: list[FtsHit] = []
        seen: set[str] = set()
        for r in rows:
            mid = str(r["message_id"])
            if mid in seen:
                continue
            seen.add(mid)
            hits.append(
                FtsHit(
                    message_id=mid,
                    session_id=str(r["session_id"]),
                    seq=int(r["seq"]),
                    role=str(r["role"]),
                    preview=str(r["text_preview"]),
                    score=float(-r["rank"]),
                    created_at=str(r["created_at"]),
                )
            )
            if len(hits) >= limit:
                break
        return hits

    def file_sources(self, message_ids: Sequence[str], *, include_revoked: bool = False) -> set[str]:
        if not message_ids:
            return set()
        status_filter = "" if include_revoked else "WHERE binding.status = 'active' AND "
        where_clause = (
            "WHERE source.message_id IN (SELECT value FROM json_each(?))"
            if include_revoked
            else f"{status_filter}source.message_id IN (SELECT value FROM json_each(?))"
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT source.binding_id FROM ledger_file_sources source
                JOIN file_bindings binding ON binding.id = source.binding_id
                {where_clause};
                """,
                (json.dumps(list(message_ids)),),
            ).fetchall()
        return {str(row["binding_id"]) for row in rows}

    def revocation_revision(self) -> int:
        scope, params = self._workspace_filter()
        with self._connect() as conn:
            return int(conn.execute(
                f"SELECT COUNT(*) FROM file_bindings WHERE status = 'revoked'{scope};", params
            ).fetchone()[0])

    @staticmethod
    def _has_revoked_source(conn: sqlite3.Connection, sources: Sequence[str]) -> bool:
        if not sources:
            return False
        return conn.execute(
            """
            SELECT 1 FROM file_bindings
            WHERE status = 'revoked' AND id IN (SELECT value FROM json_each(?))
            LIMIT 1;
            """,
            (json.dumps(list(sources)),),
        ).fetchone() is not None

    # --- Task Checkpoints ---

    def save_task_checkpoint(
        self,
        *,
        task_id: str,
        session_id: str,
        goal: str,
        confirmed_progress: Sequence[CheckpointItem] | None = (),
        blockers: Sequence[CheckpointItem] | None = (),
        next_steps: Sequence[CheckpointItem] | None = (),
        source_binding_ids: Sequence[str] = (),
        allow_cross_session: bool = True,
    ) -> TaskCheckpointRecord:
        clean_task = task_id.strip()
        if not clean_task:
            raise ValueError("task_id cannot be empty")
        now = _utc_now()
        cid = f"chk_{uuid4().hex[:12]}"
        scope, params = self._workspace_filter()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not allow_cross_session and self.task_used_by_other_session(
                    clean_task, session_id=session_id, conn=conn
                ):
                    raise PermissionError(f"Cannot bind to existing cross-session task_id '{clean_task}'; use /checkpoint.")
                latest = self._get_latest_checkpoint(conn, clean_task, filter_revoked=False)
                progress = confirmed_progress if confirmed_progress is not None else (latest.confirmed_progress if latest else ())
                current_blockers = blockers if blockers is not None else (latest.blockers if latest else ())
                steps = next_steps if next_steps is not None else (latest.next_steps if latest else ())
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM task_checkpoints WHERE task_id = ?;",
                    (clean_task,),
                ).fetchone()
                next_ver = int(row["max_ver"]) + 1 if row is not None else 1
                conn.execute(
                    f"UPDATE task_checkpoints SET status = 'superseded' WHERE task_id = ? AND status = 'active'{scope};",
                    (clean_task, *params),
                )
                conn.execute(
                    """
                    INSERT INTO task_checkpoints(
                        id, task_id, session_id, version, goal,
                        confirmed_progress_json, blockers_json, next_steps_json,
                        status, created_at, goal_sources_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?);
                    """,
                    (
                        cid,
                        clean_task,
                        session_id,
                        next_ver,
                        goal.strip(),
                        json.dumps([asdict(i) for i in progress], ensure_ascii=False),
                        json.dumps([asdict(i) for i in current_blockers], ensure_ascii=False),
                        json.dumps([asdict(i) for i in steps], ensure_ascii=False),
                        now,
                        json.dumps(list(source_binding_ids)),
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return TaskCheckpointRecord(
            id=cid,
            task_id=clean_task,
            session_id=session_id,
            version=next_ver,
            goal=goal.strip(),
            confirmed_progress=tuple(progress),
            blockers=tuple(current_blockers),
            next_steps=tuple(steps),
            status="active",
            created_at=now,
            source_binding_ids=tuple(source_binding_ids),
        )

    def task_used_by_other_session(
        self, task_id: str, *, session_id: str, conn: sqlite3.Connection | None = None
    ) -> bool:
        """Check task ownership on the same connection used for a guarded write."""
        if conn is None:
            with self._connect() as connection:
                return self.task_used_by_other_session(task_id, session_id=session_id, conn=connection)
        scope, params = self._workspace_filter()
        return conn.execute(
            f"""
            SELECT 1 FROM task_checkpoints WHERE task_id = ? AND session_id != ?{scope}
            UNION ALL
            SELECT 1 FROM file_bindings WHERE task_id = ? AND session_id != ?{scope}
            LIMIT 1;
            """,
            (task_id.strip(), session_id, *params, task_id.strip(), session_id, *params),
        ).fetchone() is not None

    def get_latest_checkpoint(
        self, task_id: str, *, filter_revoked: bool = True
    ) -> TaskCheckpointRecord | None:
        with self._connect() as conn:
            return self._get_latest_checkpoint(conn, task_id, filter_revoked=filter_revoked)

    def _get_latest_checkpoint(
        self, conn: sqlite3.Connection, task_id: str, *, filter_revoked: bool
    ) -> TaskCheckpointRecord | None:
        scope, params = self._workspace_filter()
        row = conn.execute(
            f"""
            SELECT * FROM task_checkpoints WHERE task_id = ? AND status = 'active'{scope}
            ORDER BY version DESC LIMIT 1;
            """,
            (task_id.strip(), *params),
        ).fetchone()
        if row is None:
            return None

        def parse_items(raw_json: str) -> tuple[CheckpointItem, ...]:
            items: list[CheckpointItem] = []
            for entry in json.loads(raw_json):
                item = CheckpointItem(
                    text=str(entry.get("text", "")),
                    evidence_msg_id=str(entry.get("evidence_msg_id", "")),
                    artifact_id=str(entry.get("artifact_id", "")),
                    source_binding_ids=tuple(entry.get("source_binding_ids", ())),
                )
                if filter_revoked and self._has_revoked_source(conn, item.source_binding_ids):
                    continue
                if filter_revoked and item.artifact_id:
                    revoked = conn.execute(
                        f"SELECT 1 FROM file_bindings WHERE artifact_id = ? AND status = 'revoked'{scope} LIMIT 1;",
                        (item.artifact_id, *params),
                    ).fetchone()
                    if revoked and not conn.execute(
                        f"SELECT 1 FROM ledger_messages WHERE id = ? AND text_preview NOT LIKE '[REDACTED:%'{scope};",
                        (item.evidence_msg_id, *params),
                    ).fetchone():
                        continue
                items.append(item)
            return tuple(items)

        goal_sources = tuple(json.loads(str(row["goal_sources_json"])))
        if filter_revoked and self._has_revoked_source(conn, goal_sources):
            goal_sources = ()
            goal = ""
        else:
            goal = str(row["goal"])
        progress = parse_items(str(row["confirmed_progress_json"]))
        blockers = parse_items(str(row["blockers_json"]))
        steps = parse_items(str(row["next_steps_json"]))
        sources = set(goal_sources)
        for item in (*progress, *blockers, *steps):
            sources.update(item.source_binding_ids)
            if filter_revoked and item.artifact_id:
                bindings = conn.execute(
                    f"""
                    SELECT id FROM file_bindings
                    WHERE artifact_id = ? AND status = 'active'
                      AND (session_id = ? OR task_id = ?){scope};
                    """,
                    (item.artifact_id, row["session_id"], row["task_id"], *params),
                )
                sources.update(str(binding["id"]) for binding in bindings)
        return TaskCheckpointRecord(
            id=str(row["id"]),
            task_id=str(row["task_id"]),
            session_id=str(row["session_id"]),
            version=int(row["version"]),
            goal=goal,
            confirmed_progress=progress,
            blockers=blockers,
            next_steps=steps,
            status="active",
            created_at=str(row["created_at"]),
            source_binding_ids=tuple(sorted(sources)),
        )

    # --- Compaction Records ---

    def save_compaction_record(
        self,
        *,
        session_id: str,
        summary: str,
        covered_message_ids: Sequence[str],
        summarized_message_ids: Sequence[str],
        omitted_message_ids: Sequence[str] = (),
        tokens_before: int = 0,
        tokens_after: int = 0,
    ) -> CompactionRecord:
        cid = f"cmp_{uuid4().hex[:12]}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO compaction_records(
                        id, session_id, summary, covered_ids_json, summarized_ids_json,
                        omitted_ids_json, tokens_before, tokens_after, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        cid,
                        session_id,
                        summary,
                        json.dumps(list(covered_message_ids), ensure_ascii=False),
                        json.dumps(list(summarized_message_ids), ensure_ascii=False),
                        json.dumps(list(omitted_message_ids), ensure_ascii=False),
                        tokens_before,
                        tokens_after,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return CompactionRecord(
            id=cid,
            session_id=session_id,
            summary=summary,
            covered_message_ids=tuple(covered_message_ids),
            summarized_message_ids=tuple(summarized_message_ids),
            omitted_message_ids=tuple(omitted_message_ids),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            created_at=now,
        )

    def latest_compaction(self, session_id: str) -> CompactionRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM compaction_records
                WHERE session_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return CompactionRecord(
                id=str(row["id"]),
                session_id=str(row["session_id"]),
                summary=str(row["summary"]),
                covered_message_ids=tuple(json.loads(str(row["covered_ids_json"]))),
                summarized_message_ids=tuple(json.loads(str(row["summarized_ids_json"]))),
                omitted_message_ids=tuple(json.loads(str(row["omitted_ids_json"]))),
                tokens_before=int(row["tokens_before"]),
                tokens_after=int(row["tokens_after"]),
                created_at=str(row["created_at"]),
            )


    # --- Row Mappers ---

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> SessionRecord:
        keys = row.keys()
        return SessionRecord(
            id=str(row["id"]),
            title=str(row["title"]),
            cwd=str(row["cwd"]),
            profile_name=str(row["profile_name"]) if "profile_name" in keys else "",
            provider=str(row["provider"]),
            model=str(row["model"]),
            resolved_model=str(row["resolved_model"]) if "resolved_model" in keys else "",
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            message_count=int(row["message_count"]),
        )

    @staticmethod
    def _row_to_ledger(row: sqlite3.Row) -> LedgerMessageRecord:
        return LedgerMessageRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            seq=int(row["seq"]),
            role=str(row["role"]),
            text_preview=str(row["text_preview"]),
            payload_json=str(row["payload_json"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_file_binding(row: sqlite3.Row) -> FileBindingRecord:
        return FileBindingRecord(
            id=str(row["id"]),
            artifact_id=str(row["artifact_id"]),
            session_id=str(row["session_id"]),
            task_id=str(row["task_id"]),
            filename=str(row["filename"]),
            version=int(row["version"]),
            mime=str(row["mime"]),
            size_bytes=int(row["size_bytes"]),
            sha256=str(row["sha256"]),
            object_key=str(row["object_key"]),
            status="revoked" if str(row["status"]) == "revoked" else "active",
            created_at=str(row["created_at"]),
            revoked_at=str(row["revoked_at"]),
        )
