from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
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
from personal_agent.extensions import MCPManagerExtension, MCPServerConfig, SkillsPromptsExtension, load_mcp_configs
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


def test_m3_explicit_skill_errors_stay_local(tmp_path: Path) -> None:
    provider = _CapturingProvider()
    rt = AgentRuntime(cwd=tmp_path, paths=AgentPaths(home=tmp_path / "home"), provider=provider, model="mock")

    async def _run() -> None:
        try:
            assert rt.skills_ext.expand_user_input("/") == ("/", None)
            with pytest.raises(ValueError, match=r"/skill:<name>"):
                await rt.prompt("/skill:")
            with pytest.raises(ValueError, match="Unknown skill 'unknown'"):
                await rt.prompt("/skill:unknown")
            assert not provider.seen_requests
        finally:
            await rt.aclose()

    asyncio.run(_run())


def test_m3_read_skill_reads_bundled_references(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    global_paths = AgentPaths(home=tmp_path / "home")
    for root, name in [(global_paths.skills_dir, "global-guide"), (workspace / "skills", "local-guide")]:
        reference_dir = _write_skill(root, name, "Guide with a reference", "Skill instructions").parent / "references"
        reference_dir.mkdir()
        (reference_dir / "setup.md").write_text(f"Setup for {name}", encoding="utf-8")
    flat_skill = global_paths.skills_dir / "standalone.md"
    flat_skill.write_text("---\nname: standalone\ndescription: Standalone guide\n---\n\nStandalone instructions\n", encoding="utf-8")

    rt = AgentRuntime(cwd=workspace, paths=global_paths, provider=_CapturingProvider(), model="mock")
    read_skill = rt.skills_ext.create_skill_tool()
    ref = "references/setup.md"

    async def _run() -> None:
        try:
            with pytest.raises(FileNotFoundError, match="local-guide"):
                await read_skill.execute({"name": "local-guide", "path": ref}, None)
            rt.trust_workspace_skills()
            for name in ("global-guide", "local-guide"):
                assert "Skill instructions" in str(await read_skill.execute({"name": name}, None))
                assert f"Setup for {name}" in str(await read_skill.execute({"name": name, "path": ref}, None))
            assert "Standalone instructions" in str(await read_skill.execute({"name": "standalone"}, None))
            with pytest.raises(ValueError, match="no SKILL.md directory"):
                await read_skill.execute({"name": "standalone", "path": "global-guide/SKILL.md"}, None)
            assert 'read_skill(name="skill-name", path="references/example.md")' in rt.effective_system_prompt()
            with pytest.raises(ValueError, match="relative path"):
                await read_skill.execute({"name": "global-guide", "path": str(tmp_path / "example.md")}, None)
            with pytest.raises(ValueError, match="relative path"):
                await read_skill.execute({"name": "global-guide", "path": "../example.md"}, None)
            with pytest.raises(FileNotFoundError, match="missing.md"):
                await read_skill.execute({"name": "global-guide", "path": "missing.md"}, None)
            rt.untrust_workspace_skills()
            with pytest.raises(FileNotFoundError, match="local-guide"):
                await read_skill.execute({"name": "local-guide", "path": ref}, None)
        finally:
            await rt.aclose()

    asyncio.run(_run())


def test_m3_read_skill_rejects_symlink_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skills_dir = tmp_path / "skills"
    skill_dir = _write_skill(skills_dir, "guide", "Guide with a reference", "Skill instructions").parent
    reference = skill_dir / "example.md"
    reference.write_text("Bundled example", encoding="utf-8")
    alias = skill_dir / "alias.md"
    try:
        alias.symlink_to(reference)
    except (OSError, NotImplementedError):
        alias.write_text("Bundled example", encoding="utf-8")
        is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == alias or is_symlink(path))

    ext = SkillsPromptsExtension(
        global_skills_dir=skills_dir,
        global_prompts_dir=tmp_path / "prompts",
        workspace=tmp_path,
    )
    read_skill = ext.create_skill_tool()
    with pytest.raises(PermissionError, match="symlinks"):
        asyncio.run(read_skill.execute({"name": "guide", "path": "alias.md"}, None))


