from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from pi_python import Message, SystemMessage, TextContent, decode_messages, encode_messages

SCHEMA_VERSION = 1


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _extract_preview(message: Any, *, max_chars: int = 160) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        text = content
    elif isinstance(content, Sequence):
        parts: list[str] = []
        for block in content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            elif hasattr(block, "text") and isinstance(block.text, str):
                parts.append(block.text)
            elif hasattr(block, "name") and isinstance(block.name, str):
                parts.append(f"[tool:{block.name}]")
        text = " ".join(p.strip() for p in parts if p and p.strip())
    else:
        text = str(content or "")
    compact = " ".join(text.split())
    if len(compact) > max_chars:
        return compact[: max_chars - 1] + "…"
    return compact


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


class SQLiteSessionStore:
    """SQLite WAL authoritative ledger for sessions and immutable messages."""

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

                # Auto-populate title from first user message if still untitled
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
            return [
                LedgerMessageRecord(
                    id=str(r["id"]),
                    session_id=str(r["session_id"]),
                    seq=int(r["seq"]),
                    role=str(r["role"]),
                    text_preview=str(r["text_preview"]),
                    payload_json=str(r["payload_json"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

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
