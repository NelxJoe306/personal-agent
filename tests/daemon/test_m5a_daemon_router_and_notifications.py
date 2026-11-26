from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider

from personal_agent.commands import create_default_command_registry
from personal_agent.daemon import (
    ApprovalStatus,
    CronScheduler,
    DaemonAlreadyRunningError,
    DaemonConfig,
    DaemonInstanceLock,
    DaemonStore,
    DeliveryResult,
    EventPriority,
    EventRouter,
    EventStatus,
    IllegalApprovalTransitionError,
    InboundEventSpec,
    NotificationLevel,
    PersistentRouterSessionHandler,
    PersonalAgentDaemon,
    RouteAction,
    RouterRule,
    TaskResumeApprovalExecutor,
    WebhookNotifier,
    WebhookTargetConfig,
    is_in_dnd_window,
    make_orchestrator_terminal_hook,
    probe_daemon_lock,
)
from personal_agent.orchestrator import (
    AcceptanceCriteria,
    CodingExecResult,
    OrchestratorStore,
    OrchestratorWorker,
    TaskSpec,
    TaskStatus,
)
from personal_agent.paths import AgentPaths
from personal_agent.runtime import AgentRuntime


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_store_idempotency_priority_backoff_dead_letter_and_crash_recovery(tmp_path: Path) -> None:
    store = DaemonStore(tmp_path / "daemon.db")
    t0 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)

    # Reject raw filesystem paths in artifact_ids (only LocalBlobStore IDs allowed)
    with pytest.raises(ValueError, match="artifact_id"):
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="bad-art",
            title="bad",
            artifact_ids=("../secret.png",),
        )

    # Idempotent enqueue on dedupe_key + priority ordering
    e_low, c1 = store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="mail:1",
            title="Low mail",
            priority=EventPriority.LOW,
            artifact_ids=("blob_abc123",),
        ),
        max_attempts=2,
        now=t0,
    )
    e_dup, c_dup = store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="mail:1",
            title="Duplicate low mail",
            priority=EventPriority.URGENT,
        ),
        now=t0,
    )
    assert c1 is True and c_dup is False and e_dup.id == e_low.id

    e_urgent, _ = store.enqueue_event(
        InboundEventSpec(
            source="orchestrator",
            event_type="orchestrator.needs_human",
            dedupe_key="orch:1",
            title="Urgent task",
            priority=EventPriority.URGENT,
        ),
        max_attempts=2,
        now=t0,
    )

    # Urgent claimed first
    claimed1 = store.claim_next_event("w1", lease_seconds=60, now=t0)
    assert claimed1 is not None and claimed1.id == e_urgent.id
    assert claimed1.attempt_count == 1

    # Simulate crash while `claimed1` is in `processing`: reclaim_stale_events returns it to pending
    reclaimed = store.reclaim_stale_events(now=t0 + timedelta(seconds=120))
    assert reclaimed == 1
    assert store.get_event(e_urgent.id).status == EventStatus.PENDING  # type: ignore[union-attr]

    # Claim again (attempt 2/2) -> fail -> transitions to DEAD
    claimed2 = store.claim_next_event("w1", lease_seconds=60, now=t0 + timedelta(seconds=125))
    assert claimed2 is not None and claimed2.attempt_count == 2
    dead = store.mark_event_failed(claimed2.id, error="boom", now=t0 + timedelta(seconds=126))
    assert dead.status == EventStatus.DEAD

    # Low event still claimable and unaffected by dead event
    claimed_low = store.claim_next_event("w1", lease_seconds=60, now=t0 + timedelta(seconds=130))
    assert claimed_low is not None and claimed_low.id == e_low.id
    assert claimed_low.artifact_ids == ("blob_abc123",)


