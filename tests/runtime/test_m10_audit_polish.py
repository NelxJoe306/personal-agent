from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpcore
import pytest
from pi_python import UserMessage
from rich.markup import render as render_rich_markup

import personal_agent.orchestrator.worker as worker_mod
import personal_agent.tools as tools_mod
import personal_agent.web_tools as web_tools_mod
from personal_agent.commands import create_default_command_registry
from personal_agent.harness.context import ContextHarness
from personal_agent.orchestrator.models import AcceptanceCheck, AcceptanceCriteria, TaskSpec, TaskStatus
from personal_agent.orchestrator.store import OrchestratorStore
from personal_agent.orchestrator.worker import OrchestratorWorker
from personal_agent.orchestrator.worktree import WorktreeHandle
from personal_agent.storage import LocalBlobStore, SQLiteSessionStore


def test_read_bounded_tail_caps_memory_and_preserves_suffix() -> None:
    async def _run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"A" * 5000)
        reader.feed_data(b"B" * 3000)
        reader.feed_data(b"TAIL_MARKER_12345")
        reader.feed_eof()
        data, dropped = await tools_mod._read_bounded_tail(reader, max_bytes=1024)
        assert dropped is True
        assert len(data) == 1024
        assert data.endswith(b"TAIL_MARKER_12345")

    asyncio.run(_run())


def test_read_streams_large_file_and_clips_huge_single_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_mod, "MAX_READ_STREAM_BYTES", 512)
    big = tmp_path / "big.log"
    big.write_text("\n".join(f"line-{i:04d}-" + ("x" * 20) for i in range(1, 200)) + "\n", encoding="utf-8")

    tools = {t.name: t for t in tools_mod.create_coding_tools(tmp_path)}
    out = asyncio.run(tools["read"].function(path="big.log", offset=10, limit=3))
    assert "more lines in" in out
    assert "10: line-0010-" in out
    assert "12: line-0012-" in out
    assert "13: line-0013-" not in out

    # Also verify a single 100 KB line is bounded cleanly and following lines are still reachable
    one_line = tmp_path / "minified.js"
    one_line.write_text("var a = '" + ("z" * 100_000) + "';\nsecond line\n", encoding="utf-8")
    out2 = asyncio.run(tools["read"].function(path="minified.js", offset=1, limit=2))
    assert "1: var a = '" in out2
    assert len(out2) <= tools_mod.MAX_READ_CHARS + 128
    out3 = asyncio.run(tools["read"].function(path="minified.js", offset=2, limit=1))
    assert "2: second line" in out3


def test_bash_bounded_tail_handles_noisy_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_mod, "MAX_BASH_CAPTURE_BYTES", 2048)
    monkeypatch.setattr(tools_mod, "MAX_BASH_CHARS", 1024)
    tools = {t.name: t for t in tools_mod.create_coding_tools(tmp_path)}
    script = tmp_path / "noisy.py"
    script.write_text("print('X' * 10000)\nprint('FINAL_SENTINEL')\n", encoding="utf-8")
    py = sys.executable
    if os.name == "nt" and shutil.which("pwsh"):
        cmd = f'& "{py}" noisy.py'
    else:
        cmd = f'"{py}" noisy.py'
    out = asyncio.run(tools["bash"].function(command=cmd, timeout_seconds=15))
    assert "exit_code=0" in out
    assert "FINAL_SENTINEL" in out
    assert len(out) < 2000


def test_html_to_markdown_iframe_strip_is_linear_and_preserves_unclosed_body() -> None:
    # Paired iframe is removed; unclosed iframe keeps trailing text
    md_mixed = web_tools_mod.html_to_markdown(
        '<iframe src="a">hidden secret</iframe><iframe src="unclosed"><p>Visible</p>'
    )
    assert "hidden secret" not in md_mixed
    assert "Visible" in md_mixed

    # Pathological input with 4,000 unclosed <iframe> tags must finish in linear time
    evil = '<iframe src="x">' * 4000 + "<p>Survivor</p>"
    t0 = time.perf_counter()
    md_evil = web_tools_mod.html_to_markdown(evil)
    elapsed = time.perf_counter() - t0
    assert "Survivor" in md_evil
    assert elapsed < 0.5, f"Expected linear iframe stripping, took {elapsed:.3f}s"


