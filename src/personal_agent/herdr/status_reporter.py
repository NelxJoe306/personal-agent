from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from typing import Literal

HerdrAgentState = Literal["idle", "working", "blocked", "done"]

_STRONG_TASKS: set[asyncio.Task[bool]] = set()


def is_inside_herdr() -> bool:
    """Return True iff the current process runs inside a Herdr-managed terminal pane."""
    return os.environ.get("HERDR_ENV") == "1" and bool(os.environ.get("HERDR_PANE_ID", "").strip())


async def report_herdr_agent_state(state: HerdrAgentState) -> bool:
    """Best-effort reverse status reporter for running `personal-agent` inside Herdr.

    Strictly a zero-overhead no-op when `HERDR_ENV=1` / `HERDR_PANE_ID` are absent.
    """
    if not is_inside_herdr():
        return False
    pane_id = os.environ.get("HERDR_PANE_ID", "").strip()
    herdr_bin = os.environ.get("HERDR_BIN_PATH", "").strip() or shutil.which("herdr")
    if not pane_id or not herdr_bin:
        return False

    argv = [
        herdr_bin,
        "pane",
        "report-agent",
        pane_id,
        "--source",
        "personal-agent",
        "--agent",
        "personal-agent",
        "--state",
        state,
    ]
    kwargs: dict[str, object] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.DEVNULL,
        "stderr": asyncio.subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = await asyncio.create_subprocess_exec(*argv, **kwargs)  # type: ignore[arg-type]
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return False
        return proc.returncode == 0
    except Exception:
        return False


def schedule_herdr_state_report(state: HerdrAgentState) -> None:
    """Fire-and-forget state update; returns immediately when not inside Herdr."""
    if not is_inside_herdr():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(report_herdr_agent_state(state))
    _STRONG_TASKS.add(task)
    task.add_done_callback(_STRONG_TASKS.discard)
