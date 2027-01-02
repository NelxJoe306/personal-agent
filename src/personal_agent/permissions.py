from __future__ import annotations

import asyncio
import fnmatch
import json
import posixpath
import re
import shlex
import sys
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

PermissionMode = Literal["default", "strict", "plan", "turbo"]
PermissionDecision = Literal["allow", "ask", "deny"]
ApprovalOutcome = Literal["allow_once", "allow_session", "deny"]

PERMISSION_MODES: tuple[PermissionMode, ...] = ("default", "strict", "plan", "turbo")

# Configurable deny defaults (evaluated per sub-command segment for bash).
DEFAULT_DENY_RULES: tuple[str, ...] = (
    "Bash(rm -rf /:*)",
    "Bash(rm -rf /)",
    "Bash(rm -fr /:*)",
    "Bash(rm -fr /)",
    "Bash(rm -r -f /:*)",
    "Bash(find / -delete*)",
    "Bash(mkfs*)",
    "Bash(diskpart*)",
    "Bash(shutdown*)",
    "Bash(reboot*)",
)

_COMPOUND_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||[;|\n])\s*")
_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||[;|\n`]|[$]\()")
_REDIR_OP_RE = re.compile(r"[<>]")

_SAFE_READONLY_SHELL_RE: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:pwd|whoami|date|uname(?:\s+-[a-z]+)?)$", re.IGNORECASE),
    re.compile(r"^(?:ls|dir)(?:\s+-[A-Za-z0-9]+)*(?:\s+[A-Za-z0-9_.\-/\\]+)?$", re.IGNORECASE),
    re.compile(r"^(?:which|where)\s+[A-Za-z0-9_.\-]+$", re.IGNORECASE),
    re.compile(r"^git\s+status(?:\s+(?:--short|--porcelain(?:=v[12])?|-sb|-s|-b))*$", re.IGNORECASE),
    re.compile(r"^git\s+log\s+--oneline(?:\s+(?:-n\s+)?-?[1-9][0-9]*)?$", re.IGNORECASE),
    re.compile(r"^git\s+diff\s+(?:--stat|--name-only|--name-status)(?:\s+(?:--cached|--staged))?$", re.IGNORECASE),
    re.compile(r"^git\s+rev-parse(?:\s+(?:--short|--show-toplevel|--is-inside-work-tree|HEAD|[0-9a-f]{7,64}))*$", re.IGNORECASE),
    re.compile(r"^git\s+branch(?:\s+(?:--show-current|-a|--all|-r|--remotes|--list))*$", re.IGNORECASE),
    re.compile(r"^(?:python|python3|uv|node|npm|git)\s+--version$", re.IGNORECASE),
    re.compile(r"^coros-mcp\s+(?:login-status|list-tools)(?:\s+--issuer\s+https://[A-Za-z0-9.\-]+)?$", re.IGNORECASE),
)

_CONTROL_PLANE_WRITE_PREFIXES: tuple[str, ...] = (
    "skills/",
    "prompts/",
    "mcp/",
    ".personal-agent/",
    ".git/hooks/",
    ".github/workflows/",
)
_CONTROL_PLANE_WRITE_EXACT: frozenset[str] = frozenset({
    "mcp.json",
    ".mcp.json",
    ".git/config",
})


_SENSITIVE_FILENAMES_EXACT: frozenset[str] = frozenset({
    ".env",
    ".envrc",
    ".git-credentials",
    "credentials.json",
    "mail_secrets.json",
    "mcp_secrets.json",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
})
_SENSITIVE_ENV_ALLOWLIST: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
})
_SENSITIVE_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx", ".jks")
_SENSITIVE_PATH_SEGMENTS: frozenset[str] = frozenset({
    ".ssh",
    ".aws",
    ".gnupg",
})


def is_sensitive_workspace_path(raw_path: str) -> bool:
    """L3 hard-deny classifier for secret/credential files inside or outside a workspace."""
    norm = posixpath.normpath(raw_path.strip().replace("\\", "/")).lower()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm or norm == ".":
        return False
    parts = [p for p in norm.split("/") if p]
    name = parts[-1].split(":", 1)[0].rstrip(" .")
    sensitive_dirs = _SENSITIVE_PATH_SEGMENTS.intersection(parts)
    if sensitive_dirs and not (sensitive_dirs == {".ssh"} and name.endswith(".pub")):
        return True
    if len(parts) >= 2 and parts[-2] == ".kube" and name == "config":
        return True
    if name in _SENSITIVE_ENV_ALLOWLIST:
        return False
    if name in _SENSITIVE_FILENAMES_EXACT:
        return True
    if name.startswith(".env."):
        return True
    if name.startswith(("id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.")):
        return not name.endswith(".pub")
    return name.endswith(_SENSITIVE_SUFFIXES)


def _is_protected_control_plane_path(raw_path: str) -> bool:
    norm = posixpath.normpath(raw_path.strip().replace("\\", "/")).lower()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm or norm == ".":
        return False
    if norm in _CONTROL_PLANE_WRITE_EXACT or norm.endswith("/skill.md") or norm == "skill.md":
        return True
    return any(norm.startswith(prefix) for prefix in _CONTROL_PLANE_WRITE_PREFIXES)


def _has_unsafe_path_token(tokens: list[str]) -> bool:
    for tok in tokens:
        t = tok.strip("\"'")
        lower = t.lower().replace("\\", "/")
        if ".." in lower or lower.startswith(("/", "~")) or re.match(r"^[a-z]:", lower):
            return True
        if any(sens in lower for sens in (".ssh", ".aws", ".gnupg", ".personal-agent")):
            return True
    return False


def _is_safe_readonly_shell(command: str) -> bool:
    """Claude Code–style basic read-only shell allowlist (single command, no pipes/redirection/subshells/escapes)."""
    cmd = " ".join(command.strip().split())
    if not cmd or _COMPOUND_OP_RE.search(cmd) or _REDIR_OP_RE.search(cmd):
        return False
    tokens = cmd.split()
    head = tokens[0].lower()
    if head in {"ls", "dir"} and _has_unsafe_path_token(tokens[1:]):
        return False
    if head == "git":
        lower_tokens = [t.lower() for t in tokens[1:]]
        blocked_flags = ("-c", "--no-index", "--output", "-o", "--exec", "-d", "-D", "--delete", "--ext-diff")
        if any(
            t in blocked_flags or t.startswith("--no-index") or t.startswith("--output=")
            for t in lower_tokens
        ):
            return False
        if _has_unsafe_path_token([t for t in tokens[2:] if not t.startswith("-")]):
            return False
    return any(p.fullmatch(cmd) for p in _SAFE_READONLY_SHELL_RE)

_HARD_DENY_SEGMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^rm\s+(?:-[a-z]*(?:r[a-z]*f|f[a-z]*r)[a-z]*|(?:-r\s+-f|-f\s+-r)|(?:--recursive\s+--force|--force\s+--recursive))"
        r"(?:\s+--)?\s+(?:/(?:\*|\.|(?:\s|$))|~(?:/|\s|$))",
        re.IGNORECASE,
    ),
    re.compile(r"^find\s+/(?:\s|$)[^\n]*-delete\b", re.IGNORECASE),
    re.compile(r"^(?:del|erase|rd|rmdir)\s+(?:/[a-z]+\s+)+(?:[a-z]:\\|/(?:\*|\s|$))", re.IGNORECASE),
    re.compile(r"^remove-item\b[^\n]*-recurse[^\n]*-force[^\n]*(?:[a-z]:\\|/)", re.IGNORECASE),
    re.compile(r"^(?:mkfs(?:\.[a-z0-9]+)?|format\s+[a-z]:|diskpart|shutdown\b|reboot\b)", re.IGNORECASE),
    re.compile(r"^dd\b[^\n]*\bof=/dev/", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:"),
)

_SECRET_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|xai|xoxb|xoxp|ghp|gho|ghu|ghs|ghr|ntn|AIza|AKIA)[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|passphrase|pat)\s*[=:]\s*)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/\s]+:)[^@\s]+(@)"), r"\1[REDACTED]\2"),
)


_SECRET_FIELD_RE = re.compile(
    r"(?:^|_)(?:api_?key|auth(?:orization)?|token|secret|password|passwd|passphrase|pat)(?:_|$)"
)


def _redact_structured_fields(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
            normalized = re.sub(r"[^a-z0-9]+", "_", normalized.lower())
            if _SECRET_FIELD_RE.search(normalized):
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = _redact_structured_fields(item)
        return sanitized
    if isinstance(value, list):
        return [_redact_structured_fields(item) for item in value]
    return value


redact_structured_fields = _redact_structured_fields


def redact_audit_text(text: str) -> str:
    cleaned = text
    if text.lstrip().startswith(("{", "[")):
        try:
            cleaned = json.dumps(_redact_structured_fields(json.loads(text)), ensure_ascii=False)
        except json.JSONDecodeError:
            pass
        except RecursionError:
            return "[REDACTED]"
    for pattern, repl in _SECRET_REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned[:240]


def _split_shell_segments(command: str) -> list[str]:
    segments: list[str] = []
    for raw in _COMPOUND_SPLIT_RE.split(command):
        seg = raw.strip()
        if not seg:
            continue
        while seg.lower().startswith("sudo "):
            seg = seg[5:].strip()
        if seg:
            segments.append(seg)
    return segments


_HARD_DENY_GIT_FORCE_PUSH_RE = re.compile(
    r"^git\s+push\b[^\n]*(?:\s-f(?:\s|$)|\s--force(?:-with-lease)?(?:\s|=|$))",
    re.IGNORECASE,
)
_HARD_DENY_SENSITIVE_SHELL_RE = re.compile(r"(?:login\s+data|cookies\.sqlite)", re.IGNORECASE)
_SHELL_CONTENT_FLAGS = {
    "bash": {"-c"}, "sh": {"-c"}, "dash": {"-c"}, "zsh": {"-c"}, "ksh": {"-c"}, "fish": {"-c"},
    "cmd": {"/c", "/k"}, "powershell": {"-c", "-command"}, "pwsh": {"-c", "-command"},
}
_INLINE_INTERPRETER_FLAGS = {
    "python": {"-c"},
    "python3": {"-c"},
    "py": {"-c"},
    "node": {"-e", "--eval", "-p", "--print"},
    "perl": {"-e", "-E"},
    "ruby": {"-e"},
    "php": {"-r"},
}
_QUOTED_LITERAL_RE = re.compile(r"""(?:'([^'\n]{1,240})'|"([^"\n]{1,240})")""")
_DRIVE_ROOT_RE = re.compile(r"^[a-z]:[\\/]*(?:\*|\.)?$", re.IGNORECASE)
_GIT_GLOBAL_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
_SHELL_SEPARATORS = frozenset(";&|\n()")


def _extract_embedded_subshells(command: str) -> list[str]:
    """Extract inner commands from $(...) and `...` expressions, including inside double quotes."""
    extracted: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    while i < n:
        ch = command[i]
        if ch == "'" and not in_single:
            in_single = True
            i += 1
            continue
        if ch == "'" and in_single:
            in_single = False
            i += 1
            continue
        if in_single:
            i += 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            depth = 1
            start = i + 2
            j = start
            while j < n and depth > 0:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                j += 1
            inner = command[start : j - 1 if depth == 0 else j].strip()
            if inner:
                extracted.append(inner)
            i = j
            continue
        if ch == "`":
            end = command.find("`", i + 1)
            if end == -1:
                inner = command[i + 1 :].strip()
                if inner:
                    extracted.append(inner)
                break
            inner = command[i + 1 : end].strip()
            if inner:
                extracted.append(inner)
            i = end + 1
            continue
        i += 1
    return extracted


def _command_name(token: str) -> str:
    return token.lstrip("(").rstrip(")").replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


_POSIX_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh", "fish"})


def _is_shell_content_flag(cmd_name: str, arg: str) -> bool:
    lower = arg.lower()
    if lower in _SHELL_CONTENT_FLAGS.get(cmd_name, ()):
        return True
    if cmd_name in _POSIX_SHELLS and lower.startswith("-") and not lower.startswith("--") and "c" in lower[1:]:
        return True
    return False


def _shell_commands(command: str, depth: int = 0) -> Iterator[list[str]]:
    """Recognize direct commands and literal command arguments of common shell wrappers (fail-closed on bad quotes)."""
    if depth < 6:
        for embedded in _extract_embedded_subshells(command):
            yield from _shell_commands(embedded, depth + 1)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        tokens = list(lexer)
    except ValueError:
        # Fail-closed: unbalanced quotes must NEVER bypass hard-deny checks (e.g. Windows cmd treats ' literally)
        for raw_seg in _COMPOUND_SPLIT_RE.split(command):
            fallback = [t.strip("\"'()`") for t in raw_seg.strip().split() if t.strip("\"'()`")]
            if fallback:
                yield fallback
        return
    group: list[str] = []
    for token in [*tokens, ";"]:
        if token and all(char in _SHELL_SEPARATORS for char in token):
            if group:
                yield group
                if depth < 6:
                    cmd_name = _command_name(group[0])
                    if cmd_name == "env":
                        idx = 1
                        while idx < len(group):
                            a = group[idx]
                            if a in {"-u", "--unset"}:
                                idx += 2
                                continue
                            if a.startswith("-") or ("=" in a and not a.startswith("=")):
                                idx += 1
                                continue
                            yield from _shell_commands(" ".join(group[idx:]), depth + 1)
                            break
                    else:
                        for index, arg in enumerate(group[1:-1], start=1):
                            if _is_shell_content_flag(cmd_name, arg):
                                yield from _shell_commands(" ".join(group[index + 1:]), depth + 1)
                                break
                group = []
        else:
            group.append(token)


def _git_arguments(tokens: list[str]) -> list[str]:
    if _command_name(tokens[0]) != "git":
        return []
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_GLOBAL_OPTIONS_WITH_VALUE else 1
    return tokens[index:]


def _has_sensitive_shell_path(token: str) -> bool:
    cleaned_tok = token.strip("()`\"'")
    candidates: list[str] = [token]
    if cleaned_tok and cleaned_tok != token:
        candidates.append(cleaned_tok)
    for base_tok in list(candidates):
        if "=" in base_tok:
            rhs = base_tok.partition("=")[2]
            if rhs:
                candidates.append(rhs)
        if "<" in base_tok:
            redir = base_tok.split("<", 1)[1]
            if redir:
                candidates.append(redir)
        if ">" in base_tok:
            out_redir = base_tok.rsplit(">", 1)[1]
            if out_redir:
                candidates.append(out_redir)
        if base_tok.startswith("-") and "@" in base_tok:
            at_rhs = base_tok.split("@", 1)[1]
            if at_rhs:
                candidates.append(at_rhs)
    for raw in candidates:
        stripped = raw.lstrip("@<>").strip("()`\"'")
        for value in (raw, stripped):
            if not value:
                continue
            if ".personal-agent" in value.replace("\\", "/").lower().split("/"):
                return True
            if is_sensitive_workspace_path(value):
                return True
            # Git accepts tree objects (HEAD:path) and pathspec prefixes (:literal:path).
            if ":" in value and is_sensitive_workspace_path(value.rsplit(":", 1)[-1]):
                return True
    return False


_JS_LITERAL_RE = re.compile(r"""(?:'([^'\n]{1,240})'|"([^"\n]{1,240})"|`([^`\n]{1,240})`)""")


def _browser_script_references_sensitive_path(script: str) -> bool:
    if _HARD_DENY_SENSITIVE_SHELL_RE.search(script):
        return True
    normalized = re.sub(r"[/\\]+", "/", script).lower()
    if ".personal-agent" in normalized:
        return True
    for m in _JS_LITERAL_RE.finditer(script):
        lit = next((g for g in m.groups() if g), "")
        if lit and _has_sensitive_shell_path(re.sub(r"[/\\]+", "/", lit)):
            return True
    return False


def _inline_code_references_sensitive_path(code: str) -> bool:
    if _HARD_DENY_SENSITIVE_SHELL_RE.search(code):
        return True
    if ".personal-agent" in code.replace("\\", "/").lower():
        return True
    for m in _QUOTED_LITERAL_RE.finditer(code):
        lit = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        if lit and _has_sensitive_shell_path(lit):
            return True
    return False


def _is_root_or_home_target(raw: str) -> bool:
    val = raw.strip().strip("\"'")
    if not val:
        return False
    norm = val.replace("\\", "/")
    if norm in {"/", "/*", "/.", "~", "~/", "~/*"}:
        return True
    if _DRIVE_ROOT_RE.match(val):
        return True
    return False


def _is_destructive_command_tokens(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    cmd_head = _command_name(tokens[0])
    args = tokens[1:]
    lower_args = [a.lower() for a in args]

    if cmd_head == "rm":
        has_recursive = False
        has_force = False
        targets: list[str] = []
        after_ddash = False
        for arg in args:
            if not after_ddash and arg == "--":
                after_ddash = True
                continue
            if not after_ddash and arg.startswith("--"):
                low = arg.lower()
                if low == "--recursive":
                    has_recursive = True
                elif low == "--force":
                    has_force = True
            elif not after_ddash and arg.startswith("-") and len(arg) > 1:
                flags = arg[1:].lower()
                if "r" in flags:
                    has_recursive = True
                if "f" in flags:
                    has_force = True
            else:
                targets.append(arg)
        if has_recursive and has_force and any(_is_root_or_home_target(t) for t in targets):
            return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head in {"remove-item", "ri"}:
        has_recurse = any(a in {"-recurse", "-r"} or a.startswith("-rec") for a in lower_args)
        has_force = any(a in {"-force", "-fo"} or a.startswith("-for") for a in lower_args)
        targets = [a for a in args if not a.startswith("-")]
        if has_recurse and has_force and any(_is_root_or_home_target(t) for t in targets):
            return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head in {"del", "erase", "rd", "rmdir"}:
        has_switch = any(a.startswith("/") and len(a) >= 2 and a[1].isalpha() for a in lower_args)
        targets = [a for a in args if not (a.startswith("/") and len(a) == 2 and a[1].isalpha())]
        if has_switch and any(_is_root_or_home_target(t) for t in targets):
            return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head == "find":
        if "-delete" in lower_args and any(a in {"/", "/*"} for a in args):
            return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head.startswith("mkfs") or cmd_head in {"diskpart", "shutdown", "reboot"}:
        return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head == "format" and any(re.match(r"^[a-z]:$", a) for a in lower_args):
        return f"destructive command segment: {' '.join(tokens)[:60]}"

    if cmd_head == "dd" and any(a.startswith("of=/dev/") for a in lower_args):
        return f"destructive command segment: {' '.join(tokens)[:60]}"

    return None


def _requires_git_content_approval(command: str) -> bool:
    return not _is_safe_readonly_shell(command) and any(
        args and args[0].lower() in {"show", "diff", "log", "cat-file", "grep"}
        for args in map(_git_arguments, _shell_commands(command))
    )


_PRIVILEGE_ESCALATION_COMMANDS = frozenset({
    "sudo",
    "doas",
    "runas",
    "su",
    "pkexec",
    "gsudo",
    "visudo",
    "passwd",
    "bcdedit",
})
_HARD_DENY_POWERSHELL_RUNAS_RE = re.compile(
    r"\b(?:start-process|saps|start)\b[^\n]*-verb[:\s]+['\"]?runas['\"]?",
    re.IGNORECASE,
)


def _is_win_privilege_subcommand(cmd_head: str, args: list[str]) -> bool:
    lower_args = [a.lower() for a in args]
    if not lower_args:
        return False
    sub = lower_args[0]
    if cmd_head in {"net", "net1"}:
        if sub == "user":
            return True
        if sub == "localgroup" and len(lower_args) >= 2 and lower_args[1] == "administrators":
            return True
    if cmd_head == "reg" and sub in {"add", "delete", "import", "restore", "save"}:
        return any(
            arg in {"hklm", "hkey_local_machine"}
            or arg.startswith(("hklm\\", "hkey_local_machine\\", "hklm/", "hkey_local_machine/"))
            for arg in lower_args[1:]
        )
    if cmd_head == "sc" and sub in {"create", "config", "delete", "sdset"}:
        return True
    return False


def _is_hard_denied_shell(command: str) -> str | None:
    if _HARD_DENY_SEGMENT_PATTERNS[-1].search(command):
        return "fork bomb pattern"
    if _HARD_DENY_POWERSHELL_RUNAS_RE.search(command):
        return "privilege escalation denied (RunAs)"
    if _HARD_DENY_SENSITIVE_SHELL_RE.search(command):
        return "hard-denied sensitive credential or agent state path"
    sys_prefix = str(Path(sys.prefix).resolve()).replace("\\", "/").lower()
    if sys_prefix and len(sys_prefix) > 6 and sys_prefix in command.replace("\\", "/").lower():
        return "hard-denied agent runtime environment path (sys.prefix)"
    for tokens in _shell_commands(command):
        cmd_head = _command_name(tokens[0])
        if cmd_head in _PRIVILEGE_ESCALATION_COMMANDS:
            return "privilege escalation denied"
        if cmd_head in {"powershell", "pwsh"} and any(
            re.fullmatch(
                r"[-/]e(?:c|n(?:c(?:o(?:d(?:e(?:d(?:c(?:o(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?)?)?)?)?)?)?)?)?",
                a.lower(),
            )
            for a in tokens[1:]
        ):
            return "obfuscated PowerShell -EncodedCommand denied"
        destructive = _is_destructive_command_tokens(tokens)
        if destructive is not None:
            return destructive
        if cmd_head == "chmod" and any(
            re.search(r"(?:^|[ugoa])\+[^,\s]*s", arg) or re.fullmatch(r"[2467][0-7]{3}", arg)
            for arg in tokens[1:]
        ):
            return "privilege escalation denied (setuid/setgid chmod)"
        if _is_win_privilege_subcommand(cmd_head, tokens[1:]):
            return "privilege escalation denied"
        inline_flags = _INLINE_INTERPRETER_FLAGS.get(cmd_head)
        if inline_flags:
            for idx, arg in enumerate(tokens[1:-1], start=1):
                if arg in inline_flags or arg.lower() in inline_flags:
                    if _inline_code_references_sensitive_path(" ".join(tokens[idx + 1 :])):
                        return "hard-denied sensitive credential or agent state path (inline interpreter)"
                    break
        if (
            (("<" in tokens[0] or ">" in tokens[0]) and _has_sensitive_shell_path(tokens[0]))
            or any(_has_sensitive_shell_path(arg) for arg in tokens[1:])
        ):
            return "hard-denied sensitive credential or agent state path"
        args = _git_arguments(tokens)
        if args and args[0].lower() == "push":
            has_short_force = any(
                a.startswith("-") and not a.startswith("--") and "f" in a[1:]
                for a in args[1:]
            )
            if (
                has_short_force
                or any(arg.startswith("+") for arg in args[1:])
                or _HARD_DENY_GIT_FORCE_PUSH_RE.search("git " + " ".join(args))
            ):
                return "force push denied"
    for seg in _split_shell_segments(command):
        for pat in _HARD_DENY_SEGMENT_PATTERNS:
            if pat.search(seg):
                return f"destructive command segment: {seg[:60]}"
    return None


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    tool_name: str
    tier: str
    summary: str
    args: dict[str, Any]
    session_key: str  # Empty string means '[A] allow for session' is disabled for this call
    detail_title: str = ""
    detail_body: str = ""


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

    Security invariant: project-level settings can ONLY add `ask` and `deny` restrictions;
    they can NEVER grant `allow` rules (prevents untrusted repos from auto-allowing Bash).
    """
    g_allow, g_ask, g_deny = _load_rules_file(global_path)
    p_ask: list[str] = []
    p_deny: list[str] = []
    if workspace is not None:
        local_path = workspace.resolve() / ".personal-agent" / "settings.local.json"
        _ignored_project_allow, p_ask, p_deny = _load_rules_file(local_path)

    return PermissionRules(
        allow=tuple(dict.fromkeys(g_allow)),
        ask=tuple(dict.fromkeys([*g_ask, *p_ask])),
        deny=tuple(dict.fromkeys([*DEFAULT_DENY_RULES, *g_deny, *p_deny])),
    )


def _canonical_tool_label(tool_name: str) -> str:
    clean = tool_name.strip().lower()
    if clean in {"webfetch", "web_fetch"}:
        return "web_fetch"
    return clean


def _extract_url_host(raw_url: str) -> str:
    from urllib.parse import urlsplit

    try:
        host = urlsplit(raw_url.strip()).hostname or ""
    except ValueError:
        return ""
    return host.strip().lower().rstrip(".")


def _extract_subject(tool_name: str, args: dict[str, Any]) -> str:
    name = _canonical_tool_label(tool_name)
    if name == "bash":
        return str(args.get("command", "")).strip()
    if name in {"read", "write", "edit", "glob", "grep"}:
        return str(args.get("path", "")).strip()
    if name == "read_attached_file":
        return str(args.get("ref", "")).strip()
    if name == "web_fetch":
        return str(args.get("url", "")).strip()
    if name == "dispatch_coding_task":
        title = str(args.get("title", "")).strip()
        checks = args.get("checks")
        if isinstance(checks, list) and checks:
            chk_str = "; ".join(str(c) for c in checks[:4])
            return f"{title} | checks: {chk_str}"
        return title
    if name == "run_subagents":
        titles = args.get("titles")
        if isinstance(titles, list) and titles:
            preview = ", ".join(str(t) for t in titles[:4])
            return f"{len(titles)} subagents: {preview}"
        return f"{args.get('count', 1)} subagents"
    if name in {"get_task_status", "resume_task"}:
        return str(args.get("task_id", "")).strip()
    if name in {"send_email", "reply_email"}:
        to_str = str(args.get("to", "")).strip()
        cc_str = str(args.get("cc", "")).strip()
        subj_str = str(args.get("subject", "")).strip()
        att_cnt = int(args.get("attachment_count", 0) or 0)
        parts = [f"To: {to_str}"] if to_str else []
        if cc_str:
            parts.append(f"Cc: {cc_str}")
        if subj_str:
            parts.append(f"Subject: {subj_str}")
        if att_cnt:
            parts.append(f"Attachments: {att_cnt}")
        return " | ".join(parts)
    if name == "manage_mail_account":
        act = str(args.get("action", "")).strip()
        aid = str(args.get("account_id", "")).strip()
        email_addr = str(args.get("email_address", "")).strip()
        return f"{act} {aid or email_addr}".strip()
    if name == "manage_browser":
        act = str(args.get("action", "")).strip()
        adapter = str(args.get("adapter", "")).strip()
        target_path = str(args.get("path", "")).strip()
        return " ".join(part for part in (act, adapter, target_path) if part).strip()
    if name == "browser_run":
        return str(args.get("script", "")).strip()
    if name == "manage_herdr":
        act = str(args.get("action", "")).strip()
        target_path = str(args.get("path", "")).strip()
        return " ".join(part for part in (act, target_path) if part).strip()
    if name == "herdr_run":
        return str(args.get("command", "")).strip()
    if name == "herdr_send":
        target = str(args.get("target", "")).strip()
        text = str(args.get("text", "")).strip()
        return f"{target}: {text}" if target else text
    if name == "herdr_kill":
        return str(args.get("target", "")).strip()
    return json.dumps(args, ensure_ascii=False, sort_keys=True)


def _match_single(pattern: str, subject: str) -> bool:
    if not pattern:
        return True
    if pattern.lower().startswith("domain:"):
        domain_pat = pattern[7:].strip().lower().rstrip(".")
        host = _extract_url_host(subject)
        if not host or not domain_pat:
            return False
        return fnmatch.fnmatchcase(host, domain_pat)
    if pattern.endswith(":*"):
        prefix = pattern[:-2].strip()
        return subject == prefix or subject.startswith(prefix + " ") or subject.startswith(prefix + "/")
    return fnmatch.fnmatchcase(subject, pattern) or fnmatch.fnmatchcase(subject.lower(), pattern.lower())


def _match_rule(rule: str, tool_name: str, subject: str, *, per_segment: bool = False) -> bool:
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
    if _match_single(pattern, subject):
        return True
    if per_segment and target_tool == "bash":
        if any(_match_single(pattern, seg) for seg in _split_shell_segments(subject)):
            return True
        return any(_match_single(pattern, " ".join(tokens)) for tokens in _shell_commands(subject))
    return False


def _session_allow_key(tool_name: str, subject: str) -> str:
    name = _canonical_tool_label(tool_name)
    if name == "bash":
        # Never allow session-wide caching of compound/piped shell commands, and match exact normalized command
        if _COMPOUND_OP_RE.search(subject):
            return ""
        normalized = " ".join(subject.split())
        return f"bash:{normalized}" if normalized else ""
    if name == "web_fetch":
        host = _extract_url_host(subject)
        return f"web_fetch:domain:{host}" if host else ""
    if name in {
        "dispatch_coding_task",
        "resume_task",
        "send_email",
        "reply_email",
        "manage_mail_account",
        "manage_browser",
        "browser_run",
        "manage_herdr",
        "herdr_run",
        "herdr_send",
        "herdr_kill",
    }:
        # Never bulk-allow background worker dispatches, outbound emails, mailbox or browser config mutations across a session.
        return ""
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
    _approval_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def evaluate(self, tool_name: str, tier: str, args: dict[str, Any]) -> tuple[PermissionDecision, str]:
        subject = _extract_subject(tool_name, args)
        canonical_tool = _canonical_tool_label(tool_name)
        if canonical_tool == "bash":
            hard_reason = _is_hard_denied_shell(subject)
            if hard_reason is not None:
                return "deny", hard_reason
        if canonical_tool in {"herdr_run", "herdr_send"}:
            shell_candidate = (
                str(args.get("command", "")).strip()
                if canonical_tool == "herdr_run"
                else str(args.get("text", "")).strip()
            )
            hard_reason = _is_hard_denied_shell(shell_candidate)
            if hard_reason is not None:
                return "deny", f"{hard_reason} (herdr)"
        if canonical_tool == "browser_run":
            if _browser_script_references_sensitive_path(subject):
                return "deny", "hard-denied sensitive credential or agent state path (browser script)"
            sys_prefix = str(Path(sys.prefix).resolve()).replace("\\", "/").lower()
            if sys_prefix and len(sys_prefix) > 6 and sys_prefix in re.sub(r"[/\\]+", "/", subject).lower():
                return "deny", "hard-denied agent runtime environment path (sys.prefix)"
        if canonical_tool in {"read", "write", "edit", "glob", "grep"} and is_sensitive_workspace_path(subject):
            return "deny", f"hard-denied sensitive secret path: {subject}"
        for rule in self.rules.deny:
            if _match_rule(rule, tool_name, subject, per_segment=True):
                return "deny", f"denied by rule: {rule}"
        if self.mode == "plan" and tier in {
            "workspace-write",
            "shell-exec",
            "memory-write",
            "mcp",
            "orchestrator-write",
            "mail-send",
            "mail-config",
            "browser-config",
            "herdr-config",
        }:
            return "deny", "denied in plan mode (read-only)"
        # Mandatory per-action interactive confirmation for outbound email, mailbox & browser mutations,
        # and protected control-plane writes (.git/hooks, .github/workflows, mcp.json, skills/*/SKILL.md):
        # evaluated BEFORE turbo mode, session_allows, and rules.allow so nothing can bypass [Y]/[N].
        if tier in {"mail-send", "mail-config", "browser-config", "herdr-config"}:
            return "ask", f"explicit confirmation required ({tier})"
        if tier == "workspace-write" and _is_protected_control_plane_path(subject):
            return "ask", f"ask rule: protected control-plane path ({subject})"
        for rule in self.rules.ask:
            if _match_rule(rule, tool_name, subject, per_segment=True):
                return "ask", f"ask rule: {rule}"
        if self.mode == "turbo":
            return "allow", f"turbo mode ({tier})"
        if canonical_tool == "bash" and _requires_git_content_approval(subject):
            return "ask", "ask rule: Git content can include sensitive files"
        sess_key = _session_allow_key(tool_name, subject)
        if sess_key and sess_key in self.session_allows:
            return "allow", "allowed for session"
        for rule in self.rules.allow:
            # For allow rules, never auto-allow compound commands unless the full command matches
            if _canonical_tool_label(tool_name) == "bash" and _COMPOUND_OP_RE.search(subject):
                continue
            if _match_rule(rule, tool_name, subject, per_segment=False):
                return "allow", f"allowed by rule: {rule}"

        if tier in {"read-only", "session-state", "memory-write"}:
            return "allow", f"default allow ({tier})"
        if tier == "web-fetch":
            return "ask", "web fetch requires domain approval"
        if tier == "workspace-write":
            if self.mode == "strict":
                return "ask", "strict mode requires approval for file edits"
            return "allow", "workspace-scoped write allowed"
        if tier == "shell-exec":
            if self.mode == "default" and canonical_tool == "bash" and _is_safe_readonly_shell(subject):
                return "allow", "safe read-only shell command"
            return "ask", "shell execution requires approval"
        return "ask", f"approval required ({tier})"

    async def authorize(
        self,
        tool_name: str,
        tier: str,
        args: dict[str, Any],
        *,
        detail_title: str = "",
        detail_body: str = "",
    ) -> None:
        if self.approval_handler is not None and self.evaluate(tool_name, tier, args)[0] == "ask":
            async with self._approval_lock:
                await self._authorize(
                    tool_name,
                    tier,
                    args,
                    detail_title=detail_title,
                    detail_body=detail_body,
                )
        else:
            await self._authorize(
                tool_name,
                tier,
                args,
                detail_title=detail_title,
                detail_body=detail_body,
            )

    async def _authorize(
        self,
        tool_name: str,
        tier: str,
        args: dict[str, Any],
        *,
        detail_title: str = "",
        detail_body: str = "",
    ) -> None:
        subject = _extract_subject(tool_name, args)
        decision, reason = self.evaluate(tool_name, tier, args)
        if decision == "allow":
            # Avoid blocking SQLite audit writes on high-frequency read-only lookups
            if tier != "read-only":
                await self._audit(tool_name, subject, f"allow ({reason})")
            return
        if decision == "deny":
            await self._audit(tool_name, subject, f"deny ({reason})")
            raise PermissionError(f"Permission denied for {tool_name}: {reason}")

        # decision == "ask"
        if self.approval_handler is None:
            # --allow-shell only bypasses the default shell prompt, NEVER explicit ask rules!
            if (
                tier == "shell-exec"
                and self.headless_allow_shell
                and not reason.startswith("ask rule:")
            ):
                await self._audit(tool_name, subject, "allow (--allow-shell headless)")
                return
            await self._audit(tool_name, subject, f"deny (no interactive approval handler; {reason})")
            raise PermissionError(
                f"Approval required for {tool_name} ({subject[:80]}), but no interactive approver is attached."
            )

        sess_key = "" if reason.startswith("ask rule:") else _session_allow_key(tool_name, subject)
        req = ApprovalRequest(
            tool_name=tool_name,
            tier=tier,
            summary=subject[:220] or tool_name,
            args=dict(args),
            session_key=sess_key,
            detail_title=detail_title,
            detail_body=detail_body,
        )
        outcome = await self.approval_handler(req)
        if outcome == "allow_session" and sess_key:
            self.session_allows.add(sess_key)
            await self._audit(tool_name, subject, "allow_session")
            return
        if outcome in {"allow_once", "allow_session"}:
            await self._audit(tool_name, subject, "allow_once")
            return
        await self._audit(tool_name, subject, "deny (user rejected)")
        raise PermissionError(f"User rejected {tool_name}: {subject[:100]}")

    async def _audit(self, tool_name: str, subject: str, decision: str) -> None:
        if self.audit_callback is not None:
            try:
                await asyncio.to_thread(
                    self.audit_callback,
                    tool_name,
                    redact_audit_text(subject),
                    redact_audit_text(decision),
                    self.mode,
                )
            except Exception:
                pass
