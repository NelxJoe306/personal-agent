from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from rich.markup import render as render_rich_markup

from personal_agent.browser import BrowserRegistry, EgoLiteBrowserAdapter
from personal_agent.commands import create_default_command_registry
from personal_agent.config import load_config
from personal_agent.permissions import PermissionGate, PermissionRules


def _make_fake_ego_install(root: Path) -> tuple[Path, Path]:
    """Create a realistic isolated Ego Lite install layout with binary + ego-skills/ego-browser/SKILL.md."""
    app_ver = root / "ego_lite" / "0.6.4.22"
    skill_dir = app_ver / "ego-skills" / "ego-browser"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: ego-browser\ndescription: Ego Lite browser automation\n---\n\nRun `ego-browser skill`.\n",
        encoding="utf-8",
    )
    exe_name = "ego-browser.exe" if sys.platform == "win32" else "ego-browser"
    exe_path = app_ver / exe_name
    exe_path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    return app_ver, exe_path


async def test_browser_adapter_probe_connect_disconnect_and_role_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_runtime: Any,
    agent_paths: Any,
) -> None:
    isolated_home = tmp_path / "clean_home"
    isolated_home.mkdir()
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(isolated_home / "AppData" / "Local"))

    reg = BrowserRegistry()
    reg.register(EgoLiteBrowserAdapter(home_dir=isolated_home))

    rt = make_runtime(
        paths=agent_paths,
        permission_mode="turbo",
        allow_shell=True,
        browser_registry=reg,
    )

    # 1. Not installed -> status guides user to install & paste path; system prompt reflects unconnected state
    assert "Browser: not connected" in rt.effective_system_prompt()
    assert "https://lite.ego.app/" in rt.effective_system_prompt()
    tools = {t.name: t for t in rt._tools}
    assert "manage_browser" in tools

    status_before = json.loads(await tools["manage_browser"].execute({"action": "status"}, None))
    assert status_before["installed"] is False
    assert status_before["connected"] is False
    assert status_before["install_url"] == "https://lite.ego.app/"

    # 2. User installs Ego Lite and pastes a quoted executable path -> auto-resolves skill + binary in place!
    app_ver, exe_path = _make_fake_ego_install(tmp_path / "external_apps")
    connected = json.loads(
        await tools["manage_browser"].execute(
            {"action": "connect", "path": f'"{exe_path}"'},
            None,
        )
    )
    assert connected["status"] == "connected"
    assert connected["connected"] is True
    assert Path(connected["skill_path"]).resolve() == (app_ver / "ego-skills" / "ego-browser").resolve()
    assert Path(connected["binary_path"]).resolve() == exe_path.resolve()

    # Original files stayed in place (NOT copied into ~/.personal-agent/skills)
    assert not (agent_paths.skills_dir / "ego-browser").exists()
    # Config persisted + PATH updated immediately for current process + skill loaded
    disk_cfg = load_config(agent_paths)
    assert disk_cfg.browser is not None and disk_cfg.browser.adapter == "ego_lite"
    assert str(app_ver) in os.environ.get("PATH", "")
    assert rt.skills_ext.get_skill("ego-browser") is not None
    assert "Browser: ego_lite (connected" in rt.effective_system_prompt()

    # Verify /skills renders `[external]` cleanly without Rich eating the brackets
    cmds = create_default_command_registry()
    skills_res = await cmds.execute(rt, "/skills")
    assert "[external]" in render_rich_markup(skills_res.output).plain

    # 3. Disconnect detaches config & unloads skill WITHOUT deleting installed app
    disconnected = json.loads(await tools["manage_browser"].execute({"action": "disconnect"}, None))
    assert disconnected["status"] == "disconnected"
    assert load_config(agent_paths).browser is None
    assert rt.skills_ext.get_skill("ego-browser") is None
    assert exe_path.is_file()

    # 4. Role isolation: manage_browser MUST NOT appear in plan, verifier, router, or coding_worker
    rt.set_permission_mode("plan")
    assert "manage_browser" not in {t.name for t in rt._assemble_builtin_tools()}
    rt.set_permission_mode("turbo")
    for role in ("verifier", "router", "coding_worker"):
        assert "manage_browser" not in {t.name for t in rt._assemble_builtin_tools(role=role)}


