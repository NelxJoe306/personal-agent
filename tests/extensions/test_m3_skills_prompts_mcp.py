from __future__ import annotations

import asyncio
import json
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
    ToolResult,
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


def _write_skill(root: Path, name: str, desc: str, body: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}\n",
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


def test_m3_skills_outer_dir_precedence_and_on_demand_loading(tmp_path: Path) -> None:
    ws = tmp_path / "my-project"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")

    # Global skill
    _write_skill(paths.skills_dir, "deploy", "Global deploy guide", "SECRET_GLOBAL_BODY_111")
    # Hidden workspace skill
    _write_skill(ws / ".personal-agent" / "skills", "deploy", "Hidden ws deploy", "SECRET_HIDDEN_BODY_222")
    # Outer workspace/skills overrides both!
    _write_skill(ws / "skills", "deploy", "Outer workspace deploy [v2]", "FULL_OUTER_DEPLOY_INSTRUCTIONS_333")

    provider = _CapturingProvider()
    rt = AgentRuntime(cwd=ws, paths=paths, provider=provider, model="mock-model")

    # Precedence: outer workspace/skills wins
    skill = rt.skills_ext.get_skill("deploy")
    assert skill is not None
    assert skill.plugin == "workspace"
    assert "Outer workspace deploy" in skill.description

    # System prompt only injects compact <available_skills> index, NOT the full body!
    sys_prompt = rt.effective_system_prompt()
    assert "<available_skills>" in sys_prompt
    assert "deploy" in sys_prompt
    assert "Outer workspace deploy" in sys_prompt
    assert "FULL_OUTER_DEPLOY_INSTRUCTIONS_333" not in sys_prompt

    # On-demand read_skill tool loads full body
    tools = {t.name: t for t in rt._tools}
    assert "read_skill" in tools
    res = asyncio.run(tools["read_skill"].execute({"name": "deploy"}, None))
    text_out = (
        res
        if isinstance(res, str)
        else "\n".join(getattr(b, "text", str(b)) for b in res.content)
    )
    assert "FULL_OUTER_DEPLOY_INSTRUCTIONS_333" in text_out

    # PermissionGate deny rule blocks read_skill
    rt.permissions = PermissionGate(mode="default", rules=PermissionRules(deny=("read_skill",)))
    rt._rebuild_agent_tools()
    denied_tools = {t.name: t for t in rt._tools}
    with pytest.raises(PermissionError):
        asyncio.run(denied_tools["read_skill"].execute({"name": "deploy"}, None))


def test_m3_skill_and_prompt_template_expansion_and_reload(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    _write_skill(ws / "skills", "audit", "Security audit checklist", "STEP1: check permissions.")
    _write_prompt(ws / "prompts", "review", "Code review template", "Review carefully: $ARGUMENTS")

    provider = _CapturingProvider()
    rt = AgentRuntime(cwd=ws, paths=paths, provider=provider, model="mock-model")
    registry = create_default_command_registry()

    async def _run() -> None:
        # /skill:audit expands before reaching the model
        await rt.prompt("/skill:audit src/app.py")
        sent1 = str(provider.seen_requests[-1].messages[-1].content)
        assert "STEP1: check permissions." in sent1
        assert "src/app.py" in sent1

        # /review expands prompt template with arguments
        await rt.prompt("/review PR #12")
        sent2 = str(provider.seen_requests[-1].messages[-1].content)
        assert "Review carefully: PR #12" in sent2

        # Add a brand-new skill on disk and hot-reload via /reload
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


def test_m3_mcp_manager_allowlist_permission_gate_and_lifecycle(tmp_path: Path) -> None:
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
                    "off": {
                        "transport": "http",
                        "url": "https://example.invalid/mcp",
                        "enabled": False,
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

    fake_session = _FakeMCPSession()
    closed_servers: list[str] = []

    @asynccontextmanager
    async def _fake_connector(cfg: MCPServerConfig) -> AsyncIterator[list[Tool]]:
        if cfg.name == "broken":
            raise RuntimeError("binary not found")
        tools = await mcp_tools(fake_session, prefix=cfg.prefix, names=cfg.names)
        try:
            yield tools
        finally:
            closed_servers.append(cfg.name)

    provider = _CapturingProvider()
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=provider,
        model="mock-model",
        mcp_connector=_fake_connector,
    )
    registry = create_default_command_registry()

    async def _run() -> None:
        # /mcp triggers setup and reports connected/disabled/error cleanly without crashing
        res_mcp = await registry.execute(rt, "/mcp")
        assert not res_mcp.is_error
        assert "web" in res_mcp.output
        assert "connected" in res_mcp.output
        assert "disabled" in res_mcp.output
        assert "error" in res_mcp.output

        # Only allowlisted 'web_fetch' is exposed; 'web_secret_admin' is filtered out
        tool_map = {t.name: t for t in rt._tools}
        assert "web_fetch" in tool_map
        assert "web_secret_admin" not in tool_map
        assert getattr(tool_map["web_fetch"], "permission_tier") == "mcp"

        # Plan mode denies MCP calls
        rt.set_permission_mode("plan")
        with pytest.raises(PermissionError, match="plan mode"):
            await tool_map["web_fetch"].execute({"url": "https://example.com"}, None)

        # Default mode asks for approval -> approving executes underlying MCP session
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

        # Closing runtime tears down MCP AsyncExitStack cleanly
        await rt.aclose()
        assert closed_servers == ["web"]

    asyncio.run(_run())


def test_m3_readable_workspace_topics_dir_name(tmp_path: Path) -> None:
    ws = tmp_path / "alpha-service"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    rt = AgentRuntime(cwd=ws, paths=paths, provider=_CapturingProvider(), model="mock-model")
    dir_name = rt.harness.workspace_topics_dir.name
    assert dir_name.startswith("alpha-service-")
    assert len(dir_name.rsplit("-", 1)[1]) == 8
