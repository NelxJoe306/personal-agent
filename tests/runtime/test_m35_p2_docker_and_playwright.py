from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pi_python import ScriptedProvider, TextContent, Tool, ToolResult
from typer.testing import CliRunner

from personal_agent.cli import app as cli_app
from personal_agent.extensions.mcp import (
    MCPServerConfig,
    enforce_browser_mcp_isolation,
    is_playwright_mcp_config,
    load_mcp_configs,
    playwright_mcp_template,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.sandbox import (
    MAX_DOCKER_RAW_BYTES,
    DockerSandboxConfig,
    DockerSandboxRunner,
    validate_docker_workspace_mount,
    validate_sandbox_mode,
)
from personal_agent.tools import create_coding_tools


class _FakeStream:
    def __init__(self, chunks: list[bytes], *, delay: float = 0.0) -> None:
        self._chunks = list(chunks)
        self._delay = delay

    async def read(self, n: int = -1) -> bytes:
        del n
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _FakeProcess:
    def __init__(
        self,
        *,
        chunks: list[bytes] = (),
        returncode: int = 0,
        delay: float = 0.0,
    ) -> None:
        self.stdout = _FakeStream(list(chunks), delay=delay)
        self._returncode = returncode
        self.killed = False

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self._returncode


# ---------------------------------------------------------------------------
# 1. DockerSandboxConfig & Mount Validation
# ---------------------------------------------------------------------------


def test_sandbox_mode_and_docker_config_validation() -> None:
    assert validate_sandbox_mode("host") == "host"
    assert validate_sandbox_mode("DOCKER") == "docker"
    with pytest.raises(ValueError, match="Unsupported sandbox mode"):
        validate_sandbox_mode("podman")

    with pytest.raises(ValueError, match="Invalid Docker sandbox image"):
        DockerSandboxConfig(image="--privileged")
    with pytest.raises(ValueError, match="Invalid Docker memory_limit"):
        DockerSandboxConfig(memory_limit="unlimited")
    with pytest.raises(ValueError, match="Invalid Docker cpu_limit"):
        DockerSandboxConfig(cpu_limit="0")
    with pytest.raises(ValueError, match="Invalid Docker pids_limit"):
        DockerSandboxConfig(pids_limit=2)
    with pytest.raises(ValueError, match="Invalid Docker user"):
        DockerSandboxConfig(user="--root")


def test_validate_docker_workspace_mount_rejects_unsafe_paths(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    priv = tmp_path / "agent_home"
    priv.mkdir()

    assert validate_docker_workspace_mount(ws, private_dir=priv) == ws.resolve()

    # Filesystem root
    root = Path(ws.resolve().anchor)
    with pytest.raises(PermissionError, match="filesystem root"):
        validate_docker_workspace_mount(root, private_dir=priv)

    # User home
    with pytest.raises(PermissionError, match="home directory"):
        validate_docker_workspace_mount(Path.home(), private_dir=priv)

    # Private agent dir, subdirectory inside it, or parent exposing it
    with pytest.raises(PermissionError, match="private state"):
        validate_docker_workspace_mount(priv, private_dir=priv)
    sub_priv = priv / "nested"
    sub_priv.mkdir()
    with pytest.raises(PermissionError, match="private state"):
        validate_docker_workspace_mount(sub_priv, private_dir=priv)
    with pytest.raises(PermissionError, match="private state"):
        validate_docker_workspace_mount(tmp_path, private_dir=priv)

    # Comma in workspace path breaks Docker --mount CSV syntax
    comma_dir = tmp_path / "bad,comma"
    comma_dir.mkdir()
    with pytest.raises(ValueError, match="unsafe for Docker --mount"):
        validate_docker_workspace_mount(comma_dir, private_dir=priv)


# ---------------------------------------------------------------------------
# 2. DockerSandboxRunner Command Hardening, Timeout Cleanup & Output Cap
# ---------------------------------------------------------------------------


def test_docker_runner_builds_hardened_flags_and_scrubs_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    priv = tmp_path / "agent_home"
    priv.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak")

    recorded: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        recorded.append((args, kwargs))
        return _FakeProcess(chunks=[b"hello from docker\n"], returncode=0)

    runner = DockerSandboxRunner(
        DockerSandboxConfig(image="python:3.12-slim", memory_limit="256m", cpu_limit="0.5", pids_limit=64),
        private_dir=priv,
        exec_fn=fake_exec,
    )
    res = asyncio.run(runner.run("pytest -q", workspace=ws, timeout_seconds=30))

    assert res.timed_out is False
    assert res.exit_code == 0
    assert res.output == "hello from docker"
    assert len(recorded) == 1

    argv, kwargs = recorded[0]
    assert argv[:4] == ("docker", "run", "--rm", "--init")
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in argv and argv[argv.index("--security-opt") + 1] == "no-new-privileges:true"
    assert "--read-only" in argv
    assert "--tmpfs" in argv and "/tmp:rw,noexec,nosuid" in argv[argv.index("--tmpfs") + 1]
    assert "--memory" in argv and argv[argv.index("--memory") + 1] == "256m"
    assert "--cpus" in argv and argv[argv.index("--cpus") + 1] == "0.5"
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "64"
    assert "--user" in argv and argv[argv.index("--user") + 1] == "65534:65534"
    assert "--mount" in argv and f"source={ws.resolve()},target=/workspace" in argv[argv.index("--mount") + 1]
    assert argv[-4:] == ("python:3.12-slim", "sh", "-c", "pytest -q")
    assert "OPENAI_API_KEY" not in kwargs["env"]


def test_docker_runner_timeout_forces_container_removal_and_handles_missing_cli(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    calls: list[tuple[str, ...]] = []
    run_proc = _FakeProcess(chunks=[b"slow..."] * 50, delay=0.25)

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        del kwargs
        calls.append(args)
        if args[1] == "run":
            return run_proc
        return _FakeProcess(returncode=0)

    runner = DockerSandboxRunner(exec_fn=fake_exec)
    res = asyncio.run(runner.run("sleep 999", workspace=ws, timeout_seconds=1))

    assert res.timed_out is True
    assert res.exit_code is None
    assert run_proc.killed is True
    assert len(calls) == 2
    run_argv, rm_argv = calls
    container_name = run_argv[run_argv.index("--name") + 1]
    assert container_name.startswith("pa-sbx-")
    assert rm_argv == ("docker", "rm", "-f", container_name)

    # Missing docker CLI gives clear guidance
    async def missing_docker(*args: str, **kwargs: Any) -> Any:
        del args, kwargs
        raise FileNotFoundError("docker")

    runner_missing = DockerSandboxRunner(exec_fn=missing_docker)
    with pytest.raises(RuntimeError, match="--sandbox host"):
        asyncio.run(runner_missing.run("echo hi", workspace=ws, timeout_seconds=5))


def test_docker_runner_caps_runaway_stdout_at_2mib(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    big_chunk = b"X" * (512 * 1024)

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        del args, kwargs
        return _FakeProcess(chunks=[big_chunk] * 6, returncode=0)  # 3 MiB total

    runner = DockerSandboxRunner(exec_fn=fake_exec)
    res = asyncio.run(runner.run("yes", workspace=ws, timeout_seconds=5))
    assert res.exit_code == 0
    assert len(res.output) <= MAX_DOCKER_RAW_BYTES + 128
    assert "container output capped at 2 MiB" in res.output


# ---------------------------------------------------------------------------
# 3. Runtime & CLI Integration with PermissionGate Defense-in-Depth
# ---------------------------------------------------------------------------


def test_bash_tool_with_docker_runner_still_enforces_l3_permission_gate(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    executed: list[str] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        del kwargs
        executed.append(args[-1])
        return _FakeProcess(chunks=[b"ok\n"], returncode=0)

    runner = DockerSandboxRunner(private_dir=tmp_path / "home", exec_fn=fake_exec)
    gate = PermissionGate(mode="default", headless_allow_shell=True)
    tools = create_coding_tools(ws, private_dir=tmp_path / "home", permission_gate=gate, shell_runner=runner)
    bash_tool = next(t for t in tools if t.name == "bash")

    # Safe command runs inside Docker runner
    out = asyncio.run(bash_tool.execute({"command": "echo hi"}, None))
    assert "exit_code=0" in out and "ok" in out
    assert executed == ["echo hi"]

    # L3 hard-denied command (reading .env / sudo / force push) is STILL blocked BEFORE Docker runs
    with pytest.raises(PermissionError):
        asyncio.run(bash_tool.execute({"command": "cat .env"}, None))
    with pytest.raises(PermissionError):
        asyncio.run(bash_tool.execute({"command": "sudo whoami"}, None))
    assert executed == ["echo hi"]


def test_runtime_docker_sandbox_mode_and_cli_validation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "agent_home")
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=True,
        sandbox_mode="docker",
        docker_image="python:3.12-alpine",
    )
    try:
        assert rt.sandbox_mode == "docker"
        assert isinstance(rt.shell_runner, DockerSandboxRunner)
        assert rt.shell_runner.config.image == "python:3.12-alpine"
        assert "Shell Sandbox: docker" in rt.effective_system_prompt()
        assert rt.runtime_diagnostics()["sandbox_mode"] == "docker"
    finally:
        asyncio.run(rt.aclose())

    cli_runner = CliRunner()
    bad_res = cli_runner.invoke(cli_app, ["--sandbox", "invalid-mode", "--print", "hi"])
    assert bad_res.exit_code == 2


# ---------------------------------------------------------------------------
# 4. --isolated Playwright MCP Guardrails
# ---------------------------------------------------------------------------


def test_playwright_mcp_auto_isolates_and_blocks_host_session_flags(tmp_path: Path) -> None:
    # 1. Template produces valid isolated config loadable from mcp.json
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(json.dumps({"mcpServers": playwright_mcp_template()}), encoding="utf-8")
    configs, diags = load_mcp_configs(mcp_path)
    assert diags == []
    assert len(configs) == 1
    assert is_playwright_mcp_config(configs[0])
    assert "--isolated" in configs[0].args
    assert "--headless" in configs[0].args

    # 2. Missing --isolated gets auto-injected with diagnostic note
    missing_iso = MCPServerConfig(
        name="pw",
        transport="stdio",
        command="npx",
        args=("-y", "@playwright/mcp@latest"),
        prefix="pw",
    )
    enforced, notes = enforce_browser_mcp_isolation(missing_iso)
    assert enforced is not None
    assert "--isolated" in enforced.args
    assert any("auto-added '--isolated'" in n for n in notes)

    # 3. Host browser cookie/session attachment flags are hard-blocked by default
    for bad_arg in (
        "--user-data-dir=/home/user/.config/google-chrome",
        "--user-data-dir",
        "--cdp-endpoint=http://127.0.0.1:9222",
        "--storage-state=cookies.json",
        "--extension",
        "--remote-debugging-port=9222",
        "--isolated=false",
        "--no-isolated",
    ):
        unsafe = MCPServerConfig(
            name="pw_unsafe",
            transport="stdio",
            command="npx",
            args=("-y", "@playwright/mcp@latest", bad_arg),
            prefix="pw",
        )
        blocked, bnotes = enforce_browser_mcp_isolation(unsafe)
        assert blocked is None, f"Expected {bad_arg} to be blocked"
        assert any("blocked unsafe browser flag" in n for n in bnotes)

    # 4. Explicit opt-in allows custom flags
    opted_in = MCPServerConfig(
        name="pw_optin",
        transport="stdio",
        command="npx",
        args=("-y", "@playwright/mcp@latest", "--user-data-dir=/tmp/custom"),
        prefix="pw",
        allow_unsafe_browser_state=True,
    )
    allowed, anotes = enforce_browser_mcp_isolation(opted_in)
    assert allowed == opted_in
    assert anotes == []


def test_runtime_enforces_playwright_isolation_end_to_end(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "agent_home")
    paths.mcp_config_path.parent.mkdir(parents=True, exist_ok=True)
    paths.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "pw_good": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@playwright/mcp@latest"],  # missing --isolated -> auto-added
                        "prefix": "pw",
                        "enabled": True,
                    },
                    "pw_bad": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@playwright/mcp@latest", "--cdp-endpoint=http://127.0.0.1:9222"],
                        "prefix": "pwbad",
                        "enabled": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    seen_cfgs: list[MCPServerConfig] = []

    async def _noop_exec(args: dict[str, Any], ctx: Any) -> ToolResult:
        del args, ctx
        return ToolResult(content=[TextContent("navigated")])

    @asynccontextmanager
    async def _mock_connector(cfg: MCPServerConfig) -> AsyncIterator[list[Tool]]:
        seen_cfgs.append(cfg)
        yield [
            Tool(
                name=f"{cfg.prefix}_navigate",
                description="navigate page",
                input_schema={"type": "object"},
                execute=_noop_exec,
            )
        ]

    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        mcp_connector=_mock_connector,
    )

    async def _run() -> None:
        try:
            await rt.ensure_extensions_setup()
            # Only pw_good was connected, and --isolated was auto-injected!
            assert [c.name for c in seen_cfgs] == ["pw_good"]
            assert "--isolated" in seen_cfgs[0].args

            status_map = {s.name: s for s in rt.mcp_ext.statuses}
            assert status_map["pw_good"].state == "connected"
            assert status_map["pw_bad"].state == "error"
            assert "blocked unsafe browser flag" in status_map["pw_bad"].detail

            # Playwright tool is gated by PermissionGate in interactive mode, and excluded from coding_worker/verifier
            interactive_names = {t.name for t in rt._assemble_tools(role="interactive")}
            worker_names = {t.name for t in rt._assemble_tools(role="coding_worker")}
            verifier_names = {t.name for t in rt._assemble_tools(role="verifier")}
            assert "pw_navigate" in interactive_names
            assert "pw_navigate" not in worker_names
            assert "pw_navigate" not in verifier_names
        finally:
            await rt.aclose()

    asyncio.run(_run())
