from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from pi_python import Event

from ..bots import BotStore
from ..daemon import DeliveryResult, NotificationRecord
from ..runtime import AgentRuntime
from .approvals import ApprovalBroker
from .serializers import _serialize_notification

logger = logging.getLogger(__name__)


class GlobalEventHub:
    """In-memory pub/sub fan-out for /api/events global SSE subscribers (Bot streams, notifications, webhooks)."""

    def __init__(self, *, max_queue: int = 128) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._max_queue = max_queue

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((event_name, payload))
            except asyncio.QueueFull:
                pass


class ServerEventHubNotifier:
    """Notifier plugin that broadcasts routed daemon notifications to /api/events SSE clients and appends to Chief Bot."""

    name = "desktop_sse"

    def __init__(self, hub: GlobalEventHub, bot_store: BotStore | None = None) -> None:
        self._hub = hub
        self._bot_store = bot_store

    async def send(self, notification: NotificationRecord) -> DeliveryResult:
        push_bot_id = ""
        if self._bot_store is not None:
            try:
                push_bot_id = await asyncio.to_thread(
                    self._bot_store.append_push_to_bot,
                    notification.title,
                    notification.body,
                    artifact_ids=notification.artifact_ids,
                )
            except Exception:
                logger.debug("Failed appending notification to push Bot", exc_info=True)
        self._hub.publish("notification", _serialize_notification(notification, bot_id=push_bot_id))
        return DeliveryResult(channel=self.name, ok=True, detail="broadcast to desktop SSE")


@dataclass(slots=True)
class BotSlot:
    bot_id: str
    runtime: AgentRuntime
    owns_runtime: bool = False
    busy: bool = False
    active_turn_id: str = ""
    live_status: str = ""
    task: asyncio.Task[None] | None = None
    event_sink: Callable[[Event], None] | None = None
    pending_steers: list[str] = field(default_factory=list)
    pending_system_events: list[str] = field(default_factory=list)
    needs_config_sync: bool = False
    needs_tools_sync: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def dispatch(self, event: Event) -> None:
        if self.event_sink is not None:
            self.event_sink(event)


