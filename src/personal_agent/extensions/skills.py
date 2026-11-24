from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pi_python import tool
from pi_python.plugins import (
    PromptTemplate,
    Skill,
    expand_prompt_template,
    expand_skill_command,
    format_skills_for_prompt,
    load_prompt_templates,
    load_skills,
    skill_block,
)

from ..runtime_ext import ExtensionHealth


class SkillsPromptsExtension:
    """Loads SKILL.md and Markdown prompt templates via pi_python.plugins with on-demand expansion."""

    name: str = "skills_prompts"
    kind: str = "tools"

    def __init__(
        self,
        *,
        global_skills_dir: Path,
        global_prompts_dir: Path,
        workspace: Path,
    ) -> None:
        self.global_skills_dir = global_skills_dir
        self.global_prompts_dir = global_prompts_dir
        self.workspace = workspace.resolve()
        self.skills: list[Skill] = []
        self.prompts: list[PromptTemplate] = []
        self.diagnostics: list[str] = []
        self.reload()

    @property
    def skill_roots(self) -> tuple[tuple[str, Path], ...]:
        """Precedence order (later overrides earlier): global < .personal-agent/skills < workspace/skills."""
        return (
            ("global", self.global_skills_dir),
            ("workspace-hidden", self.workspace / ".personal-agent" / "skills"),
            ("workspace", self.workspace / "skills"),
        )

    @property
    def prompt_roots(self) -> tuple[tuple[str, Path], ...]:
        """Precedence order (later overrides earlier): global < .personal-agent/prompts < workspace/prompts."""
        return (
            ("global", self.global_prompts_dir),
            ("workspace-hidden", self.workspace / ".personal-agent" / "prompts"),
            ("workspace", self.workspace / "prompts"),
        )

    def reload(self) -> tuple[list[Skill], list[PromptTemplate], list[str]]:
        diagnostics: list[str] = []
        skills_by_name: dict[str, Skill] = {}
        for source_label, root in self.skill_roots:
            if not root.exists():
                continue
            for item in load_skills(root, source_label, diagnostics):
                skills_by_name[item.name] = item

        prompts_by_name: dict[str, PromptTemplate] = {}
        for source_label, root in self.prompt_roots:
            if not root.exists():
                continue
            for item in load_prompt_templates(root, source_label, diagnostics):
                prompts_by_name[item.name] = item

        self.skills = sorted(skills_by_name.values(), key=lambda s: s.name)
        self.prompts = sorted(prompts_by_name.values(), key=lambda p: p.name)
        self.diagnostics = diagnostics
        return self.skills, self.prompts, self.diagnostics

    def get_skill(self, name: str) -> Skill | None:
        key = name.strip().lower()
        return next((s for s in self.skills if s.name.lower() == key), None)

    def get_prompt(self, name: str) -> PromptTemplate | None:
        key = name.strip().lower().lstrip("/")
        return next((p for p in self.prompts if p.name.lower() == key), None)

    def skills_index_prompt(self) -> str:
        """Compact <available_skills> index only (names + descriptions); full bodies load on demand via read_skill."""
        if not self.skills:
            return ""
        return format_skills_for_prompt(self.skills, read_tool="read_skill").strip()

    def expand_user_input(self, text: str) -> tuple[str, str | None]:
        """Expand `/skill:<name> args` or `/<prompt_name> args` into full prompt text."""
        stripped = text.strip()
        if not stripped.startswith("/"):
            return text, None
        if stripped.startswith("/skill:"):
            expanded = expand_skill_command(stripped, self.skills)
            if expanded != stripped:
                cmd_name = stripped[len("/skill:") :].split(maxsplit=1)[0]
                return expanded, f"skill:{cmd_name}"
            return text, None
        token = stripped[1:].split(maxsplit=1)[0]
        if self.get_prompt(token) is not None:
            expanded = expand_prompt_template(stripped, self.prompts)
            if expanded != stripped:
                return expanded, f"prompt:{token}"
        return text, None

    def create_skill_tool(self, *, permission_gate: Any | None = None) -> Any:
        ext = self

        @tool
        async def read_skill(name: str) -> str:
            """Load the full instructions of an available skill by name on demand."""
            if permission_gate is not None:
                await permission_gate.authorize("read_skill", "read-only", {"name": name})
            skill = ext.get_skill(name)
            if skill is None:
                available = ", ".join(s.name for s in ext.skills) or "(none)"
                raise FileNotFoundError(f"Skill '{name}' not found. Available skills: {available}")
            return skill_block(skill)

        setattr(read_skill, "permission_tier", "read-only")
        return read_skill

    # --- RuntimeExtension protocol ---

    async def setup(self, _context: Any) -> None:
        self.reload()

    def health_check(self) -> ExtensionHealth:
        detail = f"skills={len(self.skills)}, prompts={len(self.prompts)}"
        if self.diagnostics:
            detail += f", warnings={len(self.diagnostics)}"
        return ExtensionHealth(self.name, self.kind, True, detail)

    async def aclose(self) -> None:
        return None


def summarize_skill_roots(roots: Sequence[tuple[str, Path]]) -> str:
    return " · ".join(f"{label}: {path}" for label, path in roots)
