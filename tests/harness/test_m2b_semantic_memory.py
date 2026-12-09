from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    CancelToken,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    UserMessage,
)

from personal_agent.commands import create_default_command_registry
from personal_agent.harness.semantic import (
    extract_candidate_facts,
    extract_fact_terms,
    score_fact_relevance,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules, redact_audit_text
from personal_agent.runtime import AgentRuntime
from personal_agent.storage import SQLiteSessionStore
from personal_agent.tools import scrub_subprocess_env


class _FakeProvider:
    def __init__(self, replies: list[str] | None = None) -> None:
        self._replies = list(replies or ["ok"])
        self.seen_contexts: list[list[Any]] = []

    async def stream(
        self,
        request: ModelRequest,
        cancel: CancelToken,
    ) -> AsyncIterator[ModelEvent]:
        self.seen_contexts.append(list(request.messages))
        text = self._replies.pop(0) if self._replies else "ok"
        inner = ScriptedProvider([AssistantMessage.text(text)])
        async for ev in inner.stream(request, cancel):
            yield ev


def _make_runtime(
    tmp_path: Path,
    *,
    workspace_name: str = "workspace",
    replies: list[str] | None = None,
) -> tuple[AgentRuntime, _FakeProvider]:
    ws = tmp_path / workspace_name
    ws.mkdir(exist_ok=True)
    home = tmp_path / "home"
    paths = AgentPaths(home=home)
    provider = _FakeProvider(replies=replies)
    rt = AgentRuntime(cwd=ws, paths=paths, provider=provider, model="mock-model")
    return rt, provider


# --- PR #10 Polish Verification ---


def test_pr10_polish_passphrase_scrub_and_secret_redaction() -> None:
    cleaned = scrub_subprocess_env(
        {
            "PATH": "/usr/bin",
            "GPG_PASSPHRASE": "my-gpg-secret",
            "SSH_PASSPHRASE": "ssh-pass",
            "SAFE_VAR": "hello",
        }
    )
    assert "GPG_PASSPHRASE" not in cleaned
    assert "SSH_PASSPHRASE" not in cleaned
    assert cleaned["SAFE_VAR"] == "hello"

    redacted = redact_audit_text(
        "keys: xai-1234567890abcdef1234 xoxb-1234567890-abcdef AKIAIOSFODNN7EXAMPLE"
    )
    assert "xai-1234567890abcdef1234" not in redacted
    assert "xoxb-1234567890-abcdef" not in redacted
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert redacted.count("[REDACTED]") >= 3


def test_pr10_polish_permission_gate_applies_to_recall_and_attached_file_tools(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    rt.permissions = PermissionGate(
        mode="default",
        rules=PermissionRules(deny=("search_ledger", "read_attached_file")),
    )
    tools = {t.name: t for t in rt.harness.create_harness_tools(permission_gate=rt.permissions)}

    with pytest.raises(PermissionError):
        asyncio.run(tools["search_ledger"].execute({"query": "ERR_502"}, None))
    with pytest.raises(PermissionError):
        asyncio.run(tools["read_attached_file"].execute({"ref": "deploy.md"}, None))


def test_pr10_polish_tui_markup_escape_with_brackets_in_title_and_model(tmp_path: Path) -> None:
    from personal_agent.tui.app import PersonalAgentApp

    rt, _ = _make_runtime(tmp_path)
    rt.rename_session("fix [bold]a[/b] crash")
    app = PersonalAgentApp(rt)

    async def _run() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._refresh_chrome("status [red]bad[/b]")
            await pilot.pause()

    asyncio.run(_run())


# --- M2-B: FTS5 Ledger Recall & Strict Deduplication ---


def test_m2b_fts5_recall_and_strict_dedup(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    sess = rt.store.create_session(rt.cwd, title="history")

    m_fts = rt.store.append_messages(
        sess.id, [UserMessage("Encountered ERR_GATEWAY_502_TIMEOUT during upstream call")]
    )[0]
    m_cjk = rt.store.append_messages(
        sess.id, [UserMessage("昨天的 staging 服务部署与上线流程一切正常，邮箱配置在 mail.json")]
    )[0]

    hits_fts = rt.harness.recall_three_way("ERR_GATEWAY_502_TIMEOUT")
    assert any(h.message_id == m_fts.id and "fts5" in h.channels for h in hits_fts)

    # Natural Chinese question splits off conversational glue and hits via FTS5 BM25
    hits_cjk = rt.harness.recall_three_way("帮我查一下最近服务部署和邮箱配置")
    assert any(h.message_id == m_cjk.id and "fts5" in h.channels for h in hits_cjk)

    ids = [h.message_id for h in hits_fts]
    assert len(ids) == len(set(ids))


def test_m2b_word_boundary_matching_and_no_false_positive_similarity() -> None:
    # "important" / "report" must not match "port"; "author" must not match "auth"
    assert extract_candidate_facts("This is an important point we should report to the author.") == []
    sim = score_fact_relevance(
        extract_fact_terms("how do I import numpy"),
        extract_fact_terms("服务监听端口 8080"),
    )
    assert sim == 0.0


# --- M2-B: Auto Background Worker, Restart Resume, Workspace Isolation & Job Fault Isolation ---


def test_memory_job_survives_reopen_with_its_ledger_messages(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    session = rt.store.create_session(rt.cwd, title="pending")
    messages = [UserMessage("Staging gateway runs on port 18201."), AssistantMessage.text("Recorded.")]
    recorded = rt.store.append_messages(session.id, messages, enqueue_memory_distill=True)

    restarted, _ = _make_runtime(tmp_path)
    ledger = restarted.store.list_ledger_records(session.id)
    (job,) = restarted.store.list_pending_memory_jobs()
    assert job.session_id == session.id
    assert job.message_ids == tuple(rec.id for rec in ledger) == tuple(rec.id for rec in recorded)


def test_ledger_append_rolls_back_if_its_memory_job_cannot_be_created(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    session = rt.store.create_session(rt.cwd, title="rollback")
    with sqlite3.connect(rt.paths.database_path) as conn:
        conn.execute(
            """
            CREATE TRIGGER reject_memory_job BEFORE INSERT ON memory_jobs
            BEGIN
                SELECT RAISE(ABORT, 'memory job unavailable');
            END;
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="memory job unavailable"):
        rt.store.append_messages(
            session.id, [UserMessage("Staging gateway runs on port 18202.")], enqueue_memory_distill=True
        )
    assert rt.store.list_ledger_records(session.id) == []
    assert rt.store.list_pending_memory_jobs() == []

    # Callers that do not request distillation can still append records independently.
    assert rt.store.append_messages(session.id, [UserMessage("Manual append.")])
    assert rt.store.list_pending_memory_jobs() == []


@pytest.mark.parametrize("stale_projection", [False, True])
async def test_runtime_setup_repairs_topic_markdown_after_projection_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_projection: bool
) -> None:
    rt, _ = _make_runtime(tmp_path)
    await rt.ensure_extensions_setup()
    session = rt.store.create_session(rt.cwd, title="projection")
    path = rt.harness.workspace_topics_dir / "deploy.md"
    if stale_projection:
        path.write_text("Stale projection.", encoding="utf-8")
    fact = "The staging deployment uses port 18203"
    (message,) = rt.store.append_messages(session.id, [UserMessage(fact)])
    job = rt.store.enqueue_memory_job(session.id, [message.id])

    def fail_sync() -> None:
        raise OSError("simulated write failure")

    monkeypatch.setattr(rt.harness, "sync_all_topics", fail_sync)
    receipt = rt.harness.distill_job(job)
    assert receipt.facts_committed == 1
    assert rt.store.list_pending_memory_jobs() == []
    assert path.exists() == stale_projection
    await rt.aclose()

    restarted, _ = _make_runtime(tmp_path)
    await restarted.ensure_extensions_setup()
    assert fact in path.read_text(encoding="utf-8")
    assert restarted.store.get_memory_receipt(job.id) == receipt
    assert restarted.store.list_pending_memory_jobs() == []
    await restarted.aclose()


@pytest.mark.parametrize("tag", ["，对不对。", "對不對！", "，是不是。", "吗。", "，对吧。"])
def test_distillation_ignores_chinese_confirmation_questions(tag: str) -> None:
    statement = "测试环境的部署端口是 18204"
    assert extract_candidate_facts(f"{statement}{tag}") == []
    assert extract_candidate_facts(f"{statement}。") == [("deploy", statement)]
    check_statement = "我验证了部署配置对不对才发布。"
    assert extract_candidate_facts(check_statement) == [("deploy", check_statement.rstrip("。"))]


def test_m2b_auto_background_distill_and_restart_resume(tmp_path: Path) -> None:
    rt1, _ = _make_runtime(
        tmp_path,
        replies=["Noted, I will remember that."],
    )
    assert not rt1.harness.workspace_topics_dir.exists()

    async def _run_turn() -> None:
        await rt1.prompt("Please note staging gateway runs on port 18080.")
        await rt1.wait_background_distill(timeout=5.0)
        await rt1.aclose()

    asyncio.run(_run_turn())
    assert rt1._extensions_ready is True
    assert rt1.harness.workspace_topics_dir.is_dir()
    # Background worker automatically drained the queue without calling /topics distill!
    assert rt1.background_queue.pending_count == 0
    assert rt1.store.list_pending_memory_jobs() == []

    md_files = list(rt1.harness.workspace_topics_dir.glob("*.md"))
    assert md_files
    combined_md = "\n".join(p.read_text(encoding="utf-8") for p in md_files)
    assert "18080" in combined_md

    # Simulate a job persisted right before a crash -> fresh AgentRuntime resumes it automatically
    rt2, provider2 = _make_runtime(tmp_path, replies=["Got it, port 18080 and 18081."])
    sess = rt2.store.create_session(rt2.cwd, title="crashed")
    persisted = rt2.store.append_messages(
        sess.id, [UserMessage("Backup staging gateway listens on port 18081.")]
    )
    crash_job = rt2.store.enqueue_memory_job(sess.id, [persisted[0].id])

    async def _resume_and_ask() -> None:
        await rt2.prompt("Which port does staging gateway listen on?")
        await rt2.wait_background_distill(timeout=5.0)
        await rt2.aclose()

    asyncio.run(_resume_and_ask())
    saved_rcpt = rt2.store.get_memory_receipt(crash_job.id)
    assert saved_rcpt is not None
    assert saved_rcpt.facts_committed >= 1
    assert rt2.distill_pending_memory() == []

    # Semantic fact was injected as untrusted reference UserMessage (not SystemMessage)
    sent = provider2.seen_contexts[-1]
    assert "18080" not in sent[0].content
    ref_texts = [str(m.content) for m in sent[1:-1]]
    assert any("Semantic fact" in t and "18080" in t for t in ref_texts)


def test_m2b_cross_workspace_topics_isolation(tmp_path: Path) -> None:
    rt_a, _ = _make_runtime(tmp_path, workspace_name="ws_a")
    rt_b, _ = _make_runtime(tmp_path, workspace_name="ws_b")

    sess_a = rt_a.store.create_session(rt_a.cwd, title="a")
    msg_a = rt_a.store.append_messages(
        sess_a.id, [UserMessage("Workspace A staging deploy runs on port 18888.")]
    )[0]
    rt_a.store.enqueue_memory_job(sess_a.id, [msg_a.id])
    rt_a.distill_pending_memory()

    a_files_before = list(rt_a.harness.workspace_topics_dir.glob("*.md"))
    assert a_files_before

    # Syncing workspace B must NOT delete workspace A's topics files!
    rt_b.harness.sync_all_topics()
    for path in a_files_before:
        assert path.is_file()
        assert "18888" in path.read_text(encoding="utf-8")


def test_m2b_failed_job_does_not_block_queue_and_marks_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, _ = _make_runtime(tmp_path)
    sess = rt.store.create_session(rt.cwd, title="fault")
    m1 = rt.store.append_messages(sess.id, [UserMessage("First deploy config on port 17001.")])[0]
    m2 = rt.store.append_messages(sess.id, [UserMessage("Second deploy config on port 17002.")])[0]
    bad_job = rt.store.enqueue_memory_job(sess.id, [m1.id])
    good_job = rt.store.enqueue_memory_job(sess.id, [m2.id])

    real_distill = rt.harness.distill_job

    def _flaky_distill(job: Any) -> Any:
        if job.id == bad_job.id:
            raise RuntimeError("simulated corrupt payload")
        return real_distill(job)

    monkeypatch.setattr(rt.harness, "distill_job", _flaky_distill)

    # First pass: bad_job fails (attempts=1), good_job still succeeds!
    receipts = rt.harness.drain_pending_memory_jobs(max_attempts=3)
    assert [r.job_id for r in receipts] == [good_job.id]
    st1 = rt.store.get_memory_job(bad_job.id)
    assert st1 is not None and st1.status == "pending" and st1.attempts == 1
    assert "simulated corrupt payload" in st1.error

    # Two more passes -> bad_job reaches max_attempts=3 and transitions to failed
    rt.harness.drain_pending_memory_jobs(max_attempts=3)
    rt.harness.drain_pending_memory_jobs(max_attempts=3)
    st3 = rt.store.get_memory_job(bad_job.id)
    assert st3 is not None and st3.status == "failed" and st3.attempts == 3
    assert rt.store.list_pending_memory_jobs() == []


def test_m2b_only_user_facts_distilled_and_secrets_redacted(tmp_path: Path) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        replies=["Hallucinated fact: production database runs on port 59999 with sqlite wal."],
    )
    async def _run() -> None:
        await rt.prompt("Staging gateway port 18090 uses api_key=sk-supersecretvalue123456.")
        await rt.wait_background_distill(timeout=5.0)
        await rt.aclose()

    asyncio.run(_run())
    facts = rt.list_semantic_facts()
    all_text = "\n".join(f.fact_text for f in facts)
    # Assistant's hallucinated port 59999 must NOT be distilled
    assert "59999" not in all_text
    # User's fact is distilled, but secret key is redacted before storage and markdown write
    assert "18090" in all_text
    assert "sk-supersecretvalue123456" not in all_text
    md_text = "\n".join(p.read_text(encoding="utf-8") for p in rt.harness.workspace_topics_dir.glob("*.md"))
    assert "sk-supersecretvalue123456" not in md_text
    assert "[REDACTED]" in md_text


def test_m2b_v3_to_v4_upgrade_drops_legacy_vector_and_graph_tables(tmp_path: Path) -> None:
    ws = tmp_path / "ws_legacy"
    ws.mkdir()
    db_path = tmp_path / "legacy.db"
    store1 = SQLiteSessionStore(db_path, workspace=ws)
    sess = store1.create_session(ws, title="legacy")
    rec = store1.append_messages(sess.id, [UserMessage("历史老会话的 staging 服务部署记录")])[0]
    store1.close()

    # Simulate a legacy v3 DB containing ledger_embeddings & memory_graph_edges
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE ledger_embeddings (message_id TEXT PRIMARY KEY, session_id TEXT, vector_json TEXT, updated_at TEXT);"
        )
        conn.execute(
            "CREATE TABLE memory_graph_edges (src_term TEXT, dst_term TEXT, message_id TEXT, session_id TEXT, weight REAL, created_at TEXT);"
        )
        conn.execute("UPDATE schema_meta SET value = '3' WHERE key = 'schema_version';")
        conn.commit()

    # Re-opening store upgrades v3 -> v4, drops legacy tables, and keeps FTS5 recall intact
    store2 = SQLiteSessionStore(db_path, workspace=ws)
    try:
        assert store2.schema_version() == 4
        with store2._connect() as conn:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }
        assert "ledger_embeddings" not in tables
        assert "memory_graph_edges" not in tables
        hits = store2.search_ledger_fts("帮我找一下上次服务部署记录")
        assert any(h.message_id == rec.id for h in hits)
    finally:
        store2.close()


def test_m2b_revocation_blocks_and_invalidates_derived_semantic_facts_and_vectors(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    secret_file = rt.cwd / "deploy.md"
    secret_file.write_text("staging gateway endpoint port 19443\n", encoding="utf-8")
    binding = rt.attach_file(secret_file)

    rt._ensure_session_persisted()
    persisted = rt.store.append_messages(
        rt.session.id,
        [AssistantMessage.text("staging gateway endpoint uses port 19443 for rollout.")],
        source_binding_ids={binding.id},
    )
    job = rt.store.enqueue_memory_job(rt.session.id, [persisted[0].id])
    # Commit a fact explicitly linked to binding.id to verify revocation cleanup
    rt.store.commit_memory_job_facts(
        job_id=job.id,
        session_id=rt.session.id,
        processed_msg_ids=[persisted[0].id],
        facts=[("deploy", "staging gateway endpoint uses port 19443 for rollout.", persisted[0].id, (binding.id,))],
    )
    rt.harness.sync_all_topics()
    assert any("19443" in f.fact_text for f in rt.list_semantic_facts())
    assert rt.harness.recall_three_way("19443")

    rt.revoke_files(binding.id)
    assert not any("19443" in f.fact_text for f in rt.list_semantic_facts(active_only=True))
    md_text = "\n".join(p.read_text(encoding="utf-8") for p in rt.harness.workspace_topics_dir.glob("*.md"))
    assert "19443" not in md_text
    assert not any("19443" in h.preview for h in rt.harness.recall_three_way("19443"))

    # Revoking BEFORE commit blocks committing derived facts
    secret_file2 = rt.cwd / "deploy2.md"
    secret_file2.write_text("staging gateway endpoint port 29555\n", encoding="utf-8")
    binding2 = rt.attach_file(secret_file2)
    persisted2 = rt.store.append_messages(
        rt.session.id,
        [AssistantMessage.text("staging gateway endpoint port 29555")],
        source_binding_ids={binding2.id},
    )
    job2 = rt.store.enqueue_memory_job(rt.session.id, [persisted2[0].id])
    rt.revoke_files(binding2.id)
    rcpt2 = rt.store.commit_memory_job_facts(
        job_id=job2.id,
        session_id=rt.session.id,
        processed_msg_ids=[persisted2[0].id],
        facts=[("deploy", "staging gateway endpoint port 29555", persisted2[0].id, (binding2.id,))],
    )
    assert rcpt2.facts_committed == 0
    assert not any("29555" in f.fact_text for f in rt.list_semantic_facts(active_only=True))


def test_m2b_topics_slash_command(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path, replies=["Got it."])
    registry = create_default_command_registry()

    async def _run() -> None:
        await rt.prompt("Remember we use uv pytest on SQLite WAL database.")
        await rt.wait_background_distill(timeout=5.0)
        res_list = await registry.execute(rt, "/topics")
        assert not res_list.is_error
        assert "语义事实" in res_list.output
        res_distill = await registry.execute(rt, "/topics distill")
        assert not res_distill.is_error
        await rt.aclose()

    asyncio.run(_run())
