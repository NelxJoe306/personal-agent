from __future__ import annotations

import asyncio
import json
import math
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Generic, Literal, Protocol, TypeVar

from pi_python import AssistantMessage, Message, RunLimits, TextContent, ToolCall, ToolResultMessage, UserMessage

ExtensionKind = Literal["session", "tasks", "tools", "memory", "delivery"]
EXTENSION_KINDS: tuple[ExtensionKind, ...] = ("session", "tasks", "tools", "memory", "delivery")

T = TypeVar("T")


class QueueFullError(RuntimeError):
    """Raised when a bounded background queue reaches its pending capacity."""


@dataclass(frozen=True, slots=True)
class RuntimeTimeouts:
    """Timeout budgets for Personal Agent Runtime.

    Whole-run ``run_timeout`` defaults to ``None`` (uncapped) so productive multi-step
    runs are never cut off mid-flight; instead, stalled tools are caught by
    ``tool_idle_timeout`` / ``tool_execution_timeout`` and repeated failures surface an
    advisory letting the model decide whether to change strategy or stop.
    """

    model_request_timeout: float = 60.0
    tool_execution_timeout: float = 300.0
    tool_idle_timeout: float = 60.0
    run_timeout: float | None = None
    shutdown_grace_timeout: float = 3.0

    def __post_init__(self) -> None:
        for field_name in (
            "model_request_timeout",
            "tool_execution_timeout",
            "tool_idle_timeout",
            "shutdown_grace_timeout",
        ):
            val = getattr(self, field_name)
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"{field_name} must be a positive finite number, got {val!r}")
        if self.run_timeout is not None:
            val = self.run_timeout
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"run_timeout must be a positive finite number or None, got {val!r}")

    def to_run_limits(
        self,
        *,
        max_model_requests: int | None = None,
        max_tool_calls: int | None = None,
        disable_tool_timeout: bool = False,
    ) -> RunLimits:
        return RunLimits(
            max_model_requests=max_model_requests,
            max_tool_calls=max_tool_calls,
            tool_timeout=None if disable_tool_timeout else self.tool_execution_timeout,
            run_timeout=self.run_timeout,
            cleanup_timeout=self.shutdown_grace_timeout,
        )


def _tool_result_text(msg: ToolResultMessage) -> str:
    parts: list[str] = []
    for block in msg.content:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)


def _canonical_args_key(args: Any) -> str:
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return repr(args)


def annotate_tool_stall_advisory(
    messages: list[Message],
    *,
    same_tool_error_threshold: int = 3,
    overall_error_threshold: int = 4,
    repeated_call_threshold: int = 3,
) -> list[Message]:
    """Attach a transient runtime progress advisory to the latest ToolResultMessage when a tool stalls or loops.

    Never mutates earlier messages (preserving KV prefix cache) and never mutates stored ledger objects.
    When triggered, informs the model so it can decide to change strategy or stop cleanly.
    """
    if not messages or not isinstance(messages[-1], ToolResultMessage):
        return messages

    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if isinstance(messages[idx], UserMessage):
            last_user_idx = idx
            break

    turn_messages = messages[last_user_idx + 1 :]
    calls_by_id: dict[str, tuple[str, str]] = {}
    outcomes: list[tuple[str, str, bool, bool]] = []  # (tool_name, args_key, is_failure, is_timeout)

    for msg in turn_messages:
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, ToolCall):
                    calls_by_id[block.id] = (block.name, _canonical_args_key(block.arguments))
        elif isinstance(msg, ToolResultMessage):
            tool_name, args_key = calls_by_id.get(msg.call_id, (msg.name, ""))
            text = _tool_result_text(msg).strip()
            lowered = text.lower()
            is_bash_timeout = tool_name == "bash" and (
                text.startswith("exit_code=timeout") or text.startswith("exit_code=idle_timeout")
            )
            is_timeout = is_bash_timeout or (
                msg.is_error and ("tool_timeout" in lowered or "timed out" in lowered or "idle_timeout" in lowered)
            )
            is_bash_nonzero = (
                tool_name == "bash"
                and text.startswith("exit_code=")
                and not text.startswith("exit_code=0\n")
                and text != "exit_code=0"
            )
            is_failure = bool(msg.is_error or is_timeout or is_bash_nonzero)
            outcomes.append((tool_name, args_key, is_failure, is_timeout))

    if not outcomes:
        return messages

    last_tool, last_args, last_failed, last_timeout = outcomes[-1]

    overall_error_streak = 0
    for _t, _a, failed, _to in reversed(outcomes):
        if failed:
            overall_error_streak += 1
        else:
            break

    same_tool_error_streak = 0
    for t, _a, failed, _to in reversed(outcomes):
        if t != last_tool:
            continue
        if failed:
            same_tool_error_streak += 1
        else:
            break

    turn_timeout_count = sum(1 for _t, _a, _f, to in outcomes if to)
    identical_call_count = (
        sum(1 for t, a, _f, _to in outcomes if t == last_tool and a == last_args)
        if last_args
        else 0
    )

    reasons: list[str] = []
    if last_timeout:
        reasons.append(
            f"tool `{last_tool}` timed out without making progress (timeout #{turn_timeout_count} in this turn)"
        )
    if last_failed and same_tool_error_streak >= same_tool_error_threshold:
        reasons.append(f"tool `{last_tool}` has failed {same_tool_error_streak} times in a row")
    elif last_failed and overall_error_streak >= overall_error_threshold:
        reasons.append(f"the last {overall_error_streak} consecutive tool calls all failed")
    if identical_call_count >= repeated_call_threshold:
        reasons.append(
            f"tool `{last_tool}` has been called {identical_call_count} times with identical arguments in this turn"
        )

    if not reasons:
        return messages

    advisory = (
        f"[Runtime Progress Notice] {'; '.join(reasons)}. "
        "There is no forced whole-run timeout, so you decide how to proceed: "
        "either switch to a meaningfully different approach, or stop calling tools now, "
        "summarize what succeeded or was saved so far along with the blocker, "
        "and let the user decide the next step."
    )
    last_msg = messages[-1]
    assert isinstance(last_msg, ToolResultMessage)
    updated_last = replace(last_msg, content=[*last_msg.content, TextContent(text=advisory)])
    return [*messages[:-1], updated_last]


