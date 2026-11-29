from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from personal_agent.daemon import (
    ApprovalStatus,
    CronScheduler,
    DaemonAlreadyRunningError,
    DaemonInstanceLock,
    DaemonStore,
    EventPriority,
    EventStatus,
    IllegalApprovalTransitionError,
    InboundEventSpec,
    PersonalAgentDaemon,
    TaskResumeApprovalExecutor,
    probe_daemon_lock,
)
from personal_agent.daemon.models import ApprovalRecord
from personal_agent.daemon.scheduler import compute_next_run, parse_cron_expression
from personal_agent.orchestrator import (
    AcceptanceCriteria,
    OrchestratorStore,
    TaskSpec,
    TaskStatus,
)
from personal_agent.orchestrator.tools import create_orchestrator_tools
from personal_agent.paths import AgentPaths


def test_store_idempotency_priority_backoff_dead_letter_crash_recovery_and_close(tmp_path: Path) -> None:
    store = DaemonStore(tmp_path / "daemon.db")
    t0 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)

    # _connect() closes SQLite connection cleanly on context exit
    with store._connect() as conn:
        assert conn.execute("SELECT 1;").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1;")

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


async def test_approval_state_machine_and_exact_id_cas(
    tmp_path: Path,
    init_git_repo: Any,
    agent_paths: AgentPaths,
) -> None:
    daemon_store = DaemonStore(agent_paths.daemon_db_path)

    # 1. Legal transitions & atomic single execution
    apr, _ = daemon_store.create_approval(
        kind="mail_send",
        title="Send reply draft",
        summary="send to alice",
        payload={"to": "alice@example.com"},
    )
    with pytest.raises(IllegalApprovalTransitionError):
        daemon_store.mark_approval_executed(apr.id, result="nope")

    approved = daemon_store.decide_approval(apr.id, approve=True, note="looks good")
    assert approved.status == ApprovalStatus.APPROVED
    with pytest.raises(IllegalApprovalTransitionError):
        daemon_store.decide_approval(apr.id, approve=False)
    claimed_apr = daemon_store.claim_next_approved_for_execution()
    assert claimed_apr is not None and claimed_apr.id == apr.id
    assert claimed_apr.status == ApprovalStatus.EXECUTING
    assert daemon_store.claim_next_approved_for_execution() is None
    done_apr = daemon_store.mark_approval_executed(apr.id, result="sent-id-42", success=True)
    assert done_apr.status == ApprovalStatus.EXECUTED

    # 2. Exact-ID CAS does NOT hijack an earlier approved mail_send item
    repo = init_git_repo(tmp_path / "repo")
    orch_store = OrchestratorStore(agent_paths.orchestrator_db_path)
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
    daemon_store.decide_approval(apr_resume.id, approve=True, note="go ahead")
    claimed_resume = daemon_store.claim_approval_for_execution(apr_resume.id)
    assert claimed_resume is not None and claimed_resume.id == apr_resume.id
    exec_msg = await TaskResumeApprovalExecutor(orch_store).execute(claimed_resume)
    daemon_store.mark_approval_executed(claimed_resume.id, result=exec_msg, success=True)
    assert daemon_store.get_approval(apr_mail.id).status == ApprovalStatus.APPROVED  # type: ignore[union-attr]
    assert daemon_store.get_approval(apr_resume.id).status == ApprovalStatus.EXECUTED  # type: ignore[union-attr]