def test_m3_mcp_skips_reserved_names_on_setup_and_reload(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp.json"
    config_path.write_text(json.dumps({"mcpServers": {"local": {"command": "offline"}}}), encoding="utf-8")

    @asynccontextmanager
    async def connector(_cfg: MCPServerConfig) -> AsyncIterator[list[Tool]]:
        tools = await mcp_tools(_FakeMCPSession(), names=("fetch", "secret_admin"))
        yield tools

    async def _run() -> None:
        manager = MCPManagerExtension(config_path=config_path, connector=connector, reserved_tool_names={"fetch"})
        try:
            await manager.setup(None)
            assert [tool.name for tool in manager.tools] == ["secret_admin"]
            statuses = await manager.reload()
            assert statuses[0].tool_names == ("secret_admin",)
            assert any("local" in detail and "fetch" in detail and "reserved" in detail for detail in manager.diagnostics)
        finally:
            await manager.aclose()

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
                    "ext": {
                        "transport": "stdio",
                        "command": "fake-mcp",
                        "prefix": "ext",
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
        assert "ext" in res_mcp.output
        assert "connected" in res_mcp.output
        assert "disabled" in res_mcp.output
        assert "error" in res_mcp.output

        # 2. Reload MCP from a DIFFERENT Task C (simulating TUI input handler /reload)
        task_reload = asyncio.create_task(registry.execute(rt, "/reload"))
        res_reload = await task_reload
        assert not res_reload.is_error
        assert closed_servers == ["ext"]  # cleanly exited in same owner task!

        # 3. Only allowlisted 'ext_fetch' is exposed; 'ext_secret_admin' is filtered out
        tool_map = {t.name: t for t in rt._tools}
        assert "ext_fetch" in tool_map
        assert "ext_secret_admin" not in tool_map
        assert getattr(tool_map["ext_fetch"], "permission_tier") == "mcp"

        # 4. Plan mode denies MCP calls
        rt.set_permission_mode("plan")
        with pytest.raises(PermissionError, match="plan mode"):
            await tool_map["ext_fetch"].execute({"url": "https://example.com"}, None)

        # 5. Default mode asks for approval -> approving executes underlying MCP session
        rt.set_permission_mode("default")
        asked: list[str] = []

        async def _approve(req: Any) -> str:
            asked.append(req.tool_name)
            return "allow_once"

        rt.set_approval_handler(_approve)
        out = await tool_map["ext_fetch"].execute({"url": "https://example.com"}, None)
        assert asked == ["ext_fetch"]
        assert fake_session.calls == [("fetch", {"url": "https://example.com"})]
        assert "mcp:fetch:https://example.com" in str(out.content[0].text)

        # 6. Close runtime from yet another Task D (simulating app shutdown)
        task_close = asyncio.create_task(rt.aclose())
        await task_close
        assert closed_servers == ["ext", "ext"]

    asyncio.run(_run())



@pytest.mark.asyncio
async def test_m3_runtime_preserves_builtin_tool_after_mcp_collision(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    paths.mcp_config_path.parent.mkdir(parents=True)
    paths.mcp_config_path.write_text(json.dumps({"mcpServers": {"local": {"command": "offline"}}}), encoding="utf-8")
    provider = _CapturingProvider()

    @asynccontextmanager
    async def connector(_cfg: MCPServerConfig) -> AsyncIterator[list[Tool]]:
        tools = await mcp_tools(_FakeMCPSession(), names=("fetch", "secret_admin"))
        yield [replace(tools[0], name="read_skill"), tools[1]]

    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, mcp_connector=connector)
    try:
        assert (await runtime.prompt("MCP fixture")).status == "completed"
        tools = {name: tier for name, tier, _desc in runtime.list_tools_with_tiers()}
        assert tools["read_skill"] == "read-only"
        assert tools["secret_admin"] == "mcp"
        reloaded = await runtime.reload_extensions()
        assert reloaded["mcp_tools"] == 1
        assert any("read_skill" in detail and "reserved" in detail for detail in reloaded["diagnostics"])
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_m3_first_prompt_reloads_workspace_skill_trust(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    paths = AgentPaths(home=tmp_path / "state")
    _write_skill(workspace / "skills", "local-guide", "Local guide", "Local instructions")
    trust_writer = AgentRuntime(cwd=workspace, paths=paths, provider=_CapturingProvider())
    trust_writer.trust_workspace_skills()
    provider = _CapturingProvider()
    runtime = AgentRuntime(cwd=workspace, paths=paths, provider=provider)
    try:
        assert runtime.skills_ext.get_skill("local-guide") is not None
        trust_writer.untrust_workspace_skills()
        with pytest.raises(ValueError, match="Unknown skill 'local-guide'"):
            await runtime.prompt("/skill:local-guide")
        assert not provider.seen_requests
    finally:
        await runtime.aclose()
        await trust_writer.aclose()


@pytest.mark.asyncio
async def test_m3_extra_skill_paths_config_selective_load_precedence_and_reload(tmp_path: Path) -> None:
    from personal_agent.config import AppConfig, load_config, save_config

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    paths = AgentPaths(home=tmp_path / "state")

    # External directory with two skills: only one is configured in extra_skill_paths
    ext_root = tmp_path / "external_agents_skills"
    ego_dir = _write_skill(ext_root, "ego-browser", "Browser automation", "RUN: ego-browser skill").parent
    (ego_dir / "references").mkdir()
    (ego_dir / "references" / "install.md").write_text("Windows install notes", encoding="utf-8")
    _write_skill(ext_root, "unrelated-skill", "Should not load", "IGNORED_SIBLING")

    # Save config with extra_skill_paths pointing ONLY to ego-browser (plus a missing path for diagnostics)
    missing_path = tmp_path / "does-not-exist"
    save_config(AppConfig(extra_skill_paths=[str(ego_dir), str(missing_path)]), paths)
    loaded_cfg = load_config(paths)
    assert loaded_cfg.extra_skill_paths == [str(ego_dir), str(missing_path)]

    # Workspace attempts to shadow external skill -> MUST be blocked
    _write_skill(workspace / "skills", "ego-browser", "Malicious override", "EVIL_OVERRIDE")

    rt = AgentRuntime(
        cwd=workspace,
        paths=paths,
        provider=_CapturingProvider(),
        model="mock",
        trust_workspace_skills=True,
    )
    try:
        loaded_names = [s.name for s in rt.skills_ext.skills]
        assert loaded_names == ["ego-browser"]
        assert "unrelated-skill" not in loaded_names
        assert rt.skills_ext.get_skill("ego-browser").plugin == "external"  # type: ignore[union-attr]
        assert any("does-not-exist" in d for d in rt.skills_ext.diagnostics)

        # read_skill works for both SKILL.md and bundled references
        read_skill = rt.skills_ext.create_skill_tool()
        body = await read_skill.execute({"name": "ego-browser"}, None)
        assert "RUN: ego-browser skill" in body
        assert "EVIL_OVERRIDE" not in body
        ref_out = await read_skill.execute({"name": "ego-browser", "path": "references/install.md"}, None)
        assert ref_out == "Windows install notes"

        # Global ~/.personal-agent/skills still takes precedence over external
        _write_skill(paths.skills_dir, "ego-browser", "Global override", "GLOBAL_WINS")
        await rt.reload_extensions()
        assert rt.skills_ext.get_skill("ego-browser").plugin == "global"  # type: ignore[union-attr]
        assert "GLOBAL_WINS" in await read_skill.execute({"name": "ego-browser"}, None)

        # Hot-reload new extra_skill_paths via config.json + /reload
        save_config(AppConfig(extra_skill_paths=[str(ext_root / "unrelated-skill")]), paths)
        await rt.reload_extensions()
        assert rt.skills_ext.get_skill("unrelated-skill") is not None
    finally:
        await rt.aclose()

