from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from pi_python.providers import (
    AnthropicProvider,
    DeepSeekProvider,
    OpenAICompletionsProvider,
    OpenAIProvider,
)

from .paths import AgentPaths

ProviderKind = Literal["magpie", "openai-compatible", "deepseek", "openai", "anthropic"]
ThinkingLevel = Literal["off", "minimal", "low", "medium", "high"]

THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("off", "minimal", "low", "medium", "high")
CONFIG_SCHEMA_VERSION = 2


def validate_thinking_level(level: str) -> ThinkingLevel:
    clean = str(level).strip().lower()
    if clean not in THINKING_LEVELS:
        allowed = ", ".join(THINKING_LEVELS)
        raise ValueError(f"无效的推理强度 '{level}'（可选值: {allowed}）")
    return clean  # type: ignore[return-value]

PROVIDER_DEFAULTS: dict[ProviderKind, dict[str, Any]] = {
    "magpie": {
        "base_url": "http://127.0.0.1:3425/v1",
        "model": "deepseek/deepseek-chat",
        "env_var": "MAGPIE_GATEWAY_KEY",
    },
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


def detect_magpie_base_url() -> str:
    env_addr = os.environ.get("MAGPIE_ADDR", "").strip()
    if env_addr:
        url = env_addr if env_addr.startswith(("http://", "https://")) else f"http://{env_addr}"
        return url.rstrip("/") + "/v1" if not url.rstrip("/").endswith("/v1") else url.rstrip("/")
    gateway_file = Path.home() / ".config" / "magpie" / "gateway.json"
    if gateway_file.is_file():
        try:
            data = json.loads(gateway_file.read_text(encoding="utf-8"))
            addr = str(data.get("addr") or data.get("listen") or "").strip()
            if addr:
                url = addr if addr.startswith(("http://", "https://")) else f"http://{addr}"
                return url.rstrip("/") + "/v1" if not url.rstrip("/").endswith("/v1") else url.rstrip("/")
        except Exception:
            pass
    return str(PROVIDER_DEFAULTS["magpie"]["base_url"])


@dataclass(slots=True)
class ModelProfile:
    provider: ProviderKind = "magpie"
    model: str = "deepseek/deepseek-chat"
    base_url: str = "http://127.0.0.1:3425/v1"
    api_key: str = ""
    thinking_level: ThinkingLevel = "off"
    context_window: int = 128_000
    max_tokens: int = 8_192
    resolved_model: str = ""

    def effective_api_key(self) -> str:
        if self.api_key.strip():
            return self.api_key.strip()
        env_var = PROVIDER_DEFAULTS[self.provider]["env_var"]
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            return env_val
        if self.provider == "magpie":
            return "magpie"
        return ""


@dataclass(slots=True)
class AppConfig:
    active_profile: str | None = None
    profiles: dict[str, ModelProfile] = field(default_factory=dict)
    schema_version: int = CONFIG_SCHEMA_VERSION

    @property
    def active(self) -> ModelProfile | None:
        if self.active_profile and self.active_profile in self.profiles:
            return self.profiles[self.active_profile]
        return None

    @active.setter
    def active(self, profile: ModelProfile | None) -> None:
        if profile is None:
            self.active_profile = None
            return
        name = self.active_profile or "default"
        self.profiles[name] = profile
        self.active_profile = name

    def upsert_profile(self, name: str, profile: ModelProfile, *, activate: bool = True) -> str:
        clean = name.strip() or "default"
        self.profiles[clean] = profile
        if activate:
            self.active_profile = clean
        return clean

    def select_profile(self, name: str) -> ModelProfile:
        clean = name.strip()
        if clean not in self.profiles:
            raise KeyError(f"Profile not found: {clean}")
        self.active_profile = clean
        return self.profiles[clean]

    def delete_profile(self, name: str) -> None:
        clean = name.strip()
        if clean not in self.profiles:
            raise KeyError(f"Profile not found: {clean}")
        del self.profiles[clean]
        if self.active_profile == clean:
            self.active_profile = next(iter(self.profiles), None)

    def list_profile_names(self) -> list[str]:
        return list(self.profiles.keys())


def _load_credentials(paths: AgentPaths) -> dict[str, str]:
    if not paths.credentials_path.exists():
        return {}
    try:
        raw = json.loads(paths.credentials_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}
    except Exception:
        pass
    return {}


def _save_credentials(paths: AgentPaths, secrets: dict[str, str]) -> None:
    paths.home.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in secrets.items() if v.strip()}
    fd, tmp_name = tempfile.mkstemp(prefix=".creds-", dir=paths.home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(clean, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, paths.credentials_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _parse_profile(raw: dict[str, Any], *, secret_key: str = "") -> ModelProfile:
    provider = raw.get("provider", "openai-compatible")
    if provider not in PROVIDER_DEFAULTS:
        provider = "openai-compatible"
    thinking = raw.get("thinking_level", "off")
    if thinking not in THINKING_LEVELS:
        thinking = "off"
    inline_key = str(raw.get("api_key", "")).strip()
    return ModelProfile(
        provider=provider,  # type: ignore[arg-type]
        model=str(raw.get("model", "")).strip(),
        base_url=str(raw.get("base_url", "")).strip(),
        api_key=secret_key or inline_key,
        thinking_level=thinking,  # type: ignore[arg-type]
        context_window=int(raw.get("context_window", 128_000)),
        max_tokens=int(raw.get("max_tokens", 8_192)),
        resolved_model=str(raw.get("resolved_model", "")).strip(),
    )


def load_config(paths: AgentPaths | None = None) -> AppConfig:
    resolved = paths or AgentPaths()
    if not resolved.config_path.exists():
        return AppConfig()
    raw = json.loads(resolved.config_path.read_text(encoding="utf-8"))
    version = int(raw.get("schema_version", 1))
    secrets = _load_credentials(resolved)

    # v2 multi-profile schema
    profiles_raw = raw.get("profiles")
    if isinstance(profiles_raw, dict):
        profiles: dict[str, ModelProfile] = {}
        for name, item in profiles_raw.items():
            if isinstance(name, str) and isinstance(item, dict):
                profiles[name] = _parse_profile(item, secret_key=secrets.get(name, ""))
        active_name = raw.get("active_profile")
        if not isinstance(active_name, str) or active_name not in profiles:
            active_name = next(iter(profiles), None)
        return AppConfig(
            active_profile=active_name,
            profiles=profiles,
            schema_version=max(version, CONFIG_SCHEMA_VERSION),
        )

    # Smooth migration from v1 single-profile schema
    active_raw = raw.get("active")
    if isinstance(active_raw, dict):
        profile = _parse_profile(active_raw, secret_key=secrets.get("default", ""))
        return AppConfig(
            active_profile="default",
            profiles={"default": profile},
            schema_version=CONFIG_SCHEMA_VERSION,
        )

    return AppConfig(schema_version=CONFIG_SCHEMA_VERSION)


def save_config(config: AppConfig, paths: AgentPaths | None = None) -> Path:
    resolved = paths or AgentPaths()
    resolved.home.mkdir(parents=True, exist_ok=True)
    secrets: dict[str, str] = {}
    profiles_payload: dict[str, dict[str, Any]] = {}
    for name, prof in config.profiles.items():
        validate_thinking_level(prof.thinking_level)
        data = asdict(prof)
        key_val = str(data.pop("api_key", "")).strip()
        if key_val:
            secrets[name] = key_val
        profiles_payload[name] = data

    _save_credentials(resolved, secrets)

    payload = {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "active_profile": config.active_profile,
        "profiles": profiles_payload,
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

    if profile.provider in ("openai-compatible", "magpie"):
        if not base_url:
            base_url = (
                detect_magpie_base_url()
                if profile.provider == "magpie"
                else str(PROVIDER_DEFAULTS["openai-compatible"]["base_url"])
            )
        provider = OpenAICompletionsProvider(
            base_url=base_url,
            name=profile.provider,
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


async def fetch_api_models(
    provider: ProviderKind,
    base_url: str = "",
    api_key: str = "",
    *,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Query the provider's live /models endpoint to retrieve exact model IDs."""
    resolved_base = base_url.strip().rstrip("/")
    if not resolved_base:
        resolved_base = (
            detect_magpie_base_url()
            if provider == "magpie"
            else str(PROVIDER_DEFAULTS[provider]["base_url"])
        ).rstrip("/")

    effective_key = api_key.strip()
    if not effective_key:
        env_var = PROVIDER_DEFAULTS[provider]["env_var"]
        effective_key = os.environ.get(env_var, "").strip()
        if not effective_key and provider == "magpie":
            effective_key = "magpie"

    headers: dict[str, str] = {"Accept": "application/json"}
    if provider == "anthropic":
        url = resolved_base if resolved_base.endswith("/models") else (
            f"{resolved_base}/models" if resolved_base.endswith("/v1") else f"{resolved_base}/v1/models"
        )
        if effective_key:
            headers["x-api-key"] = effective_key
        headers["anthropic-version"] = "2023-06-01"
    else:
        if resolved_base.endswith("/models"):
            url = resolved_base
        elif resolved_base.endswith("/v1") or provider == "openai-compatible":
            url = f"{resolved_base}/models"
        else:
            url = f"{resolved_base}/v1/models"
        if effective_key:
            headers["Authorization"] = f"Bearer {effective_key}"

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_seconds)
    try:
        response = await http.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    finally:
        if owns_client:
            await http.aclose()

    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []

    seen: set[str] = set()
    models: list[str] = []
    for item in items:
        model_id = str(item.get("id", "")).strip() if isinstance(item, dict) else str(item).strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
    return models
