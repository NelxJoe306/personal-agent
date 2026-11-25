from __future__ import annotations

import asyncio
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from personal_agent.orchestrator import (
    AcceptanceCheck,
    AcceptanceCriteria,
    DeliveryReceipt,
    ExecutionEvidence,
    InvalidStateTransitionError,
    LeaseLostError,
    OrchestratorStore,
    RunStatus,
    TaskSpec,
    TaskStatus,
    VerificationVerdict,
    WorktreeError,
    WorktreeManager,
    assert_run_transition,
    assert_task_transition,
)

_HASH_A = "a" * 64
_HASH_B = "b" * 64


def _sample_spec(repo: Path, *, max_attempts: int = 3) -> TaskSpec:
    return TaskSpec(
        title="Add greeting helper",
        goal="Implement hello(name) and unit tests.",
        repo_path=str(repo),
        base_ref="HEAD",
        scope_paths=("src/app.py", "tests/test_app.py"),
        max_attempts=max_attempts,
    )


def _sample_acceptance(*, require_delivery_receipt: bool = True) -> AcceptanceCriteria:
    return AcceptanceCriteria(
        checks=(AcceptanceCheck(name="pytest", command="pytest -q", timeout_seconds=60),),
        required_artifacts=("src/app.py",),
        require_fresh_diff=True,
        require_delivery_receipt=require_delivery_receipt,
    )


def _init_temp_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True, env=env)


# ---------------------------------------------------------------------------
# 1. Pydantic Strong Schemas & Deterministic State Machine Guards
# ---------------------------------------------------------------------------


def test_pydantic_schemas_reject_invalid_specs_acceptance_and_verdicts(tmp_path: Path) -> None:
    # Empty acceptance contract rejected (cannot dispatch ambiguous tasks without checks/artifacts)
    with pytest.raises(ValidationError, match="at least one deterministic check"):
        AcceptanceCriteria()

    # Duplicate check names rejected
    with pytest.raises(ValidationError, match="unique"):
        AcceptanceCriteria(
            checks=(
                AcceptanceCheck(name="pytest", command="pytest -q"),
                AcceptanceCheck(name="pytest", command="pytest -v"),
            )
        )

    # Git flag injection in base_ref & path traversal / Windows drive path rejected
    with pytest.raises(ValidationError, match="Invalid git base_ref"):
        TaskSpec(title="t", goal="g", repo_path=str(tmp_path), base_ref="--upload-pack=evil")
    with pytest.raises(ValidationError, match="safe relative paths"):
        TaskSpec(title="t", goal="g", repo_path=str(tmp_path), scope_paths=("../secret.env",))
    with pytest.raises(ValidationError, match="Invalid relative artifact path"):
        AcceptanceCriteria(required_artifacts=("C:\\Windows\\win.ini",))

    # Extra unknown fields rejected (extra='forbid')
    with pytest.raises(ValidationError):
        TaskSpec(title="t", goal="g", repo_path=str(tmp_path), rogue_field="nope")  # type: ignore[call-arg]

    # Verdict invariants: passed=True with failed_checks or passed=False with empty failed_checks rejected
    with pytest.raises(ValidationError):
        VerificationVerdict(passed=True, artifacts_hash=_HASH_A, failed_checks=("pytest",), summary="bad")
    with pytest.raises(ValidationError):
        VerificationVerdict(passed=False, artifacts_hash=_HASH_A, failed_checks=(), summary="missing check")
    with pytest.raises(ValidationError, match="64-char hex"):
        VerificationVerdict(passed=True, artifacts_hash="not-a-sha256", summary="bad hash")


def test_state_machine_rejects_illegal_transitions(tmp_path: Path) -> None:
    assert_task_transition(TaskStatus.PENDING, TaskStatus.PLANNING_DONE)
    assert_run_transition(RunStatus.EXECUTING, RunStatus.ARTIFACT_READY)

    with pytest.raises(InvalidStateTransitionError):
        assert_task_transition(TaskStatus.RUNNING, TaskStatus.DONE)  # cannot skip verifying
    with pytest.raises(InvalidStateTransitionError):
        assert_run_transition(RunStatus.CLAIMED, RunStatus.ACCEPTED)

    store = OrchestratorStore(tmp_path / "orch.db")
    task = store.create_task(_sample_spec(tmp_path), _sample_acceptance(), auto_plan_done=True)

    # transition_task forbids jumping directly to DONE
    with pytest.raises(InvalidStateTransitionError, match="Cannot transition task directly to 'done'"):
        store.transition_task(task.id, TaskStatus.DONE)


