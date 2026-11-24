from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    CancelToken,
    Message,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from personal_agent.commands import create_default_command_registry
from personal_agent.harness import ContextHarness
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import CheckpointItem, LocalBlobStore, SQLiteSessionStore


class CapturingProvider:
    """Offline mock provider that records exact ModelRequest messages sent per turn."""

    def __init__(self, reply: str = "acknowledged") -> None:
        self.reply = reply
        self.captured_calls: list[list[Message]] = []

    async def stream(
        self,
        request: ModelRequest,
        cancel: CancelToken,
    ) -> AsyncIterator[ModelEvent]:
        self.captured_calls.append(list(request.messages))
        inner = ScriptedProvider([AssistantMessage.text(self.reply)])
        async for ev in inner.stream(request, cancel):
            yield ev


def test_blob_store_put_get_integrity_and_path_guard(tmp_path: Path) -> None:
    blobs = LocalBlobStore(tmp_path / "blobs")
    src = tmp_path / "sample.md"
    src.write_text("hello blob store", encoding="utf-8")

    stored = blobs.put_file(src)
    assert stored.artifact_id.startswith("art_")
    assert blobs.exists(stored.object_key)
    assert blobs.get_text(stored.object_key, expected_sha256=stored.sha256) == "hello blob store"

    # Tamper with stored file on disk -> SHA-256 check must fail
    blob_file = blobs.root / stored.object_key
    blob_file.write_text("tampered content", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity check failed"):
        blobs.get_bytes(stored.object_key, expected_sha256=stored.sha256)

    # Path traversal must be rejected
    with pytest.raises(ValueError, match="Invalid blob object_key"):
        blobs.get_bytes("../../etc/passwd")


def test_sqlite_fts5_search_dedup_and_compaction_records(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "agent.db")
    assert store.schema_version() == 2

    s1 = store.create_session(tmp_path, title="ops")
    inserted = store.append_messages(
        s1.id,
        [
            UserMessage("部署报错 ERR_ECONNREFUSED_502 请排查端口"),
            AssistantMessage(content=[TextContent(text="已定位 ERR_ECONNREFUSED_502 与上游端口有关")]),
        ],
    )
    assert len(inserted) == 2

    hits = store.search_ledger_fts("ERR_ECONNREFUSED_502", limit=10)
    assert len(hits) == 2
    assert len({h.message_id for h in hits}) == 2

    # Excluding first message ID keeps only the second hit
    filtered = store.search_ledger_fts(
        "ERR_ECONNREFUSED_502", exclude_message_ids={inserted[0].id}, limit=10
    )
    assert [h.message_id for h in filtered] == [inserted[1].id]

    # fetch_messages roundtrip
    fetched = store.get_messages_by_ids([inserted[0].id])
    assert len(fetched) == 1
    assert "ERR_ECONNREFUSED_502" in fetched[0].full_text()

    # Compaction record persistence
    cmp = store.save_compaction_record(
        session_id=s1.id,
        summary="已压缩早期排障消息",
        covered_message_ids=[inserted[0].id, inserted[1].id],
        summarized_message_ids=[inserted[0].id],
        omitted_message_ids=[inserted[1].id],
        tokens_before=12000,
        tokens_after=1800,
    )
    latest = store.latest_compaction(s1.id)
    assert latest is not None
    assert latest.id == cmp.id
    assert latest.covered_message_ids == (inserted[0].id, inserted[1].id)


def test_file_binding_versioning_and_budget_atomic_trimming(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "agent.db")
    blobs = LocalBlobStore(tmp_path / "blobs")
    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=tmp_path / "MEMORY.md",
        context_window=3_000,
        output_reserve=500,
        safety_margin=450,
    )
    sess = store.create_session(tmp_path, title="budget-test")

    f1 = tmp_path / "spec.md"
    f1.write_text("v1 content", encoding="utf-8")
    b1 = harness.attach_file(f1, session_id=sess.id)
    assert b1.version == 1

    f1.write_text("v2 updated content", encoding="utf-8")
    b2 = harness.attach_file(f1, session_id=sess.id)
    assert b2.version == 2
    assert b2.artifact_id != b1.artifact_id

    # Build a history with an Assistant tool call + ToolResult pair exceeding hard_limit
    big_chunk = "x" * 8000
    messages: list[Message] = [
        UserMessage("first question " + big_chunk),
        AssistantMessage(
            content=[ToolCall(id="call_1", name="read", arguments={"path": "spec.md"})]
        ),
        ToolResultMessage(
            call_id="call_1",
            name="read",
            content=[TextContent(text="tool output " + big_chunk)],
        ),
        UserMessage("latest question"),
    ]
    assembled = harness.build_context(
        messages,
        base_system_prompt="You are a test assistant.",
        session_id=sess.id,
    )
    assert isinstance(assembled[0], SystemMessage)
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.needs_compaction is True
    assert harness.last_budget_decision.omitted_count >= 2
    # Ensure no orphan ToolResultMessage remains without its preceding AssistantMessage
    non_system = assembled[1:]
    assert not isinstance(non_system[0], ToolResultMessage)
    assert isinstance(non_system[-1], UserMessage)


