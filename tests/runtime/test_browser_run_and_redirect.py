from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from pi_python import ScriptedProvider

from personal_agent.browser import (
    BrowserConfig,
    BrowserRegistry,
    BrowserStatus,
    ResolvedBrowserPaths,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.server.serializers import _friendly_tool_status, _short_arg_preview
from personal_agent.tools import create_coding_tools


class _StubBrowserAdapter:
    name = "ego_lite"
    display_name = "Ego Lite (stub)"
    skill_name = "ego-browser"
    install_url = "https://lite.ego.app/"

    def __init__(self, *, binary_path: Path | None, connected: bool) -> None:
        self._binary_path = binary_path
        self._connected = connected

    def probe(self, config: BrowserConfig | None = None) -> BrowserStatus:
        return BrowserStatus(
            adapter=self.name,
            display_name=self.display_name,
            installed=self._connected,
            connected=self._connected,
            skill_name=self.skill_name,
            skill_path=config.skill_path if config else "",
            binary_path=str(self._binary_path) if self._binary_path is not None else "",
            install_url=self.install_url,
            hint="ok",
        )

    def resolve_user_path(self, raw_path: str) -> ResolvedBrowserPaths:
        return ResolvedBrowserPaths(skill_path=Path(raw_path), binary_path=self._binary_path)


def _make_runtime(
    tmp_path: Path,
    *,
    binary_path: Path | None = None,
    connected: bool = True,
    allow_shell: bool = True,
    permission_mode: str = "turbo",
    tool_role: Any = None,
) -> AgentRuntime:
    reg = BrowserRegistry()
    reg.register(_StubBrowserAdapter(binary_path=binary_path, connected=connected))
    paths = AgentPaths(home=tmp_path / "pa-home")
    return AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        allow_shell=allow_shell,
        permission_mode=permission_mode,  # type: ignore[arg-type]
        tool_role=tool_role,
        browser_registry=reg,
    )


