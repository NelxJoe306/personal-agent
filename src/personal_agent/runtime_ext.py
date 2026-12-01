from __future__ import annotations

import asyncio
import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, Protocol, TypeVar

from pi_python import RunLimits

ExtensionKind = Literal["session", "tasks", "tools", "memory", "delivery"]
EXTENSION_KINDS: tuple[ExtensionKind, ...] = ("session", "tasks", "tools", "memory", "delivery")

T = TypeVar("T")


class QueueFullError(RuntimeError):
    """Raised when a bounded background queue reaches its pending capacity."""


@dataclass(frozen=True, slots=True)
class RuntimeTimeouts:
    """Four-stage independent timeout budget for Personal Agent Runtime."""

    model_request_timeout: float = 60.0
    tool_execution_timeout: float = 60.0
    run_timeout: float = 300.0
    shutdown_grace_timeout: float = 3.0

    def __post_init__(self) -> None:
        for field_name in (
            "model_request_timeout",
            "tool_execution_timeout",
            "run_timeout",
            "shutdown_grace_timeout",
        ):
            val = getattr(self, field_name)
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"{field_name} must be a positive finite number, got {val!r}")

    def to_run_limits(
        self,
        *,
        max_model_requests: int | None = None,
        max_tool_calls: int | None = None,
    ) -> RunLimits:
        return RunLimits(
            max_model_requests=max_model_requests,
            max_tool_calls=max_tool_calls,
            tool_timeout=self.tool_execution_timeout,
            run_timeout=self.run_timeout,
            cleanup_timeout=self.shutdown_grace_timeout,
        )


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
