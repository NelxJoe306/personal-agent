"""Unit tests for code_review_agent.review_agent."""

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

# Ensure code_review_agent/ is importable regardless of cwd.
AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import review_agent  # noqa: E402


def _make_tool_call(name: str, **args: Any) -> types.ToolCall:
    return types.ToolCall(name=name, args=args)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")


class TestSdkWiringAndConfig:
    """Tests SDK imports, LocalAgentConfig wiring, skills, and capabilities."""

    def test_build_agent_config_uses_deny_all_and_read_only_tools(
        self, tmp_path: Path
    ) -> None:
        config = review_agent.build_agent_config(
            repo_root=tmp_path,
            skills_dir=review_agent.DEFAULT_SKILLS_DIR,
            base_ref="origin/main",
            api_key="test-key",
        )

        assert isinstance(config, LocalAgentConfig)
        assert config.capabilities.enable_subagents is False

        enabled = set(config.capabilities.enabled_tools or [])
        assert enabled == {
            BuiltinTools.VIEW_FILE,
            BuiltinTools.LIST_DIR,
            BuiltinTools.SEARCH_DIR,
            BuiltinTools.FIND_FILE,
            BuiltinTools.RUN_COMMAND,
            BuiltinTools.FINISH,
        }
        # Destructive / write / network tools must never be enabled.
        for forbidden in (
            BuiltinTools.CREATE_FILE,
            BuiltinTools.EDIT_FILE,
            BuiltinTools.INVOKE_SUBAGENT,
            BuiltinTools.RUN_WORKFLOW,
            BuiltinTools.SEARCH_WEB,
            BuiltinTools.READ_URL_CONTENT,
            BuiltinTools.SCHEDULE,
        ):
            assert forbidden not in enabled

        # Default-deny policy must be present alongside explicit allows.
        assert any(
            p.tool == "*" and p.decision == policy.Decision.DENY
            for p in config.policies
        )
        assert len(config.hooks) == 1
        assert config.skills_paths == [str(review_agent.DEFAULT_SKILLS_DIR.resolve())]
        assert config.workspaces == [str(tmp_path.resolve())]
        assert config.response_schema is not None
        assert "findings" in config.response_schema
        assert config.api_key == "test-key"

    def test_default_skills_dir_is_self_contained(self) -> None:
        skills_dir = review_agent.DEFAULT_SKILLS_DIR
        assert (skills_dir / "code-review-and-quality" / "SKILL.md").is_file()
        assert (skills_dir / "security-and-hardening" / "SKILL.md").is_file()
        for path in skills_dir.rglob("*"):
            assert not path.is_symlink(), f"Unexpected symlink in skills/: {path}"

    def test_missing_skills_dir_fails_fast(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="Skills directory not found"):
            review_agent.build_agent_config(
                repo_root=tmp_path,
                skills_dir=tmp_path / "does_not_exist",
                base_ref="origin/main",
                api_key="test-key",
            )


class TestPolicyEnforcement:
    """Tests the SDK policy.enforce(build_policies()) layer directly."""

    @pytest.mark.parametrize(
        "tool_name",
        [
            BuiltinTools.VIEW_FILE.value,
            BuiltinTools.LIST_DIR.value,
            BuiltinTools.SEARCH_DIR.value,
            BuiltinTools.FIND_FILE.value,
            BuiltinTools.FINISH.value,
            "skill_lookup",
        ],
    )
    def test_policy_allows_read_only_tools(self, tool_name: str) -> None:
        hook = policy.enforce(review_agent.build_policies())
        res = asyncio.run(hook.run(HookContext(), _make_tool_call(tool_name)))
        assert res.allow is True

    @pytest.mark.parametrize(
        "tool_name",
        [
            BuiltinTools.CREATE_FILE.value,
            BuiltinTools.EDIT_FILE.value,
            BuiltinTools.INVOKE_SUBAGENT.value,
            BuiltinTools.RUN_WORKFLOW.value,
            BuiltinTools.SEARCH_WEB.value,
            BuiltinTools.READ_URL_CONTENT.value,
            "arbitrary_unknown_tool",
        ],
    )
    def test_policy_denies_write_and_unknown_tools(self, tool_name: str) -> None:
        hook = policy.enforce(review_agent.build_policies())
        res = asyncio.run(hook.run(HookContext(), _make_tool_call(tool_name)))
        assert res.allow is False

    def test_policy_allows_safe_git_and_denies_unsafe_run_command(self) -> None:
        hook = policy.enforce(review_agent.build_policies())

        safe = asyncio.run(
            hook.run(
                HookContext(),
                _make_tool_call(
                    BuiltinTools.RUN_COMMAND.value,
                    CommandLine="git diff origin/main...HEAD",
                ),
            )
        )
        assert safe.allow is True

        unsafe = asyncio.run(
            hook.run(
                HookContext(),
                _make_tool_call(
                    BuiltinTools.RUN_COMMAND.value,
                    CommandLine="git push origin main",
                ),
            )
        )
        assert unsafe.allow is False