# ---------------------------------------------------------------------------
# 2. Atomic Lease Claiming, Heartbeat Renewal, Stale Lease Takeover & Anti-Double-Write
# ---------------------------------------------------------------------------


def test_atomic_claim_heartbeat_lease_expiry_and_lost_lease_rejection(tmp_path: Path) -> None:
    store = OrchestratorStore(tmp_path / "orch.db")
    t0 = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)
    task = store.create_task(_sample_spec(tmp_path, max_attempts=3), _sample_acceptance(), auto_plan_done=True, now=t0)

    # Worker A claims the task; Worker B sees nothing left to claim
    claimed_a = store.claim_next_run("worker-a", lease_seconds=90, now=t0)
    assert claimed_a is not None
    t_a, run_a = claimed_a
    assert t_a.status == TaskStatus.RUNNING
    assert t_a.attempt_count == 1
    assert run_a.status == RunStatus.CLAIMED
    assert run_a.lease_owner == "worker-a"

    assert store.claim_next_run("worker-b", lease_seconds=90, now=t0 + timedelta(seconds=10)) is None

    # Worker A transitions to executing and renews heartbeat at t0 + 30s
    run_a = store.mark_run_executing(
        run_a.id, "worker-a", worktree_path="/tmp/wt-1", branch=f"task/{task.id}/1", now=t0 + timedelta(seconds=5)
    )
    assert run_a.status == RunStatus.EXECUTING
    assert store.renew_lease(run_a.id, "worker-a", lease_seconds=90, now=t0 + timedelta(seconds=30)) is True
    assert store.renew_lease(run_a.id, "worker-b", lease_seconds=90, now=t0 + timedelta(seconds=30)) is False

    # Worker A stalls/crashes; at t0 + 125s (> 30+90=120s), lease expired -> Worker B takes over!
    t_expired = t0 + timedelta(seconds=125)
    assert store.renew_lease(run_a.id, "worker-a", lease_seconds=90, now=t_expired) is False

    claimed_b = store.claim_next_run("worker-b", lease_seconds=90, now=t_expired)
    assert claimed_b is not None
    t_b, run_b = claimed_b
    assert t_b.attempt_count == 2
    assert run_b.attempt == 2
    assert run_b.lease_owner == "worker-b"

    # Old run_a was atomically abandoned
    old_run = store.get_run(run_a.id)
    assert old_run is not None and old_run.status == RunStatus.ABANDONED

    # Zombie Worker A wakes up and tries to submit artifact_ready -> MUST raise LeaseLostError!
    ev = ExecutionEvidence(
        diff_stat="1 file changed",
        changed_files=("src/app.py",),
        fresh_files=("src/app.py",),
        artifacts_hash=_HASH_A,
        exit_code=0,
    )
    with pytest.raises(LeaseLostError):
        store.mark_run_artifact_ready(run_a.id, "worker-a", evidence=ev, now=t_expired + timedelta(seconds=1))


# ---------------------------------------------------------------------------
# 3. Triple-Check Lifecycle, Bounded Rework (Max 2 Reworks -> needs_human) & Human Resume
# ---------------------------------------------------------------------------


