from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pi_python import (
    ImageContent,
    Message,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
    decode_messages,
    encode_messages,
)

SCHEMA_VERSION = 3


REVOKED_FILE_NOTICE = "[REDACTED: attached file source was revoked]"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _compact_images_for_ledger(messages: Sequence[Message]) -> list[Message]:
    """Strip inline base64 ImageContent payloads before persisting to SQLite so the ledger stays lean."""
    compacted: list[Message] = []
    for msg in messages:
        if isinstance(msg, (UserMessage, ToolResultMessage)) and isinstance(msg.content, list):
            if any(isinstance(block, ImageContent) for block in msg.content):
                new_blocks: list[Any] = []
                for block in msg.content:
                    if isinstance(block, ImageContent):
                        approx_kb = max(1, round(len(block.data) * 3 / 4096))
                        new_blocks.append(
                            TextContent(
                                f"[image omitted from ledger: {block.mime_type}, ~{approx_kb} KB]"
                            )
                        )
                    else:
                        new_blocks.append(block)
                compacted.append(replace(msg, content=new_blocks))
                continue
        compacted.append(msg)
    return compacted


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
    source_binding_ids: tuple[str, ...] = ()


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
    source_binding_ids: tuple[str, ...] = ()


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


@dataclass(frozen=True, slots=True)
class ToolAuditRecord:
    id: str
    session_id: str
    tool_name: str
    args_preview: str
    decision: str
    mode: str
    created_at: str


@dataclass(frozen=True, slots=True)
class SemanticFactRecord:
    id: str
    topic: str
    fact_text: str
    workspace: str
    source_msg_id: str
    source_binding_ids: tuple[str, ...]
    status: Literal["active", "revoked", "superseded"]
    created_at: str


@dataclass(frozen=True, slots=True)
class MemoryJobRecord:
    id: str
    session_id: str
    message_ids: tuple[str, ...]
    status: Literal["pending", "done", "failed"]
    attempts: int
    error: str
    created_at: str


@dataclass(frozen=True, slots=True)
class MemoryReceiptRecord:
    job_id: str
    session_id: str
    processed_msg_ids: tuple[str, ...]
    facts_committed: int
    committed_at: str


