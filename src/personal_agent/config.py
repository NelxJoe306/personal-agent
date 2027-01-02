from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit
from uuid import UUID, uuid4

import httpx
from pi_python.models import ModelCatalog, ModelInfo
from pi_python.providers import (
    AnthropicProvider,
    DeepSeekProvider,
    OpenAICompletionsProvider,
    OpenAIProvider,
)

from .browser.base import BrowserConfig
from .herdr.base import HerdrConfig
from .paths import AgentPaths
from .voice.base import (
    VOICE_CAPSULE_ACTIONS,
    VOICE_POST_ACTIONS,
    VoiceConfig,
)
from .permissions import PERMISSION_MODES
from .provider_router import FailoverProvider, ProviderTarget
from .runtime_ext import RuntimeTimeouts
from .weather import MAX_WEATHER_CITIES, WeatherCityConfig

logger = logging.getLogger(__name__)

ProviderKind = Literal["magpie", "openai-compatible", "deepseek", "openai", "anthropic"]
ThinkingLevel = Literal["off", "minimal", "low", "medium", "high"]

THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("off", "minimal", "low", "medium", "high")
CONFIG_SCHEMA_VERSION = 2
VOICE_CREDENTIAL_KEY = "__pa_voice_api_key__"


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


def _environment_api_key(provider: ProviderKind, base_url: str) -> str:
    default_url = detect_magpie_base_url() if provider == "magpie" else str(PROVIDER_DEFAULTS[provider]["base_url"])
    try:
        target = urlsplit(base_url or default_url)
        default = urlsplit(default_url)
        def origin(url: SplitResult) -> tuple[str, str | None, int]:
            port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
            return url.scheme, url.hostname, port

        allowed = origin(target) == origin(default)
        if provider == "magpie":
            allowed = allowed and target.hostname in {"localhost", "127.0.0.1", "::1"}
    except ValueError:
        return ""
    if not allowed or target.username is not None or target.password is not None:
        return ""
    return os.environ.get(PROVIDER_DEFAULTS[provider]["env_var"], "").strip()


DEFAULT_CONTEXT_WINDOW = 1_000_000


@dataclass(slots=True)
class ModelProfile:
    provider: ProviderKind = "magpie"
    model: str = "deepseek/deepseek-chat"
    base_url: str = "http://127.0.0.1:3425/v1"
    api_key: str = ""
    thinking_level: ThinkingLevel = "off"
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_tokens: int = 8_192
    resolved_model: str = ""
    fallback_profiles: list[str] = field(default_factory=list)
    cooldown_seconds: float = 60.0

    def effective_api_key(self) -> str:
        if self.api_key.strip():
            return self.api_key.strip()
        base_url = self.base_url.strip()
        if self.provider == "magpie" and not base_url:
            base_url = detect_magpie_base_url()
        env_val = _environment_api_key(self.provider, base_url)
        if env_val:
            return env_val
        if self.provider == "magpie":
            return "magpie"
        return ""


@dataclass(slots=True)
class AppConfig:
    active_profile: str | None = None
    profiles: dict[str, ModelProfile] = field(default_factory=dict)
    timeouts: RuntimeTimeouts = field(default_factory=RuntimeTimeouts)
    extra_skill_paths: list[str] = field(default_factory=list)
    browser: BrowserConfig | None = None
    herdr: HerdrConfig | None = None
    voice: VoiceConfig | None = None
    permission_mode: str = ""
    allow_fake_ip: bool = False
    weather_cities: list[WeatherCityConfig] = field(default_factory=list)
    schema_version: int = CONFIG_SCHEMA_VERSION
    recovery_notice: str = ""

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


def _credential_snapshot_path(paths: AgentPaths, snapshot: str) -> Path:
    if not isinstance(snapshot, str) or UUID(snapshot).hex != snapshot:
        raise ValueError("Invalid credential snapshot ID")
    return paths.credentials_path.with_suffix("") / f"{snapshot}.json"


