from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    validate_history,
)

from personal_agent.harness import ContextHarness
from personal_agent.paths import AgentPaths
from personal_agent.storage import CheckpointItem, LocalBlobStore, SQLiteSessionStore
from personal_agent.storage.models import _extract_fts_and_short_terms


def _make_harness(tmp_path: Path, *, context_window: int = 20_000) -> tuple[SQLiteSessionStore, ContextHarness]:
    paths = AgentPaths(home=tmp_path / "agent_home")
    store = SQLiteSessionStore(paths.database_path, workspace=tmp_path)
    blobs = LocalBlobStore(paths.blobs_dir)
    harness = ContextHarness(
        store=store,
        blobs=blobs,
        memory_md_path=paths.memory_md_path,
        topics_dir=paths.topics_dir,
        context_window=context_window,
    )
    return store, harness


def test_mid_turn_freeze_keeps_prefix_byte_identical_and_skips_repeat_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, harness = _make_harness(tmp_path)
    try:
        prior = store.create_session(tmp_path, title="Archive")
        store.append_messages(
            prior.id,
            [UserMessage("Archive alpha: telemetry gateway listens on port 28471.")],
        )

        cur = store.create_session(tmp_path, title="Current")
        recall_calls = 0
        real_recall = harness.recall_three_way

        def _spy_recall(*args: Any, **kwargs: Any) -> Any:
            nonlocal recall_calls
            recall_calls += 1
            return real_recall(*args, **kwargs)

        monkeypatch.setattr(harness, "recall_three_way", _spy_recall)

        # Step 1: initial user turn
        step1_msgs = [UserMessage("What port does telemetry gateway listen on?")]
        built_s1 = harness.build_context(step1_msgs, base_system_prompt="SYS", session_id=cur.id)
        assert recall_calls == 1
        assert len(built_s1) == 3  # [Sys, Refs_1, User_1]
        assert "28471" in str(built_s1[1].content)

        # Step 2: tool call + result added inside the same user turn -> must reuse frozen Refs_1!
        step2_msgs = [
            *step1_msgs,
            AssistantMessage(content=[ToolCall(id="tc_1", name="bash", arguments={"command": "echo ok"})]),
            ToolResultMessage(call_id="tc_1", name="bash", content=[TextContent(text="exit_code=0\nok")]),
        ]
        built_s2 = harness.build_context(step2_msgs, base_system_prompt="SYS", session_id=cur.id)
        assert recall_calls == 1  # Zero repeat recall on Step 2!
        assert [m.content for m in built_s2[:3]] == [m.content for m in built_s1]
        validate_history(built_s2)

        # Step 3: another tool step in the same turn -> still 0 repeat recalls & identical prefix!
        step3_msgs = [
            *step2_msgs,
            AssistantMessage(content=[ToolCall(id="tc_2", name="read", arguments={"path": "a.py"})]),
            ToolResultMessage(call_id="tc_2", name="read", content=[TextContent(text="print(1)")]),
        ]
        built_s3 = harness.build_context(step3_msgs, base_system_prompt="SYS", session_id=cur.id)
        assert recall_calls == 1
        assert [m.content for m in built_s3[:5]] == [m.content for m in built_s2]
        validate_history(built_s3)
    finally:
        store.close()


def test_cross_turn_append_only_refs_preserve_kv_prefix_and_deduplicate_same_session(
    tmp_path: Path,
) -> None:
    store, harness = _make_harness(tmp_path)
    try:
        prior = store.create_session(tmp_path, title="Archive")
        store.append_messages(
            prior.id,
            [
                UserMessage("Archive alpha: telemetry gateway listens on port 28471."),
                UserMessage("Archive beta: shard migration digest tag is SHA256-GLX-904."),
            ],
        )

        cur = store.create_session(tmp_path, title="Live")
        doc1 = tmp_path / "spec.md"
        doc1.write_text("SPEC_V1\n", encoding="utf-8")
        harness.attach_file(doc1, session_id=cur.id)
        store.save_task_checkpoint(
            task_id="task-kv",
            session_id=cur.id,
            goal="Ship KV fix",
            confirmed_progress=[CheckpointItem(text="Step 1 done")],
        )

        # Turn 1
        t1_user = UserMessage("What port does telemetry gateway listen on?")
        built_t1 = harness.build_context(
            [t1_user],
            base_system_prompt="SYS",
            session_id=cur.id,
            task_id="task-kv",
        )
        assert len(built_t1) == 3  # [Sys, Refs_1, User_1]
        refs1 = str(built_t1[1].content)
        assert "28471" in refs1
        assert "spec.md" in refs1
        assert "Ship KV fix" in refs1

        # Turn 2: follow-up on same topic with unchanged files & checkpoint ->
        # Refs_1 MUST stay in place before User_1 (byte-identical prefix!) AND Turn 2 shouldn't repeat unchanged refs.
        t1_asst = AssistantMessage.text("It listens on port 28471.")
        t2_user = UserMessage("Confirm telemetry gateway port again.")
        built_t2 = harness.build_context(
            [t1_user, t1_asst, t2_user],
            base_system_prompt="SYS",
            session_id=cur.id,
            task_id="task-kv",
        )
        # Prefix [Sys, Refs_1, User_1] is preserved verbatim across turns!
        assert [m.content for m in built_t2[:3]] == [m.content for m in built_t1]
        assert built_t2[3].content == t1_asst.content
        # No duplicate Reference material emitted for Turn 2 since 28471, spec.md, and checkpoint v1 are already in context
        assert len(built_t2) == 5  # [Sys, Refs_1, User_1, Asst_1, User_2]
        assert built_t2[4].content == t2_user.content

        # Turn 3: attach a new file + ask about a genuinely new archive item ->
        # Refs_1 still stays frozen, and ONLY Turn 3 gets incremental Refs_3!
        doc2 = tmp_path / "extra.md"
        doc2.write_text("EXTRA\n", encoding="utf-8")
        harness.attach_file(doc2, session_id=cur.id)
        t2_asst = AssistantMessage.text("Confirmed 28471.")
        t3_user = UserMessage("What is the shard migration digest tag?")
        built_t3 = harness.build_context(
            [t1_user, t1_asst, t2_user, t2_asst, t3_user],
            base_system_prompt="SYS",
            session_id=cur.id,
            task_id="task-kv",
        )
        # Entire Turn 1 + Turn 2 prefix remains byte-identical!
        assert [m.content for m in built_t3[:5]] == [m.content for m in built_t2]
        assert built_t3[5].content == t2_asst.content
        refs3 = str(built_t3[6].content)
        assert refs3.startswith("Reference material")
        assert "SHA256-GLX-904" in refs3
        assert "extra.md" in refs3
        assert "Ship KV fix" not in refs3  # unchanged checkpoint not spammed again
        assert built_t3[7].content == t3_user.content
    finally:
        store.close()


