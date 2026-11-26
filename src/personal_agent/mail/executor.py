from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime

from ..daemon.models import ApprovalRecord
from ..daemon.store import _is_expired, _now_utc
from .adapters import GmailApiMailAdapter, ImapSmtpMailAdapter, MailAdapter
from .models import MailConfig, MailError, OutboundEmailDraft, RawInboundMessage
from .store import MailStore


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
        adapters: Mapping[str, MailAdapter],
        *,
        mail_store: MailStore | None = None,
    ) -> None:
        self.adapters = dict(adapters)
        self.mail_store = mail_store

    async def execute(self, approval: ApprovalRecord, *, now: datetime | None = None) -> str:
        if approval.expires_at and _is_expired(approval.expires_at, _now_utc(now)):
            raise MailError(
                f"Refusing to send expired mail_send approval {approval.id} (expired at {approval.expires_at})."
            )
        draft = OutboundEmailDraft.model_validate(approval.payload)
        adapter = self.adapters.get(draft.account_id)
        if adapter is None:
            raise MailError(
                f"No active MailAdapter registered for account_id='{draft.account_id}'. "
                f"Check ~/.personal-agent/mail.json."
            )

        receipt, raw_eml = await adapter.send_email(draft)

        # Record outbound sent copy in MailStore so the conversation thread stays complete
        if self.mail_store is not None:
            raw_sent = RawInboundMessage(
                account_id=draft.account_id,
                provider_msg_id=receipt.rfc_message_id,
                raw_eml=raw_eml,
                provider_thread_id=draft.provider_thread_id,
                folder="Sent",
                received_at=receipt.sent_at,
            )
            await asyncio.to_thread(self.mail_store.ingest_raw_email, raw_sent, is_outbound=True)

        recips = ", ".join(receipt.recipients)
        return f"Sent email via '{draft.account_id}' to [{recips}] (message_id={receipt.rfc_message_id})"