@pytest.mark.parametrize(
    "priv_cmd",
    [
        "sudo ls",
        "su - root",
        "doas whoami",
        "pkexec id",
        "gsudo dir",
        "runas /user:Administrator cmd",
        "Start-Process powershell -Verb RunAs",
        "net user hacker Pass123! /add",
        "net localgroup administrators hacker /add",
        r"reg delete HKLM\Software\Test /f",
        "bcdedit /set testsigning on",
        "sc delete wuauserv",
        "chmod u+s /tmp/helper",
        "chmod 4755 /tmp/helper",
        "bash -lc 'sudo whoami'",
        "echo ok && sudo rm -rf /tmp/x",
    ],
)
def test_turbo_mode_hard_denies_all_privilege_escalation(priv_cmd: str) -> None:
    gate = PermissionGate(mode="turbo")
    decision, reason = gate.evaluate("bash", "shell-exec", {"command": priv_cmd})
    assert decision == "deny", f"turbo mode MUST hard-deny '{priv_cmd}', got {decision} ({reason})"


def test_turbo_mode_allows_normal_tools_keeps_mail_ask_and_l3_deny() -> None:
    gate = PermissionGate(
        mode="turbo",
        rules=PermissionRules(deny=("bash(curl*evil*)",), ask=("bash(deploy*)",)),
    )

    # Normal shell, compound commands, writes, web_fetch, MCP, orchestrator, browser-config -> allow
    assert gate.evaluate("bash", "shell-exec", {"command": "pytest -q && git status"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "ego-browser skill"})[0] == "allow"
    assert gate.evaluate("write", "workspace-write", {"path": "app.py"})[0] == "allow"
    assert gate.evaluate("web_fetch", "web-fetch", {"url": "https://example.com"})[0] == "allow"
    assert gate.evaluate("coros_list", "mcp", {})[0] == "allow"
    assert gate.evaluate("dispatch_coding_task", "orchestrator-write", {"title": "Fix"})[0] == "allow"
    assert gate.evaluate("manage_browser", "browser-config", {"action": "connect", "path": "x"})[0] == "allow"

    # Outbound email & mailbox mutations STILL require explicit [Y]/[N] confirmation
    assert gate.evaluate("send_email", "mail-send", {"to": "a@b.com"})[0] == "ask"
    assert gate.evaluate("reply_email", "mail-send", {"to": "a@b.com"})[0] == "ask"
    assert gate.evaluate("manage_mail_account", "mail-config", {"action": "set"})[0] == "ask"

    # Explicit user rules.ask and rules.deny + L3 secrets & catastrophic shell still enforced
    assert gate.evaluate("bash", "shell-exec", {"command": "deploy prod"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "curl https://evil.example"})[0] == "deny"
    assert gate.evaluate("read", "read-only", {"path": ".env"})[0] == "deny"
    assert gate.evaluate("read", "read-only", {"path": "mail_secrets.json"})[0] == "deny"
    assert gate.evaluate("bash", "shell-exec", {"command": "rm -rf /"})[0] == "deny"
    assert gate.evaluate("bash", "shell-exec", {"command": "git push --force origin main"})[0] == "deny"


async def test_mode_slash_command_persists_turbo_across_restarts(
    make_runtime: Any,
    agent_paths: Any,
) -> None:
    cmds = create_default_command_registry()
    rt1 = make_runtime(paths=agent_paths)
    assert rt1.permissions.mode == "default"

    res = await cmds.execute(rt1, "/mode turbo")
    assert not res.is_error and "turbo" in res.output
    assert rt1.permissions.mode == "turbo"
    assert load_config(agent_paths).permission_mode == "turbo"

    # Fresh runtime loads persisted turbo mode automatically
    rt2 = make_runtime(paths=agent_paths)
    assert rt2.permissions.mode == "turbo"
    assert "Permission Mode: turbo" in rt2.effective_system_prompt()
