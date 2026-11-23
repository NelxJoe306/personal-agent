from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from pi_python import Agent, Event, RunLimits

from .config import AppConfig, ModelProfile, build_provider_and_model, load_config, save_config
from .paths import AgentPaths
from .tools import create_coding_tools

DEFAULT_SYSTEM_PROMPT = (
    "You are Personal Agent, a concise and practical coding and engineering assistant. "
    "Use the workspace tools (read, write, edit, bash) when inspecting or modifying files. "
    "Never fabricate command outputs or file contents."
)


class AgentRuntime:
    """Thin wrapper around pi_python.Agent keeping TUI decoupled from core execution."""

    def __init__(
        self,
        *,
        cwd: Path,
        paths: AgentPaths | None = None,
        provider: Any | None = None,
        model: Any | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    ) -> None:
        self.cwd = cwd.resolve()
        self.paths = paths or AgentPaths()
        self.system_prompt = system_prompt
        self.config: AppConfig = load_config(self.paths)
        self._provider: Any | None = provider
        self._owns_provider: bool = provider is None
        self._model: Any | None = model
        self._agent: Agent | None = None
        self._listeners: list[Callable[[Event], Any]] = []
        self._unsubscribes: list[Callable[[], None]] = []

        if self._provider is not None:
            self._build_agent(self._provider, self._model or "mock")
        elif self.config.active is not None:
            try:
                prov, mdl = build_provider_and_model(self.config.active)
                self._provider = prov
                self._model = mdl
                self._owns_provider = True
                self._build_agent(prov, mdl)
            except Exception:
                # Leave unconfigured so TUI can prompt user to open /setup cleanly.
                self._provider = None
                self._agent = None

    @property
    def is_ready(self) -> bool:
        return self._agent is not None

    @property
    def active_label(self) -> str:
        if self.config.active is not None:
            return f"{self.config.active.provider} / {self.config.active.model}"
        if self._agent is not None:
            return f"injected / {self._model or 'mock'}"
        return "未配置 (按 F2 或输入 /setup)"

    def subscribe(self, listener: Callable[[Event], Any]) -> None:
        self._listeners.append(listener)
        if self._agent is not None:
            self._unsubscribes.append(self._agent.subscribe(listener))

    def _build_agent(self, provider: Any, model: Any) -> None:
        self._unsubscribes.clear()
        self._agent = Agent(
            provider=provider,
            model=model,
            system_prompt=f"{self.system_prompt}\nWorkspace: {self.cwd}",
            tools=create_coding_tools(self.cwd),
            limits=RunLimits(max_model_requests=25, max_tool_calls=50),
        )
        for listener in self._listeners:
            self._unsubscribes.append(self._agent.subscribe(listener))

    async def apply_profile(self, profile: ModelProfile) -> None:
        prov, mdl = build_provider_and_model(profile)
        await self.aclose()
        self.config.active = profile
        save_config(self.config, self.paths)
        self._provider = prov
        self._model = mdl
        self._owns_provider = True
        self._build_agent(prov, mdl)

    async def reset_session(self) -> None:
        if self._provider is None:
            return
        if self._agent is not None:
            await self._agent.aclose()
        self._build_agent(self._provider, self._model or "mock")

    async def prompt(self, text: str) -> Any:
        if self._agent is None:
            raise RuntimeError("尚未配置模型，请按 F2 或输入 /setup 完成配置。")
        return await self._agent.prompt(text)

    def abort(self) -> None:
        if self._agent is not None:
            self._agent.abort()

    async def aclose(self) -> None:
        if self._agent is not None:
            await self._agent.aclose()
            self._agent = None
        if self._provider is not None and self._owns_provider:
            aclose = getattr(self._provider, "aclose", None)
            if callable(aclose):
                await aclose()
        self._provider = None
        self._unsubscribes.clear()
