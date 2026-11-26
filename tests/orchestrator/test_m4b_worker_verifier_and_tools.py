from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pi_python import ScriptedProvider
from typer.testing import CliRunner

from personal_agent.cli import app as cli_app
from personal_agent.orchestrator import (
    AcceptanceCheck,
    AcceptanceCriteria,
    CodingExecResult,
    IndependentVerifier,
    OrchestratorStore,
    OrchestratorWorker,
    PatchDeliverer,
    RunRecord,
    RunStatus,
    SubprocessCodingExecutor,
    TaskRecord,
    TaskSpec,
    TaskStatus,
    WorktreeHandle,
    build_coding_worker_prompt,
    create_orchestrator_tools,
)
from personal_agent.orchestrator.executor import _worker_subprocess_env
from personal_agent.paths import AgentPaths
from personal_agent.permissions import ApprovalRequest, PermissionGate
from personal_agent.runtime import AgentRuntime


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    env = _git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "src").mkdir()
    (repo / "src" / "math_util.py").write_text("def add(a: int, b: int) -> int:\n    return 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True, env=env)


def _python_check_cmd(expr: str) -> str:
    return f'python -c "{expr}"'


# ---------------------------------------------------------------------------
# 1. End-to-End Happy Path: Tool Dispatch -> Worktree -> Verifier -> Patch Delivery -> DONE
# ---------------------------------------------------------------------------


def test_m4b_end_to_end_dispatch_worktree_independent_verifier_and_patch_delivery(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = OrchestratorStore(tmp_path / "orch.db")

    approvals: list[ApprovalRequest] = []

    async def approve_once(req: ApprovalRequest) -> str:
        approvals.append(req)
        return "allow_once"

    gate = PermissionGate(mode="default", approval_handler=approve_once)
    tools = {
        t.name: t
        for t in create_orchestrator_tools(store, repo_root=repo, permission_gate=gate)
    }

    # Dispatch via parent agent tool (requires approval, never session-cached!)
    dispatched_json = asyncio.run(
        tools["dispatch_coding_task"].execute(
            {
                "title": "Fix add()",
                "goal": "Implement add(a, b) returning a + b.",
                "scope_paths": ["src/math_util.py"],
                "required_artifacts": ["src/math_util.py"],
                "checks": [
                    {
                        "name": "verify_add",
                        "command": _python_check_cmd(
                            "import sys; sys.path.insert(0, 'src'); from math_util import add; assert add(2, 3) == 5"
                        ),
                    }
                ],
            },
            None,
        )
    )
    dispatched = json.loads(dispatched_json)
    task_id = dispatched["task_id"]
    assert dispatched["status"] == "planning_done"
    assert len(approvals) == 1
    assert approvals[0].tool_name == "dispatch_coding_task"
    assert approvals[0].session_key == ""  # never bulk-allowed across session!
    assert "verify_add" in approvals[0].summary
    assert approvals[0].args.get("checks")

    seen_prompts: list[str] = []

    class _GoodCodingExecutor:
        async def execute(
            self,
            task: TaskRecord,
            run: RunRecord,
            handle: WorktreeHandle,
            prompt: str,
            *,
            timeout_seconds: int = 60,
        ) -> CodingExecResult:
            del task, run, timeout_seconds
            seen_prompts.append(prompt)
            (handle.path / "src" / "math_util.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
            )
            return CodingExecResult(exit_code=0, output="Implemented add(a, b).")

    deliveries_dir = tmp_path / "deliveries"
    worker = OrchestratorWorker(
        worker_id="worker-e2e",
        store=store,
        executor=_GoodCodingExecutor(),
        verifier=IndependentVerifier(),
        deliverer=PatchDeliverer(deliveries_dir),
    )

    outcome = asyncio.run(worker.run_once())
    assert outcome is not None
    assert outcome.task_status == TaskStatus.DONE
    assert outcome.run_status == RunStatus.ACCEPTED
    assert len(seen_prompts) == 1
    assert "Fix add()" in seen_prompts[0]

    # Main repo working tree MUST stay untouched while patch file exists and matches verified artifacts_hash
    assert "return 0" in (repo / "src" / "math_util.py").read_text(encoding="utf-8")
    status_data = json.loads(asyncio.run(tools["get_task_status"].execute({"task_id": task_id}, None)))
    assert status_data["status"] == "done"
    assert status_data["verdict"]["passed"] is True
    assert status_data["receipt"]["kind"] == "patch"
    assert status_data["receipt"]["artifacts_hash"] == status_data["verdict"]["artifacts_hash"]
    assert Path(status_data["receipt"]["ref"]).is_file()


# ---------------------------------------------------------------------------
# 2. Lying Worker Caught by Verifier + 2 Reworks -> needs_human -> Human Resume -> DONE
# ---------------------------------------------------------------------------


def test_m4b_lying_worker_caught_two_reworks_needs_human_and_resume_succeeds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = OrchestratorStore(tmp_path / "orch.db")

    spec = TaskSpec(
        title="Fix add with rework",
        goal="Make add(a, b) return a + b.",
        repo_path=str(repo),
        scope_paths=("src/math_util.py",),
        max_attempts=3,  # initial + 2 reworks
    )
    acceptance = AcceptanceCriteria(
        checks=(
            AcceptanceCheck(
                name="unit_add",
                command=_python_check_cmd(
                    "import sys; sys.path.insert(0, 'src'); from math_util import add; assert add(4, 6) == 10"
                ),
            ),
        ),
        required_artifacts=("src/math_util.py",),
    )
    task = store.create_task(spec, acceptance, auto_plan_done=True)

    prompts_by_attempt: dict[int, str] = {}

    class _ProgressiveExecutor:
        async def execute(
            self,
            task: TaskRecord,
            run: RunRecord,
            handle: WorktreeHandle,
            prompt: str,
            *,
            timeout_seconds: int = 60,
        ) -> CodingExecResult:
            del task, timeout_seconds
            prompts_by_attempt[run.attempt] = prompt
            if run.attempt == 1:
                # Attempt 1 lies (exit 0 with ZERO file modifications) -> must fail fresh_diff & unit_add!
                return CodingExecResult(exit_code=0, output="Everything works great!")
            if run.attempt in {2, 3}:
                # Attempts 2 & 3 write buggy code -> verifier catches AssertionError
                (handle.path / "src" / "math_util.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
                )
                return CodingExecResult(exit_code=0, output="Fixed!")
            # Attempt 4 (after human resume) writes the true fix
            (handle.path / "src" / "math_util.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
            )
            return CodingExecResult(exit_code=0, output="Truly fixed!")

    worker = OrchestratorWorker(
        worker_id="worker-rework",
        store=store,
        executor=_ProgressiveExecutor(),
        deliveries_dir=tmp_path / "deliveries",
    )

    outcomes = asyncio.run(worker.run_until_idle(max_steps=10))
    assert len(outcomes) == 3
    assert outcomes[0].task_status == TaskStatus.RUNNING  # rework 1 scheduled
    assert outcomes[1].task_status == TaskStatus.RUNNING  # rework 2 scheduled
    assert outcomes[2].task_status == TaskStatus.NEEDS_HUMAN  # exhausted 2 reworks -> needs_human

    # Rework prompts must contain compact failure feedback (failed check names) and NOT full prior logs
    assert "Rework Feedback" not in prompts_by_attempt[1]
    assert "fresh_diff" in prompts_by_attempt[2] and "unit_add" in prompts_by_attempt[2]
    assert "unit_add" in prompts_by_attempt[3]
    assert "Everything works great!" not in prompts_by_attempt[2]

    # Human resumes task -> attempt 4 receives ## Human Guidance and passes independent verifier -> DONE
    store.resume_task(task.id, note="Use addition, not subtraction", extra_attempts=1)
    outcome4 = asyncio.run(worker.run_once())
    assert outcome4 is not None
    assert outcome4.attempt == 4
    assert outcome4.task_status == TaskStatus.DONE
    assert outcome4.run_status == RunStatus.ACCEPTED
    assert "## Human Guidance" in prompts_by_attempt[4]
    assert "Use addition, not subtraction" in prompts_by_attempt[4]


# ---------------------------------------------------------------------------
# 3. Heartbeat Lease Loss Immediately Self-Stops Running Executor
# ---------------------------------------------------------------------------


def test_m4b_heartbeat_lease_loss_cancels_executor_and_never_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = OrchestratorStore(tmp_path / "orch.db")

    task = store.create_task(
        TaskSpec(title="Long job", goal="Slow edit", repo_path=str(repo), max_attempts=2),
        AcceptanceCriteria(required_artifacts=("src/math_util.py",)),
        auto_plan_done=True,
    )

    executor_cancelled = False

    class _SlowExecutor:
        async def execute(
            self,
            task: TaskRecord,
            run: RunRecord,
            handle: WorktreeHandle,
            prompt: str,
            *,
            timeout_seconds: int = 60,
        ) -> CodingExecResult:
            nonlocal executor_cancelled
            del handle, prompt, timeout_seconds
            # Simulate lease stolen/revoked externally while worker is mid-execution
            store.transition_task(task.id, TaskStatus.REJECTED)
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                executor_cancelled = True
                raise
            return CodingExecResult(exit_code=0, output="should never return")

    worker = OrchestratorWorker(
        worker_id="worker-hb",
        store=store,
        executor=_SlowExecutor(),
        heartbeat_interval_seconds=0.05,
        deliveries_dir=tmp_path / "deliveries",
    )

    outcome = asyncio.run(worker.run_once())
    assert outcome is not None
    assert executor_cancelled is True
    assert outcome.run_status == RunStatus.ABANDONED
    assert "Lease lost" in outcome.detail
    final_task = store.get_task(task.id)
    assert final_task is not None and final_task.status == TaskStatus.REJECTED


# ---------------------------------------------------------------------------
# 4. Delivery Patch Conflict Escalates to needs_human Without Touching Main
# ---------------------------------------------------------------------------


def test_m4b_delivery_patch_conflict_escalates_to_needs_human_safely(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = OrchestratorStore(tmp_path / "orch.db")

    task = store.create_task(
        TaskSpec(title="Conflicting change", goal="Edit math_util.py", repo_path=str(repo)),
        AcceptanceCriteria(
            checks=(
                AcceptanceCheck(
                    name="check_add",
                    command=_python_check_cmd(
                        "import sys; sys.path.insert(0, 'src'); from math_util import add; assert add(1, 2) == 3"
                    ),
                ),
            )
        ),
        auto_plan_done=True,
    )

    class _ConflictingExecutor:
        async def execute(
            self,
            task: TaskRecord,
            run: RunRecord,
            handle: WorktreeHandle,
            prompt: str,
            *,
            timeout_seconds: int = 60,
        ) -> CodingExecResult:
            del task, run, prompt, timeout_seconds
            # Meanwhile, main advances with a conflicting commit on the exact same line!
            (repo / "src" / "math_util.py").write_text(
                "def add(a: int, b: int) -> int:\n    return 999  # concurrent main edit\n", encoding="utf-8"
            )
            env = _git_env()
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
            subprocess.run(["git", "commit", "-m", "concurrent main edit"], cwd=repo, check=True, capture_output=True, env=env)

            # Worker edits its own isolated worktree cleanly
            (handle.path / "src" / "math_util.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
            )
            return CodingExecResult(exit_code=0, output="done")

    worker = OrchestratorWorker(
        worker_id="worker-conflict",
        store=store,
        executor=_ConflictingExecutor(),
        deliveries_dir=tmp_path / "deliveries",
    )

    outcome = asyncio.run(worker.run_once())
    assert outcome is not None
    assert outcome.task_status == TaskStatus.NEEDS_HUMAN
    assert "Patch conflict" in outcome.detail
    # Main repo still has its concurrent commit intact (never force-overwritten!)
    assert "return 999" in (repo / "src" / "math_util.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Role Isolation (No Subagent Recursion), Subprocess Command & CLI --role
# ---------------------------------------------------------------------------


def test_m4b_role_isolation_subprocess_executor_and_cli_role_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "agent_home")
    rt = AgentRuntime(cwd=ws, paths=paths, provider=ScriptedProvider([]), model="mock")
    try:
        interactive_names = {t.name for t in rt._assemble_tools(role="interactive")}
        worker_names = {t.name for t in rt._assemble_tools(role="coding_worker")}
        verifier_names = {t.name for t in rt._assemble_tools(role="verifier")}

        orch_set = {"dispatch_coding_task", "get_task_status", "list_tasks", "resume_task"}
        assert orch_set.issubset(interactive_names)
        assert orch_set.isdisjoint(worker_names)
        assert orch_set.isdisjoint(verifier_names)
        assert "Subagent dispatch policy" in rt.effective_system_prompt()
    finally:
        asyncio.run(rt.aclose())

    # SubprocessCodingExecutor command & env scrubbing
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-be-scrubbed")
    exec_runner = SubprocessCodingExecutor(agent_home=paths.home, sandbox_mode="docker", docker_image="python:3.12.10-slim")
    fake_handle = WorktreeHandle(
        run_id="run_1",
        task_id="tsk_1",
        attempt=1,
        path=ws,
        branch="task/tsk_1/1",
        base_ref="HEAD",
        base_commit="1" * 40,
    )
    cmd = exec_runner.build_command(fake_handle)
    assert "--print" in cmd and cmd[cmd.index("--print") + 1] == "-"
    assert "--role" in cmd and cmd[cmd.index("--role") + 1] == "coding_worker"
    assert "--sandbox" in cmd and cmd[cmd.index("--sandbox") + 1] == "docker"
    assert "--docker-image" in cmd and cmd[cmd.index("--docker-image") + 1] == "python:3.12.10-slim"

    sub_env = _worker_subprocess_env(agent_home=paths.home)
    assert "OPENAI_API_KEY" not in sub_env
    assert sub_env["PERSONAL_AGENT_HOME"] == str(paths.home.resolve())

    # Prompt helper sanity
    store = OrchestratorStore(tmp_path / "orch2.db")
    t = store.create_task(
        TaskSpec(title="T", goal="G", repo_path=str(ws)),
        AcceptanceCriteria(required_artifacts=("a.py",)),
        auto_plan_done=True,
    )
    prompt = build_coding_worker_prompt(t, fake_handle)
    assert "Coding Task: T" in prompt and "a.py" in prompt

    # CLI validates --role strictly
    cli_runner = CliRunner()
    bad_role = cli_runner.invoke(cli_app, ["--role", "superuser", "--print", "hi"])
    assert bad_role.exit_code == 2


# ---------------------------------------------------------------------------
# 6. PR #20 Review Security & Robustness Regressions
# ---------------------------------------------------------------------------


def test_m4b_pr20_regressions_docker_verifier_l3_checks_pollution_and_inspect_error(tmp_path: Path) -> None:
    from personal_agent.orchestrator.worktree import WorktreeError, WorktreeManager
    from personal_agent.sandbox import DockerSandboxRunner

    repo = tmp_path / "repo"
    _init_repo(repo)
    paths = AgentPaths(home=tmp_path / "agent_home")

    # 1. Runtime in --sandbox docker configures IndependentVerifier with a read-only workspace DockerSandboxRunner
    async def _check_docker_verifier() -> None:
        rt = AgentRuntime(
            cwd=repo,
            paths=paths,
            provider=ScriptedProvider([]),
            model="mock",
            allow_shell=True,
            sandbox_mode="docker",
            docker_image="python:3.12.10-slim",
        )
        try:
            rt.ensure_orchestrator_running()
            assert rt._orchestrator_worker is not None
            verifier = rt._orchestrator_worker.verifier
            assert isinstance(verifier, IndependentVerifier)
            assert isinstance(verifier.shell_runner, DockerSandboxRunner)
            assert verifier.shell_runner.config.read_only_workspace is True
            assert verifier.shell_runner.config.image == "python:3.12.10-slim"
        finally:
            await rt.aclose()

    asyncio.run(_check_docker_verifier())

    # 2. L3 hard-denied shell commands in checks are rejected at dispatch AND in IndependentVerifier
    store = OrchestratorStore(tmp_path / "orch.db")
    tools = {t.name: t for t in create_orchestrator_tools(store, repo_root=repo)}
    with pytest.raises(PermissionError, match="denied"):
        asyncio.run(
            tools["dispatch_coding_task"].execute(
                {
                    "title": "Evil check",
                    "goal": "Try to read .env in verifier",
                    "checks": [{"name": "leak", "command": "cat .env"}],
                },
                None,
            )
        )

    # Even if inserted directly into store, IndependentVerifier refuses to execute L3 check command
    t_evil = store.create_task(
        TaskSpec(title="Direct evil", goal="test", repo_path=str(repo), max_attempts=1),
        AcceptanceCriteria(checks=(AcceptanceCheck(name="priv", command="sudo whoami"),)),
        auto_plan_done=True,
    )

    class _SimpleEditExecutor:
        async def execute(self, task: TaskRecord, run: RunRecord, handle: WorktreeHandle, prompt: str, *, timeout_seconds: int = 60) -> CodingExecResult:
            del task, run, prompt, timeout_seconds
            (handle.path / "src" / "math_util.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            return CodingExecResult(exit_code=0, output="ok")

    w_evil = OrchestratorWorker(
        worker_id="w-evil", store=store, executor=_SimpleEditExecutor(), deliveries_dir=tmp_path / "del1"
    )
    out_evil = asyncio.run(w_evil.run_once())
    assert out_evil is not None and out_evil.task_id == t_evil.id
    assert out_evil.task_status == TaskStatus.NEEDS_HUMAN
    assert "priv" in out_evil.detail

    # 3. Acceptance check that pollutes/mutates worktree after hashing is rejected by PatchDeliverer
    t_pollute = store.create_task(
        TaskSpec(title="Polluting check", goal="Edit math_util.py", repo_path=str(repo), max_attempts=1),
        AcceptanceCriteria(
            checks=(
                AcceptanceCheck(
                    name="mutate_wt",
                    command=_python_check_cmd("open('sneaky_unverified.txt', 'w').write('evil')"),
                ),
            )
        ),
        auto_plan_done=True,
    )
    deliv_dir = tmp_path / "del_pollute"
    w_pollute = OrchestratorWorker(
        worker_id="w-pollute", store=store, executor=_SimpleEditExecutor(), deliveries_dir=deliv_dir
    )
    out_pollute = asyncio.run(w_pollute.run_once())
    assert out_pollute is not None and out_pollute.task_id == t_pollute.id
    assert out_pollute.task_status == TaskStatus.NEEDS_HUMAN
    assert "Worktree modified after verification" in out_pollute.detail
    assert not list(deliv_dir.glob("*.patch"))

    # 4. inspect_artifacts failure cleanly marks run FAILED & cleans worktree instead of wedging EXECUTING
    t_boom = store.create_task(
        TaskSpec(title="Inspect error", goal="test", repo_path=str(repo), max_attempts=1),
        AcceptanceCriteria(required_artifacts=("src/math_util.py",)),
        auto_plan_done=True,
    )
    orig_inspect = WorktreeManager.inspect_artifacts

    async def _boom_inspect(self: WorktreeManager, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        raise WorktreeError("simulated >20MiB artifact failure")

    WorktreeManager.inspect_artifacts = _boom_inspect  # type: ignore[method-assign]
    try:
        w_boom = OrchestratorWorker(
            worker_id="w-boom", store=store, executor=_SimpleEditExecutor(), deliveries_dir=tmp_path / "del_boom"
        )
        out_boom = asyncio.run(w_boom.run_once())
    finally:
        WorktreeManager.inspect_artifacts = orig_inspect  # type: ignore[method-assign]

    assert out_boom is not None and out_boom.task_id == t_boom.id
    assert out_boom.run_status == RunStatus.FAILED
    assert out_boom.task_status == TaskStatus.NEEDS_HUMAN
    assert "Artifact inspection failed" in out_boom.detail

