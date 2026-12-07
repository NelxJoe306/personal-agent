from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .executor import CodingExecutor, DEFAULT_EXEC_TIMEOUT_SECONDS, build_coding_worker_prompt
from .models import (
    LeaseLostError,
    RunRecord,
    RunStatus,
    SubagentEvent,
    SubagentEventCallback,
    SubagentEventKind,
    TaskRecord,
    TaskStatus,
)
from .store import DEFAULT_LEASE_SECONDS, OrchestratorStore
from .verifier import ArtifactDeliverer, ArtifactVerifier, IndependentVerifier, PatchDeliverer
from .worktree import WorktreeHandle, WorktreeManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunOutcome:
    task_id: str
    run_id: str
    attempt: int
    task_status: TaskStatus
    run_status: RunStatus
    detail: str = ""


class OrchestratorWorker:
    """Single-machine resident orchestrator loop: atomic claim -> heartbeat -> worktree exec -> triple verification -> delivery."""

    def __init__(
        self,
        *,
        worker_id: str,
        store: OrchestratorStore,
        executor: CodingExecutor,
        verifier: ArtifactVerifier | None = None,
        deliverer: ArtifactDeliverer | None = None,
        deliveries_dir: Path | None = None,
        worktrees_root: Path | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        heartbeat_interval_seconds: float = 30.0,
        exec_timeout_seconds: int = DEFAULT_EXEC_TIMEOUT_SECONDS,
        poll_interval_seconds: float = 1.0,
        max_concurrency: int = 3,
        cleanup_on_failure: bool = True,
        cleanup_on_done: bool = True,
        on_subagent_event: SubagentEventCallback | None = None,
        on_task_terminal: Callable[[RunOutcome], Any] | None = None,
        index_allocator: Callable[[], int] | None = None,
    ) -> None:
        self.worker_id = worker_id
        self.store = store
        self.executor = executor
        self.verifier: ArtifactVerifier = verifier or IndependentVerifier()
        if deliverer is not None:
            self.deliverer: ArtifactDeliverer = deliverer
        else:
            default_deliveries = deliveries_dir or (store.db_path.parent / "deliveries")
            self.deliverer = PatchDeliverer(default_deliveries)
        self.worktrees_root = worktrees_root
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = max(0.05, heartbeat_interval_seconds)
        self.exec_timeout_seconds = exec_timeout_seconds
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self.max_concurrency = max(1, max_concurrency)
        self.cleanup_on_failure = cleanup_on_failure
        self.cleanup_on_done = cleanup_on_done
        self.on_subagent_event: SubagentEventCallback | None = on_subagent_event
        self.on_task_terminal: Callable[[RunOutcome], Any] | None = on_task_terminal
        self.index_allocator: Callable[[], int] | None = index_allocator
        self._subagent_seq: int = 0
        self._repo_locks: dict[Path, asyncio.Lock] = {}

    def _repo_lock(self, repo_path: Path) -> asyncio.Lock:
        """Serialize git worktree metadata mutations (add/remove/prune) per repository while keeping execution parallel."""
        key = repo_path.resolve()
        lock = self._repo_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._repo_locks[key] = lock
        return lock

    async def _cleanup_worktree_locked(
        self,
        mgr: WorktreeManager,
        repo_path: Path,
        worktree_path: Path,
        *,
        branch: str | None = None,
        delete_branch: bool = True,
    ) -> None:
        async with self._repo_lock(repo_path):
            await mgr.cleanup_worktree(worktree_path, branch=branch, delete_branch=delete_branch)

    def _next_subagent_index(self) -> int:
        if self.index_allocator is not None:
            return self.index_allocator()
        self._subagent_seq += 1
        return self._subagent_seq

    @staticmethod
    def _failure_event_status(task_status: TaskStatus) -> str:
        """Map a failed run whose task will be retried (TaskStatus.RUNNING) to 'rework' for clear UI display."""
        return "rework" if task_status == TaskStatus.RUNNING else task_status.value

    def _emit_subagent(
        self,
        *,
        subagent_index: int,
        task_id: str,
        run_id: str,
        attempt: int,
        title: str,
        kind: SubagentEventKind,
        text: str = "",
        status: str = "",
    ) -> None:
        cb = self.on_subagent_event
        if cb is None:
            return
        try:
            cb(
                SubagentEvent(
                    subagent_index=subagent_index,
                    task_id=task_id,
                    run_id=run_id,
                    attempt=attempt,
                    title=title,
                    kind=kind,
                    text=text,
                    status=status,
                )
            )
        except Exception:
            logger.debug("Subagent event listener raised an error", exc_info=True)

    async def _heartbeat_loop(
        self,
        run_id: str,
        exec_task: asyncio.Task[object],
        lease_lost: asyncio.Event,
        stop_heartbeat: asyncio.Event,
    ) -> None:
        while not stop_heartbeat.is_set():
            try:
                await asyncio.wait_for(stop_heartbeat.wait(), timeout=self.heartbeat_interval_seconds)
                return
            except TimeoutError:
                pass
            renewed = await asyncio.to_thread(
                self.store.renew_lease,
                run_id,
                self.worker_id,
                lease_seconds=self.lease_seconds,
            )
            if not renewed:
                logger.warning("Lease lost for run %s (worker=%s); aborting execution immediately.", run_id, self.worker_id)
                lease_lost.set()
                if not exec_task.done():
                    exec_task.cancel()
                return

    def _notify_terminal(self, outcome: RunOutcome) -> None:
        cb = self.on_task_terminal
        if cb is None or outcome.task_status not in {TaskStatus.DONE, TaskStatus.NEEDS_HUMAN}:
            return
        try:
            cb(outcome)
        except Exception:
            logger.debug("on_task_terminal callback raised an error", exc_info=True)

    async def _execute_claimed_and_notify(self, task: TaskRecord, run: RunRecord) -> RunOutcome:
        outcome = await self._execute_claimed(task, run)
        self._notify_terminal(outcome)
        return outcome

    async def run_once(self) -> RunOutcome | None:
        claimed = await asyncio.to_thread(
            self.store.claim_next_run,
            self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if claimed is None:
            return None
        task, run = claimed
        return await self._execute_claimed_and_notify(task, run)

    async def _execute_claimed(self, task: TaskRecord, run: RunRecord) -> RunOutcome:
        subagent_index = self._next_subagent_index()
        repo_path = Path(task.spec.repo_path)
        mgr = WorktreeManager(repo_path, worktrees_root=self.worktrees_root)
        handle: WorktreeHandle | None = None
        started_epoch = time.time()

        self._emit_subagent(
            subagent_index=subagent_index,
            task_id=task.id,
            run_id=run.id,
            attempt=run.attempt,
            title=task.spec.title,
            kind="started",
            status="running",
        )

        try:
            async with self._repo_lock(repo_path):
                handle = await mgr.create_worktree(
                    run_id=run.id,
                    task_id=task.id,
                    attempt=run.attempt,
                    base_ref=task.spec.base_ref,
                )
            run = await asyncio.to_thread(
                self.store.mark_run_executing,
                run.id,
                self.worker_id,
                worktree_path=str(handle.path),
                branch=handle.branch,
                base_commit=handle.base_commit,
            )
        except LeaseLostError as exc:
            if handle is not None and self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=task.id,
                run_id=run.id,
                attempt=run.attempt,
                title=task.spec.title,
                kind="finished",
                text=str(exc),
                status="abandoned",
            )
            return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, str(exc))
        except Exception as exc:
            if handle is not None and self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            t_after, r_after = await asyncio.to_thread(
                self.store.mark_run_failed,
                run.id,
                self.worker_id,
                error=f"Worktree setup failed: {type(exc).__name__}: {exc}",
            )
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=t_after.id,
                run_id=r_after.id,
                attempt=r_after.attempt,
                title=task.spec.title,
                kind="finished",
                text=r_after.error,
                status=self._failure_event_status(t_after.status),
            )
            return RunOutcome(t_after.id, r_after.id, r_after.attempt, t_after.status, r_after.status, r_after.error)

        prompt = build_coding_worker_prompt(task, handle)
        lease_lost = asyncio.Event()
        stop_heartbeat = asyncio.Event()

        def _forward_raw_event(payload: dict[str, Any]) -> None:
            ev_type = str(payload.get("type", ""))
            if ev_type == "thinking_delta":
                delta = str(payload.get("delta", ""))
                if delta:
                    self._emit_subagent(
                        subagent_index=subagent_index,
                        task_id=task.id,
                        run_id=run.id,
                        attempt=run.attempt,
                        title=task.spec.title,
                        kind="thinking_delta",
                        text=delta,
                    )
            elif ev_type == "tool_start":
                name = str(payload.get("tool_name", "tool"))
                short = str(payload.get("short_arg", ""))
                label = f"{name}({short})" if short else name
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="tool_start",
                    text=label,
                )
            elif ev_type == "tool_end":
                name = str(payload.get("tool_name", "tool"))
                is_err = bool(payload.get("is_error"))
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="tool_end",
                    text=name,
                    status="error" if is_err else "ok",
                )

        exec_kwargs: dict[str, Any] = {"timeout_seconds": self.exec_timeout_seconds}
        try:
            sig = inspect.signature(self.executor.execute)
            if "on_event" in sig.parameters:
                exec_kwargs["on_event"] = _forward_raw_event
        except (TypeError, ValueError):
            pass

        exec_task = asyncio.create_task(
            self.executor.execute(task, run, handle, prompt, **exec_kwargs)
        )
        hb_task = asyncio.create_task(self._heartbeat_loop(run.id, exec_task, lease_lost, stop_heartbeat))
        try:
            exec_res = await exec_task
        except asyncio.CancelledError:
            if lease_lost.is_set():
                if self.cleanup_on_failure:
                    await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
                latest_task = await asyncio.to_thread(self.store.get_task, task.id)
                msg = "Lease lost during execution; self-stopped without committing."
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=msg,
                    status="abandoned",
                )
                return RunOutcome(
                    task.id,
                    run.id,
                    run.attempt,
                    latest_task.status if latest_task is not None else task.status,
                    RunStatus.ABANDONED,
                    msg,
                )
            if not exec_task.done():
                exec_task.cancel()
                try:
                    await asyncio.shield(asyncio.gather(exec_task, return_exceptions=True))
                except asyncio.CancelledError:
                    pass
            if self.cleanup_on_failure:
                try:
                    await asyncio.shield(
                        self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
                    )
                except Exception as cleanup_exc:
                    logger.warning("Worktree cleanup on cancellation failed for %s: %s", handle.path, cleanup_exc)
            raise
        except Exception as exc:
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            try:
                t_after, r_after = await asyncio.to_thread(
                    self.store.mark_run_failed,
                    run.id,
                    self.worker_id,
                    error=f"Coding executor crashed: {type(exc).__name__}: {exc}",
                )
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=t_after.id,
                    run_id=r_after.id,
                    attempt=r_after.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=r_after.error,
                    status=self._failure_event_status(t_after.status),
                )
                return RunOutcome(t_after.id, r_after.id, r_after.attempt, t_after.status, r_after.status, r_after.error)
            except LeaseLostError as lease_exc:
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=str(lease_exc),
                    status="abandoned",
                )
                return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, str(lease_exc))
        finally:
            stop_heartbeat.set()
            try:
                await asyncio.shield(asyncio.gather(hb_task, return_exceptions=True))
            except asyncio.CancelledError:
                hb_task.cancel()

        if lease_lost.is_set():
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            msg = "Lease lost before artifact submission."
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=task.id,
                run_id=run.id,
                attempt=run.attempt,
                title=task.spec.title,
                kind="finished",
                text=msg,
                status="abandoned",
            )
            return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, msg)

        # Coding worker timed out or exited non-zero -> record failure & allow bounded rework
        if exec_res.timed_out or exec_res.exit_code != 0:
            err_msg = (
                f"Coding worker timed out after {self.exec_timeout_seconds}s"
                if exec_res.timed_out
                else f"Coding worker exited with code {exec_res.exit_code}: {exec_res.output[:400]}"
            )
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            try:
                t_after, r_after = await asyncio.to_thread(
                    self.store.mark_run_failed,
                    run.id,
                    self.worker_id,
                    error=err_msg,
                )
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=t_after.id,
                    run_id=r_after.id,
                    attempt=r_after.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=err_msg,
                    status=self._failure_event_status(t_after.status),
                )
                return RunOutcome(t_after.id, r_after.id, r_after.attempt, t_after.status, r_after.status, err_msg)
            except LeaseLostError as lease_exc:
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=str(lease_exc),
                    status="abandoned",
                )
                return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, str(lease_exc))

        # Hard rule: exit code 0 maps ONLY to artifact_ready -> verifying (NEVER directly to done!)
        try:
            evidence = await mgr.inspect_artifacts(
                handle.path,
                started_at_epoch=started_epoch,
                base_ref=handle.base_commit,
                exit_code=0,
            )
        except Exception as exc:
            err_msg = f"Artifact inspection failed: {type(exc).__name__}: {exc}"
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            try:
                t_after, r_after = await asyncio.to_thread(
                    self.store.mark_run_failed,
                    run.id,
                    self.worker_id,
                    error=err_msg,
                )
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=t_after.id,
                    run_id=r_after.id,
                    attempt=r_after.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=err_msg,
                    status=self._failure_event_status(t_after.status),
                )
                return RunOutcome(t_after.id, r_after.id, r_after.attempt, t_after.status, r_after.status, err_msg)
            except LeaseLostError as lease_exc:
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=str(lease_exc),
                    status="abandoned",
                )
                return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, str(lease_exc))

        try:
            task, run = await asyncio.to_thread(
                self.store.mark_run_artifact_ready,
                run.id,
                self.worker_id,
                evidence=evidence,
            )
        except LeaseLostError as lease_exc:
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=task.id,
                run_id=run.id,
                attempt=run.attempt,
                title=task.spec.title,
                kind="finished",
                text=str(lease_exc),
                status="abandoned",
            )
            return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, str(lease_exc))

        # Independent read-only verification (Stage 2 of Triple Hard Checks).
        # Keep renewing the artifact_ready lease while acceptance checks run (checks can take up to 1800s).
        self._emit_subagent(
            subagent_index=subagent_index,
            task_id=task.id,
            run_id=run.id,
            attempt=run.attempt,
            title=task.spec.title,
            kind="verifying",
            status="verifying",
        )
        verify_stop = asyncio.Event()
        verify_lease_lost = asyncio.Event()
        verify_task = asyncio.create_task(
            self.verifier.verify(task, run, handle, started_at_epoch=started_epoch)
        )
        verify_hb = asyncio.create_task(
            self._heartbeat_loop(run.id, verify_task, verify_lease_lost, verify_stop)
        )
        try:
            verdict = await verify_task
            verify_stop.set()
            await asyncio.gather(verify_hb, return_exceptions=True)
            task, run = await asyncio.to_thread(
                self.store.record_verification_and_route,
                run.id,
                verdict,
            )
        except asyncio.CancelledError:
            verify_stop.set()
            try:
                await asyncio.shield(asyncio.gather(verify_hb, return_exceptions=True))
            except asyncio.CancelledError:
                verify_hb.cancel()
            if verify_lease_lost.is_set():
                if self.cleanup_on_failure:
                    await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
                latest_task = await asyncio.to_thread(self.store.get_task, task.id)
                msg = "Verification lease lost; self-stopped without recording verdict."
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=msg,
                    status="abandoned",
                )
                return RunOutcome(
                    task.id,
                    run.id,
                    run.attempt,
                    latest_task.status if latest_task is not None else task.status,
                    RunStatus.ABANDONED,
                    msg,
                )
            if not verify_task.done():
                verify_task.cancel()
                try:
                    await asyncio.shield(asyncio.gather(verify_task, return_exceptions=True))
                except asyncio.CancelledError:
                    pass
            if self.cleanup_on_failure:
                try:
                    await asyncio.shield(
                        self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
                    )
                except Exception as cleanup_exc:
                    logger.warning("Worktree cleanup on cancellation failed for %s: %s", handle.path, cleanup_exc)
            raise
        except Exception as exc:
            verify_stop.set()
            await asyncio.gather(verify_hb, return_exceptions=True)
            err_detail = f"Independent verifier failed: {type(exc).__name__}: {exc}"
            task = await asyncio.to_thread(
                self.store.transition_task,
                task.id,
                TaskStatus.NEEDS_HUMAN,
                event_type="verification.error",
                payload={"error": err_detail, "run_id": run.id},
                idempotency_key=f"{run.id}:verification.error",
            )
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=task.id,
                run_id=run.id,
                attempt=run.attempt,
                title=task.spec.title,
                kind="finished",
                text=err_detail,
                status=task.status.value,
            )
            return RunOutcome(task.id, run.id, run.attempt, task.status, RunStatus.ABANDONED, err_detail)

        if not verdict.passed:
            if self.cleanup_on_failure:
                await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=True)
            self._emit_subagent(
                subagent_index=subagent_index,
                task_id=task.id,
                run_id=run.id,
                attempt=run.attempt,
                title=task.spec.title,
                kind="finished",
                text=verdict.summary,
                status=self._failure_event_status(task.status),
            )
            return RunOutcome(task.id, run.id, run.attempt, task.status, run.status, verdict.summary)

        # Delivery check & external receipt (Stage 3 of Triple Hard Checks)
        if task.acceptance.require_delivery_receipt:
            try:
                receipt, conflict_detail = await self.deliverer.deliver(task, run, handle, verdict)
            except Exception as exc:
                receipt, conflict_detail = None, f"Delivery error: {type(exc).__name__}: {exc}"
            if receipt is None:
                # Merge/patch conflict or delivery error: NEVER force-overwrite main; escalate to needs_human and keep branch!
                task = await asyncio.to_thread(
                    self.store.transition_task,
                    task.id,
                    TaskStatus.NEEDS_HUMAN,
                    event_type="delivery.conflict",
                    payload={"detail": conflict_detail, "branch": handle.branch},
                    idempotency_key=f"{run.id}:delivery.conflict",
                )
                self._emit_subagent(
                    subagent_index=subagent_index,
                    task_id=task.id,
                    run_id=run.id,
                    attempt=run.attempt,
                    title=task.spec.title,
                    kind="finished",
                    text=conflict_detail,
                    status=task.status.value,
                )
                return RunOutcome(task.id, run.id, run.attempt, task.status, run.status, conflict_detail)
            task = await asyncio.to_thread(self.store.record_delivery_receipt, task.id, receipt)

        if self.cleanup_on_done:
            await self._cleanup_worktree_locked(mgr, repo_path, handle.path, branch=handle.branch, delete_branch=False)
        final_detail = task.receipt.ref if task.receipt is not None else verdict.summary
        self._emit_subagent(
            subagent_index=subagent_index,
            task_id=task.id,
            run_id=run.id,
            attempt=run.attempt,
            title=task.spec.title,
            kind="finished",
            text=final_detail,
            status=task.status.value,
        )
        return RunOutcome(
            task.id,
            run.id,
            run.attempt,
            task.status,
            run.status,
            final_detail,
        )

    async def run_until_idle(self, *, max_steps: int = 20) -> list[RunOutcome]:
        outcomes: list[RunOutcome] = []
        for _ in range(max(1, max_steps)):
            outcome = await self.run_once()
            if outcome is None:
                break
            outcomes.append(outcome)
        return outcomes

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        active: set[asyncio.Task[RunOutcome]] = set()
        try:
            while not stop_event.is_set():
                # Fill up to max_concurrency slots concurrently
                claimed_any = False
                while not stop_event.is_set() and len(active) < self.max_concurrency:
                    try:
                        claimed = await asyncio.to_thread(
                            self.store.claim_next_run,
                            self.worker_id,
                            lease_seconds=self.lease_seconds,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Orchestrator worker claim error: %s", exc)
                        claimed = None
                    if claimed is None:
                        break
                    claimed_any = True
                    task, run = claimed
                    active.add(asyncio.create_task(self._execute_claimed_and_notify(task, run)))

                if active:
                    done, active = await asyncio.wait(
                        active,
                        timeout=self.poll_interval_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for finished_task in done:
                        try:
                            finished_task.result()
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            logger.warning("Orchestrator worker task error: %s", exc)
                elif not claimed_any:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
                    except TimeoutError:
                        pass
        finally:
            for t in active:
                if not t.done():
                    t.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
