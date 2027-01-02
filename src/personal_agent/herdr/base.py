from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

HERDR_INSTALL_URL = "https://herdr.dev/"
HERDR_INSTALL_CMD_WINDOWS = (
    'powershell -ExecutionPolicy Bypass -c "irm https://herdr.dev/install.ps1 | iex"'
)
HERDR_INSTALL_CMD_POSIX = "curl -fsSL https://herdr.dev/install.sh | sh"


@dataclass(frozen=True, slots=True)
class HerdrConfig:
    """In-place user configuration pointing to an optional local Herdr installation."""

    binary_dir: str = ""
    hc_path: str = ""
    herdr_path: str = ""
    skill_path: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(
            self.hc_path.strip()
            or self.herdr_path.strip()
            or self.binary_dir.strip()
            or self.skill_path.strip()
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResolvedHerdrPaths:
    """Filesystem paths resolved from a user-supplied Herdr path or auto-detection."""

    hc_path: Path | None = None
    herdr_path: Path | None = None
    binary_dir: Path | None = None
    skill_path: Path | None = None


@dataclass(frozen=True, slots=True)
class HerdrPaneSummary:
    """Normalized summary of a Herdr terminal/pane returned by `hc ls --json`."""

    id: str
    name: str
    address: str = ""
    agent: str = ""
    state: str = "unknown"
    cwd: str = ""
    turn: str = ""
    alive: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "address": self.address,
            "agent": self.agent,
            "state": self.state,
            "cwd": self.cwd,
            "turn": self.turn,
            "alive": self.alive,
        }


@dataclass(frozen=True, slots=True)
class HerdrStatus:
    """Snapshot of optional Herdr plugin detection and connection state."""

    connected: bool
    installed: bool
    daemon_running: bool
    hc_path: str = ""
    herdr_path: str = ""
    skill_path: str = ""
    version: str = ""
    install_command: str = ""
    install_url: str = HERDR_INSTALL_URL
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
