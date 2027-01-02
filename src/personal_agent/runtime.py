from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from pi_python import (
    Agent,
    AssistantMessage,
    Event,
    Hooks,
    Message,
    SystemMessage,
    ToolResultMessage,
    UserMessage,
)

from .browser import (
    BrowserConfig,
    BrowserRegistry,
    BrowserStatus,
    ensure_binary_dir_on_path,
)
from .config import (
    PROVIDER_DEFAULTS,
    AppConfig,
    ModelProfile,
    ThinkingLevel,
    build_provider_and_model,
    build_routed_provider,
    fetch_api_model_catalog,
    fetch_api_models,
    load_config,
    update_config,
    validate_thinking_level,
)
from .daemon import (
    DaemonStore,
    make_orchestrator_terminal_hook,
)
from .extensions import (
    ExtensionLockStore,
    MCPConnector,
    MCPManagerExtension,
    SkillsPromptsExtension,
)
from .feeds import FeedsStore
from .harness import ContextHarness
from .herdr import (
    HerdrAdapter,
    HerdrConfig,
    HerdrStatus,
    is_inside_herdr,
    schedule_herdr_state_report,
)
from .mail import (
    MailAdapter,
    MailConfig,
    MailStore,
    build_mail_adapters_from_config,
    load_mail_config,
)
from .orchestrator import (
    IndependentVerifier,
    OrchestratorStore,
    OrchestratorWorker,
    SubagentEvent,
    SubagentEventCallback,
    SubprocessCodingExecutor,
    WorkerManager,
    WorkerUpdateCallback,
)
from .paths import AgentPaths
from .permissions import (
    ApprovalHandler,
    PermissionGate,
    PermissionMode,
    load_permission_rules,
    validate_permission_mode,
)
from .provider_router import FailoverProvider
from .runtime_ext import (
    BoundedWorkQueue,
    ExtensionRegistry,
    QueueFullError,
    RuntimeTimeouts,
    annotate_tool_stall_advisory,
)
from .runtime_memory_mixin import _RuntimeMemoryAndFilesMixin
from .runtime_prompt import (
    DEFAULT_SYSTEM_PROMPT,
    PlanItem,
    SessionStats,
    _estimate_messages_tokens,
    _normalize_plan_status,
    build_effective_system_prompt,
)
from .runtime_tools import (
    BUILTIN_TOOL_NAMES,
    ToolRole,
    assemble_builtin_tools,
    create_daemon_tools,
    create_plan_tool,
    create_share_image_tool,
)
from .sandbox import (
    DEFAULT_DOCKER_IMAGE,
    DockerSandboxConfig,
    DockerSandboxRunner,
    SandboxMode,
    ShellRunner,
    validate_docker_workspace_mount,
    validate_sandbox_mode,
)
from .storage import (
    LocalBlobStore,
    SQLiteSessionStore,
    SessionRecord,
)
from .tools import UndoEntry, WorkspaceUndoStack
from .weather import MAX_WEATHER_CITIES, WeatherCityConfig, WeatherService

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class AgentRuntime(_RuntimeMemoryAndFilesMixin):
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
        require_existing_session: bool = False,
        allow_shell: bool = False,
        permission_mode: PermissionMode | None = None,
        mcp_connector: MCPConnector | None = None,
        shared_mcp_ext: MCPManagerExtension | None = None,
        trust_workspace_skills: bool = False,
        web_transport: Any | None = None,
        web_dns_resolver: Any | None = None,
        sandbox_mode: SandboxMode = "host",
        docker_image: str | None = None,
        shell_runner: ShellRunner | None = None,
        tool_role: ToolRole | None = None,
        orchestrator_store: OrchestratorStore | None = None,
        orchestrator_worker: OrchestratorWorker | None = None,
        auto_start_orchestrator: bool = False,
        on_orchestrator_task_ready: Callable[[str], None] | None = None,
        restore_model: bool = True,
        mail_store: MailStore | None = None,
        mail_config: MailConfig | None = None,
        mail_adapters: dict[str, MailAdapter] | None = None,
        browser_registry: BrowserRegistry | None = None,
        herdr_adapter: HerdrAdapter | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.paths = paths or AgentPaths()
        self.system_prompt = system_prompt
        self.allow_shell = allow_shell
        self._web_transport = web_transport
        self._web_dns_resolver = web_dns_resolver
        self._docker_image = docker_image
        self.sandbox_mode: SandboxMode = (
            shell_runner.mode if shell_runner is not None else validate_sandbox_mode(sandbox_mode)
        )
        self.shell_runner: ShellRunner | None = shell_runner
        if self.sandbox_mode == "docker":
            # Fail fast on unsafe workspace mounts (root, home/ancestors, system dirs, private state) at startup.
            validate_docker_workspace_mount(self.cwd, private_dir=self.paths.home)
        if self.shell_runner is None and self.sandbox_mode == "docker":
            self.shell_runner = DockerSandboxRunner(
                DockerSandboxConfig(image=docker_image or DEFAULT_DOCKER_IMAGE),
                private_dir=self.paths.home,
            )
        self.config: AppConfig = load_config(self.paths)
        self.timeouts: RuntimeTimeouts = self.config.timeouts
        self.browser_registry: BrowserRegistry = browser_registry or BrowserRegistry()
        self._browser_status_cache: dict[tuple[str, BrowserConfig | None], BrowserStatus] = {}
        if self.config.browser is not None and self.config.browser.binary_dir:
            ensure_binary_dir_on_path(self.config.browser.binary_dir)
        self.herdr_adapter: HerdrAdapter = herdr_adapter or HerdrAdapter()
        self._herdr_status_cache: dict[HerdrConfig | None, HerdrStatus] = {}
        if self.config.herdr is not None and self.config.herdr.binary_dir:
            ensure_binary_dir_on_path(self.config.herdr.binary_dir)
        self.store = SQLiteSessionStore(self.paths.database_path, workspace=self.cwd)
        self.orchestrator_store: OrchestratorStore = orchestrator_store or OrchestratorStore(
            self.paths.orchestrator_db_path
        )
        self.daemon_store: DaemonStore = DaemonStore(self.paths.daemon_db_path)
        self._orchestrator_worker: OrchestratorWorker | None = orchestrator_worker
        self._auto_start_orchestrator = auto_start_orchestrator
        self._on_orchestrator_task_ready_hook: Callable[[str], None] | None = on_orchestrator_task_ready
        self._orchestrator_stop: asyncio.Event | None = None
        self._orchestrator_task: asyncio.Task[None] | None = None
        self.blobs = LocalBlobStore(self.paths.blobs_dir)
        self._mail_config_injected = mail_config is not None
        self.mail_config: MailConfig = mail_config or load_mail_config(self.paths.mail_config_path)
        self.mail_store: MailStore = mail_store or MailStore(self.paths.mail_db_path, blobs=self.blobs)
        self.feeds_store: FeedsStore = FeedsStore(self.paths.feeds_db_path)
        self.weather_service: WeatherService = WeatherService(
            transport=self._web_transport,
            dns_resolver=self._web_dns_resolver,
            allow_fake_ip=lambda: True if getattr(self.config, "allow_fake_ip", False) else None,
        )
        self._briefing_trigger_hook: Callable[[Any], dict[str, Any]] | None = None
        self._briefing_delete_hook: Callable[[str], None] | None = None
        self._mail_adapters: dict[str, MailAdapter] | None = dict(mail_adapters) if mail_adapters is not None else None
        self.undo_stack = WorkspaceUndoStack(self.cwd, self.blobs)
        self.tool_role: ToolRole | None = tool_role
        self.harness = ContextHarness(
            store=self.store,
            blobs=self.blobs,
            memory_md_path=self.paths.memory_md_path,
            topics_dir=self.paths.topics_dir,
        )
        effective_perm_mode: PermissionMode = (
            validate_permission_mode(permission_mode)
            if permission_mode is not None
            else (
                validate_permission_mode(self.config.permission_mode)
                if tool_role is None and self.config.permission_mode
                else "default"
            )
        )
        self.permissions = PermissionGate(
            mode=effective_perm_mode,
            rules=load_permission_rules(self.paths.permissions_path, workspace=self.cwd),
            audit_callback=self._record_tool_audit,
            headless_allow_shell=allow_shell,
        )
        self.current_plan: list[PlanItem] = []
        self._plan_listeners: list[Callable[[list[PlanItem]], Any]] = []
        self._subagent_listeners: list[SubagentEventCallback] = []
        self._subagent_seq: int = 0
        self._worker_manager: WorkerManager | None = None
        self._worker_update_callback: WorkerUpdateCallback | None = None
        self.active_bot_name: str = ""
        self.active_bot_persona: str = ""
        self.extensions = ExtensionRegistry()
        self.extensions.register(self.harness)
        self.skills_ext = SkillsPromptsExtension(
            global_skills_dir=self.paths.skills_dir,
            global_prompts_dir=self.paths.prompts_dir,
            workspace=self.cwd,
            extra_skill_paths=self._configured_extra_skill_paths(self.config),
            trusted_workspaces_path=self.paths.trusted_workspaces_path,
            trust_workspace=trust_workspace_skills,
        )
        builtin_tools = self._assemble_builtin_tools()
        self._owns_mcp_ext: bool = shared_mcp_ext is None
        if shared_mcp_ext is not None:
            self.mcp_ext = shared_mcp_ext
        else:
            self.mcp_ext = MCPManagerExtension(
                config_path=self.paths.mcp_config_path,
                secrets_path=self.paths.mcp_secrets_path,
                reserved_tool_names=BUILTIN_TOOL_NAMES | {tool.name for tool in builtin_tools},
                permission_gate=self.permissions,
                connector=mcp_connector,
            )
        self.extensions.register(self.skills_ext)
        if self._owns_mcp_ext:
            self.extensions.register(self.mcp_ext)
        self.extension_lock = ExtensionLockStore(self.paths.extensions_dir)
        self.background_queue: BoundedWorkQueue[dict[str, Any]] = BoundedWorkQueue()
        self._tools = builtin_tools

        self._injected_provider: Any | None = provider
        self._provider: Any | None = provider
        self._owns_provider: bool = provider is None
        self._model: Any | None = model
        self._resolved_model: str = ""
        self._catalogs: dict[tuple[str, str, str], dict[str, str]] = {}
        self._preflight_task: asyncio.Task[str] | None = None
        self._preflight_aborted = False
        self._prompt_running = False
        self.last_persisted_assistant_id: str = ""
        self._revocation_revision = self.store.revocation_revision()
        self._catalog_failed_at: dict[tuple[str, str, str], float] = {}
        self._thinking_level: ThinkingLevel = "off"
        self._agent: Agent | None = None
        self._listeners: list[Callable[[Event], Any]] = []
        self._unsubscribes: list[Callable[[], None]] = []
        self._model_calls = 0
        self._total_duration_ms = 0
        self._session_persisted = False
        self._extensions_ready = False
        self._setup_lock: asyncio.Lock | None = None
        self._distill_task: asyncio.Task[None] | None = None
        self._window_message_ids: list[str] = []

        existing = self.store.get_session(session_id) if session_id else None
        if require_existing_session and existing is None:
            raise KeyError(f"当前工作区未找到会话：{session_id}")
        if self._provider is None and self.config.active is not None:
            self._activate_from_profile(self.config.active)
        if existing is not None:
            self.session = existing
            self._session_persisted = True
            if restore_model:
                self._restore_model_for_session(existing)
            initial_messages = self.store.load_messages(existing.id)
            self._window_message_ids = [
                r.id for r in self.store.list_ledger_records(existing.id, limit=100_000)
            ]
        else:
            self.session = self._make_ephemeral_session(session_id=session_id)
            initial_messages = []
        self.harness.active_session_id = self.session.id
        if self._is_router_session_active() or (not self._owns_mcp_ext and self.mcp_ext.tools):
            self._tools = self._assemble_tools()

        if self._provider is not None:
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=initial_messages,
            )

    def _make_ephemeral_session(self, *, title: str = "", session_id: str | None = None) -> SessionRecord:
        now = _utc_now()
        return SessionRecord(
            id=session_id or f"ses_{uuid4().hex[:12]}",
            title=title.strip(),
            cwd=str(self.cwd),
            profile_name=self.config.active_profile or "",
            provider=self.active_provider_name,
            model=self.active_model_name,
            resolved_model=self._resolved_model,
            created_at=now,
            updated_at=now,
            message_count=0,
        )

    def _ensure_session_persisted(self) -> None:
        if self._session_persisted:
            return
        existing = self.store.get_session(self.session.id)
        if existing is None:
            self.session = self.store.create_session(
                self.cwd,
                title=self.session.title,
                profile_name=self.config.active_profile or self.session.profile_name,
                provider=self.active_provider_name,
                model=self.active_model_name,
                resolved_model=self._resolved_model,
                session_id=self.session.id,
            )
        self._session_persisted = True

    def _activate_from_profile(self, profile: ModelProfile, *, name: str | None = None) -> bool:
        try:
            profile_name = name or self.config.active_profile or profile.provider
            if profile_name in self.config.profiles:
                prov, mdl = build_routed_provider(
                    self.config, profile_name, profile_override=profile
                )
            else:
                prov, mdl = build_provider_and_model(profile)
            self._provider = prov
            self._model = mdl
            self._resolved_model = profile.resolved_model or profile.model
            self._thinking_level = validate_thinking_level(profile.thinking_level)
            self._owns_provider = True
            self._set_context_budget(profile, prov)
            return True
        except Exception:
            self._provider = None
            self._model = None
            return False

    def _set_context_budget(self, profile: ModelProfile, provider: Any) -> None:
        model_windows = [max(4096, profile.context_window)]
        output_limits: list[int] = []
        if isinstance(provider, FailoverProvider):
            for target in provider.targets:
                model = target.model
                if isinstance(model, str) and getattr(target.provider, "catalog", None) is not None:
                    model = target.provider.catalog.get(target.provider.name, model)
                if hasattr(model, "context_window"):
                    model_windows.append(model.context_window)
                    output_limits.append(model.max_tokens)
        self.harness.context_window = min(model_windows)
        self.harness.output_reserve = min(
            max(256, profile.max_tokens), self.harness.context_window // 2, *output_limits
        )

    @staticmethod
    def _find_matching_profile_name(config: AppConfig, record: SessionRecord) -> str | None:
        if record.profile_name and record.profile_name in config.profiles:
            prof = config.profiles[record.profile_name]
            if not record.model or prof.model == record.model:
                return record.profile_name
        if record.model:
            for name, prof in config.profiles.items():
                if prof.model == record.model and (
                    not record.provider or prof.provider == record.provider
                ):
                    return name
            for name, prof in config.profiles.items():
                if prof.model == record.model:
                    return name
        if record.profile_name and record.profile_name in config.profiles:
            return record.profile_name
        return None

    def _restore_model_for_session(self, record: SessionRecord) -> None:
        matched_name = None

        def restore_selection(config: AppConfig) -> bool:
            nonlocal matched_name
            matched_name = self._find_matching_profile_name(config, record)
            if matched_name is None or matched_name == config.active_profile:
                return False
            config.select_profile(matched_name)
            return True

        self.config = update_config(self.paths, restore_selection, initial=self.config)
        if matched_name is not None:
            profile = self.config.profiles[matched_name]
            if self._injected_provider is not None:
                self._provider = self._injected_provider
                self._owns_provider = False
                self._model = profile.model
                self._thinking_level = validate_thinking_level(profile.thinking_level)
            else:
                self._activate_from_profile(profile)
            self._resolved_model = record.resolved_model or profile.resolved_model or profile.model
            return

        if record.provider == "injected" or self._injected_provider is not None:
            self.config.active_profile = None
            if self._injected_provider is not None:
                self._provider = self._injected_provider
                self._owns_provider = False
            if record.model:
                self._model = record.model
            self._resolved_model = record.resolved_model or (record.model if record.model else "")
            return

        if record.provider in PROVIDER_DEFAULTS and record.model:
            adhoc = ModelProfile(
                provider=record.provider,  # type: ignore[arg-type]
                model=record.model,
                resolved_model=record.resolved_model,
            )
            self._activate_from_profile(adhoc)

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

    def active_provider_and_model(self) -> tuple[Any | None, Any | None]:
        """Return the live (provider, model) pair for stateless consumers (read-only)."""
        return self._provider, self._model

    @property
    def active_label(self) -> str:
        display_suffix = (
            f" ({self._resolved_display_name})"
            if self._resolved_display_name
            and self._resolved_display_name not in {self.active_model_name, self.resolved_model_name}
            else ""
        )
        if self.config.active is not None:
            profile_tag = f"[{self.config.active_profile}] " if self.config.active_profile else ""
            resolved = self.resolved_model_name
            model_part = (
                f"{self.config.active.model} -> {resolved}"
                if resolved and resolved != self.config.active.model
                else self.config.active.model
            )
            return f"{profile_tag}{self.config.active.provider}/{model_part}{display_suffix} · thinking:{self._thinking_level}"
        if self._agent is not None:
            configured = self.active_model_name or "mock"
            resolved = self.resolved_model_name
            model_part = (
                f"{configured} -> {resolved}"
                if resolved and resolved != configured
                else configured
            )
            return f"injected/{model_part}{display_suffix} · thinking:{self._thinking_level}"
        return "未配置 (按 F2 或输入 /setup)"

    def set_active_bot_persona(self, name: str = "", persona: str = "") -> None:
        self.active_bot_name = name.strip()
        self.active_bot_persona = persona.strip()
        if self._agent is not None:
            self._agent.system_prompt = self.effective_system_prompt()

    def effective_system_prompt(self) -> str:
        return build_effective_system_prompt(self)

    async def fetch_available_models(self, profile: ModelProfile | None = None) -> list[str]:
        target = profile or self.config.active
        if target is None:
            raise RuntimeError("尚未配置模型 Profile，请先打开 /setup。")
        return await fetch_api_models(
            target.provider,
            base_url=target.base_url,
            api_key=target.api_key,
        )

    def _is_router_session_active(self) -> bool:
        session = getattr(self, "session", None)
        if session is None:
            return False
        return self.daemon_store.is_router_session(session.id)

    @property
    def effective_tool_role(self) -> ToolRole:
        if self.tool_role == "chief_router" and self.permissions.mode == "plan":
            return "verifier"
        if self.tool_role is not None:
            return self.tool_role
        if self._is_router_session_active():
            return "router"
        return "verifier" if self.permissions.mode == "plan" else "interactive"

    def _create_daemon_tools(self) -> list[Any]:
        return create_daemon_tools(self)

    @staticmethod
    def _configured_extra_skill_paths(config: AppConfig) -> list[str]:
        paths = list(config.extra_skill_paths)
        if config.browser is not None and config.browser.skill_path.strip():
            sp = config.browser.skill_path.strip()
            if sp not in paths:
                paths.append(sp)
        if config.herdr is not None and config.herdr.skill_path.strip():
            hsp = config.herdr.skill_path.strip()
            if hsp not in paths:
                paths.append(hsp)
        return paths

    def invalidate_herdr_status_cache(self) -> None:
        self._herdr_status_cache.clear()

    def probe_herdr_status(
        self, *, force_refresh: bool = False, check_daemon: bool = False
    ) -> HerdrStatus:
        cache_key = self.config.herdr
        if not force_refresh and not check_daemon:
            cached = self._herdr_status_cache.get(cache_key)
            if cached is not None:
                return cached
        status = self.herdr_adapter.probe(self.config.herdr, check_daemon=check_daemon)
        if not check_daemon:
            self._herdr_status_cache[cache_key] = status
        return status

    def connect_herdr(self, herdr_cfg: HerdrConfig) -> HerdrStatus:
        def _apply(cfg: AppConfig) -> bool:
            cfg.herdr = herdr_cfg
            return True

        self.config = update_config(self.paths, _apply, initial=self.config)
        self.invalidate_herdr_status_cache()
        if herdr_cfg.binary_dir:
            ensure_binary_dir_on_path(herdr_cfg.binary_dir)
        self.skills_ext.set_extra_skill_paths(self._configured_extra_skill_paths(self.config))
        self.skills_ext.reload()
        self._rebuild_agent_tools()
        return self.probe_herdr_status(force_refresh=True)

    def disconnect_herdr(self) -> HerdrStatus:
        def _clear(cfg: AppConfig) -> bool:
            cfg.herdr = None
            return True

        self.config = update_config(self.paths, _clear, initial=self.config)
        self.invalidate_herdr_status_cache()
        self.skills_ext.set_extra_skill_paths(self._configured_extra_skill_paths(self.config))
        self.skills_ext.reload()
        self._rebuild_agent_tools()
        return self.probe_herdr_status(force_refresh=True)

    def invalidate_browser_status_cache(self) -> None:
        self._browser_status_cache.clear()

    def probe_browser_status(
        self, adapter_name: str | None = None, *, force_refresh: bool = False
    ) -> BrowserStatus:
        name = (adapter_name or (self.config.browser.adapter if self.config.browser else "ego_lite")).strip().lower()
        cache_key = (name, self.config.browser)
        if not force_refresh:
            cached = self._browser_status_cache.get(cache_key)
            if cached is not None:
                return cached
        status = self.browser_registry.get(name).probe(self.config.browser)
        self._browser_status_cache[cache_key] = status
        return status

    def connect_browser(self, browser_cfg: BrowserConfig) -> BrowserStatus:
        def _apply(cfg: AppConfig) -> bool:
            cfg.browser = browser_cfg
            return True

        self.config = update_config(self.paths, _apply, initial=self.config)
        self.invalidate_browser_status_cache()
        if browser_cfg.binary_dir:
            ensure_binary_dir_on_path(browser_cfg.binary_dir)
        self.skills_ext.set_extra_skill_paths(self._configured_extra_skill_paths(self.config))
        self.skills_ext.reload()
        self._rebuild_agent_tools()
        return self.probe_browser_status(browser_cfg.adapter, force_refresh=True)

    def disconnect_browser(self) -> BrowserStatus:
        prev_adapter = self.config.browser.adapter if self.config.browser else "ego_lite"

        def _clear(cfg: AppConfig) -> bool:
            cfg.browser = None
            return True

        self.config = update_config(self.paths, _clear, initial=self.config)
        self.invalidate_browser_status_cache()
        self.skills_ext.set_extra_skill_paths(self._configured_extra_skill_paths(self.config))
        self.skills_ext.reload()
        self._rebuild_agent_tools()
        return self.probe_browser_status(prev_adapter, force_refresh=True)

    def reload_mail_config(self) -> MailConfig:
        """Hot-reload ~/.personal-agent/mail.json unless a MailConfig was explicitly injected."""
        if not self._mail_config_injected:
            self.mail_config = load_mail_config(self.paths.mail_config_path)
        return self.mail_config

    def get_mail_adapters(self) -> dict[str, MailAdapter]:
        if self._mail_adapters is not None:
            return dict(self._mail_adapters)
        return build_mail_adapters_from_config(
            self.reload_mail_config(),
            secrets_path=self.paths.mail_secrets_path,
        )

    def _assemble_builtin_tools(self, *, role: ToolRole | None = None) -> list[Any]:
        return assemble_builtin_tools(self, role=role)

    def _on_orchestrator_task_ready(self, task_id: str) -> None:
        if self._on_orchestrator_task_ready_hook is not None:
            self._on_orchestrator_task_ready_hook(task_id)
            return
        if self._orchestrator_worker is None and not self._auto_start_orchestrator:
            return
        self.ensure_orchestrator_running()

    def ensure_orchestrator_running(self) -> None:
        """Start the single-machine background orchestrator loop if not already running."""
        if self._orchestrator_task is not None and not self._orchestrator_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._orchestrator_worker is None:
            verifier_runner: ShellRunner | None = self.shell_runner
            if self.sandbox_mode == "docker" and isinstance(self.shell_runner, DockerSandboxRunner):
                # Run independent verifier checks in a read-only workspace Docker container so untrusted code never escapes to host.
                verifier_runner = DockerSandboxRunner(
                    DockerSandboxConfig(
                        image=self._docker_image or DEFAULT_DOCKER_IMAGE,
                        read_only_workspace=True,
                    ),
                    private_dir=self.paths.home,
                )
            self._orchestrator_worker = OrchestratorWorker(
                worker_id=f"local-{uuid4().hex[:8]}",
                store=self.orchestrator_store,
                executor=SubprocessCodingExecutor(
                    agent_home=self.paths.home,
                    sandbox_mode=self.sandbox_mode,
                    docker_image=self._docker_image,
                ),
                verifier=IndependentVerifier(shell_runner=verifier_runner),
                on_subagent_event=self._emit_subagent_event,
                on_task_terminal=make_orchestrator_terminal_hook(self.daemon_store),
                index_allocator=self._next_subagent_index,
            )
        else:
            if self._orchestrator_worker.on_subagent_event is None:
                self._orchestrator_worker.on_subagent_event = self._emit_subagent_event
            if self._orchestrator_worker.on_task_terminal is None:
                self._orchestrator_worker.on_task_terminal = make_orchestrator_terminal_hook(self.daemon_store)
            if self._orchestrator_worker.index_allocator is None:
                self._orchestrator_worker.index_allocator = self._next_subagent_index
        self._orchestrator_stop = asyncio.Event()
        self._orchestrator_task = loop.create_task(
            self._orchestrator_worker.run_forever(self._orchestrator_stop)
        )

    def _assemble_tools(self, *, role: ToolRole | None = None) -> list[Any]:
        active_role = role or self.effective_tool_role
        builtin = self._assemble_builtin_tools(role=active_role)
        if active_role in {"verifier", "coding_worker", "router", "chief_router"}:
            return builtin
        builtin_names = {t.name for t in builtin}
        mcp_tools: list[Any] = []
        for tool_obj in self.mcp_ext.tools_for_gate(self.permissions):
            if tool_obj.name in builtin_names:
                logger.warning("Skipping MCP tool '%s': collides with builtin tool", tool_obj.name)
                continue
            mcp_tools.append(tool_obj)
        return [*builtin, *mcp_tools]

    def _rebuild_agent_tools(self) -> None:
        self._tools = self._assemble_tools()
        if self._provider is not None and self._agent is not None:
            preserved = self._current_messages()
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=preserved,
            )

    def list_tools_with_tiers(self) -> list[tuple[str, str, str]]:
        result: list[tuple[str, str, str]] = []
        for t in self._tools:
            name = str(getattr(t, "name", type(t).__name__))
            tier = str(getattr(t, "permission_tier", "standard"))
            desc = str(getattr(t, "description", "")).strip()
            result.append((name, tier, desc))
        return result

    def list_tools(self) -> list[tuple[str, str]]:
        return [(name, desc) for name, _tier, desc in self.list_tools_with_tiers()]

    def _record_tool_audit(self, tool_name: str, args_preview: str, decision: str, mode: str) -> None:
        sid = getattr(self, "session", None).id if getattr(self, "session", None) is not None else ""
        self.store.record_tool_audit(
            session_id=sid,
            tool_name=tool_name,
            args_preview=args_preview,
            decision=decision,
            mode=mode,
        )

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        if handler is None or not is_inside_herdr():
            self.permissions.approval_handler = handler
            return

        async def _wrapped_approval(req: Any) -> Any:
            schedule_herdr_state_report("blocked")
            try:
                return await handler(req)
            finally:
                schedule_herdr_state_report("working" if self._prompt_running else "idle")

        self.permissions.approval_handler = _wrapped_approval

    def set_permission_mode(self, mode: str, *, persist: bool = False) -> PermissionMode:
        validated = validate_permission_mode(mode)
        changed = self.permissions.mode != validated
        self.permissions.mode = validated
        if persist:
            def _save_mode(cfg: AppConfig) -> bool:
                cfg.permission_mode = validated
                return True

            self.config = update_config(self.paths, _save_mode, initial=self.config)
        if changed:
            self._rebuild_agent_tools()
        return validated

    def set_allow_fake_ip(self, enabled: bool, *, persist: bool = True) -> bool:
        val = bool(enabled)
        self.config.allow_fake_ip = val
        if persist:
            def _save_fake_ip(cfg: AppConfig) -> bool:
                cfg.allow_fake_ip = val
                return True

            self.config = update_config(self.paths, _save_fake_ip, initial=self.config)
        return val

    def set_weather_cities(
        self, cities: list[WeatherCityConfig], *, persist: bool = True
    ) -> list[WeatherCityConfig]:
        cleaned = list(cities[:MAX_WEATHER_CITIES])
        self.config.weather_cities = cleaned
        if persist:
            def _save_weather(cfg: AppConfig) -> bool:
                cfg.weather_cities = list(cleaned)
                return True

            self.config = update_config(self.paths, _save_weather, initial=self.config)
        return list(self.config.weather_cities)

    def set_worker_update_callback(self, callback: WorkerUpdateCallback | None) -> None:
        self._worker_update_callback = callback
        if self._worker_manager is not None:
            self._worker_manager.set_update_callback(callback)

    def detach_waiting_workers(self) -> int:
        if self._worker_manager is None:
            return 0
        return self._worker_manager.detach_waiting_calls()

    def has_running_workers(self) -> bool:
        if self._worker_manager is None:
            return False
        return self._worker_manager.has_running_workers()

    async def stop_running_workers(self, reason: str = "stopped by user") -> int:
        if self._worker_manager is None:
            return 0
        return await self._worker_manager.stop_all_running(reason=reason)

    def undo_last_edit(self) -> UndoEntry:
        return self.undo_stack.undo_last()

    def subscribe_plan(self, listener: Callable[[list[PlanItem]], Any]) -> None:
        self._plan_listeners.append(listener)

    def _clear_plan(self) -> None:
        self.current_plan = []
        for listener in self._plan_listeners:
            listener([])

    def _create_plan_tool(self) -> Any:
        return create_plan_tool(self)

    def _create_share_image_tool(self) -> Any:
        return create_share_image_tool(self)

    def subscribe(self, listener: Callable[[Event], Any]) -> None:
        self._listeners.append(listener)
        if self._agent is not None:
            self._unsubscribes.append(self._agent.subscribe(listener))

    def _next_subagent_index(self) -> int:
        self._subagent_seq += 1
        return self._subagent_seq

    def subscribe_subagent(self, listener: SubagentEventCallback) -> Callable[[], None]:
        self._subagent_listeners.append(listener)
        return lambda: self._subagent_listeners.remove(listener) if listener in self._subagent_listeners else None

    def _emit_subagent_event(self, event: SubagentEvent) -> None:
        for listener in list(self._subagent_listeners):
            try:
                listener(event)
            except Exception:
                logger.debug("Subagent listener error ignored", exc_info=True)

    def _current_messages(self) -> list[Message]:
        if self._agent is not None:
            return [m for m in self._agent.state.messages if not isinstance(m, SystemMessage)]
        if self._session_persisted:
            return self.store.load_messages(self.session.id)
        return []

    def _expand_history_commands(self, messages: list[Message]) -> list[Message]:
        """Re-expand persisted raw `/skill:...` and `/<prompt>` user turns right before model calls."""
        from .extensions.skills import SkillCommandError

        expanded_list: list[Message] = []
        for msg in messages:
            if isinstance(msg, UserMessage) and isinstance(msg.content, str) and msg.content.lstrip().startswith("/"):
                try:
                    expanded, kind = self.skills_ext.expand_user_input(msg.content)
                except SkillCommandError:
                    expanded, kind = msg.content, None
                if kind is not None and expanded != msg.content:
                    expanded_list.append(replace(msg, content=expanded))
                    continue
            expanded_list.append(msg)
        return expanded_list

    def _format_router_mcp_connectors_summary(self) -> str:
        if self.effective_tool_role != "chief_router":
            return ""
        summaries = self.mcp_ext.connected_server_summaries()
        if not summaries:
            return ""
        parts: list[str] = []
        for item in summaries:
            t_names = list(item.get("tool_names") or [])
            preview = ", ".join(t_names[:6])
            if len(t_names) > 6:
                preview += f", +{len(t_names) - 6} more"
            if preview:
                parts.append(f"{item['name']} ({item['tool_count']} tools: {preview})")
            else:
                parts.append(f"{item['name']} ({item['tool_count']} tools)")
        return (
            "Connected MCP connectors (delegate via `run_worker` with `mcp_servers=[...]`): "
            + "; ".join(parts)
        )

    def _transform_context(self, messages: list[Message], *_args: Any) -> list[Message]:
        if self.store.revocation_revision() != self._revocation_revision:
            raise RuntimeError("附件状态已变更，请重试当前请求。")
        built = self.harness.build_context(
            self._expand_history_commands(messages),
            base_system_prompt=self.effective_system_prompt(),
            session_id=self.session.id,
            task_id=self.active_task_id,
            history_message_ids=self._window_message_ids,
            active_bot_name=self.active_bot_name,
            mcp_connectors_summary=self._format_router_mcp_connectors_summary(),
        )
        return annotate_tool_stall_advisory(built)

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
            limits=self.timeouts.to_run_limits(
                disable_tool_timeout=(self.effective_tool_role == "chief_router")
            ),
        )
        for listener in self._listeners:
            self._unsubscribes.append(self._agent.subscribe(listener))

    async def apply_profile(
        self,
        profile: ModelProfile,
        *,
        name: str | None = None,
        persist: bool = True,
    ) -> str:
        validated_thinking = validate_thinking_level(profile.thinking_level)
        profile.thinking_level = validated_thinking

        saved_name = (name or self.config.active_profile or profile.provider).strip() or "default"
        prov = mdl = None

        def install_profile(config: AppConfig) -> bool:
            nonlocal prov, mdl
            existing = config.profiles.get(saved_name)
            if existing is not None and not profile.resolved_model:
                if self._catalog_key(existing) == self._catalog_key(profile):
                    profile.resolved_model = existing.resolved_model
            prov, mdl = build_routed_provider(config, saved_name, profile_override=profile)
            config.upsert_profile(saved_name, profile, activate=True)
            return True

        try:
            if persist:
                next_config = update_config(self.paths, install_profile, initial=self.config)
            else:
                next_config = deepcopy(self.config)
                install_profile(next_config)
        except Exception:
            close = getattr(prov, "aclose", None)
            if callable(close):
                await close()
            raise
        preserved = self._current_messages()
        await self._close_agent_and_provider()

        self.config = next_config
        self._set_context_budget(profile, prov)
        self._provider = prov
        self._model = mdl
        self._resolved_model = profile.resolved_model or profile.model
        self._thinking_level = validated_thinking
        self._owns_provider = True
        self._build_agent(
            prov,
            mdl,
            thinking_level=validated_thinking,
            messages=preserved,
        )
        if self._session_persisted and self.session.message_count == 0:
            self.store.update_session_model(
                self.session.id,
                provider=profile.provider,
                model=profile.model,
                profile_name=saved_name,
                resolved_model=self._resolved_model,
            )
            refreshed = self.store.get_session(self.session.id)
            if refreshed is not None:
                self.session = refreshed
        elif not self._session_persisted:
            self.session = replace(
                self.session,
                profile_name=saved_name,
                provider=profile.provider,
                model=profile.model,
                resolved_model=self._resolved_model,
            )
        return saved_name

    async def select_profile(
        self,
        name: str,
        *,
        model: str | None = None,
        thinking_level: ThinkingLevel | str | None = None,
        persist: bool = True,
    ) -> ModelProfile:
        clean = name.strip()
        if clean not in self.config.profiles:
            raise KeyError(f"未找到模型 Profile：{clean}")
        target = self.config.profiles[clean]
        validated_thinking = (
            validate_thinking_level(thinking_level)
            if thinking_level is not None
            else validate_thinking_level(target.thinking_level)
        )
        clean_model = model.strip() if model is not None else ""
        if clean_model and clean_model != target.model:
            updated = replace(
                target,
                model=clean_model,
                resolved_model="",
                thinking_level=validated_thinking,
            )
        else:
            updated = replace(target, thinking_level=validated_thinking)
        await self.apply_profile(updated, name=clean, persist=persist)
        return updated

    async def new_session(self, *, title: str = "") -> SessionRecord:
        clean_title = title.strip()
        if clean_title:
            self.session = self.store.create_session(
                self.cwd,
                title=clean_title,
                profile_name=self.config.active_profile or "",
                provider=self.active_provider_name,
                model=self.active_model_name,
                resolved_model=self._resolved_model,
            )
            self._session_persisted = True
        else:
            self.session = self._make_ephemeral_session()
            self._session_persisted = False

        self._model_calls = 0
        self._total_duration_ms = 0
        self._window_message_ids = []
        self.permissions.session_allows.clear()
        self.undo_stack.clear()
        self.set_active_task("")
        self._clear_plan()
        self.harness.reset_turn_ref_cache()
        self.harness.active_session_id = self.session.id
        self._tools = self._assemble_tools()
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

    async def resume_session(
        self,
        session_id: str,
        *,
        restore_model: bool = True,
    ) -> tuple[SessionRecord, list[Message]]:
        record = self.store.get_session(session_id)
        if record is None:
            raise KeyError(f"未找到会话：{session_id}")
        messages = self.store.load_messages(record.id)
        self.session = record
        self._session_persisted = True
        self._model_calls = 0
        self._total_duration_ms = 0
        self._window_message_ids = [
            r.id for r in self.store.list_ledger_records(record.id, limit=100_000)
        ]
        self.permissions.session_allows.clear()
        self.undo_stack.clear()
        self.set_active_task("")
        self._clear_plan()
        self.harness.reset_turn_ref_cache()
        self.harness.active_session_id = record.id
        self._tools = self._assemble_tools()
        has_restorable_model = bool(
            restore_model
            and (
                record.model
                or (record.profile_name and record.profile_name in self.config.profiles)
                or record.provider == "injected"
            )
        )
        if has_restorable_model:
            await self._close_agent_and_provider()
            self._restore_model_for_session(record)
        elif self._agent is not None:
            await self._agent.aclose()
        if self._provider is not None:
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=messages,
            )
        return record, messages

    def rename_session(self, title: str) -> SessionRecord:
        self._ensure_session_persisted()
        self.session = self.store.rename_session(self.session.id, title)
        return self.session

    def list_sessions(self, *, limit: int = 30, include_empty: bool = False) -> list[SessionRecord]:
        return self.store.list_sessions(cwd=self.cwd, limit=limit, include_empty=include_empty)

    async def reset_session(self) -> None:
        await self.new_session()

    def get_stats(self) -> SessionStats:
        messages = self._current_messages()
        if self._session_persisted:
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
        if self._prompt_running:
            raise RuntimeError("当前已有请求正在运行。")
        self._prompt_running = True
        self.last_persisted_assistant_id = ""
        schedule_herdr_state_report("working")
        try:
            return await self._prompt(text)
        finally:
            self._prompt_running = False
            schedule_herdr_state_report("idle")

    def steer(self, text: str) -> bool:
        """Inject a mid-turn steering message into an actively running agent turn without aborting it."""
        clean = text.strip()
        if not clean or self._agent is None or not self._prompt_running:
            return False
        expanded_text, _expanded_kind = self.skills_ext.expand_user_input(clean)
        self._agent.steer(expanded_text)
        return True

    async def ensure_extensions_setup(self) -> None:
        if self._extensions_ready:
            return
        if self._setup_lock is None:
            self._setup_lock = asyncio.Lock()
        async with self._setup_lock:
            if self._extensions_ready:
                return
            await self.extensions.setup_all(self)
            if not self._owns_mcp_ext:
                await self.mcp_ext.ensure_initialized()
            if self.mcp_ext.tools:
                self._rebuild_agent_tools()
            self._extensions_ready = True
            if self.store.list_pending_memory_jobs(limit=1):
                self._schedule_background_distill()

    def trust_workspace_skills(self) -> None:
        self.skills_ext.trust_current_workspace()
        self._rebuild_agent_tools()

    def untrust_workspace_skills(self) -> None:
        self.skills_ext.untrust_current_workspace()
        self._rebuild_agent_tools()

    async def reload_extensions(self) -> dict[str, Any]:
        """Reload skills, prompt templates, and MCP servers without losing current session history."""
        if not self._extensions_ready:
            if self._setup_lock is None:
                self._setup_lock = asyncio.Lock()
            async with self._setup_lock:
                if not self._extensions_ready:
                    await self.extensions.setup_all(self)
                    self._extensions_ready = True
        if self.paths.config_path.exists():
            reloaded_cfg = load_config(self.paths)
            self.config.extra_skill_paths = list(reloaded_cfg.extra_skill_paths)
            self.config.browser = reloaded_cfg.browser
            self.config.herdr = reloaded_cfg.herdr
            self.config.allow_fake_ip = reloaded_cfg.allow_fake_ip
            self.config.weather_cities = list(reloaded_cfg.weather_cities)
            if reloaded_cfg.browser is not None and reloaded_cfg.browser.binary_dir:
                ensure_binary_dir_on_path(reloaded_cfg.browser.binary_dir)
            if reloaded_cfg.herdr is not None and reloaded_cfg.herdr.binary_dir:
                ensure_binary_dir_on_path(reloaded_cfg.herdr.binary_dir)
            self.skills_ext.set_extra_skill_paths(self._configured_extra_skill_paths(reloaded_cfg))
        else:
            self.config.extra_skill_paths = []
            self.config.browser = None
            self.config.herdr = None
            self.skills_ext.set_extra_skill_paths(())
        self.invalidate_browser_status_cache()
        self.invalidate_herdr_status_cache()
        skills, prompts, skill_diags = self.skills_ext.reload()
        statuses = await self.mcp_ext.reload() if self._owns_mcp_ext else list(self.mcp_ext.statuses)
        self._rebuild_agent_tools()
        if self.store.list_pending_memory_jobs(limit=1):
            self._schedule_background_distill()
        return {
            "skills": len(skills),
            "prompts": len(prompts),
            "mcp_servers": len(statuses),
            "mcp_connected": sum(1 for s in statuses if s.state == "connected"),
            "mcp_tools": len(self.mcp_ext.tools),
            "diagnostics": [*skill_diags, *self.mcp_ext.diagnostics],
        }

    def _schedule_background_distill(self) -> None:
        """Spawn a non-blocking background worker task to drain pending memory_jobs."""
        if self._distill_task is not None and not self._distill_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._distill_task = loop.create_task(self._run_background_distill())

    async def _run_background_distill(self) -> None:
        try:
            pending_jobs = self.store.list_pending_memory_jobs(limit=32)
            max_cycles = 16
            cycles = 0
            while (pending_jobs or self.background_queue.pending_count) and cycles < max_cycles:
                cycles += 1
                await asyncio.to_thread(self.distill_pending_memory)
                next_pending = self.store.list_pending_memory_jobs(limit=32)
                if pending_jobs == next_pending and not self.background_queue.pending_count:
                    break
                # Back off briefly if jobs remain pending after a pass (e.g., failing jobs retrying)
                # so transient errors do not tight-spin CPU/SQLite.
                if next_pending and any(j.attempts > 0 for j in next_pending):
                    await asyncio.sleep(0.2)
                pending_jobs = next_pending
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background memory distillation worker stopped: %s", exc)

    async def wait_background_distill(self, *, timeout: float = 5.0) -> None:
        task = self._distill_task
        if task is not None and not task.done():
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def _prepare_prompt(self, text: str) -> tuple[str, str | None]:
        await self.ensure_extensions_setup()
        expanded_text, expanded_kind = self.skills_ext.expand_user_input(text)
        revision = self.store.revocation_revision()
        if revision != self._revocation_revision:
            self._revocation_revision = revision
            self._reload_history()
        await self._try_resolve_model_from_catalog()
        return expanded_text, expanded_kind

    async def _prompt(self, text: str) -> Any:
        target_session_id = self.session.id
        target_provider = self._provider
        self._preflight_aborted = False
        self._preflight_task = asyncio.create_task(self._prepare_prompt(text))
        try:
            expanded_text, expanded_kind = await self._preflight_task
        except asyncio.CancelledError:
            if self._preflight_aborted:
                raise RuntimeError("当前请求已中止。") from None
            raise
        finally:
            self._preflight_task = None
        if self._preflight_aborted:
            raise RuntimeError("当前请求已中止。")
        agent = self._agent
        if agent is None or target_provider is not self._provider or target_session_id != self.session.id:
            raise RuntimeError("请求准备期间会话或模型已切换，请重新发送。")
        self._ensure_session_persisted()
        self.harness.begin_turn()
        self.store.update_session_model(
            target_session_id,
            provider=self.active_provider_name,
            model=self.active_model_name,
            profile_name=self.config.active_profile or "",
            resolved_model=self._resolved_model,
        )
        started = time.perf_counter()
        raw_state_msgs = getattr(agent, "_messages", None)
        state_start_len = len(raw_state_msgs) if isinstance(raw_state_msgs, list) else len(agent.state.messages)
        flushed_count = 0
        persisted: list[Any] = []
        replaced_expanded_user = False

        def _normalize_batch(batch: list[Any]) -> tuple[list[Any], bool]:
            if expanded_kind is not None and expanded_text != text and not replaced_expanded_user:
                out = list(batch)
                for idx, msg in enumerate(out):
                    if isinstance(msg, UserMessage) and msg.content == expanded_text:
                        out[idx] = replace(msg, content=text)
                        return out, True
                return out, False
            return batch, False

        def _is_tool_call_balanced(batch: list[Any]) -> bool:
            pending_ids: set[str] = set()
            for msg in batch:
                if isinstance(msg, AssistantMessage):
                    for block in getattr(msg, "content", ()):
                        if getattr(block, "type", "") == "tool_call":
                            cid = str(getattr(block, "id", "") or "")
                            if cid:
                                pending_ids.add(cid)
                elif isinstance(msg, ToolResultMessage):
                    cid = str(getattr(msg, "call_id", None) or getattr(msg, "tool_call_id", None) or "")
                    pending_ids.discard(cid)
            return not pending_ids

        def _flush_step(ev: Event) -> None:
            nonlocal flushed_count, replaced_expanded_user
            if ev.type != "turn_end":
                return
            live_msgs = getattr(agent, "_messages", None)
            state_msgs = live_msgs if isinstance(live_msgs, list) else agent.state.messages
            start_idx = state_start_len + flushed_count
            if len(state_msgs) <= start_idx:
                return
            raw_slice = list(state_msgs[start_idx:])
            if not _is_tool_call_balanced(raw_slice):
                return
            batch, did_replace = _normalize_batch(raw_slice)
            if not batch:
                return
            try:
                recs = self.store.append_messages(
                    target_session_id,
                    batch,
                    source_binding_ids=self.harness.source_binding_ids,
                    enqueue_memory_distill=False,
                )
            except Exception as exc:
                logger.warning("Incremental ledger flush failed (will retry at turn end): %s", exc)
                return
            if did_replace:
                replaced_expanded_user = True
            flushed_count += len(batch)
            persisted.extend(recs)
            for rec in reversed(recs):
                if rec.role == "assistant":
                    self.last_persisted_assistant_id = rec.id
                    break
            if self.session.id == target_session_id:
                self._window_message_ids.extend(r.id for r in recs)

        unsub_flush = agent.subscribe(_flush_step)
        result: Any = None
        new_messages: list[Any] = []
        try:
            result = await agent.prompt(expanded_text)
            new_messages = list(getattr(result, "messages", None) or [])
            remaining_raw = new_messages[flushed_count:] if len(new_messages) > flushed_count else []
            if remaining_raw:
                remaining, did_replace = _normalize_batch(remaining_raw)
                if remaining:
                    tail_recs = self.store.append_messages(
                        target_session_id,
                        remaining,
                        source_binding_ids=self.harness.source_binding_ids,
                        enqueue_memory_distill=False,
                    )
                    if did_replace:
                        replaced_expanded_user = True
                    flushed_count += len(remaining)
                    persisted.extend(tail_recs)
                    for rec in reversed(tail_recs):
                        if rec.role == "assistant":
                            self.last_persisted_assistant_id = rec.id
                            break
                    if self.session.id == target_session_id:
                        self._window_message_ids.extend(r.id for r in tail_recs)
        finally:
            unsub_flush()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            if self.session.id == target_session_id:
                self._model_calls += 1
                self._total_duration_ms += elapsed_ms
            if persisted:
                allow_distill = self.effective_tool_role != "router"
                if allow_distill:
                    try:
                        self.store.enqueue_memory_job(target_session_id, [r.id for r in persisted])
                    except Exception as exc:
                        logger.warning("Failed to enqueue memory distill job: %s", exc)
                    try:
                        self.background_queue.enqueue(
                            {"kind": "memory_distill", "session_id": target_session_id}
                        )
                    except QueueFullError:
                        logger.debug("Background queue full; memory job remains durable in SQLite")
                    self._schedule_background_distill()
                if self.session.id == target_session_id:
                    try:
                        refreshed = self.store.get_session(target_session_id)
                        if refreshed is not None:
                            self.session = refreshed
                    except Exception as exc:
                        logger.warning("Failed to refresh session after prompt: %s", exc)
            try:
                if agent is self._agent and self.session.id == target_session_id:
                    sync_msgs = new_messages
                    if not sync_msgs and persisted:
                        live_msgs = getattr(agent, "_messages", None)
                        if isinstance(live_msgs, list) and len(live_msgs) > state_start_len:
                            sync_msgs = list(live_msgs[state_start_len:])
                    if sync_msgs:
                        self._sync_resolved_model_from_messages(
                            sync_msgs, target_session_id=target_session_id
                        )
            except Exception as exc:
                logger.warning("Failed to sync resolved model after prompt: %s", exc)
        return result

    @staticmethod
    def _catalog_key(profile: ModelProfile) -> tuple[str, str, str]:
        return profile.provider, profile.base_url.strip(), profile.model

    @property
    def _resolved_display_name(self) -> str:
        active = self.config.active
        if active is None:
            return ""
        catalog = self._catalogs.get(self._catalog_key(active), {})
        return catalog.get(self._resolved_model or active.model, "")

    async def _try_resolve_model_from_catalog(self) -> None:
        """Best-effort one-shot lookup of display_name from /v1/models, cached per (provider, base_url, model)."""
        active = self.config.active
        if active is None or not self._owns_provider:
            return
        cache_key = self._catalog_key(active)
        if cache_key in self._catalogs:
            return
        last_fail = self._catalog_failed_at.get(cache_key)
        if last_fail is not None and (time.monotonic() - last_fail) < 60.0:
            return
        try:
            catalog = await fetch_api_model_catalog(
                active.provider,
                base_url=active.base_url,
                api_key=active.api_key,
                timeout_seconds=2.5,
            )
        except Exception as exc:
            self._catalog_failed_at[cache_key] = time.monotonic()
            logger.debug("Catalog model lookup skipped: %s", exc)
            return
        self._catalogs[cache_key] = catalog
        self._catalog_failed_at.pop(cache_key, None)

    def _apply_resolved_model(self, reported: str, *, target_session_id: str | None = None) -> None:
        clean = reported.strip()
        if not clean or clean == "mock" or clean == self._resolved_model:
            return
        self._resolved_model = clean
        active = self.config.active
        active_name = self.config.active_profile
        if active is not None and active_name:
            identity = self._catalog_key(active)
            active.resolved_model = clean

            def update_identity(config: AppConfig) -> bool:
                current = config.profiles.get(active_name)
                if current is None or self._catalog_key(current) != identity or current.resolved_model == clean:
                    return False
                current.resolved_model = clean
                return True

            update_config(self.paths, update_identity)
        sid = target_session_id or (self.session.id if self._session_persisted else "")
        if sid:
            self.store.update_session_resolved_model(sid, clean)
            if self.session.id == sid:
                refreshed = self.store.get_session(sid)
                if refreshed is not None:
                    self.session = refreshed

    def _sync_resolved_model_from_messages(
        self, messages: list[Message], *, target_session_id: str | None = None
    ) -> None:
        for msg in reversed(messages):
            if isinstance(msg, AssistantMessage):
                reported = str(
                    getattr(msg, "response_model", "") or getattr(msg, "model", "") or ""
                ).strip()
                if reported and reported != "mock":
                    self._apply_resolved_model(reported, target_session_id=target_session_id)
                break

    def runtime_diagnostics(self) -> dict[str, Any]:
        provider_health = (
            self._provider.health_snapshot()
            if isinstance(self._provider, FailoverProvider)
            else []
        )
        skipped_fallbacks = (
            list(self._provider.skipped_fallbacks)
            if isinstance(self._provider, FailoverProvider)
            else []
        )
        lock_error = ""
        try:
            lock_checks = self.extension_lock.verify_all()
        except Exception as exc:
            lock_checks = []
            lock_error = f"{type(exc).__name__}: {exc}"
        return {
            "recovery_notice": self.config.recovery_notice,
            "sandbox_mode": self.sandbox_mode,
            "timeouts": self.timeouts,
            "provider_health": provider_health,
            "skipped_fallbacks": skipped_fallbacks,
            "extensions_health": self.extensions.health_report(),
            "extension_lock_checks": lock_checks,
            "extension_lock_error": lock_error,
            "extension_lock_recovery": self.extension_lock.last_recovery_notice,
            "queue": {
                "pending": self.background_queue.pending_count,
                "max_pending": self.background_queue.max_pending,
                "batch_size": self.background_queue.batch_size,
                "rejected": self.background_queue.rejected_count,
                "processed": self.background_queue.processed_count,
            },
        }

    def abort(self) -> None:
        if self._preflight_task is not None:
            self._preflight_aborted = True
            self._preflight_task.cancel()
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
        self._provider = self._injected_provider if not self._owns_provider else None
        self._unsubscribes.clear()

    async def aclose(self) -> None:
        if self._worker_manager is not None:
            try:
                await asyncio.wait_for(
                    self._worker_manager.aclose(), timeout=self.timeouts.shutdown_grace_timeout
                )
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        if self._orchestrator_stop is not None:
            self._orchestrator_stop.set()
        if self._orchestrator_task is not None and not self._orchestrator_task.done():
            self._orchestrator_task.cancel()
            try:
                await asyncio.wait_for(
                    self._orchestrator_task, timeout=self.timeouts.shutdown_grace_timeout
                )
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        if self._distill_task is not None and not self._distill_task.done():
            try:
                await asyncio.wait_for(
                    self._distill_task, timeout=self.timeouts.shutdown_grace_timeout
                )
            except asyncio.TimeoutError:
                self._distill_task.cancel()
                try:
                    await self._distill_task
                except asyncio.CancelledError:
                    pass
        await self.extensions.aclose_all(grace_timeout=self.timeouts.shutdown_grace_timeout)
        await self._close_agent_and_provider()
        self.store.close()
        self.undo_stack.clear()
