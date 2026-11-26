from __future__ import annotations

import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MIN_EXTRA_ATTEMPTS = 1
MAX_EXTRA_ATTEMPTS = 5


def validate_extra_attempts(value: Any) -> int:
    """Validate task_resume extra_attempts is an integer in [1, 5] (rejecting bool/out-of-range)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"extra_attempts must be an integer between {MIN_EXTRA_ATTEMPTS} and {MAX_EXTRA_ATTEMPTS}"
        )
    if value < MIN_EXTRA_ATTEMPTS or value > MAX_EXTRA_ATTEMPTS:
        raise ValueError(
            f"extra_attempts must be between {MIN_EXTRA_ATTEMPTS} and {MAX_EXTRA_ATTEMPTS} (got {value})"
        )
    return value


class DaemonError(Exception):
    """Base error for resident daemon / event router operations."""


class DaemonAlreadyRunningError(DaemonError):
    """Raised when another daemon process already holds the OS kernel lock."""

    def __init__(self, lock_path: Path, holder_pid: int | None = None) -> None:
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        pid_hint = f" (pid={holder_pid})" if holder_pid is not None else ""
        super().__init__(f"Daemon is already running{pid_hint}; lock held at {lock_path}")


class IllegalApprovalTransitionError(DaemonError):
    """Raised on an invalid pending_approvals state transition."""


class EventPriority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class EventStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    DEAD = "dead"


class RouteAction(StrEnum):
    ARCHIVE = "archive"
    DIGEST = "digest"
    NOTIFY = "notify"
    APPROVAL = "approval"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"


class NotificationLevel(StrEnum):
    INFO = "info"
    DIGEST = "digest"
    URGENT = "urgent"
    APPROVAL = "approval"


APPROVAL_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED}
    ),
    ApprovalStatus.APPROVED: frozenset({ApprovalStatus.EXECUTING, ApprovalStatus.FAILED}),
    ApprovalStatus.EXECUTING: frozenset({ApprovalStatus.EXECUTED, ApprovalStatus.FAILED}),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
    ApprovalStatus.EXECUTED: frozenset(),
    ApprovalStatus.FAILED: frozenset(),
}

NOTIFICATION_LEVEL_ORDER: dict[NotificationLevel, int] = {
    NotificationLevel.DIGEST: 0,
    NotificationLevel.INFO: 1,
    NotificationLevel.APPROVAL: 2,
    NotificationLevel.URGENT: 3,
}

_DND_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def assert_approval_transition(src: ApprovalStatus, dst: ApprovalStatus) -> None:
    if dst not in APPROVAL_TRANSITIONS[src]:
        raise IllegalApprovalTransitionError(
            f"Illegal approval state transition: {src.value} -> {dst.value}"
        )


def _validate_artifact_ids(values: tuple[str, ...]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in values:
        val = raw.strip()
        if not val:
            continue
        if "/" in val or "\\" in val or ".." in val or not _SAFE_ARTIFACT_ID_RE.fullmatch(val):
            raise ValueError(f"Invalid artifact_id {raw!r}: must be a LocalBlobStore ID, never a filesystem path.")
        if val not in cleaned:
            cleaned.append(val)
    return tuple(cleaned)


class InboundEventSpec(BaseModel):
    """Validated inbound event submitted by any EventIngestor (mail, cron, orchestrator, ego-browser, manual)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=128)
    dedupe_key: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=4000)
    priority: EventPriority = EventPriority.NORMAL
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_ids: tuple[str, ...] = ()
    requires_router_llm: bool = False
    approval_kind: str = Field(default="", max_length=64)
    approval_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source", "event_type", "dedupe_key", "title")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("must not be empty")
        return clean

    @field_validator("artifact_ids")
    @classmethod
    def _check_artifacts(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_artifact_ids(values)

    @model_validator(mode="after")
    def _check_approval_payload(self) -> InboundEventSpec:
        if self.approval_kind.strip() == "task_resume" and "extra_attempts" in self.approval_payload:
            validate_extra_attempts(self.approval_payload["extra_attempts"])
        return self


class EventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    source: str
    event_type: str
    dedupe_key: str
    priority: EventPriority
    title: str
    summary: str
    payload: dict[str, Any]
    artifact_ids: tuple[str, ...] = ()
    requires_router_llm: bool = False
    approval_kind: str = ""
    approval_payload: dict[str, Any] = Field(default_factory=dict)
    status: EventStatus
    attempt_count: int = 0
    max_attempts: int = 3
    lease_owner: str = ""
    lease_expires_at: str = ""
    next_retry_at: str = ""
    route_action: str = ""
    session_id: str = ""
    error: str = ""
    created_at: str
    updated_at: str
    processed_at: str = ""


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    kind: str
    source_event_id: str = ""
    session_id: str = ""
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_ids: tuple[str, ...] = ()
    status: ApprovalStatus
    decision_note: str = ""
    decided_at: str = ""
    executed_at: str = ""
    execution_result: str = ""
    expires_at: str = ""
    created_at: str
    updated_at: str


class NotificationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    event_id: str = ""
    approval_id: str = ""
    session_id: str = ""
    level: NotificationLevel
    title: str
    body: str
    artifact_ids: tuple[str, ...] = ()
    channels: tuple[dict[str, Any], ...] = ()
    read_at: str = ""
    created_at: str


class CronJobRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    cron_expr: str
    timezone: str = "local"
    event_type: str
    title: str
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: EventPriority = EventPriority.NORMAL
    enabled: bool = True
    last_run_at: str = ""
    next_run_at: str = ""
    updated_at: str


class RouterRule(BaseModel):
    """Deterministic pre-filter / routing rule evaluated before any LLM call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str = ""
    event_type: str = ""
    match_text: str = ""  # Case-insensitive regex matched against title + summary
    action: RouteAction
    priority_override: EventPriority | None = None

    @field_validator("match_text")
    @classmethod
    def _validate_regex(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"Invalid regex in RouterRule.match_text {v!r}: {exc}") from exc
        return v


WebhookKind = Literal["generic", "feishu", "wecom", "bark", "ntfy", "telegram"]


class WebhookTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    kind: WebhookKind = "generic"
    url: str = Field(min_length=1, max_length=2000)
    min_level: NotificationLevel = NotificationLevel.INFO
    telegram_chat_id: str = ""
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)


class DaemonConfig(BaseModel):
    """Configuration for `personal-agent daemon` (loaded from ~/.personal-agent/daemon.json)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    poll_interval_seconds: float = Field(default=1.0, ge=0.05, le=60.0)
    lease_seconds: int = Field(default=120, ge=15, le=1800)
    dnd_window: str = ""  # Optional local HH:MM-HH:MM window, e.g. "23:00-08:00"
    rate_limit_seconds: int = Field(default=300, ge=0, le=86400)
    desktop_toast: bool = False
    rules: tuple[RouterRule, ...] = ()
    webhooks: tuple[WebhookTargetConfig, ...] = ()
    router_session_title: str = "[Router] 长期管家"

    @field_validator("dnd_window")
    @classmethod
    def _validate_dnd(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            return ""
        if not _DND_RE.fullmatch(clean):
            raise ValueError(f"Invalid dnd_window {v!r}; expected HH:MM-HH:MM (24h), e.g. '23:00-08:00'.")
        return clean


def load_daemon_config(path: Path) -> DaemonConfig:
    """Load ~/.personal-agent/daemon.json if present; otherwise return zero-dependency defaults."""
    if not path.exists():
        return DaemonConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    return DaemonConfig.model_validate(raw)
