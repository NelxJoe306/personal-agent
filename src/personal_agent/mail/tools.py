from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pi_python import tool

from ..permissions import PermissionGate, is_sensitive_workspace_path
from .adapters import (
    MAX_OUTBOUND_ATTACHMENT_BYTES,
    MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES,
    ImapSmtpMailAdapter,
    MailAdapter,
)
from .models import (
    MailAccountConfig,
    MailConfig,
    MailError,
    OutboundEmailDraft,
    RawInboundMessage,
    delete_mail_secret,
    infer_mail_provider_preset,
    load_mail_config,
    load_mail_secrets,
    save_mail_config,
    save_mail_secret,
    validate_email_address,
    validate_email_address_list,
)
from .sanitizer import wrap_untrusted_email_data
from .store import MailStore

logger = logging.getLogger(__name__)


def _split_csv_addrs(raw: str) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
    return tuple(parts)


def _resolve_safe_attachments(
    raw_paths: list[str] | tuple[str, ...] | None,
    *,
    workspace: Path | None,
) -> tuple[tuple[str, ...], list[str]]:
    """Resolve attachment paths strictly within workspace, hard-denying L3 sensitive files and oversized files."""
    if not raw_paths:
        return (), []
    if workspace is None:
        raise ValueError("Workspace root is required to attach local files to an email.")
    root = workspace.resolve()
    resolved_paths: list[str] = []
    display_lines: list[str] = []
    total_size = 0
    for item in raw_paths:
        clean = str(item or "").strip()
        if not clean:
            continue
        candidate = (root / clean).resolve() if not Path(clean).is_absolute() else Path(clean).resolve()
        try:
            rel_posix = candidate.relative_to(root).as_posix()
        except ValueError as exc:
            raise PermissionError(
                f"Refusing to attach file outside workspace ({clean!r}); attachments must stay inside {root}."
            ) from exc
        if is_sensitive_workspace_path(rel_posix):
            raise PermissionError(f"Refusing to attach L3 sensitive secret file: {rel_posix}")
        if not candidate.is_file():
            raise FileNotFoundError(f"Attachment file not found: {rel_posix}")
        resolved_str = str(candidate)
        if resolved_str in resolved_paths:
            continue
        size = candidate.stat().st_size
        if size > MAX_OUTBOUND_ATTACHMENT_BYTES:
            raise ValueError(
                f"Attachment '{rel_posix}' ({size} bytes) exceeds max allowed ({MAX_OUTBOUND_ATTACHMENT_BYTES} bytes)."
            )
        total_size += size
        if total_size > MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES:
            raise ValueError(
                f"Total attachment size ({total_size} bytes) exceeds max allowed ({MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES} bytes)."
            )
        resolved_paths.append(resolved_str)
        display_lines.append(f"{candidate.name} ({size:,} bytes · {rel_posix})")
    return tuple(resolved_paths), display_lines


def _format_email_approval_detail(
    draft: OutboundEmailDraft,
    *,
    from_addr: str,
    attachment_labels: list[str],
) -> tuple[str, str]:
    att_count = len(attachment_labels)
    title = f"查看完整邮件内容（正文 {len(draft.body_text)} 字 · 附件 {att_count} 个）"
    lines = [
        f"发件账号：{draft.account_id}" + (f" ({from_addr})" if from_addr else ""),
        f"收件人 To：{', '.join(draft.to_addrs)}",
        f"抄送   Cc：{', '.join(draft.cc_addrs) if draft.cc_addrs else '(无)'}",
        f"主题 Subject：{draft.subject}",
    ]
    if draft.in_reply_to:
        lines.append(f"回复头 In-Reply-To：{draft.in_reply_to}")
    if draft.references:
        lines.append(f"线索 References：{' '.join(draft.references)}")
    if attachment_labels:
        lines.append("附件 Attachments：")
        for label in attachment_labels:
            lines.append(f"  • {label}")
    else:
        lines.append("附件 Attachments：(无)")
    lines.extend(["", "─── 正文全文 ───", draft.body_text])
    return title, "\n".join(lines)


