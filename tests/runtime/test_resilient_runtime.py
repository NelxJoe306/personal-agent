from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pi_python import Agent, AssistantMessage, CancelToken, ModelEvent, ModelRequest

from personal_agent.commands import create_default_command_registry
from personal_agent.config import (
    AppConfig,
    ModelProfile,
    build_routed_provider,
    load_config,
    save_config,
)
from personal_agent.paths import AgentPaths
from personal_agent.provider_router import FailoverProvider, ProviderTarget, is_failover_error
from personal_agent.runtime import AgentRuntime
from personal_agent.runtime_ext import (
    BoundedWorkQueue,
    ExtensionHealth,
    ExtensionRegistry,
    QueueFullError,
    RuntimeTimeouts,
)


class _RateLimitedError(RuntimeError):
    status_code = 429


class _BadRequestError(RuntimeError):
    status_code = 400


class _FailingProvider:
    def __init__(self, exc: Exception, *, delay: float = 0.0) -> None:
        self._exc = exc
        self._delay = delay
        self.calls = 0

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
        self.calls += 1
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        raise self._exc
        yield  # pragma: no cover


class _OkProvider:
    def __init__(self, reply: str, model_id: str) -> None:
        self._reply = reply
        self._model_id = model_id
        self.calls = 0
        self.seen_models: list[str] = []

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
        self.calls += 1
        self.seen_models.append(request.model)
        yield ModelEvent.done(AssistantMessage.text(self._reply, model=self._model_id))


def test_runtime_timeouts_validation_and_run_limits() -> None:
    t = RuntimeTimeouts(
        model_request_timeout=45.0,
        tool_execution_timeout=30.0,
        run_timeout=180.0,
        shutdown_grace_timeout=2.0,
    )
    limits = t.to_run_limits()
    assert limits.tool_timeout == 30.0
    assert limits.run_timeout == 180.0
    assert limits.cleanup_timeout == 2.0

    with pytest.raises(ValueError):
        RuntimeTimeouts(model_request_timeout=0)
    with pytest.raises(ValueError):
        RuntimeTimeouts(shutdown_grace_timeout=-1.0)


def test_bounded_work_queue_backpressure() -> None:
    q: BoundedWorkQueue[str] = BoundedWorkQueue(max_pending=3, batch_size=2)
    assert q.enqueue("a") == 1
    assert q.enqueue("b") == 2
    assert q.enqueue("c") == 3
    with pytest.raises(QueueFullError):
        q.enqueue("d")
    assert q.rejected_count == 1

    batch1 = q.drain_batch()
    assert batch1 == ["a", "b"]
    assert q.pending_count == 1
    assert q.processed_count == 2


@pytest.mark.asyncio
async def test_extension_registry_lifecycle_and_shutdown_timeout() -> None:
    class _FastExt:
        name = "mem"
        kind = "memory"

        def __init__(self) -> None:
            self.started = False
            self.closed = False

        async def setup(self, context: Any) -> None:
            self.started = True

        def health_check(self) -> ExtensionHealth:
            return ExtensionHealth(self.name, self.kind, self.started, "ready")

        async def aclose(self) -> None:
            self.closed = True

    class _HangingExt:
        name = "slow-delivery"
        kind = "delivery"

        async def setup(self, context: Any) -> None:
            return None

        def health_check(self) -> ExtensionHealth:
            return ExtensionHealth(self.name, self.kind, True, "ok")

        async def aclose(self) -> None:
            await asyncio.sleep(5.0)

    reg = ExtensionRegistry()
    fast = _FastExt()
    reg.register(fast)
    reg.register(_HangingExt())
    with pytest.raises(ValueError, match="Duplicate"):
        reg.register(fast)

    await reg.setup_all(None)
    assert fast.started
    assert all(h.ok for h in reg.health_report())

    errors = await reg.aclose_all(grace_timeout=0.05)
    assert fast.closed
    assert any("slow-delivery" in err and "timed out" in err for err in errors)


