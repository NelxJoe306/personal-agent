from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

MAX_AUDIO_BYTES = 15 * 1024 * 1024  # 15 MiB cap per audio upload / recording
AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".wav", ".mp3", ".m4a", ".ogg", ".webm", ".flac"}
)

VoicePostAction = Literal["fill", "send"]
VoiceCapsuleAction = Literal["chief_send", "fill_main", "copy"]

VOICE_POST_ACTIONS: tuple[VoicePostAction, ...] = ("fill", "send")
VOICE_CAPSULE_ACTIONS: tuple[VoiceCapsuleAction, ...] = ("chief_send", "fill_main", "copy")

VOICE_PRESETS: list[dict[str, Any]] = [
    {
        "id": "siliconflow",
        "label": "硅基流动 SenseVoice（推荐 · 国内极速）",
        "description": "中文/中英混读标点极准，延迟低且性价比高；若已配置硅基流动模型可一键复用 Key。",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "FunAudioLLM/SenseVoiceSmall",
        "requires_key": True,
        "env_var": "SILICONFLOW_API_KEY",
        "key_guide_url": "https://cloud.siliconflow.cn/account/ak",
        "match_hosts": ["api.siliconflow.cn"],
    },
    {
        "id": "openai",
        "label": "OpenAI 语音转写",
        "description": "使用 OpenAI gpt-4o-mini-transcribe，多语种准确度高。",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini-transcribe",
        "requires_key": True,
        "env_var": "OPENAI_API_KEY",
        "key_guide_url": "https://platform.openai.com/api-keys",
        "match_hosts": ["api.openai.com"],
    },
    {
        "id": "groq",
        "label": "Groq Whisper（极速）",
        "description": "超快推理速度，适合高频短语音指令。",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "whisper-large-v3-turbo",
        "requires_key": True,
        "env_var": "GROQ_API_KEY",
        "key_guide_url": "https://console.groq.com/keys",
        "match_hosts": ["api.groq.com"],
    },
    {
        "id": "local_whisper",
        "label": "本地兼容服务（Whisper / Speaches）",
        "description": "连接本机 OpenAI 兼容语音转写服务（如 127.0.0.1:8000/v1），无需 API Key。",
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "whisper-1",
        "requires_key": False,
        "env_var": "",
        "key_guide_url": "",
        "match_hosts": ["127.0.0.1", "localhost"],
    },
    {
        "id": "custom",
        "label": "自定义 OpenAI 兼容语音接口",
        "description": "连接任意实现 /audio/transcriptions 的兼容服务。",
        "base_url": "",
        "model": "whisper-1",
        "requires_key": True,
        "env_var": "",
        "key_guide_url": "",
        "match_hosts": [],
    },
]

VOICE_PRESETS_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in VOICE_PRESETS}


@dataclass(slots=True)
class VoiceConfig:
    """User voice-input configuration (api_key is stored in isolated credentials/ snapshot)."""

    enabled: bool = False
    preset: str = "siliconflow"
    base_url: str = "https://api.siliconflow.cn/v1"
    model: str = "FunAudioLLM/SenseVoiceSmall"
    api_key: str = ""
    reuse_profile_key: bool = True
    language: str = "zh"
    polish_enabled: bool = True
    post_action: VoicePostAction = "fill"
    capsule_action: VoiceCapsuleAction = "chief_send"

    def to_public_dict(self, *, key_source: str = "", ready: bool = False) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "preset": self.preset,
            "base_url": self.base_url,
            "model": self.model,
            "has_api_key": bool(self.api_key.strip()),
            "reuse_profile_key": bool(self.reuse_profile_key),
            "language": self.language,
            "polish_enabled": bool(self.polish_enabled),
            "post_action": self.post_action,
            "capsule_action": self.capsule_action,
            "key_source": key_source,
            "ready": ready,
        }


@dataclass(frozen=True, slots=True)
class TranscriptResult:
    raw_text: str
    text: str
    polished: bool
    duration_ms: int
    preset: str
    model: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "text": self.text,
            "polished": self.polished,
            "duration_ms": self.duration_ms,
            "preset": self.preset,
            "model": self.model,
        }
