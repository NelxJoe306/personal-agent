from __future__ import annotations

import sqlite3
from collections.abc import Callable

from .models import SCHEMA_VERSION, LedgerMessageRecord


def init_sqlite_schema(
    conn: sqlite3.Connection,
    *,
    index_semantic_fn: Callable[[sqlite3.Connection, str, str, str, str], None],
) -> None:
    """Create or migrate all SQLite tables, indexes, FTS5 trigram index, and semantic backfills."""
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
            conn.execute("ALTER TABLE sessions ADD COLUMN profile_name TEXT NOT NULL DEFAULT '';")
        if "resolved_model" not in existing_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN resolved_model TEXT NOT NULL DEFAULT '';")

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

        # FTS5 trigram full-text index (supports CJK substring & error code search)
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
                rec = LedgerMessageRecord(
                    id=str(r["id"]),
                    session_id=str(r["session_id"]),
                    seq=int(r["seq"]),
                    role=str(r["role"]),
                    text_preview=str(r["text_preview"]),
                    payload_json=str(r["payload_json"]),
                    created_at=str(r["created_at"]),
                )
                body = rec.full_text()
                if body and not body.startswith("[REDACTED:"):
                    conn.execute(
                        "INSERT INTO ledger_fts(message_id, session_id, role, body) VALUES (?, ?, ?, ?);",
                        (rec.id, rec.session_id, rec.role, body),
                    )

        # Versioned cross-session task checkpoints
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

        # Session compaction records tracking covered/summarized/omitted IDs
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

        # Versioned temporary file bindings with active revocation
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

        # Dense embeddings, associative completion graph, semantic facts (topics/), jobs & receipts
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

        # Backfill dense embeddings & associative graph edges for historical messages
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
                index_semantic_fn(
                    conn,
                    str(urow["id"]),
                    str(urow["session_id"]),
                    full_text,
                    str(urow["created_at"]),
                )
            else:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO ledger_embeddings(message_id, session_id, vector_json, updated_at)
                    VALUES (?, ?, '[]', ?);
                    """,
                    (str(urow["id"]), str(urow["session_id"]), str(urow["created_at"])),
                )

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?);",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
