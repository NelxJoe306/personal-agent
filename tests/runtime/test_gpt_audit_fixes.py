from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pi_python import (
    AssistantMessage,
    CancelToken,
    Event,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    UserMessage,
)

from personal_agent.config import ModelProfile, load_config, save_config
from personal_agent.harness.semantic import extract_candidate_facts
from personal_agent.paths import AgentPaths
from personal_agent.permissions import ApprovalRequest, PermissionGate, PermissionRules
from personal_agent.runtime import AgentRuntime, PlanItem
from personal_agent.tui.app import PersonalAgentApp


class _FakeProvider:
    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelEvent]:
        inner = ScriptedProvider([AssistantMessage.text(self.reply)])
        async for ev in inner.stream(request, cancel):
            yield ev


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


def test_audit_redacts_decision_and_headless_does_not_bypass_explicit_ask(tmp_path: Path) -> None:
    audited: list[tuple[str, str, str, str]] = []
    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(ask=("Bash(curl*)",)),
        audit_callback=lambda t, s, d, m: audited.append((t, s, d, m)),
        headless_allow_shell=True,
    )

    # Explicit ask rule MUST still deny in headless mode even when --allow-shell is set
    with pytest.raises(PermissionError, match="Approval required"):
        asyncio.run(gate.authorize("bash", "shell-exec", {"command": "curl https://example.com"}))

    # Default shell command (no explicit ask rule) still allowed in headless --allow-shell mode
    asyncio.run(gate.authorize("bash", "shell-exec", {"command": "echo hello"}))

    # Decision field containing a secret token is redacted before audit storage
    asyncio.run(gate._audit("bash", "echo sk-secretvalue12345678", "allow_session (bash:echo sk-secretvalue12345678)"))
    last_tool, last_subj, last_dec, _mode = audited[-1]
    assert last_tool == "bash"
    assert "sk-secretvalue12345678" not in last_subj
    assert "sk-secretvalue12345678" not in last_dec
    assert "[REDACTED]" in last_dec


def test_parallel_tui_approvals_are_serialized_not_dropped(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")
    app = PersonalAgentApp(rt)

    async def _run() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            req1 = ApprovalRequest("write", "workspace-write", "a.txt", {"path": "a.txt"}, "write:*")
            req2 = ApprovalRequest("write", "workspace-write", "b.txt", {"path": "b.txt"}, "write:*")
            t1 = asyncio.create_task(app._request_approval(req1))
            t2 = asyncio.create_task(app._request_approval(req2))
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=3.0)
            assert res1 == "allow_once"
            assert res2 == "deny"

    asyncio.run(_run())