def test_bounded_rework_needs_human_resume_and_hash_verified_delivery(tmp_path: Path) -> None:
    store = OrchestratorStore(tmp_path / "orch.db")
    t0 = datetime(2026, 11, 25, 13, 0, 0, tzinfo=UTC)
    task = store.create_task(_sample_spec(tmp_path, max_attempts=3), _sample_acceptance(), auto_plan_done=True, now=t0)

    # Attempts 1, 2, 3 all fail verification -> attempt 1 & 2 schedule rework, attempt 3 escalates to needs_human
    for attempt in (1, 2, 3):
        now_step = t0 + timedelta(minutes=attempt)
        claimed = store.claim_next_run("worker-1", now=now_step)
        assert claimed is not None
        _t, run = claimed
        assert run.attempt == attempt
        store.mark_run_executing(
            run.id, "worker-1", worktree_path=f"/tmp/wt-{attempt}", branch=f"task/{task.id}/{attempt}", now=now_step
        )
        ev = ExecutionEvidence(
            diff_stat="1 file changed",
            changed_files=("src/app.py",),
            fresh_files=("src/app.py",),
            artifacts_hash=_HASH_A,
            exit_code=0,  # exit_code 0 NEVER jumps to done!
        )
        t_ver, r_ready = store.mark_run_artifact_ready(run.id, "worker-1", evidence=ev, now=now_step)
        assert t_ver.status == TaskStatus.VERIFYING
        assert r_ready.status == RunStatus.ARTIFACT_READY

        # Tampered/mismatched verdict hash MUST be rejected
        bad_verdict = VerificationVerdict(
            passed=True, artifacts_hash=_HASH_B, summary="wrong hash"
        )
        with pytest.raises(ValueError, match="Artifacts hash mismatch"):
            store.record_verification_and_route(run.id, bad_verdict, now=now_step)

        fail_verdict = VerificationVerdict(
            passed=False,
            artifacts_hash=_HASH_A,
            failed_checks=("pytest",),
            evidence={"pytest": f"AssertionError on attempt {attempt}"},
            summary=f"pytest failed on attempt {attempt}",
        )
        t_after, r_after = store.record_verification_and_route(run.id, fail_verdict, now=now_step)
        assert r_after.status == RunStatus.FAILED
        assert t_after.rework_feedback is not None
        assert t_after.rework_feedback.failed_checks == ("pytest",)
        if attempt < 3:
            assert t_after.status == TaskStatus.RUNNING
        else:
            assert t_after.status == TaskStatus.NEEDS_HUMAN

    # No longer claimable while in needs_human
    assert store.claim_next_run("worker-1", now=t0 + timedelta(minutes=5)) is None

    # Human resumes task with +1 attempt quota -> attempt 4 passes verification + delivery receipt -> DONE!
    resumed = store.resume_task(task.id, note="Fix edge case for empty name", extra_attempts=1, now=t0 + timedelta(minutes=6))
    assert resumed.status == TaskStatus.PLANNING_DONE
    assert resumed.max_attempts == 4

    t4_now = t0 + timedelta(minutes=7)
    claimed4 = store.claim_next_run("worker-1", now=t4_now)
    assert claimed4 is not None
    _t4, run4 = claimed4
    assert run4.attempt == 4
    store.mark_run_executing(
        run4.id, "worker-1", worktree_path="/tmp/wt-4", branch=f"task/{task.id}/4", now=t4_now
    )
    ev4 = ExecutionEvidence(
        diff_stat="2 files changed",
        changed_files=("src/app.py", "tests/test_app.py"),
        fresh_files=("src/app.py", "tests/test_app.py"),
        artifacts_hash=_HASH_B,
        exit_code=0,
    )
    store.mark_run_artifact_ready(run4.id, "worker-1", evidence=ev4, now=t4_now)

    pass_verdict = VerificationVerdict(
        passed=True,
        artifacts_hash=_HASH_B,
        evidence={"pytest": "2 passed"},
        summary="All checks passed",
    )
    t_accepted, r_accepted = store.record_verification_and_route(run4.id, pass_verdict, now=t4_now)
    assert r_accepted.status == RunStatus.ACCEPTED
    # Delivery receipt is required -> task stays in VERIFYING until real receipt is recorded!
    assert t_accepted.status == TaskStatus.VERIFYING

    # Receipt with mismatched artifacts_hash MUST be rejected
    with pytest.raises(ValueError, match="artifacts_hash mismatch"):
        store.record_delivery_receipt(
            task.id,
            DeliveryReceipt(kind="patch", ref="out.patch", artifacts_hash=_HASH_A, delivered_at="2026-11-25T13:10:00Z"),
            now=t4_now,
        )

    done_task = store.record_delivery_receipt(
        task.id,
        DeliveryReceipt(kind="patch", ref="out.patch", artifacts_hash=_HASH_B, delivered_at="2026-11-25T13:10:00Z"),
        now=t4_now,
    )
    assert done_task.status == TaskStatus.DONE
    assert done_task.receipt is not None and done_task.receipt.ref == "out.patch"


# ---------------------------------------------------------------------------
# 4. Idempotent Event Chain & Consumption Ack
# ---------------------------------------------------------------------------


def test_idempotent_events_deduplicate_and_ack(tmp_path: Path) -> None:
    store = OrchestratorStore(tmp_path / "orch.db")
    task = store.create_task(_sample_spec(tmp_path), _sample_acceptance(), auto_plan_done=True)

    ev1 = store.append_event(
        task.id, "ci.completed", {"status": "green"}, idempotency_key=f"{task.id}:ci:run-42"
    )
    ev_dup = store.append_event(
        task.id, "ci.completed", {"status": "green"}, idempotency_key=f"{task.id}:ci:run-42"
    )
    assert ev1 is not None
    assert ev_dup is None  # duplicate idempotency_key silently dropped

    unconsumed = store.pull_unconsumed_events()
    ids = [e.id for e in unconsumed]
    assert ev1.id in ids

    assert store.ack_event(ev1.id) is True
    assert store.ack_event(ev1.id) is False  # already acked
    assert ev1.id not in [e.id for e in store.pull_unconsumed_events()]


