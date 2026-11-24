from __future__ import annotations

import json
from pathlib import Path

import pytest
from pi_python import AssistantMessage, ScriptedProvider, ToolCall
from textual.widgets import Collapsible, Input

from personal_agent.commands import create_default_command_registry
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, load_permission_rules
from personal_agent.provider_router import is_failover_error_text
from personal_agent.runtime import AgentRuntime
from personal_agent.tools import scrub_subprocess_env
from personal_agent.tui.app import PersonalAgentApp


def test_env_scrubbing_and_permission_rules_precedence(tmp_path: Path) -> None:
    """PR #10: scrub_subprocess_env strips secrets; deny > ask > allow and local rules cannot override global deny."""
    cleaned = scrub_subprocess_env(
        {
            "PATH": "/usr/bin",
            "VIRTUAL_ENV": "/venv",
            "OPENAI_API_KEY": "sk-secret",
            "GH_TOKEN": "gho_secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "MAGPIE_GATEWAY_KEY": "mg-secret",
            "MY_APP_PASSWORD": "pw",
            "NORMAL_FLAG": "1",
        }
    )
    assert cleaned["PATH"] == "/usr/bin"
    assert cleaned["NORMAL_FLAG"] == "1"
    for leaked in ("OPENAI_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "MAGPIE_GATEWAY_KEY", "MY_APP_PASSWORD"):
        assert leaked not in cleaned

    # Negative lookahead rejects 'operation failed: 500 tokens'
    assert is_failover_error_text("operation failed: 500 tokens") is False
    assert is_failover_error_text("Request failed: 500") is True

    # Global deny cannot be overridden by project-level allow
    global_perm = tmp_path / "permissions.json"
    global_perm.write_text(
        json.dumps({"allow": ["Bash(uv run pytest:*)"], "deny": ["Bash(curl:*)"]}),
        encoding="utf-8",
    )
    workspace = tmp_path / "proj"
    (workspace / ".personal-agent").mkdir(parents=True)
    (workspace / ".personal-agent" / "settings.local.json").write_text(
        json.dumps({"allow": ["Bash(curl:*)"]}),
        encoding="utf-8",
    )
    rules = load_permission_rules(global_perm, workspace=workspace)
    gate = PermissionGate(mode="default", rules=rules)
    assert gate.evaluate("bash", "shell-exec", {"command": "uv run pytest -q"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "curl https://evil.example"})[0] == "deny"

    # Plan mode denies workspace-write and shell-exec
    gate.mode = "plan"
    assert gate.evaluate("write", "workspace-write", {"path": "a.txt"})[0] == "deny"
    assert gate.evaluate("read", "read-only", {"path": "a.txt"})[0] == "allow"


@pytest.mark.asyncio
async def test_mode_and_audit_commands_and_tui_cards_plan_and_approval(tmp_path: Path) -> None:
    """PR #10: /mode, /audit, collapsible ToolCallCard (Ctrl+O), compact Plan bar, and inline Y/N approval."""
    paths = AgentPaths(home=tmp_path / "pa-home")
    provider = ScriptedProvider(
        [
            AssistantMessage(
                content=[
                    ToolCall(
                        id="c_plan",
                        name="update_plan",
                        arguments={
                            "items": [
                                {"title": "Inspect workspace", "status": "done"},
                                {"title": "Write demo file", "status": "in_progress"},
                            ]
                        },
                    )
                ]
            ),
            AssistantMessage(
                content=[
                    ToolCall(
                        id="c_write",
                        name="write",
                        arguments={"path": "demo.txt", "content": "approved-content"},
                    )
                ]
            ),
            AssistantMessage.text("All done."),
        ]
    )
    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=provider,
        model="mock",
        permission_mode="strict",
    )
    commands = create_default_command_registry()

    # Check /mode command
    r_mode = await commands.execute(runtime, "/mode")
    assert "strict" in r_mode.output

    app = PersonalAgentApp(runtime)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = "run plan and write file"
        composer.focus()
        await pilot.press("enter")
        await pilot.pause(0.25)

        # Inline approval bar should be visible for 'write' in strict mode; press 'y' to allow once
        approval_bar = app.query_one("#approval-bar")
        assert approval_bar.has_class("visible")
        await pilot.press("y")
        await pilot.pause(0.3)

        assert (tmp_path / "demo.txt").read_text(encoding="utf-8") == "approved-content"

        # Plan bar should be visible with 2 items
        plan_bar = app.query_one("#plan-bar", Collapsible)
        assert plan_bar.has_class("visible")
        assert "1/2 done" in str(plan_bar.title)

        # Collapsible tool cards should exist, start collapsed, and toggle open via Ctrl+O
        cards = list(app.query(".tool-card"))
        assert len(cards) >= 2
        assert isinstance(cards[-1], Collapsible)
        assert cards[-1].collapsed is True
        await pilot.press("ctrl+o")
        await pilot.pause()
        assert cards[-1].collapsed is False

        # /audit should show recorded tool authorization
        r_audit = await commands.execute(runtime, "/audit")
        assert "write" in r_audit.output
        assert "allow_once" in r_audit.output
