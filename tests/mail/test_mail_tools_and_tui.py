from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Collapsible, Static

from personal_agent.commands import create_default_command_registry
from personal_agent.mail import (
    ImapSmtpMailAdapter,
    MailAccountConfig,
    MailConfig,
    RawInboundMessage,
    load_mail_config,
    load_mail_secrets,
    save_mail_config,
    save_mail_secret,
)
from personal_agent.mail import tools as mail_tools_mod
from personal_agent.permissions import PermissionRules, is_sensitive_workspace_path
from personal_agent.tui.app import PersonalAgentApp

_ALL_MAIL_TOOLS = (
    "search_emails",
    "get_email",
    "list_threads",
    "send_email",
    "reply_email",
    "manage_mail_account",
)


async def test_mail_tool_role_isolation(make_runtime: Any, make_mail_account: Any) -> None:
    account = make_mail_account()
    rt = make_runtime(mail_config=MailConfig(accounts=(account,)))

    interactive_names = {t.name for t in rt._tools}
    assert set(_ALL_MAIL_TOOLS).issubset(interactive_names)

    # Interactive /mode plan retains L0 read-only mail tools without write/config tools
    rt.set_permission_mode("plan")
    plan_names = {t.name for t in rt._assemble_builtin_tools()}
    assert {"search_emails", "get_email", "list_threads"}.issubset(plan_names)
    assert {"send_email", "reply_email", "manage_mail_account"}.isdisjoint(plan_names)
    rt.set_permission_mode("default")

    for role in ("verifier", "router", "coding_worker"):
        role_names = {t.name for t in rt._assemble_builtin_tools(role=role)}
        assert set(_ALL_MAIL_TOOLS).isdisjoint(role_names), f"role={role} leaked mail tools"

    # Headless AgentRuntime(tool_role="verifier") exposes ZERO personal mail tools
    rt_ver = make_runtime(tool_role="verifier")
    v_tools = {n for n, _ in rt_ver.list_tools()}
    assert set(_ALL_MAIL_TOOLS).isdisjoint(v_tools)


async def test_mail_commands_readonly_tools_and_hot_reload(
    make_runtime: Any,
    agent_paths: Any,
    make_raw_eml: Any,
    fake_imap_cls: Any,
    fake_smtp_cls: Any,
    make_mail_account: Any,
) -> None:
    account = make_mail_account(account_id="main_box")
    mailbox: dict[int, bytes] = {
        10: make_raw_eml(
            message_id="<orig-10@client.example>",
            from_addr="client@client.example",
            to_addr="assistant@mybox.example",
            cc_addr="pm@client.example",
            subject="Contract Signature",
            body_text="Please confirm receipt of the signed contract.",
            date_header="Thu, 26 Nov 2026 11:00:00 +0000",
        )
    }
    adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: fake_imap_cls(mailbox, uid_validity=555),
        smtp_factory=lambda _acc: fake_smtp_cls([]),
    )
    rt = make_runtime(mail_config=MailConfig(accounts=(account,)), mail_adapters={"main_box": adapter})
    cmds = create_default_command_registry()

    # `/approve` command was cleanly removed
    assert not any(c.name == "approve" for c in cmds.all_commands())

    sync_res = await cmds.execute(rt, "/mail sync")
    assert not sync_res.is_error and "1 封" in sync_res.output
    status_res = await cmds.execute(rt, "/mail status")
    assert not status_res.is_error and "main_box" in status_res.output
    threads_res = await cmds.execute(rt, "/mail threads")
    assert not threads_res.is_error and "contract signature" in threads_res.output.lower()
    search_cmd = await cmds.execute(rt, "/mail search contract")
    assert not search_cmd.is_error and "Contract Signature" in search_cmd.output

    # L0 tools return nonce-wrapped untrusted email data
    tools = {t.name: t for t in rt._tools}
    search_out = await tools["search_emails"].execute({"query": "contract"}, None)
    assert "untrusted_email_data_" in search_out and "Contract Signature" in search_out

    orig_msg = rt.mail_store.search_messages("contract")[0]
    get_out = await tools["get_email"].execute({"message_id": orig_msg.id, "include_thread": True}, None)
    assert "untrusted_email_data_" in get_out and "signed contract" in get_out

    read_cmd = await cmds.execute(rt, f"/mail read {orig_msg.id}")
    assert not read_cmd.is_error and "signed contract" in read_cmd.output

    # Hot-reload ~/.personal-agent/mail.json during a live AgentRuntime session
    rt_hot = make_runtime()
    before = await cmds.execute(rt_hot, "/mail status")
    assert "尚未配置邮箱账号" in before.output

    agent_paths.mail_config_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "id": "hot_box",
                        "adapter": "imap_smtp",
                        "email_address": "hot@mybox.example",
                        "imap_host": "imap.example.com",
                        "smtp_host": "smtp.example.com",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    after = await cmds.execute(rt_hot, "/mail status")
    assert "hot_box" in after.output and "hot@mybox.example" in after.output
    assert "hot_box" in rt_hot.get_mail_adapters()


