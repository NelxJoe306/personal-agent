from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, Literal

from pi_python import ImageContent, TextContent, ToolResult, tool

from .browser import create_browser_tools
from .herdr import create_herdr_tools
from .documents import (
    IMAGE_SUFFIX_BY_MIME,
    MAX_IMAGE_BYTES,
    _maybe_resize_image,
    detect_image_mime,
)
from .feeds import create_feeds_tools
from .mail import create_mail_tools
from .orchestrator import (
    create_lightweight_subagent_tool,
    create_orchestrator_tools,
    create_worker_tools,
)
from .runtime_prompt import PlanItem, _normalize_plan_status
from .tools import _resolve_in_workspace, create_coding_tools
from .weather import create_weather_tools
from .web_tools import create_web_tools

ToolRole = Literal["interactive", "chief_router", "coding_worker", "verifier", "router"]

BUILTIN_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "read",
        "glob",
        "grep",
        "write",
        "edit",
        "bash",
        "web_fetch",
        "search_ledger",
        "fetch_messages",
        "read_attached_file",
        "save_checkpoint",
        "read_skill",
        "update_plan",
        "run_subagents",
        "run_worker",
        "check_worker",
        "stop_worker",
        "dispatch_coding_task",
        "get_task_status",
        "list_tasks",
        "resume_task",
        "list_inbox",
        "list_pending_approvals",
        "propose_approval",
        "manage_browser",
        "browser_run",
        "manage_herdr",
        "herdr_list",
        "herdr_read",
        "herdr_run",
        "herdr_send",
        "herdr_wait",
        "herdr_kill",
        "manage_feeds",
        "manage_weather",
        "share_image",
    }
)


def create_daemon_tools(runtime: Any) -> list[Any]:
    """Read-only inbox inspection tools."""

    @tool
    async def list_inbox(unread_only: bool = True, limit: int = 10) -> str:
        """List recent daemon inbox notifications & digests (read-only)."""
        await runtime.permissions.authorize("list_inbox", "read-only", {"unread_only": unread_only})
        rows = await asyncio.to_thread(
            runtime.daemon_store.list_notifications,
            unread_only=unread_only,
            limit=max(1, min(limit, 50)),
        )
        if not rows:
            return "Inbox is empty."
        payload = [
            {
                "id": r.id,
                "level": r.level.value,
                "title": r.title,
                "body": r.body[:400],
                "approval_id": r.approval_id,
                "session_id": r.session_id,
                "artifact_ids": list(r.artifact_ids),
                "read": bool(r.read_at),
                "created_at": r.created_at,
            }
            for r in rows
        ]
        return json.dumps(payload, ensure_ascii=False, indent=2)

    setattr(list_inbox, "permission_tier", "read-only")
    return [list_inbox]


def create_plan_tool(runtime: Any) -> Any:
    @tool
    async def update_plan(items: list[dict[str, Any]]) -> str:
        """Update the lightweight task checklist shown in the UI (up to 12 items with title and status: pending|in_progress|done|blocked)."""
        await runtime.permissions.authorize("update_plan", "session-state", {"items": items})
        parsed: list[PlanItem] = []
        for raw in items[:12]:
            if not isinstance(raw, dict):
                continue
            title = str(
                raw.get("title")
                or raw.get("content")
                or raw.get("step")
                or raw.get("task")
                or ""
            ).strip()
            if not title:
                continue
            status = _normalize_plan_status(str(raw.get("status", "pending")))
            parsed.append(PlanItem(title=title[:120], status=status))
        runtime.current_plan = parsed
        for listener in runtime._plan_listeners:
            listener(list(parsed))
        done_cnt = sum(1 for i in parsed if i.status == "done")
        return f"Updated plan ({done_cnt}/{len(parsed)} done)."

    setattr(update_plan, "permission_tier", "session-state")
    return update_plan


