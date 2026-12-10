from __future__ import annotations

import asyncio
import re
import select as _select
import socket as _socket
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from personal_agent.daemon import DaemonStore
from personal_agent.mail import (
    GmailApiMailAdapter,
    ImapSmtpMailAdapter,
    MailAccountConfig,
    MailError,
    MailEventIngestor,
    MailStore,
    OutboundEmailDraft,
)
from personal_agent.storage.blobs import LocalBlobStore


async def test_imap_sync_crash_window_uidvalidity_reset_and_idle_push(
    tmp_path: Path,
    make_raw_eml: Any,
    fake_imap_cls: Any,
    fake_smtp_cls: Any,
    make_mail_account: Any,
) -> None:
    account = make_mail_account(
        account_id="gmail_aux",
        email_address="bot@mybox.example",
        display_name="Personal Assistant",
        password="app-password-secret",
    )
    # Secret must not leak into repr()
    assert "app-password-secret" not in repr(account)

    mail_store = MailStore(tmp_path / "mail.db", blobs=LocalBlobStore(tmp_path / "blobs"))
    daemon_store = DaemonStore(tmp_path / "daemon.db")

    mailbox: dict[int, bytes] = {
        1: make_raw_eml(
            message_id="<imap-1@sender.example>",
            from_addr="alice@sender.example",
            to_addr="bot@mybox.example",
            subject="Hello 1",
            body_text="First inbound mail.",
        ),
        2: make_raw_eml(
            message_id="<imap-2@sender.example>",
            from_addr="bob@sender.example",
            to_addr="bot@mybox.example",
            subject="Hello 2",
            body_text="Second inbound mail.",
        ),
    }
    sent_log: list[dict[str, Any]] = []
    validity_box = {"val": 100}

    adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: fake_imap_cls(mailbox, uid_validity=validity_box["val"]),
        smtp_factory=lambda _acc: fake_smtp_cls(sent_log),
    )

    # Initial sync ingests 2 messages, enqueues 2 events, advances cursor to UID 2
    ingested_1 = await adapter.sync_and_enqueue(mail_store, daemon_store.enqueue_event)
    assert len(ingested_1) == 2
    cursor = mail_store.get_sync_cursor("gmail_aux", "INBOX")
    assert cursor["uid_validity"] == 100 and cursor["last_seen_uid"] == 2
    events = daemon_store.list_events()
    assert len(events) == 2
    assert all(e.source == "mail" and e.event_type == "email.received" and e.approval_kind == "" for e in events)

    # Crash-window test: UID #3 fails during enqueue AFTER MailStore.ingest_raw_email succeeded.
    # Cursor MUST remain at 2; retry MUST deliver UID #3 to event_queue without duplicating MailStore!
    mailbox[3] = make_raw_eml(
        message_id="<imap-3@sender.example>",
        from_addr="carol@sender.example",
        to_addr="bot@mybox.example",
        subject="Crash Window Test",
        body_text="Must not be lost.",
    )
    fail_once = {"boom": True}

    def _flaky_enqueue(spec: Any) -> Any:
        if fail_once["boom"]:
            fail_once["boom"] = False
            raise RuntimeError("simulated daemon.db crash after mail.db commit")
        return daemon_store.enqueue_event(spec)

    with pytest.raises(RuntimeError, match="simulated daemon.db crash"):
        await adapter.sync_and_enqueue(mail_store, _flaky_enqueue)
    assert mail_store.get_sync_cursor("gmail_aux", "INBOX")["last_seen_uid"] == 2

    # Retry succeeds: mail_store already has UID #3 (no dup) AND daemon_store now has UID #3!
    await adapter.sync_and_enqueue(mail_store, daemon_store.enqueue_event)
    assert mail_store.get_sync_cursor("gmail_aux", "INBOX")["last_seen_uid"] == 3
    assert mail_store.summary_counts()["messages"] == 3
    assert len(daemon_store.list_events()) == 3

    # UIDVALIDITY reset (100 -> 200) resyncs safely without duplicating already-seen RFC Message-IDs
    validity_box["val"] = 200
    mailbox[4] = make_raw_eml(
        message_id="<imap-4@sender.example>",
        from_addr="dave@sender.example",
        to_addr="bot@mybox.example",
        subject="After Validity Reset",
        body_text="UID 4 after reset.",
    )
    ingested_reset = await adapter.sync_and_enqueue(mail_store, daemon_store.enqueue_event)
    assert len(ingested_reset) == 1
    assert mail_store.get_sync_cursor("gmail_aux", "INBOX")["uid_validity"] == 200
    assert mail_store.summary_counts()["messages"] == 4
    assert len(daemon_store.list_events()) == 4

    # IMAP IDLE real-time wakeup via MailEventIngestor
    stop_event = asyncio.Event()

    def _on_idle_push(conn: Any, _stop_check: Any) -> bool:
        if conn.idle_calls == 1:
            mailbox[5] = make_raw_eml(
                message_id="<imap-5@sender.example>",
                from_addr="eve@sender.example",
                to_addr="bot@mybox.example",
                subject="IDLE Push Event",
                body_text="Arrived during IDLE!",
            )
            return True
        stop_event.set()
        return False

    idle_adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: fake_imap_cls(mailbox, uid_validity=200, on_idle=_on_idle_push),
        smtp_factory=lambda _acc: fake_smtp_cls(sent_log),
    )
    ingestor = MailEventIngestor(idle_adapter, mail_store)
    await asyncio.wait_for(ingestor.run(stop_event, daemon_store.enqueue_event), timeout=5.0)
    assert mail_store.summary_counts()["messages"] == 5
    assert len(daemon_store.list_events()) == 5


