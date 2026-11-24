from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from pi_python import Agent, ScriptedProvider, ToolInvocation

from personal_agent.tools import create_coding_tools


@pytest.mark.asyncio
async def test_coding_tools_workspace_sandbox(tmp_path: Path) -> None:
    tools = create_coding_tools(tmp_path)
    assert {t.name for t in tools} == {"read", "glob", "grep", "write", "edit", "bash"}

    async with Agent(provider=ScriptedProvider([]), tools=tools) as agent:
        res_write = await agent.execute_tools(
            [ToolInvocation("write", {"path": "hello.txt", "content": "line1\nline2\n"})],
            source="test",
        )
        assert res_write.tool_outcomes[0].execution_status == "succeeded"

        res_read = await agent.execute_tools(
            [ToolInvocation("read", {"path": "hello.txt"})],
            source="test",
        )
        read_text = res_read.tool_outcomes[0].result.content[0].text
        assert "1: line1" in read_text
        assert "2: line2" in read_text

        res_edit = await agent.execute_tools(
            [ToolInvocation("edit", {"path": "hello.txt", "old_text": "line2", "new_text": "line2-updated"})],
            source="test",
        )
        assert res_edit.tool_outcomes[0].execution_status == "succeeded"
        assert "line2-updated" in (tmp_path / "hello.txt").read_text(encoding="utf-8")

        res_escape = await agent.execute_tools(
            [ToolInvocation("write", {"path": "../outside.txt", "content": "nope"})],
            source="test",
        )
        assert res_escape.tool_outcomes[0].execution_status == "failed"

        res_bash = await agent.execute_tools(
            [ToolInvocation("bash", {"command": "echo personal-agent-ok"})],
            source="test",
        )
        bash_text = res_bash.tool_outcomes[0].result.content[0].text
        assert "exit_code=0" in bash_text
        assert "personal-agent-ok" in bash_text



@pytest.mark.asyncio
async def test_shell_timeout_terminates_child_after_parent_exits(tmp_path: Path) -> None:
    marker = tmp_path / "child-finished"
    started = tmp_path / "child-started"
    executable = getattr(sys, "_base_executable", sys.executable)
    child = (
        "from pathlib import Path; import time; "
        f"Path({str(started)!r}).touch(); time.sleep(2.0); Path({str(marker)!r}).touch()"
    )
    script = tmp_path / "fixture.py"
    script.write_text(
        f"import subprocess\nsubprocess.Popen([{executable!r}, '-c', {child!r}])\n",
        encoding="utf-8",
    )
    args = [executable, str(script)]
    command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    bash = next(tool for tool in create_coding_tools(tmp_path) if tool.name == "bash")
    assert await bash(command, timeout_seconds=1) == "exit_code=timeout (1s)"
    assert started.exists()
    await asyncio.sleep(2.0)
    assert not marker.exists()
