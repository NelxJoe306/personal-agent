from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer
from pi_python import AssistantMessage, TextContent

from .extensions.skills import SkillCommandError
from .paths import AgentPaths
from .runtime import AgentRuntime
from .sandbox import SandboxMode, validate_sandbox_mode
from .tui import PersonalAgentApp

app = typer.Typer(
    name="personal-agent",
    help="Standalone Personal Agent Harness with a lightweight Textual TUI built on pi-python-core.",
    add_completion=False,
)


async def _run_print(
    prompt_text: str,
    cwd: Path,
    session_id: str | None,
    *,
    allow_shell: bool = False,
    sandbox_mode: SandboxMode = "host",
    docker_image: str | None = None,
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
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        return 1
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
) -> None:
    try:
        sandbox_mode = validate_sandbox_mode(sandbox)
    except ValueError as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=2)
    workspace = (cwd or Path.cwd()).resolve()
    if prompt is not None:
        if sandbox_mode == "docker" and not allow_shell:
            typer.echo("错误：--print 模式下使用 --sandbox docker 时必须同时传入 --allow-shell。", err=True)
            raise typer.Exit(code=2)
        code = asyncio.run(
            _run_print(
                prompt,
                workspace,
                resume,
                allow_shell=allow_shell,
                sandbox_mode=sandbox_mode,
                docker_image=docker_image,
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
        )
    except (KeyError, ValueError, PermissionError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise typer.Exit(code=1)
    PersonalAgentApp(runtime).run()


if __name__ == "__main__":
    app()