def test_os_kernel_single_instance_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "daemon.lock"
    assert probe_daemon_lock(lock_path) == (False, None)

    lock1 = DaemonInstanceLock(lock_path)
    lock1.acquire()
    try:
        running, pid = probe_daemon_lock(lock_path)
        assert running is True and pid is not None

        lock2 = DaemonInstanceLock(lock_path)
        with pytest.raises(DaemonAlreadyRunningError):
            lock2.acquire()
    finally:
        lock1.release()

    assert probe_daemon_lock(lock_path)[0] is False
    with DaemonInstanceLock(lock_path) as lock3:
        assert lock3.acquired is True


@pytest.mark.asyncio
async def test_event_router_rules_dnd_rate_limit_and_approval_state_machine(tmp_path: Path) -> None:
    store = DaemonStore(tmp_path / "daemon.db")
    delivered: list[str] = []

    class _FakeNotifier:
        name = "fake"

        async def send(self, notification: Any) -> DeliveryResult:
            delivered.append(f"{notification.level.value}:{notification.title}")
            return DeliveryResult(channel="fake", ok=True, detail="sent")

    config = DaemonConfig(
        dnd_window="23:00-08:00",
        rate_limit_seconds=300,
        rules=(RouterRule(source="mail", match_text="newsletter|退订", action=RouteAction.ARCHIVE),),
    )

    # 1. During DND (01:30): archive drops noise, normal downgrades to digest, urgent penetrates DND
    clock_dt = [datetime(2026, 11, 26, 1, 30, 0, tzinfo=UTC)]
    assert is_in_dnd_window("23:00-08:00", clock_dt[0]) is True
    router = EventRouter(store, config=config, notifiers=[_FakeNotifier()], clock=lambda: clock_dt[0])

    ev_noise, _ = store.enqueue_event(
        InboundEventSpec(source="mail", event_type="email.received", dedupe_key="n1", title="Weekly Newsletter")
    )
    d_noise = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    assert d_noise.action == RouteAction.ARCHIVE
    assert delivered == []

    ev_norm, _ = store.enqueue_event(
        InboundEventSpec(source="mail", event_type="email.received", dedupe_key="n2", title="Normal update")
    )
    d_norm = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    assert d_norm.action == RouteAction.DIGEST
    assert delivered == []  # DND muted outbound push

    ev_urg, _ = store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="n3",
            title="Server down!",
            priority=EventPriority.URGENT,
        )
    )
    d_urg = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    assert d_urg.action == RouteAction.NOTIFY
    assert delivered == ["urgent:Server down!"]

    # 2. Outside DND (10:00): rate-limit coalesces repeated non-urgent events of same (source, event_type)
    clock_dt[0] = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)
    assert is_in_dnd_window("23:00-08:00", clock_dt[0]) is False
    store.enqueue_event(
        InboundEventSpec(source="cron", event_type="brief", dedupe_key="c1", title="Brief 1")
    )
    store.enqueue_event(
        InboundEventSpec(source="cron", event_type="brief", dedupe_key="c2", title="Brief 2")
    )
    d1 = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    d2 = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    assert d1.action == RouteAction.NOTIFY
    assert d2.action == RouteAction.DIGEST  # coalesced within 300s

    # 3. Approval state machine enforces legal transitions & atomic single execution
    ev_apr, _ = store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="mail.draft",
            dedupe_key="apr-1",
            title="Send reply draft",
            approval_kind="mail_send",
            approval_payload={"to": "alice@example.com"},
        )
    )
    d_apr = await router.route_event(store.claim_next_event("w1"))  # type: ignore[arg-type]
    assert d_apr.action == RouteAction.APPROVAL
    approvals = store.list_approvals(status=ApprovalStatus.PENDING)
    assert len(approvals) == 1
    apr = approvals[0]

    # Illegal direct execution before approval MUST fail
    with pytest.raises(IllegalApprovalTransitionError):
        store.mark_approval_executed(apr.id, result="nope")

    # Approve -> CAS claim once -> second CAS claim returns None -> mark executed
    approved = store.decide_approval(apr.id, approve=True, note="looks good")
    assert approved.status == ApprovalStatus.APPROVED
    with pytest.raises(IllegalApprovalTransitionError):
        store.decide_approval(apr.id, approve=False)
    claimed_apr = store.claim_next_approved_for_execution()
    assert claimed_apr is not None and claimed_apr.id == apr.id
    assert claimed_apr.status == ApprovalStatus.EXECUTING
    assert store.claim_next_approved_for_execution() is None
    done_apr = store.mark_approval_executed(apr.id, result="sent-id-42", success=True)
    assert done_apr.status == ApprovalStatus.EXECUTED


