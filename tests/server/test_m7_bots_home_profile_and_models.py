from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider

from personal_agent.config import DEFAULT_CONTEXT_WINDOW, ModelProfile
from personal_agent.paths import AgentPaths
from personal_agent.server import ServerConfig, create_server_app

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8b8AAAAASUVORK5CYII="
)


@pytest.mark.asyncio
async def test_bots_crud_avatar_home_and_model_profiles(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
) -> None:
    assert DEFAULT_CONTEXT_WINDOW == 1_000_000
    assert ModelProfile().context_window == 1_000_000

    # Verify router role no longer injects Skills index when read_skill is not mounted
    rt_router = make_runtime(cwd=tmp_path, paths=agent_paths, tool_role="router")
    assert "Available Skills" not in rt_router.effective_system_prompt()

    provider = ScriptedProvider([AssistantMessage.text("你好，我是自定义 Bot。")])
    rt = make_runtime(cwd=tmp_path, paths=agent_paths, provider=provider, model="mock")
    rt.config.upsert_profile(
        "p_init",
        ModelProfile(provider="openai", model="gpt-4o", api_key="sk-secret-123"),
        activate=True,
    )

    token = "m7-test-token"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
    ) as client:
        # 1. Single default chief Bot (Piro-bot) seeded with durable session & pinned push-receiving chief
        bots_resp = await client.get("/api/bots", headers=auth)
        assert bots_resp.status_code == 200
        bots_data = bots_resp.json()
        assert len(bots_data["bots"]) == 1
        assert bots_data["bots"][0]["id"] == "bot_chief"
        assert bots_data["bots"][0]["pinned"] is True
        assert bots_data["bots"][0]["receives_push"] is True
        assert bots_data["user_profile"]["name"] == "你"

        # 2. Create custom Bot, update it, activate it, chat with bot_id, reset it, delete it
        created = await client.post(
            "/api/bots",
            headers=auth,
            json={
                "name": "数据小助手",
                "tagline": "分析跑步与 HRV",
                "avatar_shape": "heart",
                "avatar_color": "#ef4444",
                "persona": "你擅长运动数据分析。",
            },
        )
        assert created.status_code == 201
        bot_id = created.json()["bot"]["id"]

        patched = await client.patch(
            f"/api/bots/{bot_id}",
            headers=auth,
            json={"name": "运动分析官"},
        )
        assert patched.status_code == 200
        assert patched.json()["bot"]["name"] == "运动分析官"

        activated = await client.post(f"/api/bots/{bot_id}/activate", headers=auth)
        assert activated.status_code == 200
        assert rt.active_bot_name == "运动分析官"
        assert "你擅长运动数据分析" in rt.effective_system_prompt()
        assert rt.effective_tool_role == "interactive"

        # Chat stream bound to bot_id succeeds with full interactive role
        chat = await client.post(
            "/api/chat/stream",
            headers=auth,
            json={"message": "打个招呼", "bot_id": bot_id},
        )
        assert chat.status_code == 200
        assert "你好，我是自定义 Bot" in chat.text

        # Reset bot session creates fresh session id
        old_sid = activated.json()["bot"]["session_id"]
        reset = await client.post(f"/api/bots/{bot_id}/reset", headers=auth)
        assert reset.status_code == 200
        assert reset.json()["bot"]["session_id"] != old_sid

        # Delete currently active custom bot clears active_bot_persona
        deleted = await client.delete(f"/api/bots/{bot_id}", headers=auth)
        assert deleted.status_code == 200
        assert rt.active_bot_name == ""
        assert rt.active_bot_persona == ""

        # Reject malformed avatar_artifact_id on profile & bot update
        bad_prof_art = await client.patch(
            "/api/profile",
            headers=auth,
            json={"avatar_artifact_id": "../evil-path"},
        )
        assert bad_prof_art.status_code == 400
        chief_id = bots_data["bots"][0]["id"]
        bad_bot_art = await client.patch(
            f"/api/bots/{chief_id}",
            headers=auth,
            json={"avatar_artifact_id": "not-an-artifact"},
        )
        assert bad_bot_art.status_code == 400

        # 3. User profile rename + avatar upload (rejects fake image, accepts real PNG and serves via /api/artifacts)
        prof_upd = await client.patch("/api/profile", headers=auth, json={"name": "Nelx"})
        assert prof_upd.status_code == 200
        assert prof_upd.json()["user_profile"]["name"] == "Nelx"

        bad_avatar = await client.post(
            "/api/profile/avatar",
            headers=auth,
            json={"content_base64": base64.b64encode(b"not an image").decode("ascii")},
        )
        assert bad_avatar.status_code == 400

        ok_avatar = await client.post(
            "/api/profile/avatar",
            headers=auth,
            json={"content_base64": base64.b64encode(_PNG_1X1).decode("ascii"), "target": "user"},
        )
        assert ok_avatar.status_code == 201
        av_art = ok_avatar.json()["artifact_id"]
        assert av_art.startswith("art_")
        av_fetch = await client.get(f"/api/artifacts/{av_art}", headers=auth)
        assert av_fetch.status_code == 200
        assert av_fetch.content == _PNG_1X1

        # 4. Home dashboard returns profile, emails, notifications, browser status
        home = await client.get("/api/home", headers=auth)
        assert home.status_code == 200
        home_data = home.json()
        assert home_data["user_profile"]["name"] == "Nelx"
        assert home_data["user_profile"]["avatar_artifact_id"] == av_art
        assert "recent_emails" in home_data and "notifications" in home_data

        # 5. Model profiles CRUD (never leaks api_key; defaults to 1M context_window)
        models_before = await client.get("/api/models", headers=auth)
        assert models_before.status_code == 200
        assert "providers" in models_before.json()
        assert "sk-secret-123" not in models_before.text

        upserted = await client.post(
            "/api/models/profiles",
            headers=auth,
            json={
                "name": "custom_ds",
                "provider": "deepseek",
                "model": "deepseek-reasoner",
                "api_key": "sk-new-secret-999",
                "thinking_level": "high",
            },
        )
        assert upserted.status_code == 201
        assert upserted.json()["context_window"] == 1_000_000
        assert "sk-new-secret-999" not in upserted.text

        # Switch profile back and forth, switch concrete model, and change thinking level
        sw_init = await client.post(
            "/api/models/select",
            headers=auth,
            json={"profile": "p_init"},
        )
        assert sw_init.status_code == 200
        assert sw_init.json()["active_profile"] == "p_init"
        assert sw_init.json()["model"] == "gpt-4o"

        sw_model = await client.post(
            "/api/models/select",
            headers=auth,
            json={"profile": "p_init", "model": "gpt-4.1", "thinking_level": "low"},
        )
        assert sw_model.status_code == 200
        assert sw_model.json()["model"] == "gpt-4.1"
        assert sw_model.json()["thinking_level"] == "low"

        sw_back = await client.post(
            "/api/models/select",
            headers=auth,
            json={"profile": "custom_ds"},
        )
        assert sw_back.status_code == 200
        assert sw_back.json()["active_profile"] == "custom_ds"

        # Cannot delete currently active profile
        del_active = await client.delete("/api/models/profiles/custom_ds", headers=auth)
        assert del_active.status_code == 400
        # Can delete inactive profile
        del_inactive = await client.delete("/api/models/profiles/p_init", headers=auth)
        assert del_inactive.status_code == 200


