from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ModelEvent, ScriptedProvider
from starlette.testclient import TestClient

from personal_agent.daemon import (
    DaemonStore,
    NotificationRecord,
    WakeupCoordinator,
)
from personal_agent.daemon.notifiers import DeliveryResult
from personal_agent.feeds import (
    BriefingJobConfig,
    BriefingScheduler,
    FeedSourceConfig,
    FeedsConfig,
    FeedsStore,
    compute_briefing_slot,
    normalize_feed_url,
    parse_json_feed,
    parse_rss_or_atom,
    save_feeds_config,
    slugify_source_id,
    sync_all_feeds,
    upsert_briefing_job,
)
from personal_agent.mail.models import MailAccountConfig, MailMessageRecord
from personal_agent.mail.store import MailStore
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.server import ServerConfig, create_server_app
from personal_agent.storage.blobs import LocalBlobStore

SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Tech News</title>
    <item>
      <guid>hn-101</guid>
      <title>SQLite FTS5 Deep Dive</title>
      <link>https://example.com/fts5</link>
      <description>&lt;p&gt;Fast &lt;b&gt;local&lt;/b&gt; search.&lt;/p&gt;</description>
      <pubDate>Thu, 10 Dec 2026 01:00:00 GMT</pubDate>
    </item>
    <item>
      <guid>hn-102</guid>
      <title>Agent Harness Benchmarks</title>
      <link>https://example.com/harness</link>
      <description>Eval notes.</description>
      <pubDate>Thu, 10 Dec 2026 02:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Releases</title>
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.0.0</id>
    <title>v2.0.0 Released</title>
    <link rel="alternate" href="https://github.com/acme/demo/releases/tag/v2.0.0"/>
    <updated>2026-12-10T03:00:00Z</updated>
    <summary>Major performance improvements.</summary>
  </entry>
