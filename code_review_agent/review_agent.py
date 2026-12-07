"""Automated read-only AI code review agent powered by the Google Antigravity SDK.

Reviews only the current branch diff (``<base_ref>...HEAD``) using self-contained
skills from ``code_review_agent/skills/``, a default-deny tool policy
(``policy.deny_all()``), and a strict pre-tool hook that restricts ``run_command``
to safe read-only ``git`` commands. Writes structured Markdown findings to
``code_review.md``.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any, Literal

from google.antigravity import (
    Agent,
    AgentBehavior,
    BuiltinTools,
    CapabilitiesConfig,
    LocalAgentConfig,
    types,
)
from google.antigravity.hooks import hooks, policy
from pydantic import BaseModel, Field, ValidationError

DEFAULT_OUTPUT_FILENAME = "code_review.md"
DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
SKILL_LOOKUP_TOOL_NAME = "skill_lookup"

# Read-only builtin file inspection tools exposed to the review agent.
READ_ONLY_FILE_TOOLS: tuple[BuiltinTools, ...] = (
    BuiltinTools.VIEW_FILE,
    BuiltinTools.LIST_DIR,
    BuiltinTools.SEARCH_DIR,
    BuiltinTools.FIND_FILE,
)

# Exact builtin tools enabled in CapabilitiesConfig (write/network/subagent tools
# are stripped from the model context completely).
ENABLED_BUILTIN_TOOLS: tuple[BuiltinTools, ...] = (
    *READ_ONLY_FILE_TOOLS,
    BuiltinTools.RUN_COMMAND,
    BuiltinTools.FINISH,
)

# Exact tool names allowed by the default-deny policy and pre-tool hook.
ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {*(tool.value for tool in ENABLED_BUILTIN_TOOLS), SKILL_LOOKUP_TOOL_NAME}
)

# Read-only git subcommands permitted through run_command.
ALLOWED_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "diff",
        "log",
        "status",
        "show",
        "rev-parse",
        "merge-base",
        "branch",
        "ls-files",
    }
)

# Safe global flags permitted before the git subcommand.
# Notably excludes -c, --config, --config-env, --exec-path, --git-dir, -C, etc.
ALLOWED_GIT_GLOBAL_FLAGS: frozenset[str] = frozenset(
    {"--no-pager", "-P", "--no-optional-locks"}
)

# Safe read-only flags permitted for `git branch` (positional args are blocked so
# `git branch <name>` cannot create branches).
ALLOWED_GIT_BRANCH_FLAGS: frozenset[str] = frozenset(
    {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-l",
        "--list",
        "-v",
        "-vv",
        "--verbose",
        "--show-current",
        "--merged",
        "--no-merged",
        "--contains",
        "--no-contains",
        "--abbrev",
        "--no-abbrev",
        "--color",
        "--no-color",
        "--column",
        "--no-column",
    }
)

ALLOWED_GIT_BRANCH_FLAG_PREFIXES: tuple[str, ...] = (
    "--sort=",
    "--format=",
    "--color=",
    "--abbrev=",
    "--column=",
)

# Shell metacharacters / control characters rejected anywhere in run_command.
# Includes bare "$" to prevent shell variable expansion ($GEMINI_API_KEY,
# $env:GEMINI_API_KEY), command substitution ($(...)), parameter expansion
# (${...}), and ANSI-C quoting ($'...').
BLOCKED_SHELL_METACHARS: tuple[str, ...] = (
    "&&",
    "||",
    ";",
    "|",
    "&",
    "$",
    "`",
    ">",
    "<",
    "\n",
    "\r",
    "\x00",
)

# Flags that can write files, invoke external programs, or read outside the repo.
BLOCKED_GIT_SUBCOMMAND_FLAGS: frozenset[str] = frozenset(
    {
        "--output",
        "--ext-diff",
        "--textconv",
        "--no-index",
    }
)

BLOCKED_GIT_SUBCOMMAND_FLAG_PREFIXES: tuple[str, ...] = ("--output=",)

_COMMAND_ARG_KEYS: tuple[str, ...] = (
    "CommandLine",
    "command_line",
    "command",
    "cmd",
)

_SEVERITY_ORDER: dict[str, int] = {
    "Critical": 0,
    "Required": 1,
    "Optional": 2,
    "Nit": 3,
    "FYI": 4,
}

_SEVERITY_EMOJI: dict[str, str] = {
    "Critical": "🔴",
    "Required": "🟠",
    "Optional": "🟡",
    "Nit": "🔵",
    "FYI": "ℹ️",
}


class ReviewFinding(BaseModel):
    """A single actionable code review finding."""

    severity: Literal["Critical", "Required", "Optional", "Nit", "FYI"] = Field(
        description="Severity level of the finding."
    )
    category: Literal[
        "Correctness",
        "Security",
        "Architecture",
        "Performance",
        "Readability",
        "Testing",
    ] = Field(description="Review axis/category of the finding.")
    file_path: str = Field(
        description="Repository-relative file path where the issue occurs."
    )
    line: str = Field(
        default="",
        description="Optional line number or line range (e.g. '42' or '42-55').",
    )
    title: str = Field(description="Concise one-line title of the finding.")
    description: str = Field(
        description="Clear technical explanation of the issue and its impact."
    )
    suggestion: str = Field(
        default="",
        description="Concrete recommended fix or structural remedy.",
    )


class CodeReviewReport(BaseModel):
    """Structured code review output returned via the SDK finish schema."""

    verdict: Literal["Approve", "Request Changes", "Comment"] = Field(
        description="Overall merge recommendation for the reviewed diff."
    )
    summary: str = Field(
        description="High-level summary of the change and key review takeaways."
    )
    findings: list[ReviewFinding] = Field(
        default_factory=list,
        description="Ordered list of concrete findings (empty if none).",
    )
    strengths: list[str] = Field(
        default_factory=list,
        description="Notable strengths or well-implemented aspects of the change.",
    )


def extract_command_line(args: Mapping[str, Any]) -> str | None:
    """Extracts the shell command string from run_command tool arguments."""
    for key in _COMMAND_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str):
            return value
    return None


def validate_git_command(command: str) -> tuple[bool, str]:
    """Validates that a shell command is strictly a safe read-only git command.

    Rejects shell chaining, pipes, subshells, redirections, newlines,
    non-git commands, dangerous git global flags (such as ``-c`` or
    ``--exec-path``), mutating git subcommands, and mutating/file-writing
    subcommand flags (such as ``git diff --output=...`` or ``git branch -D``).

    Returns:
        A tuple ``(allowed, reason)``.
    """
    if not isinstance(command, str) or not command.strip():
        return False, "Blocked run_command: command must be a non-empty string."

    for meta in BLOCKED_SHELL_METACHARS:
        if meta in command:
            return (
                False,
                f"Blocked run_command: disallowed shell metacharacter {meta!r}.",
            )

    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        return (
            False,
            f"Blocked run_command: malformed shell quoting ({exc}).",
        )

    if len(tokens) < 2:
        return (
            False,
            "Blocked run_command: expected a read-only 'git <subcommand>' invocation.",
        )

    if tokens[0] != "git":
        return (
            False,
            f"Blocked run_command: only 'git' is allowed, got {tokens[0]!r}.",
        )

    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        flag = tokens[idx]
        if flag not in ALLOWED_GIT_GLOBAL_FLAGS:
            return (
                False,
                f"Blocked run_command: disallowed global git option {flag!r}.",
            )
        idx += 1

    if idx >= len(tokens):
        return False, "Blocked run_command: missing git subcommand."

    subcommand = tokens[idx]
    if subcommand not in ALLOWED_GIT_SUBCOMMANDS:
        return (
            False,
            f"Blocked run_command: git subcommand {subcommand!r} is not in the "
            f"read-only allowlist ({', '.join(sorted(ALLOWED_GIT_SUBCOMMANDS))}).",
        )

    sub_args = tokens[idx + 1 :]
    for arg in sub_args:
        if arg in BLOCKED_GIT_SUBCOMMAND_FLAGS or any(
            arg.startswith(prefix)
            for prefix in BLOCKED_GIT_SUBCOMMAND_FLAG_PREFIXES
        ):
            return (
                False,
                f"Blocked run_command: disallowed git {subcommand} flag {arg!r}.",
            )

    if subcommand == "branch":
        for arg in sub_args:
            if arg not in ALLOWED_GIT_BRANCH_FLAGS and not any(
                arg.startswith(prefix)
                for prefix in ALLOWED_GIT_BRANCH_FLAG_PREFIXES
            ):
                return (
                    False,
                    f"Blocked run_command: disallowed git branch argument {arg!r} "
                    "(only read-only listing flags are permitted).",
                )

    return True, f"Allowed read-only git {subcommand} command."


def is_safe_git_command_args(args: Mapping[str, Any]) -> bool:
    """Policy predicate returning True iff run_command args are a safe read-only git command."""
    cmd = extract_command_line(args)
    if cmd is None:
        return False
    allowed, _ = validate_git_command(cmd)
    return allowed


@hooks.pre_tool_call_decide
async def enforce_read_only_tools_hook(
    tool_call: types.ToolCall,
) -> types.HookResult:
    """Pre-tool decision hook enforcing read-only tools and safe read-only git commands."""
    if tool_call.name not in ALLOWED_TOOL_NAMES:
        return types.HookResult(
            allow=False,
            message=(
                f"Tool '{tool_call.name}' is denied in read-only code review mode."
            ),
        )

    if tool_call.name == BuiltinTools.RUN_COMMAND.value:
        cmd = extract_command_line(tool_call.args)
        if cmd is None:
            return types.HookResult(
                allow=False,
                message="Blocked run_command: missing command string in arguments.",
            )
        allowed, reason = validate_git_command(cmd)
        if not allowed:
            return types.HookResult(allow=False, message=reason)

    return types.HookResult(allow=True)


def build_policies() -> list[policy.Policy]:
    """Constructs the default-deny policy list allowing only read-only review tools."""
    return [
        policy.deny_all(),
        *(policy.allow(tool.value) for tool in READ_ONLY_FILE_TOOLS),
        policy.allow(BuiltinTools.FINISH.value),
        policy.allow(SKILL_LOOKUP_TOOL_NAME),
        policy.allow(
            BuiltinTools.RUN_COMMAND.value,
            when=is_safe_git_command_args,
            name="allow_read_only_git",
        ),
    ]


def build_system_instructions(*, base_ref: str) -> str:
    """Builds focused system instructions for the automated branch review agent."""
    return (
        "You are an automated, read-only senior staff engineer performing a thorough "
        "pull request code review.\n\n"
        "Operating rules:\n"
        "1. Load and apply the installed skills (`code-review-and-quality` and "
        "`security-and-hardening`) before finalizing your assessment.\n"
        f"2. Review ONLY the changes introduced on the current branch relative to "
        f"`{base_ref}` (via `git diff {base_ref}...HEAD` and `git log --oneline "
        f"{base_ref}..HEAD`). Do not review unrelated pre-existing code except to "
        "verify callers, invariants, or boundaries touched by this diff.\n"
        "3. Use read-only file inspection tools (`view_file`, `search_directory`, "
        "`list_directory`, `find_file`) to verify surrounding context so you do not "
        "report false positives.\n"
        "4. You may only execute safe, read-only `git` commands (`diff`, `log`, "
        "`status`, `show`, `rev-parse`, `merge-base`, `branch --show-current`, "
        "`ls-files`). Never attempt shell chaining, piping, redirection, or any "
        "mutating command.\n"
        "5. Lead with high-conviction correctness, security, and architectural "
        "findings. Zero findings is a valid result—never invent issues. Always "
        "finish by returning the structured `CodeReviewReport` via the `finish` tool."
    )


def build_review_prompt(
    *,
    base_ref: str,
    head_sha: str,
    changed_files: Sequence[str],
) -> str:
    """Builds the review turn prompt scoped strictly to the branch diff."""
    files_preview = "\n".join(f"- `{path}`" for path in changed_files[:100])
    if len(changed_files) > 100:
        files_preview += f"\n- ... ({len(changed_files) - 100} additional files)"
    return (
        f"Review the current branch changes (`{base_ref}...HEAD`, HEAD `{head_sha}`).\n\n"
        f"Changed files ({len(changed_files)}):\n{files_preview}\n\n"
        "Instructions:\n"
        "1. Consult the `code-review-and-quality` and `security-and-hardening` skills.\n"
        f"2. Run `git diff {base_ref}...HEAD` (and per-file diffs or `view_file` as "
        "needed) to inspect the exact changes and surrounding context.\n"
        "3. Evaluate across correctness, security, architecture, performance, "
        "readability, and test coverage.\n"
        "4. Return your final structured `CodeReviewReport` via the `finish` tool."
    )


def require_gemini_api_key(env: Mapping[str, str] | None = None) -> str:
    """Returns GEMINI_API_KEY from environment or fails fast with a clear error."""
    source = os.environ if env is None else env
    api_key = source.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Missing GEMINI_API_KEY environment variable. "
            "Set GEMINI_API_KEY before running code_review_agent/review_agent.py."
        )
    return api_key


def build_agent_config(
    *,
    repo_root: Path,
    skills_dir: Path,
    base_ref: str,
    api_key: str,
    model: str | None = None,
) -> LocalAgentConfig:
    """Creates a hardened LocalAgentConfig for read-only branch code review."""
    resolved_repo = repo_root.resolve()
    resolved_skills = skills_dir.resolve()
    if not resolved_skills.is_dir():
        raise FileNotFoundError(
            f"Skills directory not found: {resolved_skills}"
        )
    if not any(resolved_skills.rglob("SKILL.md")):
        raise FileNotFoundError(
            f"No SKILL.md files found under skills directory: {resolved_skills}"
        )

    capabilities = CapabilitiesConfig(
        enabled_tools=list(ENABLED_BUILTIN_TOOLS),
        enable_subagents=False,
        agent_behavior=AgentBehavior.AUTONOMOUS,
    )

    return LocalAgentConfig(
        system_instructions=build_system_instructions(base_ref=base_ref),
        capabilities=capabilities,
        policies=build_policies(),
        hooks=[enforce_read_only_tools_hook],
        workspaces=[str(resolved_repo)],
        skills_paths=[str(resolved_skills)],
        response_schema=CodeReviewReport,
        api_key=api_key,
        model=model,
    )


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs a git subprocess against repo_root without invoking a shell."""
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    """Returns True if ref resolves to a commit in repo_root."""
    if not ref or ref.startswith("-"):
        return False
    res = _run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return res.returncode == 0


