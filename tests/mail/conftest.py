from __future__ import annotations

import re
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any

import pytest

from personal_agent.mail import MailAccountConfig


def build_raw_eml(
    *,
    message_id: str,
    from_addr: str,
    to_addr: str,
    subject: str,
    body_text: str | None = None,
    body_html: str | None = None,
    in_reply_to: str = "",
    references: str = "",
    cc_addr: str = "",
    reply_to: str = "",
    date_header: str = "Thu, 26 Nov 2026 10:00:00 +0000",
    attachments: list[tuple[str, str, bytes]] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = from_addr
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["To"] = to_addr
    if cc_addr:
        msg["Cc"] = cc_addr
    msg["Subject"] = subject
    msg["Date"] = date_header
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references

    if body_text is not None and body_html is not None:
        msg.set_content(body_text)
        msg.add_alternative(body_html, subtype="html")
    elif body_html is not None:
        msg.set_content(body_html, subtype="html")
    else:
        msg.set_content(body_text or "")

    for filename, mime, data in attachments or []:
        maintype, subtype = mime.split("/", 1) if "/" in mime else ("application", "octet-stream")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


class FakeIMAPConnection:
    """In-memory RFC-3501 / RFC-2177 IMAP mock supporting UIDVALIDITY, UID SEARCH/FETCH, and IDLE."""

    def __init__(
        self,
        mailbox: dict[int, bytes],
        *,
        uid_validity: int = 100,
        capabilities: tuple[str, ...] = ("IMAP4REV1", "IDLE"),
        on_idle: Any | None = None,
    ) -> None:
        self.mailbox = mailbox
        self.uid_validity = uid_validity
        self.capabilities = capabilities
        self._on_idle = on_idle
        self.logged_out = False
        self.idle_calls = 0

    def select(self, folder: str = "INBOX", readonly: bool = True) -> tuple[str, list[bytes]]:
        del folder, readonly
        return "OK", [str(len(self.mailbox)).encode("ascii")]

    def response(self, code: str) -> tuple[str, list[bytes | None]]:
        if code.upper() == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uid_validity).encode("ascii")]
        return code, [None]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.upper()
        if cmd == "SEARCH":
            criterion = str(args[-1])
            uids = sorted(self.mailbox.keys())
            if criterion.upper() == "ALL":
                return "OK", [" ".join(str(u) for u in uids).encode("ascii")]
            m = re.match(r"UID\s+(\d+):\*", criterion, re.IGNORECASE)
            if m:
                floor = int(m.group(1))
                matched = [u for u in uids if u >= floor]
                return "OK", [" ".join(str(u) for u in matched).encode("ascii")]
            return "OK", [b""]
        if cmd == "FETCH":
            uid_num = int(str(args[0]))
            raw = self.mailbox.get(uid_num)
            if raw is None:
                return "NO", []
            return "OK", [(b"1 (RFC822)", raw), b")"]
        return "BAD", []

    def idle_wait(self, *, timeout: float, stop_check: Any) -> bool:
        del timeout
        self.idle_calls += 1
        if self._on_idle is not None:
            return bool(self._on_idle(self, stop_check))
        return False

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"logged out"]


class FakeSMTPClient:
    """In-memory SMTP mock recording every sent RFC-5322 EmailMessage."""

    def __init__(self, sent_log: list[dict[str, Any]]) -> None:
        self.sent_log = sent_log
        self.closed = False

    def send_message(self, msg: EmailMessage, *, from_addr: str, to_addrs: list[str]) -> dict[str, Any]:
        self.sent_log.append(
            {
                "from_addr": from_addr,
                "to_addrs": list(to_addrs),
                "message": msg,
                "raw_bytes": msg.as_bytes(),
            }
        )
        return {}

    def quit(self) -> None:
        self.closed = True


@pytest.fixture
def make_raw_eml() -> Callable[..., bytes]:
    return build_raw_eml


@pytest.fixture
def fake_imap_cls() -> type[FakeIMAPConnection]:
    return FakeIMAPConnection


@pytest.fixture
def fake_smtp_cls() -> type[FakeSMTPClient]:
    return FakeSMTPClient


@pytest.fixture
def make_mail_account() -> Callable[..., MailAccountConfig]:
    def _factory(
        *,
        account_id: str = "main_box",
        email_address: str = "assistant@mybox.example",
        password: str = "secret",
        **kwargs: Any,
    ) -> MailAccountConfig:
        defaults: dict[str, Any] = {
            "id": account_id,
            "adapter": "imap_smtp",
            "email_address": email_address,
            "imap_host": "imap.example.com",
            "smtp_host": "smtp.example.com",
            "password": password,
        }
        defaults.update(kwargs)
        return MailAccountConfig(**defaults)

    return _factory
