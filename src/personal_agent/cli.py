from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from pi_python import AssistantMessage, Event, TextContent

from .daemon import (
    DaemonAlreadyRunningError,
    DaemonStore,
    PersistentRouterSessionHandler,
    PersonalAgentDaemon,
    load_daemon_config,
    make_orchestrator_terminal_hook,
    probe_daemon_lock,
)
from .extensions.skills import SkillCommandError
from .mail import (
    MailEventIngestor,
    MailStore,
    build_mail_adapters_from_config,
    load_mail_config,
)
from .orchestrator import IndependentVerifier, OrchestratorStore, OrchestratorWorker, SubprocessCodingExecutor
from .orchestrator.executor import EVENT_LINE_PREFIX
from .config import load_config
from .paths import AgentPaths
from .permissions import PermissionMode, redact_audit_text, validate_permission_mode
from .runtime import AgentRuntime, ToolRole
from .sandbox import (
    DEFAULT_DOCKER_IMAGE,
    DockerSandboxConfig,
    DockerSandboxRunner,
    SandboxMode,
    validate_docker_workspace_mount,
    validate_sandbox_mode,
)
from .server import ServerConfig, generate_server_token, run_server, validate_loopback_host
from .storage.blobs import LocalBlobStore

_VALID_ROLES: frozenset[str] = frozenset({"interactive", "chief_router", "coding_worker", "verifier", "router"})


def _validate_role(raw: str | None) -> ToolRole | None:
    if raw is None or not raw.strip():
        return None
    norm = raw.strip().lower()
    if norm not in _VALID_ROLES:
        raise ValueError(
            f"Unsupported tool role '{raw}'; expected one of: interactive, chief_router, coding_worker, verifier, router."
        )
    return norm  # type: ignore[return-value]

app = typer.Typer(
    name="personal-agent",
    help="Standalone Personal Agent Harness with a lightweight Textual TUI built on pi-python-core.",
    add_completion=False,
)


def _emit_print_event(event: Event) -> None:
    payload: dict[str, Any] | None = None
    if event.type == "message_update":
        delta_type = event.data.get("delta_type")
        delta = event.data.get("delta", "")
        if delta_type == "thinking_delta" and delta:
            payload = {"type": "thinking_delta", "delta": str(delta)}
    elif event.type == "tool_execution_start":
        name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
        args = event.data.get("arguments") if "arguments" in event.data else event.data.get("args")
        short = ""
        if isinstance(args, dict):
            for k in ("path", "command", "pattern", "query", "url"):
                v = args.get(k)
                if isinstance(v, str) and v.strip():
                    short = redact_audit_text(" ".join(v.split()))[:60]
                    break
        payload = {"type": "tool_start", "tool_name": name, "short_arg": short}
    elif event.type == "tool_execution_end":
        name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
        result = event.data.get("result") or {}
        is_err = bool(event.data.get("is_error") or (isinstance(result, dict) and result.get("is_error")))
        payload = {"type": "tool_end", "tool_name": name, "is_error": is_err}
    if payload is not None:
        try:
            sys.stderr.write(f"{EVENT_LINE_PREFIX}{json.dumps(payload, ensure_ascii=False)}\n")
            sys.stderr.flush()
        except OSError:
            pass


