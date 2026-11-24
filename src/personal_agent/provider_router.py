from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from typing import Any

from pi_python import CancelToken, ModelEvent, ModelInfo, ModelRequest

RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


def is_failover_error(exc: BaseException) -> bool:
    """Decide whether a provider error should trigger cooldown and failover."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
        return True
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and status_code in RETRYABLE_STATUS_CODES:
        return True
    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None)
    if isinstance(resp_status, int) and resp_status in RETRYABLE_STATUS_CODES:
        return True
    msg = str(exc).lower()
    keywords = ("429", "rate limit", "rate_limit", "quota", "overloaded", "temporarily unavailable", "502", "503", "504", "timeout")
    return any(k in msg for k in keywords)


@dataclass(slots=True)
class ProviderTarget:
    name: str
    provider: Any
    model: str | ModelInfo
    cooldown_until: float = 0.0
    failure_count: int = 0
    last_error: str = ""

    @property
    def model_id(self) -> str:
        return str(getattr(self.model, "id", self.model))


@dataclass(frozen=True, slots=True)
class TargetHealth:
    name: str
    model: str
    in_cooldown: bool
    cooldown_remaining_s: float
    failure_count: int
    last_error: str


class FailoverProvider:
    """Application-level quota/429 failover router wrapping primary + fallback targets."""

    def __init__(
        self,
        targets: list[ProviderTarget],
        *,
        cooldown_seconds: float = 60.0,
        request_timeout: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not targets:
            raise ValueError("FailoverProvider requires at least one ProviderTarget")
        if cooldown_seconds < 0 or request_timeout <= 0:
            raise ValueError("cooldown_seconds must be >= 0 and request_timeout must be > 0")
        self.targets = list(targets)
        self.cooldown_seconds = cooldown_seconds
        self.request_timeout = request_timeout
        self._clock = clock
        self.failover_count = 0
        self.last_served_target: str = targets[0].name

    def _ordered_candidates(self) -> list[ProviderTarget]:
        now = self._clock()
        healthy = [t for t in self.targets if t.cooldown_until <= now]
        cooling = sorted(
            (t for t in self.targets if t.cooldown_until > now),
            key=lambda t: t.cooldown_until,
        )
        return healthy + cooling

    def health_snapshot(self) -> list[TargetHealth]:
        now = self._clock()
        return [
            TargetHealth(
                name=t.name,
                model=t.model_id,
                in_cooldown=t.cooldown_until > now,
                cooldown_remaining_s=max(0.0, round(t.cooldown_until - now, 2)),
                failure_count=t.failure_count,
                last_error=t.last_error,
            )
            for t in self.targets
        ]

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelEvent]:
        candidates = self._ordered_candidates()
        last_exc: Exception | None = None

        for idx, target in enumerate(candidates):
            model_info = target.model if isinstance(target.model, ModelInfo) else None
            target_req = replace(
                request,
                model=target.model_id,
                model_info=model_info,
            )
            emitted_any = False
            try:
                async with asyncio.timeout(self.request_timeout):
                    async for event in target.provider.stream(target_req, cancel):
                        emitted_any = True
                        yield event
                target.cooldown_until = 0.0
                target.last_error = ""
                self.last_served_target = target.name
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                if emitted_any or not is_failover_error(exc) or idx == len(candidates) - 1:
                    if is_failover_error(exc):
                        target.failure_count += 1
                        target.last_error = f"{type(exc).__name__}: {exc}"
                        target.cooldown_until = self._clock() + self.cooldown_seconds
                    raise
                target.failure_count += 1
                target.last_error = f"{type(exc).__name__}: {exc}"
                target.cooldown_until = self._clock() + self.cooldown_seconds
                self.failover_count += 1

        if last_exc is not None:
            raise last_exc

    async def aclose(self) -> None:
        for target in self.targets:
            aclose = getattr(target.provider, "aclose", None)
            if callable(aclose):
                await aclose()