def test_pinned_transport_allocates_single_httpcore_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    created = 0
    real_pool = httpcore.AsyncConnectionPool

    def _counting_pool(*args: Any, **kwargs: Any) -> Any:
        nonlocal created
        created += 1
        return real_pool(*args, **kwargs)

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", _counting_pool)
    backend = web_tools_mod._PinnedDnsBackend(inner=httpcore.AnyIOBackend())
    transport = web_tools_mod._PinnedAsyncHTTPTransport(backend)
    assert created == 1
    asyncio.run(transport.aclose())


def test_commands_escape_dynamic_rich_markup() -> None:
    evil = "[red]unclosed[/bold] [unknown tag"
    registry = create_default_command_registry()

    fake_stats = SimpleNamespace(
        session_id="ses_[bad",
        title=evil,
        provider="prov_[x",
        model="mdl_[y",
        resolved_model="res_[z",
        thinking_level="off",
        message_count=1,
        estimated_tokens=10,
        model_calls=1,
        total_duration_ms=5,
        cwd=Path("/tmp/[dir"),
        database_path=Path("/tmp/[db.sqlite"),
        config_path=Path("/tmp/[cfg.json"),
    )
    fake_cp = SimpleNamespace(
        task_id="task_[1",
        version=2,
        goal=evil,
        confirmed_progress=[SimpleNamespace(text=evil)],
        blockers=[SimpleNamespace(text=evil)],
        next_steps=[SimpleNamespace(text=evil)],
    )
    fake_hit = SimpleNamespace(
        message_id="msg_[1",
        channels=("fts",),
        session_id="ses_[1",
        seq=1,
        role="user",
        preview=evil,
    )
    fake_audit = SimpleNamespace(
        created_at="2026-01-01",
        decision="allow_[x",
        tool_name="tool_[y",
        args_preview=evil,
    )
    fake_runtime = SimpleNamespace(
        effective_system_prompt=lambda: evil,
        read_memory_preferences=lambda: evil,
        get_stats=lambda: fake_stats,
        get_active_checkpoint=lambda _tid=None: fake_cp,
        recall_three_way=lambda _q, limit=8: [fake_hit],
        list_tools_with_tiers=lambda: [("t_[1", "read-only", evil)],
        rename_session=lambda title: SimpleNamespace(title=title),
        store=SimpleNamespace(list_tool_audit=lambda limit=20: [fake_audit]),
        paths=SimpleNamespace(memory_md_path=Path("/tmp/[mem.md")),
    )

    for cmd in ("/system", "/memory", "/session", "/checkpoint", "/search test", "/tools", "/audit", f"/name {evil}", f"/{evil}"):
        res = asyncio.run(registry.execute(fake_runtime, cmd))
        assert res.handled is True
        if res.output_markup:
            rendered = render_rich_markup(res.output)
            assert rendered is not None


def test_zero_vector_sentinel_prevents_repeated_startup_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "memory.db"
    store = SQLiteSessionStore(db_path, workspace=tmp_path)
    sess = store.create_session(provider="p", model="m", cwd=tmp_path, title="t")
    # Message with only punctuation produces a zero embedding vector
    rec_zero, rec_real = store.append_messages(
        sess.id,
        [
            UserMessage("!!! ??? ..."),
            UserMessage("Deploy kubernetes ingress controller with TLS certificate"),
        ],
    )

    with store._connect() as conn:
        row = conn.execute(
            "SELECT vector_json FROM ledger_embeddings WHERE message_id = ?;",
            (rec_zero.id,),
        ).fetchone()
        assert row is not None
        assert row["vector_json"] == "[]"

    # Re-opening the store must NOT call _index_semantic_structures again for either message
    reindexed: list[str] = []
    orig_index = SQLiteSessionStore._index_semantic_structures

    @staticmethod
    def _spy_index(conn: Any, mid: str, sid: str, full_text: str, now: str) -> None:
        reindexed.append(mid)
        orig_index(conn, mid, sid, full_text, now)

    monkeypatch.setattr(SQLiteSessionStore, "_index_semantic_structures", _spy_index)
    store2 = SQLiteSessionStore(db_path, workspace=tmp_path)
    assert reindexed == []

    # search_dense must skip sentinel "[]" rows and still return the real match + populate cache
    hits = store2.search_dense("kubernetes ingress TLS", limit=5, min_score=0.1)
    assert any(h.message_id == rec_real.id for h in hits)
    assert all(h.message_id != rec_zero.id for h in hits)
    assert getattr(store2, "_dense_vec_cache", None)


