from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pi_python import tool

from ..permissions import PermissionGate, _is_hard_denied_shell
from .models import (
    AcceptanceCheck,
    AcceptanceCriteria,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from .store import OrchestratorStore


def _summarize_task(task: TaskRecord, *, store: OrchestratorStore) -> dict[str, Any]:
    """Return a compact structured summary for the parent agent (never dumps raw child logs)."""
    runs = store.list_runs(task.id)
    latest_run = runs[-1] if runs else None
    summary: dict[str, Any] = {
        "task_id": task.id,
        "title": task.spec.title,
        "status": task.status.value,
        "attempts": f"{task.attempt_count}/{task.max_attempts}",
        "updated_at": task.updated_at,
    }
    if latest_run is not None:
        summary["latest_run"] = {
            "run_id": latest_run.id,
            "attempt": latest_run.attempt,
            "status": latest_run.status.value,
            "branch": latest_run.branch,
            "artifacts_hash": latest_run.artifacts_hash,
            "error": latest_run.error,
        }
    if task.verdict is not None:
        summary["verdict"] = {
            "passed": task.verdict.passed,
            "failed_checks": list(task.verdict.failed_checks),
            "summary": task.verdict.summary,
            "artifacts_hash": task.verdict.artifacts_hash,
        }
    if task.receipt is not None:
        summary["receipt"] = {
            "kind": task.receipt.kind,
            "ref": task.receipt.ref,
            "artifacts_hash": task.receipt.artifacts_hash,
            "delivered_at": task.receipt.delivered_at,
        }
    if task.rework_feedback is not None and task.status != TaskStatus.DONE:
        summary["rework_feedback"] = {
            "attempt": task.rework_feedback.attempt,
            "failed_checks": list(task.rework_feedback.failed_checks),
            "summary": task.rework_feedback.verifier_summary,
        }
    return summary


def create_orchestrator_tools(
    store: OrchestratorStore,
    *,
    repo_root: Path,
    permission_gate: PermissionGate | None = None,
    on_task_ready: Callable[[str], None] | None = None,
) -> list[Any]:
    """Create parent-agent-only Multi-Agent orchestration tools (excluded from coding_worker/verifier)."""
    resolved_repo = str(repo_root.resolve())

    @tool
    async def dispatch_coding_task(
        title: str,
        goal: str,
        checks: list[dict[str, Any]] | None = None,
        scope_paths: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        base_ref: str = "HEAD",
        max_attempts: int = 3,
        constraints: list[str] | None = None,
    ) -> str:
        """Dispatch a well-scoped, independently verifiable coding task to a background Coding Agent in an isolated git worktree.

        Use for multi-step or parallelizable code edits requiring worktree isolation, deterministic verification, and patch delivery.
        For parallel read-only research, review, or lightweight reasoning tasks without code edits, use `run_subagents` instead.
        Live subagent thinking & tool progress stream directly to the user's TUI as numbered collapsible cards (Subagent #1, #2, ...).
        Requires at least one deterministic check (`[{"name": "pytest", "command": "pytest -q"}]`) or `required_artifacts`.
        """
        parsed_checks = tuple(
            AcceptanceCheck(
                name=str(c.get("name", "")),
                command=str(c.get("command", "")),
                timeout_seconds=int(c.get("timeout_seconds", 120)),
            )
            for c in (checks or [])
        )
        for chk in parsed_checks:
            denied_reason = _is_hard_denied_shell(chk.command)
            if denied_reason is not None:
                raise PermissionError(
                    f"Acceptance check '{chk.name}' denied ({denied_reason}): {chk.command}"
                )
        spec = TaskSpec(
            title=title,
            goal=goal,
            repo_path=resolved_repo,
            base_ref=base_ref,
            scope_paths=tuple(scope_paths or ()),
            max_attempts=max_attempts,
            constraints=tuple(constraints or ()),
        )
        acceptance = AcceptanceCriteria(
            checks=parsed_checks,
            required_artifacts=tuple(required_artifacts or ()),
        )
        if permission_gate is not None:
            await permission_gate.authorize(
                "dispatch_coding_task",
                "orchestrator-write",
                {
                    "title": spec.title,
                    "scope_paths": list(spec.scope_paths),
                    "checks": [f"{c.name}: {c.command}" for c in acceptance.checks],
                },
            )

        def _create_and_summarize() -> tuple[str, dict[str, Any]]:
            created = store.create_task(spec, acceptance, auto_plan_done=True)
            return created.id, _summarize_task(created, store=store)

        task_id, summary = await asyncio.to_thread(_create_and_summarize)
        if on_task_ready is not None:
            on_task_ready(task_id)
        return json.dumps(summary, ensure_ascii=False, indent=2)

    @tool
    async def get_task_status(task_id: str) -> str:
        """Get compact structured status, verdict, and delivery receipt for a dispatched background task."""
        if permission_gate is not None:
            await permission_gate.authorize("get_task_status", "read-only", {"task_id": task_id})

        def _fetch() -> dict[str, Any] | None:
            task = store.get_task(task_id.strip())
            return _summarize_task(task, store=store) if task is not None else None

        summary = await asyncio.to_thread(_fetch)
        if summary is None:
            raise KeyError(f"Background task not found: {task_id}")
        return json.dumps(summary, ensure_ascii=False, indent=2)

    @tool
    async def list_tasks(status: str = "", limit: int = 10) -> str:
        """List recent background orchestrator tasks with compact status summaries."""
        if permission_gate is not None:
            await permission_gate.authorize("list_tasks", "read-only", {"status": status})
        filter_status = TaskStatus(status.strip()) if status.strip() else None

        def _fetch_all() -> list[dict[str, Any]]:
            tasks = store.list_tasks(status=filter_status, limit=max(1, min(limit, 50)))
            return [_summarize_task(t, store=store) for t in tasks]

        rows = await asyncio.to_thread(_fetch_all)
        if not rows:
            return "No background tasks found."
        return json.dumps(rows, ensure_ascii=False, indent=2)

    @tool
    async def resume_task(task_id: str, guidance: str = "", extra_attempts: int = 1) -> str:
        """Resume a background task currently in `needs_human` state with optional human guidance and extra attempt quota (1..5)."""
        if isinstance(extra_attempts, bool) or not isinstance(extra_attempts, int) or not (1 <= extra_attempts <= 5):
            raise ValueError("extra_attempts must be an integer between 1 and 5")
        if permission_gate is not None:
            await permission_gate.authorize(
                "resume_task",
                "orchestrator-write",
                {"task_id": task_id, "extra_attempts": extra_attempts, "guidance": guidance[:120]},
            )

        def _resume_and_summarize() -> tuple[str, dict[str, Any]]:
            resumed = store.resume_task(
                task_id.strip(),
                note=guidance,
                extra_attempts=extra_attempts,
            )
            return resumed.id, _summarize_task(resumed, store=store)

        resumed_id, summary = await asyncio.to_thread(_resume_and_summarize)
        if on_task_ready is not None:
            on_task_ready(resumed_id)
        return json.dumps(summary, ensure_ascii=False, indent=2)

    setattr(dispatch_coding_task, "permission_tier", "orchestrator-write")
    setattr(get_task_status, "permission_tier", "read-only")
    setattr(list_tasks, "permission_tier", "read-only")
    setattr(resume_task, "permission_tier", "orchestrator-write")

    return [dispatch_coding_task, get_task_status, list_tasks, resume_task]