@contextmanager
def _config_lock(paths: AgentPaths) -> Iterator[None]:
    # Serialize readers, recovery and writes while their snapshots can be pruned.
    paths.home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(paths.home / ".config.lock", timeout=15.0)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        yield


def _referenced_snapshot(path: Path, paths: AgentPaths) -> Path | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("credential_snapshot") is not None:
            return _credential_snapshot_path(paths, raw["credential_snapshot"])
    except (FileNotFoundError, ValueError):
        pass
    return None


def _prune_credentials(paths: AgentPaths) -> None:
    try:
        current = _referenced_snapshot(paths.config_path, paths)
        if current is None or not current.is_file():
            return
        keep = {current, _referenced_snapshot(paths.config_backup_path, paths)}
        paths.credentials_path.unlink(missing_ok=True)
        for entry in current.parent.iterdir():
            # Only delete snapshots or temporary files generated by the atomic writer.
            stem = entry.stem if entry.suffix == ".json" else entry.name.removeprefix(".").partition("-")[0]
            temporary = entry.name.startswith(f".{stem}-")
            if entry.suffix != ".json" and not temporary:
                continue
            try:
                snapshot = _credential_snapshot_path(paths, stem)
            except ValueError:
                continue
            if (temporary or snapshot == entry) and entry not in keep:
                entry.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not clean up old credential snapshots: %s", exc)


