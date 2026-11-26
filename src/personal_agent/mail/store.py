from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..storage.blobs import LocalBlobStore
from .models import (
    EmailDigestRecord,
    MailAttachmentRecord,
    MailMessageRecord,
    MailThreadRecord,
    RawInboundMessage,
)
from .sanitizer import is_reply_or_forward_subject, normalize_subject, parse_raw_email

logger = logging.getLogger(__name__)

MAIL_SCHEMA_VERSION = 1
MAX_FTS_BODY_CHARS = 65_536
MAX_STORED_BODY_BYTES = 2 * 1024 * 1024

_FTS_SPECIAL_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


def _fmt_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class MailStore:
    """Three-layer local mail store: LocalBlobStore (raw MIME + attachments) + SQLite WAL/FTS5 + semantic digests."""

    def __init__(self, db_path: Path, *, blobs: LocalBlobStore) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.blobs = blobs
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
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
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mail_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_threads (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    subject_norm TEXT NOT NULL DEFAULT '',
                    participants_json TEXT NOT NULL DEFAULT '[]',
                    last_at TEXT NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mail_threads_account_last
                    ON mail_threads(account_id, last_at DESC);
                CREATE INDEX IF NOT EXISTS idx_mail_threads_subject
                    ON mail_threads(account_id, subject_norm);

                CREATE TABLE IF NOT EXISTS mail_messages (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    provider_msg_id TEXT NOT NULL,
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    in_reply_to TEXT NOT NULL DEFAULT '',
                    references_json TEXT NOT NULL DEFAULT '[]',
                    thread_id TEXT NOT NULL REFERENCES mail_threads(id) ON DELETE CASCADE,
                    provider_thread_id TEXT NOT NULL DEFAULT '',
                    from_addr TEXT NOT NULL DEFAULT '',
                    reply_to_addrs_json TEXT NOT NULL DEFAULT '[]',
                    to_addrs_json TEXT NOT NULL DEFAULT '[]',
                    cc_addrs_json TEXT NOT NULL DEFAULT '[]',
                    subject TEXT NOT NULL DEFAULT '',
                    received_at TEXT NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    has_attachments INTEGER NOT NULL DEFAULT 0,
                    body_text_ref TEXT NOT NULL DEFAULT '',
                    raw_ref TEXT NOT NULL DEFAULT '',
                    raw_artifact_id TEXT NOT NULL DEFAULT '',
                    snippet TEXT NOT NULL DEFAULT '',
                    is_outbound INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(account_id, provider_msg_id)
                );
                CREATE INDEX IF NOT EXISTS idx_mail_messages_account_received
                    ON mail_messages(account_id, received_at DESC);
                CREATE INDEX IF NOT EXISTS idx_mail_messages_thread
                    ON mail_messages(thread_id, received_at ASC);
                CREATE INDEX IF NOT EXISTS idx_mail_messages_rfc_id
                    ON mail_messages(account_id, rfc_message_id);
                CREATE INDEX IF NOT EXISTS idx_mail_messages_provider_thread
                    ON mail_messages(account_id, provider_thread_id);

                CREATE TABLE IF NOT EXISTS mail_attachments (
                    id TEXT PRIMARY KEY,
                    message_id TEXT NOT NULL REFERENCES mail_messages(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    mime TEXT NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    object_key TEXT NOT NULL DEFAULT '',
                    artifact_id TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_mail_attachments_msg
                    ON mail_attachments(message_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS mail_messages_fts USING fts5(
                    message_id UNINDEXED,
                    account_id UNINDEXED,
                    thread_id UNINDEXED,
                    from_addr,
                    subject,
                    body_text
                );

                CREATE TABLE IF NOT EXISTS email_digest (
                    message_id TEXT PRIMARY KEY REFERENCES mail_messages(id) ON DELETE CASCADE,
                    one_line_summary TEXT NOT NULL,
                    intent TEXT NOT NULL DEFAULT '',
                    entities_json TEXT NOT NULL DEFAULT '[]',
                    importance TEXT NOT NULL DEFAULT 'normal',
                    needs_action INTEGER NOT NULL DEFAULT 0,
                    model_version TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_email_digest_action
                    ON email_digest(needs_action, importance, updated_at DESC);

                CREATE TABLE IF NOT EXISTS mail_sync_cursors (
                    account_id TEXT NOT NULL,
                    folder TEXT NOT NULL DEFAULT 'INBOX',
                    uid_validity INTEGER NOT NULL DEFAULT 0,
                    last_seen_uid INTEGER NOT NULL DEFAULT 0,
                    history_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, folder)
                );
                """
            )
            row = conn.execute("SELECT value FROM mail_meta WHERE key = 'schema_version';").fetchone()
            cur_ver = int(row["value"]) if row is not None and str(row["value"]).isdigit() else 0
            msg_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(mail_messages);").fetchall()}
            if "reply_to_addrs_json" not in msg_cols:
                conn.execute("ALTER TABLE mail_messages ADD COLUMN reply_to_addrs_json TEXT NOT NULL DEFAULT '[]';")
            if cur_ver < MAIL_SCHEMA_VERSION:
                conn.execute(
                    "INSERT OR REPLACE INTO mail_meta(key, value) VALUES ('schema_version', ?);",
                    (str(MAIL_SCHEMA_VERSION),),
                )

    def schema_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM mail_meta WHERE key = 'schema_version';").fetchone()
            return int(row["value"]) if row is not None and str(row["value"]).isdigit() else 0

    # --- Sync Cursors ---

    def get_sync_cursor(self, account_id: str, folder: str = "INBOX") -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mail_sync_cursors WHERE account_id = ? AND folder = ?;",
                (account_id.strip(), folder.strip() or "INBOX"),
            ).fetchone()
            if row is None:
                return {
                    "exists": False,
                    "account_id": account_id.strip(),
                    "folder": folder.strip() or "INBOX",
                    "uid_validity": 0,
                    "last_seen_uid": 0,
                    "history_id": "",
                    "updated_at": "",
                }
            return {
                "exists": True,
                "account_id": str(row["account_id"]),
                "folder": str(row["folder"]),
                "uid_validity": int(row["uid_validity"]),
                "last_seen_uid": int(row["last_seen_uid"]),
                "history_id": str(row["history_id"]),
                "updated_at": str(row["updated_at"]),
            }

    def set_sync_cursor(
        self,
        account_id: str,
        *,
        folder: str = "INBOX",
        uid_validity: int = 0,
        last_seen_uid: int = 0,
        history_id: str = "",
        now: datetime | None = None,
    ) -> None:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO mail_sync_cursors(account_id, folder, uid_validity, last_seen_uid, history_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, folder) DO UPDATE SET
                        uid_validity = excluded.uid_validity,
                        last_seen_uid = excluded.last_seen_uid,
                        history_id = excluded.history_id,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        account_id.strip(),
                        folder.strip() or "INBOX",
                        max(0, int(uid_validity)),
                        max(0, int(last_seen_uid)),
                        history_id.strip(),
                        now_iso,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Three-Layer Ingestion & Thread Merging ---

    def _load_attachments(self, conn: sqlite3.Connection, message_id: str) -> tuple[MailAttachmentRecord, ...]:
        rows = conn.execute(
            "SELECT * FROM mail_attachments WHERE message_id = ? ORDER BY id ASC;",
            (message_id,),
        ).fetchall()
        return tuple(
            MailAttachmentRecord(
                id=str(r["id"]),
                message_id=str(r["message_id"]),
                filename=str(r["filename"]),
                mime=str(r["mime"]),
                size=int(r["size"]),
                object_key=str(r["object_key"]),
                artifact_id=str(r["artifact_id"]),
                sha256=str(r["sha256"]),
            )
            for r in rows
        )

    def _row_to_message(self, conn: sqlite3.Connection, row: sqlite3.Row) -> MailMessageRecord:
        mid = str(row["id"])
        return MailMessageRecord(
            id=mid,
            account_id=str(row["account_id"]),
            provider_msg_id=str(row["provider_msg_id"]),
            rfc_message_id=str(row["rfc_message_id"]),
            in_reply_to=str(row["in_reply_to"]),
            references=tuple(json.loads(str(row["references_json"]) or "[]")),
            thread_id=str(row["thread_id"]),
            provider_thread_id=str(row["provider_thread_id"]),
            from_addr=str(row["from_addr"]),
            reply_to_addrs=tuple(
                json.loads(str(row["reply_to_addrs_json"]) or "[]")
                if "reply_to_addrs_json" in row.keys()
                else []
            ),
            to_addrs=tuple(json.loads(str(row["to_addrs_json"]) or "[]")),
            cc_addrs=tuple(json.loads(str(row["cc_addrs_json"]) or "[]")),
            subject=str(row["subject"]),
            received_at=str(row["received_at"]),
            size=int(row["size"]),
            has_attachments=bool(row["has_attachments"]),
            body_text_ref=str(row["body_text_ref"]),
            raw_ref=str(row["raw_ref"]),
            raw_artifact_id=str(row["raw_artifact_id"]),
            snippet=str(row["snippet"]),
            is_outbound=bool(row["is_outbound"]),
            attachments=self._load_attachments(conn, mid),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_thread(row: sqlite3.Row) -> MailThreadRecord:
        return MailThreadRecord(
            id=str(row["id"]),
            account_id=str(row["account_id"]),
            subject_norm=str(row["subject_norm"]),
            participants=tuple(json.loads(str(row["participants_json"]) or "[]")),
            last_at=str(row["last_at"]),
            message_count=int(row["message_count"]),
            status="archived" if str(row["status"]) == "archived" else "open",
        )

    @staticmethod
    def _row_to_digest(row: sqlite3.Row) -> EmailDigestRecord:
        return EmailDigestRecord(
            message_id=str(row["message_id"]),
            one_line_summary=str(row["one_line_summary"]),
            intent=str(row["intent"]),
            entities=tuple(json.loads(str(row["entities_json"]) or "[]")),
            importance=str(row["importance"]),  # type: ignore[arg-type]
            needs_action=bool(row["needs_action"]),
            model_version=str(row["model_version"]),
            updated_at=str(row["updated_at"]),
        )

    def _resolve_or_create_thread(
        self,
        conn: sqlite3.Connection,
        *,
        account_id: str,
        provider_thread_id: str,
        in_reply_to: str,
        references: tuple[str, ...],
        raw_subject: str,
        subject_norm: str,
        from_addr: str,
        participants: list[str],
        received_at: str,
        now_iso: str,
    ) -> str:
        # Priority 1: provider_thread_id (e.g. Gmail threadId)
        if provider_thread_id:
            row = conn.execute(
                """
                SELECT thread_id FROM mail_messages
                WHERE account_id = ? AND provider_thread_id = ?
                LIMIT 1;
                """,
                (account_id, provider_thread_id),
            ).fetchone()
            if row is not None:
                return str(row["thread_id"])

        # Priority 2: RFC-5322 In-Reply-To / References chain
        ref_candidates: list[str] = []
        if in_reply_to:
            ref_candidates.append(in_reply_to)
        for ref in reversed(references):
            if ref and ref not in ref_candidates:
                ref_candidates.append(ref)
        for ref_id in ref_candidates:
            row = conn.execute(
                """
                SELECT thread_id FROM mail_messages
                WHERE account_id = ? AND rfc_message_id = ?
                LIMIT 1;
                """,
                (account_id, ref_id),
            ).fetchone()
            if row is not None:
                return str(row["thread_id"])

        # Priority 3: Subject fallback ONLY for reply/forward-prefixed subjects where sender already participated
        # in the thread (prevents unrelated same-subject emails sent to our own mailbox from colliding).
        sender_lower = from_addr.strip().lower()
        if subject_norm and is_reply_or_forward_subject(raw_subject) and sender_lower:
            rows = conn.execute(
                """
                SELECT id, participants_json FROM mail_threads
                WHERE account_id = ? AND subject_norm = ?
                ORDER BY last_at DESC
                LIMIT 10;
                """,
                (account_id, subject_norm),
            ).fetchall()
            for r in rows:
                existing_p = {str(x).lower() for x in json.loads(str(r["participants_json"]) or "[]")}
                if sender_lower in existing_p:
                    return str(r["id"])

        # Otherwise create a new thread
        tid = f"thr_{uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO mail_threads(
                id, account_id, subject_norm, participants_json,
                last_at, message_count, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 0, 'open', ?, ?);
            """,
            (
                tid,
                account_id,
                subject_norm,
                json.dumps(participants, ensure_ascii=False),
                received_at,
                now_iso,
                now_iso,
            ),
        )
        return tid

    def ingest_raw_email(
        self,
        raw: RawInboundMessage,
        *,
        is_outbound: bool = False,
        now: datetime | None = None,
    ) -> tuple[MailMessageRecord, bool]:
        """Idempotently store raw MIME & attachments in BlobStore, metadata + clean FTS5 in SQLite."""
        now_iso = _fmt_ts(_now_utc(now))
        parsed = parse_raw_email(raw.raw_eml, fallback_received_at=raw.received_at or now_iso)
        account_id = raw.account_id.strip()
        provider_msg_id = raw.provider_msg_id.strip()

        # Fast idempotency check before writing blobs
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM mail_messages WHERE account_id = ? AND provider_msg_id = ?;",
                (account_id, provider_msg_id),
            ).fetchone()
            if existing is None and parsed.rfc_message_id:
                existing = conn.execute(
                    "SELECT * FROM mail_messages WHERE account_id = ? AND rfc_message_id = ?;",
                    (account_id, parsed.rfc_message_id),
                ).fetchone()
            if existing is not None:
                return self._row_to_message(conn, existing), False

        # Layer 1 (Raw Evidence Plane): persist raw .eml, sanitized plain text, and detached attachments in BlobStore.
        # Guard against oversized raw .eml or body exceeding LocalBlobStore.max_bytes so a single large email
        # can NEVER poison-pill the IMAP sync cursor.
        try:
            raw_blob = self.blobs.put_bytes(
                raw.raw_eml,
                namespace=f"mail/{account_id}/raw",
                suffix=".eml",
            )
            raw_ref, raw_artifact_id = raw_blob.object_key, raw_blob.artifact_id
        except ValueError:
            logger.warning(
                "Skipping raw .eml blob for %s/%s (%d bytes exceeds BlobStore max_bytes=%d); metadata & body preserved.",
                account_id,
                provider_msg_id,
                len(raw.raw_eml),
                self.blobs.max_bytes,
            )
            raw_ref, raw_artifact_id = "", ""

        body_cap = min(self.blobs.max_bytes, MAX_STORED_BODY_BYTES)
        body_bytes = parsed.body_text.encode("utf-8")
        if len(body_bytes) > body_cap:
            body_bytes = body_bytes[:body_cap].decode("utf-8", errors="ignore").encode("utf-8")
        body_blob = self.blobs.put_bytes(
            body_bytes,
            namespace=f"mail/{account_id}/body",
            suffix=".txt",
        )
        fts_body_text = parsed.body_text[:MAX_FTS_BODY_CHARS]
        stored_attachments: list[tuple[str, str, int, str, str, str]] = []
        for att in parsed.attachments:
            suffix = Path(att.filename).suffix[:16] if "." in att.filename else ".bin"
            try:
                att_blob = self.blobs.put_bytes(
                    att.data,
                    namespace=f"mail/{account_id}/attachments",
                    suffix=suffix,
                )
                obj_key, art_id = att_blob.object_key, att_blob.artifact_id
            except ValueError:
                # Oversized attachment: record metadata + sha256 without crashing ingestion
                obj_key, art_id = "", ""
            stored_attachments.append((att.filename, att.mime, len(att.data), obj_key, art_id, att.sha256))

        # Layer 2 (Structural Plane): atomic SQLite WAL transaction + FTS5 over sanitized plain text ONLY
        participants: list[str] = []
        seen_p: set[str] = set()
        for addr in [parsed.from_addr, *parsed.to_addrs, *parsed.cc_addrs]:
            clean_a = addr.strip()
            if clean_a and clean_a.lower() not in seen_p:
                seen_p.add(clean_a.lower())
                participants.append(clean_a)

        subject_norm = normalize_subject(parsed.subject)
        mid = f"msg_{uuid4().hex[:12]}"

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT * FROM mail_messages WHERE account_id = ? AND provider_msg_id = ?;",
                    (account_id, provider_msg_id),
                ).fetchone()
                if existing is None and parsed.rfc_message_id:
                    existing = conn.execute(
                        "SELECT * FROM mail_messages WHERE account_id = ? AND rfc_message_id = ?;",
                        (account_id, parsed.rfc_message_id),
                    ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT;")
                    return self._row_to_message(conn, existing), False

                thread_id = self._resolve_or_create_thread(
                    conn,
                    account_id=account_id,
                    provider_thread_id=raw.provider_thread_id.strip(),
                    in_reply_to=parsed.in_reply_to,
                    references=parsed.references,
                    raw_subject=parsed.subject,
                    subject_norm=subject_norm,
                    from_addr=parsed.from_addr,
                    participants=participants,
                    received_at=parsed.received_at,
                    now_iso=now_iso,
                )

                conn.execute(
                    """
                    INSERT INTO mail_messages(
                        id, account_id, provider_msg_id, rfc_message_id, in_reply_to, references_json,
                        thread_id, provider_thread_id, from_addr, reply_to_addrs_json, to_addrs_json, cc_addrs_json,
                        subject, received_at, size, has_attachments, body_text_ref, raw_ref,
                        raw_artifact_id, snippet, is_outbound, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        mid,
                        account_id,
                        provider_msg_id,
                        parsed.rfc_message_id,
                        parsed.in_reply_to,
                        json.dumps(list(parsed.references), ensure_ascii=False),
                        thread_id,
                        raw.provider_thread_id.strip(),
                        parsed.from_addr,
                        json.dumps(list(parsed.reply_to_addrs), ensure_ascii=False),
                        json.dumps(list(parsed.to_addrs), ensure_ascii=False),
                        json.dumps(list(parsed.cc_addrs), ensure_ascii=False),
                        parsed.subject,
                        parsed.received_at,
                        len(raw.raw_eml),
                        1 if stored_attachments else 0,
                        body_blob.object_key,
                        raw_ref,
                        raw_artifact_id,
                        parsed.snippet,
                        1 if is_outbound else 0,
                        now_iso,
                    ),
                )

                for filename, mime, size, obj_key, art_id, sha in stored_attachments:
                    conn.execute(
                        """
                        INSERT INTO mail_attachments(id, message_id, filename, mime, size, object_key, artifact_id, sha256)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (f"att_{uuid4().hex[:12]}", mid, filename, mime, size, obj_key, art_id, sha),
                    )

                # FTS5 strictly indexes bounded SANITIZED plain text, NEVER raw HTML or unbounded multi-MB bodies
                conn.execute(
                    """
                    INSERT INTO mail_messages_fts(message_id, account_id, thread_id, from_addr, subject, body_text)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (mid, account_id, thread_id, parsed.from_addr, parsed.subject, fts_body_text),
                )

                # Update thread participants, last_at, message_count
                t_row = conn.execute(
                    "SELECT participants_json, last_at, message_count FROM mail_threads WHERE id = ?;",
                    (thread_id,),
                ).fetchone()
                assert t_row is not None
                merged_p = list(json.loads(str(t_row["participants_json"]) or "[]"))
                merged_lower = {p.lower() for p in merged_p}
                for p in participants:
                    if p.lower() not in merged_lower:
                        merged_lower.add(p.lower())
                        merged_p.append(p)
                new_last_at = max(str(t_row["last_at"]), parsed.received_at)
                conn.execute(
                    """
                    UPDATE mail_threads
                    SET participants_json = ?, last_at = ?, message_count = message_count + 1, updated_at = ?
                    WHERE id = ?;
                    """,
                    (json.dumps(merged_p, ensure_ascii=False), new_last_at, now_iso, thread_id),
                )

                inserted = conn.execute("SELECT * FROM mail_messages WHERE id = ?;", (mid,)).fetchone()
                conn.execute("COMMIT;")
                assert inserted is not None
                return self._row_to_message(conn, inserted), True
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    # --- Queries (L0 Read-Only) ---

    def get_message(self, message_id: str) -> MailMessageRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM mail_messages WHERE id = ?;", (message_id.strip(),)).fetchone()
            return self._row_to_message(conn, row) if row is not None else None

    def get_message_body(self, message_id: str, *, max_chars: int = 8000) -> str:
        msg = self.get_message(message_id)
        if msg is None or not msg.body_text_ref:
            return ""
        return self.blobs.get_text(msg.body_text_ref, max_chars=max_chars)

    def search_messages(
        self,
        query: str,
        *,
        account_id: str = "",
        limit: int = 20,
    ) -> list[MailMessageRecord]:
        clean_q = query.strip()
        capped = max(1, min(limit, 100))
        with self._connect() as conn:
            if not clean_q:
                if account_id.strip():
                    rows = conn.execute(
                        "SELECT * FROM mail_messages WHERE account_id = ? ORDER BY received_at DESC LIMIT ?;",
                        (account_id.strip(), capped),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM mail_messages ORDER BY received_at DESC LIMIT ?;",
                        (capped,),
                    ).fetchall()
                return [self._row_to_message(conn, r) for r in rows]

            tokens = [tok for tok in _FTS_SPECIAL_RE.split(clean_q) if tok]
            fts_query = " AND ".join(f'"{tok}"' for tok in tokens) if tokens else ""
            rows: list[sqlite3.Row] = []
            if fts_query:
                try:
                    if account_id.strip():
                        rows = conn.execute(
                            """
                            SELECT m.* FROM mail_messages_fts f
                            JOIN mail_messages m ON m.id = f.message_id
                            WHERE mail_messages_fts MATCH ? AND m.account_id = ?
                            ORDER BY bm25(mail_messages_fts), m.received_at DESC
                            LIMIT ?;
                            """,
                            (fts_query, account_id.strip(), capped),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT m.* FROM mail_messages_fts f
                            JOIN mail_messages m ON m.id = f.message_id
                            WHERE mail_messages_fts MATCH ?
                            ORDER BY bm25(mail_messages_fts), m.received_at DESC
                            LIMIT ?;
                            """,
                            (fts_query, capped),
                        ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                # Substring fallback (helpful for CJK substrings or exact email addresses)
                like_pat = f"%{clean_q}%"
                if account_id.strip():
                    rows = conn.execute(
                        """
                        SELECT m.* FROM mail_messages m
                        JOIN mail_messages_fts f ON f.message_id = m.id
                        WHERE m.account_id = ?
                          AND (m.subject LIKE ? OR m.from_addr LIKE ? OR f.body_text LIKE ?)
                        ORDER BY m.received_at DESC
                        LIMIT ?;
                        """,
                        (account_id.strip(), like_pat, like_pat, like_pat, capped),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT m.* FROM mail_messages m
                        JOIN mail_messages_fts f ON f.message_id = m.id
                        WHERE m.subject LIKE ? OR m.from_addr LIKE ? OR f.body_text LIKE ?
                        ORDER BY m.received_at DESC
                        LIMIT ?;
                        """,
                        (like_pat, like_pat, like_pat, capped),
                    ).fetchall()
            return [self._row_to_message(conn, r) for r in rows]

    def list_threads(
        self,
        *,
        account_id: str = "",
        status: str = "",
        limit: int = 20,
    ) -> list[MailThreadRecord]:
        capped = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if account_id.strip():
            clauses.append("account_id = ?")
            params.append(account_id.strip())
        if status.strip():
            clauses.append("status = ?")
            params.append(status.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(capped)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM mail_threads {where} ORDER BY last_at DESC LIMIT ?;",
                tuple(params),
            ).fetchall()
            return [self._row_to_thread(r) for r in rows]

    def get_thread_messages(self, thread_id: str, *, limit: int = 50) -> list[MailMessageRecord]:
        capped = max(1, min(limit, 200))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mail_messages WHERE thread_id = ? ORDER BY received_at ASC LIMIT ?;",
                (thread_id.strip(), capped),
            ).fetchall()
            return [self._row_to_message(conn, r) for r in rows]

    # --- Layer 3: Semantic Digest Layer ---

    def upsert_digest(self, digest: EmailDigestRecord, *, now: datetime | None = None) -> EmailDigestRecord:
        now_iso = _fmt_ts(_now_utc(now))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO email_digest(
                        message_id, one_line_summary, intent, entities_json,
                        importance, needs_action, model_version, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        one_line_summary = excluded.one_line_summary,
                        intent = excluded.intent,
                        entities_json = excluded.entities_json,
                        importance = excluded.importance,
                        needs_action = excluded.needs_action,
                        model_version = excluded.model_version,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        digest.message_id,
                        digest.one_line_summary.strip(),
                        digest.intent.strip(),
                        json.dumps(list(digest.entities), ensure_ascii=False),
                        digest.importance,
                        1 if digest.needs_action else 0,
                        digest.model_version.strip(),
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM email_digest WHERE message_id = ?;",
                    (digest.message_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_digest(row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_digest(self, message_id: str) -> EmailDigestRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM email_digest WHERE message_id = ?;", (message_id.strip(),)).fetchone()
            return self._row_to_digest(row) if row is not None else None

    def list_digests(self, *, needs_action_only: bool = False, limit: int = 20) -> list[EmailDigestRecord]:
        capped = max(1, min(limit, 100))
        with self._connect() as conn:
            if needs_action_only:
                rows = conn.execute(
                    "SELECT * FROM email_digest WHERE needs_action = 1 ORDER BY updated_at DESC LIMIT ?;",
                    (capped,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM email_digest ORDER BY updated_at DESC LIMIT ?;",
                    (capped,),
                ).fetchall()
            return [self._row_to_digest(r) for r in rows]

    def summary_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            messages = int(conn.execute("SELECT COUNT(*) FROM mail_messages;").fetchone()[0])
            threads = int(conn.execute("SELECT COUNT(*) FROM mail_threads;").fetchone()[0])
            digests = int(conn.execute("SELECT COUNT(*) FROM email_digest;").fetchone()[0])
            needs_action = int(conn.execute("SELECT COUNT(*) FROM email_digest WHERE needs_action = 1;").fetchone()[0])
        return {
            "messages": messages,
            "threads": threads,
            "digests": digests,
            "needs_action": needs_action,
        }
