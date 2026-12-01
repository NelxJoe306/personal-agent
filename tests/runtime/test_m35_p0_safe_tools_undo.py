from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pi_python import AssistantMessage, CancelToken, ModelEvent, ModelRequest, ScriptedProvider

from personal_agent import tools as workspace_tools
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


def test_unbalanced_quotes_and_wrapper_variants_do_not_bypass_hard_deny() -> None:
    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(allow=("bash",)),
        headless_allow_shell=True,
    )
    must_deny = [
        "sudo whoami '",
        "cat ~/.ssh/id_rsa '",
        "git push -fu origin main",
        "bash -lc 'sudo whoami'",
        "env FOO=1 sudo whoami",
    ]
    for cmd in must_deny:
        dec, _reason = gate.evaluate("bash", "shell-exec", {"command": cmd})
        assert dec == "deny", f"Expected hard deny for: {cmd}"

    # git cat-file and git grep must require approval even with a broad allow rule
    assert gate.evaluate("bash", "shell-exec", {"command": "git cat-file -p HEAD:README.md"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "git grep secret"})[0] == "ask"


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

    # Regression: 'dir/**/*.ext' must match files directly inside 'dir/' (zero intermediate dirs)
    nested_glob = str(asyncio.run(tools["glob"].execute({"pattern": "src/**/*.py"}, None)))
    assert "src/app.py" in nested_glob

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


@pytest.mark.parametrize("command", [
    "git show HEAD:.env",
    "git log -p -- .env",
    "git diff HEAD~1 -- .env",
    "bash -c 'sudo true'",
    "git push origin +main",
])
def test_shell_hard_deny_blocks_sensitive_history_and_direct_wrappers(command: str) -> None:
    gate = PermissionGate(rules=PermissionRules(allow=("bash",)), headless_allow_shell=True)
    assert gate.evaluate("bash", "shell-exec", {"command": command})[0] == "deny"