# ---------------------------------------------------------------------------
# 5. Real Git Worktree Isolation, Artifact Hashing, Patch Export & Cleanup
# ---------------------------------------------------------------------------


def test_real_git_worktree_isolation_hashing_patch_and_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "demo_repo"
    _init_temp_git_repo(repo)
    mgr = WorktreeManager(repo)

    async def _run() -> None:
        started = time.time() - 0.5
        handle = await mgr.create_worktree(run_id="run_001", task_id="tsk_alpha", attempt=1)
        assert handle.path.is_dir()
        assert handle.branch == "task/tsk_alpha/1"
        assert len(handle.base_commit) == 40
        # Worktree lies OUTSIDE repo_root and outside ~/.personal-agent
        assert repo not in handle.path.parents

        # Modify tracked file & add new untracked file inside isolated worktree
        (handle.path / "src" / "app.py").write_text("def hello(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
        (handle.path / "src" / "extra.py").write_text("VALUE = 42\n", encoding="utf-8")

        # Main repo working tree MUST remain completely clean & untouched!
        assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "def hello() -> str:\n    return 'hi'\n"
        assert not (repo / "src" / "extra.py").exists()

        ev1 = await mgr.inspect_artifacts(
            handle.path, started_at_epoch=started, base_ref=handle.base_commit, exit_code=0
        )
        assert set(ev1.changed_files) == {"src/app.py", "src/extra.py"}
        assert set(ev1.fresh_files) == {"src/app.py", "src/extra.py"}
        assert len(ev1.artifacts_hash) == 64

        # Export patch (runs git add -N inside isolated worktree); artifacts_hash MUST stay identical!
        patch_file = await mgr.export_patch(
            handle.path, tmp_path / "patches" / "run_001.patch", base_ref=handle.base_commit
        )
        patch_text = patch_file.read_text(encoding="utf-8")
        assert "def hello(name: str)" in patch_text
        assert "VALUE = 42" in patch_text

        ev2 = await mgr.inspect_artifacts(
            handle.path, started_at_epoch=started, base_ref=handle.base_commit, exit_code=0
        )
        assert ev2.artifacts_hash == ev1.artifacts_hash

        # Committing inside the isolated worktree MUST preserve identical artifacts_hash relative to base_commit
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Worker",
            "GIT_AUTHOR_EMAIL": "w@example.com",
            "GIT_COMMITTER_NAME": "Worker",
            "GIT_COMMITTER_EMAIL": "w@example.com",
        }
        subprocess.run(["git", "add", "."], cwd=handle.path, check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "commit", "-m", "worker commit"], cwd=handle.path, check=True, capture_output=True, env=git_env)
        ev_committed = await mgr.inspect_artifacts(
            handle.path, started_at_epoch=started, base_ref=handle.base_commit, exit_code=0
        )
        assert ev_committed.artifacts_hash == ev1.artifacts_hash
        assert set(ev_committed.changed_files) == {"src/app.py", "src/extra.py"}

        # Patch applies cleanly onto clean main repo
        ok, detail = await mgr.check_patch_applies_cleanly(patch_file)
        assert ok is True, detail

        # Mutating 1 byte changes artifacts_hash deterministically
        (handle.path / "src" / "extra.py").write_text("VALUE = 43\n", encoding="utf-8")
        ev3 = await mgr.inspect_artifacts(
            handle.path, started_at_epoch=started, base_ref=handle.base_commit, exit_code=0
        )
        assert ev3.artifacts_hash != ev1.artifacts_hash

        # Cleanup refuses deleting worktrees_root itself (must never wipe sibling worktrees!)
        with pytest.raises(WorktreeError, match="Refusing to remove worktrees_root"):
            await mgr.cleanup_worktree(mgr.worktrees_root)
        assert handle.path.is_dir()

        # Cleanup removes worktree and task branch, leaving main repo intact
        await mgr.cleanup_worktree(handle.path, branch=handle.branch, delete_branch=True)
        assert not handle.path.exists()
        assert (repo / "src" / "app.py").is_file()

        # Refuses deleting protected branch 'main'
        with pytest.raises(WorktreeError, match="protected branch"):
            await mgr.cleanup_worktree(handle.path, branch="main", delete_branch=True)

    asyncio.run(_run())