def create_share_image_tool(runtime: Any, *, permission_gate: Any | None = None) -> Any:
    active_gate = permission_gate if permission_gate is not None else runtime.permissions

    @tool
    async def share_image(path: str, caption: str = "") -> ToolResult:
        """Register a workspace image/screenshot (png/jpg/webp/gif) into LocalBlobStore for inline display in the Desktop UI and return it as ImageContent for visual self-check."""
        target, rel_posix = _resolve_in_workspace(runtime.cwd, path, runtime.paths.home)
        await active_gate.authorize("share_image", "read-only", {"path": rel_posix})
        if not target.is_file():
            raise FileNotFoundError(f"Image file not found: {path}")
        size = target.stat().st_size
        if size <= 0:
            raise ValueError(f"Image file '{rel_posix}' is empty.")
        if size > MAX_IMAGE_BYTES:
            raise ValueError(
                f"Image '{rel_posix}' is too large ({size} bytes; max {MAX_IMAGE_BYTES} bytes)."
            )
        raw = await asyncio.to_thread(target.read_bytes)
        mime = detect_image_mime(raw)
        if mime is None:
            raise ValueError(
                f"File '{rel_posix}' is not a valid PNG, JPEG, WebP, or GIF image."
            )
        canonical_suffix = IMAGE_SUFFIX_BY_MIME[mime]
        stored = await asyncio.to_thread(
            runtime.blobs.put_bytes,
            raw,
            namespace="screenshots",
            suffix=canonical_suffix,
        )
        resized_bytes, resized_mime = await asyncio.to_thread(_maybe_resize_image, raw, mime)
        encoded = base64.b64encode(resized_bytes).decode("ascii")
        clean_caption = " ".join(str(caption or "").split())[:200]
        caption_part = f" | caption: {clean_caption}" if clean_caption else ""
        text = (
            f"Shared image for inline Desktop preview: artifact_id={stored.artifact_id} "
            f"(source={rel_posix}, mime={mime}, bytes={stored.size_bytes}{caption_part}). "
            f"The Desktop UI renders `{stored.artifact_id}` automatically below your reply; "
            f"visually inspect the attached image to verify it before answering."
        )
        return ToolResult(
            content=[
                TextContent(text=text),
                ImageContent(data=encoded, mime_type=resized_mime),
            ]
        )

    setattr(share_image, "permission_tier", "read-only")
    return share_image


