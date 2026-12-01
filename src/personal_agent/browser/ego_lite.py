from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from .base import BrowserConfig, BrowserStatus, ResolvedBrowserPaths

_SKILL_NAME_RE = re.compile(r"(?m)^\s*name\s*:\s*['\"]?([^'\"\r\n#]+?)['\"]?\s*$")


def _strip_user_path(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    return text


def _binary_names() -> tuple[str, ...]:
    return ("ego-browser.exe", "ego-browser") if sys.platform == "win32" else ("ego-browser",)


def _find_binary_in_dir(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    for name in _binary_names():
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _has_matching_skill_md(directory: Path, expected_skill_name: str) -> bool:
    skill_md = directory / "SKILL.md"
    if not (directory.is_dir() and skill_md.is_file()):
        return False
    try:
        head = skill_md.read_text(encoding="utf-8")[:2048]
    except OSError:
        return False
    if not head.lstrip().startswith("---"):
        return False
    parts = head.split("---", 2)
    if len(parts) < 3:
        return False
    match = _SKILL_NAME_RE.search(parts[1])
    return match is not None and match.group(1).strip().lower() == expected_skill_name.lower()


class EgoLiteBrowserAdapter:
    """BrowserAdapter implementation for Ego Lite (`ego-browser`), keeping all files in place."""

    name: str = "ego_lite"
    display_name: str = "Ego Lite (ego-browser)"
    skill_name: str = "ego-browser"
    install_url: str = "https://lite.ego.app/"

    def __init__(self, *, home_dir: Path | None = None) -> None:
        self._home_dir = home_dir

    @property
    def _home(self) -> Path:
        return self._home_dir or Path.home()

    def _default_skill_candidates(self) -> list[Path]:
        home = self._home
        candidates = [
            home / ".agents" / "skills" / "ego-browser",
            home / ".claude" / "skills" / "ego-browser",
            home / ".local" / "share" / "ego" / "ego-skills" / "ego-browser",
            home / ".local" / "share" / "ego" / "ego-skills",
            home / ".local" / "share" / "ego" / "active_version_dir" / "ego-skills" / "ego-browser",
            home / ".local" / "share" / "ego" / "active_version_dir" / "ego-skills",
        ]
        return candidates

    def _default_binary_dirs(self) -> list[Path]:
        home = self._home
        dirs = [
            home / ".local" / "share" / "ego" / "active_version_dir",
            home / ".local" / "bin",
        ]
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app:
                dirs.append(Path(local_app) / "Citro Labs" / "ego lite" / "Application")
            dirs.append(Path("C:/Program Files/Citro Labs/ego lite/Application"))
        return dirs

    def _detect_binary(self, extra_dirs: list[Path] | None = None) -> Path | None:
        for directory in extra_dirs or []:
            found = _find_binary_in_dir(directory)
            if found is not None:
                return found
        which = shutil.which("ego-browser")
        if which:
            return Path(which)
        for directory in self._default_binary_dirs():
            found = _find_binary_in_dir(directory)
            if found is not None:
                return found
            # Check versioned subdirs under Application/ (e.g. 0.6.4.22/)
            if directory.is_dir():
                try:
                    children = sorted(directory.iterdir(), reverse=True)
                except OSError:
                    children = []
                for child in children:
                    found = _find_binary_in_dir(child)
                    if found is not None:
                        return found
        return None

    def _detect_skill_dir(
        self,
        extra_candidates: list[Path] | None = None,
        *,
        include_defaults: bool = True,
    ) -> Path | None:
        pool = [*(extra_candidates or []), *(self._default_skill_candidates() if include_defaults else [])]
        for candidate in pool:
            if _has_matching_skill_md(candidate, self.skill_name):
                return candidate
        return None

    def _skill_candidates_from_dir(self, base: Path) -> list[Path]:
        candidates: list[Path] = [
            base,
            base / "ego-browser",
            base / "ego-skills" / "ego-browser",
            base / "ego-skills",
        ]
        if base.is_dir():
            for child in sorted(base.iterdir(), reverse=True):
                if child.is_dir():
                    candidates.extend(
                        [
                            child / "ego-skills" / "ego-browser",
                            child / "ego-skills",
                            child / "ego-browser",
                        ]
                    )
        return candidates

    def resolve_user_path(self, raw_path: str) -> ResolvedBrowserPaths:
        cleaned = _strip_user_path(raw_path)
        if not cleaned:
            raise ValueError(
                f"Path cannot be empty. Install {self.display_name} from {self.install_url} "
                "and paste the install directory, ego-browser executable path, or ego-browser skill directory."
            )

        candidate = Path(cleaned).expanduser()
        if not candidate.exists():
            raise ValueError(f"Path does not exist: {candidate}")

        extra_bin_dirs: list[Path] = []
        extra_skill_dirs: list[Path] = []
        matched_binary_in_user_path = False

        if candidate.is_file():
            if candidate.name.lower() == "skill.md":
                skill_dir = candidate.parent
                extra_skill_dirs.append(skill_dir)
                for anc in (skill_dir.parent, skill_dir.parent.parent):
                    extra_bin_dirs.append(anc)
            elif candidate.name.lower() in {n.lower() for n in _binary_names()}:
                matched_binary_in_user_path = True
                bin_dir = candidate.parent
                extra_bin_dirs.append(bin_dir)
                extra_skill_dirs.extend(self._skill_candidates_from_dir(bin_dir))
            else:
                raise ValueError(
                    f"Unsupported file '{candidate.name}'. Please paste the ego-browser skill directory, "
                    "SKILL.md path, ego-browser executable, or Ego Lite install folder."
                )
        else:
            # Directory: could be skill dir, ego-skills dir, active_version_dir, or Application dir
            candidate_bin_dirs: list[Path] = [candidate]
            if candidate.is_dir():
                for child in sorted(candidate.iterdir(), reverse=True):
                    if child.is_dir():
                        candidate_bin_dirs.append(child)
            matched_binary_in_user_path = any(_find_binary_in_dir(d) is not None for d in candidate_bin_dirs)
            extra_bin_dirs.extend(candidate_bin_dirs)
            extra_skill_dirs.extend(self._skill_candidates_from_dir(candidate))
            # Also check parent/grandparent if user pasted a nested ego-skills/ego-browser dir
            extra_bin_dirs.extend([candidate.parent, candidate.parent.parent])

        # Only fall back to default ~/.agents/skills/ego-browser when the user pasted an ego-browser
        # executable or install dir containing ego-browser(.exe) — never silently accept unrelated folders!
        skill_path = self._detect_skill_dir(extra_skill_dirs, include_defaults=matched_binary_in_user_path)
        if skill_path is None:
            raise ValueError(
                f"Could not find a valid '{self.skill_name}' SKILL.md under '{candidate}'. "
                f"Please complete first-run onboarding in {self.display_name} ({self.install_url}) "
                "and paste either the ego-browser skill directory (e.g. ~/.agents/skills/ego-browser) "
                "or the Ego Lite application folder."
            )

        binary_path = self._detect_binary(extra_bin_dirs)
        binary_dir = binary_path.parent if binary_path is not None else None
        return ResolvedBrowserPaths(
            skill_path=skill_path,
            binary_path=binary_path,
            binary_dir=binary_dir,
        )

    def probe(self, config: BrowserConfig | None = None) -> BrowserStatus:
        configured_skill = (
            Path(config.skill_path).expanduser()
            if config is not None and config.adapter == self.name and config.skill_path.strip()
            else None
        )
        configured_bin_dirs = (
            [Path(config.binary_dir).expanduser()]
            if config is not None and config.adapter == self.name and config.binary_dir.strip()
            else []
        )

        # If configured, check configured skill_path first
        if configured_skill is not None and _has_matching_skill_md(configured_skill, self.skill_name):
            binary = self._detect_binary(
                [
                    *configured_bin_dirs,
                    configured_skill.resolve().parent,
                    configured_skill.resolve().parent.parent,
                ]
            )
            bin_str = str(binary) if binary is not None else ""
            if binary is not None:
                hint = (
                    f"{self.display_name} is connected. Use read_skill(name='{self.skill_name}') "
                    "and run `ego-browser` commands for web search and browsing."
                )
            else:
                hint = (
                    f"Skill found at {configured_skill}, but `ego-browser` executable was not detected on PATH. "
                    f"Complete onboarding in {self.display_name} or pass the ego-browser executable path to manage_browser(action='connect', path=...)."
                )
            return BrowserStatus(
                adapter=self.name,
                display_name=self.display_name,
                installed=True,
                connected=True,
                skill_name=self.skill_name,
                skill_path=str(configured_skill),
                binary_path=bin_str,
                install_url=self.install_url,
                hint=hint,
            )

        # Not configured (or configured path is stale): auto-detect standard install locations
        detected_skill = self._detect_skill_dir()
        detected_bin = self._detect_binary(configured_bin_dirs)
        if detected_skill is not None:
            return BrowserStatus(
                adapter=self.name,
                display_name=self.display_name,
                installed=True,
                connected=False,
                skill_name=self.skill_name,
                skill_path=str(detected_skill),
                binary_path=str(detected_bin) if detected_bin is not None else "",
                install_url=self.install_url,
                hint=(
                    f"{self.display_name} appears to be installed at '{detected_skill}', but not connected yet. "
                    "Call manage_browser(action='connect') to connect automatically without moving files."
                ),
            )

        return BrowserStatus(
            adapter=self.name,
            display_name=self.display_name,
            installed=False,
            connected=False,
            skill_name=self.skill_name,
            skill_path="",
            binary_path=str(detected_bin) if detected_bin is not None else "",
            install_url=self.install_url,
            hint=(
                f"{self.display_name} is not installed or not yet connected. "
                f"Ask the user to download and install Ego Lite from {self.install_url}, complete onboarding, "
                "and paste the local installation path or ego-browser skill directory here; "
                "then call manage_browser(action='connect', path='<pasted path>') to connect automatically."
            ),
        )
