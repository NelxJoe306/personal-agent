from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from pi_python.providers import (
    AnthropicProvider,
    DeepSeekProvider,
    OpenAICompletionsProvider,
    OpenAIProvider,
)

from .paths import AgentPaths

ProviderKind = Literal["openai-compatible", "deepseek", "openai", "anthropic"]

PROVIDER_DEFAULTS: dict[ProviderKind, dict[str, Any]] = {
    "openai-compatible": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "env_var": "OPENAI_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "env_var": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "env_var": "OPENAI_API_KEY",
    },
    "anthropic": {
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
        "env_var": "ANTHROPIC_API_KEY",
    },
}


@dataclass(slots=True)
class ModelProfile:
    provider: ProviderKind = "openai-compatible"
    model: str = "deepseek-chat"
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    context_window: int = 128_000
    max_tokens: int = 8_192

    def effective_api_key(self) -> str:
        if self.api_key.strip():
            return self.api_key.strip()
        env_var = PROVIDER_DEFAULTS[self.provider]["env_var"]
        return os.environ.get(env_var, "").strip()


@dataclass(slots=True)
class AppConfig:
    active: ModelProfile | None = None
    schema_version: int = 1


def load_config(paths: AgentPaths | None = None) -> AppConfig:
    resolved = paths or AgentPaths()
    if not resolved.config_path.exists():
        return AppConfig()
    raw = json.loads(resolved.config_path.read_text(encoding="utf-8"))
    active_raw = raw.get("active")
    if not isinstance(active_raw, dict):
        return AppConfig(schema_version=int(raw.get("schema_version", 1)))
    provider = active_raw.get("provider", "openai-compatible")
    if provider not in PROVIDER_DEFAULTS:
        provider = "openai-compatible"
    profile = ModelProfile(
        provider=provider,
        model=str(active_raw.get("model", "")).strip(),
        base_url=str(active_raw.get("base_url", "")).strip(),
        api_key=str(active_raw.get("api_key", "")),
        context_window=int(active_raw.get("context_window", 128_000)),
        max_tokens=int(active_raw.get("max_tokens", 8_192)),
    )
    return AppConfig(active=profile, schema_version=int(raw.get("schema_version", 1)))


def save_config(config: AppConfig, paths: AgentPaths | None = None) -> Path:
    resolved = paths or AgentPaths()
    resolved.home.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": config.schema_version,
        "active": asdict(config.active) if config.active is not None else None,
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", dir=resolved.home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, resolved.config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return resolved.config_path


def build_provider_and_model(profile: ModelProfile) -> tuple[Any, Any]:
    api_key = profile.effective_api_key()
    base_url = profile.base_url.strip().rstrip("/")
    model_id = profile.model.strip()
    if not model_id:
        raise ValueError("Model name cannot be empty")

    if profile.provider == "openai-compatible":
        if not base_url:
            base_url = PROVIDER_DEFAULTS["openai-compatible"]["base_url"]
        provider = OpenAICompletionsProvider(
            base_url=base_url,
            name="openai-compatible",
            api_key=api_key or None,
        )
        model = provider.model(
            model_id,
            context_window=max(4096, profile.context_window),
            max_tokens=max(256, profile.max_tokens),
        )
        return provider, model

    if not api_key:
        env_var = PROVIDER_DEFAULTS[profile.provider]["env_var"]
        raise ValueError(f"Missing API key for {profile.provider} (set in /setup or {env_var})")

    if profile.provider == "deepseek":
        provider = DeepSeekProvider(
            api_key=api_key,
            base_url=base_url or PROVIDER_DEFAULTS["deepseek"]["base_url"],
        )
        return provider, model_id

    if profile.provider == "openai":
        provider = OpenAIProvider(
            api_key=api_key,
            base_url=base_url or PROVIDER_DEFAULTS["openai"]["base_url"],
        )
        return provider, model_id

    if profile.provider == "anthropic":
        provider = AnthropicProvider(
            api_key=api_key,
            base_url=base_url or PROVIDER_DEFAULTS["anthropic"]["base_url"],
        )
        return provider, model_id

    raise ValueError(f"Unsupported provider: {profile.provider}")
