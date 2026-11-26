from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime

from ..daemon.models import ApprovalRecord
from ..daemon.store import _is_expired, _now_utc
from .adapters import GmailApiMailAdapter, ImapSmtpMailAdapter, MailAdapter
from .models import MailConfig, MailError, OutboundEmailDraft, RawInboundMessage
from .store import MailStore

logger = logging.getLogger(__name__)


def build_mail_adapters_from_config(config: MailConfig) -> dict[str, MailAdapter]:
    """Instantiate configured mail adapters keyed by account_id."""
    adapters: dict[str, MailAdapter] = {}
    for acc in config.accounts:
        if not acc.enabled:
            continue
        if acc.adapter == "imap_smtp":
            adapters[acc.id] = ImapSmtpMailAdapter(acc)
        elif acc.adapter == "gmail_api":
            adapters[acc.id] = GmailApiMailAdapter(acc)
    return adapters


class MailSendApprovalExecutor:
    """Built-in ApprovalExecutor for `mail_send`: sends email ONLY after explicit human `/approve yes`."""

    kind = "mail_send"

    def __init__(
        self,
        adapters: Mapping[str, MailAdapter] | None = None,
        *,
        adapters_getter: Callable[[], Mapping[str, MailAdapter]] | None = None,
        mail_store: MailStore | None = None,
    ) -> None:
        self.adapters = dict(adapters or {})
        self._adapters_getter = adapters_getter
        self.mail_store = mail_store

    def _resolve_adapters(self) -> Mapping[str, MailAdapter]:
        if self._adapters_getter is not None:
            return self._adapters_getter()
        return self.adapters

    async def execute(self, approval: ApprovalRecord, *, now: datetime | None = None) -> str:
        if approval.expires_at and _is_expired(approval.expires_at, _now_utc(now)):
            raise MailError(
                f"Refusing to send expired mail_send approval {approval.id} (expired at {approval.expires_at})."
            )
        draft = OutboundEmailDraft.model_validate(approval.payload)
        adapter = self._resolve_adapters().get(draft.account_id)
        if adapter is None:
            raise MailError(
                f"No active MailAdapter registered for account_id='{draft.account_id}'. "
                f"Check ~/.personal-agent/mail.json."
            )

        receipt, raw_eml = await adapter.send_email(draft)

        # Post-send archival is best-effort: once SMTP already accepted the message, NEVER mark the
        # approval as FAILED (which could mislead the user into resending a duplicate email).
        archive_warning = ""
        if self.mail_store is not None:
            raw_sent = RawInboundMessage(
                account_id=draft.account_id,
                provider_msg_id=receipt.rfc_message_id,
                raw_eml=raw_eml,
                provider_thread_id=draft.provider_thread_id,
                folder="Sent",
                received_at=receipt.sent_at,
            )
            try:
                await asyncio.to_thread(self.mail_store.ingest_raw_email, raw_sent, is_outbound=True)
            except Exception as exc:
                logger.warning(
                    "Sent email %s via '%s' succeeded, but local Sent archival failed: %s",
                    receipt.rfc_message_id,
                    draft.account_id,
                    exc,
                )
                archive_warning = f" (warning: local Sent archival failed: {type(exc).__name__}: {exc})"

        recips = ", ".join(receipt.recipients)
        return (
            f"Sent email via '{draft.account_id}' to [{recips}] "
            f"(message_id={receipt.rfc_message_id}){archive_warning}"
        )