async def test_imap_transient_fetch_gap_expunged_uid_and_missing_uidvalidity(
    tmp_path: Path,
    make_raw_eml: Any,
    fake_imap_cls: Any,
    make_mail_account: Any,
) -> None:
    account = make_mail_account(account_id="sync_box")

    # 1. Transient IMAP UID FETCH failure must NOT advance last_seen_uid past the failed UID
    gap_store = MailStore(tmp_path / "gap_mail.db", blobs=LocalBlobStore(tmp_path / "gap_blobs"))
    gap_daemon_store = DaemonStore(tmp_path / "gap_daemon.db")
    mailbox: dict[int, bytes] = {
        1: make_raw_eml(
            message_id="<gap-1@example.com>",
            from_addr="a@example.com",
            to_addr="assistant@mybox.example",
            subject="Msg 1",
            body_text="First",
        ),
        2: make_raw_eml(
            message_id="<gap-2@example.com>",
            from_addr="b@example.com",
            to_addr="assistant@mybox.example",
            subject="Msg 2",
            body_text="Transiently failed then recovered!",
        ),
        3: make_raw_eml(
            message_id="<gap-3@example.com>",
            from_addr="c@example.com",
            to_addr="assistant@mybox.example",
            subject="Msg 3",
            body_text="Third",
        ),
    }
    fail_uid_2 = {"active": True}

    class _FlakyFetchIMAP(fake_imap_cls):  # type: ignore[valid-type, misc]
        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command.upper() == "FETCH" and int(str(args[0])) == 2 and fail_uid_2["active"]:
                return "NO", []
            return super().uid(command, *args)

    gap_adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: _FlakyFetchIMAP(mailbox, uid_validity=900),
    )
    first_sync = await gap_adapter.sync_and_enqueue(gap_store, gap_daemon_store.enqueue_event)
    assert len(first_sync) == 2
    assert gap_store.get_sync_cursor("sync_box", "INBOX")["last_seen_uid"] == 1

    fail_uid_2["active"] = False
    second_sync = await gap_adapter.sync_and_enqueue(gap_store, gap_daemon_store.enqueue_event)
    assert [m.rfc_message_id for m in second_sync] == ["<gap-2@example.com>"]
    assert gap_store.get_sync_cursor("sync_box", "INBOX")["last_seen_uid"] == 3
    assert gap_store.summary_counts()["messages"] == 3
    assert len(gap_daemon_store.list_events()) == 3

    # 2. Expunged/deleted UID on server (FETCH OK empty + UID SEARCH confirms UID gone) advances cursor cleanly
    exp_store = MailStore(tmp_path / "exp_mail.db", blobs=LocalBlobStore(tmp_path / "exp_blobs"))
    exp_daemon = DaemonStore(tmp_path / "exp_daemon.db")
    exp_mailbox: dict[int, bytes] = {
        1: make_raw_eml(
            message_id="<exp-1@example.com>",
            from_addr="a@example.com",
            to_addr="assistant@mybox.example",
            subject="Keep 1",
            body_text="First",
        ),
        2: make_raw_eml(
            message_id="<exp-2@example.com>",
            from_addr="b@example.com",
            to_addr="assistant@mybox.example",
            subject="Deleted mid-sync",
            body_text="Gone",
        ),
        3: make_raw_eml(
            message_id="<exp-3@example.com>",
            from_addr="c@example.com",
            to_addr="assistant@mybox.example",
            subject="Keep 3",
            body_text="Third",
        ),
    }

    class _ExpungedMidSyncIMAP(fake_imap_cls):  # type: ignore[valid-type, misc]
        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command.upper() == "FETCH" and int(str(args[0])) == 2:
                self.mailbox.pop(2, None)
                return "OK", [None]
            if command.upper() == "SEARCH":
                crit = str(args[-1])
                m = re.match(r"UID\s+(\d+):(\d+)$", crit, re.IGNORECASE)
                if m:
                    lo, hi = int(m.group(1)), int(m.group(2))
                    matched = [u for u in sorted(self.mailbox.keys()) if lo <= u <= hi]
                    return "OK", [" ".join(str(u) for u in matched).encode("ascii")]
            return super().uid(command, *args)

    exp_adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: _ExpungedMidSyncIMAP(exp_mailbox, uid_validity=888),
    )
    synced = await exp_adapter.sync_and_enqueue(exp_store, exp_daemon.enqueue_event)
    assert len(synced) == 2
    assert exp_store.get_sync_cursor("sync_box", "INBOX")["last_seen_uid"] == 3

    # 3. Missing UIDVALIDITY (0) still uses incremental UID SEARCH after first sync (not SEARCH ALL every time)
    nv_store = MailStore(tmp_path / "nv_mail.db", blobs=LocalBlobStore(tmp_path / "nv_blobs"))
    search_criteria: list[str] = []
    nv_mailbox: dict[int, bytes] = {
        1: make_raw_eml(
            message_id="<nv-1@example.com>",
            from_addr="a@example.com",
            to_addr="assistant@mybox.example",
            subject="No Validity 1",
            body_text="Body 1",
        ),
    }

    class _RecordingNoValidityIMAP(fake_imap_cls):  # type: ignore[valid-type, misc]
        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command.upper() == "SEARCH":
                search_criteria.append(str(args[-1]))
            return super().uid(command, *args)

    nv_adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: _RecordingNoValidityIMAP(nv_mailbox, uid_validity=0),
    )
    await nv_adapter.sync_and_enqueue(nv_store)
    assert nv_store.get_sync_cursor("sync_box", "INBOX")["exists"] is True
    assert nv_store.get_sync_cursor("sync_box", "INBOX")["last_seen_uid"] == 1
    assert search_criteria == ["ALL"]

    nv_mailbox[2] = make_raw_eml(
        message_id="<nv-2@example.com>",
        from_addr="b@example.com",
        to_addr="assistant@mybox.example",
        subject="No Validity 2",
        body_text="Body 2",
    )
    synced_2 = await nv_adapter.sync_and_enqueue(nv_store)
    assert len(synced_2) == 1
    assert search_criteria[-1] == "UID 2:*"
    assert nv_store.get_sync_cursor("sync_box", "INBOX")["last_seen_uid"] == 2


