from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pi_python import Message, SystemMessage, TextContent, decode_messages, encode_messages

SCHEMA_VERSION = 3


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _extract_full_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, Sequence):
        parts: list[str] = []
        for block in content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            elif hasattr(block, "text") and isinstance(block.text, str):
                parts.append(block.text)
            elif hasattr(block, "name") and isinstance(block.name, str):
                args = getattr(block, "arguments", None)
                parts.append(f"[tool:{block.name} {args}]" if args else f"[tool:{block.name}]")
        return "\n".join(p.strip() for p in parts if p and p.strip())
    return str(content or "").strip()


def _extract_preview(message: Any, *, max_chars: int = 160) -> str:
    compact = " ".join(_extract_full_text(message).split())
    if len(compact) > max_chars:
        return compact[: max_chars - 1] + "…"
    return compact


def _extract_query_terms(raw_query: str) -> list[str]:
    """Extract searchable ASCII/identifier/CJK tokens from a user query."""
    return re.findall(r"[A-Za-z0-9_.\-/:]+|[\u4e00-\u9fff]+", raw_query)[:12]


def _fts_trigram_expr(terms: Sequence[str]) -> str:
    """Build a safe FTS5 trigram MATCH expression for terms of length >= 3."""
    long_terms = [t for t in terms if len(t) >= 3]
    if not long_terms:
        return ""
    escaped = ['"' + t.replace('"', '""') + '"' for t in long_terms]
    return " OR ".join(escaped)


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    title: str
    cwd: str
    provider: str
    model: str
    created_at: str
    updated_at: str
    message_count: int
    profile_name: str = ""
    resolved_model: str = ""


@dataclass(frozen=True, slots=True)
class LedgerMessageRecord:
    id: str
    session_id: str
    seq: int
    role: str
    text_preview: str
    payload_json: str
    created_at: str

    def full_text(self) -> str:
        parsed = json.loads(self.payload_json)
        msg_dict = parsed.get("message")
        if isinstance(msg_dict, dict):
            content = msg_dict.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                parts: list[str] = []
                for block in content:
                    if isinstance(block, dict):
                        text = block.get("text")
                        if isinstance(text, str) and text.strip():
                            parts.append(text.strip())
                        elif isinstance(block.get("name"), str):
                            args = block.get("arguments")
                            parts.append(
                                f"[tool:{block['name']} {args}]" if args else f"[tool:{block['name']}]"
                            )
                    elif isinstance(block, str) and block.strip():
                        parts.append(block.strip())
                return "\n".join(parts).strip()
        return self.text_preview


@dataclass(frozen=True, slots=True)
class FtsHit:
    message_id: str
    session_id: str
    seq: int
    role: str
    preview: str
    score: float
    created_at: str


@dataclass(frozen=True, slots=True)
class CheckpointItem:
    text: str
    evidence_msg_id: str = ""
    artifact_id: str = ""


@dataclass(frozen=True, slots=True)
class TaskCheckpointRecord:
    id: str
    task_id: str
    session_id: str
    version: int
    goal: str
    confirmed_progress: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    blockers: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    next_steps: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    status: Literal["active", "superseded"] = "active"
    created_at: str = ""


@dataclass(frozen=True, slots=True)
class CompactionRecord:
    id: str
    session_id: str
    summary: str
    covered_message_ids: tuple[str, ...]
    summarized_message_ids: tuple[str, ...]
    omitted_message_ids: tuple[str, ...]
    tokens_before: int
    tokens_after: int
    created_at: str


@dataclass(frozen=True, slots=True)
class FileBindingRecord:
    id: str
    artifact_id: str
    session_id: str
    task_id: str
    filename: str
    version: int
    mime: str
    size_bytes: int
    sha256: str
    object_key: str
    status: Literal["active", "revoked"]
    created_at: str
    revoked_at: str = ""


