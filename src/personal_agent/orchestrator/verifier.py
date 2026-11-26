from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from pi_python import Agent, RunLimits, ScriptedProvider, ToolInvocation, tool

from ..permissions import _is_hard_denied_shell
from ..sandbox import ShellRunner
from ..tools import scrub_subprocess_env
from .models import (
    DeliveryReceipt,
    RunRecord,
    TaskRecord,
    VerificationVerdict,
)
from .worktree import WorktreeHandle, WorktreeManager

MAX_CHECK_OUTPUT_CHARS = 2_000


class ArtifactVerifier(Protocol):
    async def verify(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        *,
        started_at_epoch: float,
    ) -> VerificationVerdict: ...


class ArtifactDeliverer(Protocol):
    async def deliver(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        verdict: VerificationVerdict,
    ) -> tuple[DeliveryReceipt | None, str]: ...


async def _run_check_command(
    command: str,
    *,
    cwd: Path,
    timeout_seconds: int,
    shell_runner: ShellRunner | None = None,
) -> tuple[int | None, str]:
    denied_reason = _is_hard_denied_shell(command)
    if denied_reason is not None:
        raise PermissionError(f"Acceptance check command denied ({denied_reason}): {command}")
    if shell_runner is not None:
        res = await shell_runner.run(command, workspace=cwd, timeout_seconds=max(1, timeout_seconds))
        return (None if res.timed_out else res.exit_code), res.output[:MAX_CHECK_OUTPUT_CHARS]

    env = scrub_subprocess_env()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=max(1, timeout_seconds))
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None, f"Check timed out after {timeout_seconds}s"

    text = raw_out.decode("utf-8", errors="replace").strip()
    if len(text) > MAX_CHECK_OUTPUT_CHARS:
        text = "... [truncated]\n" + text[-MAX_CHECK_OUTPUT_CHARS:]
    return proc.returncode, text


