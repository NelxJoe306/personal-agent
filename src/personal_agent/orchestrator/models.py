from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@^{}~-]{1,128}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class OrchestratorError(RuntimeError):
    """Base error for deterministic orchestrator operations."""


class InvalidStateTransitionError(OrchestratorError):
    """Raised when code attempts a disallowed task or run state machine edge."""


class LeaseLostError(OrchestratorError):
    """Raised when a worker attempts to mutate a run whose lease expired or belongs to another owner."""


class WorktreeError(OrchestratorError):
    """Raised when git worktree creation, artifact inspection, or cleanup fails."""


class TaskStatus(StrEnum):
    PENDING = "pending"
    PLANNING_DONE = "planning_done"
    RUNNING = "running"
    VERIFYING = "verifying"
    DONE = "done"
    REJECTED = "rejected"
    NEEDS_HUMAN = "needs_human"


class RunStatus(StrEnum):
    CLAIMED = "claimed"
    EXECUTING = "executing"
    ARTIFACT_READY = "artifact_ready"
    ACCEPTED = "accepted"
    FAILED = "failed"
    ABANDONED = "abandoned"


# Strict, code-enforced directed state graphs (no LLM / natural-language driven state jumps).
TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.PLANNING_DONE, TaskStatus.REJECTED}),
    TaskStatus.PLANNING_DONE: frozenset({TaskStatus.RUNNING, TaskStatus.REJECTED}),
    TaskStatus.RUNNING: frozenset({TaskStatus.VERIFYING, TaskStatus.NEEDS_HUMAN, TaskStatus.REJECTED}),
    TaskStatus.VERIFYING: frozenset(
        {TaskStatus.DONE, TaskStatus.RUNNING, TaskStatus.NEEDS_HUMAN, TaskStatus.REJECTED}
    ),
    TaskStatus.NEEDS_HUMAN: frozenset({TaskStatus.PLANNING_DONE, TaskStatus.REJECTED}),
    TaskStatus.DONE: frozenset(),
    TaskStatus.REJECTED: frozenset(),
}

RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.CLAIMED: frozenset({RunStatus.EXECUTING, RunStatus.FAILED, RunStatus.ABANDONED}),
    RunStatus.EXECUTING: frozenset({RunStatus.ARTIFACT_READY, RunStatus.FAILED, RunStatus.ABANDONED}),
    RunStatus.ARTIFACT_READY: frozenset({RunStatus.ACCEPTED, RunStatus.FAILED, RunStatus.ABANDONED}),
    RunStatus.ACCEPTED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.ABANDONED: frozenset(),
}


def assert_task_transition(src: TaskStatus, dst: TaskStatus) -> None:
    if dst not in TASK_TRANSITIONS[src]:
        raise InvalidStateTransitionError(
            f"Illegal task state transition: {src.value} -> {dst.value}"
        )


def assert_run_transition(src: RunStatus, dst: RunStatus) -> None:
    if dst not in RUN_TRANSITIONS[src]:
        raise InvalidStateTransitionError(
            f"Illegal run state transition: {src.value} -> {dst.value}"
        )


def validate_safe_identifier(value: str, *, field_name: str = "id") -> str:
    clean = value.strip()
    if not _SAFE_ID_RE.fullmatch(clean):
        raise ValueError(
            f"Invalid {field_name} {value!r}: must start with alphanumeric and use only [A-Za-z0-9._-] (max 64 chars)."
        )
    return clean


class AcceptanceCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=80)
    command: str = Field(min_length=1, max_length=2000)
    timeout_seconds: int = Field(default=120, ge=5, le=1800)

    @field_validator("name", "command")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("must not be empty or whitespace")
        return clean


class AcceptanceCriteria(BaseModel):
    """Deterministic acceptance contract required before dispatching any background coding task."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checks: tuple[AcceptanceCheck, ...] = ()
    required_artifacts: tuple[str, ...] = ()
    require_fresh_diff: bool = True
    require_delivery_receipt: bool = True

    @field_validator("required_artifacts")
    @classmethod
    def _validate_required_artifacts(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for raw in values:
            norm = raw.strip().replace("\\", "/")
            if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or ".." in norm.split("/"):
                raise ValueError(f"Invalid relative artifact path: {raw!r}")
            cleaned.append(norm)
        return tuple(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def _validate_non_empty_contract(self) -> AcceptanceCriteria:
        if not self.checks and not self.required_artifacts:
            raise ValueError(
                "AcceptanceCriteria requires at least one deterministic check or required_artifact."
            )
        names = [c.name for c in self.checks]
        if len(names) != len(set(names)):
            raise ValueError("AcceptanceCriteria check names must be unique.")
        return self


class TaskSpec(BaseModel):
    """Validated task specification written by planner/主 Agent into orch_tasks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=160)
    goal: str = Field(min_length=1, max_length=4000)
    repo_path: str = Field(min_length=1, max_length=1000)
    base_ref: str = Field(default="HEAD", min_length=1, max_length=128)
    scope_paths: tuple[str, ...] = ()
    max_attempts: int = Field(default=3, ge=1, le=10)  # 1 initial run + up to 2 reworks by default
    constraints: tuple[str, ...] = ()

    @field_validator("title", "goal", "repo_path")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("must not be empty or whitespace")
        return clean

    @field_validator("base_ref")
    @classmethod
    def _validate_base_ref(cls, v: str) -> str:
        clean = v.strip()
        if not clean or clean.startswith("-") or not _SAFE_GIT_REF_RE.fullmatch(clean) or ".." in clean:
            raise ValueError(f"Invalid git base_ref: {v!r}")
        return clean

    @field_validator("scope_paths")
    @classmethod
    def _validate_scope_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for raw in values:
            norm = raw.strip().replace("\\", "/")
            if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or ".." in norm.split("/"):
                raise ValueError(f"scope_paths must be safe relative paths inside repo: {raw!r}")
            cleaned.append(norm)
        return tuple(dict.fromkeys(cleaned))


