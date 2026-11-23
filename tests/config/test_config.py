from __future__ import annotations

from pathlib import Path

import pytest

from personal_agent.config import AppConfig, ModelProfile, load_config, save_config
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


def test_config_roundtrip(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    assert load_config(paths).active is None

    profile = ModelProfile(
        provider="openai-compatible",
        model="deepseek-chat",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-test-123",
    )
    save_config(AppConfig(active=profile), paths)
    loaded = load_config(paths)
    assert loaded.active is not None
    assert loaded.active.provider == "openai-compatible"
    assert loaded.active.model == "deepseek-chat"
    assert loaded.active.base_url == "https://api.deepseek.com/v1"
    assert loaded.active.api_key == "sk-test-123"