class SQLiteSessionStore:
    """SQLite WAL authoritative ledger for sessions, FTS5 search, checkpoints, compaction, and file bindings."""

    def __init__(self, db_path: Path, *, workspace: Path | None = None) -> None:
        self.db_path = db_path
        self.workspace = str(workspace.resolve()) if workspace is not None else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _workspace_filter(self, session_column: str = "session_id") -> tuple[str, tuple[str, ...]]:
        if self.workspace is None:
            return "", ()
        return f" AND {session_column} IN (SELECT id FROM sessions WHERE cwd = ?)", (self.workspace,)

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
                    """
                    CREATE TABLE IF NOT EXISTS turn_telemetry (
                        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                        message_id TEXT NOT NULL,
                        telemetry_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (session_id, message_id)
                    );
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
                    """
                    CREATE TABLE IF NOT EXISTS ledger_file_sources (
                        message_id TEXT NOT NULL REFERENCES ledger_messages(id) ON DELETE CASCADE,
                        binding_id TEXT NOT NULL REFERENCES file_bindings(id),
                        PRIMARY KEY (message_id, binding_id)
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ledger_file_sources_binding ON ledger_file_sources(binding_id);"
                )
                checkpoint_columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_checkpoints);")}
                if "goal_sources_json" not in checkpoint_columns:
                    conn.execute("ALTER TABLE task_checkpoints ADD COLUMN goal_sources_json TEXT NOT NULL DEFAULT '[]';")

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tool_audit_log (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL DEFAULT '',
                        tool_name TEXT NOT NULL,
                        args_preview TEXT NOT NULL DEFAULT '',
                        decision TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'default',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tool_audit_created ON tool_audit_log(created_at DESC);"
                )

                # M2-B: Dense embeddings, associative completion graph, semantic facts (topics/), jobs & receipts
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ledger_embeddings (
                        message_id TEXT PRIMARY KEY REFERENCES ledger_messages(id) ON DELETE CASCADE,
                        session_id TEXT NOT NULL,
                        vector_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memory_graph_edges (
                        src_term TEXT NOT NULL,
                        dst_term TEXT NOT NULL,
                        message_id TEXT NOT NULL REFERENCES ledger_messages(id) ON DELETE CASCADE,
                        session_id TEXT NOT NULL,
                        weight REAL NOT NULL DEFAULT 1.0,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (src_term, dst_term, message_id)
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memory_graph_src ON memory_graph_edges(src_term);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS semantic_facts (
                        id TEXT PRIMARY KEY,
                        topic TEXT NOT NULL,
                        fact_text TEXT NOT NULL,
                        workspace TEXT NOT NULL DEFAULT '',
                        source_msg_id TEXT NOT NULL,
                        source_binding_ids_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_semantic_facts_ws_status ON semantic_facts(workspace, status);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memory_jobs (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        message_ids_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memory_receipts (
                        job_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        processed_msg_ids_json TEXT NOT NULL DEFAULT '[]',
                        facts_committed INTEGER NOT NULL DEFAULT 0,
                        committed_at TEXT NOT NULL
                    );
                    """
                )

                # Backfill dense embeddings & associative graph edges for pre-M2-B historical messages
                unindexed = conn.execute(
                    """
                    SELECT m.id, m.session_id, m.text_preview, m.payload_json, m.created_at
                    FROM ledger_messages m
                    LEFT JOIN ledger_embeddings e ON e.message_id = m.id
                    WHERE e.message_id IS NULL
                      AND m.text_preview NOT LIKE '[REDACTED:%';
                    """
                ).fetchall()
                for urow in unindexed:
                    full_text = LedgerMessageRecord(
                        id=str(urow["id"]),
                        session_id=str(urow["session_id"]),
                        seq=0,
                        role="",
                        text_preview=str(urow["text_preview"]),
                        payload_json=str(urow["payload_json"]),
                        created_at=str(urow["created_at"]),
                    ).full_text()
                    if full_text and not full_text.startswith("[REDACTED:"):
                        self._index_semantic_structures(
                            conn,
                            str(urow["id"]),
                            str(urow["session_id"]),
                            full_text,
                            str(urow["created_at"]),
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
        envelope = json.loads(encode_messages(filtered))
        schema_ver = envelope.get("schema_version")
        serialized_items: list[dict[str, Any]] = list(envelope["messages"])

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
                        self._index_semantic_structures(conn, mid, session_id, full_text, now)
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
        workspace_sql, workspace_params = self._workspace_filter("f.session_id")
        sess_sql += workspace_sql
        sess_params.extend(workspace_params)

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

                workspace_sql, workspace_params = self._workspace_filter()
                rows = conn.execute(
                    f"""
                    SELECT * FROM file_bindings
                    WHERE (id = ? OR artifact_id = ? OR filename = ?)
                      AND status = 'active'{scope_sql}{workspace_sql}
                    ORDER BY version DESC, created_at DESC;
                    """,
                    (clean, clean, clean, *scope_params, *workspace_params),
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

    @staticmethod
    def _redact_payload(payload: dict[str, Any]) -> None:
        message = payload["message"]
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, list):
            calls = [
                {**block, "arguments": {}}
                for block in content
                if isinstance(block, dict) and block.get("type") == "tool_call"
            ]
            message["content"] = [{"type": "text", "text": REVOKED_FILE_NOTICE}, *calls]
        else:
            message["content"] = [{"type": "text", "text": REVOKED_FILE_NOTICE}]

    def _redact_revoked_ledger_entries(
        self, conn: sqlite3.Connection, bindings: Sequence[FileBindingRecord]
    ) -> None:
        for binding in bindings:
            # Scope redaction to candidate sessions via indexed lookups instead of full-table scanning.
            scoped_sessions: set[str] = {binding.session_id}
            if binding.task_id:
                for r in conn.execute(
                    "SELECT DISTINCT session_id FROM file_bindings WHERE task_id = ? "
                    "UNION SELECT DISTINCT session_id FROM task_checkpoints WHERE task_id = ?;",
                    (binding.task_id, binding.task_id),
                ).fetchall():
                    scoped_sessions.add(str(r["session_id"]))
            for r in conn.execute(
                """
                SELECT DISTINCT m.session_id
                FROM ledger_file_sources s
                JOIN ledger_messages m ON m.id = s.message_id
                WHERE s.binding_id = ?;
                """,
                (binding.id,),
            ).fetchall():
                scoped_sessions.add(str(r["session_id"]))

            sess_list = sorted(scoped_sessions)
            sess_ph = ",".join("?" for _ in sess_list)

            # Match provenance-tracked messages, direct binding_id/artifact_id hits in scope,
            # and legacy same-turn assistant/tool_result messages (bounded by next user turn so unrelated later turns stay intact).
            rows = conn.execute(
                f"""
                WITH legacy_reads AS (
                    SELECT result.session_id, result.seq,
                           (SELECT MIN(next_msg.seq) FROM ledger_messages next_msg
                            WHERE next_msg.session_id = result.session_id
                              AND next_msg.seq > result.seq
                              AND next_msg.role = 'user') AS next_turn
                    FROM ledger_messages result
                    WHERE result.session_id IN ({sess_ph})
                      AND result.role = 'tool_result'
                      AND (instr(result.payload_json, ?) > 0 OR instr(result.payload_json, ?) > 0)
                )
                SELECT message.id, message.payload_json
                FROM ledger_messages message
                WHERE message.session_id IN ({sess_ph})
                  AND message.role IN ('tool_result', 'assistant')
                  AND (
                      message.id IN (SELECT message_id FROM ledger_file_sources WHERE binding_id = ?)
                      OR instr(message.payload_json, ?) > 0
                      OR instr(message.payload_json, ?) > 0
                      OR EXISTS (
                          SELECT 1 FROM legacy_reads
                          WHERE legacy_reads.session_id = message.session_id
                            AND message.seq >= legacy_reads.seq
                            AND (legacy_reads.next_turn IS NULL OR message.seq < legacy_reads.next_turn)
                      )
                  );
                """,
                (
                    *sess_list,
                    binding.id,
                    binding.artifact_id,
                    *sess_list,
                    binding.id,
                    binding.id,
                    binding.artifact_id,
                ),
            ).fetchall()
            for row in rows:
                payload = json.loads(str(row["payload_json"]))
                if "message" not in payload:
                    continue
                self._redact_payload(payload)
                conn.execute("DELETE FROM ledger_fts WHERE message_id = ?;", (row["id"],))
                conn.execute("DELETE FROM ledger_embeddings WHERE message_id = ?;", (row["id"],))
                conn.execute("DELETE FROM memory_graph_edges WHERE message_id = ?;", (row["id"],))
                conn.execute(
                    "UPDATE ledger_messages SET text_preview = ?, payload_json = ? WHERE id = ?;",
                    (REVOKED_FILE_NOTICE, json.dumps(payload, ensure_ascii=False), row["id"]),
                )
            # Invalidate any semantic facts derived from this revoked binding
            fact_rows = conn.execute(
                "SELECT id, source_binding_ids_json FROM semantic_facts WHERE status = 'active' AND instr(source_binding_ids_json, ?) > 0;",
                (binding.id,),
            ).fetchall()
            for fr in fact_rows:
                b_ids = json.loads(str(fr["source_binding_ids_json"]))
                if binding.id in b_ids:
                    conn.execute(
                        "UPDATE semantic_facts SET status = 'revoked', updated_at = ? WHERE id = ?;",
                        (_utc_now(), fr["id"]),
                    )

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

        workspace_sql, workspace_params = self._workspace_filter()
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM file_bindings
                WHERE (id = ? OR artifact_id = ? OR filename = ?){scope_sql}{workspace_sql}
                ORDER BY version DESC, created_at DESC
                LIMIT 1;
                """,
                (clean, clean, clean, *scope_params, *workspace_params),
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
        where = f"WHERE {' AND '.join(clauses)}" if clauses else "WHERE 1"
        scope, workspace_params = self._workspace_filter()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM file_bindings {where}{scope} ORDER BY created_at DESC, version DESC;",
                (*params, *workspace_params),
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

    def record_tool_audit(
        self,
        *,
        session_id: str,
        tool_name: str,
        args_preview: str,
        decision: str,
        mode: str = "default",
    ) -> ToolAuditRecord:
        aid = f"aud_{uuid4().hex[:12]}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO tool_audit_log(id, session_id, tool_name, args_preview, decision, mode, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (aid, session_id, tool_name, args_preview[:240], decision, mode, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return ToolAuditRecord(
            id=aid,
            session_id=session_id,
            tool_name=tool_name,
            args_preview=args_preview[:240],
            decision=decision,
            mode=mode,
            created_at=now,
        )

    def list_tool_audit(self, *, limit: int = 25) -> list[ToolAuditRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, tool_name, args_preview, decision, mode, created_at
                FROM tool_audit_log
                ORDER BY created_at DESC, id DESC
                LIMIT ?;
                """,
                (max(1, min(limit, 200)),),
            ).fetchall()
            return [
                ToolAuditRecord(
                    id=str(r["id"]),
                    session_id=str(r["session_id"]),
                    tool_name=str(r["tool_name"]),
                    args_preview=str(r["args_preview"]),
                    decision=str(r["decision"]),
                    mode=str(r["mode"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    # --- M2-B Dense Vectors, Associative Completion Graph, Semantic Facts & Jobs ---

    @staticmethod
    def _index_semantic_structures(
        conn: sqlite3.Connection, message_id: str, session_id: str, full_text: str, now: str
    ) -> None:
        from ..harness.semantic import embed_text, extract_salient_terms

        vec = embed_text(full_text)
        if any(v != 0.0 for v in vec):
            conn.execute(
                """
                INSERT OR REPLACE INTO ledger_embeddings(message_id, session_id, vector_json, updated_at)
                VALUES (?, ?, ?, ?);
                """,
                (message_id, session_id, json.dumps(vec), now),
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
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT e.message_id, e.session_id, e.vector_json, m.seq, m.role, m.text_preview, m.created_at
                FROM ledger_embeddings e
                JOIN ledger_messages m ON m.id = e.message_id
                WHERE 1=1{ws_sql}
                ORDER BY m.created_at DESC;
                """,
                ws_params,
            ).fetchall()

        scored: list[FtsHit] = []
        for r in rows:
            mid = str(r["message_id"])
            if mid in excluded:
                continue
            preview = str(r["text_preview"])
            if preview.startswith("[REDACTED:"):
                continue
            vec = json.loads(str(r["vector_json"]))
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
                # Idempotency: if receipt already exists, ensure job is marked done and return without duplicate writes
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
                    # Deduplicate identical active fact in same workspace+topic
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