class IndependentVerifier:
    """Independent read-only verifier: re-hashes artifacts, checks freshness, and executes acceptance checks via pi_python.Agent.execute_tools."""

    def __init__(
        self,
        *,
        shell_runner: ShellRunner | None = None,
    ) -> None:
        self.shell_runner = shell_runner

    async def verify(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        *,
        started_at_epoch: float,
    ) -> VerificationVerdict:
        mgr = WorktreeManager(Path(task.spec.repo_path), worktrees_root=handle.path.parent)
        base_ref = run.base_commit or handle.base_commit or task.spec.base_ref

        # Stage 1: Independent hash & freshness re-computation (never trust coding worker self-reports).
        recomputed = await mgr.inspect_artifacts(
            handle.path,
            started_at_epoch=started_at_epoch,
            base_ref=base_ref,
            exit_code=run.evidence.exit_code if run.evidence is not None else 0,
        )

        failed_checks: list[str] = []
        evidence: dict[str, str] = {}

        if run.artifacts_hash and recomputed.artifacts_hash != run.artifacts_hash:
            failed_checks.append("artifacts_hash_integrity")
            evidence["artifacts_hash_integrity"] = (
                f"Expected {run.artifacts_hash}, recomputed {recomputed.artifacts_hash}"
            )

        if task.acceptance.require_fresh_diff:
            if not recomputed.changed_files or not recomputed.fresh_files:
                failed_checks.append("fresh_diff")
                evidence["fresh_diff"] = (
                    f"changed_files={list(recomputed.changed_files)}, "
                    f"fresh_files={list(recomputed.fresh_files)}"
                )

        resolved_wt = handle.path.resolve()
        for rel in task.acceptance.required_artifacts:
            candidate = (resolved_wt / rel).resolve()
            try:
                candidate.relative_to(resolved_wt)
                exists_ok = candidate.is_file()
            except ValueError:
                exists_ok = False
            if not exists_ok:
                check_key = f"required_artifact:{rel}"
                failed_checks.append(check_key)
                evidence[check_key] = f"Missing required artifact '{rel}' in worktree."

        # Stage 2: Execute deterministic acceptance checks through pi_python.Agent.execute_tools(..., source="application").
        if task.acceptance.checks:
            shell_runner = self.shell_runner
            wt_root = resolved_wt

            @tool
            async def run_acceptance_check(name: str, command: str, timeout_seconds: int = 120) -> str:
                """Execute a single deterministic acceptance check inside the isolated worktree."""
                exit_code, output = await _run_check_command(
                    command,
                    cwd=wt_root,
                    timeout_seconds=timeout_seconds,
                    shell_runner=shell_runner,
                )
                return json.dumps(
                    {"name": name, "exit_code": exit_code, "output": output},
                    ensure_ascii=False,
                )

            invocations = [
                ToolInvocation(
                    name="run_acceptance_check",
                    arguments={
                        "name": chk.name,
                        "command": chk.command,
                        "timeout_seconds": chk.timeout_seconds,
                    },
                )
                for chk in task.acceptance.checks
            ]
            max_total = sum(c.timeout_seconds for c in task.acceptance.checks) + 30
            verifier_agent = Agent(
                provider=ScriptedProvider([]),
                model="independent-verifier",
                tools=[run_acceptance_check],
                limits=RunLimits(run_timeout=float(max_total), cleanup_timeout=3.0),
            )
            try:
                batch_result = await verifier_agent.execute_tools(invocations, source="application")
            finally:
                await verifier_agent.aclose()

            parsed_calls: dict[str, tuple[int | None, str]] = {}
            for msg in batch_result.messages:
                data = getattr(msg, "data", None)
                if not isinstance(data, dict):
                    continue
                for call in data.get("calls", []):
                    if not isinstance(call, dict):
                        continue
                    content_blocks = call.get("content") or []
                    raw_text = "\n".join(
                        str(b.get("text", "")) for b in content_blocks if isinstance(b, dict)
                    ).strip()
                    if call.get("is_error"):
                        chk_name = str((call.get("arguments") or {}).get("name", "unknown"))
                        parsed_calls[chk_name] = (-1, raw_text or "tool execution error")
                        continue
                    try:
                        payload = json.loads(raw_text)
                        parsed_calls[str(payload["name"])] = (
                            payload.get("exit_code"),
                            str(payload.get("output", "")),
                        )
                    except Exception:
                        chk_name = str((call.get("arguments") or {}).get("name", "unknown"))
                        parsed_calls[chk_name] = (-1, raw_text or "unparseable check output")

            for chk in task.acceptance.checks:
                code, out = parsed_calls.get(chk.name, (-1, "check did not execute"))
                evidence[chk.name] = f"exit={code}: {out}" if out else f"exit={code}"
                if code != 0:
                    failed_checks.append(chk.name)

        passed = len(failed_checks) == 0
        # Always bind verdict to run.artifacts_hash if intact, otherwise recomputed hash (triggers mismatch error if tampered).
        verdict_hash = recomputed.artifacts_hash
        summary = (
            f"All {len(task.acceptance.checks)} acceptance check(s) passed "
            f"({len(recomputed.changed_files)} changed file(s))."
            if passed
            else f"Verification failed on: {', '.join(failed_checks)}"
        )
        return VerificationVerdict(
            passed=passed,
            artifacts_hash=verdict_hash,
            failed_checks=tuple(failed_checks),
            evidence=evidence,
            summary=summary,
        )


class PatchDeliverer:
    """Delivers accepted worktree artifacts as a verified unified .patch file (never force-pushes main)."""

    def __init__(self, deliveries_dir: Path) -> None:
        self.deliveries_dir = deliveries_dir.resolve()

    async def deliver(
        self,
        task: TaskRecord,
        run: RunRecord,
        handle: WorktreeHandle,
        verdict: VerificationVerdict,
    ) -> tuple[DeliveryReceipt | None, str]:
        mgr = WorktreeManager(Path(task.spec.repo_path), worktrees_root=handle.path.parent)
        base_ref = run.base_commit or handle.base_commit or task.spec.base_ref

        # Re-hash worktree right before exporting patch to ensure checks did not mutate/pollute artifacts.
        rechecked = await mgr.inspect_artifacts(
            handle.path,
            started_at_epoch=0.0,
            base_ref=base_ref,
            exit_code=0,
        )
        if rechecked.artifacts_hash != verdict.artifacts_hash:
            return None, (
                f"Worktree modified after verification (expected hash {verdict.artifacts_hash}, "
                f"got {rechecked.artifacts_hash}); refusing to export unverified patch."
            )

        self.deliveries_dir.mkdir(parents=True, exist_ok=True)
        dest_patch = self.deliveries_dir / f"{task.id}-attempt{run.attempt}.patch"
        exported = await mgr.export_patch(handle.path, dest_patch, base_ref=base_ref)
        ok, detail = await mgr.check_patch_applies_cleanly(exported)
        if not ok:
            return None, f"Patch conflict against current repository HEAD ({exported}): {detail}"
        receipt = DeliveryReceipt(
            kind="patch",
            ref=str(exported),
            artifacts_hash=verdict.artifacts_hash,
            delivered_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return receipt, ""
