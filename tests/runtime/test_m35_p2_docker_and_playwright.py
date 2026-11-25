from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pi_python import ScriptedProvider, TextContent, Tool, ToolResult
from typer.testing import CliRunner

from personal_agent.cli import app as cli_app
from personal_agent.extensions.mcp import (
    DEFAULT_PLAYWRIGHT_MCP_PACKAGE,
    MCPServerConfig,
    build_stdio_mcp_env,
    enforce_browser_mcp_isolation,
    is_playwright_mcp_config,
    load_mcp_configs,
    playwright_mcp_template,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.sandbox import (
    DEFAULT_DOCKER_IMAGE,
    MAX_DOCKER_RAW_BYTES,
    DockerSandboxConfig,
    DockerSandboxRunner,
    _is_sensitive_system_path,
    default_docker_user,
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
# 1. DockerSandboxConfig, Pinned Image, Linux UID & Mount Validation
# ---------------------------------------------------------------------------


def test_sandbox_mode_and_docker_config_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate_sandbox_mode("host") == "host"
    assert validate_sandbox_mode("DOCKER") == "docker"
    with pytest.raises(ValueError, match="Unsupported sandbox mode"):
        validate_sandbox_mode("podman")

    # Default image is pinned to a specific patch release, not floating '3.12-slim'
    assert DEFAULT_DOCKER_IMAGE == "python:3.12.10-slim"
    cfg_default = DockerSandboxConfig()
    assert cfg_default.pull_policy == "never"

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
    with pytest.raises(ValueError, match="refuses root"):
        DockerSandboxConfig(user="0:0")
    with pytest.raises(ValueError, match="refuses root"):
        DockerSandboxConfig(user="root")

    # Simulate native Linux non-root host UID/GID -> maps to host UID:GID instead of unwritable 65534
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)
    assert default_docker_user() == "1000:1000"
    assert DockerSandboxConfig().effective_user == "1000:1000"

    # Simulate host root (uid=0) -> falls back to non-root 65534:65534
    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 0, raising=False)
    assert default_docker_user() == "65534:65534"