def test_context_engine_caches_semantic_fact_embeddings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SQLiteSessionStore(tmp_path / "ctx.db", workspace=tmp_path)
    blobs = LocalBlobStore(tmp_path / "blobs")
    engine = ContextHarness(store=store, blobs=blobs, memory_md_path=tmp_path / "MEMORY.md")
    sess = store.create_session(provider="p", model="m", cwd=tmp_path, title="t")
    msg = store.append_messages(sess.id, [UserMessage("Always use uv and pytest for verification")])[0]
    job = store.enqueue_memory_job(sess.id, [msg.id])
    store.commit_memory_job_facts(
        job_id=job.id,
        session_id=sess.id,
        processed_msg_ids=[msg.id],
        facts=[("workflow", "Always use uv and pytest for verification", msg.id, ())],
    )

    import personal_agent.harness.context as ctx_mod

    calls: list[str] = []
    real_embed = ctx_mod.embed_text

    def _spy_embed(text: str) -> list[float]:
        calls.append(text)
        return real_embed(text)

    monkeypatch.setattr(ctx_mod, "embed_text", _spy_embed)
    engine._select_relevant_semantic_facts("how should we run pytest")
    first_count = calls.count("Always use uv and pytest for verification")
    assert first_count == 1
    engine._select_relevant_semantic_facts("run pytest verification again")
    second_count = calls.count("Always use uv and pytest for verification")
    assert second_count == 1


def test_worker_cleans_up_worktree_on_external_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchestratorStore(tmp_path / "orch.db")
    store.create_task(
        TaskSpec(
            title="Cancel cleanup test",
            goal="Ensure worktree is removed on shutdown cancellation",
            repo_path=str(tmp_path),
            base_ref="HEAD",
        ),
        AcceptanceCriteria(
            checks=(AcceptanceCheck(name="noop", command="python -c pass"),),
        ),
        auto_plan_done=True,
    )

    started = asyncio.Event()
    cleaned_paths: list[Path] = []
    wt_dir = tmp_path / "wt-cancel"
    wt_dir.mkdir()

    class _FakeMgr:
        def __init__(self, repo_path: Path, *, worktrees_root: Path | None = None) -> None:
            del repo_path, worktrees_root

        async def create_worktree(self, **kwargs: Any) -> WorktreeHandle:
            return WorktreeHandle(
                run_id=kwargs["run_id"],
                task_id=kwargs["task_id"],
                attempt=kwargs["attempt"],
                path=wt_dir,
                branch="orch/cancel-1",
                base_ref=kwargs["base_ref"],
                base_commit="deadbeef",
            )

        async def cleanup_worktree(self, path: Path, **kwargs: Any) -> None:
            del kwargs
            cleaned_paths.append(path)

    class _HangingExecutor:
        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            started.set()
            await asyncio.sleep(30)

    monkeypatch.setattr(worker_mod, "WorktreeManager", _FakeMgr)
    worker = OrchestratorWorker(
        store=store,
        executor=_HangingExecutor(),  # type: ignore[arg-type]
        worker_id="w-cancel",
        heartbeat_interval_seconds=10.0,
        cleanup_on_failure=True,
    )

    async def _run() -> None:
        run_task = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    asyncio.run(_run())
    assert cleaned_paths == [wt_dir]
