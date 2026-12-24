from __future__ import annotations

import sqlite3

from .models import SCHEMA_VERSION, LedgerMessageRecord


def init_sqlite_schema(conn: sqlite3.Connection) -> None:
    """Create or migrate all SQLite tables, indexes, and FTS5 trigram index."""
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

        # Semantic facts (topics/), jobs & receipts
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

        # Unified token usage ledger across Router, Workers, and Briefings
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_ledger (
                id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                ref_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                thinking_level TEXT NOT NULL DEFAULT '',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                requests INTEGER NOT NULL DEFAULT 1,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'done',
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_ledger_created ON usage_ledger(created_at DESC);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_ledger_role_created ON usage_ledger(role, created_at DESC);"
        )

        # v4 migration: drop legacy hash pseudo-vector and co-occurrence graph index tables
        # (all authoritative messages remain untouched in ledger_messages + ledger_fts).
        if prev_version < 4:
            conn.execute("DROP TABLE IF EXISTS ledger_embeddings;")
            conn.execute("DROP TABLE IF EXISTS memory_graph_edges;")

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?);",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