@pytest.mark.asyncio
async def test_secret_path_updates_allow_public_ssh_key(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        (rt.cwd / ".kube").mkdir()
        (rt.cwd / ".ssh").mkdir()
        files = {t.name: t for t in rt._tools}
        for path in (".envrc", ".git-credentials", ".kube/config"):
            (rt.cwd / path).write_text("synthetic-marker", encoding="utf-8")
            with pytest.raises(PermissionError):
                await files["read"].execute({"path": path}, None)
        (rt.cwd / ".ssh" / "id_rsa.pub").write_text("public-key", encoding="utf-8")
        assert "public-key" in str(await files["read"].execute({"path": ".ssh/id_rsa.pub"}, None))
        out = await files["grep"].execute({"pattern": "synthetic.marker"}, None)
        assert str(out).startswith("No matches")
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_undo_preserves_manual_changes_and_keeps_entry(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        file = rt.cwd / "source.txt"
        file.write_text("initial", encoding="utf-8")
        write = next(t for t in rt._tools if t.name == "write")
        await write.execute({"path": file.name, "content": "agent"}, None)
        file.write_text("manual", encoding="utf-8")
        registry = create_default_command_registry()
        assert (await registry.execute(rt, "/undo")).is_error
        assert file.read_text(encoding="utf-8") == "manual"
        assert rt.undo_stack.depth == 1
        file.write_text("agent", encoding="utf-8")
        assert not (await registry.execute(rt, "/undo")).is_error
        assert file.read_text(encoding="utf-8") == "initial"
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_failed_write_leaves_no_undo_record(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        (rt.cwd / "directory").mkdir()
        write = next(t for t in rt._tools if t.name == "write")
        with pytest.raises(OSError):
            await write.execute({"path": "directory", "content": "data"}, None)
        assert rt.undo_stack.depth == 0
        assert (rt.cwd / "directory").is_dir()
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_undo_preserves_edits_to_agent_created_file(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        source = rt.cwd / "new.txt"
        write = next(t for t in rt._tools if t.name == "write")
        await write.execute({"path": source.name, "content": "created"}, None)
        source.write_text("manual", encoding="utf-8")
        assert (await create_default_command_registry().execute(rt, "/undo")).is_error
        assert source.read_text(encoding="utf-8") == "manual"
        assert rt.undo_stack.depth == 1
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_failed_overwrite_keeps_original_and_discards_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_runtime(tmp_path)
    source = rt.cwd / "source.txt"
    source.write_text("before", encoding="utf-8")
    write = next(t for t in rt._tools if t.name == "write")
    replace = workspace_tools.os.replace

    def fail_workspace_replace(staging: Path, target: Path) -> None:
        if target == source:
            raise OSError("fake workspace replace failure")
        replace(staging, target)

    monkeypatch.setattr(workspace_tools.os, "replace", fail_workspace_replace)
    try:
        with pytest.raises(OSError, match="fake workspace replace"):
            await write.execute({"path": source.name, "content": "after"}, None)
        assert source.read_text(encoding="utf-8") == "before"
        assert rt.undo_stack.depth == 0
        assert not any(p.is_file() for p in (rt.blobs.root / "undo").rglob("*"))
        assert list(rt.cwd.iterdir()) == [source]
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_write_and_edit_large_files_without_undo_snapshot(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        large = "a" * (rt.blobs.max_bytes + 1)
        (rt.cwd / "write.txt").write_text(large, encoding="utf-8")
        (rt.cwd / "edit.txt").write_text(large + "marker", encoding="utf-8")
        files = {t.name: t for t in rt._tools}
        out = await files["write"].execute({"path": "write.txt", "content": "updated"}, None)
        assert "undo" in str(out).lower()
        out = await files["edit"].execute({"path": "edit.txt", "old_text": "marker", "new_text": "updated"}, None)
        assert "undo" in str(out).lower()
        assert (rt.cwd / "edit.txt").read_text(encoding="utf-8").endswith("updated")
        assert rt.undo_stack.depth == 0
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_switch_session_removes_only_its_undo_blobs(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    try:
        source = rt.cwd / "source.txt"
        source.write_text("before", encoding="utf-8")
        attached = rt.blobs.put_bytes(b"keep", namespace="files")
        write = next(t for t in rt._tools if t.name == "write")
        await write.execute({"path": source.name, "content": "after"}, None)
        assert any(p.is_file() for p in (rt.blobs.root / "undo").rglob("*"))
        await rt.new_session()
        assert not any(p.is_file() for p in (rt.blobs.root / "undo").rglob("*"))
        assert rt.blobs.exists(attached.object_key)
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_git_content_requires_interactive_approval() -> None:
    gate = PermissionGate(rules=PermissionRules(allow=("bash",)), headless_allow_shell=True)
    assert gate.evaluate("bash", "shell-exec", {"command": "git status --short"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "git log --oneline -5"})[0] == "allow"
    with pytest.raises(PermissionError, match="no interactive approver"):
        await gate.authorize("bash", "shell-exec", {"command": "git diff"})


@pytest.mark.asyncio
async def test_grep_timeout_keeps_event_loop_responsive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_runtime(tmp_path)
    try:
        (rt.cwd / "long.txt").write_text("a" * 40 + "!", encoding="utf-8")
        grep = next(t for t in rt._tools if t.name == "grep")
        monkeypatch.setattr(workspace_tools, "GREP_TIMEOUT_SECONDS", 1.0)
        pending = asyncio.create_task(grep.execute({"pattern": "^(a+)+$"}, None))
        await asyncio.sleep(0.05)
        assert not pending.done()
        assert "timed out" in str(await asyncio.wait_for(pending, timeout=4))
        monkeypatch.setattr(workspace_tools, "GREP_TIMEOUT_SECONDS", 3.0)
        assert "long.txt:1:" in str(await grep.execute({"pattern": "^a+"}, None))
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_grep_reports_file_scan_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_runtime(tmp_path)
    try:
        monkeypatch.setattr(workspace_tools, "MAX_GREP_FILES", 2)
        for name in ("a.txt", "b.txt", "c.txt"):
            (rt.cwd / name).write_text("marker", encoding="utf-8")
        grep = next(t for t in rt._tools if t.name == "grep")
        out = str(await grep.execute({"pattern": "marker"}, None))
        assert "a.txt:1:" in out
        assert "b.txt:1:" in out
        assert "c.txt:1:" not in out
        assert "2-file limit" in out
        assert "c.txt:1:" in str(await grep.execute({"pattern": "marker", "path": "c.txt"}, None))
    finally:
        await rt.aclose()