class ExecutionEvidence(BaseModel):
    """Deterministic execution-stage proof collected from the run's isolated git worktree."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    diff_stat: str
    changed_files: tuple[str, ...]
    fresh_files: tuple[str, ...]
    artifacts_hash: str
    exit_code: int

    @field_validator("artifacts_hash")
    @classmethod
    def _validate_sha256(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _SHA256_RE.fullmatch(clean):
            raise ValueError(f"artifacts_hash must be a 64-char hex SHA-256 digest, got {v!r}")
        return clean


class VerificationVerdict(BaseModel):
    """Structured verdict produced by the independent read-only verifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    artifacts_hash: str
    failed_checks: tuple[str, ...] = ()
    evidence: dict[str, str] = Field(default_factory=dict)
    summary: str = Field(min_length=1, max_length=2000)

    @field_validator("artifacts_hash")
    @classmethod
    def _validate_sha256(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _SHA256_RE.fullmatch(clean):
            raise ValueError(f"artifacts_hash must be a 64-char hex SHA-256 digest, got {v!r}")
        return clean

    @model_validator(mode="after")
    def _validate_verdict_consistency(self) -> VerificationVerdict:
        if self.passed and self.failed_checks:
            raise ValueError("VerificationVerdict cannot have passed=True with non-empty failed_checks.")
        if not self.passed and not self.failed_checks:
            raise ValueError("VerificationVerdict with passed=False must identify at least one failed check.")
        return self


class DeliveryReceipt(BaseModel):
    """Proof of real external delivery (patch, PR, branch, or webhook receipt) before task -> done."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["patch", "pr", "local_branch", "webhook"]
    ref: str = Field(min_length=1, max_length=500)
    artifacts_hash: str
    delivered_at: str = Field(min_length=1, max_length=64)

    @field_validator("ref", "delivered_at")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("must not be empty")
        return clean

    @field_validator("artifacts_hash")
    @classmethod
    def _validate_sha256(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _SHA256_RE.fullmatch(clean):
            raise ValueError(f"artifacts_hash must be a 64-char hex SHA-256 digest, got {v!r}")
        return clean


class ReworkFeedback(BaseModel):
    """Compact rework context carrying ONLY failed checks and evidence (never full prior chat logs)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt: int = Field(ge=1)
    failed_checks: tuple[str, ...]
    verifier_summary: str = Field(min_length=1, max_length=2000)
    evidence: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TaskRecord:
    id: str
    status: TaskStatus
    spec: TaskSpec
    acceptance: AcceptanceCriteria
    max_attempts: int
    attempt_count: int
    rework_feedback: ReworkFeedback | None
    verdict: VerificationVerdict | None
    receipt: DeliveryReceipt | None
    created_at: str
    updated_at: str
    resume_note: str = ""


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: str
    task_id: str
    attempt: int
    status: RunStatus
    worktree_path: str
    branch: str
    base_commit: str
    lease_owner: str
    lease_expires_at: str
    started_at: str
    finished_at: str
    artifacts_hash: str
    evidence: ExecutionEvidence | None
    error: str


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: str
    task_id: str
    run_id: str
    type: str
    payload: dict[str, Any]
    idempotency_key: str
    created_at: str
    consumed_at: str


SubagentEventKind = Literal[
    "started",
    "thinking_delta",
    "tool_start",
    "tool_end",
    "compacted",
    "verifying",
    "finished",
]


@dataclass(frozen=True, slots=True)
class SubagentEvent:
    """UI-only live observability event emitted by numbered background subagents (never injected into parent LLM context)."""

    subagent_index: int
    task_id: str
    run_id: str
    attempt: int
    title: str
    kind: SubagentEventKind
    text: str = ""
    status: str = ""


SubagentEventCallback = Callable[[SubagentEvent], Any]
