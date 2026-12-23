from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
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

logger = logging.getLogger(__name__)

SkillBootstrapResolver = Callable[[Skill], Awaitable[str | None] | str | None]


class SkillCommandError(ValueError):
    """An explicit skill command could not be resolved."""


def _is_safe_contained_file(path: Path | None, root: Path) -> bool:
    """Reject symlinks, junctions, and paths outside the declared root."""
    if path is None:
        return False
    try:
        resolved_root = root.resolve()
        cur = path
        while True:
            if cur.is_symlink() or cur.is_junction():
                return False
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
        resolved_path = path.resolve()
        return resolved_path.is_relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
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
        extra_skill_paths: Sequence[Path | str] = (),
        trusted_workspaces_path: Path | None = None,
        trust_workspace: bool = False,
        skill_bootstrap_resolver: SkillBootstrapResolver | None = None,
    ) -> None:
        self.global_skills_dir = global_skills_dir
        self.global_prompts_dir = global_prompts_dir
        self.workspace = workspace.resolve()
        self.extra_skill_paths: tuple[Path, ...] = self._normalize_extra_paths(extra_skill_paths)
        self.trusted_workspaces_path = trusted_workspaces_path
        self._explicit_trust = trust_workspace
        self.skill_bootstrap_resolver = skill_bootstrap_resolver
        self.skills: list[Skill] = []
        self.prompts: list[PromptTemplate] = []
        self.diagnostics: list[str] = []
        self._skill_roots_by_key: dict[str, Path] = {}
        self.reload()

    @staticmethod
    def _normalize_extra_paths(paths: Sequence[Path | str]) -> tuple[Path, ...]:
        result: list[Path] = []
        for raw in paths:
            text = str(raw).strip()
            if not text:
                continue
            candidate = Path(text).expanduser()
            if candidate not in result:
                result.append(candidate)
        return tuple(result)

    def set_extra_skill_paths(self, paths: Sequence[Path | str]) -> None:
        self.extra_skill_paths = self._normalize_extra_paths(paths)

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
        """Global & configured external skills always load; workspace skills require trust."""
        roots: list[tuple[str, Path]] = [("global", self.global_skills_dir)]
        for ext_path in self.extra_skill_paths:
            roots.append(("external", ext_path))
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
        # Case-insensitive keys; precedence: global > external (config.json) > workspace.
        skills_by_key: dict[str, Skill] = {}
        skill_roots_by_key: dict[str, Path] = {}
        for source_label, root in self.skill_roots:
            if not root.exists():
                if source_label == "external":
                    diagnostics.append(f"Skipped external skill path (not found): {root}")
                continue
            # For explicitly configured external skill roots (e.g. versioned app junctions such as
            # ~/.agents/skills/ego-browser -> active_version_dir), resolve the root boundary once while
            # still rejecting any symlink/junction inside the skill directory from escaping it.
            effective_root = root.resolve() if source_label == "external" else root
            for item in load_skills(effective_root, source_label, diagnostics):
                if not _is_safe_contained_file(item.path, effective_root):
                    diagnostics.append(
                        f"Skipped skill '{item.name}' ({source_label}): symlink or path outside {effective_root}"
                    )
                    continue
                key = item.name.lower()
                existing = skills_by_key.get(key)
                if existing is not None:
                    if existing.plugin == "global" and source_label != "global":
                        diagnostics.append(
                            f"Skipped {source_label} skill '{item.name}': cannot override global skill '{existing.name}'"
                        )
                        continue
                    if existing.plugin == "external" and source_label not in {"global", "external"}:
                        diagnostics.append(
                            f"Skipped workspace skill '{item.name}': cannot override external skill '{existing.name}'"
                        )
                        continue
                skills_by_key[key] = item
                skill_roots_by_key[key] = effective_root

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
        self._skill_roots_by_key = skill_roots_by_key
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
        _, tag, entries = format_skills_for_prompt(self.skills, read_tool="read_skill").partition("<available_skills>")
        if not tag:
            return ""
        return (
            'Only call read_skill(name="skill-name") when the user\'s task specifically requires that domain skill; '
            'do NOT load generic writing/style skills for ordinary Q&A or short technical replies. '
            'For a bundled text reference, use read_skill(name="skill-name", path="references/example.md") '
            'with the actual skill name and the path relative to its SKILL.md directory.\n\n'
            f"{tag}{entries}"
        )

    def expand_user_input(self, text: str) -> tuple[str, str | None]:
        """Expand `/skill:<name> args` or `/<prompt_name> args` into full prompt text."""
        stripped = text.strip()
        if not stripped.startswith("/"):
            return text, None
        parts = stripped[1:].split(maxsplit=1)
        if not parts:
            return text, None
        token = parts[0]
        if stripped.startswith("/skill:"):
            name = token.removeprefix("skill:")
            if not name:
                raise SkillCommandError("Usage: /skill:<name> [arguments]. Use /skills to list available skills.")
            matched = self.get_skill(name)
            if matched is None:
                raise SkillCommandError(f"Unknown skill '{name}'. Use /skills to list available skills.")
            normalized = " ".join([f"/skill:{matched.name}", *parts[1:]])
            return expand_skill_command(normalized, self.skills), f"skill:{matched.name}"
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
        async def read_skill(name: str, path: str | None = None) -> str:
            """Load a skill's instructions or a UTF-8 text file bundled beside its SKILL.md.

            Args:
                name: Name of the available skill.
                path: Optional file path relative to the skill's SKILL.md directory.
            """
            if permission_gate is not None:
                args = {"name": name}
                if path is not None:
                    args["path"] = path
                await permission_gate.authorize("read_skill", "read-only", args)
            skill = ext.get_skill(name)
            if skill is None:
                available = ", ".join(s.name for s in ext.skills) or "(none)"
                raise FileNotFoundError(f"Skill '{name}' not found. Available skills: {available}")
            if skill.disable_model_invocation:
                raise PermissionError(
                    f"Skill '{skill.name}' has disable_model_invocation=true; only the user may invoke /skill:{skill.name}."
                )
            root = ext._skill_roots_by_key.get(skill.name.lower()) or dict(ext.skill_roots).get(skill.plugin)
            if root is None or not _is_safe_contained_file(skill.path, root):
                raise PermissionError(f"Skill '{skill.name}' is outside its allowed directory.")
            if path is None:
                base_output = skill_block(skill)
                resolver = ext.skill_bootstrap_resolver
                if resolver is not None:
                    try:
                        resolved = resolver(skill)
                        if inspect.isawaitable(resolved):
                            resolved = await resolved
                        if isinstance(resolved, str) and resolved.strip():
                            return (
                                f"{base_output}\n\n"
                                f'<expanded_skill_guide skill="{skill.name}" source="live-cli">\n'
                                f"{resolved.strip()}\n"
                                f"</expanded_skill_guide>"
                            )
                    except Exception:
                        logger.debug("Skill bootstrap resolver failed for '%s'", skill.name, exc_info=True)
                return base_output
            if skill.path.name != "SKILL.md":
                raise ValueError(f"Skill '{skill.name}' has no SKILL.md directory for bundled references.")
            relative = Path(path)
            if relative.anchor or not relative.parts or ".." in relative.parts:
                raise ValueError("Use a relative path to a file inside the skill directory.")
            reference = skill.base_dir / relative
            if not _is_safe_contained_file(reference, skill.base_dir):
                raise PermissionError("Skill references must stay inside the skill directory and avoid symlinks or junctions.")
            if not reference.is_file():
                raise FileNotFoundError(f"Skill '{skill.name}' reference '{path}' was not found.")
            return reference.read_text(encoding="utf-8")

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