class TestGitOnlyPreToolHook:
    """Tests the PreToolCallDecideHook for read-only git enforcement."""

    @pytest.mark.parametrize(
        "command",
        [
            "git diff origin/main...HEAD",
            "git diff main...HEAD --stat",
            "git diff origin/main...HEAD -- src/personal_agent/runtime.py",
            "git --no-pager diff origin/main...HEAD",
            "git -P log --oneline -n 10 origin/main..HEAD",
            "git status --short",
            "git show HEAD:pyproject.toml",
            "git rev-parse --abbrev-ref HEAD",
            "git merge-base origin/main HEAD",
            "git branch",
            "git branch --show-current",
            "git branch -a",
            "git ls-files",
        ],
    )
    def test_allows_safe_read_only_git_commands(self, command: str) -> None:
        runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])
        turn_ctx = runner.session_context

        # Test across CommandLine and command_line argument key conventions.
        for key in ("CommandLine", "command_line", "command"):
            res, _, _ = asyncio.run(
                runner.dispatch_pre_tool_call(
                    turn_ctx,
                    _make_tool_call(BuiltinTools.RUN_COMMAND.value, **{key: command}),
                )
            )
            assert res.allow is True, f"Expected allow for {command!r} ({key}): {res.message}"

    @pytest.mark.parametrize(
        "command",
        [
            "",
            "   ",
            "git",
            "rm -rf /",
            "cat /etc/passwd",
            "python -c 'print(1)'",
            "bash -c 'git diff'",
            # Shell chaining, pipes, subshells, redirections, newlines
            "git diff origin/main...HEAD && rm -rf /",
            "git diff origin/main...HEAD || echo pwned",
            "git diff origin/main...HEAD; whoami",
            "git diff origin/main...HEAD | cat",
            "git diff origin/main...HEAD & id",
            "git diff $(whoami)",
            "git diff ${HOME}",
            "git status $GEMINI_API_KEY",
            "git log --format=$GEMINI_API_KEY -n 1",
            "git status $env:GEMINI_API_KEY",
            "git diff $'\\n'id",
            "git diff `whoami`",
            "git diff origin/main...HEAD > leaked.txt",
            "git diff origin/main...HEAD < /etc/passwd",
            "git diff\nrm -rf /",
            "git status\r\nid",
            # Mutating git subcommands
            "git push origin main",
            "git commit -m 'bad'",
            "git checkout main",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "git config user.name attacker",
            "git add .",
            "git rm app.py",
            "git stash drop",
            "git rebase origin/main",
            "git merge origin/main",
            # Dangerous global git flags
            "git -c core.pager='sh -c id' diff",
            "git --config-env=core.pager=PAGER diff",
            "git --exec-path=/tmp status",
            "git --git-dir=/tmp/.git status",
            "git --work-tree=/tmp status",
            "git -C /tmp status",
            # Mutating or file-writing subcommand flags
            "git diff --output=pwned.txt origin/main...HEAD",
            "git diff --output pwned.txt origin/main...HEAD",
            "git diff --ext-diff origin/main...HEAD",
            "git diff --textconv origin/main...HEAD",
            "git diff --no-index /etc/passwd /dev/null",
            "git show --output=dump.txt HEAD",
            "git branch -D main",
            "git branch -m main evil",
            "git branch new-branch",
            # Unbalanced quotes (fail closed)
            "git diff 'unterminated",
        ],
    )
    def test_rejects_unsafe_commands(self, command: str) -> None:
        runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])
        res, _, _ = asyncio.run(
            runner.dispatch_pre_tool_call(
                runner.session_context,
                _make_tool_call(BuiltinTools.RUN_COMMAND.value, CommandLine=command),
            )
        )
        assert res.allow is False, f"Expected denial for unsafe command: {command!r}"
        assert res.message

    def test_hook_denies_missing_command_arg_and_write_tools(self) -> None:
        runner = HookRunner(hooks=[review_agent.enforce_read_only_tools_hook])

        missing_cmd, _, _ = asyncio.run(
            runner.dispatch_pre_tool_call(
                runner.session_context,
                _make_tool_call(BuiltinTools.RUN_COMMAND.value),
            )
        )
        assert missing_cmd.allow is False

        edit_call, _, _ = asyncio.run(
            runner.dispatch_pre_tool_call(
                runner.session_context,
                _make_tool_call(BuiltinTools.EDIT_FILE.value, path="app.py"),
            )
        )
        assert edit_call.allow is False


