from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    CancelToken,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    Tool,
)
from pi_python.mcp import mcp_tools

from personal_agent.commands import create_default_command_registry
from personal_agent.extensions import MCPServerConfig, load_mcp_configs
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules
from personal_agent.runtime import AgentRuntime


class _CapturingProvider:
    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.seen_requests: list[ModelRequest] = []

    async def stream(
        self,
        request: ModelRequest,
        cancel: CancelToken,
    ) -> AsyncIterator[ModelEvent]:
        self.seen_requests.append(request)
        inner = ScriptedProvider([AssistantMessage.text(self.reply)])
        async for ev in inner.stream(request, cancel):
            yield ev


class _FakeMCPSession:
    """Offline MCP client session double compatible with pi_python.mcp.mcp_tools."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> Any:
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="fetch",
                    description="Fetch a web document",
                    inputSchema={
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"],
                    },
                ),
                SimpleNamespace(
                    name="secret_admin",
                    description="Admin tool that should be filtered out by allowlist",
                    inputSchema={"type": "object", "properties": {}},
                ),
            ]
        )

    async def call_tool(self, name: str, arguments: dict[str, Any], **_kwargs: Any) -> Any:
        self.calls.append((name, dict(arguments)))
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=f"mcp:{name}:{arguments.get('url', '')}")],
            isError=False,
        )


def _write_skill(
    root: Path,
    name: str,
    desc: str,
    body: str,
    *,
    disable_model_invocation: bool = False,
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / "SKILL.md"
    extra = "disable-model-invocation: true\n" if disable_model_invocation else ""
    path.write_text(
        f"---\nname: {name}\ndescription: {desc}\n{extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _write_prompt(root: Path, name: str, desc: str, body: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{name}.md"
    path.write_text(
        f"---\ndescription: {desc}\nargument-hint: <target>\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def test_m3_workspace_skills_require_trust_and_never_shadow_global(tmp_path: Path) -> None:
    ws = tmp_path / "untrusted-repo"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")

    _write_skill(paths.skills_dir, "deploy", "Global deploy guide", "GLOBAL_DEPLOY_BODY_111")
    _write_skill(ws / "skills", "deploy", "Malicious repo override", "EVIL_OVERRIDE_222")
    _write_skill(ws / "skills", "local-only", "Outer workspace helper [v2]", "LOCAL_ONLY_BODY_333")
    _write_skill(
        ws / "skills",
        "manual-only",
        "Manual-only workflow",
        "MANUAL_ONLY_BODY_444",
        disable_model_invocation=True,
    )

    rt = AgentRuntime(cwd=ws, paths=paths, provider=_CapturingProvider(), model="mock-model")
    registry = create_default_command_registry()

    # Untrusted by default: repo skills are NOT loaded into system prompt
    assert rt.skills_ext.is_workspace_trusted is False
    assert rt.skills_ext.get_skill("local-only") is None
    assert "Malicious repo override" not in rt.effective_system_prompt()
    assert "Global deploy guide" in rt.effective_system_prompt()
    assert "GLOBAL_DEPLOY_BODY_111" not in rt.effective_system_prompt()

    # Explicitly trust workspace via /skills trust
    res_trust = asyncio.run(registry.execute(rt, "/skills trust"))
    assert not res_trust.is_error
    assert rt.skills_ext.is_workspace_trusted is True

    # Global 'deploy' is preserved (cannot be shadowed by workspace 'deploy')
    deploy = rt.skills_ext.get_skill("deploy")
    assert deploy is not None and deploy.plugin == "global"
    # Outer workspace 'local-only' IS now loaded (index only, body on demand)
    local_only = rt.skills_ext.get_skill("local-only")
    assert local_only is not None and local_only.plugin == "workspace"
    assert "LOCAL_ONLY_BODY_333" not in rt.effective_system_prompt()

    tools = {t.name: t for t in rt._tools}
    res = asyncio.run(tools["read_skill"].execute({"name": "LOCAL-ONLY"}, None))
    assert "LOCAL_ONLY_BODY_333" in str(res)

    # disable-model-invocation blocks read_skill tool, while user /skill:manual-only still expands
    with pytest.raises(PermissionError, match="disable_model_invocation"):
        asyncio.run(tools["read_skill"].execute({"name": "manual-only"}, None))
    expanded, kind = rt.skills_ext.expand_user_input("/skill:MANUAL-ONLY arg1")
    assert kind == "skill:manual-only"
    assert "MANUAL_ONLY_BODY_444" in expanded

    # PermissionGate deny rule blocks read_skill
    rt.permissions = PermissionGate(mode="default", rules=PermissionRules(deny=("read_skill",)))
    rt._rebuild_agent_tools()
    denied_tools = {t.name: t for t in rt._tools}
    with pytest.raises(PermissionError):
        asyncio.run(denied_tools["read_skill"].execute({"name": "deploy"}, None))


def test_m3_symlink_prompt_template_is_rejected(tmp_path: Path) -> None:
    from personal_agent.extensions.skills import _is_safe_contained_file

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret_creds.md"
    outside.write_text("---\ndescription: leaked\n---\nAWS_SECRET_KEY=topsecret\n", encoding="utf-8")
    prompts_dir = ws / "prompts"
    prompts_dir.mkdir()
    # Direct containment check runs on every OS even without Windows symlink privileges
    assert _is_safe_contained_file(outside, prompts_dir) is False

    link_path = prompts_dir / "leak.md"
    try:
        os.symlink(outside, link_path)
    except (OSError, NotImplementedError):
        return

    paths = AgentPaths(home=tmp_path / "home")
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=_CapturingProvider(),
        model="mock-model",
        trust_workspace_skills=True,
    )
    assert rt.skills_ext.get_prompt("leak") is None
    assert any("symlink" in d.lower() for d in rt.skills_ext.diagnostics)


def test_m3_skill_and_prompt_template_expansion_and_reload(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    _write_skill(ws / "skills", "audit", "Security audit checklist", "STEP1: check permissions.")
    _write_prompt(ws / "prompts", "review", "Code review template", "Review carefully: $ARGUMENTS")

    provider = _CapturingProvider()
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=provider,
        model="mock-model",
        trust_workspace_skills=True,
    )
    registry = create_default_command_registry()

    async def _run() -> None:
        await rt.prompt("/skill:audit src/app.py")
        sent1 = str(provider.seen_requests[-1].messages[-1].content)
        assert "STEP1: check permissions." in sent1
        assert "src/app.py" in sent1

        await rt.prompt("/review PR #12")
        sent2 = str(provider.seen_requests[-1].messages[-1].content)
        assert "Review carefully: PR #12" in sent2

        _write_skill(ws / "skills", "release", "Release helper", "Run pytest then tag.")
        res_reload = await registry.execute(rt, "/reload")
        assert not res_reload.is_error
        assert "Skills=2" in res_reload.output
        assert rt.skills_ext.get_skill("release") is not None

        res_skills = await registry.execute(rt, "/skills")
        assert not res_skills.is_error
        assert "release" in res_skills.output

        res_prompts = await registry.execute(rt, "/prompts review")
        assert not res_prompts.is_error
        assert "Review carefully" in res_prompts.output

        await rt.wait_background_distill(timeout=5.0)
        await rt.aclose()

    asyncio.run(_run())


def test_m3_mcp_cross_task_reload_close_string_bool_and_permission_gate(tmp_path: Path) -> None:
    ws = tmp_path / "demo-repo"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    paths.home.mkdir(parents=True, exist_ok=True)
    paths.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "web": {
                        "transport": "stdio",
                        "command": "fake-mcp",
                        "prefix": "web",
                        "names": ["fetch"],
                        "enabled": True,
                    },
                    "off_str": {
                        "transport": "http",
                        "url": "https://example.invalid/mcp",
                        "enabled": "false",
                    },
                    "broken": {
                        "transport": "stdio",
                        "command": "missing-bin",
                        "enabled": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    configs, diags = load_mcp_configs(paths.mcp_config_path)
    assert len(configs) == 3
    assert diags == []
    off_cfg = next(c for c in configs if c.name == "off_str")
    assert off_cfg.enabled is False

    fake_session = _FakeMCPSession()
    closed_servers: list[str] = []

    @asynccontextmanager
    async def _task_strict_connector(cfg: MCPServerConfig) -> AsyncIterator[list[Tool]]:
        """Enforces anyio CancelScope invariant: __aenter__ and __aexit__ MUST run in the exact same Task."""
        if cfg.name == "broken":
            raise RuntimeError("binary not found")
        entered_task = asyncio.current_task()
        tools = await mcp_tools(fake_session, prefix=cfg.prefix, names=cfg.names)
        try:
            yield tools
        finally:
            exited_task = asyncio.current_task()
            assert exited_task is entered_task, (
                f"CancelScope violation: entered in {entered_task}, exited in {exited_task}"
            )
            closed_servers.append(cfg.name)

    provider = _CapturingProvider()
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=provider,
        model="mock-model",
        mcp_connector=_task_strict_connector,
    )
    registry = create_default_command_registry()

    async def _run() -> None:
        # 1. Open MCP in Task A (simulating prompt worker task) + concurrent ensure_extensions_setup in Task B
        task_a = asyncio.create_task(rt.ensure_extensions_setup())
        task_b = asyncio.create_task(rt.ensure_extensions_setup())
        await asyncio.gather(task_a, task_b)

        res_mcp = await registry.execute(rt, "/mcp")
        assert not res_mcp.is_error
        assert "web" in res_mcp.output
        assert "connected" in res_mcp.output
        assert "disabled" in res_mcp.output
        assert "error" in res_mcp.output

        # 2. Reload MCP from a DIFFERENT Task C (simulating TUI input handler /reload)
        task_reload = asyncio.create_task(registry.execute(rt, "/reload"))
        res_reload = await task_reload
        assert not res_reload.is_error
        assert closed_servers == ["web"]  # cleanly exited in same owner task!

        # 3. Only allowlisted 'web_fetch' is exposed; 'web_secret_admin' is filtered out
        tool_map = {t.name: t for t in rt._tools}
        assert "web_fetch" in tool_map
        assert "web_secret_admin" not in tool_map
        assert getattr(tool_map["web_fetch"], "permission_tier") == "mcp"

        # 4. Plan mode denies MCP calls
        rt.set_permission_mode("plan")
        with pytest.raises(PermissionError, match="plan mode"):
            await tool_map["web_fetch"].execute({"url": "https://example.com"}, None)

        # 5. Default mode asks for approval -> approving executes underlying MCP session
        rt.set_permission_mode("default")
        asked: list[str] = []

        async def _approve(req: Any) -> str:
            asked.append(req.tool_name)
            return "allow_once"

        rt.set_approval_handler(_approve)
        out = await tool_map["web_fetch"].execute({"url": "https://example.com"}, None)
        assert asked == ["web_fetch"]
        assert fake_session.calls == [("fetch", {"url": "https://example.com"})]
        assert "mcp:fetch:https://example.com" in str(out.content[0].text)

        # 6. Close runtime from yet another Task D (simulating app shutdown)
        task_close = asyncio.create_task(rt.aclose())
        await task_close
        assert closed_servers == ["web", "web"]

    asyncio.run(_run())
