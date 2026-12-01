from __future__ import annotations

import asyncio
import imaplib
import logging
import mimetypes
import re
import select
import smtplib
import ssl
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from pathlib import Path
from typing import Any, Protocol

from ..daemon.models import EventPriority, EventRecord, InboundEventSpec
from .models import (
    MailAccountConfig,
    MailConfig,
    MailError,
    MailMessageRecord,
    OutboundEmailDraft,
    RawInboundMessage,
    SendReceipt,
)
from .sanitizer import parse_raw_email
from .store import MailStore

logger = logging.getLogger(__name__)

_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)
MAX_OUTBOUND_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MiB per attachment
MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MiB total attachments


def _maybe_disable_imap_file_buffering(conn: imaplib.IMAP4) -> None:
    """On Python <3.14 (where imaplib reads via BufferedReader `self.file`), switch to buffering=0.

    Python 3.14+ replaced `self.file` with an internal `self._readbuf` list and made `IMAP4.file`
    a read-only deprecated property; on 3.14+ we leave `_readbuf` intact and inspect it in IDLE.
    """
    if hasattr(conn, "_readbuf") or isinstance(getattr(type(conn), "file", None), property):
        return
    if conn.sock is not None:
        old_file = getattr(conn, "file", None)
        conn.file = conn.sock.makefile("rb", buffering=0)
        if old_file is not None:
            try:
                old_file.close()
            except Exception:
                pass