@pytest.mark.asyncio
async def test_m2a_e2e_cross_session_recall_and_active_revocation(tmp_path: Path) -> None:
    """End-to-end verification matching design.md Section 1.5 acceptance criteria."""
    paths = AgentPaths(home=tmp_path / "agent_home")
    provider = CapturingProvider()
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="mock-m2a")
    commands = create_default_command_registry()

    try:
        # --- Session A ---
        # 1. Record permanent user preference in MEMORY.md
        mem_res = await commands.execute(runtime, "/memory add 始终优先使用 uv 管理 Python 依赖")
        assert not mem_res.is_error
        assert "MEMORY.md" in mem_res.output

        # 2. Bind task-deploy and attach temporary file deploy.md containing port config
        runtime.set_active_task("task-deploy")
        deploy_file = tmp_path / "deploy.md"
        deploy_file.write_text("# Deploy Guide\nSERVICE_PORT=8080\nENV=staging\n", encoding="utf-8")
        att_res = await commands.execute(runtime, f"/attach {deploy_file}")
        assert not att_res.is_error
        assert "deploy.md" in att_res.output

        bindings = runtime.list_attached_files(active_only=True)
        assert len(bindings) == 1
        deploy_binding = bindings[0]

        # 3. Record an error code in Session A's ledger
        await runtime.prompt("部署过程中遇到错误码 ERR_GATEWAY_502_TIMEOUT，已通过重试完成发布")
        sess_a_records = runtime.store.list_ledger_records(runtime.session.id)
        assert len(sess_a_records) >= 2
        evidence_msg_id = sess_a_records[0].id

        # 4. Save task checkpoint with mixed evidence:
        #    - "服务部署已完成" has independent evidence_msg_id
        #    - "服务端口配置为 8080" is supported ONLY by deploy.md artifact_id
        runtime.save_task_checkpoint(
            task_id="task-deploy",
            goal="完成 staging 环境发布与健康检查",
            confirmed_progress=[
                CheckpointItem(text="服务部署已完成", evidence_msg_id=evidence_msg_id),
                CheckpointItem(text="服务端口配置为 8080", artifact_id=deploy_binding.artifact_id),
            ],
            next_steps=[CheckpointItem(text="执行 /health 端到端健康检查")],
        )

        # --- Session B (new session, resuming same task) ---
        new_res = await commands.execute(runtime, "/new Session B")
        assert not new_res.is_error
        cp_res = await commands.execute(runtime, "/checkpoint task-deploy")
        assert not cp_res.is_error

        await runtime.prompt("继续推进，并回顾上次 ERR_GATEWAY_502_TIMEOUT 的情况")
        sys_before_revoke = provider.captured_calls[-1][0]
        assert isinstance(sys_before_revoke, SystemMessage)
        sys_text_before = str(sys_before_revoke.content)

        # Verify Session B sees preference, checkpoint progress, next step, active deploy.md, and FTS5 recall hit
        assert "uv" in sys_text_before
        assert "服务部署已完成" in sys_text_before
        assert "服务端口配置为 8080" in sys_text_before
        assert "执行 /health 端到端健康检查" in sys_text_before
        assert "deploy.md" in sys_text_before
        assert "SERVICE_PORT=8080" in sys_text_before
        assert evidence_msg_id in sys_text_before
        # Strict deduplication by message_id in recall
        assert len(runtime.harness.last_recalled_ids) == len(set(runtime.harness.last_recalled_ids))

        # Tool read_attached_file works before revocation
        assert "SERVICE_PORT=8080" in runtime.harness.read_bound_file("deploy.md")

        # --- Active Revocation of deploy.md ---
        rev_res = await commands.execute(runtime, "/revoke deploy.md")
        assert not rev_res.is_error

        # Next turn after revocation
        await runtime.prompt("下一步做什么？")
        sys_after_revoke = provider.captured_calls[-1][0]
        assert isinstance(sys_after_revoke, SystemMessage)
        sys_text_after = str(sys_after_revoke.content)

        # Must KEEP permanent preference and tool/message-evidenced deploy progress
        assert "uv" in sys_text_after
        assert "服务部署已完成" in sys_text_after
        assert "执行 /health 端到端健康检查" in sys_text_after

        # Must REMOVE deploy.md and checkpoint item supported ONLY by revoked deploy.md
        assert "deploy.md" not in sys_text_after
        assert "SERVICE_PORT=8080" not in sys_text_after
        assert "服务端口配置为 8080" not in sys_text_after

        # Tool read_attached_file MUST reject revoked file
        with pytest.raises(PermissionError, match="revoked"):
            runtime.harness.read_bound_file("deploy.md")
        with pytest.raises(PermissionError, match="revoked"):
            runtime.harness.read_bound_file(deploy_binding.artifact_id)

        # /health reports context_harness extension healthy
        health_res = await commands.execute(runtime, "/health")
        assert not health_res.is_error
        assert "context_harness" in health_res.output
    finally:
        await runtime.aclose()