def assemble_builtin_tools(runtime: Any, *, role: ToolRole | None = None) -> list[Any]:
    """Assemble role-scoped built-in tools (interactive, chief_router, verifier, router, or coding_worker)."""
    active_role = role or runtime.effective_tool_role
    allow_worker_browser_run = bool(
        active_role in {"interactive", "chief_router"}
        and runtime.allow_shell
        and runtime.sandbox_mode != "docker"
    )
    allow_direct_browser_run = bool(
        active_role == "interactive"
        and runtime.allow_shell
        and runtime.sandbox_mode != "docker"
    )
    herdr_exec_enabled = bool(
        active_role in {"interactive", "chief_router"}
        and runtime.allow_shell
        and runtime.sandbox_mode != "docker"
        and runtime.probe_herdr_status().connected
    )
    browser_run_available = (
        (
            lambda: bool(
                (st := runtime.probe_browser_status()).connected and st.binary_path
            )
        )
        if allow_worker_browser_run
        else None
    )
    coding = create_coding_tools(
        runtime.cwd,
        private_dir=runtime.paths.home,
        permission_gate=runtime.permissions,
        undo_stack=runtime.undo_stack,
        blobs=runtime.blobs,
        shell_runner=runtime.shell_runner,
        bash_default_timeout=runtime.timeouts.tool_execution_timeout,
        bash_idle_timeout=runtime.timeouts.tool_idle_timeout,
        browser_run_available=browser_run_available,
    )
    allow_fake_ip_getter = lambda: True if getattr(runtime.config, "allow_fake_ip", False) else None
    web_tools = create_web_tools(
        permission_gate=runtime.permissions,
        blobs=runtime.blobs,
        transport=runtime._web_transport,
        dns_resolver=runtime._web_dns_resolver,
        allow_fake_ip=allow_fake_ip_getter,
    )
    if active_role == "verifier":
        readonly_coding = [t for t in coding if getattr(t, "permission_tier", "") == "read-only"]
        readonly_harness = [
            t
            for t in runtime.harness.create_harness_tools(permission_gate=runtime.permissions)
            if getattr(t, "permission_tier", "") == "read-only"
        ]
        # Headless `--role verifier` is strictly isolated from private personal emails;
        # interactive / chief_router `/mode plan` keeps L0 read-only mail inspection.
        is_interactive_plan = (
            role is None and runtime.tool_role in {None, "chief_router"} and runtime.permissions.mode == "plan"
        )
        readonly_mail = (
            create_mail_tools(
                runtime.mail_store,
                mail_config=runtime.mail_config,
                mail_config_getter=runtime.reload_mail_config,
                permission_gate=runtime.permissions,
                include_write_tools=False,
            )
            if is_interactive_plan
            else []
        )
        return [
            *readonly_coding,
            *web_tools,
            *readonly_harness,
            *readonly_mail,
            *create_daemon_tools(runtime),
            runtime.skills_ext.create_skill_tool(permission_gate=runtime.permissions),
            create_plan_tool(runtime),
        ]
    if active_role == "router":
        # Strictly isolated Router role: NO workspace file reads, NO private ledger search,
        # NO mailbox search/send, NO bash/write/edit/web, NO self-approval, NO subagent recursion.
        readonly_orch = [
            t
            for t in create_orchestrator_tools(
                runtime.orchestrator_store,
                repo_root=runtime.cwd,
                permission_gate=runtime.permissions,
            )
            if getattr(t, "permission_tier", "") == "read-only"
        ]
        return [
            *readonly_orch,
            *create_daemon_tools(runtime),
        ]
    if active_role == "coding_worker":
        return [t for t in coding if runtime.allow_shell or t.name != "bash"]

    orchestrator_tools = create_orchestrator_tools(
        runtime.orchestrator_store,
        repo_root=runtime.cwd,
        permission_gate=runtime.permissions,
        on_task_ready=runtime._on_orchestrator_task_ready,
    )
    mail_tools = create_mail_tools(
        runtime.mail_store,
        mail_config=runtime.mail_config,
        mail_config_getter=runtime.reload_mail_config,
        adapters_getter=runtime.get_mail_adapters,
        workspace=runtime.cwd,
        mail_config_path=runtime.paths.mail_config_path,
        mail_secrets_path=runtime.paths.mail_secrets_path,
        on_mail_config_changed=runtime.reload_mail_config,
        permission_gate=runtime.permissions,
        include_write_tools=True,
    )
    def _build_worker_tools(worker_gate: Any, mcp_servers: list[str] | None) -> list[Any]:
        worker_coding = create_coding_tools(
            runtime.cwd,
            private_dir=runtime.paths.home,
            permission_gate=worker_gate,
            undo_stack=runtime.undo_stack,
            blobs=runtime.blobs,
            shell_runner=runtime.shell_runner,
            bash_default_timeout=runtime.timeouts.tool_execution_timeout,
            bash_idle_timeout=runtime.timeouts.tool_idle_timeout,
            browser_run_available=browser_run_available,
        )
        worker_web = create_web_tools(
            permission_gate=worker_gate,
            blobs=runtime.blobs,
            transport=runtime._web_transport,
            dns_resolver=runtime._web_dns_resolver,
            allow_fake_ip=allow_fake_ip_getter,
        )
        worker_browser = (
            create_browser_tools(
                registry=runtime.browser_registry,
                get_config=lambda: runtime.config.browser,
                on_connect=runtime.connect_browser,
                on_disconnect=runtime.disconnect_browser,
                permission_gate=worker_gate,
                include_manage_tool=False,
                include_run_tool=True,
                cwd=runtime.cwd,
                get_status=runtime.probe_browser_status,
                run_default_timeout=runtime.timeouts.tool_execution_timeout,
                run_idle_timeout=runtime.timeouts.tool_idle_timeout,
            )
            if allow_worker_browser_run
            else []
        )
        worker_herdr = (
            create_herdr_tools(
                adapter=runtime.herdr_adapter,
                get_config=lambda: runtime.config.herdr,
                get_status=runtime.probe_herdr_status,
                on_connect=runtime.connect_herdr,
                on_disconnect=runtime.disconnect_herdr,
                permission_gate=worker_gate,
                cwd=runtime.cwd,
                include_manage_tool=False,
                include_exec_tools=True,
            )
            if herdr_exec_enabled
            else []
        )
        builtins = [
            *(t for t in worker_coding if runtime.allow_shell or t.name != "bash"),
            *worker_web,
            *worker_browser,
            *worker_herdr,
            create_share_image_tool(runtime, permission_gate=worker_gate),
            runtime.skills_ext.create_skill_tool(permission_gate=worker_gate),
        ]
        builtin_names = {t.name for t in builtins}
        mcp_ext = getattr(runtime, "mcp_ext", None)
        mcp_tools: list[Any] = []
        if mcp_ext is not None:
            for tool_obj in mcp_ext.tools_for_gate(worker_gate, server_names=mcp_servers):
                if tool_obj.name in builtin_names:
                    continue
                mcp_tools.append(tool_obj)
        return [*builtins, *mcp_tools]

    existing_mgr = getattr(runtime, "_worker_manager", None)
    if existing_mgr is not None:
        existing_mgr.rebind(
            build_worker_tools=_build_worker_tools,
            permission_gate=runtime.permissions,
            on_worker_update=getattr(runtime, "_worker_update_callback", None),
        )
        worker_tools = existing_mgr.create_tools()
    else:
        worker_mgr, worker_tools = create_worker_tools(
            cwd=runtime.cwd,
            get_provider_and_model=lambda: (runtime._provider, runtime._model, runtime._thinking_level),
            next_subagent_index=runtime._next_subagent_index,
            on_subagent_event=runtime._emit_subagent_event,
            build_worker_tools=_build_worker_tools,
            permission_gate=runtime.permissions,
            on_worker_update=getattr(runtime, "_worker_update_callback", None),
        )
        runtime._worker_manager = worker_mgr
    lightweight_subagent_tool = create_lightweight_subagent_tool(
        cwd=runtime.cwd,
        private_dir=runtime.paths.home,
        get_provider_and_model=lambda: (runtime._provider, runtime._model, runtime._thinking_level),
        next_subagent_index=runtime._next_subagent_index,
        on_subagent_event=runtime._emit_subagent_event,
        permission_gate=runtime.permissions,
        timeout_seconds=max(10.0, runtime.timeouts.tool_execution_timeout - 5.0),
    )
    browser_tools = create_browser_tools(
        registry=runtime.browser_registry,
        get_config=lambda: runtime.config.browser,
        on_connect=runtime.connect_browser,
        on_disconnect=runtime.disconnect_browser,
        permission_gate=runtime.permissions,
        include_run_tool=allow_direct_browser_run,
        cwd=runtime.cwd,
        get_status=runtime.probe_browser_status,
        run_default_timeout=runtime.timeouts.tool_execution_timeout,
        run_idle_timeout=runtime.timeouts.tool_idle_timeout,
    )
    herdr_manage_tools = create_herdr_tools(
        adapter=runtime.herdr_adapter,
        get_config=lambda: runtime.config.herdr,
        get_status=runtime.probe_herdr_status,
        on_connect=runtime.connect_herdr,
        on_disconnect=runtime.disconnect_herdr,
        permission_gate=runtime.permissions,
        cwd=runtime.cwd,
        include_manage_tool=True,
        include_exec_tools=False,
    )
    herdr_all_tools = (
        create_herdr_tools(
            adapter=runtime.herdr_adapter,
            get_config=lambda: runtime.config.herdr,
            get_status=runtime.probe_herdr_status,
            on_connect=runtime.connect_herdr,
            on_disconnect=runtime.disconnect_herdr,
            permission_gate=runtime.permissions,
            cwd=runtime.cwd,
            include_manage_tool=True,
            include_exec_tools=True,
        )
        if herdr_exec_enabled
        else herdr_manage_tools
    )
    feeds_tools = create_feeds_tools(
        feeds_config_path=runtime.paths.feeds_config_path,
        feeds_store=runtime.feeds_store,
        permission_gate=runtime.permissions,
        transport=runtime._web_transport,
        dns_resolver=runtime._web_dns_resolver,
        allow_fake_ip=allow_fake_ip_getter,
        trigger_briefing_fn=lambda job: (
            runtime._briefing_trigger_hook(job)
            if getattr(runtime, "_briefing_trigger_hook", None) is not None
            else {
                "status": "unavailable",
                "message": "Background briefing scheduler is only active in Desktop / --serve mode.",
            }
        ),
        on_briefing_deleted=lambda jid: (
            runtime._briefing_delete_hook(jid)
            if getattr(runtime, "_briefing_delete_hook", None) is not None
            else runtime.daemon_store.set_state(f"briefing_run:{jid}", "")
        ),
    )
    weather_tools = create_weather_tools(
        weather_service=runtime.weather_service,
        get_cities=lambda: list(getattr(runtime.config, "weather_cities", [])),
        save_cities=runtime.set_weather_cities,
        permission_gate=runtime.permissions,
    )
    if active_role == "chief_router":
        # Piro-bot Router role: user conversation, memory, email, quick file reads, browser status/connect,
        # feeds & weather management, screenshots, and Worker dispatch. Heavy/multi-step tools (bash/write/edit/glob/
        # grep/web_fetch/browser_run) and ALL MCP tools live on isolated Workers so raw outputs never bloat the main chat.
        router_read = [t for t in coding if t.name == "read"]
        return [
            *router_read,
            *runtime.harness.create_harness_tools(permission_gate=runtime.permissions),
            *mail_tools,
            *browser_tools,
            *herdr_manage_tools,
            *feeds_tools,
            *weather_tools,
            *worker_tools,
            *orchestrator_tools,
            *create_daemon_tools(runtime),
            create_share_image_tool(runtime),
            runtime.skills_ext.create_skill_tool(permission_gate=runtime.permissions),
            create_plan_tool(runtime),
        ]
    return [
        *(t for t in coding if runtime.allow_shell or t.name != "bash"),
        *web_tools,
        *runtime.harness.create_harness_tools(permission_gate=runtime.permissions),
        *mail_tools,
        *browser_tools,
        *herdr_all_tools,
        *feeds_tools,
        *weather_tools,
        *worker_tools,
        lightweight_subagent_tool,
        *orchestrator_tools,
        *create_daemon_tools(runtime),
        create_share_image_tool(runtime),
        runtime.skills_ext.create_skill_tool(permission_gate=runtime.permissions),
        create_plan_tool(runtime),
    ]