async def _run_print(
    prompt_text: str,
    cwd: Path,
    session_id: str | None,
    *,
    allow_shell: bool = False,
    permission_mode: PermissionMode = "default",
    sandbox_mode: SandboxMode = "host",
    docker_image: str | None = None,
    tool_role: ToolRole | None = None,
    emit_events: bool = False,
) -> int:
    try:
        runtime = AgentRuntime(
            cwd=cwd,
            paths=AgentPaths(),
            session_id=session_id,
            require_existing_session=session_id is not None,
            allow_shell=allow_shell,
            permission_mode=permission_mode,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        return 1
    if emit_events:
        runtime.subscribe(_emit_print_event)
    try:
        result = await runtime.prompt(prompt_text)
        for msg in reversed(result.messages):
            if isinstance(msg, AssistantMessage):
                text = "".join(b.text for b in msg.content if isinstance(b, TextContent)).strip()
                if text:
                    typer.echo(text)
                break
        if result.status != "completed":
            typer.echo(f"status={result.status}: {result.errors}", err=True)
            return 1
        return 0
    except SkillCommandError as exc:
        typer.echo(f"错误：{exc}", err=True)
        return 1
    finally:
        await runtime.aclose()


def _resolve_interactive_mode(paths: AgentPaths, explicit_mode: PermissionMode | None) -> PermissionMode:
    if explicit_mode is not None:
        return explicit_mode
    persisted_mode = load_config(paths).permission_mode
    if persisted_mode:
        return validate_permission_mode(persisted_mode)
    return "default"


def _cmd_daemon_status(paths: AgentPaths) -> None:
    running, pid = probe_daemon_lock(paths.daemon_lock_path)
    counts = DaemonStore(paths.daemon_db_path).summary_counts()
    mail_counts = MailStore(paths.mail_db_path, blobs=LocalBlobStore(paths.blobs_dir)).summary_counts()
    status_obj = {"running": running, "pid": pid, **counts, "mail": mail_counts}
    typer.echo(json.dumps(status_obj, ensure_ascii=False, indent=2))
    raise typer.Exit(code=0)


def _cmd_daemon(
    workspace: Path,
    paths: AgentPaths,
    *,
    sandbox_mode: SandboxMode,
    docker_image: str | None,
) -> None:
    daemon_cfg = load_daemon_config(paths.daemon_config_path)
    daemon_store = DaemonStore(paths.daemon_db_path)
    orch_store = OrchestratorStore(paths.orchestrator_db_path)
    mail_cfg = load_mail_config(paths.mail_config_path)
    mail_store = MailStore(paths.mail_db_path, blobs=LocalBlobStore(paths.blobs_dir))
    mail_adapters = build_mail_adapters_from_config(mail_cfg, secrets_path=paths.mail_secrets_path)
    mail_ingestors = [
        MailEventIngestor(adapter, mail_store)
        for adapter in mail_adapters.values()
        if adapter.account.adapter == "imap_smtp"
    ]
    verifier_runner = None
    if sandbox_mode == "docker":
        validate_docker_workspace_mount(workspace, private_dir=paths.home)
        verifier_runner = DockerSandboxRunner(
            DockerSandboxConfig(
                image=docker_image or DEFAULT_DOCKER_IMAGE,
                read_only_workspace=True,
            ),
            private_dir=paths.home,
        )
    orch_worker = OrchestratorWorker(
        worker_id="daemon-orchestrator",
        store=orch_store,
        executor=SubprocessCodingExecutor(
            agent_home=paths.home,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
        ),
        verifier=IndependentVerifier(shell_runner=verifier_runner),
        on_task_terminal=make_orchestrator_terminal_hook(daemon_store),
    )
    router_handler = PersistentRouterSessionHandler(
        daemon_store=daemon_store,
        session_title=daemon_cfg.router_session_title,
        runtime_factory=lambda sid: AgentRuntime(
            cwd=workspace,
            paths=paths,
            session_id=sid,
            allow_shell=False,
            permission_mode="default",
            tool_role="router",
            auto_start_orchestrator=False,
        ),
    )
    runner = PersonalAgentDaemon(
        paths=paths,
        config=daemon_cfg,
        store=daemon_store,
        router_handler=router_handler,
        ingestors=mail_ingestors,
        orchestrator_worker=orch_worker,
    )
    try:
        typer.echo(f"Personal Agent Daemon starting (home={paths.home}, workspace={workspace})...")
        asyncio.run(runner.run_until_signal())
    except DaemonAlreadyRunningError as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=1)
    raise typer.Exit(code=0)


def _cmd_serve(
    workspace: Path,
    paths: AgentPaths,
    *,
    resume: str | None,
    explicit_mode: PermissionMode | None,
    sandbox_mode: SandboxMode,
    docker_image: str | None,
    tool_role: ToolRole | None,
    host: str,
    port: int,
    token: str | None,
) -> None:
    try:
        bind_host = validate_loopback_host(host)
        srv_mode = _resolve_interactive_mode(paths, explicit_mode)
        # Desktop/HTTP server defaults to chief_router (Piro-bot Router + isolated Workers) unless overridden via --role.
        effective_serve_role: ToolRole = tool_role or "chief_router"
        srv_runtime = AgentRuntime(
            cwd=workspace,
            paths=paths,
            session_id=resume,
            require_existing_session=resume is not None,
            allow_shell=True,
            permission_mode=srv_mode,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=effective_serve_role,
            auto_start_orchestrator=True,
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=1)
    try:
        run_server(
            srv_runtime,
            config=ServerConfig(
                host=bind_host,
                port=port,
                token=(token or "").strip() or generate_server_token(),
                embedded_daemon=True,
            ),
            emit_handshake=True,
        )
    except Exception:
        try:
            asyncio.run(srv_runtime.aclose())
        except Exception:
            pass
        raise
    raise typer.Exit(code=0)


def _cmd_print(
    prompt: str,
    workspace: Path,
    *,
    resume: str | None,
    allow_shell: bool,
    explicit_mode: PermissionMode | None,
    sandbox_mode: SandboxMode,
    docker_image: str | None,
    tool_role: ToolRole | None,
    emit_events: bool,
) -> None:
    if sandbox_mode == "docker" and not allow_shell:
        typer.echo("错误：--print 模式下使用 --sandbox docker 时必须同时传入 --allow-shell。", err=True)
        raise typer.Exit(code=2)
    resolved_prompt = sys.stdin.read() if prompt == "-" else prompt
    if not resolved_prompt.strip():
        typer.echo("错误：输入提示词为空。", err=True)
        raise typer.Exit(code=2)
    code = asyncio.run(
        _run_print(
            resolved_prompt,
            workspace,
            resume,
            allow_shell=allow_shell,
            permission_mode=explicit_mode or "default",
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
            emit_events=emit_events,
        )
    )
    raise typer.Exit(code=code)


