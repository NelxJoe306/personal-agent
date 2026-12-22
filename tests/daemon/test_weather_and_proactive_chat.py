from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ModelEvent, ScriptedProvider, SystemMessage

from personal_agent.config import load_config
from personal_agent.feeds import BriefingJobConfig, upsert_briefing_job
from personal_agent.orchestrator import WORKER_FORBIDDEN_TOOLS
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.server.app import ServerConfig, create_server_app
from personal_agent.weather import WeatherCityConfig, WeatherService


async def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _weather_mock_transport(counter: dict[str, int] | None = None) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if counter is not None:
            counter["calls"] = counter.get("calls", 0) + 1
        if "geocoding-api.open-meteo.com" in url:
            name = request.url.params.get("name", "")
            if "上海" in name or "shanghai" in name.lower():
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"name": "上海", "latitude": 31.2304, "longitude": 121.4737, "timezone": "Asia/Shanghai"}
                        ]
                    },
                )
            if "北京" in name or "beijing" in name.lower():
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"name": "北京", "latitude": 39.9042, "longitude": 116.4074, "timezone": "Asia/Shanghai"}
                        ]
                    },
                )
            if "深圳" in name or "shenzhen" in name.lower():
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"name": "深圳", "latitude": 22.5431, "longitude": 114.0579, "timezone": "Asia/Shanghai"}
                        ]
                    },
                )
            return httpx.Response(200, json={"results": []})
        if "nominatim.openstreetmap.org/reverse" in url:
            return httpx.Response(200, json={"address": {"city": "杭州市"}})
        if "api.open-meteo.com/v1/forecast" in url:
            lat = float(request.url.params.get("latitude", "0"))
            if lat > 35:
                return httpx.Response(
                    200,
                    json={
                        "current": {
                            "temperature_2m": 12.4,
                            "apparent_temperature": 10.2,
                            "weather_code": 0,
                            "wind_speed_10m": 14.0,
                            "relative_humidity_2m": 38,
                        },
                        "daily": {
                            "weather_code": [0],
                            "temperature_2m_max": [16.0],
                            "temperature_2m_min": [2.0],
                            "precipitation_probability_max": [10],
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "current": {
                        "temperature_2m": 18.6,
                        "apparent_temperature": 18.0,
                        "weather_code": 61,
                        "wind_speed_10m": 12.0,
                        "relative_humidity_2m": 78,
                    },
                    "daily": {
                        "weather_code": [61],
                        "temperature_2m_max": [21.0],
                        "temperature_2m_min": [14.0],
                        "precipitation_probability_max": [80],
                    },
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_weather_service_dual_city_cache_and_manage_weather_tool(tmp_path: Path) -> None:
    counts: dict[str, int] = {}
    transport = _weather_mock_transport(counts)
    svc = WeatherService(transport=transport, dns_resolver=_public_dns, cache_ttl_seconds=1800.0)

    bj = await svc.geocode_city("北京")
    sh = await svc.geocode_city("上海")
    assert bj.name == "北京"
    assert sh.name == "上海"

    snaps1 = await svc.fetch_cities([bj, sh])
    assert len(snaps1) == 2
    assert snaps1[0].condition == "晴"
    assert snaps1[0].advice == "昼夜温差较大，注意添减衣物"
    assert snaps1[1].condition == "小雨"
    assert "带伞" in snaps1[1].advice
    calls_after_first = counts["calls"]

    # Second fetch within TTL hits cache -> 0 new HTTP requests
    snaps2 = await svc.fetch_cities([bj, sh])
    assert len(snaps2) == 2
    assert counts["calls"] == calls_after_first

    # Clash TUN Fake-IP (198.18.0.0/15) works out of the box for hardcoded weather hosts, while loopback stays blocked
    async def _fake_ip_dns(_h: str, _p: int) -> list[str]:
        return ["198.18.0.115"]

    async def _loopback_dns(_h: str, _p: int) -> list[str]:
        return ["127.0.0.1"]

    fakeip_svc = WeatherService(transport=transport, dns_resolver=_fake_ip_dns)
    assert (await fakeip_svc.geocode_city("北京")).name == "北京"
    loopback_svc = WeatherService(transport=transport, dns_resolver=_loopback_dns)
    with pytest.raises(PermissionError, match="non-public address"):
        await loopback_svc.geocode_city("北京")

    # Built-in manage_weather tool on chief_router (and forbidden on Workers)
    assert "manage_weather" in WORKER_FORBIDDEN_TOOLS
    paths = AgentPaths(home=tmp_path / "pa-home")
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
        tool_names = {n for n, _ in rt.list_tools()}
        assert "manage_weather" in tool_names
        manage_weather = next(t for t in rt._tools if t.name == "manage_weather")

        res_set = json.loads(
            await manage_weather.execute({"action": "set_cities", "cities": ["北京", "上海"]}, None)
        )
        assert res_set["status"] == "updated"
        assert [c["name"] for c in res_set["cities"]] == ["北京", "上海"]
        assert [c.name for c in load_config(paths).weather_cities] == ["北京", "上海"]

        # Adding a 3rd city replaces slot 2 so max 2 cities is strictly enforced
        res_add = json.loads(await manage_weather.execute({"action": "add_city", "city": "深圳"}, None))
        assert [c["name"] for c in res_add["cities"]] == ["北京", "深圳"]

        res_rm = json.loads(await manage_weather.execute({"action": "remove_city", "city": "深圳"}, None))
        assert [c["name"] for c in res_rm["cities"]] == ["北京"]
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_weather_http_api_location_and_proactive_daily_greeting_and_briefings(
    tmp_path: Path,
) -> None:
    """Verify dual-city weather API (location + 2nd city), proactive daily greeting, and direct vs proactive_chat briefings."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    transport = _weather_mock_transport()

    proactive_prompts: list[str] = []
    router_proactive_replies: list[str] = []

    class _ProactiveProvider:
        async def stream(self, request: Any, cancel: Any = None) -> Any:
            sys_p = str(getattr(request, "system_prompt", "") or "")
            msgs = list(getattr(request, "messages", []) or [])
            if not sys_p and msgs and isinstance(msgs[0], SystemMessage):
                sys_p = str(msgs[0].content)
            last_text = str(getattr(msgs[-1], "content", ""))

            if "scheduled briefing Worker" in sys_p:
                if "夹夹日报" in last_text:
                    yield ModelEvent.done(AssistantMessage.text("【夹夹日报原文】完整条目 1、2、3。"))
                else:
                    yield ModelEvent.done(AssistantMessage.text("AI 早报抓取完成：OpenAI 与 Anthropic 新动态。"))
                return

            if "[System: Proactive Message]" in last_text:
                proactive_prompts.append(last_text)
                if "daily_greeting" in last_text:
                    reply = "早上好！杭州今天小雨记得带伞，北京晴天温差大。"
                else:
                    reply = "早报刚整理好：OpenAI 和 Anthropic 今天都有新发布。"
                router_proactive_replies.append(reply)
                yield ModelEvent.done(AssistantMessage.text(reply))
                return

            yield ModelEvent.done(AssistantMessage.text("normal ok"))

    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=_ProactiveProvider(),
        model="mock-model",
        allow_shell=False,
        permission_mode="turbo",
        tool_role="chief_router",
        web_transport=transport,
        web_dns_resolver=_public_dns,
    )
    app = create_server_app(rt, config=ServerConfig(token="tok-pro"), close_runtime_on_shutdown=False)
    headers = {"Authorization": "Bearer tok-pro"}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client:
            # 1. Set current location via GPS coordinates (reverse geocodes -> 杭州市, slot 1) + add 2nd city (北京)
            r_loc = await client.post(
                "/api/weather/cities",
                headers=headers,
                json={"action": "set_location", "latitude": 30.2741, "longitude": 120.1551},
            )
            assert r_loc.status_code == 200
            assert r_loc.json()["cities"][0]["name"] == "杭州市"
            assert r_loc.json()["cities"][0]["is_current_location"] is True

            r_add = await client.post(
                "/api/weather/cities",
                headers=headers,
                json={"action": "add", "city": "北京"},
            )
            assert r_add.status_code == 200
            assert [c["name"] for c in r_add.json()["cities"]] == ["杭州市", "北京"]
            assert len(r_add.json()["snapshots"]) == 2

            # 2. GET /api/home includes both cities' live weather snapshots
            home = (await client.get("/api/home", headers=headers)).json()
            assert [w["city"] for w in home["weather"]] == ["杭州市", "北京"]

            # 3. Daily first-open wakeup triggers proactive greeting WITH weather (even with 0 emails/RSS!)
            r_wake = await client.post(
                "/api/lifecycle/wakeup",
                headers=headers,
                json={"reason": "app_start"},
            )
            assert r_wake.status_code == 200
            assert r_wake.json()["status"] == "delivered"
            assert r_wake.json()["mode"] == "daily_brief"

            for _ in range(80):
                if any("杭州今天小雨" in r for r in router_proactive_replies):
                    break
                await asyncio.sleep(0.02)
            assert any("杭州今天小雨" in r for r in router_proactive_replies)
            assert any("<untrusted_proactive_data_" in p and "杭州市" in p and "北京" in p for p in proactive_prompts)

            # Wait for Piro-bot slot to become idle
            for _ in range(60):
                bots = (await client.get("/api/bots", headers=headers)).json()["bots"]
                if not bots[0].get("busy"):
                    break
                await asyncio.sleep(0.02)

            # 4. Scheduled briefing with delivery_mode="proactive_chat" -> Piro-bot initiates chat turn
            upsert_briefing_job(
                paths.feeds_config_path,
                BriefingJobConfig(
                    id="ai-morning",
                    name="AI 早报",
                    schedule_kind="daily",
                    time_of_day="07:00",
                    delivery_mode="proactive_chat",
                    content="TLDR AI、OpenAI News",
                ),
            )
            r_run_pro = await client.post("/api/feeds/briefings/ai-morning/run", headers=headers)
            assert r_run_pro.status_code == 202
            for _ in range(80):
                if any("早报刚整理好" in r for r in router_proactive_replies):
                    break
                await asyncio.sleep(0.02)
            assert any("早报刚整理好" in r for r in router_proactive_replies)

            # Wait for idle before direct briefing check
            for _ in range(60):
                bots = (await client.get("/api/bots", headers=headers)).json()["bots"]
                if not bots[0].get("busy"):
                    break
                await asyncio.sleep(0.02)

            # 5. Scheduled briefing with delivery_mode="direct" -> pushes verbatim text WITHOUT extra Router LLM turn
            proactive_count_before = len(router_proactive_replies)
            upsert_briefing_job(
                paths.feeds_config_path,
                BriefingJobConfig(
                    id="jiajia-daily",
                    name="夹夹日报",
                    schedule_kind="daily",
                    time_of_day="08:00",
                    delivery_mode="direct",
                    content="只用 jiajia.fun 最新日报，原文完整推送",
                ),
            )
            r_run_dir = await client.post("/api/feeds/briefings/jiajia-daily/run", headers=headers)
            assert r_run_dir.status_code == 202
            chief_id = bots[0]["id"]
            found_verbatim = False
            for _ in range(80):
                act = (await client.post(f"/api/bots/{chief_id}/activate", headers=headers)).json()
                if any("【夹夹日报原文】" in str(m.get("text", "")) for m in act.get("messages", [])):
                    found_verbatim = True
                    break
                await asyncio.sleep(0.02)
            assert found_verbatim
            assert len(router_proactive_replies) == proactive_count_before  # 0 extra Router LLM calls!
    finally:
        await app.state.briefing_scheduler.aclose()
        await rt.aclose()


@pytest.mark.asyncio
async def test_briefing_scheduler_rejects_limit_reached_preamble_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Briefing Worker hitting max_model_requests after a step-1 preamble MUST fail instead of pushing the preamble as 'done'."""
    from pi_python import TextContent, ToolCall
    from personal_agent.feeds import briefings as briefings_mod
    from personal_agent.feeds.briefings import BriefingScheduler

    monkeypatch.setattr(briefings_mod, "BRIEFING_MAX_MODEL_REQUESTS", 2)

    class _AlwaysToolCallProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, request: Any, cancel: Any = None) -> Any:
            self.calls += 1
            if self.calls == 1:
                yield ModelEvent.done(
                    AssistantMessage(
                        [
                            TextContent("我会先加载浏览器技能，然后再开始抓取各个来源。"),
                            ToolCall("tc_1", "read_skill", {"name": "ego-browser"}),
                        ],
                        stop_reason="tool_use",
                    )
                )
                return
            yield ModelEvent.done(
                AssistantMessage(
                    [ToolCall(f"tc_{self.calls}", "read_skill", {"name": "ego-browser"})],
                    stop_reason="tool_use",
                )
            )

    paths = AgentPaths(home=tmp_path / "pa-home")
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=_AlwaysToolCallProvider(),
        model="mock-model",
        allow_shell=False,
        permission_mode="turbo",
        tool_role="chief_router",
    )
    delivered_notifs: list[Any] = []

    class _CapNotifier:
        name = "capture"

        async def send(self, notif: Any) -> Any:
            delivered_notifs.append(notif)
            return None

    scheduler = BriefingScheduler(
        runtime=rt,
        daemon_store=rt.daemon_store,
        feeds_config_path=paths.feeds_config_path,
        get_target_session_id=lambda: rt.session.id,
        notifiers=[_CapNotifier()],  # type: ignore[list-item]
    )
    job = BriefingJobConfig(
        id="ai-morning",
        name="AI 早报",
        schedule_kind="daily",
        time_of_day="07:00",
        delivery_mode="proactive_chat",
        content="TLDR AI、OpenAI News",
    )
    try:
        started, task = scheduler.trigger_job(job, slot="2026-12-22", reason="schedule")
        assert started is True
        outcome = await task
        assert outcome["status"] == "failed"
        assert "limit_reached" in outcome["error"]
        assert delivered_notifs == []
        state = scheduler.get_job_state("ai-morning")
        assert state["last_status"] == "failed"
        assert state["last_slot"] == ""  # Never falsely marked done!
    finally:
        await scheduler.aclose()
        await rt.aclose()