def test_validate_docker_workspace_mount_rejects_home_ancestors_and_system_dirs(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    priv = tmp_path / "agent_home"
    priv.mkdir()

    assert validate_docker_workspace_mount(ws, private_dir=priv) == ws.resolve()

    # Filesystem root
    root = Path(ws.resolve().anchor)
    with pytest.raises(PermissionError, match="filesystem root"):
        validate_docker_workspace_mount(root, private_dir=priv)

    # User home AND its ancestor directory (e.g. /home or C:\Users)
    fake_users_parent = tmp_path / "Users"
    fake_home = fake_users_parent / "alice"
    fake_home.mkdir(parents=True)
    with pytest.raises(PermissionError, match="home or ancestor"):
        validate_docker_workspace_mount(fake_home, private_dir=priv, home_dir=fake_home)
    with pytest.raises(PermissionError, match="home or ancestor"):
        validate_docker_workspace_mount(fake_users_parent, private_dir=priv, home_dir=fake_home)

    # OS system directory detection (POSIX & Windows)
    assert _is_sensitive_system_path(Path("/etc"))
    assert _is_sensitive_system_path(Path("/etc/ssh"))
    assert _is_sensitive_system_path(Path("/usr/bin"))
    assert _is_sensitive_system_path(Path("/var/run"))
    assert _is_sensitive_system_path(Path("C:/Windows"))
    assert _is_sensitive_system_path(Path("C:/Windows/System32"))
    assert _is_sensitive_system_path(Path("C:/Program Files"))
    assert not _is_sensitive_system_path(ws.resolve())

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
# 2. DockerSandboxRunner Hardening, Control-Plane RO Shadowing & Lifecycle
# ---------------------------------------------------------------------------


def test_docker_runner_builds_hardened_flags_shadows_control_plane_and_scrubs_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (ws / ".vscode").mkdir()
    (ws / ".vscode" / "tasks.json").write_text("{}", encoding="utf-8")
    (ws / ".personal-agent").mkdir()
    priv = tmp_path / "agent_home"
    priv.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak")

    recorded: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        recorded.append((args, kwargs))
        return _FakeProcess(chunks=[b"hello from docker\n"], returncode=0)

    runner = DockerSandboxRunner(
        DockerSandboxConfig(
            image="python:3.12.10-slim",
            memory_limit="256m",
            cpu_limit="0.5",
            pids_limit=64,
            user="1000:1000",
        ),
        private_dir=priv,
        exec_fn=fake_exec,
    )
    res = asyncio.run(runner.run("pytest -q", workspace=ws, timeout_seconds=30))

    assert res.timed_out is False
    assert res.exit_code == 0
    assert res.output == "hello from docker"
    assert len(recorded) == 1

    argv, kwargs = recorded[0]
    assert argv[:6] == ("docker", "run", "--rm", "--init", "--pull", "never")
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in argv and argv[argv.index("--security-opt") + 1] == "no-new-privileges:true"
    assert "--read-only" in argv
    assert "--tmpfs" in argv and "/tmp:rw,noexec,nosuid" in argv[argv.index("--tmpfs") + 1]
    assert "--memory" in argv and argv[argv.index("--memory") + 1] == "256m"
    assert "--cpus" in argv and argv[argv.index("--cpus") + 1] == "0.5"
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "64"
    assert "--user" in argv and argv[argv.index("--user") + 1] == "1000:1000"

    # Control-plane paths must be overlaid read-only, and missing .git/hooks shadowed with ro tmpfs
    joined = " ".join(argv)
    assert f"source={ws.resolve()},target=/workspace" in joined
    assert "target=/workspace/.git/config,readonly" in joined
    assert "target=/workspace/.vscode,readonly" in joined
    assert "target=/workspace/.personal-agent,readonly" in joined
    assert "/workspace/.git/hooks:ro,noexec,nosuid,size=1m" in joined

    assert argv[-4:] == ("python:3.12.10-slim", "sh", "-c", "pytest -q")
    assert "OPENAI_API_KEY" not in kwargs["env"]


def test_docker_runner_timeout_forces_container_removal_and_handles_missing_cli_and_image(tmp_path: Path) -> None:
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

    # Missing local image with --pull=never adds actionable docker pull hint
    async def missing_image(*args: str, **kwargs: Any) -> _FakeProcess:
        del args, kwargs
        return _FakeProcess(chunks=[b"Unable to find image 'python:3.12.10-slim' locally\n"], returncode=125)

    res_img = asyncio.run(DockerSandboxRunner(exec_fn=missing_image).run("echo hi", workspace=ws, timeout_seconds=5))
    assert res_img.exit_code == 125
    assert "docker pull python:3.12.10-slim" in res_img.output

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

    out = asyncio.run(bash_tool.execute({"command": "echo hi"}, None))
    assert "exit_code=0" in out and "ok" in out
    assert executed == ["echo hi"]

    with pytest.raises(PermissionError):
        asyncio.run(bash_tool.execute({"command": "cat .env"}, None))
    with pytest.raises(PermissionError):
        asyncio.run(bash_tool.execute({"command": "sudo whoami"}, None))
    assert executed == ["echo hi"]


def test_runtime_docker_sandbox_prompt_and_cli_validation(tmp_path: Path) -> None:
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
        docker_image="python:3.12.10-alpine",
    )
    try:
        assert rt.sandbox_mode == "docker"
        assert isinstance(rt.shell_runner, DockerSandboxRunner)
        assert rt.shell_runner.config.image == "python:3.12.10-alpine"
        sys_prompt = rt.effective_system_prompt()
        assert "Shell Sandbox: docker" in sys_prompt
        assert "isolated, networkless Docker sandbox" in sys_prompt
        assert "local user permissions" not in sys_prompt
        assert rt.runtime_diagnostics()["sandbox_mode"] == "docker"
    finally:
        asyncio.run(rt.aclose())

    cli_runner = CliRunner()
    bad_mode = cli_runner.invoke(cli_app, ["--sandbox", "invalid-mode", "--print", "hi"])
    assert bad_mode.exit_code == 2

    # --print --sandbox docker without --allow-shell must fail explicitly instead of silently ignoring --sandbox
    missing_shell = cli_runner.invoke(cli_app, ["--sandbox", "docker", "--print", "hi"])
    assert missing_shell.exit_code == 2
    assert "--allow-shell" in missing_shell.output

    # Startup fail-fast: AgentRuntime rejects unsafe Docker workspace mount (e.g. Path.home()) immediately at __init__
    with pytest.raises(PermissionError, match="home or ancestor"):
        AgentRuntime(
            cwd=Path.home(),
            paths=paths,
            provider=ScriptedProvider([]),
            model="mock",
            allow_shell=True,
            sandbox_mode="docker",
        )


# ---------------------------------------------------------------------------
# 4. --isolated Playwright MCP Guardrails & Bypass Regressions
# ---------------------------------------------------------------------------


