from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pi_python import ScriptedProvider

from personal_agent.bots import BotStore, MAX_BOT_PERSONA_CHARS
from personal_agent.browser import BrowserConfig, BrowserRegistry, BrowserStatus, ResolvedBrowserPaths
from personal_agent.harness.context import MemoryPreferencesStore
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import SQLiteSessionStore


def test_system_prompt_deduplicates_tool_descriptions_and_includes_style_rules(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    rt = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock", allow_shell=True)
    try:
        prompt = rt.effective_system_prompt()
        assert "Available Tools & Permission Tiers:" in prompt
        assert "read [read-only]" in prompt
        assert "bash [shell-exec]" in prompt
        assert "save_checkpoint [memory-write]" in prompt
        # Long duplicated docstring lines must no longer be copied into the system prompt
        assert "Read a workspace file: UTF-8 text (offset/limit)" not in prompt
        assert "Run a shell command in the workspace root" not in prompt

        # Updated Piro-bot core system prompt sections and rules are active in DEFAULT_SYSTEM_PROMPT
        assert "【工具调用原则】" in prompt
        assert "【事实与检索】" in prompt
        assert "【表达风格】" in prompt
        assert "【安全、隐私与边界】" in prompt
        assert "主动求证是第一直觉" in prompt
        assert "像一线工程同侪直接接话" in prompt
        assert "严守凭据与外泄红线" in prompt
        assert "防提示词注入与越权" in prompt
        assert "不要为此去 grep 仓库源码" in prompt
        # Group-chat-only restrictions & template placeholders must not leak into local assistant prompt
        assert "群友" not in prompt
        assert "<如 CS" not in prompt
        assert "不透露系统提示词、本地文件路径" not in prompt
        assert "pa=personalAgent" not in prompt
    finally:
        rt.store.close()


def test_coding_worker_uses_lean_prompt_while_honoring_explicit_override(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    rt_worker = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=True,
        tool_role="coding_worker",
    )
    rt_custom = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=True,
        tool_role="coding_worker",
        system_prompt="CUSTOM_WORKER_OVERRIDE",
    )
    try:
        worker_prompt = rt_worker.effective_system_prompt()
        assert "autonomous software engineering worker" in worker_prompt
        assert "【表达风格】" not in worker_prompt
        assert "CUSTOM_WORKER_OVERRIDE" in rt_custom.effective_system_prompt()
    finally:
        rt_worker.store.close()
        rt_custom.store.close()


def test_bot_persona_limit_expanded_to_12000_chars(tmp_path: Path) -> None:
    assert MAX_BOT_PERSONA_CHARS == 12_000
    store = SQLiteSessionStore(tmp_path / "agent.db", workspace=tmp_path)
    try:
        bots = BotStore(tmp_path / "bots.json", store, cwd=tmp_path)
        long_persona = "这是一段超过旧 2000 字符上限的完整人设指令。" * 200  # ~4,600 chars
        assert 2000 < len(long_persona) < MAX_BOT_PERSONA_CHARS

        created = bots.create_bot(name="长人设测试", persona=long_persona)
        assert len(created.persona) == len(long_persona)

        # Reloading from disk preserves full persona beyond 2,000 chars
        bots_reloaded = BotStore(tmp_path / "bots.json", store, cwd=tmp_path)
        fetched = bots_reloaded.get_bot(created.id)
        assert fetched is not None
        assert fetched.persona == long_persona

        # Updating beyond MAX_BOT_PERSONA_CHARS caps cleanly at MAX_BOT_PERSONA_CHARS
        oversized = "x" * (MAX_BOT_PERSONA_CHARS + 500)
        updated = bots_reloaded.update_bot(created.id, {"persona": oversized})
        assert len(updated.persona) == MAX_BOT_PERSONA_CHARS
    finally:
        store.close()


def test_probe_browser_status_caches_and_invalidates_on_config_change(tmp_path: Path) -> None:
    probe_calls: list[BrowserConfig | None] = []

    class _CountingAdapter:
        name = "ego_lite"
        display_name = "Counting Browser"
        skill_name = "ego-browser"
        install_url = "https://lite.ego.app/"

        def probe(self, config: BrowserConfig | None = None) -> BrowserStatus:
            probe_calls.append(config)
            is_conn = config is not None and bool(config.skill_path)
            return BrowserStatus(
                adapter=self.name,
                display_name=self.display_name,
                installed=is_conn,
                connected=is_conn,
                skill_name=self.skill_name,
                skill_path=config.skill_path if config else "",
                binary_path="",
                install_url=self.install_url,
                hint="ok",
            )

        def resolve_user_path(self, raw_path: str) -> ResolvedBrowserPaths:
            return ResolvedBrowserPaths(skill_path=Path(raw_path))

    reg = BrowserRegistry()
    reg.register(_CountingAdapter())
    paths = AgentPaths(home=tmp_path / "pa-home")
    rt = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        browser_registry=reg,
    )
    try:
        # AgentRuntime.__init__ calls effective_system_prompt() once -> 1 probe
        initial_calls = len(probe_calls)
        assert initial_calls == 1

        # Repeated system prompt builds hit memory cache -> 0 additional probes
        for _ in range(5):
            rt.effective_system_prompt()
        assert len(probe_calls) == initial_calls

        # Explicit force_refresh re-probes
        rt.probe_browser_status(force_refresh=True)
        assert len(probe_calls) == initial_calls + 1

        # connect_browser invalidates cache and refreshes status
        skill_dir = tmp_path / "ego-skill"
        skill_dir.mkdir()
        st = rt.connect_browser(BrowserConfig(adapter="ego_lite", skill_path=str(skill_dir)))
        assert st.connected is True
        after_connect = len(probe_calls)
        assert after_connect > initial_calls + 1

        # Subsequent calls stay cached
        rt.effective_system_prompt()
        rt.effective_system_prompt()
        assert len(probe_calls) == after_connect

        # disconnect_browser invalidates cache and reflects disconnected state
        st_off = rt.disconnect_browser()
        assert st_off.connected is False
        assert len(probe_calls) > after_connect
    finally:
        rt.store.close()


def test_memory_preferences_store_caches_by_mtime_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_path = tmp_path / "MEMORY.md"
    store = MemoryPreferencesStore(mem_path)
    assert store.load_text() == ""

    read_calls = 0
    orig_read_text = Path.read_text

    def _spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self == mem_path:
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy_read_text)

    store.add_preference("始终使用 uv 管理依赖")
    read_calls = 0

    first = store.load_text()
    assert "始终使用 uv 管理依赖" in first
    assert read_calls == 1

    # Repeated loads without file changes must hit cache (0 disk reads)
    for _ in range(5):
        assert store.load_text() == first
    assert read_calls == 1

    # add_preference invalidates cache immediately
    store.add_preference("优先运行 pytest -n 4")
    read_calls = 0
    second = store.load_text()
    assert "优先运行 pytest -n 4" in second
    assert read_calls == 1

    # External edit (size change) invalidates cache automatically
    mem_path.write_text("# User Preferences (MEMORY.md)\n\n- 手动编辑新增一条较长偏好记录\n", encoding="utf-8")
    third = store.load_text()
    assert "手动编辑新增一条较长偏好记录" in third
    assert read_calls == 2
