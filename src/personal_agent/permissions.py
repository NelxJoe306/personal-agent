from __future__ import annotations

import fnmatch
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

PermissionMode = Literal["default", "strict", "plan"]
PermissionDecision = Literal["allow", "ask", "deny"]
ApprovalOutcome = Literal["allow_once", "allow_session", "deny"]

PERMISSION_MODES: tuple[PermissionMode, ...] = ("default", "strict", "plan")

# Configurable deny defaults replacing brittle inline regexes in tools.py.
DEFAULT_DENY_RULES: tuple[str, ...] = (
    "Bash(rm -rf /:*)",
    "Bash(rm -rf /)",
    "Bash(rm -fr /:*)",
    "Bash(rm -fr /)",
    "Bash(rm -r -f /:*)",
    "Bash(sudo rm -rf /:*)",
    "Bash(find / -delete*)",
    "Bash(mkfs*)",
    "Bash(diskpart*)",
    "Bash(shutdown*)",
    "Bash(reboot*)",
)


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    tool_name: str
    tier: str
    summary: str
    args: dict[str, Any]
    session_key: str


ApprovalHandler = Callable[[ApprovalRequest], Awaitable[ApprovalOutcome]]
AuditCallback = Callable[[str, str, str, str], None]


@dataclass(frozen=True, slots=True)
class PermissionRules:
    allow: tuple[str, ...] = ()
    ask: tuple[str, ...] = ()
    deny: tuple[str, ...] = DEFAULT_DENY_RULES


def validate_permission_mode(mode: str) -> PermissionMode:
    clean = mode.strip().lower()
    if clean not in PERMISSION_MODES:
        allowed = ", ".join(PERMISSION_MODES)
        raise ValueError(f"无效的权限模式 '{mode}'（可选值: {allowed}）")
    return clean  # type: ignore[return-value]


def _load_rules_file(path: Path) -> tuple[list[str], list[str], list[str]]:
    if not path.is_file():
        return [], [], []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return [], [], []
    if not isinstance(raw, dict):
        return [], [], []
    # Support both top-level {allow, ask, deny} and nested {permissions: {allow, ask, deny}}
    section = raw.get("permissions") if isinstance(raw.get("permissions"), dict) else raw

    def _str_list(key: str) -> list[str]:
        val = section.get(key)
        if not isinstance(val, list):
            return []
        return [str(item).strip() for item in val if isinstance(item, str) and item.strip()]

    return _str_list("allow"), _str_list("ask"), _str_list("deny")


def load_permission_rules(
    global_path: Path, *, workspace: Path | None = None
) -> PermissionRules:
    """Load global ~/.personal-agent/permissions.json plus optional project .personal-agent/settings.local.json.

    Precedence is always deny > ask > allow, so project rules can never override a global deny.
    """
    g_allow, g_ask, g_deny = _load_rules_file(global_path)
    p_allow: list[str] = []
    p_ask: list[str] = []
    p_deny: list[str] = []
    if workspace is not None:
        local_path = workspace.resolve() / ".personal-agent" / "settings.local.json"
        p_allow, p_ask, p_deny = _load_rules_file(local_path)

    return PermissionRules(
        allow=tuple(dict.fromkeys([*g_allow, *p_allow])),
        ask=tuple(dict.fromkeys([*g_ask, *p_ask])),
        deny=tuple(dict.fromkeys([*DEFAULT_DENY_RULES, *g_deny, *p_deny])),
    )


def _canonical_tool_label(tool_name: str) -> str:
    return tool_name.strip().lower()


def _extract_subject(tool_name: str, args: dict[str, Any]) -> str:
    name = _canonical_tool_label(tool_name)
    if name == "bash":
        return str(args.get("command", "")).strip()
    if name in {"read", "write", "edit"}:
        return str(args.get("path", "")).strip()
    if name == "read_attached_file":
        return str(args.get("ref", "")).strip()
    return json.dumps(args, ensure_ascii=False, sort_keys=True)


