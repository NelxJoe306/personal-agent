from __future__ import annotations

import asyncio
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
    TextContent,
    UserMessage,
)

from personal_agent.commands import create_default_command_registry
from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionGate, PermissionRules, redact_audit_text
from personal_agent.runtime import AgentRuntime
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


def _make_runtime(tmp_path: Path, replies: list[str] | None = None) -> tuple[AgentRuntime, _FakeProvider]:
    ws = tmp_path / "workspace"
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
            # Trigger status & banner refresh with bracketed strings
            app._refresh_chrome("status [red]bad[/b]")
            await pilot.pause()

    asyncio.run(_run())


# --- M2-B: 3-Way Recall & Strict Deduplication ---


def test_m2b_three_way_recall_channels_and_strict_dedup(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    sess = rt.store.create_session(rt.cwd, title="history")

    # 1. Exact error code for FTS5
    m_fts = rt.store.append_messages(
        sess.id, [UserMessage("Encountered ERR_GATEWAY_502_TIMEOUT during upstream call")]
    )[0]
    # 2. Paraphrased deployment note (no English word 'rollout' -> dense concept_deploy hit!)
    m_dense = rt.store.append_messages(
        sess.id, [UserMessage("昨天的 staging 服务部署与上线流程一切正常")]
    )[0]
    # 3. Associative 2-hop chain: alpha_core <-> beta_bridge, and beta_bridge <-> gamma_probe
    rt.store.append_messages(
        sess.id, [UserMessage("alpha_core routes traffic through beta_bridge")]
    )
    m_comp = rt.store.append_messages(
        sess.id, [UserMessage("beta_bridge triggers gamma_probe every minute")]
    )[0]

    # FTS5 hits exact error code
    hits_fts = rt.harness.recall_three_way("ERR_GATEWAY_502_TIMEOUT")
    assert any(h.message_id == m_fts.id and "fts5" in h.channels for h in hits_fts)

    # Dense hits paraphrased English query against Chinese deployment message with 0 substring overlap
    hits_dense = rt.harness.recall_three_way("service rollout")
    assert any(h.message_id == m_dense.id and "dense" in h.channels for h in hits_dense)

    # Completion 1-hop associative expansion: querying alpha_core reaches beta_bridge -> gamma_probe message
    hits_comp = rt.harness.recall_three_way("alpha_core", limit=10)
    assert any(h.message_id == m_comp.id and "completion" in h.channels for h in hits_comp)

    # Strict message_id deduplication when multiple channels hit the same message
    ids = [h.message_id for h in hits_fts]
    assert len(ids) == len(set(ids))
    top_hit = next(h for h in hits_fts if h.message_id == m_fts.id)
    assert len(top_hit.channels) >= 2


# --- M2-B: Background Distillation, Receipt Idempotency, Restart Resume & setup_all ---


def test_m2b_setup_all_and_restart_resumable_topics_distillation(tmp_path: Path) -> None:
    rt1, _ = _make_runtime(
        tmp_path,
        replies=["Confirmed: staging gateway runs on port 18080 and uses uv pytest for verification."],
    )
    assert not rt1.paths.topics_dir.exists()

    asyncio.run(rt1.prompt("Please note staging gateway runs on port 18080."))
    # ExtensionRegistry.setup_all() ran on first prompt
    assert rt1._extensions_ready is True
    assert rt1.paths.topics_dir.is_dir()
    # Durable memory_job was enqueued and background_queue received notification
    assert rt1.background_queue.pending_count >= 1
    pending = rt1.store.list_pending_memory_jobs()
    assert len(pending) == 1
    job_id = pending[0].id

    # Simulate process restart: new AgentRuntime on the same paths/workspace
    rt2, provider2 = _make_runtime(tmp_path, replies=["Got it, port 18080."])
    receipts = rt2.distill_pending_memory()
    assert len(receipts) == 1
    assert receipts[0].job_id == job_id
    assert receipts[0].facts_committed >= 1

    # Receipt is persisted and replay is idempotent
    saved_rcpt = rt2.store.get_memory_receipt(job_id)
    assert saved_rcpt is not None
    assert saved_rcpt.facts_committed == receipts[0].facts_committed
    assert rt2.distill_pending_memory() == []

    # topics/*.md materialized on disk
    md_files = list(rt2.paths.topics_dir.glob("*.md"))
    assert md_files
    combined_md = "\n".join(p.read_text(encoding="utf-8") for p in md_files)
    assert "18080" in combined_md

    # New session receives semantic fact in reference UserMessage (not SystemMessage)
    asyncio.run(rt2.prompt("Which port does staging gateway listen on?"))
    sent = provider2.seen_contexts[-1]
    assert "18080" not in sent[0].content  # SystemMessage stays clean
    ref_texts = [str(m.content) for m in sent[1:-1]]
    assert any("Semantic fact" in t and "18080" in t for t in ref_texts)


def test_m2b_revocation_blocks_and_invalidates_derived_semantic_facts_and_vectors(tmp_path: Path) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        replies=[
            "Read deploy.md: staging gateway endpoint uses port 19443 with secret token.",
            "Acknowledged.",
        ],
    )
    secret_file = rt.cwd / "deploy.md"
    secret_file.write_text("staging gateway endpoint port 19443\n", encoding="utf-8")
    binding = rt.attach_file(secret_file)

    # Simulate reading the bound file during turn 1 so source_binding_ids tracks it
    rt.harness.begin_turn()
    _ = rt.harness.read_bound_file(binding.id)
    # Persist turn 1 messages with source_binding_ids attached
    rt._ensure_session_persisted()
    persisted = rt.store.append_messages(
        rt.session.id,
        [
            UserMessage("Check deploy.md endpoint port"),
            AssistantMessage(
                content=[TextContent(text="staging gateway endpoint uses port 19443 for rollout.")],
                model="mock-model",
                stop_reason="stop",
            ),
        ],
        source_binding_ids={binding.id},
    )
    job = rt.store.enqueue_memory_job(rt.session.id, [r.id for r in persisted])
    receipts = rt.distill_pending_memory()
    assert len(receipts) == 1
    assert any("19443" in f.fact_text for f in rt.list_semantic_facts())
    assert rt.harness.recall_three_way("19443")

    # Revoke deploy.md -> derived semantic facts, topics/*.md, dense vectors, and graph edges must all be cleared
    rt.revoke_files(binding.id)
    assert not any("19443" in f.fact_text for f in rt.list_semantic_facts(active_only=True))
    md_text = "\n".join(p.read_text(encoding="utf-8") for p in rt.paths.topics_dir.glob("*.md"))
    assert "19443" not in md_text
    assert not any("19443" in h.preview for h in rt.harness.recall_three_way("19443"))

    # Also verify revoking BEFORE distillation blocks committing derived facts
    secret_file2 = rt.cwd / "deploy2.md"
    secret_file2.write_text("staging gateway endpoint port 29555\n", encoding="utf-8")
    binding2 = rt.attach_file(secret_file2)
    persisted2 = rt.store.append_messages(
        rt.session.id,
        [AssistantMessage.text("staging gateway endpoint port 29555")],
        source_binding_ids={binding2.id},
    )
    job2 = rt.store.enqueue_memory_job(rt.session.id, [r.id for r in persisted2])
    rt.revoke_files(binding2.id)
    rcpt2 = rt.harness.distill_job(job2)
    assert rcpt2.facts_committed == 0
    assert not any("29555" in f.fact_text for f in rt.list_semantic_facts(active_only=True))


def test_m2b_topics_slash_command(tmp_path: Path) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        replies=["Using uv pytest for local test verification on SQLite WAL database."],
    )
    registry = create_default_command_registry()
    asyncio.run(rt.prompt("Remember we use uv pytest on SQLite WAL database."))

    res_distill = asyncio.run(registry.execute(rt, "/topics distill"))
    assert not res_distill.is_error
    assert "处理 1 个任务" in res_distill.output

    res_list = asyncio.run(registry.execute(rt, "/topics"))
    assert not res_list.is_error
    assert "语义事实" in res_list.output
