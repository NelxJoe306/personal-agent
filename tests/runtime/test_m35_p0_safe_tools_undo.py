from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pi_python import AssistantMessage, CancelToken, ModelEvent, ModelRequest, ScriptedProvider

from personal_agent.commands import create_default_command_registry
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules
from personal_agent.runtime import AgentRuntime


class _FakeProvider:
    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
        inner = ScriptedProvider([AssistantMessage.text("ok")])
        async for ev in inner.stream(request, cancel):
            yield ev


def _make_runtime(tmp_path: Path, *, allow_shell: bool = True) -> AgentRuntime:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return AgentRuntime(
        cwd=ws,
        paths=AgentPaths(home=tmp_path / "home"),
        provider=_FakeProvider(),
        model="mock",
        allow_shell=allow_shell,
    )


def test_resolve_before_auth_blocks_traversal_to_sensitive_files(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    (rt.cwd / "sub").mkdir()
    (rt.cwd / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (rt.cwd / ".env.example").write_text("SECRET=placeholder\n", encoding="utf-8")
    (rt.cwd / "sub" / "prod.key").write_text("PRIVATE KEY\n", encoding="utf-8")

    # Even with permissive allow rules, L3 sensitive paths MUST be hard-denied after canonical resolution
    rt.permissions = PermissionGate(mode="default", rules=PermissionRules(allow=("read", "write", "edit")))
    rt._rebuild_agent_tools()
    tools = {t.name: t for t in rt._tools}

    with pytest.raises(PermissionError, match="hard-denied sensitive secret path"):
        asyncio.run(tools["read"].execute({"path": "./sub/../.env"}, None))
    with pytest.raises(PermissionError, match="hard-denied sensitive secret path"):
        asyncio.run(tools["read"].execute({"path": r"sub\..\.env"}, None))
    with pytest.raises(PermissionError, match="hard-denied sensitive secret path"):
        asyncio.run(tools["write"].execute({"path": "sub/prod.key", "content": "x"}, None))

    # .env.example is explicitly allowlisted
    out = asyncio.run(tools["read"].execute({"path": ".env.example"}, None))
    assert "placeholder" in str(out)


def test_l3_hard_deny_shell_privilege_force_push_and_sensitive_dirs() -> None:
    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(allow=("bash",)),
        headless_allow_shell=True,
    )
    blocked = [
        "sudo ls",
        "runas /user:Administrator cmd",
        "git push --force origin main",
        "git push -f",
        "cat ~/.ssh/id_rsa",
        "cat ~/.aws/credentials",
        "ls ~/.personal-agent",
        f"ls {sys.prefix}",
    ]
    for cmd in blocked:
        dec, _reason = gate.evaluate("bash", "shell-exec", {"command": cmd})
        assert dec == "deny", f"Expected hard deny for: {cmd}"


def test_glob_and_grep_skip_ignored_dirs_binaries_and_secrets(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    (rt.cwd / "src").mkdir()
    (rt.cwd / "src" / "app.py").write_text("def greet():\n    return 'TARGET_TOKEN_42'\n", encoding="utf-8")
    (rt.cwd / "src" / "bin.dat").write_bytes(b"\x00\x01TARGET_TOKEN_42\x02")
    (rt.cwd / ".env").write_text("API=TARGET_TOKEN_42\n", encoding="utf-8")
    (rt.cwd / "node_modules").mkdir()
    (rt.cwd / "node_modules" / "pkg.py").write_text("TARGET_TOKEN_42\n", encoding="utf-8")

    tools = {t.name: t for t in rt._tools}
    glob_out = str(asyncio.run(tools["glob"].execute({"pattern": "**/*.py"}, None)))
    assert "src/app.py" in glob_out
    assert "node_modules" not in glob_out
    assert ".env" not in glob_out

    grep_out = str(asyncio.run(tools["grep"].execute({"pattern": "TARGET_TOKEN_42"}, None)))
    assert "src/app.py:2:" in grep_out
    assert ".env" not in grep_out
    assert "bin.dat" not in grep_out
    assert "node_modules" not in grep_out


def test_blob_backed_undo_for_write_and_edit_and_slash_command(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    existing = rt.cwd / "hello.txt"
    existing.write_text("version 1\n", encoding="utf-8")
    tools = {t.name: t for t in rt._tools}
    registry = create_default_command_registry()

    async def _run() -> None:
        # 1. Edit existing file -> /undo restores version 1
        await tools["edit"].execute({"path": "hello.txt", "old_text": "version 1", "new_text": "version 2"}, None)
        assert existing.read_text(encoding="utf-8") == "version 2\n"

        # 2. Write brand-new file -> /undo deletes it
        await tools["write"].execute({"path": "new_file.txt", "content": "brand new"}, None)
        assert (rt.cwd / "new_file.txt").is_file()

        res1 = await registry.execute(rt, "/undo")
        assert not res1.is_error
        assert not (rt.cwd / "new_file.txt").exists()

        res2 = await registry.execute(rt, "/undo")
        assert not res2.is_error
        assert existing.read_text(encoding="utf-8") == "version 1\n"

        # 3. Empty stack reports error gracefully
        res3 = await registry.execute(rt, "/undo")
        assert res3.is_error

        # 4. new_session clears undo stack
        await tools["write"].execute({"path": "temp.txt", "content": "x"}, None)
        assert rt.undo_stack.depth == 1
        await rt.new_session(title="fresh")
        assert rt.undo_stack.depth == 0
        await rt.aclose()

    asyncio.run(_run())


def test_role_based_tool_assembly_and_plan_mode_hides_write_tools(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, allow_shell=True)
    default_names = {t.name for t in rt._tools}
    assert {"read", "glob", "grep", "write", "edit", "bash", "search_ledger", "read_skill"}.issubset(default_names)

    # Plan mode physically removes write, edit, bash, and save_checkpoint
    rt.set_permission_mode("plan")
    plan_names = {t.name for t in rt._tools}
    assert {"read", "glob", "grep", "search_ledger", "read_skill"}.issubset(plan_names)
    assert plan_names.isdisjoint({"write", "edit", "bash", "save_checkpoint"})

    # Switching back to default restores write/edit/bash
    rt.set_permission_mode("default")
    restored_names = {t.name for t in rt._tools}
    assert {"write", "edit", "bash"}.issubset(restored_names)

    # coding_worker role exposes only coding tools (no memory/skill/MCP bloat)
    worker_names = {t.name for t in rt._assemble_tools(role="coding_worker")}
    assert worker_names == {"read", "glob", "grep", "write", "edit", "bash"}
