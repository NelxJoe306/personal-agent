"""Consolidated runtime, failover, config recovery, revocation, and memory distillation regressions."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import httpx
import pytest
from pi_python import (
    Agent,
    AssistantMessage,
    CancelToken,
    Message,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolInvocation,
    ToolResultMessage,
    UserMessage,
)
from pi_python.providers import OpenAICompletionsProvider
from pi_python.providers.transport import HTTPTransport

from personal_agent import config as config_module
from personal_agent.commands import create_default_command_registry
from personal_agent.config import (
    AppConfig,
    ModelProfile,
    build_provider_and_model,
    fetch_api_models,
    load_config,
    save_config,
    update_config,
)
from personal_agent.harness import ContextHarness, MemoryPreferencesStore
from personal_agent.harness.context import _is_probable_text
from personal_agent.harness.semantic import extract_candidate_facts
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules
from personal_agent.provider_router import FailoverProvider, ProviderTarget, is_failover_error_text
from personal_agent.runtime import AgentRuntime, PlanItem
from personal_agent.storage import CheckpointItem, LocalBlobStore, SQLiteSessionStore
from personal_agent.tools import create_coding_tools


class _FakeProvider:
    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
        inner = ScriptedProvider([AssistantMessage.text(self.reply)])
        async for ev in inner.stream(request, cancel):
            yield ev


@pytest.mark.asyncio
async def test_revoke_by_binding_id_preserves_tool_call_history_and_other_sessions(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        doc = tmp_path / "secret.md"
        doc.write_text("SHARED_SECRET_CONTENT_42\n", encoding="utf-8")

        b_a = runtime.attach_file(doc)
        sess_a = runtime.session.id
        out_a = runtime.harness.read_bound_file(b_a.id)
        runtime.store.append_messages(
            sess_a,
            [
                AssistantMessage(
                    content=[ToolCall(id="call_a", name="read_attached_file", arguments={"ref": b_a.id})]
                ),
                ToolResultMessage(call_id="call_a", name="read_attached_file", content=[TextContent(text=out_a)]),
            ],
        )

        await runtime.new_session(title="Session B")
        b_b = runtime.attach_file(doc)
        sess_b = runtime.session.id
        out_b = runtime.harness.read_bound_file(b_b.id)
        runtime.store.append_messages(
            sess_b,
            [
                AssistantMessage(
                    content=[ToolCall(id="call_b", name="read_attached_file", arguments={"ref": b_b.id})]
                ),
                ToolResultMessage(call_id="call_b", name="read_attached_file", content=[TextContent(text=out_b)]),
            ],
        )

        await runtime.resume_session(sess_a)
        runtime.revoke_files(b_a.id)

        loaded_a = runtime.store.load_messages(sess_a)
        assert len(loaded_a) == 2
        assert isinstance(loaded_a[0], AssistantMessage)
        assert any(isinstance(b, ToolCall) for b in loaded_a[0].content)
        assert "[REDACTED:" in str(loaded_a[1].content[0].text)  # type: ignore[union-attr]

        loaded_b = runtime.store.load_messages(sess_b)
        assert "SHARED_SECRET_CONTENT_42" in str(loaded_b[1].content[0].text)  # type: ignore[union-attr]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_failover_provider_handles_real_openai_http_429_error_event() -> None:
    primary_calls = 0
    backup_calls = 0

    def primary_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal primary_calls
        primary_calls += 1
        return httpx.Response(429, json={"error": {"message": "Rate limit exceeded (429)"}})

    def backup_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal backup_calls
        backup_calls += 1
        sse = (
            'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"backup-m",'
            '"choices":[{"index":0,"delta":{"role":"assistant","content":"from-backup"},"finish_reason":null}]}\n\n'
            'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"backup-m",'
            '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    p1 = OpenAICompletionsProvider(
        base_url="http://primary.local/v1",
        name="primary",
        api_key="k1",
        transport=HTTPTransport(
            client=httpx.AsyncClient(transport=httpx.MockTransport(primary_handler)),
            max_retries=0,
        ),
    )
    p2 = OpenAICompletionsProvider(
        base_url="http://backup.local/v1",
        name="backup",
        api_key="k2",
        transport=HTTPTransport(
            client=httpx.AsyncClient(transport=httpx.MockTransport(backup_handler)),
            max_retries=0,
        ),
    )
    m1 = p1.model("primary-m")
    m2 = p2.model("backup-m")

    router = FailoverProvider(
        [
            ProviderTarget(name="primary", provider=p1, model=m1),
            ProviderTarget(name="backup", provider=p2, model=m2),
        ],
        cooldown_seconds=60.0,
        request_timeout=5.0,
    )
    try:
        req = ModelRequest([UserMessage("hi")], [], "primary-m", {}, model_info=m1)
        events = [ev async for ev in router.stream(req, CancelToken())]
        assert primary_calls == 1
        assert backup_calls == 1
        assert router.failover_count == 1
        assert router.last_served_target == "backup"
        health = {h.name: h for h in router.health_snapshot()}
        assert health["primary"].in_cooldown is True
        assert health["primary"].failure_count == 1
        assert any(ev.type == "done" for ev in events)
    finally:
        await router.aclose()


@pytest.mark.asyncio
async def test_prompt_locks_target_session_and_persists_even_if_config_save_fails(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    started = asyncio.Event()
    proceed = asyncio.Event()

    class SlowProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
            started.set()
            await proceed.wait()
            msg = AssistantMessage(
                content=[TextContent(text="answer for A")],
                stop_reason="stop",
                provider="magpie",
                model="req-m",
                response_model="real-api-m",
            )
            inner = ScriptedProvider([msg])
            async for ev in inner.stream(request, cancel):
                yield ev

    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=SlowProvider(), model="req-m")
    try:
        sess_a_id = runtime.session.id
        task = asyncio.create_task(runtime.prompt("question in A"))
        await started.wait()

        sess_b = runtime.store.create_session(tmp_path, title="Session B")
        runtime.session = sess_b
        proceed.set()

        with patch("personal_agent.config._save_config", side_effect=OSError("disk full")):
            await task

        assert len(runtime.store.load_messages(sess_a_id)) == 2
        assert len(runtime.store.load_messages(sess_b.id)) == 0
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_reasoning_enabled_bash_guard_cancel_and_memory_tools(tmp_path: Path) -> None:
    _, mdl_on = build_provider_and_model(
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", thinking_level="high")
    )
    _, mdl_off = build_provider_and_model(
        ModelProfile(provider="magpie", model="deepseek/deepseek-flash", thinking_level="off")
    )
    assert mdl_on.reasoning is True
    assert mdl_off.reasoning is False

    gate = PermissionGate(headless_allow_shell=True)
    tools_list = create_coding_tools(tmp_path, permission_gate=gate)
    tools = {t.name: t for t in tools_list}
    assert getattr(tools["read"], "permission_tier") == "read-only"
    assert getattr(tools["write"], "permission_tier") == "workspace-write"
    assert getattr(tools["bash"], "permission_tier") == "shell-exec"

    async with Agent(provider=ScriptedProvider([]), tools=tools_list) as agent:
        res_block = await agent.execute_tools([ToolInvocation("bash", {"command": "rm -rf /"})], source="test")
        assert res_block.tool_outcomes[0].execution_status == "failed"
        assert "Permission denied" in str(res_block.tool_outcomes[0].result.content[0].text)

    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        prompt_text = runtime.effective_system_prompt()
        assert "Available Tools & Permission Tiers:" in prompt_text
        assert "remember_preference" not in prompt_text
        assert "save_checkpoint [memory-write]" in prompt_text
        assert "bash [shell-exec]" not in prompt_text

        assert runtime._agent is not None
        service_result = await runtime._agent.execute_tools(
            [ToolInvocation("remember_preference", {"preference": "example", "user_explicitly_requested": True})],
            source="test",
        )
        assert service_result.tool_outcomes[0].execution_status == "not_started"
        assert not runtime.read_memory_preferences()
        runtime.add_memory_preference("总是使用 uv 运行测试")
        assert "总是使用 uv 运行测试" in runtime.read_memory_preferences()
        runtime.rename_session("Checkpoint fixture")

        res_cp = await runtime._agent.execute_tools(
            [
                ToolInvocation(
                    "save_checkpoint",
                    {
                        "task_id": "t-pr8",
                        "goal": "完成第一批 P1 修复",
                        "confirmed_progress": ["已修 SetupModal 回车泄漏"],
                        "next_steps": ["提 PR #8"],
                    },
                )
            ],
            source="test",
        )
        assert res_cp.tool_outcomes[0].execution_status == "succeeded"
        cp = runtime.get_active_checkpoint()
        assert cp is not None and cp.goal == "完成第一批 P1 修复"

        res_hijack = await runtime._agent.execute_tools(
            [ToolInvocation("save_checkpoint", {"task_id": "other-task", "goal": "hijack"})],
            source="test",
        )
        assert res_hijack.tool_outcomes[0].execution_status == "failed"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_failover_regex_and_assistant_text_revocation_redaction(tmp_path: Path) -> None:
    gate = PermissionGate()
    assert gate.evaluate("bash", "shell-exec", {"command": "grep reboot notes.txt"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "rm -fr /"})[0] == "deny"

    assert is_failover_error_text("Prompt exceeds 500 tokens limit") is False
    assert is_failover_error_text("Error: 500 Internal Server Error") is True
    assert is_failover_error_text("HTTP 429 Too Many Requests") is True
    assert is_failover_error_text("Rate limit exceeded (429)") is True
    assert is_failover_error_text("status 503 service unavailable") is True

    paths = AgentPaths(home=tmp_path / "pa-home")
    runtime = AgentRuntime(
        cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("ok")]), model="mock"
    )
    try:
        doc = tmp_path / "env.md"
        doc.write_text("DB_PASS=secret_9911\n", encoding="utf-8")
        binding = runtime.attach_file(doc)
        runtime.store.append_messages(
            runtime.session.id,
            [
                AssistantMessage(
                    content=[
                        TextContent(text=f"From {binding.id}, DB_PASS=secret_9911"),
                        ToolCall(id="c_env", name="read_attached_file", arguments={"ref": binding.id}),
                    ]
                ),
                ToolResultMessage(
                    call_id="c_env",
                    name="read_attached_file",
                    content=[TextContent(text=runtime.harness.read_bound_file(binding.id))],
                ),
            ],
        )
        assert len(runtime.search_ledger("secret_9911")) >= 1
        runtime.revoke_files(binding.id)
        assert runtime.search_ledger("secret_9911") == []
        loaded = runtime.store.load_messages(runtime.session.id)
        assert len(loaded) == 2
        assert any(isinstance(b, ToolCall) for b in loaded[0].content)  # type: ignore[union-attr]
        assert "secret_9911" not in str(loaded[0].content)
    finally:
        await runtime.aclose()


def test_utf8_boundary_text_detection_and_memory_md_keeps_newest(tmp_path: Path) -> None:
    raw = (b"a" * 4095) + "中文字".encode("utf-8") + (b"b" * 100)
    assert _is_probable_text(raw) is True
    assert _is_probable_text(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") is False

    mem = MemoryPreferencesStore(tmp_path / "MEMORY.md", max_chars=200)
    for i in range(15):
        mem.add_preference(f"older preference number {i} with padding text")
    mem.add_preference("NEWEST_PREF_MUST_APPEAR")
    loaded = mem.load_text()
    assert "NEWEST_PREF_MUST_APPEAR" in loaded


def test_fts5_mixed_long_and_short_terms_and_single_oversized_msg_budget(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "agent.db")
    blobs = LocalBlobStore(tmp_path / "blobs")
    s1 = store.create_session(tmp_path, title="fts-mixed")
    store.append_messages(s1.id, [UserMessage("本项目使用 uv 管理依赖")])

    hits = store.search_ledger_fts("不存在的长词 uv", limit=5)
    assert len(hits) == 1

    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=tmp_path / "MEMORY.md",
        context_window=3_000,
        output_reserve=500,
        safety_margin=450,
    )
    huge_user = UserMessage("W" * 15_000)
    assembled = harness.build_context([huge_user], base_system_prompt="base", session_id=s1.id)
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.estimated_tokens <= harness.last_budget_decision.hard_limit
    assert "truncated to fit system token budget" in str(assembled[1].content)

    msgs: list[Message] = [
        UserMessage("first turn " + "a" * 8000),
        UserMessage("trigger tool"),
        AssistantMessage(content=[ToolCall(id="c1", name="read", arguments={"path": "a"})]),
        ToolResultMessage(call_id="c1", name="read", content=[TextContent(text="ok")]),
    ]
    assembled2 = harness.build_context(msgs, base_system_prompt="base", session_id=s1.id)
    non_sys = assembled2[1:]
    assert isinstance(non_sys[0], UserMessage)
    assert "trigger tool" in str(non_sys[0].content)


@pytest.mark.asyncio
async def test_resume_strict_id_task_reset_unconfigured_session_and_checkpoint_preserve(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "pa-home")
    with pytest.raises(KeyError, match="未找到会话"):
        AgentRuntime(
            cwd=tmp_path,
            paths=paths,
            provider=ScriptedProvider([]),
            model="mock",
            session_id="ses_does_not_exist",
            require_existing_session=True,
        )

    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock",
    )
    commands = create_default_command_registry()
    try:
        runtime.save_task_checkpoint(
            task_id="t-keep",
            goal="initial goal",
            confirmed_progress=[CheckpointItem(text="step 1 done")],
            next_steps=[CheckpointItem(text="step 2 next")],
        )
        res = await commands.execute(runtime, "/checkpoint save t-keep updated goal")
        assert not res.is_error
        cp = runtime.get_active_checkpoint("t-keep")
        assert cp is not None
        assert cp.goal == "updated goal"
        assert [i.text for i in cp.confirmed_progress] == ["step 1 done"]
        assert [i.text for i in cp.next_steps] == ["step 2 next"]

        assert runtime.active_task_id == "t-keep"
        await runtime.new_session(title="fresh")
        assert runtime.active_task_id == ""

        assert runtime._agent is not None
        res_cross = await runtime._agent.execute_tools(
            [ToolInvocation("save_checkpoint", {"task_id": "t-keep", "goal": "steal"})],
            source="test",
        )
        assert res_cross.tool_outcomes[0].execution_status == "failed"
        assert runtime.active_task_id == ""

        unconfigured_sess = runtime.store.create_session(tmp_path, title="pre-setup", provider="", model="")
        assert runtime.is_ready is True
        await runtime.resume_session(unconfigured_sess.id)
        assert runtime.is_ready is True
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_config_identity_and_resume_preserve_concurrent_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    save_config(AppConfig(active_profile="first", profiles={"first": ModelProfile(model="first-model")}), paths)
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([]))
    original = config_module._save_config
    writer_ready = Event()
    writer_done = Event()
    failures: list[Exception] = []

    def writer() -> None:
        def add(config: AppConfig) -> bool:
            config.upsert_profile("second", ModelProfile(model="second-model"), activate=True)
            return True

        try:
            writer_ready.set()
            update_config(paths, add)
        except Exception as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    worker = Thread(target=writer)

    def save_while_writer_waits(config: AppConfig, resolved: AgentPaths) -> None:
        if config.active_profile == "first" and not writer_ready.is_set():
            with closing(sqlite3.connect(paths.home / ".config.lock", timeout=0.0)) as competing:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    competing.execute("BEGIN IMMEDIATE")
            worker.start()
            assert writer_ready.wait(3)
            assert not writer_done.is_set()
        original(config, resolved)

    monkeypatch.setattr(config_module, "_save_config", save_while_writer_waits)
    try:
        runtime._apply_resolved_model("resolved-first")
        worker.join(timeout=5)
        assert writer_done.is_set()
        assert not failures
        fresh = load_config(paths)
        assert fresh.active_profile == "second"
        assert fresh.profiles["first"].resolved_model == "resolved-first"

        session = runtime.store.create_session(
            tmp_path, profile_name="first", provider="magpie", model="first-model"
        )
        await runtime.resume_session(session.id)
        assert set(load_config(paths).profiles) == {"first", "second"}

        latest = load_config(paths)
        latest.upsert_profile("first", ModelProfile(model="replacement"), activate=True)
        save_config(latest, paths)
        runtime._apply_resolved_model("stale-first")
        assert load_config(paths).profiles["first"].resolved_model == ""
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_abort_during_extension_setup_never_sends_or_saves_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("reply")]))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_setup(_):
        entered.set()
        await release.wait()

    monkeypatch.setattr(runtime.extensions, "setup_all", slow_setup)
    try:
        prompt = asyncio.create_task(runtime.prompt("Cancel this fixture"))
        await asyncio.wait_for(entered.wait(), timeout=3)
        runtime.abort()
        with pytest.raises(RuntimeError, match="中止"):
            await asyncio.wait_for(prompt, timeout=3)
        assert runtime.store.get_session(runtime.session.id) is None
        release.set()
        assert (await runtime.prompt("Send the next fixture")).status == "completed"
        assert runtime.session.message_count == 2
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_prompt_memory_job_survives_exit_before_worker_scheduling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([AssistantMessage.text("Reply")]))
    monkeypatch.setattr(runtime, "_schedule_background_distill", lambda: None)
    try:
        result = await runtime.prompt("The staging gateway listens on port 19876.")
        assert result.status == "completed"
        assert runtime.session.message_count == 2
        assert len(runtime.store.list_pending_memory_jobs()) == 1
    finally:
        await runtime.aclose()

    restarted = AgentRuntime(cwd=tmp_path, paths=paths)
    try:
        await restarted.ensure_extensions_setup()
        await restarted.wait_background_distill()
        assert restarted.store.list_pending_memory_jobs() == []
        assert any("19876" in fact.fact_text for fact in restarted.list_semantic_facts())
    finally:
        await restarted.aclose()


@pytest.mark.asyncio
async def test_retry_batch_does_not_starve_already_attempted_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = AgentRuntime(cwd=tmp_path, paths=AgentPaths(home=tmp_path / "state"))
    try:
        session = runtime.store.create_session(tmp_path)
        bad_ids = set()
        for i in range(33):
            record = runtime.store.append_messages(session.id, [UserMessage(f"Gateway listens on port {18000+i}.")])[0]
            job = runtime.store.enqueue_memory_job(session.id, [record.id])
            runtime.store.record_memory_job_failure(job.id, "previous failure")
            if i < 32:
                bad_ids.add(job.id)
        with runtime.store._connect() as conn:
            conn.execute("UPDATE memory_jobs SET created_at = ? WHERE id != ?", ("2026-01-01T00:00:00Z", job.id))

        original = runtime.harness.distill_job

        def distill(candidate):
            if candidate.id in bad_ids:
                raise OSError("fixture failure")
            return original(candidate)

        monkeypatch.setattr(runtime.harness, "distill_job", distill)
        await asyncio.wait_for(runtime._run_background_distill(), timeout=20)
        assert runtime.store.get_memory_job(job.id).status == "done"
        assert runtime.store.list_pending_memory_jobs() == []
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_workspace_recall_and_live_attachment_revocation(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    paths = AgentPaths(home=tmp_path / "state")
    owner = AgentRuntime(cwd=workspace, paths=paths, provider=ScriptedProvider([]))
    reader = AgentRuntime(cwd=workspace, paths=paths, provider=ScriptedProvider([
        AssistantMessage(content=[ToolCall("read-file", "read_attached_file", {"ref": "fixture.md"})]),
        AssistantMessage.text("Fixture alias violet."),
        AssistantMessage.text("Restating the earlier fixture result as lilac."),
    ]))
    outsider = AgentRuntime(cwd=other, paths=paths, provider=ScriptedProvider([]))
    try:
        fixture = workspace / "fixture.md"
        fixture.write_text("Fixture source marigold.", encoding="utf-8")
        owner.set_active_task("same-task")
        owner.attach_file(fixture)
        reader.set_active_task("same-task")
        result = await reader.prompt("Read the fixture.")
        assert result.status == "completed"
        assert not reader.store.list_file_bindings(session_id=reader.session.id)
        assert (await reader.prompt("Restate the earlier result.")).status == "completed"
        assert reader.search_ledger("violet")
        assert reader.search_ledger("lilac")
        quoted = reader.search_ledger("violet")[0]
        assert not outsider.search_ledger("violet")
        assert not outsider.store.get_messages_by_ids([quoted.message_id])
        with pytest.raises(KeyError):
            await outsider.resume_session(reader.session.id)

        class Capture:
            messages: list

            async def stream(self, request, cancel):
                self.messages = request.messages
                async for event in ScriptedProvider([AssistantMessage.text("OK")]).stream(request, cancel):
                    yield event

        capture = Capture()
        cached = AgentRuntime(cwd=workspace, paths=paths, provider=capture, session_id=reader.session.id)
        try:
            owner.revoke_file("fixture.md")
            assert not reader.search_ledger("violet")
            assert not reader.search_ledger("lilac")
            await cached.prompt("What can you still see?")
            assert "marigold" not in str(capture.messages)
            assert "violet" not in str(capture.messages)
            assert "lilac" not in str(capture.messages)
        finally:
            await cached.aclose()
    finally:
        await owner.aclose()
        await reader.aclose()
        await outsider.aclose()


@pytest.mark.asyncio
async def test_profile_catalog_abort_and_budget_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = AgentPaths(home=tmp_path / "state")
    config = AppConfig(active_profile="a", profiles={
        "a": ModelProfile(model="a", context_window=16_000, max_tokens=2000),
        "b": ModelProfile(model="b", context_window=8000, max_tokens=1000),
    })
    save_config(config, paths)
    calls: list[str] = []

    class Provider:
        async def stream(self, request, cancel):
            calls.append(request.model)
            async for event in ScriptedProvider([AssistantMessage.text("ok")]).stream(request, cancel):
                yield event

    monkeypatch.setattr(
        "personal_agent.runtime.build_routed_provider",
        lambda config, name, profile_override=None: (Provider(), name),
    )
    entered = asyncio.Event()

    async def slow_catalog(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("personal_agent.runtime.fetch_api_model_catalog", slow_catalog)
    runtime = AgentRuntime(cwd=tmp_path, paths=paths)
    try:
        prompt_task = asyncio.create_task(runtime.prompt("Cancelled fixture."))
        await entered.wait()
        runtime.abort()
        with pytest.raises(RuntimeError, match="中止"):
            await prompt_task
        assert calls == []
        assert not runtime.list_sessions()

        async def catalog(*args, **kwargs):
            return {"a": "Alpha"}

        monkeypatch.setattr("personal_agent.runtime.fetch_api_model_catalog", catalog)
        await runtime.prompt("Show label.")
        assert "Alpha" in runtime.active_label
        await runtime.select_profile("b")
        assert "Alpha" not in runtime.active_label
        assert runtime.harness.context_window == 8000
        assert runtime.harness.output_reserve == 1000
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("failure", ["timeout", "first_event"])
@pytest.mark.asyncio
async def test_failover_before_first_model_content(failure: str) -> None:
    calls: list[str] = []

    async def primary(_request):
        calls.append("primary")
        if failure == "timeout":
            await asyncio.Event().wait()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"error":{"message":"Rate limit exceeded"}}\n\n',
        )

    def backup(_request):
        calls.append("backup")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    providers = [
        OpenAICompletionsProvider(
            base_url=f"https://{name}.example.invalid/v1", name=name, api_key="fixture",
            transport=HTTPTransport(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_retries=0),
        )
        for name, handler in [("primary", primary), ("backup", backup)]
    ]
    targets = [ProviderTarget(provider.name, provider, provider.model("fixture")) for provider in providers]
    router = FailoverProvider(targets, request_timeout=0.05)
    try:
        request = ModelRequest([UserMessage("Fixture")], [], "fixture", {})
        events = [event async for event in router.stream(request, CancelToken())]
        assert calls == ["primary", "backup"]
        assert [event.type for event in events].count("start") == 1
        assert events[-1].type == "done"
        assert router.failover_count == 1
    finally:
        await router.aclose()


@pytest.mark.asyncio
async def test_custom_catalog_never_inherits_official_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "fake-environment-key")
    base = "https://fixture.example.invalid/v1"
    observed: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": []})

    assert ModelProfile(provider="openai-compatible", base_url=base).effective_api_key() == ""
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_api_models("openai-compatible", base, client=client)
        await fetch_api_models("openai-compatible", base, "fixture-endpoint-key", client=client)
    assert observed == [None, "Bearer fixture-endpoint-key"]


def test_config_recovery_keeps_credential_generation(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path)
    config = AppConfig(active_profile="endpoint", profiles={
        "endpoint": ModelProfile(base_url="https://old.example.invalid", api_key="first-fixture-key"),
    })
    save_config(config, paths)
    config.profiles["endpoint"] = ModelProfile(base_url="https://new.example.invalid", api_key="second-fixture-key")
    save_config(config, paths)
    paths.config_path.write_text("{", encoding="utf-8")

    recovered = load_config(paths)
    assert recovered.active is not None
    assert recovered.active.base_url == "https://old.example.invalid"
    assert recovered.active.api_key == "first-fixture-key"
    assert "recovered" in recovered.recovery_notice
    assert "first-fixture-key" not in paths.config_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_active_turn_budget_and_checkpoint_update(tmp_path: Path) -> None:
    def model_tool(step: str) -> AssistantMessage:
        return AssistantMessage(content=[ToolCall(step, "read", {"path": "fixture"})])

    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=AgentPaths(home=tmp_path / "state"),
        provider=ScriptedProvider([
            AssistantMessage(content=[ToolCall("save", "save_checkpoint", {"task_id": "fixture", "goal": "New goal"})]),
            AssistantMessage.text("Saved"),
        ]),
    )
    try:
        runtime.save_task_checkpoint(task_id="fixture", goal="Old goal", blockers=[CheckpointItem("Keep this blocker")])
        runtime.set_active_task("")
        await runtime.prompt("Update the fixture goal.")
        checkpoint = runtime.get_active_checkpoint()
        assert checkpoint is not None
        assert checkpoint.goal == "New goal"
        assert [entry.text for entry in checkpoint.blockers] == ["Keep this blocker"]

        harness = runtime.harness
        harness.context_window, harness.output_reserve, harness.safety_margin = 3000, 500, 450
        history = [UserMessage("Keep the current request")]
        for step in ("first", "second"):
            history.extend([model_tool(step), ToolResultMessage(step, "read", [TextContent("x" * 9000)])])
        messages = harness.build_context(history, base_system_prompt="Fixture", session_id=runtime.session.id)
        assert sum(isinstance(message, ToolResultMessage) for message in messages) == 2
        assert any(isinstance(message, UserMessage) and message.content == "Keep the current request" for message in messages)
        assert harness.last_budget_decision.estimated_tokens <= harness.last_budget_decision.hard_limit
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_revoking_unread_attachment_keeps_reply_and_checkpoint(tmp_path: Path) -> None:
    runtime = AgentRuntime(
        cwd=tmp_path,
        paths=AgentPaths(home=tmp_path / "state"),
        provider=ScriptedProvider([
            AssistantMessage(content=[ToolCall("save", "save_checkpoint", {
                "task_id": "fixture",
                "goal": "Track fixture work",
                "confirmed_progress": ["Verified local work"],
            })]),
            AssistantMessage.text("The unrelated work is complete."),
        ]),
    )
    try:
        fixture = tmp_path / "unread.txt"
        fixture.write_text("This is unrelated fixture material.", encoding="utf-8")
        runtime.attach_file(fixture)
        result = await runtime.prompt("Save the task progress.")
        assert result.status == "completed"
        runtime.revoke_file("unread.txt")

        records = runtime.store.list_ledger_records(runtime.session.id)
        assert [record.role for record in records] == ["user", "assistant", "tool_result", "assistant"]
        checkpoint = runtime.get_active_checkpoint()
        assert checkpoint is not None
        assert (
            records[-1].full_text(),
            "[REDACTED:" in records[2].full_text(),
            checkpoint.goal,
            [entry.text for entry in checkpoint.confirmed_progress],
        ) == (
            "The unrelated work is complete.", False, "Track fixture work", ["Verified local work"],
        )
    finally:
        await runtime.aclose()


def test_credential_cleanup_keeps_only_recoverable_snapshots(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path)
    paths.config_path.write_text(json.dumps({
        "active_profile": "endpoint",
        "profiles": {"endpoint": {"base_url": "https://legacy.example.invalid"}},
    }), encoding="utf-8")
    paths.credentials_path.write_text(json.dumps({"endpoint": "legacy-fixture-key"}), encoding="utf-8")
    config = load_config(paths)
    assert config.active is not None and config.active.api_key == "legacy-fixture-key"

    for key in ("first-fixture-key", "second-fixture-key", ""):
        config.active.api_key = key
        config.active.base_url = "https://saved.example.invalid"
        save_config(config, paths)

    snapshot_dir = paths.credentials_path.with_suffix("")
    snapshots = list(snapshot_dir.glob("*.json"))
    assert (len(snapshots), paths.credentials_path.exists()) == (2, False)
    assert [value for path in snapshots for value in json.loads(path.read_text(encoding="utf-8")).values()] == [
        "second-fixture-key",
    ]

    paths.config_path.write_text("{", encoding="utf-8")
    recovered = load_config(paths)
    assert recovered.active is not None and recovered.active.api_key == "second-fixture-key"
    assert len(list(snapshot_dir.glob("*.json"))) == 1


def test_polish_status_code_regex_memory_lines_assistant_budget_artifact_redact_and_guard(tmp_path: Path) -> None:
    assert is_failover_error_text("Request failed with status_code=429") is True
    assert is_failover_error_text("Request failed: 500") is True
    assert is_failover_error_text("status_code: 503") is True
    assert is_failover_error_text("Prompt exceeds 500 tokens") is False

    mem = MemoryPreferencesStore(tmp_path / "MEMORY.md", max_chars=120)
    mem.add_preference("line_one_alpha_padding_1111111111")
    mem.add_preference("line_two_beta_padding_2222222222")
    mem.add_preference("line_three_gamma_newest")
    loaded = mem.load_text()
    data_lines = [ln for ln in loaded.splitlines() if not ln.startswith("... [")]
    assert all(ln.startswith("- ") for ln in data_lines)
    assert "- line_three_gamma_newest" in data_lines

    store = SQLiteSessionStore(tmp_path / "agent.db", workspace=tmp_path)
    harness = ContextHarness(
        store=store,
        blobs=LocalBlobStore(tmp_path / "blobs"),
        memory_md_path=tmp_path / "MEMORY.md",
        context_window=3_000,
        output_reserve=500,
        safety_margin=450,
    )
    sess = store.create_session(tmp_path, title="budget-assistant")
    assembled = harness.build_context(
        [
            UserMessage("check file"),
            AssistantMessage(
                content=[
                    ThinkingContent(thinking="T" * 12_000),
                    ToolCall(id="c_a", name="read", arguments={"path": "a.txt"}),
                ]
            ),
            ToolResultMessage(call_id="c_a", name="read", content=[TextContent(text="ok")]),
        ],
        base_system_prompt="base",
        session_id=sess.id,
    )
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.estimated_tokens <= harness.last_budget_decision.hard_limit
    assert any(isinstance(b, ToolCall) for b in assembled[2].content)  # type: ignore[union-attr]

    doc = tmp_path / "legacy.md"
    doc.write_text("LEGACY_TOKEN_8833\n", encoding="utf-8")
    binding = harness.attach_file(doc, session_id=sess.id)
    other_doc = tmp_path / "weather.md"
    other_doc.write_text("WEATHER_REPORT_SUNNY_77\n", encoding="utf-8")
    other_binding = harness.attach_file(other_doc, session_id=sess.id)
    store.append_messages(
        sess.id,
        [
            UserMessage("read legacy"),
            AssistantMessage(content=[ToolCall(id="c_l", name="read_attached_file", arguments={"ref": binding.artifact_id})]),
            ToolResultMessage(
                call_id="c_l",
                name="read_attached_file",
                content=[TextContent(text=f"artifact={binding.artifact_id}\nLEGACY_TOKEN_8833")],
            ),
            AssistantMessage.text("First turn saw LEGACY_TOKEN_8833"),
            UserMessage("what is the weather tomorrow?"),
            AssistantMessage(content=[ToolCall(id="c_w", name="read_attached_file", arguments={"ref": other_binding.id})]),
            ToolResultMessage(
                call_id="c_w",
                name="read_attached_file",
                content=[TextContent(text=f"binding={other_binding.id}\nWEATHER_REPORT_SUNNY_77")],
            ),
            AssistantMessage.text("Still sunny tomorrow, no secrets here"),
        ],
    )
    assert len(store.search_ledger_fts("LEGACY_TOKEN_8833")) >= 2
    store.revoke_files(binding.artifact_id, session_id=sess.id)
    assert store.search_ledger_fts("LEGACY_TOKEN_8833") == []
    sunny_hits = store.search_ledger_fts("Still sunny tomorrow")
    assert any("Still sunny tomorrow, no secrets here" in h.preview for h in sunny_hits)
    assert len(store.search_ledger_fts("WEATHER_REPORT_SUNNY_77")) == 1

    gate = PermissionGate()
    assert gate.evaluate("bash", "shell-exec", {"command": "grep reboot notes.txt"})[0] == "ask"
    for bad in ("rm -r -f /", "sudo rm -rf /", "find / -delete"):
        assert gate.evaluate("bash", "shell-exec", {"command": bad})[0] == "deny"


def test_session_allows_reset_on_new_and_resume_session(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")

    async def _run() -> None:
        rt.permissions.session_allows.add("bash:echo hi")
        s1 = await rt.new_session(title="sess1")
        assert rt.permissions.session_allows == set()

        rt.permissions.session_allows.add("write:*")
        rt.current_plan = [PlanItem(title="Step A", status="in_progress")]
        await rt.resume_session(s1.id)
        assert rt.permissions.session_allows == set()
        assert rt.current_plan == []
        await rt.aclose()

    asyncio.run(_run())


def test_memory_receipt_md_error_no_loop_enqueue_error_safe_and_33rd_job_not_starved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")

    sess = rt.store.create_session(ws, title="md-err")
    m = rt.store.append_messages(sess.id, [UserMessage("Staging gateway runs on port 19001.")])[0]
    job = rt.store.enqueue_memory_job(sess.id, [m.id])
    monkeypatch.setattr(rt.harness, "sync_all_topics", lambda: (_ for _ in ()).throw(OSError("disk full")))
    rcpt = rt.harness.distill_job(job)
    assert rcpt.facts_committed >= 1
    assert rt.store.get_memory_job(job.id).status == "done"  # type: ignore[union-attr]
    assert rt.store.list_pending_memory_jobs() == []

    monkeypatch.setattr(
        rt.store, "enqueue_memory_job", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db busy"))
    )
    res = asyncio.run(rt.prompt("Staging gateway runs on port 19002."))
    assert res.status == "completed"
    monkeypatch.undo()

    bad_ids: set[str] = set()
    for i in range(32):
        mi = rt.store.append_messages(sess.id, [UserMessage(f"Bad staging port {19100 + i}.")])[0]
        bad_ids.add(rt.store.enqueue_memory_job(sess.id, [mi.id]).id)
    good_msg = rt.store.append_messages(sess.id, [UserMessage("Healthy staging port 19999.")])[0]
    good_job = rt.store.enqueue_memory_job(sess.id, [good_msg.id])

    real_distill = rt.harness.distill_job
    monkeypatch.setattr(
        rt.harness,
        "distill_job",
        lambda j: (_ for _ in ()).throw(RuntimeError("boom")) if j.id in bad_ids else real_distill(j),
    )

    async def _drain() -> None:
        await rt._run_background_distill()
        await rt.aclose()

    asyncio.run(_drain())
    good_state = rt.store.get_memory_job(good_job.id)
    assert good_state is not None and good_state.status == "done"


def test_questions_not_distilled_and_fts_exclusion_filters_before_limit(tmp_path: Path) -> None:
    assert extract_candidate_facts("Which port does staging gateway listen on?") == []
    assert extract_candidate_facts("请问 staging 服务部署在哪个端口？") == []
    assert extract_candidate_facts("Staging gateway listens on port 18080.") != []

    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")
    sess = rt.store.create_session(ws, title="comp")
    old_msg = rt.store.append_messages(sess.id, [UserMessage("alpha_node links to beta_target")])[0]
    in_window_ids: set[str] = set()
    for i in range(40):
        rec = rt.store.append_messages(sess.id, [UserMessage(f"alpha_node alpha_node beta_target filler {i}")])[0]
        in_window_ids.add(rec.id)
    hits = rt.store.search_ledger_fts("alpha_node", exclude_message_ids=in_window_ids, limit=5)
    assert any(h.message_id == old_msg.id for h in hits)


def test_update_plan_respects_explicit_deny(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")
    rt.permissions = PermissionGate(mode="default", rules=PermissionRules(deny=("update_plan",)))
    rt._rebuild_agent_tools()
    plan_tool = next(t for t in rt._tools if t.name == "update_plan")
    with pytest.raises(PermissionError):
        asyncio.run(plan_tool.execute({"items": [{"title": "x", "status": "pending"}]}, None))


def test_reload_first_runs_setup_and_drains_pending_jobs_and_skill_body_not_distilled(tmp_path: Path) -> None:
    expanded = (
        '<skill name="demo" location="skills/demo/SKILL.md">\n'
        "Example config: staging gateway runs on port 19991.\n"
        "</skill>\n\n"
        "Please help check the repo."
    )
    assert extract_candidate_facts(expanded) == []

    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")
    sess = rt.store.create_session(ws, title="pending")
    msg = rt.store.append_messages(sess.id, [UserMessage("Staging gateway runs on port 19992.")])[0]
    job = rt.store.enqueue_memory_job(sess.id, [msg.id])

    async def _run() -> None:
        await rt.reload_extensions()
        await rt.wait_background_distill(timeout=5.0)
        await rt.aclose()

    asyncio.run(_run())
    assert rt._extensions_ready is True
    assert rt.harness.workspace_topics_dir.is_dir()
    assert rt.store.get_memory_job(job.id).status == "done"  # type: ignore[union-attr]


def test_expanded_skill_and_prompt_not_persisted_and_reexpanded_on_resume(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    skill_dir = ws / "skills" / "demo-guide"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-guide\ndescription: Demo guide skill\n---\n\nExample config: staging gateway runs on port 19991.\n",
        encoding="utf-8",
    )
    prompts_dir = ws / "prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "review.md").write_text(
        "---\ndescription: Review template\n---\n\nCheck staging port 18882 for: $ARGUMENTS\n",
        encoding="utf-8",
    )

    seen_calls: list[list[str]] = []

    class _RecordingProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
            seen_calls.append([str(m.content) for m in request.messages])
            inner = ScriptedProvider([AssistantMessage.text("Understood.")])
            async for ev in inner.stream(request, cancel):
                yield ev

    paths = AgentPaths(home=tmp_path / "home")
    rt = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=_RecordingProvider(),
        model="mock",
        trust_workspace_skills=True,
    )

    async def _run() -> str:
        await rt.prompt("/skill:demo-guide check it")
        await rt.prompt("/review PR #13")
        await rt.wait_background_distill(timeout=5.0)
        sid = rt.session.id
        await rt.aclose()
        return sid

    session_id = asyncio.run(_run())
    assert any("19991" in m for m in seen_calls[0])
    assert any("18882" in m for m in seen_calls[1])
    loaded = rt.store.load_messages(session_id)
    user_texts = [str(m.content) for m in loaded if isinstance(m, UserMessage)]
    assert user_texts == ["/skill:demo-guide check it", "/review PR #13"]
    assert rt.store.search_ledger_fts("19991") == []
    assert rt.store.search_ledger_fts("18882") == []
    assert rt.harness.recall_three_way("port 19991") == []
    assert rt.harness.recall_three_way("port 18882") == []
    facts_text = "\n".join(f.fact_text for f in rt.list_semantic_facts())
    assert "19991" not in facts_text
    assert "18882" not in facts_text

    resumed_calls: list[list[str]] = []

    class _ResumeProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
            resumed_calls.append([str(m.content) for m in request.messages])
            inner = ScriptedProvider([AssistantMessage.text("Resumed ok.")])
            async for ev in inner.stream(request, cancel):
                yield ev

    rt2 = AgentRuntime(
        cwd=ws,
        paths=paths,
        provider=_ResumeProvider(),
        model="mock",
        session_id=session_id,
        require_existing_session=True,
        trust_workspace_skills=True,
    )

    async def _run_resumed() -> None:
        await rt2.prompt("continue from above")
        await rt2.wait_background_distill(timeout=5.0)
        await rt2.aclose()

    asyncio.run(_run_resumed())
    combined_resumed = "\n".join(resumed_calls[-1])
    assert "19991" in combined_resumed
    assert "18882" in combined_resumed