class _UnbufferedIMAP4_SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL that avoids hidden BufferedReader read-ahead on Python <3.14 and works cleanly on 3.14+."""

    def open(self, host: str = "", port: int = imaplib.IMAP4_SSL_PORT, timeout: float | None = None) -> None:
        super().open(host, port, timeout)
        _maybe_disable_imap_file_buffering(self)


class _UnbufferedIMAP4(imaplib.IMAP4):
    """IMAP4 that avoids hidden BufferedReader read-ahead across open()/starttls() on Python <3.14."""

    def open(self, host: str = "", port: int = imaplib.IMAP4_PORT, timeout: float | None = None) -> None:
        super().open(host, port, timeout)
        _maybe_disable_imap_file_buffering(self)

    def starttls(self, ssl_context: ssl.SSLContext | None = None) -> tuple[str, list[bytes]]:
        res = super().starttls(ssl_context=ssl_context)
        _maybe_disable_imap_file_buffering(self)
        return res


def build_email_received_event(
    msg: MailMessageRecord,
    *,
    requires_router_llm: bool = True,
) -> InboundEventSpec:
    """Convert an ingested MailMessageRecord into a standardized, untrusted `email.received` InboundEventSpec."""
    sender = msg.from_addr or "(unknown sender)"
    subj = msg.subject or "(no subject)"
    title = f"[Mail] {subj} — {sender}"[:200]
    summary_parts = [f"From: {sender}", f"Subject: {subj}"]
    if msg.has_attachments:
        names = ", ".join(a.filename for a in msg.attachments[:5])
        summary_parts.append(f"Attachments ({len(msg.attachments)}): {names}")
    if msg.snippet:
        summary_parts.append(f"Snippet: {msg.snippet}")
    summary = "\n".join(summary_parts)[:4000]

    artifact_ids: list[str] = []
    if msg.raw_artifact_id:
        artifact_ids.append(msg.raw_artifact_id)
    for att in msg.attachments[:5]:
        if att.artifact_id and att.artifact_id not in artifact_ids:
            artifact_ids.append(att.artifact_id)

    return InboundEventSpec(
        source="mail",
        event_type="email.received",
        dedupe_key=f"mail:{msg.account_id}:{msg.provider_msg_id}"[:256],
        title=title,
        summary=summary,
        priority=EventPriority.NORMAL,
        payload={
            "account_id": msg.account_id,
            "message_id": msg.id,
            "thread_id": msg.thread_id,
            "provider_msg_id": msg.provider_msg_id,
            "rfc_message_id": msg.rfc_message_id,
            "from_addr": msg.from_addr,
            "to_addrs": list(msg.to_addrs),
            "subject": msg.subject,
            "received_at": msg.received_at,
            "has_attachments": msg.has_attachments,
        },
        artifact_ids=tuple(artifact_ids),
        requires_router_llm=requires_router_llm,
    )


def build_rfc5322_message(
    account: MailAccountConfig,
    draft: OutboundEmailDraft,
    *,
    now: datetime | None = None,
) -> tuple[EmailMessage, str]:
    """Build a compliant RFC-5322 EmailMessage with proper thread reply headers (In-Reply-To / References)."""
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    domain = account.email_address.split("@", 1)[1]
    rfc_msg_id = make_msgid(domain=domain)

    msg = EmailMessage()
    msg["From"] = (
        formataddr((account.display_name, account.email_address))
        if account.display_name
        else account.email_address
    )
    msg["To"] = ", ".join(draft.to_addrs)
    if draft.cc_addrs:
        msg["Cc"] = ", ".join(draft.cc_addrs)
    msg["Subject"] = draft.subject
    msg["Date"] = format_datetime(now_dt)
    msg["Message-ID"] = rfc_msg_id

    if draft.in_reply_to:
        msg["In-Reply-To"] = draft.in_reply_to
    refs = list(draft.references)
    if draft.in_reply_to and draft.in_reply_to not in refs:
        refs.append(draft.in_reply_to)
    if refs:
        msg["References"] = " ".join(refs)

    msg.set_content(draft.body_text)

    total_att_bytes = 0
    for raw_path in draft.attachment_paths:
        att_path = Path(raw_path)
        if not att_path.is_file():
            raise MailError(f"Outbound attachment file not found: {att_path}")
        size = att_path.stat().st_size
        if size > MAX_OUTBOUND_ATTACHMENT_BYTES:
            raise MailError(
                f"Attachment '{att_path.name}' ({size} bytes) exceeds per-file limit ({MAX_OUTBOUND_ATTACHMENT_BYTES} bytes)."
            )
        total_att_bytes += size
        if total_att_bytes > MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES:
            raise MailError(
                f"Total outbound attachments ({total_att_bytes} bytes) exceed limit ({MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES} bytes)."
            )
        guessed, _enc = mimetypes.guess_type(att_path.name)
        if guessed and "/" in guessed:
            maintype, subtype = guessed.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(
            att_path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=att_path.name,
        )

    return msg, rfc_msg_id


class MailAdapter(Protocol):
    """Pluggable mail transport adapter (ImapSmtpMailAdapter, future GmailApiMailAdapter, etc.)."""

    account: MailAccountConfig

    @property
    def account_id(self) -> str: ...

    async def sync_and_enqueue(
        self,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]: ...

    async def watch_and_enqueue(
        self,
        stop_event: asyncio.Event,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]],
    ) -> None: ...

    async def send_email(self, draft: OutboundEmailDraft) -> tuple[SendReceipt, bytes]: ...


class ImapSmtpMailAdapter:
    """Local-first IMAP IDLE + SMTP adapter supporting Gmail App Password, QQ, 163, and self-hosted IMAP."""

    def __init__(
        self,
        account: MailAccountConfig,
        *,
        secrets_path: Path | None = None,
        imap_factory: Callable[[MailAccountConfig], Any] | None = None,
        smtp_factory: Callable[[MailAccountConfig], Any] | None = None,
    ) -> None:
        self.account = account
        self._secrets_path = secrets_path
        self._imap_factory = imap_factory
        self._smtp_factory = smtp_factory

    @property
    def account_id(self) -> str:
        return self.account.id

    def _open_imap(self) -> Any:
        if self._imap_factory is not None:
            return self._imap_factory(self.account)
        if not self.account.imap_host:
            raise MailError(f"Mail account '{self.account.id}' is missing imap_host.")
        password = self.account.resolve_password(secrets_path=self._secrets_path)
        if not password:
            raise MailError(
                f"Mail account '{self.account.id}' has no password configured "
                f"(configure via manage_mail_account or set env '{self.account.password_env}')."
            )
        ctx = ssl.create_default_context()
        if self.account.imap_use_ssl:
            conn: Any = _UnbufferedIMAP4_SSL(
                self.account.imap_host,
                self.account.imap_port,
                ssl_context=ctx,
                timeout=30,
            )
        else:
            conn = _UnbufferedIMAP4(self.account.imap_host, self.account.imap_port, timeout=30)
            conn.starttls(ssl_context=ctx)
        conn.login(self.account.effective_username, password)
        return conn

    def _open_smtp(self) -> Any:
        if self._smtp_factory is not None:
            return self._smtp_factory(self.account)
        if not self.account.smtp_host:
            raise MailError(f"Mail account '{self.account.id}' is missing smtp_host.")
        if not (self.account.smtp_use_ssl or self.account.smtp_starttls):
            raise MailError(
                f"Mail account '{self.account.id}' must enable smtp_use_ssl or smtp_starttls; "
                "cleartext SMTP authentication is forbidden."
            )
        password = self.account.resolve_password(secrets_path=self._secrets_path)
        if not password:
            raise MailError(
                f"Mail account '{self.account.id}' has no password configured "
                f"(configure via manage_mail_account or set env '{self.account.password_env}')."
            )
        ctx = ssl.create_default_context()
        if self.account.smtp_use_ssl:
            client: Any = smtplib.SMTP_SSL(self.account.smtp_host, self.account.smtp_port, context=ctx, timeout=30)
        else:
            client = smtplib.SMTP(self.account.smtp_host, self.account.smtp_port, timeout=30)
            client.starttls(context=ctx)
        client.login(self.account.effective_username, password)
        return client

    @staticmethod
    def _extract_uid_validity(conn: Any) -> int:
        try:
            typ, data = conn.response("UIDVALIDITY")
            if typ == "UIDVALIDITY" and data and data[0]:
                raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], bytes) else str(data[0])
                digits = re.findall(r"\d+", raw)
                if digits:
                    return int(digits[0])
        except Exception:
            pass
        untagged = getattr(conn, "untagged_responses", {}) or {}
        for vals in untagged.values():
            for item in vals:
                text = item.decode("ascii", errors="ignore") if isinstance(item, bytes) else str(item)
                m = _UIDVALIDITY_RE.search(text)
                if m:
                    return int(m.group(1))
        return 0

    @staticmethod
    def _extract_rfc822_bytes(fetch_data: Any) -> bytes | None:
        if not fetch_data:
            return None
        for item in fetch_data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                return bytes(item[1])
        return None

    @staticmethod
    def _is_uid_still_present(conn: Any, uid: int) -> bool:
        """Probe whether a UID still exists on the server (distinguishes expunged mail from transient empty fetch)."""
        try:
            s_typ, s_data = conn.uid("SEARCH", None, f"UID {uid}:{uid}")
            if s_typ != "OK":
                return True  # Treat uncertain search error as still present so we safely hold the cursor
            raw_ids = s_data[0] if s_data and s_data[0] else b""
            found = {int(x) for x in raw_ids.split() if x.isdigit()}
            return uid in found
        except Exception:
            return True

    def _sync_with_conn_sync(
        self,
        conn: Any,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]:
        folder = self.account.imap_folder or "INBOX"
        if folder.startswith('"') and folder.endswith('"'):
            select_folder = folder
        elif any(ch in folder for ch in ' \t()"'):
            escaped = folder.replace("\\", "\\\\").replace('"', '\\"')
            select_folder = f'"{escaped}"'
        else:
            select_folder = folder
        typ, _sel_data = conn.select(select_folder, readonly=True)
        if typ != "OK":
            raise MailError(f"IMAP SELECT '{folder}' failed: {typ}")

        uid_validity = self._extract_uid_validity(conn)
        cursor = store.get_sync_cursor(self.account.id, folder)
        has_cursor = bool(cursor.get("exists"))
        prev_validity = int(cursor["uid_validity"])
        last_seen_uid = int(cursor["last_seen_uid"])

        validity_changed = bool(has_cursor and uid_validity and prev_validity and prev_validity != uid_validity)
        if not has_cursor or validity_changed:
            # Initial sync or UIDVALIDITY reset: fetch bounded tail to avoid pulling decades of archive
            s_typ, s_data = conn.uid("SEARCH", None, "ALL")
            if s_typ != "OK":
                raise MailError(f"IMAP UID SEARCH ALL failed: {s_typ}")
            raw_ids = s_data[0] if s_data and s_data[0] else b""
            all_uids = sorted(int(x) for x in raw_ids.split() if x.isdigit())
            target_uids = all_uids[-self.account.max_initial_sync :]
        else:
            s_typ, s_data = conn.uid("SEARCH", None, f"UID {last_seen_uid + 1}:*")
            if s_typ != "OK":
                raise MailError(f"IMAP UID SEARCH incremental failed: {s_typ}")
            raw_ids = s_data[0] if s_data and s_data[0] else b""
            target_uids = sorted(uid for uid in (int(x) for x in raw_ids.split() if x.isdigit()) if uid > last_seen_uid)

        ingested: list[MailMessageRecord] = []
        max_uid = 0 if (not has_cursor or validity_changed) else last_seen_uid
        gap_encountered = False

        for uid in target_uids:
            f_typ, f_data = conn.uid("FETCH", str(uid), "(RFC822)")
            if f_typ != "OK":
                logger.warning(
                    "IMAP UID FETCH %d failed for %s (%s); holding cursor at UID %d for retry.",
                    uid,
                    self.account.id,
                    f_typ,
                    max_uid,
                )
                gap_encountered = True
                continue
            raw_bytes = self._extract_rfc822_bytes(f_data)
            if not raw_bytes:
                if not self._is_uid_still_present(conn, uid):
                    logger.info(
                        "IMAP UID %d was expunged/deleted on server for %s; advancing cursor past it.",
                        uid,
                        self.account.id,
                    )
                    if not gap_encountered:
                        max_uid = max(max_uid, uid)
                        store.set_sync_cursor(
                            self.account.id,
                            folder=folder,
                            uid_validity=uid_validity,
                            last_seen_uid=max_uid,
                        )
                    continue
                logger.warning(
                    "IMAP UID FETCH %d returned empty payload for %s while UID still exists; holding cursor at UID %d.",
                    uid,
                    self.account.id,
                    max_uid,
                )
                gap_encountered = True
                continue
            try:
                parsed = parse_raw_email(raw_bytes)
            except Exception as exc:
                logger.error(
                    "Skipping malformed email UID %d for '%s' (parse failed): %s",
                    uid,
                    self.account.id,
                    exc,
                )
                if not gap_encountered:
                    max_uid = max(max_uid, uid)
                    store.set_sync_cursor(
                        self.account.id,
                        folder=folder,
                        uid_validity=uid_validity,
                        last_seen_uid=max_uid,
                    )
                continue
            provider_msg_id = parsed.rfc_message_id or f"uid:{uid_validity}:{uid}"
            raw_msg = RawInboundMessage(
                account_id=self.account.id,
                provider_msg_id=provider_msg_id,
                raw_eml=raw_bytes,
                provider_uid=uid,
                uid_validity=uid_validity,
                folder=folder,
                received_at=parsed.received_at,
            )
            # Crash-safe ordering: (1) MailStore persist -> (2) idempotent event_queue enqueue -> (3) advance UID cursor.
            # Always enqueue (even if created=False on crash-retry) because DaemonStore.enqueue_event deduplicates by dedupe_key.
            msg_rec, created = store.ingest_raw_email(raw_msg)
            if enqueue is not None:
                enqueue(build_email_received_event(msg_rec, requires_router_llm=self.account.requires_router_llm))
            if created:
                ingested.append(msg_rec)
            # Only advance the durable high-water cursor while all prior UIDs succeeded (no gaps skipped!)
            if not gap_encountered:
                max_uid = max(max_uid, uid)
                store.set_sync_cursor(
                    self.account.id,
                    folder=folder,
                    uid_validity=uid_validity,
                    last_seen_uid=max_uid,
                )

        if not target_uids and (not has_cursor or validity_changed):
            store.set_sync_cursor(
                self.account.id,
                folder=folder,
                uid_validity=uid_validity,
                last_seen_uid=max_uid,
            )
        return ingested

    def _sync_once_sync(
        self,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]:
        conn = self._open_imap()
        try:
            return self._sync_with_conn_sync(conn, store, enqueue)
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    async def sync_and_enqueue(
        self,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]:
        return await asyncio.to_thread(self._sync_once_sync, store, enqueue)

    def _supports_idle(self, conn: Any) -> bool:
        if not self.account.idle_enabled:
            return False
        caps = getattr(conn, "capabilities", ()) or ()
        return any(str(c).upper() == "IDLE" for c in caps)

    def _idle_wait_once_sync(self, conn: Any, stop_check: Callable[[], bool]) -> bool:
        """Execute one RFC-2177 IMAP IDLE cycle (up to idle_renew_seconds). Returns True if server pushed data."""
        if hasattr(conn, "idle_wait"):
            # Hook for deterministic unit tests / custom IMAP wrappers
            return bool(conn.idle_wait(timeout=self.account.idle_renew_seconds, stop_check=stop_check))

        tag = conn._new_tag()
        conn.send(tag + b" IDLE\r\n")
        cont = conn._get_line()
        if not cont.startswith(b"+"):
            raise MailError(f"IMAP IDLE continuation rejected: {cont!r}")

        sock = conn.socket()
        pending_fn = getattr(sock, "pending", None)
        deadline = time.monotonic() + float(self.account.idle_renew_seconds)
        notified = False
        eof_detected = False
        try:
            while time.monotonic() < deadline and not stop_check():
                readbuf = getattr(conn, "_readbuf", ())
                has_imap_buf = bool(isinstance(readbuf, (list, tuple)) and any(readbuf))
                has_ssl_buf = bool(callable(pending_fn) and pending_fn() > 0)
                if not (has_imap_buf or has_ssl_buf):
                    step = min(0.5, max(0.05, deadline - time.monotonic()))
                    readable, _, _ = select.select([sock], [], [], step)
                    if not readable:
                        continue
                line = conn._get_line()
                if not line:
                    eof_detected = True
                    raise MailError("IMAP connection closed (EOF) during IDLE")
                upper = line.upper()
                if b"EXISTS" in upper or b"RECENT" in upper:
                    notified = True
                    break
                if b"BYE" in upper:
                    eof_detected = True
                    raise MailError("IMAP server sent BYE during IDLE")
        finally:
            if not eof_detected:
                try:
                    conn.send(b"DONE\r\n")
                    # Drain until tagged completion line (exit immediately on EOF)
                    end_deadline = time.monotonic() + 10.0
                    while time.monotonic() < end_deadline:
                        resp = conn._get_line()
                        if not resp or resp.startswith(tag):
                            break
                except Exception:
                    pass
        return notified

    async def watch_and_enqueue(
        self,
        stop_event: asyncio.Event,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]],
    ) -> None:
        """Long-lived IMAP IDLE (with ~20m renewal + reconnect gap sync) or polling fallback loop."""
        import threading

        backoff = 2.0
        while not stop_event.is_set():
            conn: Any = None
            local_stop = threading.Event()
            idle_in_flight: asyncio.Task[None] | None = None
            try:
                conn = await asyncio.to_thread(self._open_imap)
                backoff = 2.0
                # Always run gap sync on initial connect & every reconnect
                await asyncio.to_thread(self._sync_with_conn_sync, conn, store, enqueue)

                if self._supports_idle(conn):
                    while not stop_event.is_set():
                        idle_in_flight = asyncio.create_task(
                            asyncio.to_thread(
                                self._idle_wait_once_sync,
                                conn,
                                lambda: stop_event.is_set() or local_stop.is_set(),
                            )
                        )
                        try:
                            await idle_in_flight
                        finally:
                            idle_in_flight = None
                        if stop_event.is_set():
                            break
                        await asyncio.to_thread(self._sync_with_conn_sync, conn, store, enqueue)
                else:
                    while not stop_event.is_set():
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=self.account.poll_interval_seconds)
                            break
                        except TimeoutError:
                            await asyncio.to_thread(self._sync_with_conn_sync, conn, store, enqueue)
            except asyncio.CancelledError:
                local_stop.set()
                raise
            except Exception as exc:
                local_stop.set()
                logger.warning("IMAP watcher error for '%s' (retrying in %.1fs): %s", self.account.id, backoff, exc)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                backoff = min(60.0, backoff * 2.0)
            finally:
                local_stop.set()
                if idle_in_flight is not None and not idle_in_flight.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(idle_in_flight), timeout=3.0)
                    except Exception:
                        pass
                if conn is not None and (idle_in_flight is None or idle_in_flight.done()):
                    try:
                        await asyncio.to_thread(conn.logout)
                    except Exception:
                        pass

    def _send_email_sync(self, draft: OutboundEmailDraft) -> tuple[SendReceipt, bytes]:
        now_dt = datetime.now(UTC)
        msg, rfc_msg_id = build_rfc5322_message(self.account, draft, now=now_dt)
        raw_bytes = msg.as_bytes()
        recipients = tuple([*draft.to_addrs, *draft.cc_addrs])

        client = self._open_smtp()
        try:
            client.send_message(msg, from_addr=self.account.email_address, to_addrs=list(recipients))
        finally:
            try:
                client.quit()
            except Exception:
                pass

        receipt = SendReceipt(
            account_id=self.account.id,
            rfc_message_id=rfc_msg_id,
            provider_msg_id=rfc_msg_id,
            sent_at=now_dt.isoformat(timespec="seconds"),
            recipients=recipients,
            detail=f"SMTP delivered to {len(recipients)} recipient(s)",
        )
        return receipt, raw_bytes

    async def send_email(self, draft: OutboundEmailDraft) -> tuple[SendReceipt, bytes]:
        return await asyncio.to_thread(self._send_email_sync, draft)

    def _test_connection_sync(self) -> dict[str, Any]:
        result: dict[str, Any] = {"account_id": self.account.id, "imap_ok": False, "idle_supported": False, "smtp_ok": False}
        if self.account.imap_host:
            conn = self._open_imap()
            try:
                result["imap_ok"] = True
                result["idle_supported"] = self._supports_idle(conn)
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
        if self.account.smtp_host:
            smtp = self._open_smtp()
            try:
                code, _resp = smtp.noop()
                result["smtp_ok"] = int(code) == 250
            finally:
                try:
                    smtp.quit()
                except Exception:
                    pass
        return result

    async def test_connection(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._test_connection_sync)


class GmailApiMailAdapter:
    """Reserved Gmail API (OAuth2 + history.list / PubSub Pull) adapter interface for future activation."""

    def __init__(self, account: MailAccountConfig) -> None:
        self.account = account

    @property
    def account_id(self) -> str:
        return self.account.id

    async def sync_and_enqueue(
        self,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]:
        del store, enqueue
        raise NotImplementedError(
            "GmailApiMailAdapter (OAuth2 + history.list / PubSub Pull) is reserved; "
            "configure adapter='imap_smtp' with a Gmail 16-char App Password for zero-cloud local use."
        )

    async def watch_and_enqueue(
        self,
        stop_event: asyncio.Event,
        store: MailStore,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]],
    ) -> None:
        del stop_event, store, enqueue
        raise NotImplementedError("GmailApiMailAdapter is reserved; use adapter='imap_smtp'.")

    async def send_email(self, draft: OutboundEmailDraft) -> tuple[SendReceipt, bytes]:
        del draft
        raise NotImplementedError("GmailApiMailAdapter is reserved; use adapter='imap_smtp'.")


class MailEventIngestor:
    """EventIngestor plugin bridging any MailAdapter + MailStore into PersonalAgentDaemon."""

    def __init__(self, adapter: MailAdapter, store: MailStore) -> None:
        self.adapter = adapter
        self.store = store
        self.name = f"mail:{adapter.account_id}"

    async def sync_once(
        self,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]] | None = None,
    ) -> list[MailMessageRecord]:
        return await self.adapter.sync_and_enqueue(self.store, enqueue)

    async def run(
        self,
        stop_event: asyncio.Event,
        enqueue: Callable[[InboundEventSpec], tuple[EventRecord, bool]],
    ) -> None:
        await self.adapter.watch_and_enqueue(stop_event, self.store, enqueue)


def build_mail_adapters_from_config(
    config: MailConfig,
    *,
    secrets_path: Path | None = None,
) -> dict[str, MailAdapter]:
    """Instantiate configured mail adapters keyed by account_id."""
    adapters: dict[str, MailAdapter] = {}
    for acc in config.accounts:
        if not acc.enabled:
            continue
        if acc.adapter == "imap_smtp":
            adapters[acc.id] = ImapSmtpMailAdapter(acc, secrets_path=secrets_path)
        elif acc.adapter == "gmail_api":
            adapters[acc.id] = GmailApiMailAdapter(acc)
    return adapters