</feed>
"""

SAMPLE_JSON_FEED = b"""{
  "version": "https://jsonfeed.org/version/1.1",
  "title": "JSON Blog",
  "items": [
    {
      "id": "jf-1",
      "title": "JSON Feed Item",
      "url": "https://example.org/jf-1",
      "summary": "Clean structured update.",
      "date_published": "2026-12-10T04:00:00Z"
    }
  ]
}"""


async def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class _RecordingNotifier:
    name = "test_recorder"

    def __init__(self) -> None:
        self.sent: list[NotificationRecord] = []

    async def send(self, notification: NotificationRecord) -> DeliveryResult:
        self.sent.append(notification)
        return DeliveryResult(channel=self.name, ok=True, detail="recorded")


class _FakeImapAdapter:
    def __init__(self, account_id: str, batches: list[list[MailMessageRecord]]) -> None:
        self.account = MailAccountConfig(
            id=account_id,
            adapter="imap_smtp",
            email_address=f"{account_id}@example.com",
            imap_host="imap.example.com",
            smtp_host="smtp.example.com",
        )
        self._batches = list(batches)
        self.sync_calls = 0

    @property
    def account_id(self) -> str:
        return self.account.id

    async def sync_and_enqueue(self, store: MailStore, enqueue: Any = None) -> list[MailMessageRecord]:
        del store, enqueue
        self.sync_calls += 1
        if self._batches:
            return self._batches.pop(0)
        return []


def test_feed_parsers_normalize_github_and_reject_unsafe_xml() -> None:
    assert normalize_feed_url("github_releases", "anthropics/claude-code") == (
        "https://github.com/anthropics/claude-code/releases.atom"
    )
    assert normalize_feed_url("github_releases", "https://github.com/NelxJoe306/personal-agent/") == (
        "https://github.com/NelxJoe306/personal-agent/releases.atom"
    )

    rss_items = parse_rss_or_atom(SAMPLE_RSS, max_items=10)
    assert len(rss_items) == 2
    assert rss_items[0].title == "SQLite FTS5 Deep Dive"
    assert rss_items[0].link == "https://example.com/fts5"
    assert rss_items[0].summary == "Fast local search."

    atom_items = parse_rss_or_atom(SAMPLE_ATOM, max_items=10)
    assert len(atom_items) == 1
    assert atom_items[0].title == "v2.0.0 Released"
    assert atom_items[0].link == "https://github.com/acme/demo/releases/tag/v2.0.0"

    jf_items = parse_json_feed(SAMPLE_JSON_FEED, max_items=10)
    assert len(jf_items) == 1
    assert jf_items[0].title == "JSON Feed Item"

    # Reject XML DOCTYPE / ENTITY expansion (XXE / Billion Laughs defense)
    xxe_payload = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "boom">]><rss><channel></channel></rss>'
    with pytest.raises(ValueError, match="DOCTYPE or ENTITY"):
        parse_rss_or_atom(xxe_payload)


@pytest.mark.asyncio
async def test_sync_all_feeds_dedupes_conditional_304_and_blocks_ssrf(tmp_path: Path) -> None:
    store = FeedsStore(tmp_path / "feeds.db")
    request_headers: list[dict[str, str]] = []
    call_count = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        request_headers.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"etag-v1"':
            return httpx.Response(304, headers={"ETag": '"etag-v1"'})
        return httpx.Response(
            200,
            content=SAMPLE_RSS,
            headers={"Content-Type": "application/rss+xml", "ETag": '"etag-v1"'},
        )

    transport = httpx.MockTransport(_handler)
    cfg = FeedsConfig(
        sources=(
            FeedSourceConfig(id="hn", name="HN", kind="rss", url="https://example.com/feed.xml"),
            FeedSourceConfig(id="ssrf", name="Bad", kind="rss", url="http://127.0.0.1/secret.xml"),
        )
    )

    async def _dns(host: str, _port: int) -> list[str]:
        return ["127.0.0.1"] if host == "127.0.0.1" else ["93.184.216.34"]

    first = await sync_all_feeds(cfg, store, transport=transport, dns_resolver=_dns)
    assert first.sources_checked == 2
    assert len(first.new_items) == 2
    assert "ssrf" in first.errors and "SSRF blocked" in first.errors["ssrf"]
    assert call_count == 1  # SSRF blocked BEFORE hitting HTTP transport

    # Second sync sends If-None-Match -> 304 Not Modified -> 0 new items
    second = await sync_all_feeds(cfg, store, transport=transport, dns_resolver=_dns)
    assert len(second.new_items) == 0
    assert request_headers[-1].get("if-none-match") == '"etag-v1"'

    # HTTPS -> HTTP redirect downgrade must be rejected
    downgrade_transport = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"Location": "http://example.com/downgraded.xml"})
    )
    downgrade_cfg = FeedsConfig(
        sources=(FeedSourceConfig(id="dg", name="Downgrade", kind="rss", url="https://example.com/secure.xml"),)
    )
    dg_res = await sync_all_feeds(downgrade_cfg, store, transport=downgrade_transport, dns_resolver=_public_dns)
    assert "dg" in dg_res.errors and "downgrade" in dg_res.errors["dg"].lower()


@pytest.mark.asyncio
async def test_wakeup_daily_first_cooldown_zero_token_silence_and_delta_delivery(tmp_path: Path) -> None:
    daemon_store = DaemonStore(tmp_path / "daemon.db")
    mail_store = MailStore(tmp_path / "mail.db", blobs=LocalBlobStore(tmp_path / "blobs"))
    feeds_store = FeedsStore(tmp_path / "feeds.db")
    feeds_cfg_path = tmp_path / "feeds.json"

    save_feeds_config(
        feeds_cfg_path,
        FeedsConfig(
            daily_brief_enabled=True,
            cooldown_minutes=30,
            sources=(FeedSourceConfig(id="hn", name="HN", kind="rss", url="https://example.com/rss"),),
        ),
    )

    feed_payloads = [SAMPLE_RSS, SAMPLE_RSS, SAMPLE_ATOM]

    def _feed_handler(_request: httpx.Request) -> httpx.Response:
        body = feed_payloads.pop(0) if feed_payloads else SAMPLE_ATOM
        return httpx.Response(200, content=body, headers={"Content-Type": "application/xml"})

    mail_msg_1 = MailMessageRecord(
        id="mail_1",
        account_id="primary",
        provider_msg_id="uid-1",
        thread_id="thr_1",
        from_addr="alice@example.com",
        subject="PR Review Request",
        received_at="2026-12-10T01:30:00+00:00",
        snippet="Please review PR #57.",
    )
    fake_mail = _FakeImapAdapter("primary", batches=[[mail_msg_1], [], []])

    llm_prompts: list[str] = []

    class _CountingProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            del cancel
            prompt_text = "\n".join(str(getattr(m, "content", "")) for m in request.messages)
            llm_prompts.append(prompt_text)
            yield ModelEvent.done(AssistantMessage.text("汇总完成：1 封邮件 + 信息源更新。"))

    notifier = _RecordingNotifier()
    coord = WakeupCoordinator(
        daemon_store=daemon_store,
        mail_store=mail_store,
        feeds_store=feeds_store,
        feeds_config_path=feeds_cfg_path,
        get_mail_adapters=lambda: {"primary": fake_mail},  # type: ignore[dict-item]
        get_provider_and_model=lambda: (_CountingProvider(), "mock-brief-model"),
        get_target_session_id=lambda: "ses_chief",
        notifiers=[notifier],
        transport=httpx.MockTransport(_feed_handler),
        dns_resolver=_public_dns,
    )

    t0 = datetime(2026, 12, 10, 2, 0, 0, tzinfo=UTC)

    # 1. Daily first open -> full daily_brief with 1 LLM call wrapped in cryptographic untrusted boundary
    res1 = await coord.handle_wakeup("app_start", now=t0)
    assert res1.status == "delivered"
    assert res1.mode == "daily_brief"
    assert res1.new_emails == 1
    assert res1.new_feed_items == 2
    assert res1.llm_called is True
    assert len(llm_prompts) == 1
    assert "<untrusted_briefing_data_" in llm_prompts[0]
    assert len(notifier.sent) == 1
    assert notifier.sent[0].session_id == "ses_chief"

    # 2. Resume 10 minutes later (within 30m cooldown) -> skipped_cooldown, 0 mail syncs, 0 LLM calls
    res2 = await coord.handle_wakeup("resume", now=t0 + timedelta(minutes=10))
    assert res2.status == "skipped_cooldown"
    assert res2.mode == "delta"
    assert res2.llm_called is False
    assert fake_mail.sync_calls == 1
    assert len(llm_prompts) == 1

    # 3. Online 45 minutes later with NO new items -> quiet_no_updates, 0 LLM calls, 0 new notifications
    res3 = await coord.handle_wakeup("online", now=t0 + timedelta(minutes=45))
    assert res3.status == "quiet_no_updates"
    assert res3.mode == "delta"
    assert res3.llm_called is False
    assert fake_mail.sync_calls == 2
    assert len(llm_prompts) == 1
    assert len(notifier.sent) == 1

    # 4. Unlock 90 minutes later with 1 new Atom release item -> delivered delta in 1 LLM call
    res4 = await coord.handle_wakeup("unlock", now=t0 + timedelta(minutes=90))
    assert res4.status == "delivered"
    assert res4.mode == "delta"
    assert res4.new_feed_items == 1
    assert res4.llm_called is True
    assert len(llm_prompts) == 2
    assert len(notifier.sent) == 2


def test_feeds_and_lifecycle_wakeup_http_api(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=SAMPLE_ATOM, headers={"Content-Type": "application/atom+xml"})
    )
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("今日简报：acme/demo 发布 v2.0.0")]),
        model="mock-model",
        allow_shell=False,
        tool_role="chief_router",
        web_transport=transport,
        web_dns_resolver=_public_dns,
    )
    app = create_server_app(rt, config=ServerConfig(token="test-tok"), close_runtime_on_shutdown=True)
    headers = {"Authorization": "Bearer test-tok"}

    with TestClient(app) as client:
        # Unauthenticated rejected
        assert client.get("/api/feeds").status_code == 401
        assert client.post("/api/lifecycle/wakeup", json={"reason": "app_start"}).status_code == 401

        # Add GitHub Releases feed via owner/repo shorthand
        r_add = client.post(
            "/api/feeds/sources",
            headers=headers,
            json={"name": "Acme Demo", "kind": "github_releases", "url": "acme/demo"},
        )
        assert r_add.status_code == 200
        added = r_add.json()
        assert added["source"]["url"] == "https://github.com/acme/demo/releases.atom"
        assert len(added["sources"]) == 1

        # Reject invalid cooldown & invalid wakeup reason
        assert (
            client.patch("/api/feeds/settings", headers=headers, json={"cooldown_minutes": True}).status_code == 400
        )
        assert (
            client.patch("/api/feeds/settings", headers=headers, json={"cooldown_minutes": 45}).status_code == 200
        )
        assert (
            client.post("/api/lifecycle/wakeup", headers=headers, json={"reason": "bogus"}).status_code == 400
        )

        # First app_start wakeup -> delivers daily_brief into Piro-bot inbox & chat session
        r_wake1 = client.post("/api/lifecycle/wakeup", headers=headers, json={"reason": "app_start"})
        assert r_wake1.status_code == 200
        w1 = r_wake1.json()
        assert w1["status"] == "delivered"
        assert w1["mode"] == "daily_brief"
        assert w1["new_feed_items"] == 1
        assert w1["cooldown_minutes"] == 45

        # Immediate resume -> skipped_cooldown
        r_wake2 = client.post("/api/lifecycle/wakeup", headers=headers, json={"reason": "resume"})
        assert r_wake2.status_code == 200
        assert r_wake2.json()["status"] == "skipped_cooldown"

        # Delete source -> 200 then 404
        src_id = added["source"]["id"]
        assert client.delete(f"/api/feeds/sources/{src_id}", headers=headers).status_code == 200
        assert client.delete(f"/api/feeds/sources/{src_id}", headers=headers).status_code == 404


@pytest.mark.asyncio
async def test_manage_feeds_builtin_tool_on_chief_router(tmp_path: Path) -> None:
    import json as _json

    paths = AgentPaths(home=tmp_path / "pa-home")
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=SAMPLE_ATOM, headers={"Content-Type": "application/atom+xml"})
    )
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock-model",
        allow_shell=False,
        permission_mode="turbo",
        tool_role="chief_router",
        web_transport=transport,
        web_dns_resolver=_public_dns,
    )
    try:
        tool_names = {name for name, _ in rt.list_tools()}
        assert "manage_feeds" in tool_names
        manage_feeds = next(t for t in rt._tools if t.name == "manage_feeds")

        def _parse(res: Any) -> dict[str, Any]:
            txt = res if isinstance(res, str) else str(res.content[0].text)
            return _json.loads(txt)

        # Add GitHub releases source via shorthand
        added = _parse(
            await manage_feeds.execute(
                {"action": "add", "name": "Claude Code", "kind": "github_releases", "url": "anthropics/claude-code"},
                None,
            )
        )
        assert added["status"] == "saved"
        assert added["source"]["url"] == "https://github.com/anthropics/claude-code/releases.atom"
        sid = added["source"]["id"]

        # Sync immediately -> gets 1 Atom item
        synced = _parse(await manage_feeds.execute({"action": "sync"}, None))
        assert synced["sources_checked"] == 1
        assert synced["new_items_count"] == 1

        # List shows cached item & source
        listed = _parse(await manage_feeds.execute({"action": "list"}, None))
        assert len(listed["sources"]) == 1
        assert len(listed["recent_items"]) == 1

        # Toggle disabled & update settings
        toggled = _parse(await manage_feeds.execute({"action": "toggle", "source_id": sid}, None))
        assert toggled["source"]["enabled"] is False
        cfg_res = _parse(
            await manage_feeds.execute({"action": "settings", "daily_brief_enabled": False, "cooldown_minutes": 60}, None)
        )
        assert cfg_res["daily_brief_enabled"] is False
        assert cfg_res["cooldown_minutes"] == 60

        # Remove source
        removed = _parse(await manage_feeds.execute({"action": "remove", "source_id": sid}, None))
        assert removed["status"] == "deleted"
        assert removed["total_sources"] == 0

        # Natural-language briefing jobs via manage_feeds (including pure CJK names)
        saved_b = _parse(
            await manage_feeds.execute(
                {
                    "action": "save_briefing",
                    "name": "夹夹日报",
                    "schedule_kind": "daily",
                    "time_of_day": "08:00",
                    "content": "只用 jiajia.fun 的最新日报，原文完整推送",
                },
                None,
            )
        )
        assert saved_b["status"] == "saved"
        bid = saved_b["briefing"]["id"]
        assert bid.startswith("src-")

        # Edit existing briefing content by job_id
        edited_b = _parse(
            await manage_feeds.execute(
                {
                    "action": "save_briefing",
                    "job_id": bid,
                    "name": "夹夹日报",
                    "schedule_kind": "daily",
                    "time_of_day": "08:30",
                    "content": "只用 jiajia.fun 的最新日报，原文完整推送（增加重点标注）",
                },
                None,
            )
        )
        assert edited_b["briefing"]["time_of_day"] == "08:30"
        assert edited_b["total_briefings"] == 1

        listed_b = _parse(await manage_feeds.execute({"action": "list_briefings"}, None))
        assert len(listed_b["briefings"]) == 1
        assert "重点标注" in listed_b["briefings"][0]["content"]

        toggled_b = _parse(await manage_feeds.execute({"action": "toggle_briefing", "job_id": bid}, None))
        assert toggled_b["briefing"]["enabled"] is False

        del_b = _parse(await manage_feeds.execute({"action": "delete_briefing", "job_id": bid}, None))
        assert del_b["status"] == "deleted"
        assert del_b["total_briefings"] == 0
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_briefing_scheduler_slot_math_isolation_and_http_api(tmp_path: Path) -> None:
    # Mixed ASCII + CJK names must never collide (e.g. "AI 早报" vs "AI 周报")
    slug_daily = slugify_source_id("AI 早报")
    slug_weekly = slugify_source_id("AI 周报")
    assert slug_daily != slug_weekly
    assert slug_daily.startswith("ai-") and slug_weekly.startswith("ai-")
    assert slugify_source_id("Hacker News") == "hacker-news"

    daily_job = BriefingJobConfig(
        id="ai-daily",
        name="AI 早报",
        schedule_kind="daily",
        time_of_day="07:00",
        content="- OpenAI News\n- @poteto",
    )
    no_catchup_job = BriefingJobConfig(
        id="no-catchup",
        name="不补发早报",
        schedule_kind="daily",
        time_of_day="07:00",
        catch_up_on_wakeup=False,
        content="- OpenAI News",
    )
    weekly_job = BriefingJobConfig(
        id="ai-weekly",
        name="AI 周报",
        schedule_kind="weekly",
        weekday=0,  # Monday
        time_of_day="12:00",
        catch_up_on_wakeup=True,
        content="- The Batch\n- linux.do 热榜",
    )
    # 2026-12-07 is Monday
    mon_0659 = datetime(2026, 12, 7, 6, 59, tzinfo=UTC)
    mon_0703 = datetime(2026, 12, 7, 7, 3, tzinfo=UTC)
    mon_0705 = datetime(2026, 12, 7, 7, 5, tzinfo=UTC)
    mon_1205 = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
    mon_1400 = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)
    tue_0900 = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    assert compute_briefing_slot(daily_job, mon_0659) == ("2026-12-07", False)
    assert compute_briefing_slot(daily_job, mon_0705) == ("2026-12-07", True)
    # catch_up_on_wakeup=False: only due within 5m window [07:00..07:05], skipped at 14:00
    assert compute_briefing_slot(no_catchup_job, mon_0659) == ("2026-12-07", False)
    assert compute_briefing_slot(no_catchup_job, mon_0703) == ("2026-12-07", True)
    assert compute_briefing_slot(no_catchup_job, mon_1400) == ("2026-12-07", False)
    assert compute_briefing_slot(weekly_job, mon_0705)[1] is False
    assert compute_briefing_slot(weekly_job, mon_1205)[1] is True
    assert compute_briefing_slot(weekly_job, tue_0900)[1] is True  # missed Monday catch-up

    # Verify BriefingScheduler runs isolated read-only/browser Worker & deduplicates per slot
    seen_tool_names: list[set[str]] = []

    class _InspectBriefingProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            del cancel
            seen_tool_names.append({t.name for t in (getattr(request, "tools", None) or [])})
            yield ModelEvent.done(AssistantMessage.text("### AI 早报\n- 测试推送内容"))

    paths = AgentPaths(home=tmp_path / "pa-sched")
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=_InspectBriefingProvider(),
        model="mock-model",
        allow_shell=True,
        tool_role="chief_router",
    )
    try:
        upsert_briefing_job(paths.feeds_config_path, daily_job)
        notifier = _RecordingNotifier()
        sched = BriefingScheduler(
            runtime=rt,
            daemon_store=rt.daemon_store,
            feeds_config_path=paths.feeds_config_path,
            get_target_session_id=lambda: "ses_chief",
            notifiers=[notifier],
        )
        triggered = await sched.check_due_jobs(reason="schedule", now=mon_0705)
        assert triggered == ["ai-daily"]
        # Wait for background Worker task to finish
        for t in list(sched._running_tasks.values()):
            await t
        assert len(seen_tool_names) == 1
        # Strict least-privilege isolation: web_fetch/browser_run/read_skill only; NO workspace read/bash/write/edit/email/manage_feeds
        assert {"web_fetch", "browser_run", "read_skill"}.issubset(seen_tool_names[0])
        for forbidden in ("read", "bash", "write", "edit", "send_email", "manage_feeds", "run_worker"):
            assert forbidden not in seen_tool_names[0]
        assert len(notifier.sent) == 1
        assert "AI 早报" in notifier.sent[0].title

        # Second check in the same day slot must NOT re-run
        assert await sched.check_due_jobs(reason="schedule", now=mon_1205) == []

        # Deleting/clearing job state allows re-running if recreated with same id
        sched.cancel_and_clear_job("ai-daily")
        assert sched.get_job_state("ai-daily")["last_slot"] == ""

        # run_briefing must require web-fetch approval in default mode (not auto-allowed as read-only)
        assert rt.permissions.evaluate("manage_feeds", "web-fetch", {"action": "run_briefing", "job_id": "ai-daily"})[0] == "ask"
        await sched.aclose()
    finally:
        await rt.aclose()

    # Verify HTTP endpoints for briefings CRUD + manual trigger
    paths2 = AgentPaths(home=tmp_path / "pa-http")
    rt2 = AgentRuntime(
        cwd=tmp_path,
        paths=paths2,
        provider=ScriptedProvider([AssistantMessage.text("夹夹日报原文推送测试")]),
        model="mock-model",
        allow_shell=False,
        tool_role="chief_router",
    )
    app = create_server_app(rt2, config=ServerConfig(token="tok-brf"), close_runtime_on_shutdown=True)
    headers = {"Authorization": "Bearer tok-brf"}
    with TestClient(app) as client:
        r_save = client.post(
            "/api/feeds/briefings",
            headers=headers,
            json={
                "name": "夹夹日报",
                "schedule_kind": "daily",
                "time_of_day": "08:00",
                "content": "只用 jiajia.fun 的最新日报，原文完整推送",
            },
        )
        assert r_save.status_code == 200
        bid = r_save.json()["briefing"]["id"]
        assert len(r_save.json()["briefings"]) == 1

        r_run = client.post(f"/api/feeds/briefings/{bid}/run", headers=headers)
        assert r_run.status_code in {200, 202}
        assert r_run.json()["job_id"] == bid

        r_del = client.delete(f"/api/feeds/briefings/{bid}", headers=headers)
        assert r_del.status_code == 200
        assert client.delete(f"/api/feeds/briefings/{bid}", headers=headers).status_code == 404

