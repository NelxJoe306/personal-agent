from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from starlette.testclient import TestClient

from personal_agent.config import AppConfig, ModelProfile, load_config, save_config
from personal_agent.documents import parsed_cache_key, read_rich_document, write_parsed_cache
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.server.app import ServerConfig, create_server_app
from personal_agent.server.auth import verify_bearer_header
from personal_agent.server.routes_voice import build_voice_routes
from personal_agent.server.serializers import _json_error
from personal_agent.storage.blobs import LocalBlobStore
from personal_agent.voice import (
    VoiceConfig,
    build_minimal_silent_wav,
    detect_audio_mime,
    detect_reusable_voice_suggestion,
    find_reusable_profile_key,
    polish_transcript,
    transcribe_audio,
)


def test_detect_audio_mime_and_silent_wav() -> None:
    wav = build_minimal_silent_wav(200)
    assert detect_audio_mime(wav, "a.wav") == "audio/wav"
    assert detect_audio_mime(b"ID3\x03\x00\x00\x00\x00\x00\x00", "a.mp3") == "audio/mpeg"
    assert detect_audio_mime(b"\x00\x00\x00\x18ftypM4A ", "a.m4a") == "audio/mp4"
    assert detect_audio_mime(b"\x00\x00\x00\x18ftypheic", "a.heic") is None
    assert detect_audio_mime(b"\x00\x00\x00\x18ftypavif", "a.avif") is None
    assert detect_audio_mime(b"OggS\x00\x02\x00\x00", "a.ogg") == "audio/ogg"
    assert detect_audio_mime(b"\x1a\x45\xdf\xa3\x01\x00", "a.webm") == "audio/webm"
    assert detect_audio_mime(b"fLaC\x00\x00\x00\x22", "a.flac") == "audio/flac"
    assert detect_audio_mime(b"not an audio file", "fake.wav") is None


def test_voice_config_api_key_isolated_in_credentials(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "home")
    cfg = AppConfig(
        voice=VoiceConfig(
            enabled=True,
            preset="siliconflow",
            base_url="https://api.siliconflow.cn/v1",
            model="FunAudioLLM/SenseVoiceSmall",
            api_key="sk-voice-secret-12345",
            polish_enabled=True,
            post_action="send",
            capsule_action="chief_send",
        )
    )
    save_config(cfg, paths)
    raw_json = paths.config_path.read_text(encoding="utf-8")
    assert "sk-voice-secret-12345" not in raw_json

    reloaded = load_config(paths)
    assert reloaded.voice is not None
    assert reloaded.voice.enabled is True
    assert reloaded.voice.api_key == "sk-voice-secret-12345"
    assert reloaded.voice.post_action == "send"
    assert reloaded.voice.capsule_action == "chief_send"


def test_reusable_profile_key_suggestion() -> None:
    cfg = AppConfig(
        active_profile="sf",
        profiles={
            "sf": ModelProfile(
                provider="openai-compatible",
                model="deepseek-ai/DeepSeek-V3",
                base_url="https://api.siliconflow.cn/v1",
                api_key="sk-sf-shared",
            )
        },
    )
    prof_name, key = find_reusable_profile_key(cfg, "https://api.siliconflow.cn/v1")
    assert prof_name == "sf"
    assert key == "sk-sf-shared"

    sug = detect_reusable_voice_suggestion(cfg)
    assert sug is not None
    assert sug["preset"] == "siliconflow"
    assert sug["profile_name"] == "sf"


@pytest.mark.asyncio
async def test_transcribe_audio_and_polish_fallback(tmp_path: Path) -> None:
    wav = build_minimal_silent_wav(150)
    cfg = VoiceConfig(
        enabled=True,
        preset="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        model="FunAudioLLM/SenseVoiceSmall",
        language="zh",
    )

    def _ok_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith("/audio/transcriptions")
        assert req.headers.get("authorization") == "Bearer sk-test"
        return httpx.Response(200, json={"text": "嗯那个帮我查一下明天天气"})

    text = await transcribe_audio(
        wav,
        filename="rec.wav",
        voice_cfg=cfg,
        api_key="sk-test",
        transport=httpx.MockTransport(_ok_handler),
    )
    assert text == "嗯那个帮我查一下明天天气"

    def _err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    with pytest.raises(httpx.HTTPStatusError):
        await transcribe_audio(
            wav,
            filename="rec.wav",
            voice_cfg=cfg,
            api_key="bad",
            transport=httpx.MockTransport(_err_handler),
        )

    # Polish gracefully falls back when no provider is active
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"))
    try:
        cleaned, did_polish = await polish_transcript("嗯帮我看看日志", runtime=rt)
        assert cleaned == "嗯帮我看看日志"
        assert did_polish is False
    finally:
        await rt.aclose()


def test_audio_attachment_cache_and_spoof_rejection(tmp_path: Path) -> None:
    blobs = LocalBlobStore(tmp_path / "blobs")
    wav = build_minimal_silent_wav(120)

    # Uncached audio returns helpful notice
    uncached = read_rich_document(wav, filename="note.wav", label="note.wav", blobs=blobs)
    assert isinstance(uncached, str)
    assert "尚未转写" in uncached

    # Cached audio returns transcript Markdown
    write_parsed_cache(blobs, parsed_cache_key(".wav", wav), "# 音频转写：note.wav\n\n明早九点开会。")
    cached = read_rich_document(wav, filename="note.wav", label="note.wav", blobs=blobs)
    assert isinstance(cached, str)
    assert "明早九点开会" in cached

    # Spoofed audio rejected
    with pytest.raises(ValueError):
        read_rich_document(b"fake payload", filename="evil.wav", label="evil.wav", blobs=blobs)