@pytest.mark.asyncio
async def test_model_connection_test_endpoint(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import personal_agent.server.routes_workspace as routes_ws

    rt = make_runtime(cwd=tmp_path, paths=agent_paths, model="mock")
    token = "test-conn-token"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
    ) as client:
        # 1. Invalid provider returns 400
        bad = await client.post(
            "/api/models/test",
            headers=auth,
            json={"provider": "unknown-vendor", "api_key": "sk-test"},
        )
        assert bad.status_code == 400

        # 2. Missing API key on remote provider returns friendly missing_key result
        missing = await client.post(
            "/api/models/test",
            headers=auth,
            json={"provider": "deepseek", "base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
        )
        assert missing.status_code == 200
        assert missing.json()["ok"] is False
        assert missing.json()["code"] == "missing_key"

        # 3. Successful catalog fetch returns ok=True and model_matched=True
        async def fake_ok(*args: Any, **kwargs: Any) -> dict[str, str]:
            return {"deepseek-chat": "DeepSeek Chat"}

        monkeypatch.setattr(routes_ws, "fetch_api_model_catalog", fake_ok)
        ok_resp = await client.post(
            "/api/models/test",
            headers=auth,
            json={
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com",
                "model": "deepseek-chat",
                "api_key": "sk-valid",
            },
        )
        assert ok_resp.status_code == 200
        ok_data = ok_resp.json()
        assert ok_data["ok"] is True
        assert ok_data["model_count"] == 1
        assert ok_data["model_matched"] is True

        # 4. 401 HTTPStatusError maps to auth_error
        async def fake_401(*args: Any, **kwargs: Any) -> dict[str, str]:
            req = httpx.Request("GET", "https://api.deepseek.com/v1/models")
            resp = httpx.Response(401, request=req, text='{"error":"invalid_api_key"}')
            raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)

        monkeypatch.setattr(routes_ws, "fetch_api_model_catalog", fake_401)
        err_401 = await client.post(
            "/api/models/test",
            headers=auth,
            json={
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-bad",
            },
        )
        assert err_401.status_code == 200
        assert err_401.json()["ok"] is False
        assert err_401.json()["code"] == "auth_error"
        assert err_401.json()["suggest_proxy_compat"] is False

        # 5. ConnectTimeout maps to timeout with suggest_proxy_compat=True
        async def fake_timeout(*args: Any, **kwargs: Any) -> dict[str, str]:
            raise httpx.ConnectTimeout("timed out")

        monkeypatch.setattr(routes_ws, "fetch_api_model_catalog", fake_timeout)
        err_to = await client.post(
            "/api/models/test",
            headers=auth,
            json={
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-openai",
            },
        )
        assert err_to.status_code == 200
        assert err_to.json()["ok"] is False
        assert err_to.json()["code"] == "timeout"
        assert err_to.json()["suggest_proxy_compat"] is True
