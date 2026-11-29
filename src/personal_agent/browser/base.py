from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class BrowserConfig:
    """Persisted browser integration binding in ~/.personal-agent/config.json."""

    adapter: str = "ego_lite"
    skill_path: str = ""
    binary_dir: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.skill_path.strip())


@dataclass(frozen=True, slots=True)
class ResolvedBrowserPaths:
    """Validated in-place paths resolved from a user-provided location (never moved or copied)."""

    skill_path: Path
    binary_path: Path | None = None
    binary_dir: Path | None = None


@dataclass(frozen=True, slots=True)
class BrowserStatus:
    """Live probe snapshot returned by a BrowserAdapter."""

    adapter: str
    display_name: str
    installed: bool
    connected: bool
    skill_name: str
    skill_path: str
    binary_path: str
    install_url: str
    hint: str

    def to_dict(self) -> dict[str, object]:
        return {
            "adapter": self.adapter,
            "display_name": self.display_name,
            "installed": self.installed,
            "connected": self.connected,
            "skill_name": self.skill_name,
            "skill_path": self.skill_path,
            "binary_path": self.binary_path,
            "install_url": self.install_url,
            "hint": self.hint,
        }


@runtime_checkable
class BrowserAdapter(Protocol):
    """Pluggable interface for external browser integrations (Ego Lite, Playwright, CDP, etc.)."""

    name: str
    display_name: str
    skill_name: str
    install_url: str

    def probe(self, config: BrowserConfig | None = None) -> BrowserStatus:
        """Inspect whether the browser & its skill are installed and connected."""
        ...

    def resolve_user_path(self, raw_path: str) -> ResolvedBrowserPaths:
        """Resolve an arbitrary user-pasted path (exe, app dir, skill dir, or SKILL.md) in place."""
        ...