class SQLiteSessionStore:
    """SQLite WAL authoritative ledger for sessions, FTS5 search, checkpoints, compaction, and file bindings."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL DEFAULT '',
                        cwd TEXT NOT NULL,
                        profile_name TEXT NOT NULL DEFAULT '',
                        provider TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        resolved_model TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                existing_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(sessions);").fetchall()
                }
                if "profile_name" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE sessions ADD COLUMN profile_name TEXT NOT NULL DEFAULT '';"
                    )
                if "resolved_model" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE sessions ADD COLUMN resolved_model TEXT NOT NULL DEFAULT '';"
                    )

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ledger_messages (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                        seq INTEGER NOT NULL,
                        role TEXT NOT NULL,
                        text_preview TEXT NOT NULL DEFAULT '',
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(session_id, seq)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_ledger_messages_session_seq
                    ON ledger_messages(session_id, seq ASC);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_sessions_updated
                    ON sessions(updated_at DESC);
                    """
                )

                ver_row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version';"
                ).fetchone()
                prev_version = int(ver_row["value"]) if ver_row is not None else 0

                # M2-A: FTS5 trigram full-text index (supports CJK substring & error code search)
                if prev_version < 3:
                    conn.execute("DROP TABLE IF EXISTS ledger_fts;")
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS ledger_fts USING fts5(
                        message_id UNINDEXED,
                        session_id UNINDEXED,
                        role UNINDEXED,
                        body,
                        tokenize='trigram'
                    );
                    """
                )
                if prev_version < 3:
                    existing_rows = conn.execute(
                        "SELECT id, session_id, seq, role, text_preview, payload_json, created_at FROM ledger_messages;"
                    ).fetchall()
                    for r in existing_rows:
                        rec = self._row_to_ledger(r)
                        body = rec.full_text()
                        if body and not body.startswith("[REDACTED:"):
                            conn.execute(
                                "INSERT INTO ledger_fts(message_id, session_id, role, body) VALUES (?, ?, ?, ?);",
                                (rec.id, rec.session_id, rec.role, body),
                            )

                # M2-A: Versioned cross-session task checkpoints
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS task_checkpoints (
                        id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        goal TEXT NOT NULL DEFAULT '',
                        confirmed_progress_json TEXT NOT NULL DEFAULT '[]',
                        blockers_json TEXT NOT NULL DEFAULT '[]',
                        next_steps_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        UNIQUE(task_id, version)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_task_checkpoints_task_ver
                    ON task_checkpoints(task_id, version DESC);
                    """
                )

                # M2-A: Session compaction records tracking covered/summarized/omitted IDs
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS compaction_records (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                        summary TEXT NOT NULL,
                        covered_ids_json TEXT NOT NULL DEFAULT '[]',
                        summarized_ids_json TEXT NOT NULL DEFAULT '[]',
                        omitted_ids_json TEXT NOT NULL DEFAULT '[]',
                        tokens_before INTEGER NOT NULL DEFAULT 0,
                        tokens_after INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    );
                    """
                )

                # M2-A: Versioned temporary file bindings with active revocation
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS file_bindings (
                        id TEXT PRIMARY KEY,
                        artifact_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        task_id TEXT NOT NULL DEFAULT '',
                        filename TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        mime TEXT NOT NULL DEFAULT 'text/plain',
                        size_bytes INTEGER NOT NULL DEFAULT 0,
                        sha256 TEXT NOT NULL,
                        object_key TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        revoked_at TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_file_bindings_session_status
                    ON file_bindings(session_id, status);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_file_bindings_artifact
                    ON file_bindings(artifact_id, status);
                    """
                )

                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?);",
                    (str(SCHEMA_VERSION),),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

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
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.id, s.title, s.cwd, s.profile_name, s.provider, s.model, s.resolved_model,
                       s.created_at, s.updated_at, COUNT(m.id) AS message_count
                FROM sessions s
                LEFT JOIN ledger_messages m ON m.session_id = s.id
                WHERE s.id = ?
                GROUP BY s.id;
                """,
                (session_id,),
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
        self, session_id: str, messages: Sequence[Message]
    ) -> list[LedgerMessageRecord]:
        filtered = [m for m in messages if not isinstance(m, SystemMessage)]
        if not filtered:
            return []
        envelope = json.loads(encode_messages(filtered))
        schema_ver = envelope.get("schema_version")
        serialized_items: list[dict[str, Any]] = list(envelope["messages"])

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

                for msg, item_dict in zip(filtered, serialized_items, strict=True):
                    mid = f"msg_{uuid4().hex[:14]}"
                    role = str(getattr(msg, "role", type(msg).__name__.lower()))
                    full_text = _extract_full_text(msg)
                    preview = _extract_preview(msg)
                    payload = json.dumps(
                        {"schema_version": schema_ver, "message": item_dict},
                        ensure_ascii=False,
                    )
                    conn.execute(
                        """
                        INSERT INTO ledger_messages(id, session_id, seq, role, text_preview, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (mid, session_id, next_seq, role, preview, payload, now),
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
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def load_messages(self, session_id: str) -> list[Message]:
        records = self.list_ledger_records(session_id, limit=100_000, offset=0)
        if not records:
            return []
        schema_ver: int | None = None
        items: list[dict[str, Any]] = []
        for rec in records:
            parsed = json.loads(rec.payload_json)
            if "message" in parsed:
                schema_ver = parsed.get("schema_version", schema_ver)
                items.append(parsed["message"])
            elif "messages" in parsed:
                schema_ver = parsed.get("schema_version", schema_ver)
                items.extend(parsed["messages"])
        envelope = {"schema_version": schema_ver, "messages": items}
        return decode_messages(json.dumps(envelope, ensure_ascii=False))

    def list_ledger_records(
        self, session_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[LedgerMessageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, seq, role, text_preview, payload_json, created_at
                FROM ledger_messages
                WHERE session_id = ?
                ORDER BY seq ASC
                LIMIT ? OFFSET ?;
                """,
                (session_id, limit, offset),
            ).fetchall()
            return [self._row_to_ledger(r) for r in rows]

    def get_messages_by_ids(self, message_ids: Sequence[str]) -> list[LedgerMessageRecord]:
        clean_ids = [mid.strip() for mid in message_ids if mid and mid.strip()]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, session_id, seq, role, text_preview, payload_json, created_at
                FROM ledger_messages
                WHERE id IN ({placeholders})
                ORDER BY created_at ASC, seq ASC;
                """,
                tuple(clean_ids),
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
        terms = _extract_query_terms(query)
        if not terms:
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

        match_expr = _fts_trigram_expr(terms)
        short_terms = [t for t in terms if len(t) < 3]
        rows: list[sqlite3.Row] = []
        with self._connect() as conn:
            if match_expr and not short_terms:
                sql = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    "       m.created_at, bm25(ledger_fts) AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ledger_fts MATCH ?{sess_sql}{excl_sql} "
                    "ORDER BY rank ASC, m.created_at DESC "
                    "LIMIT ?;"
                )
                params = [match_expr, *sess_params, *excl_params, limit]
                rows = conn.execute(sql, tuple(params)).fetchall()
            elif match_expr and short_terms:
                # Mixed query: combine FTS5 trigram hits (long terms) with parameterized LIKE hits (short terms)
                sql_fts = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    "       m.created_at, bm25(ledger_fts) AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ledger_fts MATCH ?{sess_sql}{excl_sql} "
                    "ORDER BY rank ASC, m.created_at DESC "
                    "LIMIT ?;"
                )
                fts_rows = conn.execute(sql_fts, tuple([match_expr, *sess_params, *excl_params, limit])).fetchall()
                like_clauses = " OR ".join("LOWER(f.body) LIKE ? ESCAPE '\\'" for _ in short_terms)
                like_params = [
                    "%"
                    + t.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    + "%"
                    for t in short_terms
                ]
                sql_like = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    "       m.created_at, -0.5 AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ({like_clauses}){sess_sql}{excl_sql} "
                    "ORDER BY m.created_at DESC, m.seq DESC "
                    "LIMIT ?;"
                )
                like_rows = conn.execute(sql_like, tuple([*like_params, *sess_params, *excl_params, limit])).fetchall()
                rows = [*fts_rows, *like_rows]
            else:
                # Short-token fallback (1-2 char terms like "uv" or "端口" cannot use trigram MATCH)
                like_clauses = " OR ".join("LOWER(f.body) LIKE ? ESCAPE '\\'" for _ in terms)
                like_params = [
                    "%"
                    + t.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    + "%"
                    for t in terms
                ]
                sql = (
                    "SELECT f.message_id, f.session_id, m.seq, m.role, m.text_preview, "
                    "       m.created_at, -1.0 AS rank "
                    "FROM ledger_fts f "
                    "JOIN ledger_messages m ON m.id = f.message_id "
                    f"WHERE ({like_clauses}){sess_sql}{excl_sql} "
                    "ORDER BY m.created_at DESC, m.seq DESC "
                    "LIMIT ?;"
                )
                params = [*like_params, *sess_params, *excl_params, limit]
                rows = conn.execute(sql, tuple(params)).fetchall()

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

    # --- Task Checkpoints ---

    def save_task_checkpoint(
        self,
        *,
        task_id: str,
        session_id: str,
        goal: str,
        confirmed_progress: Sequence[CheckpointItem] = (),
        blockers: Sequence[CheckpointItem] = (),
        next_steps: Sequence[CheckpointItem] = (),
    ) -> TaskCheckpointRecord:
        clean_task = task_id.strip()
        if not clean_task:
            raise ValueError("task_id cannot be empty")
        now = _utc_now()
        cid = f"chk_{uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM task_checkpoints WHERE task_id = ?;",
                    (clean_task,),
                ).fetchone()
                next_ver = int(row["max_ver"]) + 1 if row is not None else 1
                conn.execute(
                    "UPDATE task_checkpoints SET status = 'superseded' WHERE task_id = ? AND status = 'active';",
                    (clean_task,),
                )
                conn.execute(
                    """
                    INSERT INTO task_checkpoints(
                        id, task_id, session_id, version, goal,
                        confirmed_progress_json, blockers_json, next_steps_json,
                        status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?);
                    """,
                    (
                        cid,
                        clean_task,
                        session_id,
                        next_ver,
                        goal.strip(),
                        json.dumps([asdict(i) for i in confirmed_progress], ensure_ascii=False),
                        json.dumps([asdict(i) for i in blockers], ensure_ascii=False),
                        json.dumps([asdict(i) for i in next_steps], ensure_ascii=False),
                        now,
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
            confirmed_progress=tuple(confirmed_progress),
            blockers=tuple(blockers),
            next_steps=tuple(next_steps),
            status="active",
            created_at=now,
        )

    def task_used_by_other_session(self, task_id: str, *, session_id: str) -> bool:
        """Return True if task_id already has checkpoints or file bindings in a different session."""
        clean = task_id.strip()
        if not clean:
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM task_checkpoints WHERE task_id = ? AND session_id != ?
                UNION ALL
                SELECT 1 FROM file_bindings WHERE task_id = ? AND session_id != ?
                LIMIT 1;
                """,
                (clean, session_id, clean, session_id),
            ).fetchone()
            return row is not None

    def get_latest_checkpoint(
        self, task_id: str, *, filter_revoked: bool = True
    ) -> TaskCheckpointRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM task_checkpoints
                WHERE task_id = ? AND status = 'active'
                ORDER BY version DESC
                LIMIT 1;
                """,
                (task_id.strip(),),
            ).fetchone()
            if row is None:
                return None
            revoked_artifacts = self.revoked_artifact_ids() if filter_revoked else set()

        def _parse_items(raw_json: str) -> tuple[CheckpointItem, ...]:
            raw_list = json.loads(raw_json)
            items: list[CheckpointItem] = []
            for entry in raw_list:
                item = CheckpointItem(
                    text=str(entry.get("text", "")),
                    evidence_msg_id=str(entry.get("evidence_msg_id", "")),
                    artifact_id=str(entry.get("artifact_id", "")),
                )
                # Invalidate items supported ONLY by a revoked artifact (no independent message evidence)
                if (
                    filter_revoked
                    and item.artifact_id
                    and item.artifact_id in revoked_artifacts
                    and not item.evidence_msg_id
                ):
                    continue
                items.append(item)
            return tuple(items)

        return TaskCheckpointRecord(
            id=str(row["id"]),
            task_id=str(row["task_id"]),
            session_id=str(row["session_id"]),
            version=int(row["version"]),
            goal=str(row["goal"]),
            confirmed_progress=_parse_items(str(row["confirmed_progress_json"])),
            blockers=_parse_items(str(row["blockers_json"])),
            next_steps=_parse_items(str(row["next_steps_json"])),
            status="active",
            created_at=str(row["created_at"]),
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

    # --- File Bindings & Active Revocation ---

    def bind_file(
        self,
        *,
        artifact_id: str,
        session_id: str,
        filename: str,
        sha256: str,
        object_key: str,
        size_bytes: int,
        task_id: str = "",
        mime: str = "text/plain",
    ) -> FileBindingRecord:
        bid = f"fb_{uuid4().hex[:12]}"
        now = _utc_now()
        clean_name = Path(filename).name
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT COALESCE(MAX(version), 0) AS max_ver
                    FROM file_bindings
                    WHERE session_id = ? AND filename = ?;
                    """,
                    (session_id, clean_name),
                ).fetchone()
                next_ver = int(row["max_ver"]) + 1 if row is not None else 1
                conn.execute(
                    """
                    INSERT INTO file_bindings(
                        id, artifact_id, session_id, task_id, filename, version,
                        mime, size_bytes, sha256, object_key, status, created_at, revoked_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, '');
                    """,
                    (
                        bid,
                        artifact_id,
                        session_id,
                        task_id,
                        clean_name,
                        next_ver,
                        mime,
                        size_bytes,
                        sha256,
                        object_key,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return FileBindingRecord(
            id=bid,
            artifact_id=artifact_id,
            session_id=session_id,
            task_id=task_id,
            filename=clean_name,
            version=next_ver,
            mime=mime,
            size_bytes=size_bytes,
            sha256=sha256,
            object_key=object_key,
            status="active",
            created_at=now,
        )

    def revoke_files(
        self,
        ref: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
    ) -> list[FileBindingRecord]:
        """Revoke all matching active file bindings in scope and redact their ledger/FTS entries."""
        clean = ref.strip()
        now = _utc_now()
        clean_sess = (session_id or "").strip()
        clean_task = (task_id or "").strip()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rows: list[sqlite3.Row] = []
                # 1. Exact binding_id match (scoped if session/task provided)
                if clean_sess or clean_task:
                    scope_clauses: list[str] = []
                    scope_params: list[Any] = []
                    if clean_sess:
                        scope_clauses.append("session_id = ?")
                        scope_params.append(clean_sess)
                    if clean_task:
                        scope_clauses.append("(task_id != '' AND task_id = ?)")
                        scope_params.append(clean_task)
                    scope_sql = f" AND ({' OR '.join(scope_clauses)})"
                else:
                    scope_sql = ""
                    scope_params = []

                rows = conn.execute(
                    f"""
                    SELECT * FROM file_bindings
                    WHERE (id = ? OR artifact_id = ? OR filename = ?)
                      AND status = 'active'{scope_sql}
                    ORDER BY version DESC, created_at DESC;
                    """,
                    (clean, clean, clean, *scope_params),
                ).fetchall()
                if not rows:
                    raise KeyError(f"Active file binding not found in current scope: {ref}")

                revoked_ids = [str(r["id"]) for r in rows]
                placeholders = ",".join("?" for _ in revoked_ids)
                conn.execute(
                    f"UPDATE file_bindings SET status = 'revoked', revoked_at = ? WHERE id IN ({placeholders});",
                    (now, *revoked_ids),
                )
                revoked_records = [
                    self._row_to_file_binding(r)
                    for r in conn.execute(
                        f"SELECT * FROM file_bindings WHERE id IN ({placeholders}) ORDER BY version DESC, created_at DESC;",
                        tuple(revoked_ids),
                    ).fetchall()
                ]
                self._redact_revoked_ledger_entries(conn, revoked_records)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return revoked_records

    def revoke_file(
        self,
        ref: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
    ) -> FileBindingRecord:
        """Revoke all matching active file bindings in scope and return the latest revoked binding."""
        revoked = self.revoke_files(ref, session_id=session_id, task_id=task_id)
        return revoked[0]

    def _redact_revoked_ledger_entries(
        self, conn: sqlite3.Connection, bindings: Sequence[FileBindingRecord]
    ) -> int:
        """Delete FTS5 rows and redact tool_result ledger payloads in scope without corrupting ToolCall blocks."""
        redacted_count = 0
        for binding in bindings:
            notice = (
                f"[REDACTED: attached file '{binding.filename}' "
                f"({binding.id} / {binding.artifact_id}) was revoked]"
            )
            # Restrict redaction to the binding's session (and any sessions sharing its non-empty task_id)
            if binding.task_id:
                scoped_sessions = [
                    str(r["session_id"])
                    for r in conn.execute(
                        "SELECT DISTINCT session_id FROM file_bindings WHERE task_id = ? UNION SELECT ?;",
                        (binding.task_id, binding.session_id),
                    ).fetchall()
                ]
            else:
                scoped_sessions = [binding.session_id]
            sess_placeholders = ",".join("?" for _ in scoped_sessions)

            matching = conn.execute(
                f"""
                SELECT id, role, payload_json
                FROM ledger_messages
                WHERE session_id IN ({sess_placeholders})
                  AND role IN ('tool_result', 'assistant')
                  AND (payload_json LIKE ? OR payload_json LIKE ?);
                """,
                (*scoped_sessions, f"%{binding.id}%", f"%{binding.artifact_id}%"),
            ).fetchall()
            for row in matching:
                mid = str(row["id"])
                role = str(row["role"])
                conn.execute("DELETE FROM ledger_fts WHERE message_id = ?;", (mid,))
                parsed = json.loads(str(row["payload_json"]))
                msg_dict = parsed.get("message")
                if isinstance(msg_dict, dict):
                    content = msg_dict.get("content")
                    if role == "assistant" and isinstance(content, list):
                        # Preserve ToolCall blocks so history validation never breaks; redact text/thinking blocks only
                        new_blocks: list[Any] = []
                        replaced_any_text = False
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") in ("text", "thinking"):
                                if not replaced_any_text:
                                    new_blocks.append({"type": "text", "text": notice})
                                    replaced_any_text = True
                            else:
                                new_blocks.append(blk)
                        msg_dict["content"] = new_blocks
                    elif isinstance(content, list):
                        msg_dict["content"] = [{"type": "text", "text": notice}]
                    else:
                        msg_dict["content"] = notice
                    parsed["message"] = msg_dict
                conn.execute(
                    "UPDATE ledger_messages SET text_preview = ?, payload_json = ? WHERE id = ?;",
                    (notice, json.dumps(parsed, ensure_ascii=False), mid),
                )
                redacted_count += 1
        return redacted_count

    def get_file_binding(
        self,
        ref: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
    ) -> FileBindingRecord | None:
        clean = ref.strip()
        clean_sess = (session_id or "").strip()
        clean_task = (task_id or "").strip()

        if clean_sess or clean_task:
            scope_clauses: list[str] = []
            scope_params: list[Any] = []
            if clean_sess:
                scope_clauses.append("session_id = ?")
                scope_params.append(clean_sess)
            if clean_task:
                scope_clauses.append("(task_id != '' AND task_id = ?)")
                scope_params.append(clean_task)
            scope_sql = f" AND ({' OR '.join(scope_clauses)})"
        else:
            scope_sql = ""
            scope_params = []

        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM file_bindings
                WHERE (id = ? OR artifact_id = ? OR filename = ?){scope_sql}
                ORDER BY version DESC, created_at DESC
                LIMIT 1;
                """,
                (clean, clean, clean, *scope_params),
            ).fetchone()
            return self._row_to_file_binding(row) if row is not None else None

    def list_file_bindings(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        active_only: bool = True,
    ) -> list[FileBindingRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if active_only:
            clauses.append("status = 'active'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM file_bindings {where} ORDER BY created_at DESC, version DESC;",
                tuple(params),
            ).fetchall()
            return [self._row_to_file_binding(r) for r in rows]

    def revoked_artifact_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT artifact_id
                FROM file_bindings
                WHERE status = 'revoked'
                  AND artifact_id NOT IN (
                      SELECT artifact_id FROM file_bindings WHERE status = 'active'
                  );
                """
            ).fetchall()
            return {str(r["artifact_id"]) for r in rows}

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