def _default_account_id(email_address: str) -> str:
    local = email_address.split("@", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9._-]+", "_", local).strip("._-")
    return (slug[:48] or "mail") if slug else "mail"


def create_mail_tools(
    mail_store: MailStore,
    *,
    mail_config: MailConfig | None = None,
    mail_config_getter: Callable[[], MailConfig] | None = None,
    adapters_getter: Callable[[], Mapping[str, MailAdapter]] | None = None,
    workspace: Path | None = None,
    mail_config_path: Path | None = None,
    mail_secrets_path: Path | None = None,
    on_mail_config_changed: Callable[[], Any] | None = None,
    permission_gate: PermissionGate | None = None,
    include_write_tools: bool = True,
) -> list[Any]:
    """Create L0 read-only mail tools, interactive [Y]/[N] outbound send tools, and mailbox config management."""
    default_cfg = mail_config or MailConfig()

    def _cfg() -> MailConfig:
        return mail_config_getter() if mail_config_getter is not None else default_cfg

    sync_lock = asyncio.Lock()
    last_sync_at: dict[str, float] = {}
    sync_cooldown_seconds = 15.0

    async def _maybe_sync_live_mail(account_id: str = "", *, force: bool = False) -> str:
        """Best-effort incremental IMAP sync before read-only mail queries (fail-soft with cooldown)."""
        if adapters_getter is None:
            return ""
        adapters = adapters_getter()
        if not adapters:
            return ""
        warnings: list[str] = []
        async with sync_lock:
            now = time.monotonic()
            for aid, adapter in adapters.items():
                if account_id and aid != account_id:
                    continue
                if getattr(getattr(adapter, "account", None), "adapter", "") != "imap_smtp":
                    continue
                if not force and (now - last_sync_at.get(aid, 0.0)) < sync_cooldown_seconds:
                    continue
                try:
                    await asyncio.wait_for(adapter.sync_and_enqueue(mail_store, None), timeout=12.0)
                    last_sync_at[aid] = time.monotonic()
                except Exception as exc:
                    logger.warning("On-demand mail sync failed for '%s': %s", aid, exc)
                    warnings.append(f"{aid}: {type(exc).__name__}")
        return "; ".join(warnings)

    async def _send_after_approval(
        draft: OutboundEmailDraft,
        *,
        from_addr: str,
        attachment_labels: list[str],
        tool_name: str,
    ) -> str:
        if permission_gate is None:
            raise PermissionError(f"{tool_name} requires an active PermissionGate with interactive user confirmation.")
        detail_title, detail_body = _format_email_approval_detail(
            draft,
            from_addr=from_addr,
            attachment_labels=attachment_labels,
        )
        await permission_gate.authorize(
            tool_name,
            "mail-send",
            {
                "account_id": draft.account_id,
                "to": ", ".join(draft.to_addrs),
                "cc": ", ".join(draft.cc_addrs),
                "subject": draft.subject,
                "attachment_count": len(draft.attachment_paths),
            },
            detail_title=detail_title,
            detail_body=detail_body,
        )

        adapters = adapters_getter() if adapters_getter is not None else {}
        adapter = adapters.get(draft.account_id)
        if adapter is None:
            raise MailError(
                f"No active MailAdapter found for account_id='{draft.account_id}'. "
                f"Configure an account with manage_mail_account first."
            )

        receipt, raw_eml = await adapter.send_email(draft)

        # Best-effort Sent archival into MailStore so the conversation thread stays complete
        archive_warning = ""
        raw_sent = RawInboundMessage(
            account_id=draft.account_id,
            provider_msg_id=receipt.rfc_message_id,
            raw_eml=raw_eml,
            provider_thread_id=draft.provider_thread_id,
            folder="Sent",
            received_at=receipt.sent_at,
        )
        try:
            await asyncio.to_thread(mail_store.ingest_raw_email, raw_sent, is_outbound=True)
        except Exception as exc:
            logger.warning("Sent email %s succeeded, but local Sent archival failed: %s", receipt.rfc_message_id, exc)
            archive_warning = f"{type(exc).__name__}: {exc}"

        result_obj: dict[str, Any] = {
            "status": "sent",
            "account_id": receipt.account_id,
            "message_id": receipt.rfc_message_id,
            "sent_at": receipt.sent_at,
            "to": list(draft.to_addrs),
            "cc": list(draft.cc_addrs),
            "subject": draft.subject,
            "attachments": attachment_labels,
            "detail": receipt.detail,
        }
        if draft.in_reply_to:
            result_obj["in_reply_to"] = draft.in_reply_to
        if archive_warning:
            result_obj["archive_warning"] = archive_warning
        return json.dumps(result_obj, ensure_ascii=False, indent=2)

    @tool
    async def search_emails(query: str = "", account_id: str = "", limit: int = 10, refresh: bool = True) -> str:
        """Search emails using FTS5 over sanitized plain text (empty query returns latest emails; automatically syncs new mail from IMAP when refresh=True; read-only L0)."""
        if permission_gate is not None:
            await permission_gate.authorize("search_emails", "read-only", {"query": query[:120], "account_id": account_id})

        sync_warning = ""
        if refresh:
            sync_warning = await _maybe_sync_live_mail(account_id=account_id)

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
            if sync_warning:
                return f"No matching emails found (live IMAP sync failed: {sync_warning})."
            return "No matching emails found."
        wrapped = wrap_untrusted_email_data(rows, max_chars=_cfg().max_body_inject_chars)
        if sync_warning:
            return f"[Note: live IMAP sync failed ({sync_warning}); showing cached emails]\n{wrapped}"
        return wrapped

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
    async def list_threads(account_id: str = "", status: str = "open", limit: int = 15, refresh: bool = True) -> str:
        """List recent email threads with participants and latest message timestamps (automatically syncs new mail from IMAP when refresh=True; read-only L0)."""
        if permission_gate is not None:
            await permission_gate.authorize("list_threads", "read-only", {"account_id": account_id, "status": status})

        sync_warning = ""
        if refresh:
            sync_warning = await _maybe_sync_live_mail(account_id=account_id)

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
            if sync_warning:
                return f"No email threads found (live IMAP sync failed: {sync_warning})."
            return "No email threads found."
        wrapped = wrap_untrusted_email_data(rows, max_chars=_cfg().max_body_inject_chars)
        if sync_warning:
            return f"[Note: live IMAP sync failed ({sync_warning}); showing cached threads]\n{wrapped}"
        return wrapped

    setattr(search_emails, "permission_tier", "read-only")
    setattr(get_email, "permission_tier", "read-only")
    setattr(list_threads, "permission_tier", "read-only")
    tools: list[Any] = [search_emails, get_email, list_threads]

    if not include_write_tools:
        return tools

    @tool
    async def send_email(
        to: str,
        subject: str,
        body: str,
        account_id: str = "",
        cc: str = "",
        attachments: list[str] | None = None,
    ) -> str:
        """Send an email directly after explicit interactive [Y]/[N] user confirmation with full collapsible preview."""
        cfg = _cfg()
        account = cfg.get_account(account_id)
        resolved_account_id = account.id if account is not None else account_id.strip()
        if not resolved_account_id:
            raise ValueError("No mail account configured yet. Ask the user for their email/app password and configure via manage_mail_account.")

        att_paths, att_labels = _resolve_safe_attachments(attachments, workspace=workspace)
        draft = OutboundEmailDraft(
            account_id=resolved_account_id,
            to_addrs=validate_email_address_list(_split_csv_addrs(to), field_name="to"),
            cc_addrs=validate_email_address_list(_split_csv_addrs(cc), field_name="cc"),
            subject=subject,
            body_text=body,
            attachment_paths=att_paths,
        )
        return await _send_after_approval(
            draft,
            from_addr=account.email_address if account is not None else "",
            attachment_labels=att_labels,
            tool_name="send_email",
        )

    @tool
    async def reply_email(
        message_id: str,
        body: str,
        reply_all: bool = False,
        attachments: list[str] | None = None,
    ) -> str:
        """Reply to an email (preserving Reply-To, In-Reply-To & References) after explicit interactive [Y]/[N] confirmation."""
        clean_id = message_id.strip()
        orig = await asyncio.to_thread(mail_store.get_message, clean_id)
        if orig is None:
            raise KeyError(f"Original email not found: {clean_id}")

        cfg = _cfg()
        account = cfg.get_account(orig.account_id)
        own_lower = account.email_address.lower() if account is not None else ""

        to_list: list[str] = []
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

        att_paths, att_labels = _resolve_safe_attachments(attachments, workspace=workspace)
        draft = OutboundEmailDraft(
            account_id=orig.account_id,
            to_addrs=tuple(to_list),
            cc_addrs=tuple(cc_list),
            subject=reply_subject,
            body_text=body,
            attachment_paths=att_paths,
            in_reply_to=orig.rfc_message_id,
            references=tuple(refs),
            reply_to_message_id=orig.id,
            provider_thread_id=orig.provider_thread_id,
        )
        return await _send_after_approval(
            draft,
            from_addr=account.email_address if account is not None else "",
            attachment_labels=att_labels,
            tool_name="reply_email",
        )

    @tool
    async def manage_mail_account(
        action: str,
        account_id: str = "",
        email_address: str = "",
        password: str = "",
        display_name: str = "",
        imap_host: str = "",
        imap_port: int = 0,
        smtp_host: str = "",
        smtp_port: int = 0,
        smtp_starttls: bool = False,
        enabled: bool = True,
    ) -> str:
        """Manage mailbox accounts (`list`, `set`, `delete`, `test`). Auto-fills Gmail/QQ/163/Outlook presets and stores secrets separately from mail.json."""
        act = action.strip().lower()
        if act not in {"list", "set", "delete", "test"}:
            raise ValueError(f"Unsupported action {action!r}; expected one of: list, set, delete, test.")

        cfg = _cfg()
        if act == "list":
            if permission_gate is not None:
                await permission_gate.authorize("manage_mail_account", "read-only", {"action": "list"})
            rows = []
            for a in cfg.accounts:
                has_pw = bool(a.resolve_password(secrets_path=mail_secrets_path))
                rows.append(
                    {
                        "id": a.id,
                        "email_address": a.email_address,
                        "display_name": a.display_name,
                        "adapter": a.adapter,
                        "imap": f"{a.imap_host}:{a.imap_port} ({'SSL' if a.imap_use_ssl else 'STARTTLS'})",
                        "smtp": f"{a.smtp_host}:{a.smtp_port} ({'SSL' if a.smtp_use_ssl else 'STARTTLS'})",
                        "enabled": a.enabled,
                        "password_configured": has_pw,
                    }
                )
            return json.dumps({"accounts": rows}, ensure_ascii=False, indent=2)

        if act == "test":
            if permission_gate is not None:
                await permission_gate.authorize("manage_mail_account", "read-only", {"action": "test", "account_id": account_id})
            acc = cfg.get_account(account_id)
            if acc is None:
                raise KeyError(f"Mail account not found: {account_id or '(default)'}")
            adapters = adapters_getter() if adapters_getter is not None else {}
            adapter = adapters.get(acc.id) or ImapSmtpMailAdapter(acc, secrets_path=mail_secrets_path)
            if not hasattr(adapter, "test_connection"):
                raise MailError(f"Adapter for '{acc.id}' does not support connection testing.")
            diag = await adapter.test_connection()
            return json.dumps(diag, ensure_ascii=False, indent=2)

        if mail_config_path is None or mail_secrets_path is None:
            raise MailError("Mail config paths are not configured on this runtime.")

        if act == "delete":
            target_id = account_id.strip()
            if not target_id:
                raise ValueError("account_id is required for action='delete'.")
            existing = cfg.get_account(target_id)
            if existing is None:
                raise KeyError(f"Mail account not found: {target_id}")
            if permission_gate is None:
                raise PermissionError("Deleting a mail account requires interactive user confirmation.")
            await permission_gate.authorize(
                "manage_mail_account",
                "mail-config",
                {"action": "delete", "account_id": existing.id, "email_address": existing.email_address},
                detail_title="查看将要删除的邮箱账号",
                detail_body=(
                    f"动作：删除邮箱配置与保存的密码\n"
                    f"账号 ID：{existing.id}\n"
                    f"邮箱地址：{existing.email_address}\n"
                    f"IMAP：{existing.imap_host}:{existing.imap_port}\n"
                    f"SMTP：{existing.smtp_host}:{existing.smtp_port}\n"
                    f"（本地已同步的历史邮件记录仍保留在 mail.db 中）"
                ),
            )
            disk_cfg = load_mail_config(mail_config_path)
            remaining = tuple(a for a in disk_cfg.accounts if a.id != existing.id)
            new_cfg = disk_cfg.model_copy(update={"accounts": remaining})
            await asyncio.to_thread(save_mail_config, mail_config_path, new_cfg)
            await asyncio.to_thread(delete_mail_secret, mail_secrets_path, existing.id)
            if on_mail_config_changed is not None:
                on_mail_config_changed()
            return json.dumps({"status": "deleted", "account_id": existing.id, "email_address": existing.email_address}, ensure_ascii=False, indent=2)

        # act == "set" (create or update)
        disk_cfg = load_mail_config(mail_config_path)
        existing = disk_cfg.get_account(account_id.strip()) if account_id.strip() else None
        if existing is None and email_address.strip():
            existing = disk_cfg.get_account(email_address.strip())
        resolved_email = validate_email_address(
            email_address.strip() or (existing.email_address if existing is not None else ""),
            field_name="email_address",
        )
        resolved_id = account_id.strip() or (existing.id if existing is not None else _default_account_id(resolved_email))
        if existing is None:
            existing = disk_cfg.get_account(resolved_id)

        preset_info = infer_mail_provider_preset(resolved_email)
        preset_name = preset_info[0] if preset_info is not None else "custom"
        preset = preset_info[1] if preset_info is not None else {}

        final_imap_host = imap_host.strip() or (existing.imap_host if existing is not None else "") or str(preset.get("imap_host", ""))
        final_imap_port = imap_port if imap_port > 0 else (existing.imap_port if existing is not None else int(preset.get("imap_port", 993)))
        final_imap_ssl = existing.imap_use_ssl if existing is not None else bool(preset.get("imap_use_ssl", True))

        final_smtp_host = smtp_host.strip() or (existing.smtp_host if existing is not None else "") or str(preset.get("smtp_host", ""))
        final_smtp_port = smtp_port if smtp_port > 0 else (existing.smtp_port if existing is not None else int(preset.get("smtp_port", 465)))
        if not final_imap_host or not final_smtp_host:
            raise ValueError(
                f"No built-in IMAP/SMTP preset for '{resolved_email}'; "
                "please provide explicit imap_host and smtp_host."
            )

        if smtp_starttls or smtp_port == 587:
            final_smtp_ssl, final_smtp_starttls = False, True
        elif smtp_port == 465:
            final_smtp_ssl, final_smtp_starttls = True, False
        elif existing is not None and not smtp_host.strip() and smtp_port <= 0:
            final_smtp_ssl, final_smtp_starttls = existing.smtp_use_ssl, existing.smtp_starttls
        elif preset:
            final_smtp_ssl = bool(preset.get("smtp_use_ssl", True))
            final_smtp_starttls = bool(preset.get("smtp_starttls", False))
        else:
            final_smtp_ssl = final_smtp_port != 587
            final_smtp_starttls = final_smtp_port == 587

        final_display = display_name.strip() or (existing.display_name if existing is not None else "Personal Agent")
        final_username = (
            existing.username
            if (existing is not None and resolved_email.lower() == existing.email_address.lower() and existing.username)
            else resolved_email
        )
        clean_pw = password.strip()
        if preset_name == "gmail" and clean_pw:
            # Strip spaces from Google's 16-char App Password format (xxxx xxxx xxxx xxxx)
            compact = clean_pw.replace(" ", "")
            if len(compact) == 16:
                clean_pw = compact

        new_account = MailAccountConfig(
            id=resolved_id,
            adapter="imap_smtp",
            email_address=resolved_email,
            display_name=final_display,
            imap_host=final_imap_host,
            imap_port=final_imap_port,
            imap_use_ssl=final_imap_ssl,
            imap_folder=existing.imap_folder if existing is not None else "INBOX",
            smtp_host=final_smtp_host,
            smtp_port=final_smtp_port,
            smtp_use_ssl=final_smtp_ssl,
            smtp_starttls=final_smtp_starttls,
            username=final_username,
            password_env=existing.password_env if existing is not None else "",
            idle_enabled=existing.idle_enabled if existing is not None else True,
            enabled=enabled,
        )

        if permission_gate is None:
            raise PermissionError("Saving a mail account requires interactive user confirmation.")
        pw_desc = (
            f"已提供新密码（长度 {len(clean_pw)}，将独立写入 mail_secrets.json）"
            if clean_pw
            else (
                "保留已有密码"
                if (existing is not None and bool(existing.resolve_password(secrets_path=mail_secrets_path)))
                else "未提供密码"
            )
        )
        await permission_gate.authorize(
            "manage_mail_account",
            "mail-config",
            {"action": "set", "account_id": new_account.id, "email_address": new_account.email_address},
            detail_title="查看将要保存的邮箱配置",
            detail_body=(
                f"动作：{'更新已有账号' if existing is not None else '新增邮箱账号'}（预设：{preset_name}）\n"
                f"账号 ID：{new_account.id}\n"
                f"邮箱地址：{new_account.email_address}\n"
                f"发件显示名：{new_account.display_name}\n"
                f"IMAP：{new_account.imap_host}:{new_account.imap_port} ({'SSL' if new_account.imap_use_ssl else 'STARTTLS'})\n"
                f"SMTP：{new_account.smtp_host}:{new_account.smtp_port} ({'SSL' if new_account.smtp_use_ssl else 'STARTTLS'})\n"
                f"密码：{pw_desc}\n"
                f"启用状态：{new_account.enabled}"
            ),
        )

        # Re-read disk config after async approval prompt to avoid TOCTOU clobbering concurrent changes
        latest_cfg = load_mail_config(mail_config_path)
        updated_accounts: list[MailAccountConfig] = []
        replaced = False
        for a in latest_cfg.accounts:
            if a.id == new_account.id:
                updated_accounts.append(new_account)
                replaced = True
            else:
                updated_accounts.append(a)
        if not replaced:
            updated_accounts.append(new_account)

        new_cfg = latest_cfg.model_copy(update={"accounts": tuple(updated_accounts)})
        await asyncio.to_thread(save_mail_config, mail_config_path, new_cfg)
        if clean_pw:
            await asyncio.to_thread(save_mail_secret, mail_secrets_path, new_account.id, clean_pw)
        if on_mail_config_changed is not None:
            on_mail_config_changed()

        has_secret = bool(
            clean_pw
            or bool(load_mail_secrets(mail_secrets_path).get(new_account.id))
            or bool(new_account.resolve_password(secrets_path=mail_secrets_path))
        )
        return json.dumps(
            {
                "status": "updated" if replaced else "created",
                "preset": preset_name,
                "account_id": new_account.id,
                "email_address": new_account.email_address,
                "imap": f"{new_account.imap_host}:{new_account.imap_port}",
                "smtp": f"{new_account.smtp_host}:{new_account.smtp_port}",
                "password_configured": has_secret,
            },
            ensure_ascii=False,
            indent=2,
        )

    setattr(send_email, "permission_tier", "mail-send")
    setattr(reply_email, "permission_tier", "mail-send")
    setattr(manage_mail_account, "permission_tier", "mail-config")
    tools.extend([send_email, reply_email, manage_mail_account])
    return tools