async def test_approval_expiry_enforcement_and_daemon_sweep(tmp_path: Path) -> None:
    store = DaemonStore(tmp_path / "expiry.db")
    assert store.schema_version() == 2

    t0 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)
    with pytest.raises(ValueError):
        store.create_approval(kind="mail_send", title="Bad expiry", expires_at="not-a-timestamp", now=t0)

    # Non-UTC ISO offset normalizes to UTC
    apr_expire_on_decide, _ = store.create_approval(
        kind="mail_send",
        title="Send draft A",
        expires_at="2026-11-26T18:30:00+08:00",  # == 10:30:00+00:00
        now=t0,
    )
    assert apr_expire_on_decide.expires_at == "2026-11-26T10:30:00+00:00"

    apr_expire_by_sweep, _ = store.create_approval(
        kind="mail_send",
        title="Send draft B",
        expires_at="2026-11-26T10:15:00Z",
        now=t0,
    )
    apr_still_valid, _ = store.create_approval(
        kind="mail_send",
        title="Send draft C",
        expires_at="2026-11-26T12:00:00+00:00",
        now=t0,
    )

    assert store.summary_counts(now=t0 + timedelta(minutes=5))["pending_approvals"] == 3
    assert store.summary_counts(now=t0 + timedelta(minutes=20))["pending_approvals"] == 2

    swept = store.expire_stale_approvals(now=t0 + timedelta(minutes=20))
    assert swept == 1
    assert store.get_approval(apr_expire_by_sweep.id).status == ApprovalStatus.EXPIRED  # type: ignore[union-attr]
    assert store.get_approval(apr_expire_on_decide.id).status == ApprovalStatus.PENDING  # type: ignore[union-attr]

    with pytest.raises(IllegalApprovalTransitionError, match="expired"):
        store.decide_approval(apr_expire_on_decide.id, approve=True, now=t0 + timedelta(minutes=35))
    assert store.get_approval(apr_expire_on_decide.id).status == ApprovalStatus.EXPIRED  # type: ignore[union-attr]

    approved_c = store.decide_approval(apr_still_valid.id, approve=True, now=t0 + timedelta(minutes=35))
    assert approved_c.status == ApprovalStatus.APPROVED

    # PersonalAgentDaemon.run_once() proactively sweeps already-expired approvals
    past_apr, _ = store.create_approval(
        kind="mail_send",
        title="Already expired",
        expires_at="2020-01-01T00:00:00+00:00",
    )
    runner = PersonalAgentDaemon(paths=AgentPaths(home=tmp_path / "run_once_home"), store=store, notifiers=[])
    await runner.run_once()
    assert store.get_approval(past_apr.id).status == ApprovalStatus.EXPIRED  # type: ignore[union-attr]


@pytest.mark.parametrize("bad", [0, 6, -1, True, "2"])
async def test_extra_attempts_rejected_across_event_store_executor_and_tool(tmp_path: Path, bad: Any) -> None:
    store = DaemonStore(tmp_path / "validate.db")
    with pytest.raises(ValidationError):
        InboundEventSpec(
            source="system",
            event_type="orchestrator.needs_human",
            dedupe_key=f"bad-ea-{bad!r}",
            title="Bad extra attempts",
            approval_kind="task_resume",
            approval_payload={"task_id": "tsk_1", "extra_attempts": bad},
        )
    with pytest.raises(ValueError, match="extra_attempts"):
        store.create_approval(
            kind="task_resume",
            title="Bad extra attempts",
            payload={"task_id": "tsk_1", "extra_attempts": bad},
        )

    orch_store = OrchestratorStore(tmp_path / "orch_validate.db")
    if not isinstance(bad, str):
        executor = TaskResumeApprovalExecutor(orch_store)
        crafted = ApprovalRecord(
            id="apr_crafted",
            kind="task_resume",
            title="Crafted",
            summary="",
            payload={"task_id": "tsk_1", "extra_attempts": bad},
            status=ApprovalStatus.EXECUTING,
            created_at="2026-11-26T10:00:00+00:00",
            updated_at="2026-11-26T10:00:00+00:00",
        )
        with pytest.raises(ValueError, match="extra_attempts"):
            await executor.execute(crafted)

    if isinstance(bad, int) and not isinstance(bad, bool):
        gate_called = False

        class _TrackingGate:
            async def authorize(self, *_args: Any, **_kwargs: Any) -> None:
                nonlocal gate_called
                gate_called = True

        tools = {t.name: t for t in create_orchestrator_tools(orch_store, repo_root=tmp_path, permission_gate=_TrackingGate())}
        with pytest.raises(ValueError, match="extra_attempts"):
            await tools["resume_task"].execute({"task_id": "tsk_1", "extra_attempts": bad}, None)
        assert not gate_called