@pytest.mark.asyncio
async def test_failover_provider_429_cooldown_and_recovery() -> None:
    now = [100.0]
    primary_fail = _FailingProvider(_RateLimitedError("HTTP 429 rate limit exceeded"))
    backup_ok = _OkProvider("served by backup", "backup-model")

    router = FailoverProvider(
        [
            ProviderTarget("primary", primary_fail, "primary-model"),
            ProviderTarget("backup", backup_ok, "backup-model"),
        ],
        cooldown_seconds=30.0,
        request_timeout=5.0,
        clock=lambda: now[0],
    )

    async with Agent(provider=router, model="primary-model") as agent:
        r1 = await agent.prompt("hello 1")
        assert r1.status == "completed"
        assert router.failover_count == 1
        assert router.last_served_target == "backup"
        assert primary_fail.calls == 1
        assert backup_ok.calls == 1

        # During cooldown window, primary is skipped directly
        r2 = await agent.prompt("hello 2")
        assert r2.status == "completed"
        assert primary_fail.calls == 1
        assert backup_ok.calls == 2
        snap = {h.name: h for h in router.health_snapshot()}
        assert snap["primary"].in_cooldown is True

        # Advance clock past cooldown; replace primary provider with healthy one
        now[0] += 35.0
        primary_recovered = _OkProvider("primary back", "primary-model")
        router.targets[0].provider = primary_recovered
        r3 = await agent.prompt("hello 3")
        assert r3.status == "completed"
        assert router.last_served_target == "primary"
        assert primary_recovered.calls == 1


@pytest.mark.asyncio
async def test_failover_provider_does_not_mask_non_retryable_400() -> None:
    primary_bad = _FailingProvider(_BadRequestError("HTTP 400 invalid schema"))
    backup_ok = _OkProvider("backup", "backup-model")
    router = FailoverProvider(
        [
            ProviderTarget("primary", primary_bad, "primary-model"),
            ProviderTarget("backup", backup_ok, "backup-model"),
        ]
    )
    async with Agent(provider=router, model="primary-model") as agent:
        res = await agent.prompt("bad request")
        assert res.status == "failed"
        assert backup_ok.calls == 0