def test_imap_idle_ssl_pending_py314_readbuf_eof_and_unbuffered_socket(
    monkeypatch: pytest.MonkeyPatch,
    make_mail_account: Any,
) -> None:
    account = make_mail_account(account_id="ssl_box", email_address="ssl@mybox.example", idle_renew_seconds=60)
    adapter = ImapSmtpMailAdapter(account)

    class _FakeSSLSocket:
        def __init__(self, pending_bytes: int) -> None:
            self._pending = pending_bytes

        def pending(self) -> int:
            val = self._pending
            self._pending = 0
            return val

    class _RawIdleConn:
        def __init__(self, sock: Any, lines: list[bytes]) -> None:
            self._sock = sock
            self._lines = list(lines)
            self.sent: list[bytes] = []

        def _new_tag(self) -> bytes:
            return b"A001"

        def send(self, data: bytes) -> None:
            self.sent.append(data)

        def _get_line(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

        def socket(self) -> Any:
            return self._sock

    select_called = False

    def _fail_if_select_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal select_called
        select_called = True
        return ([], [], [])

    monkeypatch.setattr(_select, "select", _fail_if_select_called)

    # 1. Buffered SSLSocket.pending() bytes wake IDLE immediately without select()
    ssl_conn = _RawIdleConn(
        _FakeSSLSocket(pending_bytes=16),
        [b"+ idling", b"* 7 EXISTS", b"A001 OK IDLE terminated"],
    )
    assert adapter._idle_wait_once_sync(ssl_conn, lambda: False) is True
    assert not select_called
    assert b"DONE\r\n" in ssl_conn.sent

    # 2. Python 3.14+ imaplib._readbuf buffered bytes wake IDLE immediately without select()
    class _RawReadbufConn(_RawIdleConn):
        def __init__(self, sock: Any, lines: list[bytes]) -> None:
            super().__init__(sock, lines)
            self._readbuf = [b"* 8 EXISTS\r\n"]

        def _get_line(self) -> bytes:
            line = super()._get_line()
            if line == b"* 8 EXISTS":
                self._readbuf.clear()
            return line

    readbuf_conn = _RawReadbufConn(
        _FakeSSLSocket(pending_bytes=0),
        [b"+ idling", b"* 8 EXISTS", b"A001 OK IDLE terminated"],
    )
    assert adapter._idle_wait_once_sync(readbuf_conn, lambda: False) is True
    assert not select_called

    # 3. Remote EOF (b"") raises MailError immediately instead of spinning at 100% CPU
    monkeypatch.setattr(_select, "select", lambda r, _w, _e, _t: (r, [], []))
    eof_conn = _RawIdleConn(_FakeSSLSocket(pending_bytes=0), [b"+ idling", b""])
    with pytest.raises(MailError, match="EOF"):
        adapter._idle_wait_once_sync(eof_conn, lambda: False)
    assert b"DONE\r\n" not in eof_conn.sent

    # 4. Unbuffered socket reader (buffering=0) leaves pipelined IDLE lines visible to select()
    monkeypatch.undo()
    sock_a, sock_b = _socket.socketpair()
    try:
        reader = sock_a.makefile("rb", buffering=0)
        sock_b.sendall(b"+ idling\r\n* 9 EXISTS\r\n")
        assert reader.readline() == b"+ idling\r\n"
        r_ready, _, _ = _select.select([sock_a], [], [], 0.0)
        assert bool(r_ready) is True
        assert reader.readline() == b"* 9 EXISTS\r\n"
        reader.close()
    finally:
        sock_a.close()
        sock_b.close()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"to_addrs": ("alice@sender.example\r\nBcc: evil@attacker.example",), "subject": "Injected"},
        {"to_addrs": ("alice@sender.example",), "subject": "Bad\nBcc: evil@attacker.example"},
    ],
)
def test_outbound_draft_rejects_header_injection(bad_kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        OutboundEmailDraft(account_id="gmail_aux", body_text="nope", **bad_kwargs)


async def test_smtp_reply_headers_cleartext_rejection_and_gmail_stub(
    tmp_path: Path,
    fake_smtp_cls: Any,
    make_mail_account: Any,
) -> None:
    account = make_mail_account(account_id="gmail_aux", email_address="bot@mybox.example")
    sent_log: list[dict[str, Any]] = []
    adapter = ImapSmtpMailAdapter(account, smtp_factory=lambda _acc: fake_smtp_cls(sent_log))

    draft = OutboundEmailDraft(
        account_id="gmail_aux",
        to_addrs=("alice@sender.example",),
        cc_addrs=("bob@sender.example",),
        subject="Re: Hello 1",
        body_text="Thanks Alice, received!",
        in_reply_to="<imap-1@sender.example>",
        references=("<root@sender.example>", "<imap-1@sender.example>"),
    )
    receipt, raw_sent = await adapter.send_email(draft)
    assert receipt.account_id == "gmail_aux"
    assert len(sent_log) == 1
    sent_msg: EmailMessage = sent_log[0]["message"]
    assert sent_msg["In-Reply-To"] == "<imap-1@sender.example>"
    assert sent_msg["References"] == "<root@sender.example> <imap-1@sender.example>"
    assert "bot@mybox.example" in sent_msg["From"]
    assert b"Thanks Alice, received!" in raw_sent

    # Cleartext SMTP credentials rejected at config validation
    with pytest.raises(ValidationError, match="cleartext SMTP"):
        MailAccountConfig(
            id="bad_plain",
            adapter="imap_smtp",
            email_address="u@example.com",
            smtp_host="smtp.example.com",
            smtp_use_ssl=False,
            smtp_starttls=False,
        )

    # Reserved GmailApiMailAdapter raises clean NotImplementedError
    mail_store = MailStore(tmp_path / "stub.db", blobs=LocalBlobStore(tmp_path / "stub_blobs"))
    gmail_stub = GmailApiMailAdapter(
        MailAccountConfig(id="g_api", adapter="gmail_api", email_address="g@example.com")
    )
    with pytest.raises(NotImplementedError):
        await gmail_stub.sync_and_enqueue(mail_store)


async def test_imap_idle_cancel_never_overlaps_logout_with_idle_thread(tmp_path: Path) -> None:
    import threading
    import time

    overlap_detected = False
    in_idle = threading.Event()
    idle_entered = threading.Event()

    class _FakeConn:
        def logout(self) -> None:
            nonlocal overlap_detected
            if in_idle.is_set():
                overlap_detected = True

    acc = MailAccountConfig(
        id="acc1",
        email_address="bot@example.com",
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
    )
    adapter = ImapSmtpMailAdapter(acc)
    adapter._open_imap = lambda: _FakeConn()  # type: ignore[method-assign]
    adapter._sync_with_conn_sync = lambda conn, store, enqueue: []  # type: ignore[method-assign]
    adapter._supports_idle = lambda conn: True  # type: ignore[method-assign]

    def _fake_idle(_conn: Any, should_stop: Any) -> bool:
        in_idle.set()
        idle_entered.set()
        try:
            deadline = time.monotonic() + 2.0
            while not should_stop() and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.05)
            return False
        finally:
            in_idle.clear()

    adapter._idle_wait_once_sync = _fake_idle  # type: ignore[method-assign]
    store = MailStore(tmp_path / "mail.db", blobs=LocalBlobStore(tmp_path / "blobs"))
    stop_ev = asyncio.Event()
    task = asyncio.create_task(adapter.watch_and_enqueue(stop_ev, store, lambda _ev: (None, False)))  # type: ignore[arg-type]
    await asyncio.to_thread(idle_entered.wait, 2.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert overlap_detected is False
