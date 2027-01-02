from __future__ import annotations

import asyncio
import io
import os
import re
import struct
import wave
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pi_python import Agent, AssistantMessage, TextContent

from .base import (
    MAX_AUDIO_BYTES,
    VOICE_PRESETS,
    VOICE_PRESETS_BY_ID,
    VoiceConfig,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _hostname_of(url: str) -> str:
    try:
        return (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return ""


def _is_loopback_url(url: str) -> bool:
    return _hostname_of(url) in _LOOPBACK_HOSTS


_ALLOWED_FTYP_AUDIO_BRANDS = frozenset(
    {
        b"M4A ",
        b"M4B ",
        b"M4P ",
        b"mp42",
        b"isom",
        b"mp41",
        b"qt  ",
        b"3gp4",
        b"3gp5",
        b"f4a ",
    }
)


def detect_audio_mime(raw: bytes, filename: str = "") -> str | None:
    """Validate audio container magic bytes to reject spoofed non-audio payloads."""
    if not raw or len(raw) < 4:
        return None
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw[:3] == b"ID3" or (raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] in _ALLOWED_FTYP_AUDIO_BRANDS:
        return "audio/mp4"
    if raw[:4] == b"OggS":
        return "audio/ogg"
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"
    if raw[:4] == b"fLaC":
        return "audio/flac"
    return None


def build_minimal_silent_wav(duration_ms: int = 250, sample_rate: int = 16000) -> bytes:
    """Generate a tiny valid 16kHz 16-bit mono silent WAV buffer for endpoint testing."""
    frames = max(160, int(sample_rate * max(50, min(duration_ms, 2000)) / 1000))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * frames, *([0] * frames)))
    return buf.getvalue()


def find_reusable_profile_key(app_config: Any, target_base_url: str) -> tuple[str, str]:
    """Find a matching-host model profile API key (active profile prioritized)."""
    target_host = _hostname_of(target_base_url)
    if not target_host:
        return "", ""
    profiles: dict[str, Any] = getattr(app_config, "profiles", None) or {}
    active_name = getattr(app_config, "active_profile", None) or ""
    ordered: list[str] = []
    if active_name in profiles:
        ordered.append(active_name)
    for name in profiles:
        if name not in ordered:
            ordered.append(name)

    for name in ordered:
        prof = profiles[name]
        prof_host = _hostname_of(getattr(prof, "base_url", "") or "")
        if not prof_host:
            provider = str(getattr(prof, "provider", "") or "")
            if provider == "openai":
                prof_host = "api.openai.com"
        if prof_host != target_host:
            continue
        key = ""
        if hasattr(prof, "effective_api_key"):
            key = str(prof.effective_api_key() or "").strip()
        else:
            key = str(getattr(prof, "api_key", "") or "").strip()
        if key:
            return name, key
    return "", ""


def detect_reusable_voice_suggestion(app_config: Any) -> dict[str, Any] | None:
    """Suggest 1-click voice activation when an existing model profile matches a known STT host."""
    voice_cfg = getattr(app_config, "voice", None)
    if voice_cfg is not None and voice_cfg.enabled:
        return None
    for preset in VOICE_PRESETS:
        if not preset.get("requires_key"):
            continue
        base_url = str(preset.get("base_url") or "")
        prof_name, key = find_reusable_profile_key(app_config, base_url)
        if prof_name and key:
            return {
                "preset": preset["id"],
                "label": preset["label"],
                "profile_name": prof_name,
                "base_url": base_url,
                "model": preset["model"],
            }
    return None


def resolve_voice_api_key(app_config: Any, voice_cfg: VoiceConfig | None) -> tuple[str, str]:
    """Resolve effective API key and source label for the active VoiceConfig."""
    if voice_cfg is None:
        return "", ""
    direct = voice_cfg.api_key.strip()
    if direct:
        return direct, "voice_key"
    if voice_cfg.reuse_profile_key and voice_cfg.base_url.strip():
        prof_name, prof_key = find_reusable_profile_key(app_config, voice_cfg.base_url)
        if prof_name and prof_key:
            return prof_key, f"profile:{prof_name}"
    preset_meta = VOICE_PRESETS_BY_ID.get(voice_cfg.preset)
    env_var = str(preset_meta.get("env_var") or "").strip() if preset_meta else ""
    if env_var:
        env_key = os.environ.get(env_var, "").strip()
        if env_key:
            return env_key, "env"
    if _is_loopback_url(voice_cfg.base_url):
        return "", "local"
    return "", ""


def diagnose_voice_error(exc: Exception, *, base_url: str) -> dict[str, Any]:
    """Translate raw STT HTTP / network failures into plain-Chinese guidance."""
    status_code: int | None = None
    body_snippet = ""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status_code = exc.response.status_code
        try:
            body_snippet = exc.response.text[:300].lower()
        except Exception:
            body_snippet = ""
    text_lower = f"{exc} {body_snippet}".lower()

    if status_code in (401, 403):
        return {
            "code": "auth_error",
            "message": "语音服务 API Key 无效或没有权限",
            "hint": "请检查 API Key 是否完整有效，或确认该 Key 支持语音转写接口。",
        }
    if (
        status_code in (402, 429)
        or "insufficient_quota" in text_lower
        or "balance" in text_lower
    ):
        return {
            "code": "quota_error",
            "message": "语音服务额度不足或请求过于频繁",
            "hint": "请检查对应服务商的余额或调用频次限制。",
        }
    if status_code == 413:
        return {
            "code": "too_large",
            "message": "音频文件过大",
            "hint": "单次录音建议不超过 60 秒或 15 MB。",
        }
    if status_code in (404, 405):
        return {
            "code": "not_found",
            "message": "未找到 /audio/transcriptions 语音接口",
            "hint": "请核对接口地址（Base URL 通常以 /v1 结尾）和模型名称。",
        }
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)):
        return {
            "code": "timeout",
            "message": "语音转写超时",
            "hint": "请检查网络连接，或尝试缩短单次录音时长。",
        }
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, OSError)):
        if _is_loopback_url(base_url):
            return {
                "code": "local_unreachable",
                "message": "未检测到本地语音服务",
                "hint": "请确认本地 Whisper / Speaches 服务已启动且端口正确。",
            }
        return {
            "code": "network_error",
            "message": "无法连接到语音服务服务器",
            "hint": "请检查网络连接或本地代理设置。",
        }
    return {
        "code": "upstream_error",
        "message": f"语音转写失败：{exc}",
        "hint": "请核对语音服务商配置与网络环境。",
    }