@pytest.mark.asyncio
async def test_webhook_notifier_blocks_ssrf_formats_payloads_and_redacts_secrets() -> None:
    from personal_agent.daemon.models import NotificationRecord

    notif = NotificationRecord(
        id="ntf_1",
        event_id="evq_1",
        approval_id="apr_1",
        session_id="ses_router",
        level=NotificationLevel.URGENT,
        title="Alert Title",
        body="Important body",
        artifact_ids=("blob_img1",),
        created_at="2026-11-26T10:00:00+00:00",
    )

    # 1. SSRF protection blocks localhost (Magpie :3425) and private IPs
    async def _loopback_dns(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    ssrf_notifier = WebhookNotifier(
        WebhookTargetConfig(name="bad-local", kind="generic", url="http://127.0.0.1:3425/v1/hook"),
        dns_resolver=_loopback_dns,
    )
    res_ssrf = await ssrf_notifier.send(notif)
    assert res_ssrf.ok is False
    assert "SSRF blocked" in res_ssrf.detail

    # 2. Public URL delivery works across formats (feishu, bark, ntfy, telegram) and redacts tokens on error
    captured: list[tuple[str, bytes, dict[str, str]]] = []

    async def _public_dns(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), request.content, dict(request.headers)))
        if "fail-secret" in str(request.url):
            return httpx.Response(500, text="Bearer sk-secret-token-9999999999 failed")
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_handler)
    for kind, url in (
        ("feishu", "https://open.feishu.cn/hook/abc"),
        ("bark", "https://api.day.app/device123"),
        ("ntfy", "https://ntfy.sh/my-topic"),
        ("telegram", "https://api.telegram.org/botXYZ/sendMessage"),
    ):
        wh = WebhookNotifier(
            WebhookTargetConfig(
                name=kind,
                kind=kind,  # type: ignore[arg-type]
                url=url,
                telegram_chat_id="12345" if kind == "telegram" else "",
            ),
            dns_resolver=_public_dns,
            transport=transport,
        )
        r = await wh.send(notif)
        assert r.ok is True

    assert json.loads(captured[0][1])["msg_type"] == "text"
    assert json.loads(captured[1][1])["group"] == "personal-agent"
    assert captured[2][2].get("title") == "Alert Title"
    assert json.loads(captured[3][1])["chat_id"] == "12345"

    # Error detail redacts bearer token
    wh_err = WebhookNotifier(
        WebhookTargetConfig(name="err", kind="generic", url="https://example.com/fail-secret"),
        dns_resolver=_public_dns,
        transport=transport,
    )
    r_err = await wh_err.send(notif)
    assert r_err.ok is False
    assert "sk-secret-token-9999999999" not in r_err.detail


def test_cron_scheduler_is_wake_safe_and_idempotent(tmp_path: Path) -> None:
    store = DaemonStore(tmp_path / "daemon.db")
    sched = CronScheduler(store)
    t0 = datetime(2026, 11, 26, 8, 0, 0, tzinfo=UTC)
    sched.register_job(
        name="quarter-hour",
        cron_expr="*/15 * * * *",
        event_type="cron.brief",
        title="Quarter brief",
        now=t0,
    )

    # Not due yet at 08:10
    assert sched.tick(now=datetime(2026, 11, 26, 8, 10, 0, tzinfo=UTC)) == []

    # Simulate laptop sleep until 11:20 (3+ hours later): fires ONCE (no burst storm!) and advances to 11:30
    fired = sched.tick(now=datetime(2026, 11, 26, 11, 20, 0, tzinfo=UTC))
    assert len(fired) == 1
    assert sched.tick(now=datetime(2026, 11, 26, 11, 20, 30, tzinfo=UTC)) == []
    jobs = store.list_cron_jobs()
    assert jobs[0].next_run_at == "2026-11-26T11:30:00+00:00"


