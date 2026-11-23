from __future__ import annotations

import json
from pathlib import Path

import pytest

from personal_agent.config import (
    AppConfig,
    ModelProfile,
    build_provider_and_model,
    detect_magpie_base_url,
    load_config,
    save_config,
)
from personal_agent.paths import AgentPaths


def test_paths_isolated_from_tau_and_octo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("PERSONAL_AGENT_HOME", raising=False)
    default_paths = AgentPaths()
    assert default_paths.home.name == ".personal-agent"
    assert ".tau" not in str(default_paths.home)
    assert ".octo" not in str(default_paths.home)

    custom_home = tmp_path / "pa-home"
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(custom_home))
    overridden = AgentPaths()
    assert overridden.home == custom_home
    assert overridden.config_path == custom_home / "config.json"
    assert overridden.database_path == custom_home / "personal_agent.db"


def test_multi_profile_config_roundtrip_and_v1_migration(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    assert load_config(paths).active is None

    # Simulate legacy v1 config file
    paths.home.mkdir(parents=True, exist_ok=True)
    paths.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "active": {
                    "provider": "openai-compatible",
                    "model": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "api_key": "sk-v1",
                },
            }
        ),
        encoding="utf-8",
    )
    migrated = load_config(paths)
    assert migrated.active_profile == "default"
    assert migrated.active is not None
    assert migrated.active.model == "deepseek-chat"

    # Save multiple profiles (v2)
    migrated.upsert_profile(
        "magpie",
        ModelProfile(
            provider="magpie",
            model="group/daily",
            base_url="http://127.0.0.1:3425/v1",
            api_key="",
            thinking_level="medium",
        ),
        activate=True,
    )
    save_config(migrated, paths)

    reloaded = load_config(paths)
    assert reloaded.schema_version == 2
    assert reloaded.active_profile == "magpie"
    assert set(reloaded.list_profile_names()) == {"default", "magpie"}
    assert reloaded.active is not None
    assert reloaded.active.thinking_level == "medium"
    assert reloaded.active.effective_api_key() == "magpie"


def test_magpie_env_detection_and_provider_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAGPIE_ADDR", "127.0.0.1:4425")
    assert detect_magpie_base_url() == "http://127.0.0.1:4425/v1"

    profile = ModelProfile(provider="magpie", model="deepseek/deepseek-chat", base_url="")
    provider, model = build_provider_and_model(profile)
    assert getattr(model, "id", "") == "deepseek/deepseek-chat"
    assert provider is not None