def test_voice_http_routes_end_to_end(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    rt = AgentRuntime(cwd=ws, paths=paths)
    token = "voice-test-token"

    def _mock_stt(req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") == "Bearer bad-key":
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(200, json={"text": "你好总管家"})

    transport = httpx.MockTransport(_mock_stt)
    app = create_server_app(rt, config=ServerConfig(token=token), close_runtime_on_shutdown=True)

    def _auth(req: object) -> object:
        headers = getattr(req, "headers", {})
        if not verify_bearer_header(headers.get("authorization"), token):
            return _json_error(401, "Unauthorized", code="unauthorized")
        return None

    app.router.routes = [
        r for r in app.router.routes if not getattr(r, "path", "").startswith("/api/voice")
    ]
    app.router.routes.extend(
        build_voice_routes(runtime=rt, require_auth=_auth, transport=transport)  # type: ignore[arg-type]
    )

    headers = {"Authorization": f"Bearer {token}"}
    wav_b64 = base64.b64encode(build_minimal_silent_wav(150)).decode("ascii")

    with TestClient(app) as client:
        assert client.get("/api/voice/config").status_code == 401

        # Unconfigured transcribe returns 400
        assert (
            client.post("/api/voice/transcribe", headers=headers, json={"audio_base64": wav_b64}).status_code
            == 400
        )

        # Save config (API key never returned)
        save_resp = client.post(
            "/api/voice/config",
            headers=headers,
            json={
                "enabled": True,
                "preset": "siliconflow",
                "base_url": "https://api.siliconflow.cn/v1",
                "model": "FunAudioLLM/SenseVoiceSmall",
                "api_key": "sk-good-key",
                "polish_enabled": False,
                "post_action": "fill",
                "capsule_action": "chief_send",
            },
        )
        assert save_resp.status_code == 200
        body = save_resp.json()
        assert body["ready"] is True
        assert body["config"]["has_api_key"] is True
        assert "api_key" not in body["config"]

        # Test connection ok & auth failure
        ok_test = client.post("/api/voice/test", headers=headers, json={})
        assert ok_test.status_code == 200
        assert ok_test.json()["ok"] is True

        bad_test = client.post("/api/voice/test", headers=headers, json={"api_key": "bad-key"})
        assert bad_test.status_code == 200
        assert bad_test.json()["ok"] is False
        assert bad_test.json()["code"] == "auth_error"

        # Transcribe end-to-end
        tr_resp = client.post(
            "/api/voice/transcribe",
            headers=headers,
            json={"audio_base64": wav_b64, "filename": "test.wav"},
        )
        assert tr_resp.status_code == 200
        assert tr_resp.json()["text"] == "你好总管家"
        assert tr_resp.json()["capsule_action"] == "chief_send"

        # Switching base_url host without supplying a new api_key must NOT leak the previous host's key
        seen_auth: list[str] = []

        def _capture_auth(req: httpx.Request) -> httpx.Response:
            seen_auth.append(req.headers.get("authorization", ""))
            return httpx.Response(200, json={"text": "ok"})

        app.router.routes = [
            r for r in app.router.routes if not getattr(r, "path", "").startswith("/api/voice")
        ]
        app.router.routes.extend(
            build_voice_routes(
                runtime=rt,
                require_auth=_auth,  # type: ignore[arg-type]
                transport=httpx.MockTransport(_capture_auth),
            )
        )
        cross_host_test = client.post(
            "/api/voice/test",
            headers=headers,
            json={"preset": "local_whisper", "base_url": "http://127.0.0.1:8000/v1"},
        )
        assert cross_host_test.status_code == 200
        assert seen_auth == [""]

        cross_host_save = client.post(
            "/api/voice/config",
            headers=headers,
            json={
                "enabled": True,
                "preset": "openai",
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o-mini-transcribe",
            },
        )
        assert cross_host_save.status_code == 200
        assert cross_host_save.json()["config"]["has_api_key"] is False

        # Upstream 502 error returns standard nested {"error": {"code", "message", "hint"}}
        def _fail_502(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "unauthorized"})

        app.router.routes = [
            r for r in app.router.routes if not getattr(r, "path", "").startswith("/api/voice")
        ]
        app.router.routes.extend(
            build_voice_routes(
                runtime=rt,
                require_auth=_auth,  # type: ignore[arg-type]
                transport=httpx.MockTransport(_fail_502),
            )
        )
        client.post(
            "/api/voice/config",
            headers=headers,
            json={
                "enabled": True,
                "preset": "siliconflow",
                "base_url": "https://api.siliconflow.cn/v1",
                "model": "FunAudioLLM/SenseVoiceSmall",
                "api_key": "sk-bad-key",
            },
        )
        err_resp = client.post(
            "/api/voice/transcribe",
            headers=headers,
            json={"audio_base64": wav_b64, "filename": "test.wav"},
        )
        assert err_resp.status_code == 502
        err_body = err_resp.json()
        assert isinstance(err_body["error"], dict)
        assert err_body["error"]["code"] == "auth_error"
        assert "API Key" in err_body["error"]["message"]
        assert "hint" in err_body["error"]