def test_out_of_band_revocation_invalidates_frozen_turn_refs(tmp_path: Path) -> None:
    store, harness = _make_harness(tmp_path)
    try:
        cur = store.create_session(tmp_path, title="Revoke")
        secret = tmp_path / "secret.md"
        secret.write_text("SECRET_BODY\n", encoding="utf-8")
        binding = harness.attach_file(secret, session_id=cur.id)

        t1_user = UserMessage("Check attached files")
        built_t1 = harness.build_context([t1_user], base_system_prompt="SYS", session_id=cur.id)
        assert any("secret.md" in str(m.content) for m in built_t1[1:])

        # Revoke directly via store (simulating out-of-band revocation)
        store.revoke_files(binding.id, session_id=cur.id)

        t1_asst = AssistantMessage.text("Checked.")
        t2_user = UserMessage("What next?")
        built_t2 = harness.build_context(
            [t1_user, t1_asst, t2_user],
            base_system_prompt="SYS",
            session_id=cur.id,
        )
        assert all("secret.md" not in str(m.content) for m in built_t2)
    finally:
        store.close()


def test_cjk_natural_sentence_fts5_tokenization_and_short_number_guard(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "fts.db", workspace=tmp_path)
    try:
        sess = store.create_session(tmp_path, title="cjk")
        m_mail = store.append_messages(
            sess.id,
            [AssistantMessage.text("这个 agent 的邮箱配置只认 ~/.personal-agent/mail.json")],
        )[0]
        m_shot = store.append_messages(
            sess.id,
            [AssistantMessage.text("已用 ego-browser 把你的 B 站主页整页截图发到邮箱了")],
        )[0]
        m_noise = store.append_messages(
            sess.id,
            [AssistantMessage.text('{"duration": 44.65, "ts": "2026-12-08T09:26:00Z"}')],
        )[0]

        # Natural Chinese sentence should split off conversational glue and match content chunks
        fts_terms, short_terms = _extract_fts_and_short_terms("帮我查一下最近邮件和邮箱配置")
        assert "邮箱配置" in fts_terms
        assert "邮件" in short_terms
        assert "帮我查" not in fts_terms

        hits_mail = store.search_ledger_fts("帮我查一下最近邮件和邮箱配置", limit=5)
        assert hits_mail and hits_mail[0].message_id == m_mail.id

        hits_shot = store.search_ledger_fts("ego-browser 怎么截图发给我", limit=5)
        assert any(h.message_id == m_shot.id for h in hits_shot)

        # Pure 2-digit numbers like "26" inside a normal query should not match timestamps in JSON noise
        fts_26, short_26 = _extract_fts_and_short_terms("26年的都有哪些项目，按方向分类我看看")
        assert "26" not in short_26
        assert "项目" in short_26
        hits_26 = store.search_ledger_fts("26年的都有哪些项目，按方向分类我看看", limit=5)
        assert all(h.message_id != m_noise.id for h in hits_26)
    finally:
        store.close()


def test_sqlite_store_reuses_per_thread_wal_connection_and_closes_cleanly(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "reuse.db", workspace=tmp_path)
    try:
        with store._connect() as c1:
            id1 = id(c1)
            mode = c1.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        with store._connect() as c2:
            assert id(c2) == id1

        store.close()
        assert len(store._open_conns) == 0

        # Subsequent call after close() seamlessly opens a fresh connection
        with store._connect() as c3:
            assert id(c3) != id1
            assert store.schema_version() == 4
    finally:
        store.close()
        # Verify Windows file handle is released by opening and closing externally without lock error
        conn = sqlite3.connect(str(tmp_path / "reuse.db"))
        conn.close()
