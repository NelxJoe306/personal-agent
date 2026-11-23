from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pi_python import (
    Agent,
    AssistantMessage,
    Event,
    Hooks,
    Message,
    RunLimits,
    SystemMessage,
    TextContent,
)

from .config import (
    AppConfig,
    ModelProfile,
    ThinkingLevel,
    build_provider_and_model,
    fetch_api_models,
    load_config,
    save_config,
)
from .paths import AgentPaths
from .storage import SQLiteSessionStore, SessionRecord
from .tools import create_coding_tools

DEFAULT_SYSTEM_PROMPT = (
    "You are Personal Agent, a concise and practical coding and engineering assistant. "
    "Use the workspace tools (read, write, edit, bash) when inspecting or modifying files. "
    "Never fabricate command outputs or file contents."
)


@dataclass(frozen=True, slots=True)
class SessionStats:
    session_id: str
    title: str
    cwd: str
    provider: str
    model: str
    resolved_model: str
    thinking_level: str
    message_count: int
    estimated_tokens: int
    model_calls: int
    total_duration_ms: int
    config_path: str
    database_path: str


def _estimate_messages_tokens(messages: list[Message]) -> int:
    total_chars = 0
    for msg in messages:
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, TextContent):
                    total_chars += len(block.text)
                elif hasattr(block, "text") and isinstance(block.text, str):
                    total_chars += len(block.text)
                else:
                    total_chars += len(str(block))
        else:
            total_chars += len(str(content or ""))
    return max(0, round(total_chars / 3.5))


