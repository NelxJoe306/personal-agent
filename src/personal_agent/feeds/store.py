from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .models import CandidateFeedItem, FeedItemRecord, FeedSyncStateRecord

FEEDS_SCHEMA_VERSION = 1


def _now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class FeedsStore:
    """SQLite WAL deduplicated item & sync-watermark store for Tier 1 RSS/Atom/GitHub feeds."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS feeds_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS feed_items (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    item_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    fetched_at TEXT NOT NULL,
                    UNIQUE(source_id, item_hash)
                );
                CREATE INDEX IF NOT EXISTS idx_feed_items_fetched
                    ON feed_items(fetched_at DESC);
                CREATE INDEX IF NOT EXISTS idx_feed_items_source_fetched
                    ON feed_items(source_id, fetched_at DESC);

                CREATE TABLE IF NOT EXISTS feed_sync_state (
                    source_id TEXT PRIMARY KEY,
                    etag TEXT NOT NULL DEFAULT '',
                    last_modified TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    item_count INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO feeds_meta(key, value) VALUES ('schema_version', ?);",
                (str(FEEDS_SCHEMA_VERSION),),
            )

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> FeedItemRecord:
        return FeedItemRecord(
            id=str(row["id"]),
            source_id=str(row["source_id"]),
            source_name=str(row["source_name"]),
            item_hash=str(row["item_hash"]),
            title=str(row["title"]),
            link=str(row["link"]),
            summary=str(row["summary"]),
            published_at=str(row["published_at"]),
            fetched_at=str(row["fetched_at"]),
        )

    def upsert_items(
        self,
        source_id: str,
        source_name: str,
        items: Sequence[CandidateFeedItem],
        *,
        now: datetime | None = None,
    ) -> list[FeedItemRecord]:
        """Insert items deduplicated by (source_id, item_hash) and return ONLY newly inserted items."""
        if not items:
            return []
        fetched_iso = _now_iso(now)
        inserted: list[FeedItemRecord] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for item in items:
                    item_id = f"fdi_{uuid4().hex[:14]}"
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO feed_items(
                            id, source_id, source_name, item_hash, title, link, summary, published_at, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            item_id,
                            source_id,
                            source_name,
                            item.item_hash,
                            item.title,
                            item.link,
                            item.summary,
                            item.published_at,
                            fetched_iso,
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted.append(
                            FeedItemRecord(
                                id=item_id,
                                source_id=source_id,
                                source_name=source_name,
                                item_hash=item.item_hash,
                                title=item.title,
                                link=item.link,
                                summary=item.summary,
                                published_at=item.published_at,
                                fetched_at=fetched_iso,
                            )
                        )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def list_recent_items(
        self,
        *,
        limit: int = 30,
        since_iso: str = "",
        source_id: str | None = None,
    ) -> list[FeedItemRecord]:
        cap = max(1, min(limit, 200))
        clauses: list[str] = []
        params: list[object] = []
        if since_iso.strip():
            clauses.append("fetched_at >= ?")
            params.append(since_iso.strip())
        if source_id and source_id.strip():
            clauses.append("source_id = ?")
            params.append(source_id.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(cap)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM feed_items {where} ORDER BY fetched_at DESC, id DESC LIMIT ?;",
                tuple(params),
            ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_sync_state(self, source_id: str) -> FeedSyncStateRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feed_sync_state WHERE source_id = ?;",
                (source_id,),
            ).fetchone()
        if row is None:
            return None
        return FeedSyncStateRecord(
            source_id=str(row["source_id"]),
            etag=str(row["etag"]),
            last_modified=str(row["last_modified"]),
            last_synced_at=str(row["last_synced_at"]),
            last_error=str(row["last_error"]),
            item_count=int(row["item_count"]),
        )

    def list_sync_states(self) -> dict[str, FeedSyncStateRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM feed_sync_state;").fetchall()
        return {
            str(r["source_id"]): FeedSyncStateRecord(
                source_id=str(r["source_id"]),
                etag=str(r["etag"]),
                last_modified=str(r["last_modified"]),
                last_synced_at=str(r["last_synced_at"]),
                last_error=str(r["last_error"]),
                item_count=int(r["item_count"]),
            )
            for r in rows
        }

    def record_sync_result(
        self,
        source_id: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        error: str = "",
        now: datetime | None = None,
    ) -> FeedSyncStateRecord:
        now_iso = _now_iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT etag, last_modified FROM feed_sync_state WHERE source_id = ?;",
                    (source_id,),
                ).fetchone()
                eff_etag = etag if etag is not None else (str(existing["etag"]) if existing else "")
                eff_lm = (
                    last_modified
                    if last_modified is not None
                    else (str(existing["last_modified"]) if existing else "")
                )
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS c FROM feed_items WHERE source_id = ?;",
                    (source_id,),
                ).fetchone()
                cnt = int(cnt_row["c"]) if cnt_row is not None else 0
                conn.execute(
                    """
                    INSERT INTO feed_sync_state(source_id, etag, last_modified, last_synced_at, last_error, item_count)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        etag = excluded.etag,
                        last_modified = excluded.last_modified,
                        last_synced_at = excluded.last_synced_at,
                        last_error = excluded.last_error,
                        item_count = excluded.item_count;
                    """,
                    (source_id, eff_etag, eff_lm, now_iso, error[:400], cnt),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return FeedSyncStateRecord(
            source_id=source_id,
            etag=eff_etag,
            last_modified=eff_lm,
            last_synced_at=now_iso,
            last_error=error[:400],
            item_count=cnt,
        )

    def delete_source_data(self, source_id: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM feed_items WHERE source_id = ?;", (source_id,))
                conn.execute("DELETE FROM feed_sync_state WHERE source_id = ?;", (source_id,))
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
