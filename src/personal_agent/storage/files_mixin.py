from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from .models import REVOKED_FILE_NOTICE, FileBindingRecord, ToolAuditRecord, _utc_now


class _FileAndAuditMixin:
    """File bindings, active revocation with ledger/index redaction, and tool audit logging."""

    _connect: Any
    _workspace_filter: Any
    _row_to_file_binding: Any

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
            # Only redact by shared content-addressed artifact_id when no other active binding in scope still references it
            has_other_active_artifact = (
                conn.execute(
                    f"""
                    SELECT 1 FROM file_bindings
                    WHERE session_id IN ({sess_ph})
                      AND artifact_id = ?
                      AND status = 'active'
                    LIMIT 1;
                    """,
                    (*sess_list, binding.artifact_id),
                ).fetchone()
                is not None
            )

            if has_other_active_artifact:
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
                          AND instr(result.payload_json, ?) > 0
                    )
                    SELECT message.id, message.payload_json
                    FROM ledger_messages message
                    WHERE message.session_id IN ({sess_ph})
                      AND message.role IN ('tool_result', 'assistant')
                      AND (
                          message.id IN (SELECT message_id FROM ledger_file_sources WHERE binding_id = ?)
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
                        *sess_list,
                        binding.id,
                        binding.id,
                    ),
                ).fetchall()
            else:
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
