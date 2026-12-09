from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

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
    assert store.schema_version() == 4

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
        ref_before = str(provider.captured_calls[-1][1].content)
        assert isinstance(provider.captured_calls[-1][1], UserMessage)
        assert "SERVICE_PORT=8080" not in sys_text_before

        # Verify Session B sees preference, checkpoint progress, next step, active deploy.md, and FTS5 recall hit
        assert "uv" in sys_text_before
        assert "服务部署已完成" in ref_before
        assert "服务端口配置为 8080" in ref_before
        assert "执行 /health 端到端健康检查" in ref_before
        assert "deploy.md" in ref_before
        assert "SERVICE_PORT=8080" not in ref_before
        assert evidence_msg_id in ref_before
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
        # Dynamic references sit right before the latest UserMessage (preserving prior turn prefix for KV cache)
        ref_after = str(provider.captured_calls[-1][-2].content)
        assert ref_after.startswith("Reference material")

        # Must KEEP permanent preference and tool/message-evidenced deploy progress
        assert "uv" in sys_text_after
        assert "服务部署已完成" in ref_after
        assert "执行 /health 端到端健康检查" in ref_after

        # Must REMOVE deploy.md and checkpoint item supported ONLY by revoked deploy.md
        assert "deploy.md" not in ref_after
        assert "SERVICE_PORT=8080" not in ref_after
        assert "服务端口配置为 8080" not in ref_after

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


def test_revoke_all_versions_and_session_isolation(tmp_path: Path) -> None:
    """PR #7 fixes #1 & #2: revoking by filename revokes all versions in scope without affecting other sessions."""
    paths = AgentPaths(home=tmp_path / "agent_home")
    provider = CapturingProvider()
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="mock-scope")

    try:
        deploy = tmp_path / "deploy.md"
        deploy.write_text("PORT=8080\n", encoding="utf-8")
        b_v1 = runtime.attach_file(deploy)
        assert b_v1.version == 1

        deploy.write_text("PORT=9090\n", encoding="utf-8")
        b_v2 = runtime.attach_file(deploy)
        assert b_v2.version == 2

        notes = tmp_path / "notes.md"
        notes.write_text("Session A secret notes\n", encoding="utf-8")
        notes_a = runtime.attach_file(notes)
        session_a_id = runtime.session.id

        # Revoke deploy.md -> BOTH v1 and v2 must be revoked
        revoked = runtime.revoke_files("deploy.md")
        assert len(revoked) == 2
        assert {r.id for r in revoked} == {b_v1.id, b_v2.id}
        active_names = [f.filename for f in runtime.list_attached_files(active_only=True)]
        assert "deploy.md" not in active_names

        # Assembled context must not leak v1's 8080 or v2's 9090
        assembled = runtime.harness.build_context(
            [UserMessage("check deploy")],
            base_system_prompt="base",
            session_id=session_a_id,
        )
        sys_text = str(assembled[0].content)
        assert "PORT=8080" not in sys_text
        assert "PORT=9090" not in sys_text
        with pytest.raises(PermissionError, match="revoked"):
            runtime.harness.read_bound_file("deploy.md")

        # Switch to an unrelated Session B: cannot read or revoke Session A's notes.md
        sess_b = runtime.store.create_session(tmp_path, title="Session B")
        runtime.session = sess_b
        runtime.harness.active_session_id = sess_b.id
        runtime.set_active_task("")

        with pytest.raises(FileNotFoundError):
            runtime.harness.read_bound_file("notes.md")
        with pytest.raises(KeyError):
            runtime.revoke_files("notes.md")

        # Session A's notes.md is still active and readable from Session A
        assert (
            "Session A secret notes"
            in runtime.harness.read_bound_file("notes.md", session_id=session_a_id)
        )
        assert runtime.store.get_file_binding(notes_a.id) is not None
        assert runtime.store.get_file_binding(notes_a.id).status == "active"  # type: ignore[union-attr]
    finally:
        pass


