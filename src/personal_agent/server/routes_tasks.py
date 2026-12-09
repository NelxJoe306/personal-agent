from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..orchestrator.models import InvalidStateTransitionError, TaskStatus
from ..orchestrator.tools import _summarize_task
from ..runtime import AgentRuntime
from .serializers import _json_error, _parse_int_param, _read_json_object

_ACTIVE_TASK_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.PENDING, TaskStatus.PLANNING_DONE, TaskStatus.RUNNING, TaskStatus.VERIFYING}
)


def _serialize_task_item(runtime: AgentRuntime, task: Any) -> dict[str, Any]:
    summary = _summarize_task(task, store=runtime.orchestrator_store)
    summary["goal"] = task.spec.goal
    summary["scope_paths"] = list(task.spec.scope_paths)
    summary["created_at"] = task.created_at
    return summary


def build_task_routes(
    *,
    runtime: AgentRuntime,
    require_auth: Callable[[Request], JSONResponse | None],
) -> list[Route]:
    """Routes for inspecting and resuming background orchestrator coding tasks from the Desktop Tasks panel."""

    async def api_list_tasks(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        raw_status = (request.query_params.get("status") or "").strip()
        try:
            limit = _parse_int_param(request, "limit", 30, min_val=1, max_val=100)
            filter_status = TaskStatus(raw_status) if raw_status else None
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")

        def _fetch() -> dict[str, Any]:
            all_recent = runtime.orchestrator_store.list_tasks(limit=100)
            active_count = sum(1 for t in all_recent if t.status in _ACTIVE_TASK_STATUSES)
            needs_human_count = sum(1 for t in all_recent if t.status == TaskStatus.NEEDS_HUMAN)
            rows = (
                runtime.orchestrator_store.list_tasks(status=filter_status, limit=limit)
                if filter_status is not None
                else all_recent[:limit]
            )
            return {
                "tasks": [_serialize_task_item(runtime, t) for t in rows],
                "active_count": active_count,
                "needs_human_count": needs_human_count,
            }

        payload = await asyncio.to_thread(_fetch)
        return JSONResponse(payload)

    async def api_resume_task(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        task_id = request.path_params["task_id"].strip()
        try:
            body = await _read_json_object(request)
            guidance = str(body.get("guidance") or body.get("note") or "").strip()
            extra_raw = body.get("extra_attempts", 1)
            if isinstance(extra_raw, bool) or not isinstance(extra_raw, int) or not (1 <= extra_raw <= 5):
                raise ValueError("extra_attempts must be an integer between 1 and 5.")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")

        def _resume() -> dict[str, Any]:
            resumed = runtime.orchestrator_store.resume_task(
                task_id,
                note=guidance,
                extra_attempts=extra_raw,
            )
            return _serialize_task_item(runtime, resumed)

        try:
            item = await asyncio.to_thread(_resume)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except (ValueError, InvalidStateTransitionError) as exc:
            return _json_error(400, str(exc), code="bad_request")

        runtime._on_orchestrator_task_ready(task_id)
        return JSONResponse({"task": item})

    return [
        Route("/api/tasks", api_list_tasks, methods=["GET"]),
        Route("/api/tasks/{task_id}/resume", api_resume_task, methods=["POST"]),
    ]
