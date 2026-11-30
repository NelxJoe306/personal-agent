from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider, TextContent

from personal_agent.config import ModelProfile
from personal_agent.paths import AgentPaths
from personal_agent.server import ServerConfig, create_server_app


@pytest.mark.asyncio
async def test_per_bot_send_steer_non_blocking_switch_and_persisted_telemetry(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
) -> None:
    gate = asyncio.Event()
    started = asyncio.Event()

    base_msg = AssistantMessage(
        content=[TextContent(text="第一段回复完成")],
        stop_reason="stop",
        provider="magpie",
        model="deepseek/deepseek-flash",
        usage={"input": 200, "output": 50, "cache_read": 800, "cache_write": 0, "total_tokens": 1050},
        duration_ms=420,
    )
    steer_msg = AssistantMessage(
        content=[TextContent(text="已合并你的插话并继续回复")],
        stop_reason="stop",
        provider="magpie",
        model="deepseek/deepseek-flash",
        usage={"input": 100, "output": 60, "cache_read": 900, "cache_write": 0, "total_tokens": 1060},
        duration_ms=310,
    )

    class _GatedScriptedProvider(ScriptedProvider):
        async def stream(self, *args: Any, **kwargs: Any) -> Any:
            if not started.is_set():
                started.set()
                await gate.wait()
            async for ev in super().stream(*args, **kwargs):
                yield ev

    provider = _GatedScriptedProvider([base_msg, steer_msg])
    rt = make_runtime(cwd=tmp_path, paths=agent_paths, provider=provider, model="mock")
    rt.config.upsert_profile(
        "magpie",
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", base_url="http://127.0.0.1:3425/v1"),
        activate=True,
    )

    token = "m8-test-token"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
    ) as client:
        bots_resp = await client.get("/api/bots", headers=auth)
        assert bots_resp.status_code == 200
        bots = bots_resp.json()["bots"]
        bot_a = bots[0]["id"]
        bot_b = bots[1]["id"]

        # 1. Start background turn on Bot A via /api/chat/send
        send_1 = await client.post(
            "/api/chat/send",
            headers=auth,
            json={"bot_id": bot_a, "message": "先帮我查一下"},
        )
        assert send_1.status_code == 202
        assert send_1.json()["status"] == "started"
        turn_id = send_1.json()["turn_id"]

        await asyncio.wait_for(started.wait(), timeout=3.0)

        # 2. While Bot A is actively running, switching to Bot B succeeds immediately (no 409 lock!)
        switch_b = await client.post(f"/api/bots/{bot_b}/activate", headers=auth)
        assert switch_b.status_code == 200
        assert switch_b.json()["bot"]["id"] == bot_b
        assert rt.config.active_profile == "magpie"

        # 3. Sending another message to Bot A while running steers mid-turn without aborting
        send_2 = await client.post(
            "/api/chat/send",
            headers=auth,
            json={"bot_id": bot_a, "message": "顺便也看下第二项"},
        )
        assert send_2.status_code == 202
        assert send_2.json()["status"] == "steered"
        assert send_2.json()["turn_id"] == turn_id

        # Release the gated first model response and wait for Bot A to finish
        gate.set()
        for _ in range(80):
            st_a = await client.post(f"/api/bots/{bot_a}/activate", headers=auth)
            if not st_a.json().get("busy"):
                break
            await asyncio.sleep(0.05)

        # 4. Reloading Bot A restores full messages AND persisted turn telemetry (with cache_hit_rate!)
        reloaded = await client.post(f"/api/bots/{bot_a}/activate", headers=auth)
        assert reloaded.status_code == 200
        data = reloaded.json()
        assert data["busy"] is False
        assert data["context_window"] > 0
        msgs = data["messages"]
        user_texts = [m["text"] for m in msgs if m["role"] == "user"]
        assert "先帮我查一下" in user_texts
        assert "顺便也看下第二项" in user_texts

        assistants = [m for m in msgs if m["role"] == "assistant"]
        assert len(assistants) >= 1
        with_telemetry = [m for m in assistants if m.get("telemetry")]
        assert len(with_telemetry) == 1
        tel = with_telemetry[0]["telemetry"]
        # cache_read = 800 + 900 = 1700, total_prompt = 200 + 800 + 100 + 900 = 2000 -> 85.0%
        assert tel["cache_hit_rate"] == 85.0
        assert tel["cache_read_tokens"] == 1700
        assert tel["duration_ms"] >= 0
        assert "ttft_ms" in tel