@dataclass(frozen=True, slots=True)
class ExtensionHealth:
    name: str
    kind: ExtensionKind
    ok: bool
    detail: str = ""


class RuntimeExtension(Protocol):
    name: str
    kind: ExtensionKind

    async def setup(self, context: Any) -> None: ...
    def health_check(self) -> ExtensionHealth: ...
    async def aclose(self) -> None: ...


class ExtensionRegistry:
    """Composable 5-axis extension registry (session / tasks / tools / memory / delivery)."""

    def __init__(self) -> None:
        self._extensions: dict[str, RuntimeExtension] = {}
        self._initialized: set[str] = set()

    def register(self, ext: RuntimeExtension) -> None:
        if ext.kind not in EXTENSION_KINDS:
            raise ValueError(f"Unsupported extension kind: {ext.kind}")
        if ext.name in self._extensions:
            raise ValueError(f"Duplicate runtime extension: {ext.name}")
        self._extensions[ext.name] = ext

    def list_extensions(self, *, kind: ExtensionKind | None = None) -> list[RuntimeExtension]:
        items = list(self._extensions.values())
        if kind is not None:
            return [e for e in items if e.kind == kind]
        return items

    async def setup_all(self, context: Any) -> None:
        for name, ext in self._extensions.items():
            if name not in self._initialized:
                await ext.setup(context)
                self._initialized.add(name)

    def health_report(self) -> list[ExtensionHealth]:
        report: list[ExtensionHealth] = []
        for ext in self._extensions.values():
            try:
                report.append(ext.health_check())
            except Exception as exc:
                report.append(ExtensionHealth(ext.name, ext.kind, False, f"{type(exc).__name__}: {exc}"))
        return report

    async def aclose_all(self, *, grace_timeout: float = 3.0) -> list[str]:
        """Close extensions in reverse order within shutdown_grace_timeout, returning any errors."""
        errors: list[str] = []
        for ext in reversed(list(self._extensions.values())):
            try:
                await asyncio.wait_for(ext.aclose(), timeout=grace_timeout)
            except asyncio.TimeoutError:
                errors.append(f"{ext.name}: close timed out after {grace_timeout}s")
            except Exception as exc:
                errors.append(f"{ext.name}: {type(exc).__name__}: {exc}")
        self._initialized.clear()
        return errors


@dataclass(slots=True)
class BoundedWorkQueue(Generic[T]):
    """Explicitly bounded background work queue with batch draining and backpressure metrics."""

    max_pending: int = 100
    batch_size: int = 32
    _items: deque[T] = field(default_factory=deque, init=False, repr=False)
    rejected_count: int = field(default=0, init=False)
    processed_count: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if self.max_pending <= 0 or self.batch_size <= 0:
            raise ValueError("max_pending and batch_size must be positive integers")

    @property
    def pending_count(self) -> int:
        return len(self._items)

    def enqueue(self, item: T) -> int:
        if len(self._items) >= self.max_pending:
            self.rejected_count += 1
            raise QueueFullError(
                f"Bounded queue full ({len(self._items)}/{self.max_pending}); backpressure applied"
            )
        self._items.append(item)
        return len(self._items)

    def drain_batch(self, limit: int | None = None) -> list[T]:
        cap = min(limit if limit is not None else self.batch_size, self.batch_size)
        batch: list[T] = []
        while self._items and len(batch) < cap:
            batch.append(self._items.popleft())
        self.processed_count += len(batch)
        return batch