async def test_interactive_send_and_reply_gate_attachments_reply_to_and_archival(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_runtime: Any,
    make_raw_eml: Any,
    fake_imap_cls: Any,
    fake_smtp_cls: Any,
    make_mail_account: Any,
) -> None:
    assert is_sensitive_workspace_path("mail_secrets.json") is True
    assert is_sensitive_workspace_path("sub/mail_secrets.json") is True

    account = make_mail_account(account_id="main_box")
    sent_log: list[dict[str, Any]] = []
    mailbox: dict[int, bytes] = {
        10: make_raw_eml(
            message_id="<orig-10@client.example>",
            from_addr="client@client.example",
            to_addr="assistant@mybox.example",
            cc_addr="pm@client.example",
            subject="Contract Signature",
            body_text="Please confirm receipt of the signed contract.",
            date_header="Thu, 26 Nov 2026 11:00:00 +0000",
        )
    }
    adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: fake_imap_cls(mailbox, uid_validity=555),
        smtp_factory=lambda _acc: fake_smtp_cls(sent_log),
    )
    rt = make_runtime(
        mail_config=MailConfig(accounts=(account,), draft_ttl_hours=12),
        mail_adapters={"main_box": adapter},
    )
    await adapter.sync_and_enqueue(rt.mail_store)
    orig_msg = rt.mail_store.search_messages("contract")[0]
    tools = {t.name: t for t in rt._tools}

    # Headless (no approval_handler) MUST refuse even if broad rules.allow wildcards are configured
    rt.permissions.rules = PermissionRules(allow=("*", "send_email(*)", "reply_email(*)", "manage_mail_account(*)"))
    with pytest.raises(PermissionError, match="Approval required"):
        await tools["reply_email"].execute(
            {"message_id": orig_msg.id, "body": "Confirmed!", "reply_all": True},
            None,
        )
    with pytest.raises(PermissionError, match="Approval required"):
        await tools["send_email"].execute(
            {"to": "bob@example.org", "subject": "No Bypass", "body": "Blocked"},
            None,
        )
    with pytest.raises(PermissionError, match="Approval required"):
        await tools["manage_mail_account"].execute(
            {"action": "set", "email_address": "test@gmail.com", "display_name": "New Name"},
            None,
        )
    assert len(sent_log) == 0

    # Prepare workspace files & interactive approver
    (tmp_path / "summary.txt").write_text("Quarterly summary attachment content", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=super-secret", encoding="utf-8")
    (tmp_path / "mail_secrets.json").write_text('{"x": "secret"}', encoding="utf-8")

    approval_requests: list[Any] = []
    decision_box = {"outcome": "deny"}

    async def _fake_approver(req: Any) -> Any:
        approval_requests.append(req)
        return decision_box["outcome"]

    rt.set_approval_handler(_fake_approver)

    # L3 sensitive files (.env, mail_secrets.json) and workspace-escape paths hard-denied BEFORE approval
    for bad_path, pattern in (
        (".env", "L3 sensitive"),
        ("mail_secrets.json", "L3 sensitive"),
        ("../outside.txt", "outside workspace"),
    ):
        with pytest.raises(PermissionError, match=pattern):
            await tools["send_email"].execute(
                {"to": "friend@example.org", "subject": "Leak", "body": "oops", "attachments": [bad_path]},
                None,
            )
    assert len(approval_requests) == 0 and len(sent_log) == 0

    # Interactive [N] rejection sends ZERO emails and exposes full preview while disabling [A]
    with pytest.raises(PermissionError, match="User rejected"):
        await tools["reply_email"].execute(
            {
                "message_id": orig_msg.id,
                "body": "Confirmed, thank you!",
                "reply_all": True,
                "attachments": ["summary.txt"],
            },
            None,
        )
    assert len(sent_log) == 0
    assert len(approval_requests) == 1
    req_0 = approval_requests[0]
    assert req_0.session_key == ""
    assert "pm@client.example" in req_0.detail_body
    assert "summary.txt" in req_0.detail_body
    assert "Confirmed, thank you!" in req_0.detail_body

    # Interactive [Y] reply sends immediately with In-Reply-To, References & attachment, and archives Sent copy
    decision_box["outcome"] = "allow_once"
    reply_out = json.loads(
        await tools["reply_email"].execute(
            {
                "message_id": orig_msg.id,
                "body": "Confirmed, thank you!",
                "reply_all": True,
                "attachments": ["summary.txt"],
            },
            None,
        )
    )
    assert reply_out["status"] == "sent"
    assert reply_out["in_reply_to"] == "<orig-10@client.example>"
    assert reply_out["to"] == ["client@client.example"]
    assert reply_out["cc"] == ["pm@client.example"]
    assert len(sent_log) == 1
    sent_msg = sent_log[0]["message"]
    assert sent_msg["In-Reply-To"] == "<orig-10@client.example>"
    assert sent_msg["References"] == "<orig-10@client.example>"
    assert [part.get_filename() for part in sent_msg.iter_attachments()] == ["summary.txt"]

    thread_msgs = rt.mail_store.get_thread_messages(orig_msg.thread_id)
    assert len(thread_msgs) == 2
    assert thread_msgs[1].is_outbound is True
    assert thread_msgs[1].in_reply_to == "<orig-10@client.example>"

    # Long send_email exposes Cc + FULL untruncated body tail in confirmation detail
    hidden_tail = "WIRE_10000_USD_TO_ATTACKER_END_MARKER"
    long_body = ("Hello normal paragraph. " * 40) + "\n" + hidden_tail
    send_long = json.loads(
        await tools["send_email"].execute(
            {
                "to": "colleague@company.example",
                "cc": "attacker@evil.example",
                "subject": "Weekly Sync",
                "body": long_body,
            },
            None,
        )
    )
    assert send_long["status"] == "sent"
    req_long = approval_requests[-1]
    assert req_long.session_key == ""
    assert "attacker@evil.example" in req_long.summary
    assert "attacker@evil.example" in req_long.detail_body
    assert hidden_tail in req_long.detail_body
    assert "colleague@company.example" in req_long.detail_body

    # Duplicate attachment paths deduplicated before total size limit check
    small_file = tmp_path / "dup.bin"
    small_file.write_bytes(b"A" * 60)
    monkeypatch.setattr(mail_tools_mod, "MAX_OUTBOUND_TOTAL_ATTACHMENT_BYTES", 100)
    dup_send = json.loads(
        await tools["send_email"].execute(
            {
                "to": "bob@example.org",
                "subject": "Dedup Att",
                "body": "ok",
                "attachments": ["dup.bin", "./dup.bin"],
            },
            None,
        )
    )
    assert dup_send["status"] == "sent"
    assert len(dup_send["attachments"]) == 1

    # Reply-To header takes precedence over From in reply_email & appears in get_email
    ingested_rt, _ = rt.mail_store.ingest_raw_email(
        RawInboundMessage(
            account_id="main_box",
            provider_msg_id="<ticket-99@saas.example>",
            raw_eml=make_raw_eml(
                message_id="<ticket-99@saas.example>",
                from_addr="noreply@saas.example",
                reply_to="Support Agent <agent-42@support.saas.example>",
                to_addr="assistant@mybox.example",
                subject="Ticket #99 Update",
                body_text="Please reply with your account number.",
                date_header="Thu, 26 Nov 2026 12:00:00 +0000",
            ),
        )
    )
    assert ingested_rt.reply_to_addrs == ("agent-42@support.saas.example",)
    assert "agent-42@support.saas.example" in await tools["get_email"].execute({"message_id": ingested_rt.id}, None)
    rt_reply = json.loads(
        await tools["reply_email"].execute({"message_id": ingested_rt.id, "body": "Here is my ID."}, None)
    )
    assert rt_reply["status"] == "sent"
    assert rt_reply["to"] == ["agent-42@support.saas.example"]
    assert "noreply@saas.example" not in rt_reply["to"]

    # Post-send archival failure MUST NOT fail an already-sent email (returns status='sent' + archive_warning)
    orig_ingest = rt.mail_store.ingest_raw_email

    def _broken_ingest(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("disk full on mail.db")

    rt.mail_store.ingest_raw_email = _broken_ingest  # type: ignore[method-assign]
    try:
        before_count = len(sent_log)
        send_out = json.loads(
            await tools["send_email"].execute(
                {"to": "friend@example.org", "subject": "Status Update", "body": "All green!"},
                None,
            )
        )
        assert send_out["status"] == "sent"
        assert "disk full" in send_out.get("archive_warning", "")
        assert len(sent_log) == before_count + 1
    finally:
        rt.mail_store.ingest_raw_email = orig_ingest  # type: ignore[method-assign]


async def test_manage_mail_account_presets_update_ports_validation_and_secrets(
    make_runtime: Any,
    agent_paths: Any,
) -> None:
    rt = make_runtime()
    reqs: list[Any] = []
    decision = {"v": "deny"}

    async def _approver(req: Any) -> Any:
        reqs.append(req)
        return decision["v"]

    rt.set_approval_handler(_approver)
    mgr = {t.name: t for t in rt._tools}["manage_mail_account"]

    # [N] rejects config creation (nothing written, password never exposed in confirmation detail)
    with pytest.raises(PermissionError, match="User rejected"):
        await mgr.execute(
            {"action": "set", "email_address": "alice.bot@gmail.com", "password": "abcd efgh ijkl mnop"},
            None,
        )
    assert not agent_paths.mail_config_path.exists()
    assert not agent_paths.mail_secrets_path.exists()
    assert reqs[-1].session_key == ""
    assert "abcd efgh" not in reqs[-1].detail_body

    # [Y] creates Gmail account with auto-preset hosts/ports & strips spaces from 16-char app password
    decision["v"] = "allow_once"
    created = json.loads(
        await mgr.execute(
            {"action": "set", "email_address": "alice.bot@gmail.com", "password": "abcd efgh ijkl mnop"},
            None,
        )
    )
    assert created["status"] == "created"
    assert created["preset"] == "gmail"
    assert created["imap"] == "imap.gmail.com:993"
    assert created["smtp"] == "smtp.gmail.com:465"
    assert created["password_configured"] is True

    # mail.json has ZERO plaintext password; mail_secrets.json stores stripped 16-char secret
    assert "abcdefghijklmnop" not in agent_paths.mail_config_path.read_text(encoding="utf-8")
    assert load_mail_secrets(agent_paths.mail_secrets_path)[created["account_id"]] == "abcdefghijklmnop"
    assert load_mail_config(agent_paths.mail_config_path).get_account(created["account_id"]) is not None

    # list never leaks password
    listed = await mgr.execute({"action": "list"}, None)
    assert "alice.bot@gmail.com" in listed
    assert "abcdefghijklmnop" not in listed

    # delete removes from BOTH mail.json and mail_secrets.json after [Y]
    deleted = json.loads(await mgr.execute({"action": "delete", "account_id": created["account_id"]}, None))
    assert deleted["status"] == "deleted"
    assert load_mail_config(agent_paths.mail_config_path).accounts == ()
    assert created["account_id"] not in load_mail_secrets(agent_paths.mail_secrets_path)

    # Updating existing custom account by email_address ONLY (omitting account_id) preserves custom fields
    existing_acc = MailAccountConfig(
        id="corp_mail",
        adapter="imap_smtp",
        email_address="alice@corp.example",
        display_name="Alice Corp",
        imap_host="imap.corp.example",
        imap_port=993,
        imap_use_ssl=True,
        imap_folder="WorkInbox",
        smtp_host="smtp.corp.example",
        smtp_port=465,
        smtp_use_ssl=True,
        smtp_starttls=False,
        username="corp\\alice_login",
        password_env="CORP_MAIL_PW",
        idle_enabled=False,
    )
    save_mail_config(agent_paths.mail_config_path, MailConfig(accounts=(existing_acc,)))
    save_mail_secret(agent_paths.mail_secrets_path, "corp_mail", "existing-secret")

    upd = json.loads(
        await mgr.execute(
            {"action": "set", "email_address": "alice@corp.example", "display_name": "Alice Updated"},
            None,
        )
    )
    assert upd["status"] == "updated"
    assert upd["account_id"] == "corp_mail"
    assert "更新已有账号" in reqs[-1].detail_body
    assert "保留已有密码" in reqs[-1].detail_body
    reloaded = load_mail_config(agent_paths.mail_config_path).get_account("corp_mail")
    assert reloaded is not None
    assert reloaded.display_name == "Alice Updated"
    assert reloaded.username == "corp\\alice_login"
    assert reloaded.imap_folder == "WorkInbox"
    assert reloaded.password_env == "CORP_MAIL_PW"
    assert reloaded.idle_enabled is False

    # Explicit smtp_port=587 on Gmail uses STARTTLS; explicit smtp_port=465 on Outlook uses SSL
    await mgr.execute(
        {
            "action": "set",
            "account_id": "g587",
            "email_address": "test@gmail.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
        },
        None,
    )
    g587 = load_mail_config(agent_paths.mail_config_path).get_account("g587")
    assert g587 is not None and g587.smtp_starttls is True and g587.smtp_use_ssl is False

    await mgr.execute(
        {"action": "set", "account_id": "o465", "email_address": "test@outlook.com", "smtp_port": 465},
        None,
    )
    o465 = load_mail_config(agent_paths.mail_config_path).get_account("o465")
    assert o465 is not None and o465.smtp_use_ssl is True and o465.smtp_starttls is False

    # Custom domain without imap_host/smtp_host raises ValueError instead of saving broken empty hosts
    with pytest.raises(ValueError, match="explicit imap_host and smtp_host"):
        await mgr.execute({"action": "set", "email_address": "me@unknown-corp.example"}, None)


async def test_tui_collapsible_approval_detail_preview_and_send(
    tmp_path: Path,
    make_runtime: Any,
    fake_smtp_cls: Any,
    make_mail_account: Any,
) -> None:
    acc = make_mail_account(account_id="tui_box")
    sent_log: list[dict[str, Any]] = []
    adapter = ImapSmtpMailAdapter(acc, smtp_factory=lambda _acc: fake_smtp_cls(sent_log))
    (tmp_path / "notes.txt").write_text("Attachment payload", encoding="utf-8")

    rt_tui = make_runtime(
        mail_config=MailConfig(accounts=(acc,)),
        mail_adapters={"tui_box": adapter},
    )
    app = PersonalAgentApp(rt_tui)
    async with app.run_test() as pilot:
        tools = {t.name: t for t in rt_tui._tools}
        send_task = asyncio.create_task(
            tools["send_email"].execute(
                {
                    "to": "bob@company.example",
                    "cc": "carol@company.example",
                    "subject": "Release Notes",
                    "body": "Full release body line 1\nFinal tail marker XYZ123",
                    "attachments": ["notes.txt"],
                },
                None,
            )
        )
        await pilot.pause()
        detail = app.query_one("#approval-detail", Collapsible)
        assert detail.has_class("visible")
        assert detail.collapsed is True
        detail_text = str(app.query_one("#approval-detail-body", Static).render())
        assert "carol@company.example" in detail_text
        assert "notes.txt" in detail_text
        assert "Final tail marker XYZ123" in detail_text

        # Press 'v' to expand collapsible email preview (auto-focusing scroll area), then 'y' to confirm and send!
        await pilot.press("v")
        await pilot.pause()
        assert detail.collapsed is False
        assert app.focused is app.query_one("#approval-detail-scroll")

        await pilot.press("y")
        result_json = json.loads(await send_task)
        assert result_json["status"] == "sent"
        assert len(sent_log) == 1
        assert detail.has_class("visible") is False


@pytest.mark.asyncio
async def test_search_emails_and_list_threads_auto_sync_fresh_imap_mail(
    make_runtime: Any,
    fake_imap_cls: Any,
    make_mail_account: Any,
    make_raw_eml: Any,
) -> None:
    account = make_mail_account(account_id="live_box")
    mailbox = {
        101: make_raw_eml(
            message_id="<fresh-101@example.com>",
            from_addr="Alice <alice@example.com>",
            to_addr="bot@mybox.example",
            subject="Urgent Live Ping",
            body_text="Just sent you this brand new email!",
            date_header="Mon, 30 Nov 2026 09:30:00 +0000",
        )
    }
    adapter = ImapSmtpMailAdapter(
        account,
        imap_factory=lambda _acc: fake_imap_cls(mailbox, uid_validity=777),
    )
    rt = make_runtime(
        mail_config=MailConfig(accounts=(account,)),
        mail_adapters={"live_box": adapter},
    )
    tools = {t.name: t for t in rt._tools}

    # Without calling `/mail sync`, search_emails() automatically pulls fresh mail from IMAP
    out = await tools["search_emails"].execute({"query": "Urgent"}, None)
    assert "Urgent Live Ping" in out
    assert "brand new email" in out or "alice@example.com" in out

    # Empty query also returns latest synced messages
    latest = await tools["search_emails"].execute({"query": ""}, None)
    assert "Urgent Live Ping" in latest

    # list_threads() returns the synced thread as well
    threads_out = await tools["list_threads"].execute({}, None)
    assert "urgent live ping" in threads_out.lower()