def test_stale_process_resolved_model_update_does_not_clobber_new_profile(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    cfg = load_config(paths)
    cfg.upsert_profile("p1", ModelProfile(provider="openai", model="gpt-4o", api_key="k1"), activate=True)
    save_config(cfg, paths)

    rt_old = AgentRuntime(cwd=ws, paths=paths, provider=_FakeProvider(), model="gpt-4o")

    # Another process adds p2 and makes it active
    cfg2 = load_config(paths)
    cfg2.upsert_profile("p2", ModelProfile(provider="openai", model="gpt-4.1", api_key="k2"), activate=True)
    save_config(cfg2, paths)

    # Old process updates resolved_model for p1 -> must NOT clobber p2 or active_profile!
    rt_old._apply_resolved_model("gpt-4o-2026-01")
    reloaded = load_config(paths)
    assert "p2" in reloaded.profiles
    assert reloaded.active_profile == "p2"
    assert reloaded.profiles["p1"].resolved_model == "gpt-4o-2026-01"


def test_memory_receipt_md_error_no_loop_enqueue_error_safe_and_33rd_job_not_starved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")

    # 1. Markdown write failure after SQLite receipt commit must NOT leave job pending or loop
    sess = rt.store.create_session(ws, title="md-err")
    m = rt.store.append_messages(sess.id, [UserMessage("Staging gateway runs on port 19001.")])[0]
    job = rt.store.enqueue_memory_job(sess.id, [m.id])
    monkeypatch.setattr(rt.harness, "sync_all_topics", lambda: (_ for _ in ()).throw(OSError("disk full")))
    rcpt = rt.harness.distill_job(job)
    assert rcpt.facts_committed >= 1
    assert rt.store.get_memory_job(job.id).status == "done"  # type: ignore[union-attr]
    assert rt.store.list_pending_memory_jobs() == []

    # 2. Enqueue error during prompt() must NOT fail a succeeded reply
    monkeypatch.setattr(
        rt.store, "enqueue_memory_job", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db busy"))
    )
    res = asyncio.run(rt.prompt("Staging gateway runs on port 19002."))
    assert res.status == "completed"
    monkeypatch.undo()

    # 3. 32 failing jobs must NOT starve the 33rd healthy job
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


def test_questions_not_distilled_and_completion_filters_before_limit(tmp_path: Path) -> None:
    # Questions must never be distilled as semantic facts
    assert extract_candidate_facts("Which port does staging gateway listen on?") == []
    assert extract_candidate_facts("请问 staging 服务部署在哪个端口？") == []
    assert extract_candidate_facts("Staging gateway listens on port 18080.") != []

    # Completion recall must exclude in-window message IDs in SQL BEFORE LIMIT
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = AgentRuntime(cwd=ws, paths=AgentPaths(home=tmp_path / "home"), provider=_FakeProvider(), model="mock")
    sess = rt.store.create_session(ws, title="comp")
    old_msg = rt.store.append_messages(sess.id, [UserMessage("alpha_node links to beta_target")])[0]
    in_window_ids: set[str] = set()
    for i in range(40):
        rec = rt.store.append_messages(
            sess.id, [UserMessage(f"alpha_node alpha_node beta_target filler {i}")]
        )[0]
        in_window_ids.add(rec.id)
    hits = rt.store.search_completion("alpha_node", exclude_message_ids=in_window_ids, limit=5)
    assert any(h.message_id == old_msg.id for h in hits)


def test_update_plan_respects_deny_tool_card_reads_arguments_and_slash_skill_autocomplete(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    skill_dir = ws / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill desc\n---\n\nBody\n",
        encoding="utf-8",
    )

    rt = AgentRuntime(
        cwd=ws,
        paths=AgentPaths(home=tmp_path / "home"),
        provider=_FakeProvider(),
        model="mock",
        trust_workspace_skills=True,
    )
    # Explicit deny on update_plan blocks it
    rt.permissions = PermissionGate(mode="default", rules=PermissionRules(deny=("update_plan",)))
    rt._rebuild_agent_tools()
    plan_tool = next(t for t in rt._tools if t.name == "update_plan")
    with pytest.raises(PermissionError):
        asyncio.run(plan_tool.execute({"items": [{"title": "x", "status": "pending"}]}, None))

    # Tool card reads `arguments` event field + `/` suggests `/skill:demo-skill`
    app = PersonalAgentApp(rt)

    async def _run() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            suggestions = app._suggest_slash_items("/skill:demo", limit=5)
            assert any(s[0] == "/skill:demo-skill " for s in suggestions)

            app._on_agent_event(
                Event(
                    type="tool_execution_start",
                    run_id="r1",
                    turn_id="t1",
                    sequence=1,
                    data={"tool_name": "read", "call_id": "c1", "arguments": {"path": "README.md"}},
                )
            )
            await pilot.pause()
            card, body, _name, short_arg, _ts = app._tool_cards["c1"]
            assert short_arg == "README.md"
            assert "README.md" in str(body.render())

    asyncio.run(_run())


def test_claude_style_basic_readonly_bash_permissions() -> None:
    gate = PermissionGate(mode="default")
    # Basic read-only commands allowed without nagging
    assert gate.evaluate("bash", "shell-exec", {"command": "git status"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "pwd"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "python --version"})[0] == "allow"
    # Mutating, redirected, piped, or write-flag commands still ask
    assert gate.evaluate("bash", "shell-exec", {"command": "git push origin main"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "git branch -D feat"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "ls > out.txt"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "ls | grep py"})[0] == "ask"
    # Strict mode asks even for read-only commands
    strict_gate = PermissionGate(mode="strict")
    assert strict_gate.evaluate("bash", "shell-exec", {"command": "git status"})[0] == "ask"
    # Plan mode denies all bash
    plan_gate = PermissionGate(mode="plan")
    assert plan_gate.evaluate("bash", "shell-exec", {"command": "git status"})[0] == "deny"

    # Tightened readonly allowlist: branch creation, --no-index, and path traversal must ask
    assert gate.evaluate("bash", "shell-exec", {"command": "git branch"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "git branch --show-current"})[0] == "allow"
    assert gate.evaluate("bash", "shell-exec", {"command": "git branch new-feature"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "git diff --no-index /etc/passwd /etc/hosts"})[0] == "ask"
    assert gate.evaluate("bash", "shell-exec", {"command": "ls ../../.ssh"})[0] == "deny"

    # Control-plane paths (skills/, prompts/, .personal-agent/, SKILL.md) require explicit approval on write/edit
    dec, reason = gate.evaluate("write", "workspace-write", {"path": "skills/demo/SKILL.md"})
    assert dec == "ask" and reason.startswith("ask rule:")
    dec2, _ = gate.evaluate("edit", "workspace-write", {"path": ".personal-agent/settings.local.json"})
    assert dec2 == "ask"
    assert gate.evaluate("write", "workspace-write", {"path": "src/app.py"})[0] == "allow"


def test_reload_first_runs_setup_and_drains_pending_jobs_and_skill_body_not_distilled(tmp_path: Path) -> None:
    # Expanded <skill> block must NEVER be distilled as user semantic facts
    expanded = (
        '<skill name="demo" location="skills/demo/SKILL.md">\n'
        "Example config: staging gateway runs on port 19991.\n"
        "</skill>\n\n"
        "Please help check the repo."
    )
    assert extract_candidate_facts(expanded) == []

    # Running /reload BEFORE any prompt must still initialize extensions and drain pending memory_jobs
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
    # Model saw both expanded bodies during their turns
    assert any("19991" in m for m in seen_calls[0])
    assert any("18882" in m for m in seen_calls[1])
    # Ledger, FTS5, 3-way recall, and semantic facts only stored raw commands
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

    # Resume session in a fresh runtime -> historical /skill and /review are re-expanded before model call!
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