class AgentRuntime:
    """Headless wrapper around pi_python.Agent + SQLite ledger + multi-profile config."""

    def __init__(
        self,
        *,
        cwd: Path,
        paths: AgentPaths | None = None,
        provider: Any | None = None,
        model: Any | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        session_id: str | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.paths = paths or AgentPaths()
        self.system_prompt = system_prompt
        self.config: AppConfig = load_config(self.paths)
        self.store = SQLiteSessionStore(self.paths.database_path)
        self._tools = create_coding_tools(self.cwd)

        self._provider: Any | None = provider
        self._owns_provider: bool = provider is None
        self._model: Any | None = model
        self._resolved_model: str = ""
        self._thinking_level: ThinkingLevel = "off"
        self._agent: Agent | None = None
        self._listeners: list[Callable[[Event], Any]] = []
        self._unsubscribes: list[Callable[[], None]] = []
        self._model_calls = 0
        self._total_duration_ms = 0

        if self._provider is None and self.config.active is not None:
            try:
                prov, mdl = build_provider_and_model(self.config.active)
                self._provider = prov
                self._model = mdl
                self._resolved_model = self.config.active.resolved_model or self.config.active.model
                self._thinking_level = self.config.active.thinking_level
                self._owns_provider = True
            except Exception:
                self._provider = None
                self._model = None

        existing = self.store.get_session(session_id) if session_id else None
        if existing is not None:
            self.session = existing
            initial_messages = self.store.load_messages(existing.id)
        else:
            self.session = self.store.create_session(
                self.cwd,
                provider=self.active_provider_name,
                model=self.active_model_name,
                session_id=session_id,
            )
            initial_messages = []

        if self._provider is not None:
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=initial_messages,
            )

    @property
    def is_ready(self) -> bool:
        return self._agent is not None

    @property
    def active_provider_name(self) -> str:
        if self.config.active is not None:
            return self.config.active.provider
        if self._provider is not None:
            return "injected"
        return ""

    @property
    def active_model_name(self) -> str:
        if self.config.active is not None:
            return self.config.active.model
        if self._model is not None:
            return str(getattr(self._model, "id", self._model))
        return ""

    @property
    def resolved_model_name(self) -> str:
        return self._resolved_model or self.active_model_name

    @property
    def active_label(self) -> str:
        if self.config.active is not None:
            profile_tag = f"[{self.config.active_profile}] " if self.config.active_profile else ""
            resolved = self.resolved_model_name
            model_part = (
                f"{self.config.active.model} -> {resolved}"
                if resolved and resolved != self.config.active.model
                else self.config.active.model
            )
            think_tag = (
                f" ({self.config.active.thinking_level})"
                if self.config.active.thinking_level != "off"
                else ""
            )
            return f"{profile_tag}{self.config.active.provider}/{model_part}{think_tag}"
        if self._agent is not None:
            return f"injected/{self.resolved_model_name or 'mock'}"
        return "未配置 (按 F2 或输入 /setup)"

    def effective_system_prompt(self) -> str:
        provider = self.active_provider_name or "unconfigured"
        configured = self.active_model_name or "unconfigured"
        resolved = self.resolved_model_name or configured
        return (
            f"{self.system_prompt}\n\n"
            f"Runtime Identity:\n"
            f"- Workspace: {self.cwd}\n"
            f"- Provider: {provider}\n"
            f"- Configured Model: {configured}\n"
            f"- Active Model (API): {resolved}\n"
            f"- Thinking Level: {self._thinking_level}"
        )

    async def fetch_available_models(self, profile: ModelProfile | None = None) -> list[str]:
        target = profile or self.config.active
        if target is None:
            raise RuntimeError("尚未配置模型 Profile，请先打开 /setup。")
        return await fetch_api_models(
            target.provider,
            base_url=target.base_url,
            api_key=target.api_key,
        )

    def list_tools(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        for t in self._tools:
            name = str(getattr(t, "name", type(t).__name__))
            desc = str(getattr(t, "description", "")).strip()
            result.append((name, desc))
        return result

    def subscribe(self, listener: Callable[[Event], Any]) -> None:
        self._listeners.append(listener)
        if self._agent is not None:
            self._unsubscribes.append(self._agent.subscribe(listener))

    def _current_messages(self) -> list[Message]:
        if self._agent is not None:
            return [m for m in self._agent.state.messages if not isinstance(m, SystemMessage)]
        return self.store.load_messages(self.session.id)

    def _transform_context(self, messages: list[Message], *_args: Any) -> list[Message]:
        updated: list[Message] = []
        replaced_system = False
        for msg in messages:
            if isinstance(msg, SystemMessage) and not replaced_system:
                updated.append(SystemMessage(self.effective_system_prompt()))
                replaced_system = True
            else:
                updated.append(msg)
        if not replaced_system:
            updated.insert(0, SystemMessage(self.effective_system_prompt()))
        return updated

    def _build_agent(
        self,
        provider: Any,
        model: Any,
        *,
        thinking_level: ThinkingLevel = "off",
        messages: list[Message] | None = None,
    ) -> None:
        self._unsubscribes.clear()
        self._agent = Agent(
            provider=provider,
            model=model,
            system_prompt=self.effective_system_prompt(),
            thinking_level=None if thinking_level == "off" else thinking_level,
            tools=self._tools,
            messages=list(messages) if messages else None,
            hooks=Hooks(transform_context=self._transform_context),
            limits=RunLimits(max_model_requests=25, max_tool_calls=50),
        )
        for listener in self._listeners:
            self._unsubscribes.append(self._agent.subscribe(listener))

    async def apply_profile(self, profile: ModelProfile, *, name: str | None = None) -> str:
        prov, mdl = build_provider_and_model(profile)
        preserved = self._current_messages()
        await self._close_agent_and_provider()

        profile_name = name or self.config.active_profile or profile.provider
        saved_name = self.config.upsert_profile(profile_name, profile, activate=True)
        save_config(self.config, self.paths)

        self._provider = prov
        self._model = mdl
        self._resolved_model = profile.resolved_model or profile.model
        self._thinking_level = profile.thinking_level
        self._owns_provider = True
        self._build_agent(
            prov,
            mdl,
            thinking_level=profile.thinking_level,
            messages=preserved,
        )
        self.store.update_session_model(
            self.session.id,
            provider=profile.provider,
            model=profile.model,
        )
        refreshed = self.store.get_session(self.session.id)
        if refreshed is not None:
            self.session = refreshed
        return saved_name

    async def select_profile(
        self, name: str, *, thinking_level: ThinkingLevel | None = None
    ) -> ModelProfile:
        profile = self.config.select_profile(name)
        if thinking_level is not None:
            profile.thinking_level = thinking_level
        await self.apply_profile(profile, name=name)
        return profile

    async def new_session(self, *, title: str = "") -> SessionRecord:
        self.session = self.store.create_session(
            self.cwd,
            title=title,
            provider=self.active_provider_name,
            model=self.active_model_name,
        )
        self._model_calls = 0
        self._total_duration_ms = 0
        if self._provider is not None:
            if self._agent is not None:
                await self._agent.aclose()
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=[],
            )
        return self.session

    async def resume_session(self, session_id: str) -> tuple[SessionRecord, list[Message]]:
        record = self.store.get_session(session_id)
        if record is None:
            raise KeyError(f"未找到会话：{session_id}")
        messages = self.store.load_messages(record.id)
        self.session = record
        self._model_calls = 0
        self._total_duration_ms = 0
        if self._provider is not None:
            if self._agent is not None:
                await self._agent.aclose()
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=messages,
            )
        return record, messages

    def rename_session(self, title: str) -> SessionRecord:
        self.session = self.store.rename_session(self.session.id, title)
        return self.session

    def list_sessions(self, *, limit: int = 30) -> list[SessionRecord]:
        return self.store.list_sessions(limit=limit)

    async def reset_session(self) -> None:
        await self.new_session()

    def get_stats(self) -> SessionStats:
        messages = self._current_messages()
        refreshed = self.store.get_session(self.session.id)
        if refreshed is not None:
            self.session = refreshed
        return SessionStats(
            session_id=self.session.id,
            title=self.session.title or "(未命名)",
            cwd=str(self.cwd),
            provider=self.active_provider_name or "(未配置)",
            model=self.active_model_name or "(未配置)",
            resolved_model=self.resolved_model_name or "(未配置)",
            thinking_level=self._thinking_level,
            message_count=len(messages),
            estimated_tokens=_estimate_messages_tokens(messages),
            model_calls=self._model_calls,
            total_duration_ms=self._total_duration_ms,
            config_path=str(self.paths.config_path),
            database_path=str(self.paths.database_path),
        )

    async def prompt(self, text: str) -> Any:
        if self._agent is None:
            raise RuntimeError("尚未配置模型，请按 F2 或输入 /setup 完成配置。")
        started = time.perf_counter()
        result = await self._agent.prompt(text)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self._model_calls += 1
        self._total_duration_ms += elapsed_ms

        new_messages = list(getattr(result, "messages", None) or [])
        self._sync_resolved_model_from_messages(new_messages)
        if new_messages:
            self.store.append_messages(self.session.id, new_messages)
            refreshed = self.store.get_session(self.session.id)
            if refreshed is not None:
                self.session = refreshed
        return result

    def _sync_resolved_model_from_messages(self, messages: list[Message]) -> None:
        for msg in reversed(messages):
            if isinstance(msg, AssistantMessage):
                reported = str(getattr(msg, "model", "") or "").strip()
                if reported and reported != "mock" and reported != self._resolved_model:
                    self._resolved_model = reported
                    if self.config.active is not None:
                        self.config.active.resolved_model = reported
                        save_config(self.config, self.paths)
                    self.store.update_session_model(
                        self.session.id,
                        provider=self.active_provider_name,
                        model=reported,
                    )
                break

    def abort(self) -> None:
        if self._agent is not None:
            self._agent.abort()

    async def _close_agent_and_provider(self) -> None:
        if self._agent is not None:
            await self._agent.aclose()
            self._agent = None
        if self._provider is not None and self._owns_provider:
            aclose = getattr(self._provider, "aclose", None)
            if callable(aclose):
                await aclose()
        self._provider = None
        self._unsubscribes.clear()

    async def aclose(self) -> None:
        await self._close_agent_and_provider()
