from __future__ import annotations

import asyncio
from pathlib import Path

from pi_python import ScriptedProvider
from textual.pilot import Pilot
from textual.widgets import Input, Static

from personal_agent.paths import AgentPaths
from personal_agent.permissions import PermissionRules
from personal_agent.runtime import AgentRuntime
from personal_agent.tui import PersonalAgentApp, SetupModal


def _make_runtime(tmp_path: Path) -> AgentRuntime:
    return AgentRuntime(
        cwd=tmp_path,
        paths=AgentPaths(home=tmp_path / "pa-home"),
        provider=ScriptedProvider([]),
        model="mock",
    )


async def _wait_for_approval(pilot: Pilot[None], bar: Static) -> None:
    async with asyncio.timeout(5):
        while not bar.has_class("visible"):
            await pilot.pause(0.02)


async def test_slash_suggestions_complete_skills_and_label_shadowed_prompts(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    skill_dir = runtime.paths.skills_dir / "deploy"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy skill\n---\n\nSkill body.\n",
        encoding="utf-8",
    )
    runtime.paths.prompts_dir.mkdir(parents=True, exist_ok=True)
    (runtime.paths.prompts_dir / "review.md").write_text("Review prompt body.\n", encoding="utf-8")
    (runtime.paths.prompts_dir / "config.md").write_text(
        "---\ndescription: Shadowed prompt\n---\n\nConfig prompt body.\n", encoding="utf-8"
    )
    runtime.skills_ext.reload()
    app = PersonalAgentApp(runtime)

    async with app.run_test(size=(110, 36)) as pilot:
        composer = app.query_one("#composer", Input)
        suggestions = app.query_one("#slash-suggestions", Static)
        composer.value = "/"
        await pilot.pause()
        lines = str(suggestions.render()).splitlines()
        assert 3 <= len(lines) <= 8
        assert any(line.startswith("/setup ") for line in lines)
        assert any(line.startswith("/skill:deploy ") for line in lines)
        assert any(line.startswith("/review ") for line in lines)
        assert not any(line.startswith("/config ") for line in lines)

        for raw, completed in (
            ("/skill", "/skill:deploy "),
            ("/skill:dep", "/skill:deploy "),
            ("/dep", "/skill:deploy "),
            ("/skills", "/skills "),
        ):
            composer.value = raw
            await pilot.press("tab")
            assert composer.value == completed

        composer.value = "/con"
        await pilot.pause()
        assert "Shadowed prompt" not in str(suggestions.render())
        composer.value = "/config"
        await pilot.press("enter")
        assert isinstance(app.screen, SetupModal)
        await pilot.press("escape")

        composer.value = "/prompts"
        await pilot.press("enter")
        listed = str(app.query(".msg-system").last(Static).render())
        assert "/config" in listed and "/review" in listed
        assert "内置命令 /setup 占用" in listed

        composer.value = "/prompts config"
        await pilot.press("enter")
        detail = str(app.query(".msg-system").last(Static).render())
        assert "Config prompt body." in detail
        assert "内置命令" in detail and "重命名模板" in detail


async def test_direct_resume_renders_persisted_title_literally(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    title = "[/b] [red] [A]"
    stored = runtime.store.create_session(tmp_path, title=title)
    app = PersonalAgentApp(runtime)

    async with app.run_test() as pilot:
        composer = app.query_one("#composer", Input)
        composer.value = f"/resume {stored.id}"
        await pilot.press("enter")

        assert runtime.session.id == stored.id
        resumed = str(app.query(".msg-system").last(Static).render())
        assert stored.id in resumed
        assert title in resumed
        assert title in str(app.query_one("#top-model", Static).render())


async def test_explicit_ask_in_tui_has_no_session_approval(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    runtime.permissions.rules = PermissionRules(ask=("Write(note.txt)",))
    app = PersonalAgentApp(runtime)

    async with app.run_test() as pilot:
        bar = app.query_one("#approval-bar", Static)
        async with asyncio.TaskGroup() as group:
            request = group.create_task(runtime.permissions.authorize("write", "workspace-write", {"path": "note.txt"}))
            await _wait_for_approval(pilot, bar)
            try:
                assert "[A]" not in str(bar.render())
                assert "[Y]" in str(bar.render())
                await pilot.press("a")
                assert bar.has_class("visible")
                assert not request.done()
            finally:
                await pilot.press("y")
        assert not bar.has_class("visible")


async def test_tui_session_approval_resolves_waiting_same_key(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    runtime.set_permission_mode("strict")
    app = PersonalAgentApp(runtime)

    async with app.run_test() as pilot:
        bar = app.query_one("#approval-bar", Static)
        async with asyncio.TaskGroup() as group:
            first = group.create_task(runtime.permissions.authorize("write", "workspace-write", {"path": "note.txt"}))
            await _wait_for_approval(pilot, bar)
            assert "[A] 本会话允许" in str(bar.render())
            started = asyncio.Event()

            async def request_same_key() -> None:
                started.set()
                await runtime.permissions.authorize("write", "workspace-write", {"path": "note.txt"})

            second = group.create_task(request_same_key())
            await started.wait()
            await pilot.press("a")
            async with asyncio.timeout(5):
                await asyncio.gather(first, second)
        assert not bar.has_class("visible")