class TestMarkdownFormatting:
    """Tests structured Pydantic report rendering and text fallback."""

    def test_formats_structured_report_sorted_by_severity(self) -> None:
        report = review_agent.CodeReviewReport(
            verdict="Request Changes",
            summary="Found one security issue and one minor style nit.",
            findings=[
                review_agent.ReviewFinding(
                    severity="Nit",
                    category="Readability",
                    file_path="src/utils.py",
                    line="12",
                    title="Rename ambiguous variable",
                    description="Variable `x` is unclear.",
                    suggestion="Rename to `retry_count`.",
                ),
                review_agent.ReviewFinding(
                    severity="Critical",
                    category="Security",
                    file_path="src/auth.py",
                    line="40-48",
                    title="Shell injection in subprocess call",
                    description="User input is interpolated into shell=True.",
                    suggestion="Pass an argument list with shell=False.",
                ),
            ],
            strengths=["Good unit test coverage for happy paths."],
        )

        md = review_agent.render_response_to_markdown(
            report.model_dump(),
            "",
            base_ref="origin/main",
            head_sha="abc1234",
            changed_files=["src/auth.py", "src/utils.py"],
        )

        assert "## Automated Code Review" in md
        assert "**Verdict:** Request Changes" in md
        assert "`origin/main...abc1234`" in md
        assert "**Changed Files:** 2" in md
        assert "| 🔴 Critical | 1 |" in md
        assert "| 🔵 Nit | 1 |" in md
        assert "`src/auth.py:40-48`" in md
        assert md.index("[Critical]") < md.index("[Nit]")
        assert "### Strengths" in md

    def test_falls_back_cleanly_to_raw_markdown_text(self) -> None:
        md = review_agent.render_response_to_markdown(
            None,
            "### Review Notes\n\nEverything looks clean.",
            base_ref="main",
            head_sha="deadbee",
            changed_files=["app.py"],
        )
        assert "## Automated Code Review" in md
        assert "`main...deadbee`" in md
        assert "Everything looks clean." in md

    def test_parses_json_block_from_text_when_structured_is_none(self) -> None:
        payload = review_agent.CodeReviewReport(
            verdict="Approve",
            summary="All checks look good.",
            findings=[],
        )
        raw_text = f"```json\n{payload.model_dump_json()}\n```"
        md = review_agent.render_response_to_markdown(
            None,
            raw_text,
            base_ref="main",
            head_sha="1234567",
            changed_files=["app.py"],
        )
        assert "**Verdict:** Approve" in md
        assert "No blocking or notable issues found" in md


class TestAuthAndGitDiffWorkflow:
    """Tests GEMINI_API_KEY validation, base-ref resolution, and end-to-end run_review."""

    def test_missing_gemini_api_key_fails_fast(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            review_agent.require_gemini_api_key({})

        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            asyncio.run(
                review_agent.run_review(
                    repo_root=tmp_path,
                    output_path=tmp_path / "code_review.md",
                    env={},
                )
            )

    def test_cli_main_returns_nonzero_when_api_key_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        exit_code = review_agent.main(
            ["--repo-root", str(tmp_path), "--output", str(tmp_path / "code_review.md")]
        )
        assert exit_code == 1
        assert "GEMINI_API_KEY" in capsys.readouterr().err

    def test_empty_diff_writes_clean_markdown_without_invoking_agent(
        self, tmp_path: Path
    ) -> None:
        _init_git_repo(tmp_path)
        out = tmp_path / "code_review.md"

        with patch.object(review_agent, "Agent") as mock_agent:
            written = asyncio.run(
                review_agent.run_review(
                    repo_root=tmp_path,
                    output_path=out,
                    env={"GEMINI_API_KEY": "test-key"},
                )
            )

        assert written == out.resolve()
        mock_agent.assert_not_called()
        content = out.read_text(encoding="utf-8")
        assert "**Verdict:** Approve" in content
        assert "No changes to review" in content

    def test_non_empty_diff_invokes_agent_and_writes_structured_markdown(
        self, tmp_path: Path
    ) -> None:
        _init_git_repo(tmp_path)
        _git(tmp_path, "checkout", "-b", "feat/demo")
        (tmp_path / "app.py").write_text("print('updated')\n", encoding="utf-8")
        _git(tmp_path, "add", "app.py")
        _git(tmp_path, "commit", "-m", "update app")

        out = tmp_path / "code_review.md"
        fake_report = {
            "verdict": "Approve",
            "summary": "Clean greeting update.",
            "findings": [],
            "strengths": ["Minimal, focused diff."],
        }

        class _FakeResponse:
            async def structured_output(self) -> dict[str, Any]:
                return fake_report

            async def text(self) -> str:
                return ""

        captured_configs: list[LocalAgentConfig] = []
        captured_prompts: list[str] = []

        class _FakeAgent:
            def __init__(self, cfg: LocalAgentConfig) -> None:
                captured_configs.append(cfg)

            async def __aenter__(self) -> "_FakeAgent":
                return self

            async def __aexit__(self, *exc: Any) -> None:
                return None

            async def chat(self, prompt: str) -> _FakeResponse:
                captured_prompts.append(prompt)
                return _FakeResponse()

        with patch.object(review_agent, "Agent", _FakeAgent):
            written = asyncio.run(
                review_agent.run_review(
                    repo_root=tmp_path,
                    output_path=out,
                    env={"GEMINI_API_KEY": "test-key", "GITHUB_BASE_REF": "main"},
                )
            )

        assert written == out.resolve()
        assert len(captured_configs) == 1
        assert len(captured_prompts) == 1
        assert "main...HEAD" in captured_prompts[0]
        assert "`app.py`" in captured_prompts[0]

        content = out.read_text(encoding="utf-8")
        assert "## Automated Code Review" in content
        assert "**Verdict:** Approve" in content
        assert "Clean greeting update." in content
        assert "Minimal, focused diff." in content
