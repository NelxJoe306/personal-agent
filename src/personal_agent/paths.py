from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def resolve_home() -> Path:
    raw = os.environ.get("PERSONAL_AGENT_HOME", "").strip()
    if not raw:
        return Path.home() / ".personal-agent"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("PERSONAL_AGENT_HOME must be an absolute path")
    return path


@dataclass(frozen=True, slots=True)
class AgentPaths:
    home: Path = field(default_factory=resolve_home)

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    @property
    def config_backup_path(self) -> Path:
        return self.home / "config.json.bak"

    @property
    def credentials_path(self) -> Path:
        return self.home / "credentials.json"

    @property
    def database_path(self) -> Path:
        return self.home / "personal_agent.db"

    @property
    def orchestrator_db_path(self) -> Path:
        return self.home / "orchestrator.db"

    @property
    def daemon_db_path(self) -> Path:
        return self.home / "daemon.db"

    @property
    def daemon_config_path(self) -> Path:
        return self.home / "daemon.json"

    @property
    def daemon_lock_path(self) -> Path:
        return self.home / "daemon.lock"

    @property
    def mail_db_path(self) -> Path:
        return self.home / "mail.db"

    @property
    def mail_config_path(self) -> Path:
        return self.home / "mail.json"

    @property
    def mail_secrets_path(self) -> Path:
        return self.home / "mail_secrets.json"

    @property
    def feeds_config_path(self) -> Path:
        return self.home / "feeds.json"

    @property
    def feeds_db_path(self) -> Path:
        return self.home / "feeds.db"

    @property
    def bots_config_path(self) -> Path:
        return self.home / "bots.json"

    @property
    def extensions_dir(self) -> Path:
        return self.home / "extensions"

    @property
    def extensions_lock_path(self) -> Path:
        return self.extensions_dir / "lock.json"

    @property
    def blobs_dir(self) -> Path:
        return self.home / "blobs"

    @property
    def memory_md_path(self) -> Path:
        return self.home / "MEMORY.md"

    @property
    def topics_dir(self) -> Path:
        return self.home / "topics"

    @property
    def permissions_path(self) -> Path:
        return self.home / "permissions.json"

    @property
    def skills_dir(self) -> Path:
        return self.home / "skills"

    @property
    def prompts_dir(self) -> Path:
        return self.home / "prompts"

    @property
    def mcp_config_path(self) -> Path:
        return self.home / "mcp.json"

    @property
    def mcp_secrets_path(self) -> Path:
        return self.home / "mcp_secrets.json"

    @property
    def trusted_workspaces_path(self) -> Path:
        return self.home / "trusted_workspaces.json"

    @property
    def sessions_dir(self) -> Path:
        return self.home / "sessions"
