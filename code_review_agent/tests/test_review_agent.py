"""High-signal unit tests for code_review_agent.review_agent."""

from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest
from google.antigravity import BuiltinTools, LocalAgentConfig, types
from google.antigravity.hooks import HookContext, policy
from google.antigravity.hooks.hook_runner import HookRunner

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import review_agent  # noqa: E402


def _tc(name: str, **args: Any) -> types.ToolCall:
    return types.ToolCall(name=name, args=args)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")


def test_agent_config_wiring_and_skills(tmp_path: Path) -> None:
    cfg = review_agent.build_agent_config(
        repo_root=tmp_path, skills_dir=review_agent.DEFAULT_SKILLS_DIR, base_ref="origin/main", api_key="test-key"
    )
    assert isinstance(cfg, LocalAgentConfig) and cfg.capabilities.enable_subagents is False
    assert set(cfg.capabilities.enabled_tools or []) == set(review_agent.ENABLED_TOOLS)
    assert BuiltinTools.EDIT_FILE not in (cfg.capabilities.enabled_tools or [])
    assert BuiltinTools.CREATE_FILE not in (cfg.capabilities.enabled_tools or [])
    assert any(p.tool == "*" and p.decision == policy.Decision.DENY for p in cfg.policies)
    assert cfg.skills_paths == [str(review_agent.DEFAULT_SKILLS_DIR.resolve())]
    assert cfg.response_schema and "findings" in cfg.response_schema
    assert all(not p.is_symlink() for p in review_agent.DEFAULT_SKILLS_DIR.rglob("*"))


def test_deny_all_policy_enforces_read_only_tools_and_safe_git() -> None:
    enforcer = policy.enforce(review_agent.build_policies())
    assert asyncio.run(enforcer.run(HookContext(), _tc(BuiltinTools.VIEW_FILE.value))).allow is True
    assert asyncio.run(enforcer.run(HookContext(), _tc(BuiltinTools.FINISH.value))).allow is True
    assert asyncio.run(enforcer.run(HookContext(), _tc("skill_lookup"))).allow is True
    assert asyncio.run(enforcer.run(HookContext(), _tc(BuiltinTools.EDIT_FILE.value))).allow is False
    assert asyncio.run(enforcer.run(HookContext(), _tc(BuiltinTools.RUN_COMMAND.value, CommandLine="git diff origin/main...HEAD"))).allow is True
    assert asyncio.run(enforcer.run(HookContext(), _tc(BuiltinTools.RUN_COMMAND.value, CommandLine="git push origin main"))).allow is False


@pytest.mark.parametrize(
    "cmd",
    [
        "git diff origin/main...HEAD -- src/app.py",
        "git --no-pager log --oneline -n 5 origin/main..HEAD",
        "git branch --show-current",
    ],
)
def test_hook_allows_safe_read_only_git(cmd: str) -> None:
    runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])
    res, _, _ = asyncio.run(
        runner.dispatch_pre_tool_call(runner.session_context, _tc(BuiltinTools.RUN_COMMAND.value, CommandLine=cmd))
    )
    assert res.allow is True


@pytest.mark.parametrize(
    "cmd",
    [
        "git diff origin/main...HEAD && rm -rf /",
        "git diff origin/main...HEAD; id",
        "git diff $(whoami)",
        "git status $GEMINI_API_KEY",
        "git log --format=$GEMINI_API_KEY -n 1",
        "git diff $'\\n'id",
        "git push origin main",
        "git -c core.pager='sh -c id' diff",
        "git diff --output=pwned.txt origin/main...HEAD",
        "git branch -D main",
        "git branch evil-branch",
    ],
)
def test_hook_blocks_unsafe_commands_and_bypasses(cmd: str) -> None:
    runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])
    res, _, _ = asyncio.run(
        runner.dispatch_pre_tool_call(runner.session_context, _tc(BuiltinTools.RUN_COMMAND.value, CommandLine=cmd))
    )
    assert res.allow is False and res.message


def test_hook_blocks_missing_cmd_and_write_tools() -> None:
    runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])
    missing, _, _ = asyncio.run(runner.dispatch_pre_tool_call(runner.session_context, _tc(BuiltinTools.RUN_COMMAND.value)))
    edit, _, _ = asyncio.run(runner.dispatch_pre_tool_call(runner.session_context, _tc(BuiltinTools.EDIT_FILE.value, path="a.py")))
    assert missing.allow is False and edit.allow is False


def test_render_markdown_structured_and_fallback() -> None:
    report = review_agent.CodeReviewReport(
        verdict="Request Changes",
        summary="One critical bug and one nit.",
        findings=[
            review_agent.ReviewFinding(severity="Nit", category="Readability", file_path="b.py", line="2", title="Nit", description="Minor."),
            review_agent.ReviewFinding(severity="Critical", category="Security", file_path="a.py", line="10", title="SQLi", description="Unsafe.", suggestion="Parameterize."),
        ],
        strengths=["Good tests."],
    )
    md = review_agent.render_markdown(report.model_dump(), "", base_ref="origin/main", head_sha="abc1234", changed_files=["a.py", "b.py"])
    assert "**Verdict:** Request Changes" in md and "`a.py:10`" in md
    assert md.index("[Critical]") < md.index("[Nit]")

    fallback = review_agent.render_markdown(None, "Plain review text.", base_ref="main", head_sha="def5678", changed_files=["a.py"])
    assert "## Automated Code Review" in fallback and "Plain review text." in fallback


def test_missing_gemini_api_key_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert review_agent.main(["--repo-root", str(tmp_path), "--output", str(tmp_path / "code_review.md")]) == 1
    assert "GEMINI_API_KEY" in capsys.readouterr().err


def test_empty_diff_skips_agent_and_writes_clean_markdown(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    out = tmp_path / "code_review.md"
    with patch.object(review_agent, "Agent") as mock_agent:
        asyncio.run(review_agent.run_review(repo_root=tmp_path, output_path=out, env={"GEMINI_API_KEY": "k"}))
    mock_agent.assert_not_called()
    assert "No changes to review" in out.read_text(encoding="utf-8")


def test_non_empty_diff_invokes_agent_and_writes_code_review_md(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/demo")
    (tmp_path / "app.py").write_text("print('updated')\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "update")

    class _FakeResp:
        async def structured_output(self) -> dict[str, Any]:
            return {"verdict": "Approve", "summary": "Clean diff.", "findings": [], "strengths": ["Focused."]}

        async def text(self) -> str:
            return ""

    prompts: list[str] = []

    class _FakeAgent:
        def __init__(self, _cfg: LocalAgentConfig) -> None:
            pass

        async def __aenter__(self) -> "_FakeAgent":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def chat(self, prompt: str) -> _FakeResp:
            prompts.append(prompt)
            return _FakeResp()

    out = tmp_path / "code_review.md"
    with patch.object(review_agent, "Agent", _FakeAgent):
        asyncio.run(review_agent.run_review(repo_root=tmp_path, output_path=out, env={"GEMINI_API_KEY": "k", "GITHUB_BASE_REF": "main"}))

    assert len(prompts) == 1 and "main...HEAD" in prompts[0]
    text = out.read_text(encoding="utf-8")
    assert "**Verdict:** Approve" in text and "Clean diff." in text