@pytest.mark.asyncio
async def test_config_last_known_good_recovery_and_health_command(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    cfg = AppConfig()
    cfg.upsert_profile("magpie", ModelProfile(provider="magpie", model="group/daily"))
    save_config(cfg, paths)
    # Second save creates config.json.bak from the first valid config.json
    cfg.upsert_profile("backup", ModelProfile(provider="openai-compatible", model="gpt-4o-mini"))
    save_config(cfg, paths)
    assert paths.config_backup_path.exists()

    # Corrupt config.json and verify automatic recovery from last_known_good backup
    paths.config_path.write_text("{corrupted-json", encoding="utf-8")
    recovered = load_config(paths)
    assert recovered.recovery_notice != ""
    assert "magpie" in recovered.profiles

    # Verify /health command displays timeouts and recovery notice
    paths.config_path.write_text("{corrupted-json", encoding="utf-8")
    rt = AgentRuntime(cwd=tmp_path, paths=paths, provider=_OkProvider("ok", "mock"), model="mock")
    try:
        corrupt_copies = list(paths.home.glob("config.json.corrupt.*"))
        assert len(corrupt_copies) >= 1
        registry = create_default_command_registry()
        res = await registry.execute(rt, "/health")
        assert not res.is_error
        assert "timeouts" in res.output
        assert "recovery" in res.output
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_failover_mid_stream_timeout_and_slow_consumer() -> None:
    class _MidStreamStallProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
            yield ModelEvent.text("partial ")
            await asyncio.sleep(0.3)
            yield ModelEvent.done(AssistantMessage.text("partial done", model="p1"))

    class _MultiChunkProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
            for part in ("a", "b", "c", "d"):
                await asyncio.sleep(0.03)
                yield ModelEvent.text(part)
            yield ModelEvent.done(AssistantMessage.text("abcd", model="p1"))

    backup = _OkProvider("backup", "backup-model")
    # 1. Mid-stream stall times out, records cooldown, and does NOT fail over after partial output
    stall_router = FailoverProvider(
        [
            ProviderTarget("primary", _MidStreamStallProvider(), "p1"),
            ProviderTarget("backup", backup, "backup-model"),
        ],
        cooldown_seconds=30.0,
        request_timeout=0.08,
    )
    seen: list[ModelEvent] = []
    with pytest.raises(TimeoutError):
        async for ev in stall_router.stream(ModelRequest(messages=[]), CancelToken()):
            seen.append(ev)
    assert len(seen) == 1
    assert backup.calls == 0
    assert stall_router.health_snapshot()[0].in_cooldown is True
    assert stall_router.health_snapshot()[0].failure_count == 1

    # 2. Slow consumer between yields + long healthy stream (> request_timeout total) must NOT timeout
    healthy_router = FailoverProvider(
        [ProviderTarget("primary", _MultiChunkProvider(), "p1")],
        cooldown_seconds=30.0,
        request_timeout=0.08,
    )
    chunks: list[str] = []
    async for ev in healthy_router.stream(ModelRequest(messages=[]), CancelToken()):
        if ev.type == "text_delta":
            chunks.append(ev.delta)
            # Consumer takes longer than request_timeout between yields!
            await asyncio.sleep(0.12)
    assert "".join(chunks) == "abcd"
    assert healthy_router.health_snapshot()[0].failure_count == 0


def test_is_failover_error_rejects_local_oserror_and_arbitrary_numbers() -> None:
    assert is_failover_error(FileNotFoundError("no such file")) is False
    assert is_failover_error(PermissionError("access denied")) is False
    assert is_failover_error(ValueError("line 502 has syntax error")) is False
    assert is_failover_error(TimeoutError("upstream timed out")) is True
    assert is_failover_error(_RateLimitedError("429")) is True


@pytest.mark.asyncio
async def test_build_routed_provider_surfaces_skipped_fallbacks_and_corrupt_lock_in_health(
    tmp_path: Path,
) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    cfg = AppConfig()
    cfg.upsert_profile(
        "primary",
        ModelProfile(
            provider="magpie",
            model="group/daily",
            fallback_profiles=["missing-prof", "broken-anthropic"],
        ),
        activate=True,
    )
    # Anthropic without API key fails to build and should be recorded in skipped_fallbacks
    cfg.upsert_profile(
        "broken-anthropic",
        ModelProfile(provider="anthropic", model="claude-sonnet-4-5", api_key=""),
        activate=False,
    )
    save_config(cfg, paths)

    router, _ = build_routed_provider(cfg, "primary")
    assert isinstance(router, FailoverProvider)
    skipped_names = {name for name, _ in router.skipped_fallbacks}
    assert skipped_names == {"missing-prof", "broken-anthropic"}
    await router.aclose()

    # Corrupt extensions/lock.json without backup -> /health must not crash
    paths.extensions_dir.mkdir(parents=True, exist_ok=True)
    paths.extensions_lock_path.write_text("{bad-lock", encoding="utf-8")

    rt = AgentRuntime(cwd=tmp_path, paths=paths)
    try:
        registry = create_default_command_registry()
        res = await registry.execute(rt, "/health")
        assert not res.is_error
        assert "missing-prof" in res.output
        assert "broken-anthropic" in res.output
        assert "ext-locks" in res.output and "error" in res.output
    finally:
        await rt.aclose()


def test_corrupt_config_without_backup_quarantines_file(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    paths.home.mkdir(parents=True, exist_ok=True)
    paths.config_path.write_text("{broken-without-bak", encoding="utf-8")

    cfg = load_config(paths)
    assert cfg.active is None
    assert "corrupt copy" in cfg.recovery_notice
    copies = list(paths.home.glob("config.json.corrupt.*"))
    assert len(copies) == 1
    assert copies[0].read_text(encoding="utf-8") == "{broken-without-bak"


def test_run_limits_uncapped_by_default() -> None:
    limits = RuntimeTimeouts().to_run_limits()
    assert limits.max_model_requests is None
    assert limits.max_tool_calls is None
    assert limits.run_timeout == 300.0


@pytest.mark.asyncio
async def test_incremental_ledger_persists_completed_steps_before_turn_end(tmp_path: Path) -> None:
    from pi_python import AssistantMessage, CancelToken, ModelEvent, ModelRequest, ToolCall

    paths = AgentPaths(home=tmp_path / "pa-home")

    class _FailOnSecondStepProvider:
        name = "mock"
        api = "mock"

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, request: ModelRequest, cancel: CancelToken):
            del request, cancel
            self.calls += 1
            if self.calls == 1:
                msg = AssistantMessage(
                    [ToolCall("c1", "write", {"path": "mid.txt", "content": "saved-mid-turn"})],
                    stop_reason="tool_use",
                )
                yield ModelEvent(type="done", message=msg)
                return
            raise RuntimeError("simulated mid-turn crash")

    rt = AgentRuntime(cwd=tmp_path, paths=paths, provider=_FailOnSecondStepProvider(), model="mock")
    try:
        try:
            await rt.prompt("Write mid.txt then continue.")
        except RuntimeError:
            pass
        persisted = rt.store.load_messages(rt.session.id)
        # Step 1 (UserMessage + AssistantMessage tool call + ToolResultMessage) MUST already be durable in SQLite!
        assert len(persisted) >= 3
        assert (tmp_path / "mid.txt").read_text(encoding="utf-8") == "saved-mid-turn"
    finally:
        await rt.aclose()