def _safe_audio_filename(raw_name: str, mime: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", Path(raw_name.replace("\\", "/")).name).strip()
    if clean and clean not in {".", ".."}:
        return clean
    ext_map = {
        "audio/wav": ".wav",
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "audio/ogg": ".ogg",
        "audio/webm": ".webm",
        "audio/flac": ".flac",
    }
    return f"audio{ext_map.get(mime, '.wav')}"


async def transcribe_audio(
    raw_bytes: bytes,
    *,
    filename: str,
    voice_cfg: VoiceConfig,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_seconds: float = 45.0,
) -> str:
    """Transcribe audio bytes through an OpenAI-compatible `/audio/transcriptions` endpoint."""
    if not raw_bytes:
        raise ValueError("音频数据为空。")
    if len(raw_bytes) > MAX_AUDIO_BYTES:
        raise ValueError(f"音频文件超过大小限制（最大 {MAX_AUDIO_BYTES // (1024 * 1024)} MB）。")
    mime = detect_audio_mime(raw_bytes, filename)
    if mime is None:
        raise ValueError("不支持或无效的音频格式（支持 WAV/MP3/M4A/OGG/WebM/FLAC）。")
    base_url = voice_cfg.base_url.strip().rstrip("/")
    if not base_url:
        raise ValueError("请先配置语音服务接口地址（Base URL）。")
    if not voice_cfg.model.strip():
        raise ValueError("请先配置语音识别模型名称。")

    endpoint = (
        base_url
        if base_url.endswith("/audio/transcriptions")
        else f"{base_url}/audio/transcriptions"
    )
    headers: dict[str, str] = {}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    data: dict[str, str] = {"model": voice_cfg.model.strip()}
    lang = voice_cfg.language.strip().lower()
    if lang and lang != "auto":
        data["language"] = lang

    safe_name = _safe_audio_filename(filename, mime)
    files = {"file": (safe_name, raw_bytes, mime)}

    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(timeout_seconds)}
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        resp = await client.post(endpoint, headers=headers, data=data, files=files)
        resp.raise_for_status()
        content_type = (resp.headers.get("content-type") or "").lower()
        if "json" in content_type:
            payload = resp.json()
            if isinstance(payload, dict):
                return str(payload.get("text") or "").strip()
            return ""
        text = resp.text.strip()
        if text.startswith("{"):
            try:
                import json

                payload = json.loads(text)
                if isinstance(payload, dict) and "text" in payload:
                    return str(payload.get("text") or "").strip()
            except Exception:
                pass
        return text


def _extract_assistant_text(result: Any) -> str:
    messages = list(getattr(result, "messages", None) or [])
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            content = getattr(msg, "content", None)
            if isinstance(content, list):
                return "".join(b.text for b in content if isinstance(b, TextContent)).strip()
            if isinstance(content, str):
                return content.strip()
            break
    return ""


async def polish_transcript(
    raw_text: str,
    *,
    runtime: Any,
    memory_snippet: str = "",
    timeout_seconds: float = 8.0,
) -> tuple[str, bool]:
    """Run a zero-tool stateless LLM cleanup pass (de-filler, punctuation, memory-aware terms).

    Falls back gracefully to `(raw_text, False)` on short input, missing provider, error, or timeout.
    Never writes to SQLite sessions and never closes the shared provider.
    """
    clean_raw = str(raw_text or "").strip()
    if len(clean_raw) < 3:
        return clean_raw, False
    provider, model = runtime.active_provider_and_model()
    if provider is None or model is None:
        return clean_raw, False

    glossary = memory_snippet.strip()[:600]
    system_prompt = (
        "你是一个语音转写文本润色器。请将用户的口语转写文本整理为清晰、自然的书面指令："
        "1) 去除「嗯、呃、啊、那个、就是说」等无意义口癖和重复停顿；"
        "2) 补全正确的中文/英文标点；"
        "3) 保持原意、语气与所有事实细节不变，不要回答或执行用户的指令；"
        "4) 仅输出润色后的纯文本，不要加引号、前缀或解释。"
    )
    user_parts = []
    if glossary:
        user_parts.append(f"专有名词参考（仅供纠正同音错别字，勿复述）：\n{glossary}\n")
    user_parts.append(f"原始语音转写：\n{clean_raw}")
    prompt = "\n".join(user_parts)

    agent = Agent(
        provider=provider,
        model=model,
        system_prompt=system_prompt,
        tools=[],
        thinking_level=None,
    )
    try:
        async with asyncio.timeout(max(2.0, timeout_seconds)):
            result = await agent.prompt(prompt)
        polished = _extract_assistant_text(result).strip()
        if polished and polished != clean_raw:
            return polished, True
        return clean_raw, False
    except Exception:
        return clean_raw, False
    finally:
        try:
            await agent.aclose()
        except Exception:
            pass
