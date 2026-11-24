from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from typing import Any

import httpx
from pi_python import CancelToken, ModelEvent, ModelInfo, ModelRequest

RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_RETRYABLE_STATUS_RE = re.compile(
    r"(?:(?:\bhttp(?:/\d(?:\.\d)?)?\s+|\bstatus(?:[\s_]+code)?\s*[:=]?\s*|\b(?:error|failed)\s*[:=]?\s*|\bcode\s*[:=]?\s*|\()|^)"
    r"(?:408|429|500|502|503|504)\b(?!\s*(?:tokens?|chars?|bytes?|ms|kb|mb|items?)\b)",
    re.IGNORECASE,
)
_RETRYABLE_ERROR_PHRASES = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "insufficient_quota",
    "quota exceeded",
    "service unavailable",
    "overloaded",
    "bad gateway",
    "gateway timeout",
    "timed out",
    "connection reset",
    "connection refused",
)


def is_failover_error_text(text: str) -> bool:
    """Check whether a provider error message indicates a transient retryable failure."""
    msg = (text or "").lower()
    if not msg:
        return False
    if _RETRYABLE_STATUS_RE.search(msg):
        return True
    return any(phrase in msg for phrase in _RETRYABLE_ERROR_PHRASES)


def is_failover_error(exc: BaseException) -> bool:
    """Decide whether a provider error should trigger cooldown and failover."""
    if isinstance(
        exc,
        (
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    ):
        return True
    status_code = getattr(exc, "status_code", getattr(exc, "status", None))
    if isinstance(status_code, int) and status_code in RETRYABLE_STATUS_CODES:
        return True
    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None)
    if isinstance(resp_status, int) and resp_status in RETRYABLE_STATUS_CODES:
        return True
    return is_failover_error_text(str(exc))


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
        skipped_fallbacks: list[tuple[str, str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not targets:
            raise ValueError("FailoverProvider requires at least one ProviderTarget")
        if cooldown_seconds < 0 or request_timeout <= 0:
            raise ValueError("cooldown_seconds must be >= 0 and request_timeout must be > 0")
        self.targets = list(targets)
        self.cooldown_seconds = cooldown_seconds
        self.request_timeout = request_timeout
        self.skipped_fallbacks: list[tuple[str, str]] = list(skipped_fallbacks or [])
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
            cancel.raise_if_cancelled()
            model_info = target.model if isinstance(target.model, ModelInfo) else None
            target_req = replace(
                request,
                model=target.model_id,
                model_info=model_info,
            )
            emitted_any = False
            start_event: ModelEvent | None = None
            failed_over_event = False
            stream_iter = target.provider.stream(target_req, cancel).__aiter__()
            try:
                while True:
                    # Time ONLY awaiting the next provider event; never wrap `yield`
                    # so slow consumers or long healthy streams are not timed out.
                    timeout = asyncio.timeout(self.request_timeout)
                    try:
                        async with timeout:
                            event = await anext(stream_iter)
                    except StopAsyncIteration:
                        if timeout.expired():
                            raise TimeoutError("Provider stream timed out") from None
                        break
                    # Some providers catch cancellation and return an aborted event instead.
                    if timeout.expired() and not cancel.cancelled:
                        raise TimeoutError("Provider stream timed out")
                    if event.type == "start":
                        start_event = event
                        continue
                    if event.type == "error":
                        reason = str(getattr(event, "reason", "") or "")
                        err_msg = str(
                            getattr(getattr(event, "message", None), "error", None)
                            or getattr(event, "error", None)
                            or reason
                        )
                        retryable = reason != "aborted" and is_failover_error_text(err_msg)
                        if retryable:
                            target.failure_count += 1
                            target.last_error = err_msg or "ProviderErrorEvent"
                            target.cooldown_until = self._clock() + self.cooldown_seconds
                        if not emitted_any and retryable and idx < len(candidates) - 1:
                            self.failover_count += 1
                            failed_over_event = True
                            break
                        if start_event is not None:
                            yield start_event
                        yield event
                        return
                    if start_event is not None:
                        yield start_event
                        start_event = None
                    emitted_any = True
                    yield event
                if failed_over_event:
                    continue
                target.cooldown_until = 0.0
                target.last_error = ""
                self.last_served_target = target.name
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                retryable = is_failover_error(exc)
                if retryable:
                    target.failure_count += 1
                    target.last_error = f"{type(exc).__name__}: {exc}"
                    target.cooldown_until = self._clock() + self.cooldown_seconds
                if emitted_any or not retryable or idx == len(candidates) - 1:
                    raise
                self.failover_count += 1
            finally:
                aclose = getattr(stream_iter, "aclose", None)
                if callable(aclose):
                    await aclose()

        if last_exc is not None:
            raise last_exc

    async def aclose(self) -> None:
        for target in self.targets:
            aclose = getattr(target.provider, "aclose", None)
            if callable(aclose):
                await aclose()
