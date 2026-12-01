from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from pi_python import Agent, AssistantMessage, Event, RunLimits, TextContent, tool

from ..permissions import PermissionGate, redact_audit_text
from ..tools import create_coding_tools
from .models import SubagentEvent, SubagentEventCallback

MAX_SUBAGENTS_PER_CALL = 8
DEFAULT_SUBAGENT_CONCURRENCY = 5
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 50.0
MAX_SUBAGENT_RESULT_CHARS = 2000


def _extract_thinking_text(messages: list[Any]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            content = getattr(msg, "content", None)
            if isinstance(content, list):
                parts = [
                    getattr(b, "thinking", "")
                    for b in content
                    if isinstance(getattr(b, "thinking", None), str) and getattr(b, "thinking", "").strip()
                ]
                if parts:
                    return "\n".join(parts).strip()
    return ""


def _extract_assistant_text(messages: list[Any]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            content = getattr(msg, "content", None)
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                parts = [b.text for b in content if isinstance(b, TextContent) and b.text]
                joined = "".join(parts).strip()
                if joined:
                    return joined
    return ""


def _short_tool_arg(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "pattern", "query", "command", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return redact_audit_text(" ".join(val.split()))[:60]
    return ""


def create_lightweight_subagent_tool(
    *,
    cwd: Path,
    private_dir: Path,
    get_provider_and_model: Callable[[], tuple[Any, Any, str]],
    next_subagent_index: Callable[[], int],
    on_subagent_event: SubagentEventCallback,
    permission_gate: PermissionGate | None = None,
    max_concurrency: int = DEFAULT_SUBAGENT_CONCURRENCY,
    timeout_seconds: float = DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
) -> Any:
    """Create the parent-only `run_subagents` tool for fast, concurrent, read-only/reasoning subagents.

    Unlike `dispatch_coding_task`, lightweight subagents do NOT create git worktrees, do NOT require
    diff/patch delivery or shell acceptance checks, and run concurrently via asyncio.gather while
    streaming live thinking & tool steps directly to the user's TUI as numbered Subagent #N cards.
    """
    sem = asyncio.Semaphore(max(1, max_concurrency))

    def _emit(
        *,
        index: int,
        sub_id: str,
        title: str,
        kind: str,
        text: str = "",
        status: str = "",
    ) -> None:
        try:
            on_subagent_event(
                SubagentEvent(
                    subagent_index=index,
                    task_id=sub_id,
                    run_id=sub_id,
                    attempt=1,
                    title=title,
                    kind=kind,  # type: ignore[arg-type]
                    text=text,
                    status=status,
                )
            )
        except Exception:
            pass

    async def _run_one(
        *,
        index: int,
        title: str,
        prompt_text: str,
        allow_read_tools: bool,
        provider: Any,
        model: Any,
        thinking_level: str,
    ) -> dict[str, Any]:
        sub_id = f"sub_{uuid4().hex[:10]}"
        _emit(index=index, sub_id=sub_id, title=title, kind="started", status="running")

        child_tools: list[Any] = []
        if allow_read_tools:
            # Strictly read-only workspace tools (read/glob/grep), inheriting parent deny/ask rules & audit callback.
            readonly_gate = PermissionGate(
                mode="default",
                rules=permission_gate.rules if permission_gate is not None else PermissionGate().rules,
                audit_callback=permission_gate.audit_callback if permission_gate is not None else None,
            )
            all_coding = create_coding_tools(cwd, private_dir=private_dir, permission_gate=readonly_gate)
            child_tools = [t for t in all_coding if getattr(t, "permission_tier", "") == "read-only"]

        child_system = (
            f"You are Subagent #{index} ({title}), an isolated lightweight read-only subagent.\n"
            f"- Workspace: {cwd}\n"
            "- Focus strictly on the assigned prompt. You have no access to the parent conversation.\n"
            "- Your thinking and tool steps stream live to the user's TUI card; return a concise, direct final answer."
        )
        streamed_thinking = False
        child: Agent | None = None

        def _on_child_event(ev: Event) -> None:
            nonlocal streamed_thinking
            if ev.type == "message_update":
                if ev.data.get("delta_type") == "thinking_delta":
                    delta = str(ev.data.get("delta", ""))
                    if delta:
                        streamed_thinking = True
                        _emit(index=index, sub_id=sub_id, title=title, kind="thinking_delta", text=delta)
            elif ev.type == "tool_execution_start":
                name = str(ev.data.get("tool_name") or ev.data.get("name") or "tool")
                args = ev.data.get("arguments") if "arguments" in ev.data else ev.data.get("args")
                short = _short_tool_arg(args)
                label = f"{name}({short})" if short else name
                _emit(index=index, sub_id=sub_id, title=title, kind="tool_start", text=label)
            elif ev.type == "tool_execution_end":
                name = str(ev.data.get("tool_name") or ev.data.get("name") or "tool")
                res = ev.data.get("result") or {}
                is_err = bool(ev.data.get("is_error") or (isinstance(res, dict) and res.get("is_error")))
                _emit(
                    index=index,
                    sub_id=sub_id,
                    title=title,
                    kind="tool_end",
                    text=name,
                    status="error" if is_err else "ok",
                )

        try:
            async with sem:
                async with asyncio.timeout(max(1.0, timeout_seconds)):
                    child = Agent(
                        provider=provider,
                        model=model,
                        system_prompt=child_system,
                        thinking_level=None if thinking_level == "off" else thinking_level,
                        tools=child_tools,
                        limits=RunLimits(
                            max_model_requests=8,
                            max_tool_calls=16,
                            run_timeout=max(1.0, timeout_seconds),
                            cleanup_timeout=3.0,
                        ),
                    )
                    child.subscribe(_on_child_event)
                    result = await child.prompt(prompt_text)
                    messages = getattr(result, "messages", None) or []
                    if not streamed_thinking:
                        fallback_thinking = _extract_thinking_text(messages)
                        if fallback_thinking:
                            _emit(
                                index=index,
                                sub_id=sub_id,
                                title=title,
                                kind="thinking_delta",
                                text=fallback_thinking,
                            )
                    final_text = _extract_assistant_text(messages)
                    if len(final_text) > MAX_SUBAGENT_RESULT_CHARS:
                        final_text = final_text[:MAX_SUBAGENT_RESULT_CHARS] + "... [truncated]"
                    ok = getattr(result, "status", "completed") == "completed"
                    status = "done" if ok else "failed"
                    err_detail = "; ".join(str(e) for e in (getattr(result, "errors", None) or []))
                    summary_text = final_text or err_detail or f"status={status}"
                    _emit(
                        index=index,
                        sub_id=sub_id,
                        title=title,
                        kind="finished",
                        text=summary_text[:300],
                        status=status,
                    )
                    return {
                        "subagent": index,
                        "title": title,
                        "status": status,
                        "result": summary_text,
                    }
        except TimeoutError:
            err_msg = f"Subagent timed out after {timeout_seconds:.1f}s"
            _emit(
                index=index,
                sub_id=sub_id,
                title=title,
                kind="finished",
                text=err_msg,
                status="failed",
            )
            return {
                "subagent": index,
                "title": title,
                "status": "failed",
                "result": err_msg,
            }
        except asyncio.CancelledError:
            _emit(
                index=index,
                sub_id=sub_id,
                title=title,
                kind="finished",
                text="Cancelled",
                status="cancelled",
            )
            raise
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            _emit(
                index=index,
                sub_id=sub_id,
                title=title,
                kind="finished",
                text=err_msg[:300],
                status="failed",
            )
            return {
                "subagent": index,
                "title": title,
                "status": "failed",
                "result": err_msg,
            }
        finally:
            if child is not None:
                try:
                    await child.aclose()
                except Exception:
                    pass

    @tool
    async def run_subagents(
        tasks: list[dict[str, Any]],
        allow_read_tools: bool = True,
    ) -> str:
        """Run 1-8 lightweight, isolated subagents concurrently for parallel research, review, analysis, or reasoning.

        No git worktree, diff, or shell checks required. Each subagent runs in an isolated context with optional
        read-only workspace tools (read/glob/grep), streams its live thinking & steps directly to the user's TUI
        as numbered collapsible cards (Subagent #1, #2, ...), and returns only a compact final summary here.

        Args:
            tasks: List of {"title": str, "prompt": str} objects (1 to 8 tasks).
            allow_read_tools: Whether subagents may use read-only workspace tools (read/glob/grep). Defaults to True.
        """
        if not isinstance(tasks, list) or not tasks:
            raise ValueError("run_subagents requires a non-empty list of tasks.")
        if len(tasks) > MAX_SUBAGENTS_PER_CALL:
            raise ValueError(f"run_subagents accepts at most {MAX_SUBAGENTS_PER_CALL} tasks per call.")

        normalized: list[tuple[str, str]] = []
        for idx, item in enumerate(tasks, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"Task #{idx} must be a dict with 'title' and 'prompt'.")
            title = str(item.get("title") or f"Subtask {idx}").strip()[:120]
            prompt_text = str(item.get("prompt") or item.get("goal") or "").strip()
            if not prompt_text:
                raise ValueError(f"Task #{idx} ('{title}') is missing a non-empty 'prompt'.")
            normalized.append((title, prompt_text))

        if permission_gate is not None:
            await permission_gate.authorize(
                "run_subagents",
                "read-only",
                {"count": len(normalized), "titles": [t for t, _ in normalized]},
            )

        provider, model, thinking_level = get_provider_and_model()
        if provider is None or model is None:
            raise RuntimeError("No active model provider configured for subagents.")

        coros = [
            _run_one(
                index=next_subagent_index(),
                title=title,
                prompt_text=prompt_text,
                allow_read_tools=bool(allow_read_tools),
                provider=provider,
                model=model,
                thinking_level=thinking_level,
            )
            for title, prompt_text in normalized
        ]
        results = await asyncio.gather(*coros)
        return json.dumps(results, ensure_ascii=False, indent=2)

    setattr(run_subagents, "permission_tier", "read-only")
    return run_subagents
