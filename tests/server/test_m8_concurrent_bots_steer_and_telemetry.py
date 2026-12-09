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
        created_b = await client.post("/api/bots", headers=auth, json={"name": "并发测试分身 B"})
        assert created_b.status_code == 201
        bot_b = created_b.json()["bot"]["id"]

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


@pytest.mark.asyncio
async def test_per_bot_file_isolation_concurrent_send_lock_and_preferred_profile_isolation(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
) -> None:
    import base64
    from personal_agent.config import load_config, save_config
    from personal_agent.runtime import AgentRuntime

    # 1. File isolation + preferred_profile isolation using real multi-slot _BotPool (no injected provider)
    rt = AgentRuntime(cwd=tmp_path, paths=agent_paths, auto_start_orchestrator=False)
    rt.config.upsert_profile(
        "magpie",
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", base_url="http://127.0.0.1:3425/v1"),
        activate=True,
    )
    rt.config.upsert_profile(
        "alt_ds",
        ModelProfile(provider="deepseek", model="deepseek-chat", api_key="sk-alt-test"),
        activate=False,
    )
    save_config(rt.config, agent_paths)

    token = "m8-p1-token"
    app = create_server_app(rt, config=ServerConfig(token=token), close_runtime_on_shutdown=False)
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
    ) as client:
        bots = (await client.get("/api/bots", headers=auth)).json()["bots"]
        bot_a = bots[0]["id"]
        created_b = await client.post("/api/bots", headers=auth, json={"name": "隔离测试分身 B"})
        assert created_b.status_code == 201
        bot_b = created_b.json()["bot"]["id"]

        # Claim primary slot with bot_a, then give bot_b a distinct preferred_profile and activate it
        assert (await client.post(f"/api/bots/{bot_a}/activate", headers=auth)).status_code == 200
        patch_b = await client.patch(
            f"/api/bots/{bot_b}",
            headers=auth,
            json={"preferred_profile": "alt_ds"},
        )
        assert patch_b.status_code == 200
        act_b = await client.post(f"/api/bots/{bot_b}/activate", headers=auth)
        assert act_b.status_code == 200

        # P1-3: bot_b status reports alt_ds, while global active_profile & config.json stay on magpie!
        st_b = (await client.get(f"/api/status?bot_id={bot_b}", headers=auth)).json()
        assert st_b["provider"] == "deepseek"
        assert st_b["model"] == "deepseek-chat"
        assert rt.config.active_profile == "magpie"
        assert load_config(agent_paths).active_profile == "magpie"

        # P1-1: upload file to bot_b; bot_b sees it, bot_a does NOT, revoke works on bot_b
        up = await client.post(
            "/api/files/upload",
            headers=auth,
            json={
                "filename": "notes_b.txt",
                "content_base64": base64.b64encode(b"hello bot b").decode("ascii"),
                "mime": "text/plain",
                "bot_id": bot_b,
            },
        )
        assert up.status_code == 201
        binding_id = up.json()["id"]

        files_b = (await client.get(f"/api/files?bot_id={bot_b}", headers=auth)).json()["files"]
        files_a = (await client.get(f"/api/files?bot_id={bot_a}", headers=auth)).json()["files"]
        assert [f["id"] for f in files_b] == [binding_id]
        assert files_a == []

        rev = await client.post(f"/api/files/{binding_id}/revoke?bot_id={bot_b}", headers=auth)
        assert rev.status_code == 200
        assert (await client.get(f"/api/files?bot_id={bot_b}", headers=auth)).json()["files"] == []

    await rt.aclose()

    # 2. P1-2: concurrent /api/chat/send on an idle Bot serializes cleanly via slot.send_lock
    gate = asyncio.Event()

    class _SlowProvider(ScriptedProvider):
        async def stream(self, *args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            async for ev in super().stream(*args, **kwargs):
                yield ev

    rt2 = make_runtime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=_SlowProvider([AssistantMessage.text("one"), AssistantMessage.text("two")]),
        model="mock",
    )
    app2 = create_server_app(rt2, config=ServerConfig(token=token))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2),
        base_url="http://127.0.0.1:8765",
    ) as client2:
        bid = (await client2.get("/api/bots", headers=auth)).json()["bots"][0]["id"]
        r1, r2 = await asyncio.gather(
            client2.post("/api/chat/send", headers=auth, json={"bot_id": bid, "message": "first"}),
            client2.post("/api/chat/send", headers=auth, json={"bot_id": bid, "message": "second"}),
        )
        statuses = sorted([r1.json()["status"], r2.json()["status"]])
        assert statuses == ["started", "steered"]
        gate.set()
        for _ in range(60):
            if not (await client2.post(f"/api/bots/{bid}/activate", headers=auth)).json().get("busy"):
                break
            await asyncio.sleep(0.05)
