from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pi_python import AssistantMessage, CancelToken, ModelRequest, ScriptedProvider, TextContent, ToolCall, ToolResultMessage, UserMessage
from pi_python.providers import OpenAICompletionsProvider
from pi_python.providers.transport import HTTPTransport

from personal_agent.config import AppConfig, ModelProfile, fetch_api_models, load_config, save_config
from personal_agent.paths import AgentPaths
from personal_agent.provider_router import FailoverProvider, ProviderTarget
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import CheckpointItem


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
        cached = AgentRuntime(
            cwd=workspace, paths=paths, provider=capture, session_id=reader.session.id,
        )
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
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text='data: {"error":{"message":"Rate limit exceeded"}}\n\n')

    def backup(_request):
        calls.append("backup")
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text='data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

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

    runtime = AgentRuntime(cwd=tmp_path, paths=AgentPaths(home=tmp_path / "state"),
                           provider=ScriptedProvider([
                               AssistantMessage(content=[ToolCall("save", "save_checkpoint", {
                                   "task_id": "fixture", "goal": "New goal",
                               })]),
                               AssistantMessage.text("Saved"),
                           ]))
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
        "active_profile": "endpoint", "profiles": {"endpoint": {
            "base_url": "https://legacy.example.invalid",
        }},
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


def test_polish_status_code_regex_memory_lines_assistant_budget_artifact_redact_and_guard(
    tmp_path: Path,
) -> None:
    """Verify PR #9 polish items: status_code=429, line-boundary MEMORY.md, assistant budget shrink, artifact_id & legacy next-turn redaction, shell guard."""
    from pi_python import ThinkingContent
    from personal_agent.harness import ContextHarness, MemoryPreferencesStore
    from personal_agent.permissions import PermissionGate
    from personal_agent.provider_router import is_failover_error_text
    from personal_agent.storage import LocalBlobStore, SQLiteSessionStore

    # 1. status_code=429 and Request failed: 500 recognized; bare 500 tokens rejected
    assert is_failover_error_text("Request failed with status_code=429") is True
    assert is_failover_error_text("Request failed: 500") is True
    assert is_failover_error_text("status_code: 503") is True
    assert is_failover_error_text("Prompt exceeds 500 tokens") is False

    # 2. MEMORY.md truncation preserves complete lines (never cuts mid-line)
    mem = MemoryPreferencesStore(tmp_path / "MEMORY.md", max_chars=120)
    mem.add_preference("line_one_alpha_padding_1111111111")
    mem.add_preference("line_two_beta_padding_2222222222")
    mem.add_preference("line_three_gamma_newest")
    loaded = mem.load_text()
    data_lines = [ln for ln in loaded.splitlines() if not ln.startswith("... [")]
    assert all(ln.startswith("- ") for ln in data_lines)
    assert "- line_three_gamma_newest" in data_lines

    # 3. _fit_latest_turn shrinks oversized AssistantMessage ThinkingContent/TextContent without error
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

    # 4. Revocation recognizes artifact_id AND keeps later unrelated turns / other attachments intact
    doc = tmp_path / "legacy.md"
    doc.write_text("LEGACY_TOKEN_8833\n", encoding="utf-8")
    binding = harness.attach_file(doc, session_id=sess.id)
    other_doc = tmp_path / "weather.md"
    other_doc.write_text("WEATHER_REPORT_SUNNY_77\n", encoding="utf-8")
    other_binding = harness.attach_file(other_doc, session_id=sess.id)
    # Turn 1 reads legacy.md (legacy row without ledger_file_sources); Turn 2 is completely unrelated + reads weather.md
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
    # Unrelated later reply and other attachment MUST remain intact and searchable!
    sunny_hits = store.search_ledger_fts("Still sunny tomorrow")
    assert any("Still sunny tomorrow, no secrets here" in h.preview for h in sunny_hits)
    assert len(store.search_ledger_fts("WEATHER_REPORT_SUNNY_77")) == 1

    # 5. Default PermissionGate deny rules block destructive shell commands without false positives
    gate = PermissionGate()
    assert gate.evaluate("bash", "shell-exec", {"command": "grep reboot notes.txt"})[0] == "ask"
    for bad in ("rm -r -f /", "sudo rm -rf /", "find / -delete"):
        assert gate.evaluate("bash", "shell-exec", {"command": bad})[0] == "deny"