@pytest.mark.asyncio
async def test_revocation_redacts_ledger_and_purges_fts(tmp_path: Path) -> None:
    """PR #7 fix #3: revoking a file removes its tool-read content from FTS5 and redacts ledger messages."""
    paths = AgentPaths(home=tmp_path / "agent_home")
    provider = CapturingProvider()
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="mock-redact")

    try:
        secret_file = tmp_path / "secrets.md"
        secret_file.write_text("TOP_SECRET_TOKEN_XYZ_999\n", encoding="utf-8")
        binding = runtime.attach_file(secret_file)

        # Simulate a tool call that read the attached file and was persisted to the ledger + FTS5
        file_output = runtime.harness.read_bound_file("secrets.md")
        persisted = runtime.store.append_messages(
            runtime.session.id,
            [
                AssistantMessage(
                    content=[ToolCall(id="c_read", name="read_attached_file", arguments={"ref": "secrets.md"})]
                ),
                ToolResultMessage(
                    call_id="c_read",
                    name="read_attached_file",
                    content=[TextContent(text=file_output)],
                ),
                AssistantMessage.text("Legacy paraphrase for the artifact."),
            ],
        )
        tool_msg_id = persisted[1].id

        # Before revocation: searchable via FTS5 and readable via fetch_messages
        assert len(runtime.search_ledger("TOP_SECRET_TOKEN_XYZ_999")) == 1

        # Revoke -> FTS row deleted and ledger payload redacted
        runtime.revoke_files("secrets.md")
        assert runtime.search_ledger("TOP_SECRET_TOKEN_XYZ_999") == []
        assert runtime.search_ledger("paraphrase") == []

        fetched = runtime.store.get_messages_by_ids([tool_msg_id])
        assert len(fetched) == 1
        assert "TOP_SECRET_TOKEN_XYZ_999" not in fetched[0].full_text()
        assert "[REDACTED:" in fetched[0].full_text()

        # Ledger messages still decode cleanly via pi_python
        decoded = runtime.store.load_messages(runtime.session.id)
        assert len(decoded) == 3
    finally:
        await runtime.aclose()