def _match_rule(rule: str, tool_name: str, subject: str) -> bool:
    clean = rule.strip()
    if not clean:
        return False
    target_tool = _canonical_tool_label(tool_name)
    if "(" not in clean:
        return _canonical_tool_label(clean) == target_tool
    if not clean.endswith(")"):
        return False
    head, _, rest = clean.partition("(")
    if _canonical_tool_label(head) != target_tool:
        return False
    pattern = rest[:-1].strip()
    if not pattern:
        return True
    # Claude Code–style prefix syntax: "git status:*" matches "git status" and "git status -s"
    if pattern.endswith(":*"):
        prefix = pattern[:-2].strip()
        return subject == prefix or subject.startswith(prefix + " ") or subject.startswith(prefix + "/")
    return fnmatch.fnmatchcase(subject, pattern) or fnmatch.fnmatchcase(subject.lower(), pattern.lower())


def _session_allow_key(tool_name: str, subject: str) -> str:
    name = _canonical_tool_label(tool_name)
    if name == "bash":
        first = subject.split()[0] if subject.split() else ""
        return f"bash:{first}" if first else "bash:*"
    return f"{name}:*"


@dataclass(slots=True)
class PermissionGate:
    """Claude Code–style layered permission gate (deny > ask > allow) with interactive approval."""

    mode: PermissionMode = "default"
    rules: PermissionRules = field(default_factory=PermissionRules)
    approval_handler: ApprovalHandler | None = None
    audit_callback: AuditCallback | None = None
    headless_allow_shell: bool = False
    session_allows: set[str] = field(default_factory=set)

    def evaluate(self, tool_name: str, tier: str, args: dict[str, Any]) -> tuple[PermissionDecision, str]:
        subject = _extract_subject(tool_name, args)
        for rule in self.rules.deny:
            if _match_rule(rule, tool_name, subject):
                return "deny", f"denied by rule: {rule}"
        if self.mode == "plan" and tier in {"workspace-write", "shell-exec"}:
            return "deny", "denied in plan mode (read-only)"
        for rule in self.rules.ask:
            if _match_rule(rule, tool_name, subject):
                return "ask", f"ask rule: {rule}"
        if _session_allow_key(tool_name, subject) in self.session_allows:
            return "allow", "allowed for session"
        for rule in self.rules.allow:
            if _match_rule(rule, tool_name, subject):
                return "allow", f"allowed by rule: {rule}"

        if tier in {"read-only", "session-state", "memory-write"}:
            return "allow", f"default allow ({tier})"
        if tier == "workspace-write":
            if self.mode == "strict":
                return "ask", "strict mode requires approval for file edits"
            return "allow", "workspace-scoped write allowed"
        if tier == "shell-exec":
            return "ask", "shell execution requires approval"
        return "ask", f"approval required ({tier})"

    async def authorize(self, tool_name: str, tier: str, args: dict[str, Any]) -> None:
        subject = _extract_subject(tool_name, args)
        decision, reason = self.evaluate(tool_name, tier, args)
        if decision == "allow":
            self._audit(tool_name, subject, f"allow ({reason})")
            return
        if decision == "deny":
            self._audit(tool_name, subject, f"deny ({reason})")
            raise PermissionError(f"Permission denied for {tool_name}: {reason}")

        # decision == "ask"
        if self.approval_handler is None:
            if tier == "shell-exec" and self.headless_allow_shell:
                self._audit(tool_name, subject, "allow (--allow-shell headless)")
                return
            self._audit(tool_name, subject, "deny (no interactive approval handler)")
            raise PermissionError(
                f"Approval required for {tool_name} ({subject[:80]}), but no interactive approver is attached."
            )

        sess_key = _session_allow_key(tool_name, subject)
        req = ApprovalRequest(
            tool_name=tool_name,
            tier=tier,
            summary=subject[:140] or tool_name,
            args=dict(args),
            session_key=sess_key,
        )
        outcome = await self.approval_handler(req)
        if outcome == "allow_session":
            self.session_allows.add(sess_key)
            self._audit(tool_name, subject, f"allow_session ({sess_key})")
            return
        if outcome == "allow_once":
            self._audit(tool_name, subject, "allow_once")
            return
        self._audit(tool_name, subject, "deny (user rejected)")
        raise PermissionError(f"User rejected {tool_name}: {subject[:100]}")

    def _audit(self, tool_name: str, subject: str, decision: str) -> None:
        if self.audit_callback is not None:
            try:
                self.audit_callback(tool_name, subject[:240], decision, self.mode)
            except Exception:
                pass