class BotPool:
    """Per-Bot runtime pool allowing concurrent multi-Bot chats, shared MCP pool, and non-blocking switching."""

    def __init__(
        self,
        *,
        primary_runtime: AgentRuntime,
        bot_store: BotStore,
        broker: ApprovalBroker,
        chat_busy: list[bool],
        on_slot_created: Callable[[BotSlot], None] | None = None,
    ) -> None:
        self._runtime = primary_runtime
        self._bot_store = bot_store
        self._broker = broker
        self._chat_busy = chat_busy
        self._on_slot_created = on_slot_created
        self.slots: dict[str, BotSlot] = {}
        self._primary_owner_bot_id: str | None = None
        self._global_active_profile: str = primary_runtime.config.active_profile or ""
        self._lock = asyncio.Lock()

    def record_global_active_profile(self, profile_name: str | None) -> None:
        self._global_active_profile = (profile_name or "").strip()

    def is_primary_busy(self) -> bool:
        if self._chat_busy[0]:
            return True
        if self._primary_owner_bot_id and self._primary_owner_bot_id in self.slots:
            return self.slots[self._primary_owner_bot_id].busy
        return False

    def is_any_busy(self) -> bool:
        if self._chat_busy[0]:
            return True
        return any(slot.busy for slot in self.slots.values())

    def slot_for(self, bot_id: str) -> BotSlot | None:
        return self.slots.get(bot_id)

    async def ensure_slot(self, bot: Any) -> BotSlot:
        async with self._lock:
            existing = self.slots.get(bot.id)
            if existing is not None:
                return existing
            # In unit tests with injected ScriptedProvider, reuse primary runtime so mocks stay deterministic.
            if self._runtime._injected_provider is not None or self._primary_owner_bot_id is None:
                if self._primary_owner_bot_id is None:
                    self._primary_owner_bot_id = bot.id
                slot = BotSlot(bot_id=bot.id, runtime=self._runtime, owns_runtime=False)
                self.slots[bot.id] = slot
                if self._on_slot_created is not None:
                    self._on_slot_created(slot)
                return slot
            child_mail_kwargs: dict[str, Any] = {"mail_store": self._runtime.mail_store}
            if getattr(self._runtime, "_mail_config_injected", False):
                child_mail_kwargs["mail_config"] = self._runtime.mail_config
                child_mail_kwargs["mail_adapters"] = self._runtime.get_mail_adapters()
            child = AgentRuntime(
                cwd=self._runtime.cwd,
                paths=self._runtime.paths,
                session_id=bot.session_id,
                allow_shell=self._runtime.allow_shell,
                permission_mode=self._runtime.permissions.mode,
                shared_mcp_ext=self._runtime.mcp_ext,
                sandbox_mode=self._runtime.sandbox_mode,
                docker_image=self._runtime._docker_image,
                tool_role=self._runtime.tool_role,
                orchestrator_store=self._runtime.orchestrator_store,
                auto_start_orchestrator=False,
                on_orchestrator_task_ready=lambda _tid: self._runtime.ensure_orchestrator_running(),
                restore_model=False,
                **child_mail_kwargs,
            )
            child.set_approval_handler(self._broker.make_handler(bot.id))
            child.set_active_bot_persona(bot.name, bot.persona)
            slot = BotSlot(bot_id=bot.id, runtime=child, owns_runtime=True, needs_config_sync=True)
            child.subscribe(slot.dispatch)
            self.slots[bot.id] = slot
            if self._on_slot_created is not None:
                self._on_slot_created(slot)
            return slot

    async def sync_slot_config(self, slot: BotSlot, bot: Any | None = None) -> None:
        if slot.busy:
            slot.needs_config_sync = True
            return
        rt = slot.runtime
        if rt is not self._runtime:
            if rt.permissions.mode != self._runtime.permissions.mode:
                rt.set_permission_mode(self._runtime.permissions.mode, persist=False)
            # Always work on an isolated copy of AppConfig so per-Bot overrides never mutate global config
            isolated_cfg = deepcopy(self._runtime.config)
            if self._global_active_profile and self._global_active_profile in isolated_cfg.profiles:
                isolated_cfg.active_profile = self._global_active_profile
            rt.config = isolated_cfg
        if bot is not None:
            rt.set_active_bot_persona(bot.name, bot.persona)

        global_default = (
            self._global_active_profile
            if self._global_active_profile and self._global_active_profile in self._runtime.config.profiles
            else (self._runtime.config.active_profile or "")
        )

        # Determine target profile/model for this slot without persisting local Bot overrides globally
        pref_prof = (bot.preferred_profile if bot is not None else "") or ""
        pref_model = (bot.preferred_model if bot is not None else "") or ""
        if pref_prof and pref_prof in rt.config.profiles:
            target_name = pref_prof
            target_prof = rt.config.profiles[target_name]
            desired_model = pref_model or target_prof.model
            desired_thinking = target_prof.thinking_level
        else:
            target_name = global_default
            target_prof = rt.config.profiles.get(target_name) if target_name else None
            desired_model = target_prof.model if target_prof is not None else ""
            desired_thinking = target_prof.thinking_level if target_prof is not None else rt._thinking_level

        if target_name and target_name in rt.config.profiles and target_prof is not None:
            need_switch = (
                rt.config.active_profile != target_name
                or (desired_model and rt.active_model_name != desired_model)
                or rt._thinking_level != desired_thinking
            )
            if need_switch:
                try:
                    await rt.select_profile(
                        target_name,
                        model=desired_model or None,
                        thinking_level=desired_thinking,
                        persist=False,
                    )
                except Exception:
                    logger.debug("Bot slot model sync skipped", exc_info=True)
        slot.needs_config_sync = False

    async def sync_all_idle(self) -> None:
        for slot in list(self.slots.values()):
            if slot.runtime is self._runtime:
                continue
            if slot.busy:
                slot.needs_config_sync = True
            else:
                bot = await asyncio.to_thread(self._bot_store.get_bot, slot.bot_id)
                await self.sync_slot_config(slot, bot)

    def refresh_all_tools(self) -> None:
        for slot in list(self.slots.values()):
            if slot.runtime is self._runtime:
                continue
            if slot.busy:
                slot.needs_tools_sync = True
            else:
                slot.runtime.config.herdr = deepcopy(self._runtime.config.herdr)
                slot.runtime.config.browser = deepcopy(self._runtime.config.browser)
                slot.runtime.invalidate_browser_status_cache()
                slot.runtime.invalidate_herdr_status_cache()
                slot.runtime.skills_ext.set_extra_skill_paths(
                    slot.runtime._configured_extra_skill_paths(slot.runtime.config)
                )
                slot.runtime.skills_ext.reload()
                slot.runtime._rebuild_agent_tools()
                slot.needs_tools_sync = False

    async def drop_slot(self, bot_id: str) -> None:
        slot = self.slots.pop(bot_id, None)
        if slot is None:
            return
        if self._primary_owner_bot_id == bot_id:
            self._primary_owner_bot_id = None
        if slot.task is not None and not slot.task.done():
            self._broker.deny_for_bot(bot_id)
            slot.pending_system_events.clear()
            slot.runtime.detach_waiting_workers()
            slot.runtime.abort()
            try:
                await asyncio.wait_for(asyncio.shield(slot.task), timeout=2.0)
            except (TimeoutError, asyncio.CancelledError, Exception):
                slot.task.cancel()
        if slot.owns_runtime:
            try:
                await slot.runtime.aclose()
            except Exception:
                pass

    async def aclose(self) -> None:
        for bid in list(self.slots.keys()):
            await self.drop_slot(bid)