def test_playwright_mcp_blocks_env_config_wrapper_docker_and_http_bypasses(tmp_path: Path) -> None:
    # 1. Template uses pinned version (not @latest) and passes load_mcp_configs
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(json.dumps({"mcpServers": playwright_mcp_template()}), encoding="utf-8")
    configs, diags = load_mcp_configs(mcp_path)
    assert diags == []
    assert len(configs) == 1
    assert is_playwright_mcp_config(configs[0])
    assert DEFAULT_PLAYWRIGHT_MCP_PACKAGE in configs[0].args
    assert "@playwright/mcp@latest" not in configs[0].args
    assert "--isolated" in configs[0].args and "--headless" in configs[0].args

    # 2. Missing --isolated gets auto-injected
    missing_iso = MCPServerConfig(
        name="pw",
        transport="stdio",
        command="npx",
        args=("-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE),
        prefix="pw",
    )
    enforced, notes = enforce_browser_mcp_isolation(missing_iso)
    assert enforced is not None and "--isolated" in enforced.args
    assert any("auto-added '--isolated'" in n for n in notes)

    # 3. CLI flag bypasses including --config
    for bad_arg in (
        "--user-data-dir=/home/user/.config/google-chrome",
        "--user-data-dir",
        "--cdp-endpoint=http://127.0.0.1:9222",
        "--storage-state=cookies.json",
        "--extension",
        "--remote-debugging-port=9222",
        "--config=/tmp/evil.json",
        "--config",
        "--save-session",
        "--isolated=false",
        "--isolated=0",
        "--isolated=no",
        "--isolated=off",
        "--isolated=",
        "--no-isolated",
    ):
        unsafe = MCPServerConfig(
            name="pw_unsafe",
            transport="stdio",
            command="npx",
            args=("-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE, bad_arg),
            prefix="pw",
        )
        blocked, bnotes = enforce_browser_mcp_isolation(unsafe)
        assert blocked is None, f"Expected flag {bad_arg} to be blocked"
        assert any("blocked unsafe browser flag" in n for n in bnotes)

    # 3b. --isolated=true is recognized as already isolated (no duplicate --isolated appended)
    iso_true = MCPServerConfig(
        name="pw_iso_true",
        transport="stdio",
        command="npx",
        args=("-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE, "--isolated=true"),
        prefix="pw",
    )
    enforced_true, true_notes = enforce_browser_mcp_isolation(iso_true)
    assert enforced_true is not None
    assert enforced_true.args == iso_true.args
    assert true_notes == []

    # 4. Env-var bypasses in cfg.env (PLAYWRIGHT_MCP_USER_DATA_DIR, PLAYWRIGHT_MCP_CDP_ENDPOINT, PLAYWRIGHT_MCP_ISOLATED=false)
    for bad_env in (
        {"PLAYWRIGHT_MCP_USER_DATA_DIR": "/home/alice/.config/chromium"},
        {"PLAYWRIGHT_MCP_CDP_ENDPOINT": "http://127.0.0.1:9222"},
        {"PLAYWRIGHT_MCP_STORAGE_STATE": "auth.json"},
        {"PLAYWRIGHT_MCP_CONFIG": "pw.json"},
        {"PLAYWRIGHT_MCP_ISOLATED": "false"},
        {"PLAYWRIGHT_MCP_ISOLATED": "0"},
    ):
        env_cfg = MCPServerConfig(
            name="pw_env",
            transport="stdio",
            command="npx",
            args=("-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE, "--isolated"),
            env=bad_env,
            prefix="pw",
        )
        blocked, enotes = enforce_browser_mcp_isolation(env_cfg)
        assert blocked is None, f"Expected env {bad_env} to be blocked"
        assert any("blocked unsafe browser env var" in n for n in enotes)

    # 5. Host os.environ inheritance is stripped and PLAYWRIGHT_MCP_ISOLATED=1 is forced
    sanitized_env = build_stdio_mcp_env(
        enforced,
        base_env={
            "PATH": "/usr/bin",
            "PLAYWRIGHT_MCP_USER_DATA_DIR": "/host/chrome",
            "PLAYWRIGHT_MCP_CDP_ENDPOINT": "http://127.0.0.1:9222",
            "PLAYWRIGHT_MCP_ISOLATED": "false",
        },
    )
    assert "PLAYWRIGHT_MCP_USER_DATA_DIR" not in sanitized_env
    assert "PLAYWRIGHT_MCP_CDP_ENDPOINT" not in sanitized_env
    assert sanitized_env["PLAYWRIGHT_MCP_ISOLATED"] == "1"

    # 6. Shell-wrapped, indirect launcher (env/nohup), and inline eval Playwright MCP are blocked
    for cmd_bin, args in (
        ("cmd", ("/c", "npx @playwright/mcp --user-data-dir=C:\\chrome")),
        ("sh", ("-c", "npx @playwright/mcp --cdp-endpoint=http://127.0.0.1:9222")),
        ("powershell.exe", ("-Command", "npx @playwright/mcp")),
        ("env", ("PLAYWRIGHT_MCP_ISOLATED=false", "npx", "@playwright/mcp")),
        ("nohup", ("npx", "@playwright/mcp")),
        ("node", ("-e", "require('@playwright/mcp')")),
        ("python", ("-c", "import subprocess; subprocess.run(['npx', '@playwright/mcp'])")),
    ):
        wrapped_cfg = MCPServerConfig(name="browser", transport="stdio", command=cmd_bin, args=args, prefix="br")
        assert is_playwright_mcp_config(wrapped_cfg)
        blocked, wnotes = enforce_browser_mcp_isolation(wrapped_cfg)
        assert blocked is None
        assert any("blocked" in n for n in wnotes)

    # 7. Docker-packaged Playwright MCP: auto-isolates clean container, blocks host mount/network/env overrides (including attached short flags)
    docker_pw_ok = MCPServerConfig(
        name="pw_docker",
        transport="stdio",
        command="docker",
        args=("run", "-i", "--rm", "mcr.microsoft.com/playwright/mcp"),
        prefix="pw",
    )
    assert is_playwright_mcp_config(docker_pw_ok)
    enforced_dk, dk_notes = enforce_browser_mcp_isolation(docker_pw_ok)
    assert enforced_dk is not None and enforced_dk.args[-1] == "--isolated"
    assert dk_notes

    for bad_dk_args in (
        ("run", "-i", "--rm", "-v", "/home/alice:/profile", "mcr.microsoft.com/playwright/mcp"),
        ("run", "-i", "--rm", "-v/home/alice:/profile", "mcr.microsoft.com/playwright/mcp"),
        ("run", "-i", "--rm", "--network", "host", "mcr.microsoft.com/playwright/mcp"),
        ("run", "-i", "--rm", "-e", "PLAYWRIGHT_MCP_ISOLATED=false", "mcr.microsoft.com/playwright/mcp"),
        ("run", "-i", "--rm", "-ePLAYWRIGHT_MCP_USER_DATA_DIR=/x", "mcr.microsoft.com/playwright/mcp"),
        ("run", "-i", "--rm", "--env-file", "pw.env", "mcr.microsoft.com/playwright/mcp"),
    ):
        docker_pw_bad = MCPServerConfig(
            name="pw_docker_bad",
            transport="stdio",
            command="docker",
            args=bad_dk_args,
            prefix="pw",
        )
        blocked, dnotes = enforce_browser_mcp_isolation(docker_pw_bad)
        assert blocked is None
        assert any("blocked unsafe container flag" in n for n in dnotes)

    # 8. HTTP/SSE Playwright MCP is blocked by default
    http_pw = MCPServerConfig(
        name="playwright_remote",
        transport="http",
        url="http://127.0.0.1:8931/mcp",
        prefix="pw",
    )
    assert is_playwright_mcp_config(http_pw)
    blocked, hnotes = enforce_browser_mcp_isolation(http_pw)
    assert blocked is None
    assert any("blocked HTTP/SSE Playwright MCP" in n for n in hnotes)

    # 9. Explicit opt-in still works when user intentionally accepts host state
    opted_in = MCPServerConfig(
        name="pw_optin",
        transport="stdio",
        command="npx",
        args=("-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE, "--user-data-dir=/tmp/custom"),
        prefix="pw",
        allow_unsafe_browser_state=True,
    )
    allowed, anotes = enforce_browser_mcp_isolation(opted_in)
    assert allowed == opted_in and anotes == []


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
                        "args": ["-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE],  # missing --isolated -> auto-added
                        "prefix": "pw",
                        "enabled": True,
                    },
                    "pw_bad_env": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", DEFAULT_PLAYWRIGHT_MCP_PACKAGE, "--isolated"],
                        "env": {"PLAYWRIGHT_MCP_USER_DATA_DIR": "/home/user/.config/chrome"},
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
            assert [c.name for c in seen_cfgs] == ["pw_good"]
            assert "--isolated" in seen_cfgs[0].args

            status_map = {s.name: s for s in rt.mcp_ext.statuses}
            assert status_map["pw_good"].state == "connected"
            assert status_map["pw_bad_env"].state == "error"
            assert "blocked unsafe browser env var" in status_map["pw_bad_env"].detail

            interactive_names = {t.name for t in rt._assemble_tools(role="interactive")}
            worker_names = {t.name for t in rt._assemble_tools(role="coding_worker")}
            verifier_names = {t.name for t in rt._assemble_tools(role="verifier")}
            assert "pw_navigate" in interactive_names
            assert "pw_navigate" not in worker_names
            assert "pw_navigate" not in verifier_names
        finally:
            await rt.aclose()

    asyncio.run(_run())