@pytest.mark.asyncio
async def test_dedicated_ses_router_role_isolation_pause_reset_and_m4_approval_loop(tmp_path: Path) -> None:
    """Verify role='router' isolation + warm ses_router reuse + zero memory poisoning + M4 needs_human -> /inbox -> /approve yes."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paths = AgentPaths(home=tmp_path / "pa-home")

    # 1. Verify role='router' strictly strips bash, write, edit, subagents, and self-approval
    router_provider = ScriptedProvider(
        [
            AssistantMessage.text(
                json.dumps(
                    {
                        "action": "notify",
                        "level": "urgent",
                        "title": "Router triaged #1",
                        "body": "Follow up soon",
                    }
                )
            ),
            AssistantMessage.text(
                json.dumps(
                    {
                        "action": "digest",
                        "level": "digest",
                        "title": "Router triaged #2",
                        "body": "Low priority summary",
                    }
                )
            ),
        ]
    )
    rt_router = AgentRuntime(
        cwd=repo,
        paths=paths,
        provider=router_provider,
        model="mock",
        allow_shell=True,
        tool_role="router",
        auto_start_orchestrator=False,
    )
    router_tools = {name for name, _ in rt_router.list_tools()}
    assert "bash" not in router_tools
    assert "write" not in router_tools
    assert "edit" not in router_tools
    assert "run_subagents" not in router_tools
    assert "dispatch_coding_task" not in router_tools
    assert "propose_approval" in router_tools
    assert "list_inbox" in router_tools

    # 2. PersistentRouterSessionHandler reuses the same ses_router across 2 events without poisoning memory_jobs
    daemon_store = DaemonStore(paths.daemon_db_path)
    handler = PersistentRouterSessionHandler(
        daemon_store=daemon_store,
        runtime_factory=lambda _sid: rt_router,
    )
    daemon = PersonalAgentDaemon(
        paths=paths,
        store=daemon_store,
        notifiers=[],
        router_handler=handler,
    )
    daemon_store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="r-ev-1",
            title="Event 1",
            summary="Important msg",
            requires_router_llm=True,
        )
    )
    daemon_store.enqueue_event(
        InboundEventSpec(
            source="mail",
            event_type="email.received",
            dedupe_key="r-ev-2",
            title="Event 2",
            summary="Routine msg",
            requires_router_llm=True,
        )
    )
    assert await daemon.run_once() == 2
    saved_sid = daemon_store.get_state("router_session_id")
    assert saved_sid == rt_router.session.id
    # Both notifications link directly back to ses_router!
    notifs = daemon_store.list_notifications(limit=10)
    assert len(notifs) == 2
    assert all(n.session_id == saved_sid for n in notifs)
    # Router session MUST NOT enqueue background memory_distill jobs (zero memory poisoning!)
    assert rt_router.store.list_pending_memory_jobs() == []

    # 3. End-to-end M4 needs_human -> daemon inbox & pending_approvals -> /inbox & /approve yes resumes task!
    orch_store = OrchestratorStore(paths.orchestrator_db_path)
    t_fail = orch_store.create_task(
        spec=TaskSpec(
            title="Failing task",
            goal="Will escalate to needs_human",
            repo_path=str(repo),
            scope_paths=("x.txt",),
            max_attempts=1,
        ),
        acceptance=AcceptanceCriteria(required_artifacts=("x.txt",)),
        auto_plan_done=True,
    )

    class _AlwaysFailExec:
        async def execute(self, *args: Any, **kwargs: Any) -> CodingExecResult:
            return CodingExecResult(exit_code=1, output="broken", timed_out=False)

    worker = OrchestratorWorker(
        worker_id="w-fail",
        store=orch_store,
        executor=_AlwaysFailExec(),
        on_task_terminal=make_orchestrator_terminal_hook(daemon_store),
    )
    outcome = await worker.run_once()
    assert outcome is not None and outcome.task_status == TaskStatus.NEEDS_HUMAN

    # Daemon routes the orchestrator.needs_human event -> creates approval + notification
    daemon.register_approval_executor(TaskResumeApprovalExecutor(orch_store))
    assert await daemon.run_once() >= 1

    # Interactive runtime + slash commands: /inbox, /router pause/start/resume, /approve yes
    rt_ui = AgentRuntime(
        cwd=repo,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        orchestrator_store=orch_store,
        auto_start_orchestrator=False,
    )
    cmds = create_default_command_registry()

    r_inbox = await cmds.execute(rt_ui, "/inbox")
    assert t_fail.id in r_inbox.output

    r_router_status = await cmds.execute(rt_ui, "/router status")
    assert saved_sid in r_router_status.output

    # Pause stops event consumption; start resumes it
    await cmds.execute(rt_ui, "/router pause")
    daemon_store.enqueue_event(
        InboundEventSpec(source="manual", event_type="ping", dedupe_key="p1", title="Paused ping")
    )
    assert await daemon.run_once() == 0
    await cmds.execute(rt_ui, "/router start")
    assert await daemon.run_once() == 1

    # /router resume loads the persistent ses_router transcript
    r_resume_router = await cmds.execute(rt_ui, "/router resume")
    assert r_resume_router.action == "reload_transcript"
    assert rt_ui.session.id == saved_sid

    # /approve list -> /approve yes <id> resumes the M4 task cleanly
    pending_aprs = daemon_store.list_approvals(status=ApprovalStatus.PENDING)
    assert len(pending_aprs) == 1
    apr_id = pending_aprs[0].id
    r_approve = await cmds.execute(rt_ui, f"/approve yes {apr_id} please fix x.txt")
    assert not r_approve.is_error
    resumed_task = orch_store.get_task(t_fail.id)
    assert resumed_task is not None
    assert resumed_task.status == TaskStatus.PLANNING_DONE
    assert resumed_task.resume_note == "please fix x.txt"

    await rt_router.aclose()
    await rt_ui.aclose()


@pytest.mark.asyncio
async def test_pr24_review_fixes_connection_close_exact_id_cas_router_reset_aclose_regex_and_toast_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #24 fixes #1-#5: SQLite close, exact-ID approval CAS, /router reset aclose, regex validation, toast kill."""
    import sqlite3
    import sys

    from personal_agent.daemon.notifiers import WindowsToastNotifier
    from personal_agent.daemon.models import NotificationRecord

    # 1. DaemonStore._connect() closes SQLite connection cleanly on context exit
    store = DaemonStore(tmp_path / "daemon.db")
    with store._connect() as conn:
        assert conn.execute("SELECT 1;").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1;")

    # 2. Exact-ID CAS in /approve yes does NOT hijack an earlier approved mail_send item
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paths = AgentPaths(home=tmp_path / "pa-home")
    daemon_store = DaemonStore(paths.daemon_db_path)
    orch_store = OrchestratorStore(paths.orchestrator_db_path)
    task = orch_store.create_task(
        spec=TaskSpec(title="T", goal="G", repo_path=str(repo), scope_paths=("a.txt",), max_attempts=1),
        acceptance=AcceptanceCriteria(required_artifacts=("a.txt",)),
        auto_plan_done=True,
    )
    orch_store.claim_next_run("w1")
    orch_store.transition_task(
        task.id,
        TaskStatus.NEEDS_HUMAN,
        event_type="manual.escalate",
        payload={},
        idempotency_key=f"{task.id}:esc",
    )
    apr_mail, _ = daemon_store.create_approval(
        kind="mail_send",
        title="Earlier mail draft",
        summary="send to bob",
        payload={"to": "bob@example.com"},
    )
    daemon_store.decide_approval(apr_mail.id, approve=True)

    apr_resume, _ = daemon_store.create_approval(
        kind="task_resume",
        title="Resume task",
        summary="resume",
        payload={"task_id": task.id, "extra_attempts": 1},
    )
    rt_ui = AgentRuntime(
        cwd=repo,
        paths=paths,
        provider=ScriptedProvider([]),
        model="mock",
        orchestrator_store=orch_store,
        auto_start_orchestrator=False,
    )
    cmds = create_default_command_registry()
    res = await cmds.execute(rt_ui, f"/approve yes {apr_resume.id} go ahead")
    assert not res.is_error
    # Earlier mail_send MUST remain untouched in APPROVED (never stuck in EXECUTING!)
    assert daemon_store.get_approval(apr_mail.id).status == ApprovalStatus.APPROVED  # type: ignore[union-attr]
    assert daemon_store.get_approval(apr_resume.id).status == ApprovalStatus.EXECUTED  # type: ignore[union-attr]
    await rt_ui.aclose()

    # 3. PersistentRouterSessionHandler awaits old_rt.aclose() when /router reset clears router_session_id
    closed_ids: list[str] = []

    class _FakeRouterRT:
        def __init__(self, sid: str) -> None:
            self.session = type("S", (), {"id": sid})()
            self.is_ready = False

        def rename_session(self, _title: str) -> None:
            pass

        async def aclose(self) -> None:
            closed_ids.append(self.session.id)

    created_counter = [0]

    def _factory(_sid: str | None) -> _FakeRouterRT:
        created_counter[0] += 1
        return _FakeRouterRT(f"ses_fake_{created_counter[0]}")

    handler = PersistentRouterSessionHandler(daemon_store=store, runtime_factory=_factory)
    ev1, _ = store.enqueue_event(
        InboundEventSpec(source="mail", event_type="e", dedupe_key="k1", title="T1", requires_router_llm=True)
    )
    await handler.handle_event(ev1)
    assert store.get_state("router_session_id") == "ses_fake_1"
    # Simulate `/router reset`
    store.set_state("router_session_id", "")
    ev2, _ = store.enqueue_event(
        InboundEventSpec(source="mail", event_type="e", dedupe_key="k2", title="T2", requires_router_llm=True)
    )
    await handler.handle_event(ev2)
    assert closed_ids == ["ses_fake_1"]
    assert store.get_state("router_session_id") == "ses_fake_2"
    await handler.aclose()
    assert closed_ids == ["ses_fake_1", "ses_fake_2"]

    # 4. RouterRule rejects invalid regex at config load / validation time
    with pytest.raises(ValueError, match="Invalid regex"):
        RouterRule(source="mail", match_text="[unclosed", action=RouteAction.ARCHIVE)

    # 5. WindowsToastNotifier kills & reaps subprocess on timeout
    killed = [False]
    waited = [False]

    class _SlowProc:
        returncode = None

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(10.0)
            return b"", b""

        def kill(self) -> None:
            killed[0] = True

        async def wait(self) -> int:
            waited[0] = True
            self.returncode = -9
            return -9

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _SlowProc:
        return _SlowProc()

    async def _fast_wait_for(coro: Any, timeout: float | None = None) -> Any:
        if timeout == 5.0:
            coro.close()
            raise TimeoutError()
        return await coro

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(asyncio, "wait_for", _fast_wait_for)
    toast = WindowsToastNotifier()
    res_toast = await toast.send(
        NotificationRecord(
            id="ntf_t",
            level=NotificationLevel.INFO,
            title="Hello",
            body="World",
            created_at="2026-11-26T10:00:00+00:00",
        )
    )
    assert res_toast.ok is False
    assert killed[0] is True and waited[0] is True

