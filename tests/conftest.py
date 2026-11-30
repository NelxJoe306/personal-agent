from __future__ import annotations

import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from pi_python import ScriptedProvider

from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime


@pytest.fixture
def init_git_repo() -> Callable[[Path], Path]:
    """Return a helper that initializes a clean single-commit git repo on `main`."""

    def _init(repo: Path) -> Path:
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        return repo

    return _init


@pytest.fixture
def agent_paths(tmp_path: Path) -> AgentPaths:
    """Isolated AgentPaths rooted inside pytest's tmp_path."""
    return AgentPaths(home=tmp_path / "pa-home")


@pytest_asyncio.fixture
async def make_runtime(tmp_path: Path, agent_paths: AgentPaths) -> AsyncIterator[Callable[..., AgentRuntime]]:
    """Factory creating isolated AgentRuntime instances with automatic aclose() teardown."""
    created: list[AgentRuntime] = []

    def _factory(
        *,
        cwd: Path | None = None,
        paths: AgentPaths | None = None,
        provider: Any | None = None,
        model: str = "mock",
        auto_start_orchestrator: bool = False,
        **kwargs: Any,
    ) -> AgentRuntime:
        rt = AgentRuntime(
            cwd=cwd or tmp_path,
            paths=paths or agent_paths,
            provider=provider if provider is not None else ScriptedProvider([]),
            model=model,
            auto_start_orchestrator=auto_start_orchestrator,
            **kwargs,
        )
        created.append(rt)
        return rt

    try:
        yield _factory
    finally:
        errors: list[Exception] = []
        for rt in reversed(created):
            try:
                await rt.aclose()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]