def test_pr19_review_regressions_base_commit_stale_verdict_and_orphan_lease_cleanup(tmp_path: Path) -> None:
    """Regressions for PR #19 review: base_commit persistence, stale verdict reset, and orphan run abandonment."""
    store = OrchestratorStore(tmp_path / "orch.db")
    t0 = datetime(2026, 11, 25, 14, 0, 0, tzinfo=UTC)
    task = store.create_task(_sample_spec(tmp_path, max_attempts=3), _sample_acceptance(), auto_plan_done=True, now=t0)

    # 1. base_commit persisted on RunRecord via mark_run_executing
    claimed1 = store.claim_next_run("worker-1", now=t0)
    assert claimed1 is not None
    _t1, run1 = claimed1
    sha_base = "1" * 40
    run1_exec = store.mark_run_executing(
        run1.id, "worker-1", worktree_path="/tmp/wt-1", branch=f"task/{task.id}/1", base_commit=sha_base, now=t0
    )
    assert run1_exec.base_commit == sha_base
    reloaded_run1 = store.get_run(run1.id)
    assert reloaded_run1 is not None and reloaded_run1.base_commit == sha_base

    # transition_task forbids direct RUNNING -> VERIFYING shortcut
    with pytest.raises(InvalidStateTransitionError, match="dedicated evidence/verdict methods"):
        store.transition_task(task.id, TaskStatus.VERIFYING, now=t0)

    # Attempt 1 passes verification (require_delivery_receipt=True -> stays in VERIFYING with verdict H1)
    ev1 = ExecutionEvidence(
        diff_stat="1 file changed", changed_files=("src/app.py",), fresh_files=("src/app.py",), artifacts_hash=_HASH_A, exit_code=0
    )
    store.mark_run_artifact_ready(run1.id, "worker-1", evidence=ev1, now=t0)
    store.record_verification_and_route(
        run1.id, VerificationVerdict(passed=True, artifacts_hash=_HASH_A, summary="ok"), now=t0
    )
    assert store.get_task(task.id).verdict is not None  # type: ignore[union-attr]

    # transition_task forbids direct VERIFYING -> RUNNING shortcut
    with pytest.raises(InvalidStateTransitionError, match="dedicated evidence/verdict methods"):
        store.transition_task(task.id, TaskStatus.RUNNING, now=t0)

    # Delivery fails -> escalated to NEEDS_HUMAN -> human resumes -> Attempt 2 artifact_ready (UNVERIFIED)
    store.transition_task(task.id, TaskStatus.NEEDS_HUMAN, event_type="delivery.failed", now=t0)
    resumed = store.resume_task(task.id, extra_attempts=1, now=t0)
    assert resumed.verdict is None  # stale verdict cleared on resume!

    claimed2 = store.claim_next_run("worker-2", now=t0)
    assert claimed2 is not None
    _t2, run2 = claimed2
    store.mark_run_executing(
        run2.id, "worker-2", worktree_path="/tmp/wt-2", branch=f"task/{task.id}/2", base_commit=sha_base, now=t0
    )
    ev2 = ExecutionEvidence(
        diff_stat="1 file changed", changed_files=("src/app.py",), fresh_files=("src/app.py",), artifacts_hash=_HASH_B, exit_code=0
    )
    t_ver2, _r2 = store.mark_run_artifact_ready(run2.id, "worker-2", evidence=ev2, now=t0)
    assert t_ver2.status == TaskStatus.VERIFYING
    assert t_ver2.verdict is None

    # Attempting to complete with Attempt 1's old hash MUST be rejected because Attempt 2 is NOT accepted!
    with pytest.raises(InvalidStateTransitionError):
        store.record_delivery_receipt(
            task.id,
            DeliveryReceipt(kind="patch", ref="stale.patch", artifacts_hash=_HASH_A, delivered_at="2026-11-25T14:05:00Z"),
            now=t0,
        )

    # 2. transition_task -> REJECTED / NEEDS_HUMAN abandons active runs & revokes leases immediately
    task2 = store.create_task(_sample_spec(tmp_path), _sample_acceptance(), auto_plan_done=True, now=t0)
    claimed_t2 = store.claim_next_run("worker-z", now=t0)
    assert claimed_t2 is not None
    _t_z, run_z = claimed_t2
    store.mark_run_executing(run_z.id, "worker-z", worktree_path="/tmp/wt-z", branch=f"task/{task2.id}/1", now=t0)

    store.transition_task(task2.id, TaskStatus.REJECTED, now=t0)
    abandoned_z = store.get_run(run_z.id)
    assert abandoned_z is not None
    assert abandoned_z.status == RunStatus.ABANDONED
    assert abandoned_z.lease_owner == ""
    assert store.renew_lease(run_z.id, "worker-z", now=t0) is False
    with pytest.raises(LeaseLostError):
        store.mark_run_failed(run_z.id, "worker-z", error="late fail", now=t0)
