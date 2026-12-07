"""Automated read-only AI code review agent powered by the Google Antigravity SDK."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any, Literal

from google.antigravity import Agent, AgentBehavior, BuiltinTools, CapabilitiesConfig, LocalAgentConfig, types
from google.antigravity.hooks import hooks, policy
from pydantic import BaseModel, Field, ValidationError

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
READ_ONLY_TOOLS = (BuiltinTools.VIEW_FILE, BuiltinTools.LIST_DIR, BuiltinTools.SEARCH_DIR, BuiltinTools.FIND_FILE)
ENABLED_TOOLS = (*READ_ONLY_TOOLS, BuiltinTools.RUN_COMMAND, BuiltinTools.FINISH)
ALLOWED_TOOL_NAMES = frozenset({*(t.value for t in ENABLED_TOOLS), "skill_lookup"})

ALLOWED_GIT_SUBCOMMANDS = frozenset({"diff", "log", "status", "show", "rev-parse", "merge-base", "branch", "ls-files"})
ALLOWED_GIT_GLOBAL_FLAGS = frozenset({"--no-pager", "-P", "--no-optional-locks"})
ALLOWED_BRANCH_FLAGS = frozenset({"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current"})
BLOCKED_SUBCOMMAND_FLAGS = frozenset({"--output", "--ext-diff", "--textconv", "--no-index"})
# Blocks chaining, pipes, redirects, and shell/env expansion ($VAR, $(...), ${...}, $'...').
BLOCKED_SHELL_CHARS = frozenset({";", "|", "&", "$", "`", ">", "<", "\n", "\r", "\x00"})
_SEVERITY_RANK = {"Critical": 0, "Required": 1, "Optional": 2, "Nit": 3, "FYI": 4}


class ReviewFinding(BaseModel):
    severity: Literal["Critical", "Required", "Optional", "Nit", "FYI"]
    category: Literal["Correctness", "Security", "Architecture", "Performance", "Readability", "Testing"]
    file_path: str
    line: str = ""
    title: str
    description: str
    suggestion: str = ""


class CodeReviewReport(BaseModel):
    verdict: Literal["Approve", "Request Changes", "Comment"]
    summary: str
    findings: list[ReviewFinding] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)


def _extract_cmd(args: Mapping[str, Any]) -> str | None:
    return next((v for k in ("CommandLine", "command_line", "command", "cmd") if isinstance(v := args.get(k), str)), None)


def validate_git_command(command: str) -> tuple[bool, str]:
    """Allow only safe, read-only `git` commands with no shell metacharacters."""
    if not isinstance(command, str) or not command.strip():
        return False, "Blocked run_command: empty command."
    if any(ch in command for ch in BLOCKED_SHELL_CHARS):
        return False, "Blocked run_command: disallowed shell metacharacter or variable expansion."
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        return False, f"Blocked run_command: malformed shell quoting ({exc})."
    if len(tokens) < 2 or tokens[0] != "git":
        return False, "Blocked run_command: only 'git <subcommand>' is allowed."
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        if tokens[idx] not in ALLOWED_GIT_GLOBAL_FLAGS:
            return False, f"Blocked run_command: disallowed global git flag {tokens[idx]!r}."
        idx += 1
    if idx >= len(tokens) or tokens[idx] not in ALLOWED_GIT_SUBCOMMANDS:
        sub = tokens[idx] if idx < len(tokens) else "<missing>"
        return False, f"Blocked run_command: git subcommand {sub!r} is not read-only."
    sub, sub_args = tokens[idx], tokens[idx + 1 :]
    if any(a in BLOCKED_SUBCOMMAND_FLAGS or a.startswith("--output=") for a in sub_args):
        return False, f"Blocked run_command: disallowed git {sub} flag."
    if sub == "branch" and any(a not in ALLOWED_BRANCH_FLAGS for a in sub_args):
        return False, "Blocked run_command: only read-only listing flags are allowed for 'git branch'."
    return True, f"Allowed read-only git {sub}."


@hooks.pre_tool_call_decide
async def enforce_read_only_tools_hook(tool_call: types.ToolCall) -> types.HookResult:
    if tool_call.name not in ALLOWED_TOOL_NAMES:
        return types.HookResult(allow=False, message=f"Tool '{tool_call.name}' is denied in read-only mode.")
    if tool_call.name == BuiltinTools.RUN_COMMAND.value:
        cmd = _extract_cmd(tool_call.args)
        if cmd is None:
            return types.HookResult(allow=False, message="Blocked run_command: missing command argument.")
        ok, reason = validate_git_command(cmd)
        if not ok:
            return types.HookResult(allow=False, message=reason)
    return types.HookResult(allow=True)


def build_policies() -> list[policy.Policy]:
    return [
        policy.deny_all(),
        *(policy.allow(t.value) for t in READ_ONLY_TOOLS),
        policy.allow(BuiltinTools.FINISH.value),
        policy.allow("skill_lookup"),
        policy.allow(
            BuiltinTools.RUN_COMMAND.value,
            when=lambda args: (cmd := _extract_cmd(args)) is not None and validate_git_command(cmd)[0],
            name="allow_read_only_git",
        ),
    ]


def build_agent_config(*, repo_root: Path, skills_dir: Path, base_ref: str, api_key: str, model: str | None = None) -> LocalAgentConfig:
    resolved_skills = skills_dir.resolve()
    if not resolved_skills.is_dir() or not any(resolved_skills.rglob("SKILL.md")):
        raise FileNotFoundError(f"No SKILL.md found under skills directory: {resolved_skills}")
    return LocalAgentConfig(
        system_instructions=(
            "You are an automated, read-only code review agent.\n"
            "1. Load and follow `code-review-and-quality` and `security-and-hardening` skills.\n"
            f"2. Review ONLY `{base_ref}...HEAD` using read-only git and file tools.\n"
            "3. Report high-conviction correctness, security, architecture, performance, and test findings; do not invent issues.\n"
            "4. Return the final structured `CodeReviewReport` via `finish`."
        ),
        capabilities=CapabilitiesConfig(enabled_tools=list(ENABLED_TOOLS), enable_subagents=False, agent_behavior=AgentBehavior.AUTONOMOUS),
        policies=build_policies(),
        hooks=[enforce_read_only_tools_hook],
        workspaces=[str(repo_root.resolve())],
        skills_paths=[str(resolved_skills)],
        response_schema=CodeReviewReport,
        api_key=api_key,
        model=model,
    )


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


def resolve_base_ref(repo_root: Path, explicit: str | None = None, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    candidates: list[str] = []
    if explicit and (ref := explicit.strip()):
        candidates.extend([ref] if ref.startswith("origin/") else [ref, f"origin/{ref}"])
    else:
        if gh := source.get("GITHUB_BASE_REF", "").strip():
            candidates.extend([gh] if gh.startswith("origin/") else [f"origin/{gh}", gh])
        candidates.extend(("origin/main", "main", "origin/master", "master"))
    for ref in dict.fromkeys(candidates):
        if ref and not ref.startswith("-") and _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0:
            return ref
    raise RuntimeError(f"Could not resolve base git ref (tried: {', '.join(candidates)}).")


def render_markdown(structured: Any, raw_text: str, *, base_ref: str, head_sha: str, changed_files: Sequence[str]) -> str:
    report: CodeReviewReport | None = None
    if structured is not None:
        try:
            report = structured if isinstance(structured, CodeReviewReport) else CodeReviewReport.model_validate(structured)
        except ValidationError:
            report = None
    if report is None:
        body = raw_text.strip() or "No review output was returned by the model."
        return f"## Automated Code Review\n\n**Diff Range:** `{base_ref}...{head_sha}`  \n**Changed Files:** {len(changed_files)}\n\n{body}\n"
    lines = [
        f"## Automated Code Review\n\n**Verdict:** {report.verdict}  \n**Diff Range:** `{base_ref}...{head_sha}`  \n**Changed Files:** {len(changed_files)}\n",
        f"### Summary\n\n{report.summary.strip()}\n",
    ]
    findings = sorted(report.findings, key=lambda f: (_SEVERITY_RANK.get(f.severity, 99), f.file_path, f.line))
    if findings:
        lines.append("### Findings\n")
        for i, f in enumerate(findings, 1):
            loc = f"`{f.file_path}:{f.line.strip()}`" if f.line.strip() else f"`{f.file_path}`"
            lines.extend([f"#### {i}. [{f.severity}] ({f.category}) {f.title}", f"- **Location:** {loc}", f"- **Details:** {f.description.strip()}"])
            if f.suggestion.strip():
                lines.append(f"- **Suggestion:** {f.suggestion.strip()}")
            lines.append("")
    else:
        lines.append("### Findings\n\nNo issues found.\n")
    if report.strengths:
        lines.extend(["### Strengths\n", *(f"- {s.strip()}" for s in report.strengths if s.strip())])
    return "\n".join(lines).rstrip() + "\n"


async def run_review(
    *, repo_root: Path | None = None, output_path: Path | None = None, base_ref: str | None = None,
    skills_dir: Path | None = None, model: str | None = None, env: Mapping[str, str] | None = None,
) -> Path:
    source = os.environ if env is None else env
    if not (api_key := source.get("GEMINI_API_KEY", "").strip()):
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")
    top = _git(Path.cwd(), "rev-parse", "--show-toplevel") if repo_root is None else None
    repo = repo_root.resolve() if repo_root else (Path(top.stdout.strip()).resolve() if top and top.returncode == 0 and top.stdout.strip() else Path(__file__).resolve().parent.parent)
    out = (output_path or (repo / "code_review.md")).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    base = resolve_base_ref(repo, explicit=base_ref, env=source)
    head = (h.stdout.strip() if (h := _git(repo, "rev-parse", "--short", "HEAD")).returncode == 0 and h.stdout.strip() else "HEAD")
    diff = _git(repo, "diff", "--name-only", f"{base}...HEAD")
    if diff.returncode != 0:
        raise RuntimeError(f"Failed to compute git diff '{base}...HEAD': {diff.stderr.strip()}")
    changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    if not changed:
        out.write_text(f"## Automated Code Review\n\n**Verdict:** Approve  \n**Diff Range:** `{base}...{head}`  \n**Changed Files:** 0\n\nNo changes to review between `{base}` and `{head}`.\n", encoding="utf-8")
        return out

    cfg = build_agent_config(repo_root=repo, skills_dir=skills_dir or DEFAULT_SKILLS_DIR, base_ref=base, api_key=api_key, model=model or source.get("AGY_REVIEW_MODEL", "").strip() or None)
    files_md = "\n".join(f"- `{p}`" for p in changed[:100])
    prompt = f"Review `{base}...HEAD` (HEAD `{head}`).\nChanged files ({len(changed)}):\n{files_md}\n\nRun `git diff {base}...HEAD`, inspect context, apply skills, and finish with `CodeReviewReport`."
    async with Agent(cfg) as agent:
        resp = await agent.chat(prompt)
        structured, raw_text = await resp.structured_output(), await resp.text()
    out.write_text(render_markdown(structured, raw_text, base_ref=base, head_sha=head, changed_files=changed), encoding="utf-8")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run read-only AI code review on branch changes.")
    for opt, typ in (("--base-ref", str), ("--output", Path), ("--repo-root", Path), ("--skills-dir", Path), ("--model", str)):
        parser.add_argument(opt, type=typ, default=None)
    args = parser.parse_args(argv)
    try:
        out = asyncio.run(run_review(repo_root=args.repo_root, output_path=args.output, base_ref=args.base_ref, skills_dir=args.skills_dir, model=args.model))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Code review written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