@pytest.mark.asyncio
async def test_browser_run_streams_utf8_stdin_captures_stderr_and_scrubs_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "ego-browser-stub.py"
    fake_bin.write_text(
        "import os, sys\n"
        "assert sys.argv[1] == 'nodejs', sys.argv\n"
        "src = sys.stdin.buffer.read().decode('utf-8')\n"
        "assert 'DEEPSEEK_API_KEY' not in os.environ\n"
        "# Mirror real ego-browser nodejs writing console.log to stderr\n"
        "sys.stderr.buffer.write(('ECHO:' + src.strip()).encode('utf-8') + b'\\n')\n"
        "sys.stderr.buffer.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-must-be-scrubbed")

    orig_exec = asyncio.create_subprocess_exec

    async def _intercept_exec(program: Any, *args: Any, **kwargs: Any) -> Any:
        if str(program) == str(fake_bin):
            return await orig_exec(sys.executable, str(fake_bin), *args, **kwargs)
        return await orig_exec(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _intercept_exec)

    rt = _make_runtime(tmp_path, binary_path=fake_bin, connected=True)
    try:
        tools = {t.name: t for t in rt._tools}
        assert "browser_run" in tools

        script = 'const s = "中文UTF-8 + \'单引号\' + \\"双引号\\""; await Promise.resolve(s);'
        res = await tools["browser_run"].execute({"script": script}, None)
        text = res if isinstance(res, str) else "\n".join(getattr(b, "text", "") for b in res.content)
        assert text.startswith("exit_code=0\n")
        assert "中文UTF-8" in text
        assert "单引号" in text
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_browser_run_idle_timeout_preserves_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "ego-browser-hang.py"
    fake_bin.write_text(
        "import sys, time\n"
        "_ = sys.stdin.buffer.read()\n"
        "sys.stderr.write('PARTIAL_PAGE_TITLE\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    orig_exec = asyncio.create_subprocess_exec

    async def _intercept_exec(program: Any, *args: Any, **kwargs: Any) -> Any:
        if str(program) == str(fake_bin):
            return await orig_exec(sys.executable, str(fake_bin), *args, **kwargs)
        return await orig_exec(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _intercept_exec)

    rt = _make_runtime(tmp_path, binary_path=fake_bin, connected=True)
    try:
        rt.timeouts = rt.timeouts.__class__(
            model_request_timeout=rt.timeouts.model_request_timeout,
            tool_execution_timeout=30.0,
            tool_idle_timeout=1.0,
            run_timeout=None,
            shutdown_grace_timeout=rt.timeouts.shutdown_grace_timeout,
        )
        rt._rebuild_agent_tools()
        tools = {t.name: t for t in rt._tools}
        res = await tools["browser_run"].execute({"script": "await hang()", "timeout_seconds": 10}, None)
        text = res if isinstance(res, str) else "\n".join(getattr(b, "text", "") for b in res.content)
        assert text.startswith("exit_code=idle_timeout")
        assert "PARTIAL_PAGE_TITLE" in text
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_browser_run_not_connected_returns_actionable_message(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, binary_path=None, connected=False)
    try:
        tools = {t.name: t for t in rt._tools}
        assert "browser_run" in tools
        res = await tools["browser_run"].execute({"script": "console.log(1)"}, None)
        text = res if isinstance(res, str) else "\n".join(getattr(b, "text", "") for b in res.content)
        assert text.startswith("exit_code=1")
        assert "manage_browser" in text
    finally:
        await rt.aclose()


def test_browser_run_permissions_and_role_isolation(tmp_path: Path) -> None:
    # Security parity with bash: denied in plan, asks in default (no readonly bypass, no [A] session wildcard),
    # allows in turbo, ALWAYS hard-denies sensitive credentials / agent state paths even in turbo!
    plan_gate = PermissionGate(mode="plan")
    assert plan_gate.evaluate("browser_run", "shell-exec", {"script": "console.log(1)"})[0] == "deny"

    default_gate = PermissionGate(mode="default")
    # Even if script text looks like a readonly shell command ("ls"), browser_run must still ask
    assert default_gate.evaluate("browser_run", "shell-exec", {"script": "ls"})[0] == "ask"

    turbo_gate = PermissionGate(mode="turbo")
    assert turbo_gate.evaluate("browser_run", "shell-exec", {"script": "await page.goto('https://example.com')"})[0] == "allow"
    assert (
        turbo_gate.evaluate(
            "browser_run",
            "shell-exec",
            {"script": "await fs.readFile('~/.personal-agent/credentials.json')"},
        )[0]
        == "deny"
    )
    assert (
        turbo_gate.evaluate(
            "browser_run",
            "shell-exec",
            {"script": "await fs.readFile('/home/user/.ssh/id_rsa')"},
        )[0]
        == "deny"
    )
    assert (
        turbo_gate.evaluate(
            "browser_run",
            "shell-exec",
            {"script": f"console.log({str(Path(sys.prefix).resolve())!r})"},
        )[0]
        == "deny"
    )

    # Role & shell-flag isolation
    rt_no_shell = _make_runtime(tmp_path, allow_shell=False)
    try:
        assert "browser_run" not in {t.name for t in rt_no_shell._tools}
    finally:
        rt_no_shell.store.close()

    rt_interactive = _make_runtime(tmp_path, allow_shell=True)
    try:
        assert "browser_run" in {t.name for t in rt_interactive._tools}
        for role in ("verifier", "router", "coding_worker"):
            assert "browser_run" not in {t.name for t in rt_interactive._assemble_builtin_tools(role=role)}  # type: ignore[arg-type]
    finally:
        rt_interactive.store.close()


@pytest.mark.asyncio
async def test_bash_3b_redirects_ego_browser_nodejs_and_annotates_ego_browser_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = PermissionGate(mode="turbo")
    tools = {
        t.name: t
        for t in create_coding_tools(
            tmp_path,
            permission_gate=gate,
            browser_run_available=lambda: True,
        )
    }

    # 3B hard redirect: ego-browser nodejs via bash is rejected with crisp guidance to use browser_run
    for cmd in (
        "ego-browser nodejs < round-01.mjs",
        'ego-browser nodejs -e "await import(\'file:///C:/tmp/a.mjs\')"',
        'cd /d D:\\work && "C:\\bin\\ego-browser.exe" nodejs<round-02.mjs',
    ):
        res = await tools["bash"].execute({"command": cmd}, None)
        text = res if isinstance(res, str) else "\n".join(getattr(b, "text", "") for b in res.content)
        assert text.startswith("exit_code=1\n")
        assert "browser_run(script=...)" in text

    # Ordinary .mjs file writes must NOT be blocked
    write_res = await tools["write"].execute({"path": "helper.mjs", "content": "export const x = 1;\n"}, None)
    write_text = write_res if isinstance(write_res, str) else "\n".join(getattr(b, "text", "") for b in write_res.content)
    assert "Wrote" in write_text

    # When browser_run_available() returns False, bash does NOT redirect (even if command fails naturally)
    tools_off = {
        t.name: t
        for t in create_coding_tools(
            tmp_path,
            permission_gate=gate,
            browser_run_available=lambda: False,
        )
    }
    res_off = await tools_off["bash"].execute({"command": "echo ego-browser nodejs"}, None)
    text_off = res_off if isinstance(res_off, str) else "\n".join(getattr(b, "text", "") for b in res_off.content)
    assert "Use the native `browser_run(script=...)`" not in text_off

    # `ego-browser skill` is NOT blocked and appends the recency-override Runtime note on exit_code=0
    res_skill = await tools["bash"].execute({"command": "echo ego-browser skill"}, None)
    text_skill = res_skill if isinstance(res_skill, str) else "\n".join(getattr(b, "text", "") for b in res_skill.content)
    assert text_skill.startswith("exit_code=0\n")
    assert "[Runtime note:" in text_skill
    assert "browser_run(script=...)" in text_skill


def test_prompt_guidance_and_ui_status_for_browser_run(tmp_path: Path) -> None:
    fake_bin = tmp_path / "ego-browser.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    rt = _make_runtime(tmp_path, binary_path=fake_bin, connected=True, allow_shell=True)
    try:
        prompt = rt.effective_system_prompt()
        assert "browser_run [shell-exec]" in prompt
        assert "browser_run(script=...)" in prompt
        assert "round-*.mjs" in prompt
        assert _friendly_tool_status("browser_run") == "正在查看网页..."
        assert "goto" in _short_arg_preview({"script": "await page.goto('https://example.com')"})
    finally:
        rt.store.close()
