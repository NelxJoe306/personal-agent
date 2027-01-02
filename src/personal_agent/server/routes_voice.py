from __future__ import annotations

import base64
import binascii
import json
import logging
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import AppConfig, update_config
from ..runtime import AgentRuntime
from ..voice import (
    MAX_AUDIO_BYTES,
    VOICE_CAPSULE_ACTIONS,
    VOICE_POST_ACTIONS,
    VOICE_PRESETS,
    VOICE_PRESETS_BY_ID,
    VoiceConfig,
    build_minimal_silent_wav,
    detect_reusable_voice_suggestion,
    diagnose_voice_error,
    polish_transcript,
    resolve_voice_api_key,
    transcribe_audio,
)
from ..voice.service import _hostname_of
from .bot_pool import BotPool
from .serializers import _json_error, _read_json_object

MAX_VOICE_BODY_BYTES = int(MAX_AUDIO_BYTES * 4 // 3) + 256 * 1024  # base64 overhead + JSON envelope

logger = logging.getLogger(__name__)


def _voice_is_ready(app_config: AppConfig, voice_cfg: VoiceConfig | None) -> tuple[bool, str]:
    if voice_cfg is None or not voice_cfg.enabled:
        return False, ""
    if not voice_cfg.base_url.strip() or not voice_cfg.model.strip():
        return False, ""
    api_key, source = resolve_voice_api_key(app_config, voice_cfg)
    if api_key or source == "local":
        return True, source
    return False, ""


def _serialize_voice_snapshot(runtime: AgentRuntime) -> dict[str, Any]:
    cfg = runtime.config.voice or VoiceConfig()
    ready, key_source = _voice_is_ready(runtime.config, cfg)
    return {
        "config": cfg.to_public_dict(key_source=key_source, ready=ready),
        "presets": VOICE_PRESETS,
        "ready": ready,
        "key_source": key_source,
        "suggestion": detect_reusable_voice_suggestion(runtime.config),
    }


def _build_voice_cfg_from_body(body: dict[str, Any], base: VoiceConfig) -> VoiceConfig:
    preset_id = str(body.get("preset", base.preset)).strip() or base.preset
    preset_meta = VOICE_PRESETS_BY_ID.get(preset_id)
    base_url = str(
        body.get("base_url")
        if body.get("base_url") is not None
        else (preset_meta["base_url"] if preset_meta and preset_id != base.preset else base.base_url)
    ).strip()
    model = str(
        body.get("model")
        if body.get("model") is not None
        else (preset_meta["model"] if preset_meta and preset_id != base.preset else base.model)
    ).strip()
    post_action = str(body.get("post_action", base.post_action)).strip().lower()
    if post_action not in VOICE_POST_ACTIONS:
        post_action = "fill"
    capsule_action = str(body.get("capsule_action", base.capsule_action)).strip().lower()
    if capsule_action not in VOICE_CAPSULE_ACTIONS:
        capsule_action = "chief_send"

    clear_key = bool(body.get("clear_api_key", False))
    incoming_key = str(body.get("api_key", "")).strip() if "api_key" in body else ""
    host_changed = _hostname_of(base_url) != _hostname_of(base.base_url)
    if clear_key:
        api_key = ""
    elif incoming_key:
        api_key = incoming_key
    elif host_changed:
        # Never carry a saved API key over to a different endpoint host.
        api_key = ""
    else:
        api_key = base.api_key

    return VoiceConfig(
        enabled=bool(body.get("enabled", base.enabled)),
        preset=preset_id,
        base_url=base_url,
        model=model,
        api_key=api_key,
        reuse_profile_key=bool(body.get("reuse_profile_key", base.reuse_profile_key)),
        language=str(body.get("language", base.language)).strip() or "zh",
        polish_enabled=bool(body.get("polish_enabled", base.polish_enabled)),
        post_action=post_action,  # type: ignore[arg-type]
        capsule_action=capsule_action,  # type: ignore[arg-type]
    )


def build_voice_routes(
    *,
    runtime: AgentRuntime,
    require_auth: Callable[[Request], JSONResponse | None],
    transport: httpx.AsyncBaseTransport | None = None,
    bot_pool: BotPool | None = None,
) -> list[Route]:
    """Voice-to-Agent routes: config, live STT test, and transcribe (+ optional LLM polish)."""

    async def api_get_voice_config(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        return JSONResponse(_serialize_voice_snapshot(runtime))

    async def api_save_voice_config(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        current = runtime.config.voice or VoiceConfig()
        updated_cfg = _build_voice_cfg_from_body(body, current)

        def _apply(cfg: AppConfig) -> bool:
            cfg.voice = updated_cfg
            return True

        runtime.config = update_config(runtime.paths, _apply, initial=runtime.config)
        if bot_pool is not None:
            for slot in list(bot_pool.slots.values()):
                if slot.runtime is runtime:
                    continue
                slot.runtime.config.voice = deepcopy(runtime.config.voice)
                if slot.busy:
                    slot.needs_config_sync = True
        return JSONResponse(_serialize_voice_snapshot(runtime))

    async def api_test_voice(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError:
            body = {}
        current = runtime.config.voice or VoiceConfig()
        candidate = _build_voice_cfg_from_body(body, current)
        api_key, source = resolve_voice_api_key(runtime.config, candidate)
        if not candidate.base_url.strip():
            return JSONResponse(
                {
                    "ok": False,
                    "code": "missing_url",
                    "latency_ms": 0,
                    "message": "请填写语音服务接口地址（Base URL）。",
                    "hint": "可先选择上方预设服务商自动填充。",
                }
            )
        if not api_key and source != "local":
            return JSONResponse(
                {
                    "ok": False,
                    "code": "missing_key",
                    "latency_ms": 0,
                    "message": "缺少语音服务 API Key。",
                    "hint": "请填写 API Key，或开启「复用同源模型 Key」。",
                }
            )

        wav_bytes = build_minimal_silent_wav(250)
        started = time.perf_counter()
        try:
            await transcribe_audio(
                wav_bytes,
                filename="test.wav",
                voice_cfg=candidate,
                api_key=api_key,
                transport=transport,
                timeout_seconds=20.0,
            )
        except Exception as exc:
            latency_ms = int((time.perf_counter() - started) * 1000)
            diag = diagnose_voice_error(exc, base_url=candidate.base_url)
            return JSONResponse({"ok": False, "latency_ms": latency_ms, **diag})

        latency_ms = int((time.perf_counter() - started) * 1000)
        return JSONResponse(
            {
                "ok": True,
                "code": "ok",
                "latency_ms": latency_ms,
                "message": f"语音接口连接正常（{latency_ms} ms）。",
                "hint": "可以点击输入框麦克风或按 Ctrl+Shift+V 开始语音输入。",
            }
        )

    async def api_transcribe_voice(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        voice_cfg = runtime.config.voice
        ready, source = _voice_is_ready(runtime.config, voice_cfg)
        if not ready or voice_cfg is None:
            return _json_error(
                400,
                "尚未启用或配置语音输入，请前往「设置 -> 语音输入」完成配置。",
                code="voice_not_configured",
            )
        api_key, _ = resolve_voice_api_key(runtime.config, voice_cfg)

        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_VOICE_BODY_BYTES:
                return _json_error(
                    413,
                    "录音数据超过大小上限（最大 15 MB）。",
                    code="payload_too_large",
                )
        try:
            payload = json.loads(bytes(buf).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_error(400, f"无效的请求格式：{exc}", code="bad_request")
        if not isinstance(payload, dict):
            return _json_error(400, "JSON body must be an object.", code="bad_request")

        b64_data = str(payload.get("audio_base64", "")).strip()
        if not b64_data:
            return _json_error(400, "缺少 audio_base64 音频数据。", code="bad_request")
        try:
            raw_audio = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, ValueError):
            return _json_error(400, "音频 base64 解码失败。", code="bad_request")
        if len(raw_audio) > MAX_AUDIO_BYTES:
            return _json_error(
                413,
                "录音文件超过 15 MB 上限，请缩短单次录音时长。",
                code="payload_too_large",
            )

        filename = str(payload.get("filename", "voice.wav")).strip() or "voice.wav"
        should_polish = (
            bool(payload["polish"]) if "polish" in payload else bool(voice_cfg.polish_enabled)
        )

        started = time.perf_counter()
        try:
            raw_text = await transcribe_audio(
                raw_audio,
                filename=filename,
                voice_cfg=voice_cfg,
                api_key=api_key,
                transport=transport,
                timeout_seconds=45.0,
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="invalid_audio")
        except Exception as exc:
            diag = diagnose_voice_error(exc, base_url=voice_cfg.base_url)
            return JSONResponse(
                {"error": {"code": diag["code"], "message": diag["message"], "hint": diag["hint"]}},
                status_code=502,
            )

        final_text = raw_text
        polished = False
        if raw_text and should_polish:
            mem_snippet = ""
            if runtime.paths.memory_md_path.is_file():
                try:
                    mem_snippet = runtime.paths.memory_md_path.read_text(encoding="utf-8")[:600]
                except OSError:
                    mem_snippet = ""
            final_text, polished = await polish_transcript(
                raw_text, runtime=runtime, memory_snippet=mem_snippet
            )

        duration_ms = int((time.perf_counter() - started) * 1000)
        return JSONResponse(
            {
                "raw_text": raw_text,
                "text": final_text,
                "polished": polished,
                "duration_ms": duration_ms,
                "preset": voice_cfg.preset,
                "model": voice_cfg.model,
                "key_source": source,
                "post_action": voice_cfg.post_action,
                "capsule_action": voice_cfg.capsule_action,
            }
        )

    return [
        Route("/api/voice/config", api_get_voice_config, methods=["GET"]),
        Route("/api/voice/config", api_save_voice_config, methods=["POST"]),
        Route("/api/voice/test", api_test_voice, methods=["POST"]),
        Route("/api/voice/transcribe", api_transcribe_voice, methods=["POST"]),
    ]
