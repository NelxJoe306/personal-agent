from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pi_python import tool

from ..daemon.store import DaemonStore
from ..permissions import PermissionGate
from .models import MailConfig, OutboundEmailDraft, validate_email_address_list
from .sanitizer import wrap_untrusted_email_data
from .store import MailStore


def _split_csv_addrs(raw: str) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
    return tuple(parts)


def create_mail_tools(
    mail_store: MailStore,
    daemon_store: DaemonStore,
    *,
    mail_config: MailConfig | None = None,
    mail_config_getter: Callable[[], MailConfig] | None = None,
    permission_gate: PermissionGate | None = None,
    include_drafts: bool = True,
    session_id_getter: Callable[[], str] | None = None,
) -> list[Any]:
    """Create L0 read-only mail tools and L1 mandatory-approval outbound draft tools (NEVER direct send)."""
    default_cfg = mail_config or MailConfig()

    def _cfg() -> MailConfig:
        return mail_config_getter() if mail_config_getter is not None else default_cfg

    @tool
    async def search_emails(query: str, account_id: str = "", limit: int = 10) -> str:
        """Search synced emails using FTS5 over sanitized plain text (read-only L0; returns untrusted email data)."""
        if permission_gate is not None:
            await permission_gate.authorize("search_emails", "read-only", {"query": query[:120], "account_id": account_id})

        def _query() -> list[dict[str, Any]]:
            msgs = mail_store.search_messages(query, account_id=account_id, limit=max(1, min(limit, 30)))
            out: list[dict[str, Any]] = []
            for m in msgs:
                dig = mail_store.get_digest(m.id)
                out.append(
                    {
                        "message_id": m.id,
                        "thread_id": m.thread_id,
                        "account_id": m.account_id,
                        "from": m.from_addr,
                        "to": list(m.to_addrs),
                        "subject": m.subject,
                        "received_at": m.received_at,
                        "is_outbound": m.is_outbound,
                        "has_attachments": m.has_attachments,
                        "snippet": m.snippet,
                        "digest": (
                            {
                                "summary": dig.one_line_summary,
                                "importance": dig.importance,
                                "needs_action": dig.needs_action,
                            }
                            if dig is not None
                            else None
                        ),
                    }
                )
            return out

        rows = await asyncio.to_thread(_query)
        if not rows:
            return "No matching emails found."
        return wrap_untrusted_email_data(rows, max_chars=_cfg().max_body_inject_chars)

    @tool
    async def get_email(message_id: str, include_thread: bool = False) -> str:
        """Read one sanitized email (and optional thread context) by message_id (read-only L0; attachments are metadata-only)."""
        clean_id = message_id.strip()
        if permission_gate is not None:
            await permission_gate.authorize("get_email", "read-only", {"message_id": clean_id})

        def _fetch() -> dict[str, Any] | None:
            msg = mail_store.get_message(clean_id)
            if msg is None:
                return None
            body = mail_store.get_message_body(msg.id, max_chars=_cfg().max_body_inject_chars)
            dig = mail_store.get_digest(msg.id)
            data: dict[str, Any] = {
                "message_id": msg.id,
                "thread_id": msg.thread_id,
                "account_id": msg.account_id,
                "rfc_message_id": msg.rfc_message_id,
                "in_reply_to": msg.in_reply_to,
                "from": msg.from_addr,
                "reply_to": list(msg.reply_to_addrs),
                "to": list(msg.to_addrs),
                "cc": list(msg.cc_addrs),
                "subject": msg.subject,
                "received_at": msg.received_at,
                "is_outbound": msg.is_outbound,
                "body_text": body,
                "attachments": [
                    {
                        "id": a.id,
                        "filename": a.filename,
                        "mime": a.mime,
                        "size": a.size,
                        "artifact_id": a.artifact_id,
                        "sha256": a.sha256,
                    }
                    for a in msg.attachments
                ],
                "digest": dig.model_dump() if dig is not None else None,
            }
            if include_thread:
                thread_msgs = mail_store.get_thread_messages(msg.thread_id, limit=20)
                data["thread_messages"] = [
                    {
                        "message_id": tm.id,
                        "from": tm.from_addr,
                        "subject": tm.subject,
                        "received_at": tm.received_at,
                        "is_outbound": tm.is_outbound,
                        "snippet": tm.snippet,
                    }
                    for tm in thread_msgs
                ]
            return data

        detail = await asyncio.to_thread(_fetch)
        if detail is None:
            return f"Email not found: {clean_id}"
        return wrap_untrusted_email_data(detail, max_chars=_cfg().max_body_inject_chars + 2000)

    @tool
    async def list_threads(account_id: str = "", status: str = "open", limit: int = 15) -> str:
        """List recent email threads with participants and latest message timestamps (read-only L0)."""
        if permission_gate is not None:
            await permission_gate.authorize("list_threads", "read-only", {"account_id": account_id, "status": status})

        def _list() -> list[dict[str, Any]]:
            threads = mail_store.list_threads(account_id=account_id, status=status, limit=max(1, min(limit, 50)))
            return [
                {
                    "thread_id": t.id,
                    "account_id": t.account_id,
                    "subject_norm": t.subject_norm,
                    "participants": list(t.participants),
                    "message_count": t.message_count,
                    "last_at": t.last_at,
                    "status": t.status,
                }
                for t in threads
            ]

        rows = await asyncio.to_thread(_list)
        if not rows:
            return "No email threads found."
        return wrap_untrusted_email_data(rows, max_chars=_cfg().max_body_inject_chars)

    setattr(search_emails, "permission_tier", "read-only")
    setattr(get_email, "permission_tier", "read-only")
    setattr(list_threads, "permission_tier", "read-only")
    tools: list[Any] = [search_emails, get_email, list_threads]

    if not include_drafts:
        return tools

    @tool
    async def send_email(
        to: str,
        subject: str,
        body: str,
        account_id: str = "",
        cc: str = "",
    ) -> str:
        """Queue a new outbound email draft into pending_approvals (L1 approval gate; NEVER sends without human /approve yes)."""
        cfg = _cfg()
        account = cfg.get_account(account_id)
        resolved_account_id = account.id if account is not None else account_id.strip()
        if not resolved_account_id:
            raise ValueError("No mail account configured in ~/.personal-agent/mail.json and no account_id provided.")

        draft = OutboundEmailDraft(
            account_id=resolved_account_id,
            to_addrs=validate_email_address_list(_split_csv_addrs(to), field_name="to"),
            cc_addrs=validate_email_address_list(_split_csv_addrs(cc), field_name="cc"),
            subject=subject,
            body_text=body,
        )
        if permission_gate is not None:
            await permission_gate.authorize(
                "send_email",
                "session-state",
                {"account_id": draft.account_id, "to": ", ".join(draft.to_addrs), "subject": draft.subject[:120]},
            )

        expires_at = (datetime.now(UTC) + timedelta(hours=cfg.draft_ttl_hours)).isoformat(timespec="seconds")
        sid = session_id_getter() if session_id_getter is not None else ""
        cc_part = f" | Cc: {', '.join(draft.cc_addrs)}" if draft.cc_addrs else ""
        body_preview = draft.body_text[:400]
        if len(draft.body_text) > 400:
            body_preview += f"... (+{len(draft.body_text) - 400} chars; inspect full body via /approve show)"
        summary = f"To: {', '.join(draft.to_addrs)}{cc_part} | Subject: {draft.subject}\n{body_preview}"
        rec, _created = await asyncio.to_thread(
            daemon_store.create_approval,
            kind="mail_send",
            title=f"Send email: {draft.subject}"[:200],
            summary=summary,
            payload=draft.model_dump(mode="json"),
            session_id=sid,
            expires_at=expires_at,
        )
        return json.dumps(
            {
                "status": "pending_approval",
                "approval_id": rec.id,
                "expires_at": rec.expires_at,
                "account_id": draft.account_id,
                "to": list(draft.to_addrs),
                "cc": list(draft.cc_addrs),
                "subject": draft.subject,
                "body_chars": len(draft.body_text),
                "next_step": f"User must review (`/approve show {rec.id}`) and run `/approve yes {rec.id}` (or `/approve no {rec.id}`) to send.",
            },
            ensure_ascii=False,
            indent=2,
        )

    @tool
    async def reply_email(
        message_id: str,
        body: str,
        reply_all: bool = False,
    ) -> str:
        """Queue a threaded email reply draft (with In-Reply-To & References) into pending_approvals (L1 approval gate; NEVER sends directly)."""
        clean_id = message_id.strip()
        orig = await asyncio.to_thread(mail_store.get_message, clean_id)
        if orig is None:
            raise KeyError(f"Original email not found: {clean_id}")

        cfg = _cfg()
        account = cfg.get_account(orig.account_id)
        own_lower = account.email_address.lower() if account is not None else ""

        to_list: list[str] = []
        # RFC-5322: prefer explicit Reply-To header addresses over From when replying
        for addr in orig.reply_to_addrs:
            if addr and addr.lower() != own_lower and addr.lower() not in {x.lower() for x in to_list}:
                to_list.append(addr)
        if not to_list:
            if orig.from_addr and orig.from_addr.lower() != own_lower:
                to_list.append(orig.from_addr)
            elif orig.to_addrs:
                to_list.extend(orig.to_addrs)
        if not to_list:
            raise ValueError(f"Cannot infer reply recipient for message {clean_id}.")

        cc_list: list[str] = []
        if reply_all:
            seen_lower = {a.lower() for a in to_list}
            if own_lower:
                seen_lower.add(own_lower)
            for addr in [*orig.to_addrs, *orig.cc_addrs]:
                if addr.lower() not in seen_lower:
                    seen_lower.add(addr.lower())
                    cc_list.append(addr)

        subj = orig.subject.strip() or "(no subject)"
        reply_subject = subj if subj.lower().startswith("re:") else f"Re: {subj}"

        refs = list(orig.references)
        if orig.rfc_message_id and orig.rfc_message_id not in refs:
            refs.append(orig.rfc_message_id)

        draft = OutboundEmailDraft(
            account_id=orig.account_id,
            to_addrs=tuple(to_list),
            cc_addrs=tuple(cc_list),
            subject=reply_subject,
            body_text=body,
            in_reply_to=orig.rfc_message_id,
            references=tuple(refs),
            reply_to_message_id=orig.id,
            provider_thread_id=orig.provider_thread_id,
        )
        if permission_gate is not None:
            await permission_gate.authorize(
                "reply_email",
                "session-state",
                {"message_id": orig.id, "to": ", ".join(draft.to_addrs), "subject": draft.subject[:120]},
            )

        expires_at = (datetime.now(UTC) + timedelta(hours=cfg.draft_ttl_hours)).isoformat(timespec="seconds")
        sid = session_id_getter() if session_id_getter is not None else ""
        cc_part = f" | Cc: {', '.join(draft.cc_addrs)}" if draft.cc_addrs else ""
        body_preview = draft.body_text[:400]
        if len(draft.body_text) > 400:
            body_preview += f"... (+{len(draft.body_text) - 400} chars; inspect full body via /approve show)"
        summary = (
            f"Reply to {orig.id} | To: {', '.join(draft.to_addrs)}{cc_part} | Subject: {draft.subject}\n"
            f"{body_preview}"
        )
        rec, _created = await asyncio.to_thread(
            daemon_store.create_approval,
            kind="mail_send",
            title=f"Reply email: {draft.subject}"[:200],
            summary=summary,
            payload=draft.model_dump(mode="json"),
            session_id=sid,
            expires_at=expires_at,
        )
        return json.dumps(
            {
                "status": "pending_approval",
                "approval_id": rec.id,
                "expires_at": rec.expires_at,
                "reply_to_message_id": orig.id,
                "in_reply_to": draft.in_reply_to,
                "references": list(draft.references),
                "to": list(draft.to_addrs),
                "cc": list(draft.cc_addrs),
                "subject": draft.subject,
                "body_chars": len(draft.body_text),
                "next_step": f"User must review (`/approve show {rec.id}`) and run `/approve yes {rec.id}` (or `/approve no {rec.id}`) to send.",
            },
            ensure_ascii=False,
            indent=2,
        )

    setattr(send_email, "permission_tier", "session-state")
    setattr(reply_email, "permission_tier", "session-state")
    tools.extend([send_email, reply_email])
    return tools