def test_legacy_v1_daemon_db_migrates_to_schema_v2(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE daemon_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO daemon_meta(key, value) VALUES ('schema_version', '1');
        CREATE TABLE cron_jobs (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            cron_expr TEXT NOT NULL,
            event_type TEXT NOT NULL,
            title TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            priority TEXT NOT NULL DEFAULT 'normal',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_run_at TEXT NOT NULL DEFAULT '',
            next_run_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        INSERT INTO cron_jobs(id, name, cron_expr, event_type, title, updated_at)
        VALUES ('crn_legacy', 'legacy_daily', '0 9 * * *', 'digest.daily', 'Legacy Daily', '2026-11-26T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    migrated = DaemonStore(legacy_db)
    assert migrated.schema_version() == 2
    jobs = migrated.list_cron_jobs()
    assert len(jobs) == 1
    assert jobs[0].name == "legacy_daily"
    assert jobs[0].timezone == "local"


def test_cron_scheduler_wake_safe_leap_day_timezone_dom_dow_and_step(tmp_path: Path) -> None:
    # 1. Wake-safe & idempotent after multi-hour laptop sleep
    store = DaemonStore(tmp_path / "daemon.db")
    sched = CronScheduler(store)
    t0 = datetime(2026, 11, 26, 8, 0, 0, tzinfo=UTC)
    sched.register_job(
        name="quarter-hour",
        cron_expr="*/15 * * * *",
        timezone="UTC",
        event_type="cron.brief",
        title="Quarter brief",
        now=t0,
    )
    assert sched.tick(now=datetime(2026, 11, 26, 8, 10, 0, tzinfo=UTC)) == []
    fired = sched.tick(now=datetime(2026, 11, 26, 11, 20, 0, tzinfo=UTC))
    assert len(fired) == 1
    assert sched.tick(now=datetime(2026, 11, 26, 11, 20, 30, tzinfo=UTC)) == []
    assert store.list_cron_jobs()[0].next_run_at == "2026-11-26T11:30:00+00:00"

    # 2. Step syntax `5/15`, Vixie DOM+DOW OR semantics, and IANA timezone
    mins, *_rest = parse_cron_expression("5/15 * * * *")
    assert mins == {5, 20, 35, 50}

    next_or = compute_next_run("0 9 15 * 1", datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC), timezone="UTC")
    assert next_or == datetime(2026, 11, 30, 9, 0, 0, tzinfo=UTC)

    next_tz = compute_next_run("0 9 * * *", datetime(2026, 11, 26, 0, 30, 0, tzinfo=UTC), timezone="Asia/Shanghai")
    assert next_tz == datetime(2026, 11, 26, 1, 0, 0, tzinfo=UTC)

    # 3. Leap day `0 0 29 2 *` advances 2028-02-29 -> 2032-02-29 without crashing tick()
    cron_store = DaemonStore(tmp_path / "cron_leap.db")
    leap_sched = CronScheduler(cron_store)
    leap_sched.register_job(
        name="leap-day",
        cron_expr="0 0 29 2 *",
        timezone="UTC",
        event_type="cron.leap",
        title="Leap Day",
        now=datetime(2028, 2, 28, 23, 0, 0, tzinfo=UTC),
    )
    leap_fired = leap_sched.tick(now=datetime(2028, 2, 29, 0, 0, 0, tzinfo=UTC))
    assert len(leap_fired) == 1
    assert cron_store.list_cron_jobs()[0].next_run_at == "2032-02-29T00:00:00+00:00"