def test_fts5_v1_upgrade_backfill_and_cjk_trigram_search(tmp_path: Path) -> None:
    """PR #7 fixes #4 & #5: upgrading a v1 DB backfills FTS5, and Chinese substrings match via trigram."""
    import json
    import sqlite3
    from pi_python import encode_messages

    db_path = tmp_path / "legacy_v1.db"
    # Construct a legacy v1 schema database without ledger_fts
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE ledger_messages (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            role TEXT NOT NULL,
            text_preview TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute("INSERT INTO schema_meta VALUES ('schema_version', '1');")
    conn.execute(
        "INSERT INTO sessions VALUES ('ses_old', 'old', ?, 'magpie', 'm', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');",
        (str(tmp_path),),
    )
    env = json.loads(encode_messages([UserMessage("请先部署服务再检查端口配置")]))
    payload = json.dumps({"schema_version": env["schema_version"], "message": env["messages"][0]}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO ledger_messages VALUES ('msg_old_1', 'ses_old', 1, 'user', '请先部署服务再检查端口配置', ?, '2026-01-01T00:00:00Z');",
        (payload,),
    )
    conn.commit()
    conn.close()

    # Open with SQLiteSessionStore -> auto-upgrades to v3 and backfills trigram FTS5
    store = SQLiteSessionStore(db_path)
    assert store.schema_version() == 4

    # Chinese 4-char substring match ("部署服务") works via trigram!
    cjk_hits = store.search_ledger_fts("部署服务")
    assert [h.message_id for h in cjk_hits] == ["msg_old_1"]

    # Chinese 2-char short-token fallback ("端口") also works!
    short_hits = store.search_ledger_fts("端口")
    assert [h.message_id for h in short_hits] == ["msg_old_1"]


def test_fts5_sql_exclusion_and_trimmed_messages_remain_recallable(tmp_path: Path) -> None:
    """PR #7 fix #6: SQL-level exclusion prevents crowding out, and budget-trimmed messages remain recallable."""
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

    # 1. SQL-level exclusion before LIMIT: 25 excluded matches must not crowd out 1 older match
    s_old = store.create_session(tmp_path, title="old")
    old_rec = store.append_messages(s_old.id, [UserMessage("KEY_CROWD_999 oldest root cause")])[0]

    s_cur = store.create_session(tmp_path, title="cur")
    cur_recs = store.append_messages(
        s_cur.id, [UserMessage(f"KEY_CROWD_999 window msg {i}") for i in range(25)]
    )
    hits = store.search_ledger_fts(
        "KEY_CROWD_999",
        exclude_message_ids={r.id for r in cur_recs},
        limit=3,
    )
    assert [h.message_id for h in hits] == [old_rec.id]

    # 2. Budget-trimmed message in the SAME session remains recallable by FTS5
    s_trim = store.create_session(tmp_path, title="trim")
    big_pad = "z" * 9000
    msg_list: list[Message] = [
        UserMessage(f"LEGACY_TRIM_CODE_777 {big_pad}"),
        AssistantMessage.text("ok " + big_pad),
        UserMessage("请回忆 LEGACY_TRIM_CODE_777"),
    ]
    persisted = store.append_messages(s_trim.id, msg_list)
    assembled = harness.build_context(
        msg_list,
        base_system_prompt="base",
        session_id=s_trim.id,
        history_message_ids=[r.id for r in persisted],
    )
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.omitted_count >= 1
    assert persisted[0].id in harness.last_recalled_ids
    assert persisted[0].id in str(assembled[1].content)
    compaction = store.latest_compaction(s_trim.id)
    assert compaction is not None
    assert persisted[0].id in compaction.covered_message_ids


def test_minor_hardening_size_limit_binary_preview_suffix_id_and_system_cap(tmp_path: Path) -> None:
    """PR #7 minor fixes: size limit, suffix-safe artifact_id, binary preview guard, and system token cap."""
    # Size limit & suffix-safe artifact_id
    blobs = LocalBlobStore(tmp_path / "blobs", max_bytes=64)
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        blobs.put_bytes(b"a" * 65)

    b_txt = blobs.put_bytes(b"same content", suffix=".txt")
    b_md = blobs.put_bytes(b"same content", suffix=".md")
    assert b_txt.sha256 == b_md.sha256
    assert b_txt.artifact_id != b_md.artifact_id

    # Binary file preview guard
    store = SQLiteSessionStore(tmp_path / "agent.db")
    harness = ContextHarness(
        store=store,
        blobs=LocalBlobStore(tmp_path / "blobs2"),
        memory_md_path=tmp_path / "MEMORY.md",
        context_window=3_000,
        output_reserve=500,
        safety_margin=450,
    )
    sess = store.create_session(tmp_path, title="hardening")
    bin_file = tmp_path / "payload.bin"
    bin_file.write_bytes(b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\xff\xfe")
    harness.attach_file(bin_file, session_id=sess.id)

    assembled = harness.build_context(
        [UserMessage("hi")],
        base_system_prompt="base " + ("s" * 20_000),  # oversized system prompt!
        session_id=sess.id,
    )
    sys_text = str(assembled[0].content)
    assert "truncated to fit system token budget" in sys_text
    assert harness.last_budget_decision is not None
    assert harness.last_budget_decision.estimated_tokens <= harness.last_budget_decision.hard_limit
    assert "[binary file:" in str(harness.read_bound_file("payload.bin", session_id=sess.id))


@pytest.mark.asyncio
async def test_context_harness_preserves_tool_declarations_and_syncs_response_model(tmp_path: Path) -> None:
    """Regression: transform_context must preserve SystemMessage.tools_added and sync msg.response_model."""

    class ToolInspectingProvider:
        def __init__(self) -> None:
            self.seen_tool_names: list[list[str]] = []
            self.seen_systems: list[str] = []

        async def stream(
            self,
            request: ModelRequest,
            cancel: CancelToken,
        ) -> AsyncIterator[ModelEvent]:
            self.seen_tool_names.append([t.name for t in request.tools])
            sys_msg = next((m for m in request.messages if isinstance(m, SystemMessage)), None)
            self.seen_systems.append(str(sys_msg.content) if sys_msg else "")
            msg = AssistantMessage(
                content=[TextContent(text="ok")],
                stop_reason="stop",
                provider="magpie",
                model="deepseek/deepseek-chat",
                response_model="deepseek/deepseek-flash",
            )
            inner = ScriptedProvider([msg])
            async for ev in inner.stream(request, cancel):
                yield ev

    paths = AgentPaths(home=tmp_path / "agent_home")
    provider = ToolInspectingProvider()
    runtime = AgentRuntime(cwd=tmp_path, paths=paths, provider=provider, model="deepseek/deepseek-chat")

    try:
        await runtime.prompt("列出目录")
        # All default tools must reach ModelRequest.tools.
        assert provider.seen_tool_names
        assert {"read", "write", "edit", "search_ledger", "fetch_messages", "read_attached_file", "save_checkpoint"}.issubset(
            set(provider.seen_tool_names[0])
        )
        # response_model must override requested model in resolved_model_name and active_label
        assert runtime.resolved_model_name == "deepseek/deepseek-flash"
        assert "thinking:" in runtime.active_label

        # Next turn's system prompt must carry the resolved API model identity
        await runtime.prompt("你是哪个模型？")
        assert "Active Model (API): deepseek/deepseek-flash" in provider.seen_systems[-1]
    finally:
        await runtime.aclose()


def test_ledger_recall_preserves_preview_beyond_100_chars(tmp_path: Path) -> None:
    """3-way ledger recall should keep up to 240 chars so technical identifiers past char 100 are not cut off."""
    paths = AgentPaths(home=tmp_path / "agent_home")
    store = SQLiteSessionStore(paths.database_path, workspace=tmp_path)
    blobs = LocalBlobStore(paths.blobs_dir)
    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=paths.memory_md_path,
        topics_dir=paths.topics_dir,
        context_window=10_000,
    )
    prior_session = store.create_session(tmp_path, title="Prior")
    long_fact = (
        "Architecture note [N2_hash]: For object migration v3 across all shard namespaces, "
        "the canonical digest prefix tag is SHA256-GLX-904."
    )
    assert len(long_fact) > 120
    store.append_messages(prior_session.id, [UserMessage(long_fact)])

    cur_session = store.create_session(tmp_path, title="Current")
    built = harness.build_context(
        [UserMessage("What is the canonical digest prefix tag for object migration v3?")],
        base_system_prompt="base",
        session_id=cur_session.id,
    )
    ref_block = next(
        (m.content for m in built[1:] if isinstance(m, UserMessage) and isinstance(m.content, str) and m.content.startswith("Reference material")),
        "",
    )
    assert "SHA256-GLX-904" in ref_block


def test_references_placed_before_latest_user_message_preserves_kv_prefix_cache_and_tool_adjacency(
    tmp_path: Path,
) -> None:
    """Dynamic per-turn references must sit right before the latest UserMessage so prior history stays KV-cacheable."""
    from pi_python import AssistantMessage, TextContent, ToolCall, ToolResultMessage, validate_history

    paths = AgentPaths(home=tmp_path / "agent_home")
    store = SQLiteSessionStore(paths.database_path, workspace=tmp_path)
    blobs = LocalBlobStore(paths.blobs_dir)
    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=paths.memory_md_path,
        topics_dir=paths.topics_dir,
        context_window=20_000,
    )
    prior_sess = store.create_session(tmp_path, title="Archive")
    store.append_messages(
        prior_sess.id,
        [
            UserMessage("Archive alpha: gateway telemetry listens on port 28471."),
            UserMessage("Archive beta: shard migration digest tag is SHA256-GLX-904."),
        ],
    )

    cur_sess = store.create_session(tmp_path, title="LongLive")
    shared_history = [
        UserMessage("Let's inspect the build logs."),
        AssistantMessage.text("Logs look clean across 50 modules."),
        UserMessage("Check integration suite status."),
        AssistantMessage.text("All 298 tests passed."),
    ]

    built_q1 = harness.build_context(
        [*shared_history, UserMessage("What port does gateway telemetry listen on?")],
        base_system_prompt="base",
        session_id=cur_sess.id,
    )
    built_q2 = harness.build_context(
        [*shared_history, UserMessage("What is the shard migration digest tag?")],
        base_system_prompt="base",
        session_id=cur_sess.id,
    )

    # Prefix [system, *shared_history] (first 5 messages) MUST be identical across both queries!
    assert len(built_q1) == 7 and len(built_q2) == 7
    assert [m.content for m in built_q1[:5]] == [m.content for m in built_q2[:5]]
    assert isinstance(built_q1[5], UserMessage) and str(built_q1[5].content).startswith("Reference material")
    assert "28471" in str(built_q1[5].content)
    assert isinstance(built_q2[5], UserMessage) and str(built_q2[5].content).startswith("Reference material")
    assert "SHA256-GLX-904" in str(built_q2[5].content)

    # Inside a tool loop, references must stay BEFORE the turn's UserMessage (never splitting tool_call -> tool_result)
    tool_history = [
        *shared_history,
        UserMessage("Verify gateway telemetry port."),
        AssistantMessage(content=[ToolCall(id="tc_1", name="read", arguments={"path": "a.py"})]),
        ToolResultMessage(call_id="tc_1", name="read", content=[TextContent(text="ok")], is_error=False),
    ]
    built_tool = harness.build_context(
        tool_history,
        base_system_prompt="base",
        session_id=cur_sess.id,
    )
    validate_history(built_tool)
    assert isinstance(built_tool[5], UserMessage) and str(built_tool[5].content).startswith("Reference material")
    assert isinstance(built_tool[6], UserMessage) and "Verify gateway telemetry port." in str(built_tool[6].content)