def _cmd_tui(
    workspace: Path,
    paths: AgentPaths,
    *,
    resume: str | None,
    explicit_mode: PermissionMode | None,
    sandbox_mode: SandboxMode,
    docker_image: str | None,
    tool_role: ToolRole | None,
) -> None:
    try:
        tui_mode = _resolve_interactive_mode(paths, explicit_mode)
        runtime = AgentRuntime(
            cwd=workspace,
            paths=paths,
            session_id=resume,
            require_existing_session=resume is not None,
            allow_shell=True,
            permission_mode=tui_mode,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
            auto_start_orchestrator=True,
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=1)
    # Lazy-import Textual TUI so desktop `--serve` startups and frozen builds avoid loading it.
    from .tui import PersonalAgentApp

    PersonalAgentApp(runtime).run()


@app.command()
def main(
    prompt: Annotated[
        str | None,
        typer.Option("--print", "-p", help="Run a single non-interactive prompt and exit (shell disabled unless --allow-shell)."),
    ] = None,
    cwd: Annotated[
        Path | None,
        typer.Option("--cwd", help="Workspace root directory (defaults to current directory)."),
    ] = None,
    resume: Annotated[
        str | None,
        typer.Option("--resume", "-r", help="Resume a persisted SQLite session by ID."),
    ] = None,
    allow_shell: Annotated[
        bool,
        typer.Option("--allow-shell", help="Allow model-requested shell commands in headless --print mode (interactive TUI/--serve mount shell behind PermissionGate)."),
    ] = False,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Permission mode: 'default' (initial default), 'strict', 'plan', or 'turbo'."),
    ] = None,
    sandbox: Annotated[
        str,
        typer.Option("--sandbox", help="Shell execution sandbox: 'host' (default) or 'docker' (networkless container)."),
    ] = "host",
    docker_image: Annotated[
        str | None,
        typer.Option("--docker-image", help="Docker image used when --sandbox docker is enabled."),
    ] = None,
    role: Annotated[
        str | None,
        typer.Option(
            "--role",
            help="Optional tool role override: 'interactive', 'chief_router', 'coding_worker', 'verifier', or 'router'.",
        ),
    ] = None,
    emit_events: Annotated[
        bool,
        typer.Option("--emit-events", help="Emit structured thinking/tool progress events on stderr (used by subagents)."),
    ] = False,
    daemon: Annotated[
        bool,
        typer.Option("--daemon", help="Run the headless resident EventRouter + Cron + Orchestrator daemon."),
    ] = False,
    daemon_status: Annotated[
        bool,
        typer.Option("--daemon-status", help="Print resident daemon lock, queue, inbox, and approval status and exit."),
    ] = False,
    serve: Annotated[
        bool,
        typer.Option("--serve", help="Run the local loopback HTTP + SSE API server for the Desktop client (mounts shell behind PermissionGate)."),
    ] = False,
    host: Annotated[
        str,
        typer.Option("--host", help="Bind host for --serve (loopback only: 127.0.0.1 / localhost / ::1)."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="TCP port for --serve (default 8765)."),
    ] = 8765,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Optional Bearer token for --serve (generates random 32-byte token if omitted)."),
    ] = None,
) -> None:
    try:
        sandbox_mode = validate_sandbox_mode(sandbox)
        tool_role = _validate_role(role)
        explicit_mode = validate_permission_mode(mode) if mode is not None and mode.strip() else None
    except ValueError as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=2)
    workspace = (cwd or Path.cwd()).resolve()
    paths = AgentPaths()
    if daemon_status:
        _cmd_daemon_status(paths)
    if daemon:
        _cmd_daemon(workspace, paths, sandbox_mode=sandbox_mode, docker_image=docker_image)
    if serve:
        _cmd_serve(
            workspace,
            paths,
            resume=resume,
            explicit_mode=explicit_mode,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
            host=host,
            port=port,
            token=token,
        )
    if prompt is not None:
        _cmd_print(
            prompt,
            workspace,
            resume=resume,
            allow_shell=allow_shell,
            explicit_mode=explicit_mode,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
            emit_events=emit_events,
        )
    _cmd_tui(
        workspace,
        paths,
        resume=resume,
        explicit_mode=explicit_mode,
        sandbox_mode=sandbox_mode,
        docker_image=docker_image,
        tool_role=tool_role,
    )


if __name__ == "__main__":
    app()