def _load_credentials(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or any(not isinstance(value, str) for value in raw.values()):
        raise ValueError("Invalid credential snapshot")
    return raw


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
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
    fallbacks_raw = raw.get("fallback_profiles")
    fallbacks = (
        [str(x).strip() for x in fallbacks_raw if isinstance(x, str) and x.strip()]
        if isinstance(fallbacks_raw, list)
        else []
    )
    cooldown = float(raw.get("cooldown_seconds", 60.0))
    return ModelProfile(
        provider=provider,  # type: ignore[arg-type]
        model=str(raw.get("model", "")).strip(),
        base_url=str(raw.get("base_url", "")).strip(),
        api_key=secret_key or inline_key,
        thinking_level=thinking,  # type: ignore[arg-type]
        context_window=int(raw.get("context_window", DEFAULT_CONTEXT_WINDOW)),
        max_tokens=int(raw.get("max_tokens", 8_192)),
        resolved_model=str(raw.get("resolved_model", "")).strip(),
        fallback_profiles=fallbacks,
        cooldown_seconds=max(0.0, cooldown),
    )


def _parse_timeouts(raw: Any) -> RuntimeTimeouts:
    if not isinstance(raw, dict):
        return RuntimeTimeouts()
    # Seamlessly migrate untouched legacy auto-saved defaults (pre-tool_idle_timeout configs
    # with tool_execution_timeout=60 and run_timeout=300) to the new uncapped model-decided defaults,
    # while preserving any explicit user customizations.
    if (
        "tool_idle_timeout" not in raw
        and raw.get("tool_execution_timeout") in (60, 60.0)
        and raw.get("run_timeout") in (300, 300.0)
    ):
        return RuntimeTimeouts(
            model_request_timeout=float(raw.get("model_request_timeout", 60.0)),
            tool_execution_timeout=300.0,
            tool_idle_timeout=60.0,
            run_timeout=None,
            shutdown_grace_timeout=float(raw.get("shutdown_grace_timeout", 3.0)),
        )
    raw_run = raw.get("run_timeout", None)
    run_timeout: float | None = None
    if raw_run is not None:
        parsed_run = float(raw_run)
        run_timeout = parsed_run if parsed_run > 0 else None
    return RuntimeTimeouts(
        model_request_timeout=float(raw.get("model_request_timeout", 60.0)),
        tool_execution_timeout=float(raw.get("tool_execution_timeout", 300.0)),
        tool_idle_timeout=float(raw.get("tool_idle_timeout", 60.0)),
        run_timeout=run_timeout,
        shutdown_grace_timeout=float(raw.get("shutdown_grace_timeout", 3.0)),
    )


def _parse_extra_skill_paths(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        if isinstance(item, str):
            clean = item.strip()
            if clean and clean not in result:
                result.append(clean)
    return result


def _parse_browser_config(raw: Any) -> BrowserConfig | None:
    if not isinstance(raw, dict):
        return None
    skill_path = str(raw.get("skill_path", "")).strip()
    binary_dir = str(raw.get("binary_dir", "")).strip()
    adapter = str(raw.get("adapter", "ego_lite")).strip().lower() or "ego_lite"
    if not skill_path and not binary_dir:
        return None
    return BrowserConfig(adapter=adapter, skill_path=skill_path, binary_dir=binary_dir)


def _parse_herdr_config(raw: Any) -> HerdrConfig | None:
    if not isinstance(raw, dict):
        return None
    binary_dir = str(raw.get("binary_dir", "")).strip()
    hc_path = str(raw.get("hc_path", "")).strip()
    herdr_path = str(raw.get("herdr_path", "")).strip()
    skill_path = str(raw.get("skill_path", "")).strip()
    cfg = HerdrConfig(
        binary_dir=binary_dir,
        hc_path=hc_path,
        herdr_path=herdr_path,
        skill_path=skill_path,
    )
    return cfg if cfg.is_configured else None


def _parse_voice_config(raw: Any, *, secret_key: str = "") -> VoiceConfig | None:
    if not isinstance(raw, dict):
        return None
    inline_key = str(raw.get("api_key", "")).strip()
    post_action = str(raw.get("post_action", "fill")).strip().lower()
    if post_action not in VOICE_POST_ACTIONS:
        post_action = "fill"
    capsule_action = str(raw.get("capsule_action", "chief_send")).strip().lower()
    if capsule_action not in VOICE_CAPSULE_ACTIONS:
        capsule_action = "chief_send"
    return VoiceConfig(
        enabled=bool(raw.get("enabled", False)),
        preset=str(raw.get("preset", "siliconflow")).strip() or "siliconflow",
        base_url=str(raw.get("base_url", "https://api.siliconflow.cn/v1")).strip(),
        model=str(raw.get("model", "FunAudioLLM/SenseVoiceSmall")).strip(),
        api_key=secret_key or inline_key,
        reuse_profile_key=bool(raw.get("reuse_profile_key", True)),
        language=str(raw.get("language", "zh")).strip() or "zh",
        polish_enabled=bool(raw.get("polish_enabled", True)),
        post_action=post_action,  # type: ignore[arg-type]
        capsule_action=capsule_action,  # type: ignore[arg-type]
    )


def _parse_permission_mode(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    clean = raw.strip().lower()
    return clean if clean in PERMISSION_MODES else ""


def _parse_weather_cities(raw: Any) -> list[WeatherCityConfig]:
    if not isinstance(raw, list):
        return []
    parsed: list[WeatherCityConfig] = []
    for item in raw:
        city = WeatherCityConfig.from_dict(item)
        if city is not None:
            parsed.append(city)
        if len(parsed) >= MAX_WEATHER_CITIES:
            break
    return parsed


def _load_config_file(path: Path, paths: AgentPaths, *, legacy_credentials: bool = True) -> AppConfig:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config.json root must be a JSON object")
    snapshot = raw.get("credential_snapshot")
    if snapshot is not None:
        secrets = _load_credentials(_credential_snapshot_path(paths, snapshot))
    elif legacy_credentials and paths.credentials_path.is_file():
        secrets = _load_credentials(paths.credentials_path)
    else:
        secrets = {}
    version = int(raw.get("schema_version", 1))
    timeouts = _parse_timeouts(raw.get("timeouts"))
    extra_skill_paths = _parse_extra_skill_paths(raw.get("extra_skill_paths"))
    browser_cfg = _parse_browser_config(raw.get("browser"))
    herdr_cfg = _parse_herdr_config(raw.get("herdr"))
    voice_cfg = _parse_voice_config(
        raw.get("voice"), secret_key=secrets.get(VOICE_CREDENTIAL_KEY, "")
    )
    perm_mode = _parse_permission_mode(raw.get("permission_mode"))
    allow_fake_ip = bool(raw.get("allow_fake_ip", False))
    weather_cities = _parse_weather_cities(raw.get("weather_cities"))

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
            timeouts=timeouts,
            extra_skill_paths=extra_skill_paths,
            browser=browser_cfg,
            herdr=herdr_cfg,
            voice=voice_cfg,
            permission_mode=perm_mode,
            allow_fake_ip=allow_fake_ip,
            weather_cities=weather_cities,
            schema_version=max(version, CONFIG_SCHEMA_VERSION),
        )

    # Smooth migration from v1 single-profile schema
    active_raw = raw.get("active")
    if isinstance(active_raw, dict):
        profile = _parse_profile(active_raw, secret_key=secrets.get("default", ""))
        return AppConfig(
            active_profile="default",
            profiles={"default": profile},
            timeouts=timeouts,
            extra_skill_paths=extra_skill_paths,
            browser=browser_cfg,
            herdr=herdr_cfg,
            voice=voice_cfg,
            permission_mode=perm_mode,
            allow_fake_ip=allow_fake_ip,
            weather_cities=weather_cities,
            schema_version=CONFIG_SCHEMA_VERSION,
        )

    return AppConfig(
        timeouts=timeouts,
        extra_skill_paths=extra_skill_paths,
        browser=browser_cfg,
        herdr=herdr_cfg,
        voice=voice_cfg,
        permission_mode=perm_mode,
        allow_fake_ip=allow_fake_ip,
        weather_cities=weather_cities,
        schema_version=CONFIG_SCHEMA_VERSION,
    )


def _quarantine_corrupt_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    corrupt_copy = path.parent / f"{path.name}.corrupt.{stamp}"
    shutil.copy2(path, corrupt_copy)
    return corrupt_copy


def load_config(paths: AgentPaths | None = None) -> AppConfig:
    resolved = paths or AgentPaths()
    if not resolved.config_path.exists():
        return AppConfig()
    with _config_lock(resolved):
        try:
            return _load_or_recover_config(resolved)
        finally:
            _prune_credentials(resolved)


def _load_or_recover_config(resolved: AgentPaths) -> AppConfig:
    try:
        return _load_config_file(resolved.config_path, resolved)
    except Exception as exc:
        quarantined = _quarantine_corrupt_file(resolved.config_path)
        saved_note = f" (corrupt copy: {quarantined.name})" if quarantined else ""
        if resolved.config_backup_path.exists():
            try:
                recovered = _load_config_file(resolved.config_backup_path, resolved, legacy_credentials=False)
                backup = json.loads(resolved.config_backup_path.read_text(encoding="utf-8"))
                if not backup.get("credential_snapshot"):
                    backup = _snapshot_config(recovered, resolved)
                    _atomic_json(resolved.config_backup_path, backup)
                _atomic_json(resolved.config_path, backup)
                recovered.recovery_notice = (
                    f"config.json damaged ({type(exc).__name__}); "
                    f"auto-recovered from last_known_good backup{saved_note}."
                )
                return recovered
            except Exception:
                pass
        return AppConfig(
            recovery_notice=(
                f"config.json unreadable ({type(exc).__name__}); "
                f"started with empty defaults{saved_note}."
            )
        )


def _snapshot_config(config: AppConfig, paths: AgentPaths) -> dict[str, Any]:
    secrets: dict[str, str] = {}
    profiles: dict[str, dict[str, Any]] = {}
    for name, profile in config.profiles.items():
        validate_thinking_level(profile.thinking_level)
        data = asdict(profile)
        key = str(data.pop("api_key", "")).strip()
        if key:
            secrets[name] = key
        profiles[name] = data

    snapshot = uuid4().hex
    payload: dict[str, Any] = {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "active_profile": config.active_profile,
        "timeouts": asdict(config.timeouts),
        "profiles": profiles,
        "credential_snapshot": snapshot,
    }
    if config.extra_skill_paths:
        payload["extra_skill_paths"] = _parse_extra_skill_paths(config.extra_skill_paths)
    if config.browser is not None and config.browser.is_configured:
        payload["browser"] = asdict(config.browser)
    if config.herdr is not None and config.herdr.is_configured:
        payload["herdr"] = asdict(config.herdr)
    if config.voice is not None:
        voice_data = asdict(config.voice)
        voice_key = str(voice_data.pop("api_key", "")).strip()
        if voice_key:
            secrets[VOICE_CREDENTIAL_KEY] = voice_key
        payload["voice"] = voice_data
    _atomic_json(_credential_snapshot_path(paths, snapshot), secrets)
    clean_mode = _parse_permission_mode(config.permission_mode)
    if clean_mode:
        payload["permission_mode"] = clean_mode
    if config.allow_fake_ip:
        payload["allow_fake_ip"] = True
    if config.weather_cities:
        payload["weather_cities"] = [c.to_dict() for c in config.weather_cities[:MAX_WEATHER_CITIES]]
    return payload


def save_config(config: AppConfig, paths: AgentPaths | None = None) -> Path:
    resolved = paths or AgentPaths()
    with _config_lock(resolved):
        try:
            _save_config(config, resolved)
        finally:
            _prune_credentials(resolved)
    return resolved.config_path


def update_config(
    paths: AgentPaths,
    change: Callable[[AppConfig], bool],
    *,
    initial: AppConfig | None = None,
) -> AppConfig:
    """Read, modify and publish the latest configuration under one lock."""
    with _config_lock(paths):
        if paths.config_path.exists():
            config = _load_or_recover_config(paths)
        else:
            config = deepcopy(initial) if initial is not None else AppConfig()
        try:
            if change(config):
                _save_config(config, paths)
        finally:
            _prune_credentials(paths)
        return config


def _save_config(config: AppConfig, resolved: AgentPaths) -> None:
    payload = _snapshot_config(config, resolved)
    if resolved.config_path.exists():
        try:
            previous = _load_config_file(resolved.config_path, resolved)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        else:
            # New-format configs already point to an immutable credential snapshot.
            backup = json.loads(resolved.config_path.read_text(encoding="utf-8"))
            if not backup.get("credential_snapshot"):
                backup = _snapshot_config(previous, resolved)
            _atomic_json(resolved.config_backup_path, backup)
    _atomic_json(resolved.config_path, payload)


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
            reasoning=validate_thinking_level(profile.thinking_level) != "off",
            input=("text", "image"),
        )
        return provider, model

    if not api_key:
        env_var = PROVIDER_DEFAULTS[profile.provider]["env_var"]
        raise ValueError(f"Missing API key for {profile.provider} (set in /setup or {env_var})")

    if profile.provider == "deepseek":
        resolved_base_url = base_url or PROVIDER_DEFAULTS["deepseek"]["base_url"]
        if ModelCatalog.bundled().get("deepseek", model_id) is not None:
            provider = DeepSeekProvider(
                api_key=api_key,
                base_url=resolved_base_url,
            )
            return provider, model_id
        # `deepseek-chat` / `deepseek-reasoner` (and custom DeepSeek model IDs) are not in
        # pi_python's Responses API catalog; route them through DeepSeek's Chat Completions API.
        provider = OpenAICompletionsProvider(
            base_url=resolved_base_url,
            name="deepseek",
            api_key=api_key,
        )
        model = provider.model(
            model_id,
            context_window=max(4096, profile.context_window),
            max_tokens=max(256, profile.max_tokens),
            reasoning=(
                validate_thinking_level(profile.thinking_level) != "off"
                or "reasoner" in model_id.lower()
            ),
            input=("text",),
        )
        return provider, model

    if profile.provider == "openai":
        resolved_base_url = base_url or PROVIDER_DEFAULTS["openai"]["base_url"]
        provider = OpenAIProvider(
            api_key=api_key,
            base_url=resolved_base_url,
        )
        if provider.catalog.get(provider.name, model_id) is None:
            return provider, ModelInfo(
                id=model_id,
                provider=provider.name,
                api=provider.api,
                name=model_id,
                context_window=max(4096, profile.context_window),
                max_tokens=max(256, profile.max_tokens),
                reasoning=validate_thinking_level(profile.thinking_level) != "off",
                input=("text", "image"),
                base_url=resolved_base_url,
            )
        return provider, model_id

    if profile.provider == "anthropic":
        resolved_base_url = base_url or PROVIDER_DEFAULTS["anthropic"]["base_url"]
        provider = AnthropicProvider(
            api_key=api_key,
            base_url=resolved_base_url,
        )
        if provider.catalog.get(provider.name, model_id) is None:
            return provider, ModelInfo(
                id=model_id,
                provider=provider.name,
                api=provider.api,
                name=model_id,
                context_window=max(4096, profile.context_window),
                max_tokens=max(256, profile.max_tokens),
                reasoning=validate_thinking_level(profile.thinking_level) != "off",
                input=("text", "image"),
                base_url=resolved_base_url,
            )
        return provider, model_id

    raise ValueError(f"Unsupported provider: {profile.provider}")


def build_routed_provider(
    config: AppConfig,
    profile_name: str,
    *,
    profile_override: ModelProfile | None = None,
) -> tuple[Any, Any]:
    """Build primary provider wrapped in FailoverProvider when fallback_profiles are configured."""
    primary = profile_override or config.profiles[profile_name]
    prov, mdl = build_provider_and_model(primary)
    targets = [ProviderTarget(name=profile_name, provider=prov, model=mdl)]
    skipped: list[tuple[str, str]] = []
    seen = {profile_name}
    for fb_name in primary.fallback_profiles:
        if fb_name in seen:
            continue
        seen.add(fb_name)
        if fb_name not in config.profiles:
            skipped.append((fb_name, "profile not found"))
            continue
        try:
            fb_prov, fb_mdl = build_provider_and_model(config.profiles[fb_name])
            targets.append(ProviderTarget(name=fb_name, provider=fb_prov, model=fb_mdl))
        except Exception as exc:
            skipped.append((fb_name, f"{type(exc).__name__}: {exc}"))
            continue
    router = FailoverProvider(
        targets,
        cooldown_seconds=primary.cooldown_seconds,
        request_timeout=config.timeouts.model_request_timeout,
        skipped_fallbacks=skipped,
    )
    return router, mdl


async def fetch_api_model_catalog(
    provider: ProviderKind,
    base_url: str = "",
    api_key: str = "",
    *,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """Query the provider's live /models endpoint and map model ID -> human-readable display name."""
    resolved_base = base_url.strip().rstrip("/")
    if not resolved_base:
        resolved_base = (
            detect_magpie_base_url()
            if provider == "magpie"
            else str(PROVIDER_DEFAULTS[provider]["base_url"])
        ).rstrip("/")

    effective_key = api_key.strip()
    if not effective_key:
        effective_key = _environment_api_key(provider, resolved_base)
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
        return {}

    catalog: dict[str, str] = {}
    for item in items:
        if isinstance(item, dict):
            model_id = str(item.get("id", "")).strip()
            display = str(
                item.get("display_name") or item.get("magpie_label") or item.get("name") or ""
            ).strip()
        else:
            model_id = str(item).strip()
            display = ""
        if model_id and model_id not in catalog:
            catalog[model_id] = display or model_id
    return catalog


async def fetch_api_models(
    provider: ProviderKind,
    base_url: str = "",
    api_key: str = "",
    *,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Query the provider's live /models endpoint to retrieve exact model IDs."""
    catalog = await fetch_api_model_catalog(
        provider,
        base_url=base_url,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        client=client,
    )
    return list(catalog.keys())
