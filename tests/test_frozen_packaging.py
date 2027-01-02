from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from personal_agent.orchestrator.executor import SubprocessCodingExecutor
from personal_agent.orchestrator.worktree import WorktreeHandle


def _make_handle(tmp_path: Path) -> WorktreeHandle:
    return WorktreeHandle(
        task_id="task_demo",
        run_id="run_demo",
        attempt=1,
        path=tmp_path,
        branch="pa/task_demo/attempt-1",
        base_ref="HEAD",
        base_commit="0" * 40,
    )


def test_executor_build_command_handles_frozen_and_normal_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle = _make_handle(tmp_path)

    # Normal Python environment invokes `-m personal_agent.cli`
    monkeypatch.delattr(sys, "frozen", raising=False)
    normal_exec = SubprocessCodingExecutor()
    normal_cmd = normal_exec.build_command(handle, emit_events=False)
    assert normal_cmd[:3] == [sys.executable, "-m", "personal_agent.cli"]

    # Frozen PyInstaller binary invokes itself directly without `-m`
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen_exec = SubprocessCodingExecutor()
    frozen_cmd = frozen_exec.build_command(handle, emit_events=True)
    assert frozen_cmd[0] == sys.executable
    assert "-m" not in frozen_cmd
    assert "--print" in frozen_cmd
    assert "--emit-events" in frozen_cmd


def test_cli_import_does_not_eagerly_load_textual_tui() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, personal_agent.cli; assert 'personal_agent.tui' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
