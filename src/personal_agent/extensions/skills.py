from __future__ import annotations

import json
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


def _is_safe_contained_file(path: Path | None, root: Path) -> bool:
    """Reject symlinks and any path that resolves outside its declared root directory."""
    if path is None:
        return False
    try:
        if path.is_symlink():
            return False
        resolved_root = root.resolve()
        # Reject any symlink component between root and file
        cur = path
        while True:
            if cur.is_symlink():
                return False
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
        resolved_path = path.resolve()
        return resolved_path.is_relative_to(resolved_root)
    except OSError:
        return False


def _load_trusted_workspaces(path: Path | None) -> set[str]:
    if path is None or not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if isinstance(data, list):
        return {str(Path(item).resolve()) for item in data if isinstance(item, str) and item.strip()}
    return set()


def _save_trusted_workspaces(path: Path, trusted: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(trusted), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class SkillsPromptsExtension:
    """Loads SKILL.md and Markdown prompt templates via pi_python.plugins with trust boundaries and symlink guards."""

    name: str = "skills_prompts"
    kind: str = "tools"

    def __init__(
        self,
        *,
        global_skills_dir: Path,
        global_prompts_dir: Path,
        workspace: Path,
        trusted_workspaces_path: Path | None = None,
        trust_workspace: bool = False,
    ) -> None:
        self.global_skills_dir = global_skills_dir
        self.global_prompts_dir = global_prompts_dir
        self.workspace = workspace.resolve()
        self.trusted_workspaces_path = trusted_workspaces_path
        self._explicit_trust = trust_workspace
        self.skills: list[Skill] = []
        self.prompts: list[PromptTemplate] = []
        self.diagnostics: list[str] = []
        self.reload()

    @property
    def is_workspace_trusted(self) -> bool:
        if self._explicit_trust:
            return True
        return str(self.workspace) in _load_trusted_workspaces(self.trusted_workspaces_path)

    def trust_current_workspace(self) -> None:
        self._explicit_trust = True
        if self.trusted_workspaces_path is not None:
            trusted = _load_trusted_workspaces(self.trusted_workspaces_path)
            trusted.add(str(self.workspace))
            _save_trusted_workspaces(self.trusted_workspaces_path, trusted)
        self.reload()

    def untrust_current_workspace(self) -> None:
        self._explicit_trust = False
        if self.trusted_workspaces_path is not None:
            trusted = _load_trusted_workspaces(self.trusted_workspaces_path)
            trusted.discard(str(self.workspace))
            _save_trusted_workspaces(self.trusted_workspaces_path, trusted)
        self.reload()

    @property
    def skill_roots(self) -> tuple[tuple[str, Path], ...]:
        """Global skills always load; workspace skills (.personal-agent/skills & outer skills/) require trust."""
        roots: list[tuple[str, Path]] = [("global", self.global_skills_dir)]
        if self.is_workspace_trusted:
            roots.append(("workspace-hidden", self.workspace / ".personal-agent" / "skills"))
            roots.append(("workspace", self.workspace / "skills"))
        return tuple(roots)

    @property
    def prompt_roots(self) -> tuple[tuple[str, Path], ...]:
        """Global prompts always load; workspace prompts (.personal-agent/prompts & outer prompts/) require trust."""
        roots: list[tuple[str, Path]] = [("global", self.global_prompts_dir)]
        if self.is_workspace_trusted:
            roots.append(("workspace-hidden", self.workspace / ".personal-agent" / "prompts"))
            roots.append(("workspace", self.workspace / "prompts"))
        return tuple(roots)

    def reload(self) -> tuple[list[Skill], list[PromptTemplate], list[str]]:
        diagnostics: list[str] = []
        # Case-insensitive keys; global items cannot be silently shadowed by workspace items.
        skills_by_key: dict[str, Skill] = {}
        for source_label, root in self.skill_roots:
            if not root.exists():
                continue
            for item in load_skills(root, source_label, diagnostics):
                if not _is_safe_contained_file(item.path, root):
                    diagnostics.append(
                        f"Skipped skill '{item.name}' ({source_label}): symlink or path outside {root}"
                    )
                    continue
                key = item.name.lower()
                existing = skills_by_key.get(key)
                if existing is not None and existing.plugin == "global" and source_label != "global":
                    diagnostics.append(
                        f"Skipped workspace skill '{item.name}': cannot override global skill '{existing.name}'"
                    )
                    continue
                skills_by_key[key] = item

        prompts_by_key: dict[str, PromptTemplate] = {}
        for source_label, root in self.prompt_roots:
            if not root.exists():
                continue
            for item in load_prompt_templates(root, source_label, diagnostics):
                if not _is_safe_contained_file(item.path, root):
                    diagnostics.append(
                        f"Skipped prompt '/{item.name}' ({source_label}): symlink or path outside {root}"
                    )
                    continue
                key = item.name.lower()
                existing = prompts_by_key.get(key)
                if existing is not None and existing.plugin == "global" and source_label != "global":
                    diagnostics.append(
                        f"Skipped workspace prompt '/{item.name}': cannot override global prompt '/{existing.name}'"
                    )
                    continue
                prompts_by_key[key] = item

        self.skills = sorted(skills_by_key.values(), key=lambda s: s.name.lower())
        self.prompts = sorted(prompts_by_key.values(), key=lambda p: p.name.lower())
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
            cmd_token = stripped[len("/skill:") :].split(maxsplit=1)[0]
            matched = self.get_skill(cmd_token)
            if matched is not None:
                # Normalize case so expand_skill_command matches regardless of user casing
                rest = stripped[len("/skill:") + len(cmd_token) :]
                normalized = f"/skill:{matched.name}{rest}"
                expanded = expand_skill_command(normalized, self.skills)
                if expanded != normalized:
                    return expanded, f"skill:{matched.name}"
            return text, None
        token = stripped[1:].split(maxsplit=1)[0]
        matched_tpl = self.get_prompt(token)
        if matched_tpl is not None:
            rest = stripped[1 + len(token) :]
            normalized = f"/{matched_tpl.name}{rest}"
            expanded = expand_prompt_template(normalized, self.prompts)
            if expanded != normalized:
                return expanded, f"prompt:{matched_tpl.name}"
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
            if skill.disable_model_invocation:
                raise PermissionError(
                    f"Skill '{skill.name}' has disable_model_invocation=true; only the user may invoke /skill:{skill.name}."
                )
            return skill_block(skill)

        setattr(read_skill, "permission_tier", "read-only")
        return read_skill

    # --- RuntimeExtension protocol ---

    async def setup(self, _context: Any) -> None:
        self.reload()

    def health_check(self) -> ExtensionHealth:
        trust_tag = "trusted" if self.is_workspace_trusted else "untrusted-ws"
        detail = f"skills={len(self.skills)}, prompts={len(self.prompts)}, {trust_tag}"
        if self.diagnostics:
            detail += f", warnings={len(self.diagnostics)}"
        return ExtensionHealth(self.name, self.kind, True, detail)

    async def aclose(self) -> None:
        return None


def summarize_skill_roots(roots: Sequence[tuple[str, Path]]) -> str:
    return " · ".join(f"{label}: {path}" for label, path in roots)