def resolve_repo_root(explicit_repo_root: Path | None = None) -> Path:
    """Resolves the git repository root directory."""
    if explicit_repo_root is not None:
        return explicit_repo_root.resolve()
    res = _run_git(Path.cwd(), "rev-parse", "--show-toplevel")
    if res.returncode == 0 and res.stdout.strip():
        return Path(res.stdout.strip()).resolve()
    return Path(__file__).resolve().parent.parent


def resolve_base_ref(
    repo_root: Path,
    explicit_base_ref: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolves the comparison base ref for `git diff <base_ref>...HEAD`.

    Resolution order:
    1. Explicit ``--base-ref`` (checking ``<ref>``, then ``origin/<ref>``).
    2. ``GITHUB_BASE_REF`` environment variable (checking ``origin/<ref>``, then ``<ref>``).
    3. Default fallbacks: ``origin/main``, ``main``, ``origin/master``, ``master``.
    """
    candidates: list[str] = []

    if explicit_base_ref and explicit_base_ref.strip():
        ref = explicit_base_ref.strip()
        candidates.append(ref)
        if not ref.startswith("origin/"):
            candidates.append(f"origin/{ref}")
    else:
        source = os.environ if env is None else env
        gh_base = source.get("GITHUB_BASE_REF", "").strip()
        if gh_base:
            if not gh_base.startswith("origin/"):
                candidates.append(f"origin/{gh_base}")
            candidates.append(gh_base)
        candidates.extend(("origin/main", "main", "origin/master", "master"))

    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if _git_ref_exists(repo_root, candidate):
            return candidate

    raise RuntimeError(
        "Could not resolve a base git ref for diffing "
        f"(tried: {', '.join(candidates)}). "
        "Ensure the base branch is fetched (e.g. fetch-depth: 0) or pass --base-ref."
    )


def get_head_sha(repo_root: Path) -> str:
    """Returns the abbreviated commit SHA of HEAD."""
    res = _run_git(repo_root, "rev-parse", "--short", "HEAD")
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return "HEAD"


def get_changed_files(repo_root: Path, base_ref: str) -> list[str]:
    """Returns repository-relative paths changed in `<base_ref>...HEAD`."""
    res = _run_git(repo_root, "diff", "--name-only", f"{base_ref}...HEAD")
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to compute git diff '{base_ref}...HEAD': {res.stderr.strip()}"
        )
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def format_no_changes_markdown(*, base_ref: str, head_sha: str) -> str:
    """Formats a clean Markdown report when the branch diff is empty."""
    return (
        "## Automated Code Review\n\n"
        "**Verdict:** Approve\n"
        f"**Diff Range:** `{base_ref}...{head_sha}`\n"
        "**Changed Files:** 0\n\n"
        "No changes to review between "
        f"`{base_ref}` and `{head_sha}`.\n"
    )


def format_review_markdown(
    report: CodeReviewReport,
    *,
    base_ref: str,
    head_sha: str,
    changed_files: Sequence[str],
) -> str:
    """Renders a validated CodeReviewReport into clean GitHub-flavored Markdown."""
    sorted_findings = sorted(
        report.findings,
        key=lambda f: (_SEVERITY_ORDER.get(f.severity, 99), f.file_path, f.line),
    )

    counts = {sev: 0 for sev in _SEVERITY_ORDER}
    for finding in sorted_findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1

    lines: list[str] = [
        "## Automated Code Review",
        "",
        f"**Verdict:** {report.verdict}",
        f"**Diff Range:** `{base_ref}...{head_sha}`",
        f"**Changed Files:** {len(changed_files)}",
        "",
        "### Summary",
        "",
        report.summary.strip(),
        "",
    ]

    if sorted_findings:
        lines.extend(
            [
                "### Findings Overview",
                "",
                "| Severity | Count |",
                "| --- | ---: |",
            ]
        )
        for sev in _SEVERITY_ORDER:
            if counts[sev] > 0:
                lines.append(f"| {_SEVERITY_EMOJI[sev]} {sev} | {counts[sev]} |")
        lines.extend(["", "### Detailed Findings", ""])

        for idx, finding in enumerate(sorted_findings, start=1):
            loc = f"`{finding.file_path}`"
            if finding.line.strip():
                loc = f"`{finding.file_path}:{finding.line.strip()}`"
            emoji = _SEVERITY_EMOJI.get(finding.severity, "")
            lines.append(
                f"#### {idx}. {emoji} [{finding.severity}] {finding.title}"
            )
            lines.append(f"- **Category:** {finding.category}")
            lines.append(f"- **Location:** {loc}")
            lines.append(f"- **Details:** {finding.description.strip()}")
            if finding.suggestion.strip():
                lines.append(
                    f"- **Suggestion:** {finding.suggestion.strip()}"
                )
            lines.append("")
    else:
        lines.extend(
            [
                "### Findings",
                "",
                "No blocking or notable issues found in the reviewed diff.",
                "",
            ]
        )

    if report.strengths:
        lines.extend(["### Strengths", ""])
        for item in report.strengths:
            if item.strip():
                lines.append(f"- {item.strip()}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def format_fallback_markdown(
    raw_text: str,
    *,
    base_ref: str,
    head_sha: str,
    changed_files: Sequence[str],
) -> str:
    """Formats unstructured agent text output as a clean Markdown fallback."""
    body = raw_text.strip() or "No review output was returned by the model."
    return (
        "## Automated Code Review\n\n"
        f"**Diff Range:** `{base_ref}...{head_sha}`\n"
        f"**Changed Files:** {len(changed_files)}\n\n"
        f"{body}\n"
    )


def _try_parse_report_from_text(raw_text: str) -> CodeReviewReport | None:
    """Attempts to extract a CodeReviewReport JSON payload from raw text."""
    stripped = raw_text.strip()
    if not stripped:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, re.DOTALL)
    candidate = fenced.group(1) if fenced else stripped
    if not candidate.startswith("{"):
        return None
    try:
        parsed = json.loads(candidate)
        return CodeReviewReport.model_validate(parsed)
    except (json.JSONDecodeError, ValidationError):
        return None


def render_response_to_markdown(
    structured: Any,
    raw_text: str,
    *,
    base_ref: str,
    head_sha: str,
    changed_files: Sequence[str],
) -> str:
    """Converts SDK structured output (with text fallback) to Markdown."""
    if structured is not None:
        try:
            report = (
                structured
                if isinstance(structured, CodeReviewReport)
                else CodeReviewReport.model_validate(structured)
            )
            return format_review_markdown(
                report,
                base_ref=base_ref,
                head_sha=head_sha,
                changed_files=changed_files,
            )
        except ValidationError:
            pass

    parsed_from_text = _try_parse_report_from_text(raw_text)
    if parsed_from_text is not None:
        return format_review_markdown(
            parsed_from_text,
            base_ref=base_ref,
            head_sha=head_sha,
            changed_files=changed_files,
        )

    return format_fallback_markdown(
        raw_text,
        base_ref=base_ref,
        head_sha=head_sha,
        changed_files=changed_files,
    )


async def run_review(
    *,
    repo_root: Path | None = None,
    output_path: Path | None = None,
    base_ref: str | None = None,
    skills_dir: Path | None = None,
    model: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Executes the branch code review and writes Markdown output to disk."""
    source_env = os.environ if env is None else env
    api_key = require_gemini_api_key(source_env)

    resolved_repo = resolve_repo_root(repo_root)
    resolved_output = (
        output_path.resolve()
        if output_path is not None
        else (resolved_repo / DEFAULT_OUTPUT_FILENAME).resolve()
    )
    resolved_skills = (
        skills_dir.resolve() if skills_dir is not None else DEFAULT_SKILLS_DIR
    )
    resolved_model = model or source_env.get("AGY_REVIEW_MODEL", "").strip() or None

    resolved_base = resolve_base_ref(
        resolved_repo, explicit_base_ref=base_ref, env=source_env
    )
    head_sha = get_head_sha(resolved_repo)
    changed_files = get_changed_files(resolved_repo, resolved_base)

    resolved_output.parent.mkdir(parents=True, exist_ok=True)

    if not changed_files:
        markdown = format_no_changes_markdown(
            base_ref=resolved_base, head_sha=head_sha
        )
        resolved_output.write_text(markdown, encoding="utf-8")
        return resolved_output

    config = build_agent_config(
        repo_root=resolved_repo,
        skills_dir=resolved_skills,
        base_ref=resolved_base,
        api_key=api_key,
        model=resolved_model,
    )
    prompt = build_review_prompt(
        base_ref=resolved_base,
        head_sha=head_sha,
        changed_files=changed_files,
    )

    async with Agent(config) as agent:
        response = await agent.chat(prompt)
        structured = await response.structured_output()
        raw_text = await response.text()

    markdown = render_response_to_markdown(
        structured,
        raw_text,
        base_ref=resolved_base,
        head_sha=head_sha,
        changed_files=changed_files,
    )
    resolved_output.write_text(markdown, encoding="utf-8")
    return resolved_output


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses CLI arguments for the automated code review agent."""
    parser = argparse.ArgumentParser(
        description="Run read-only AI code review on current branch changes."
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Git base ref to diff against (defaults to GITHUB_BASE_REF, origin/main, or main).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Path to write Markdown review output (default: <repo_root>/{DEFAULT_OUTPUT_FILENAME}).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to the git repository root (default: auto-detected).",
    )
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=None,
        help="Path to skills directory (default: code_review_agent/skills).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional Gemini model override (defaults to AGY_REVIEW_MODEL or SDK default).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = parse_args(argv)
    try:
        output_file = asyncio.run(
            run_review(
                repo_root=args.repo_root,
                output_path=args.output,
                base_ref=args.base_ref,
                skills_dir=args.skills_dir,
                model=args.model,
            )
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Code review written to {output_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
