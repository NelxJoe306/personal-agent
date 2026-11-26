from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from pi_python import AssistantMessage, Event, TextContent

from .extensions.skills import SkillCommandError
from .orchestrator.executor import EVENT_LINE_PREFIX
from .paths import AgentPaths
from .permissions import redact_audit_text
from .runtime import AgentRuntime, ToolRole
from .sandbox import SandboxMode, validate_sandbox_mode
from .tui import PersonalAgentApp

_VALID_ROLES: frozenset[str] = frozenset({"interactive", "coding_worker", "verifier"})


def _validate_role(raw: str | None) -> ToolRole | None:
    if raw is None or not raw.strip():
        return None
    norm = raw.strip().lower()
    if norm not in _VALID_ROLES:
        raise ValueError(f"Unsupported tool role '{raw}'; expected one of: interactive, coding_worker, verifier.")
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


@app.command()
def main(
    prompt: Annotated[
        str | None,
        typer.Option("--print", "-p", help="Run a single non-interactive prompt and exit."),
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
        typer.Option("--allow-shell", help="Allow model-requested shell commands with your local user permissions."),
    ] = False,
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
        typer.Option("--role", help="Optional tool role override: 'interactive', 'coding_worker', or 'verifier'."),
    ] = None,
    emit_events: Annotated[
        bool,
        typer.Option("--emit-events", help="Emit structured thinking/tool progress events on stderr (used by subagents)."),
    ] = False,
) -> None:
    try:
        sandbox_mode = validate_sandbox_mode(sandbox)
        tool_role = _validate_role(role)
    except ValueError as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=2)
    workspace = (cwd or Path.cwd()).resolve()
    if prompt is not None:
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
                sandbox_mode=sandbox_mode,
                docker_image=docker_image,
                tool_role=tool_role,
                emit_events=emit_events,
            )
        )
        raise typer.Exit(code=code)
    try:
        # Interactive TUI registers bash by default and gates every non-readonly command via [Y]/[A]/[N] approval
        runtime = AgentRuntime(
            cwd=workspace,
            paths=AgentPaths(),
            session_id=resume,
            require_existing_session=resume is not None,
            allow_shell=True,
            sandbox_mode=sandbox_mode,
            docker_image=docker_image,
            tool_role=tool_role,
            auto_start_orchestrator=True,
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=1)
    PersonalAgentApp(runtime).run()


if __name__ == "__main__":
    app()
