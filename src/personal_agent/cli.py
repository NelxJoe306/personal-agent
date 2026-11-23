from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer
from pi_python import AssistantMessage, TextContent

from .paths import AgentPaths
from .runtime import AgentRuntime
from .tui import PersonalAgentApp

app = typer.Typer(
    name="personal-agent",
    help="Standalone Personal Agent Harness with a lightweight Textual TUI built on pi-python-core.",
    add_completion=False,
)


async def _run_print(prompt_text: str, cwd: Path, session_id: str | None) -> int:
    runtime = AgentRuntime(cwd=cwd, paths=AgentPaths(), session_id=session_id)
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
) -> None:
    workspace = (cwd or Path.cwd()).resolve()
    if prompt is not None:
        code = asyncio.run(_run_print(prompt, workspace, resume))
        raise typer.Exit(code=code)
    runtime = AgentRuntime(cwd=workspace, paths=AgentPaths(), session_id=resume)
    PersonalAgentApp(runtime).run()


if __name__ == "__main__":
    app()
