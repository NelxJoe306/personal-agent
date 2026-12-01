from __future__ import annotations

import json
import os
import re
import tempfile
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEADER_CTRL_RE = re.compile(r"[\r\n\x00]")

MailAdapterKind = Literal["imap_smtp", "gmail_api"]
MailImportance = Literal["low", "normal", "high", "urgent"]
ThreadStatus = Literal["open", "archived"]

MAIL_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {
        "domains": ("gmail.com", "googlemail.com"),
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_use_ssl": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "smtp_use_ssl": True,
        "smtp_starttls": False,
    },
    "qq": {
        "domains": ("qq.com", "foxmail.com"),
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "imap_use_ssl": True,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "smtp_use_ssl": True,
        "smtp_starttls": False,
    },
    "163": {
        "domains": ("163.com",),
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "imap_use_ssl": True,
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "smtp_use_ssl": True,
        "smtp_starttls": False,
    },
    "126": {
        "domains": ("126.com",),
        "imap_host": "imap.126.com",
        "imap_port": 993,
        "imap_use_ssl": True,
        "smtp_host": "smtp.126.com",
        "smtp_port": 465,
        "smtp_use_ssl": True,
        "smtp_starttls": False,
    },
    "outlook": {
        "domains": ("outlook.com", "hotmail.com", "live.com", "msn.com"),
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "imap_use_ssl": True,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "smtp_use_ssl": False,
        "smtp_starttls": True,
    },
}


def infer_mail_provider_preset(email_address: str) -> tuple[str, dict[str, Any]] | None:
    """Infer standard IMAP/SMTP TLS settings from common email provider domains."""
    clean = email_address.strip().lower()
    if "@" not in clean:
        return None
    domain = clean.rsplit("@", 1)[1]
    for preset_name, spec in MAIL_PROVIDER_PRESETS.items():
        if domain in spec["domains"]:
            return preset_name, dict(spec)
    return None


def _atomic_write_json(path: Path, payload: dict[str, Any], *, restrict_mode: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if restrict_mode:
            if os.name != "nt":
                try:
                    os.chmod(tmp_name, 0o600)
                except OSError:
                    pass
            else:
                try:
                    import logging
                    import subprocess

                    user = os.environ.get("USERNAME", "").strip()
                    domain = os.environ.get("USERDOMAIN", "").strip()
                    principal = f"{domain}\\{user}" if domain and user else user
                    if principal:
                        proc = subprocess.run(
                            ["icacls", tmp_name, "/inheritance:r", "/grant:r", f"{principal}:(R,W)"],
                            capture_output=True,
                            timeout=5,
                            check=False,
                        )
                        if proc.returncode != 0:
                            logging.getLogger(__name__).warning(
                                "icacls failed to restrict %s (exit=%d)", path.name, proc.returncode
                            )
                except Exception:
                    pass
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def load_mail_secrets(path: Path) -> dict[str, str]:
    """Load per-account mail passwords stored separately from mail.json."""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip(): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v}


def save_mail_secret(path: Path, account_id: str, password: str) -> None:
    secrets_map = load_mail_secrets(path)
    secrets_map[account_id.strip()] = password
    _atomic_write_json(path, secrets_map, restrict_mode=True)


def delete_mail_secret(path: Path, account_id: str) -> None:
    secrets_map = load_mail_secrets(path)
    if account_id.strip() in secrets_map:
        secrets_map.pop(account_id.strip(), None)
        _atomic_write_json(path, secrets_map, restrict_mode=True)


def save_mail_config(path: Path, config: MailConfig) -> None:
    """Persist MailConfig atomically to mail.json (never writing plaintext passwords)."""
    data = config.model_dump(mode="json")
    for acc in data.get("accounts", []):
        acc.pop("password", None)
    _atomic_write_json(path, data, restrict_mode=False)


class MailError(Exception):
    """Base error for mail storage, adapter, or outbound approval operations."""


def _reject_header_injection(value: str, field_name: str) -> str:
    if _HEADER_CTRL_RE.search(value):
        raise ValueError(f"Header injection characters (CR/LF/NUL) are forbidden in {field_name}.")
    return value.strip()


def validate_email_address(raw: str, *, field_name: str = "email_address") -> str:
    """Validate and normalize a single email address while rejecting CR/LF header injection."""
    clean = _reject_header_injection(raw, field_name)
    if not clean:
        raise ValueError(f"{field_name} must not be empty.")
    _display, addr = parseaddr(clean)
    addr = addr.strip()
    if not addr or "@" not in addr:
        raise ValueError(f"Invalid email address for {field_name}: {raw!r}")
    local, domain = addr.rsplit("@", 1)
    if not local or not domain or "." not in domain or " " in addr or _HEADER_CTRL_RE.search(addr):
        raise ValueError(f"Invalid email address for {field_name}: {raw!r}")
    return addr


def validate_email_address_list(values: tuple[str, ...] | list[str], *, field_name: str) -> tuple[str, ...]:
    cleaned: list[str] = []
    for item in values:
        val = validate_email_address(item, field_name=field_name)
        if val.lower() not in {existing.lower() for existing in cleaned}:
            cleaned.append(val)
    return tuple(cleaned)


class MailAccountConfig(BaseModel):
    """Configuration for one independent assistant mailbox (loaded from ~/.personal-agent/mail.json)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    adapter: MailAdapterKind = "imap_smtp"
    email_address: str = Field(min_length=3, max_length=254)
    display_name: str = Field(default="", max_length=120)

    # IMAP / SMTP connection settings (Gmail App Password, QQ, 163, self-hosted IMAP)
    imap_host: str = Field(default="", max_length=255)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_use_ssl: bool = True
    imap_folder: str = Field(default="INBOX", min_length=1, max_length=128)

    smtp_host: str = Field(default="", max_length=255)
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_use_ssl: bool = True
    smtp_starttls: bool = False

    username: str = Field(default="", max_length=254)
    password_env: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=512, repr=False)

    idle_enabled: bool = True
    idle_renew_seconds: int = Field(default=1200, ge=30, le=1740)
    poll_interval_seconds: float = Field(default=30.0, ge=1.0, le=3600.0)
    max_initial_sync: int = Field(default=50, ge=1, le=500)
    requires_router_llm: bool = True
    enabled: bool = True

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        clean = v.strip()
        if not _ACCOUNT_ID_RE.fullmatch(clean):
            raise ValueError(f"Invalid mail account id {v!r}; use 1-64 chars [A-Za-z0-9._-].")
        return clean

    @field_validator("email_address")
    @classmethod
    def _check_email(cls, v: str) -> str:
        return validate_email_address(v, field_name="email_address")

    @field_validator("display_name", "imap_host", "smtp_host", "imap_folder", "username")
    @classmethod
    def _check_no_crlf(cls, v: str) -> str:
        return _reject_header_injection(v, "mail account setting")

    @model_validator(mode="after")
    def _require_smtp_tls(self) -> MailAccountConfig:
        if self.smtp_host and not (self.smtp_use_ssl or self.smtp_starttls):
            raise ValueError(
                f"Mail account '{self.id}' must enable smtp_use_ssl or smtp_starttls; "
                "cleartext SMTP authentication is forbidden."
            )
        return self

    @property
    def effective_username(self) -> str:
        return self.username.strip() or self.email_address

    def resolve_password(self, *, secrets_path: Path | None = None) -> str:
        """Resolve secret from env var first, then ~/.personal-agent/mail_secrets.json, then inline fallback."""
        if self.password_env.strip():
            env_val = os.environ.get(self.password_env.strip(), "")
            if env_val:
                return env_val
        if secrets_path is not None:
            stored = load_mail_secrets(secrets_path).get(self.id, "")
            if stored:
                return stored
        return self.password


class MailConfig(BaseModel):
    """Top-level mail configuration loaded from ~/.personal-agent/mail.json."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    accounts: tuple[MailAccountConfig, ...] = ()
    draft_ttl_hours: int = Field(default=24, ge=1, le=168)
    max_body_inject_chars: int = Field(default=8000, ge=500, le=50000)

    def get_account(self, account_id: str = "") -> MailAccountConfig | None:
        clean = account_id.strip()
        enabled = [a for a in self.accounts if a.enabled]
        if not clean:
            return enabled[0] if enabled else (self.accounts[0] if self.accounts else None)
        for acc in self.accounts:
            if acc.id == clean or acc.email_address.lower() == clean.lower():
                return acc
        return None


def load_mail_config(path: Path) -> MailConfig:
    """Load ~/.personal-agent/mail.json if present; otherwise return empty defaults."""
    if not path.exists():
        return MailConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    return MailConfig.model_validate(raw)


class RawInboundMessage(BaseModel):
    """Raw MIME email fetched from an adapter prior to 3-layer ingestion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str = Field(min_length=1, max_length=64)
    provider_msg_id: str = Field(min_length=1, max_length=256)
    raw_eml: bytes
    provider_uid: int | None = None
    uid_validity: int | None = None
    provider_thread_id: str = ""
    folder: str = "INBOX"
    received_at: str = ""


class MailAttachmentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    message_id: str
    filename: str
    mime: str
    size: int
    object_key: str = ""
    artifact_id: str = ""
    sha256: str = ""


class MailMessageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    account_id: str
    provider_msg_id: str
    rfc_message_id: str = ""
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    thread_id: str
    provider_thread_id: str = ""
    from_addr: str = ""
    reply_to_addrs: tuple[str, ...] = ()
    to_addrs: tuple[str, ...] = ()
    cc_addrs: tuple[str, ...] = ()
    subject: str = ""
    received_at: str
    size: int = 0
    has_attachments: bool = False
    body_text_ref: str = ""
    raw_ref: str = ""
    raw_artifact_id: str = ""
    snippet: str = ""
    is_outbound: bool = False
    attachments: tuple[MailAttachmentRecord, ...] = ()
    created_at: str = ""


class MailThreadRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    account_id: str
    subject_norm: str
    participants: tuple[str, ...] = ()
    last_at: str
    message_count: int = 0
    status: ThreadStatus = "open"


class EmailDigestRecord(BaseModel):
    """Semantic-layer digest referencing a structural/raw message_id (recomputable by newer models)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message_id: str = Field(min_length=1, max_length=64)
    one_line_summary: str = Field(min_length=1, max_length=500)
    intent: str = Field(default="", max_length=120)
    entities: tuple[str, ...] = ()
    importance: MailImportance = "normal"
    needs_action: bool = False
    model_version: str = Field(default="", max_length=120)
    updated_at: str = ""


class OutboundEmailDraft(BaseModel):
    """Validated outbound email payload sent after explicit interactive user confirmation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str = Field(min_length=1, max_length=64)
    to_addrs: tuple[str, ...] = Field(min_length=1)
    cc_addrs: tuple[str, ...] = ()
    subject: str = Field(min_length=1, max_length=300)
    body_text: str = Field(min_length=1, max_length=100_000)
    attachment_paths: tuple[str, ...] = ()
    in_reply_to: str = Field(default="", max_length=512)
    references: tuple[str, ...] = ()
    reply_to_message_id: str = Field(default="", max_length=64)
    provider_thread_id: str = Field(default="", max_length=256)

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, v: str) -> str:
        clean = v.strip()
        if not _ACCOUNT_ID_RE.fullmatch(clean):
            raise ValueError(f"Invalid account_id {v!r}")
        return clean

    @field_validator("to_addrs")
    @classmethod
    def _check_to(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = validate_email_address_list(v, field_name="to_addrs")
        if not cleaned:
            raise ValueError("to_addrs must contain at least one recipient.")
        return cleaned

    @field_validator("cc_addrs")
    @classmethod
    def _check_cc(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return validate_email_address_list(v, field_name="cc_addrs")

    @field_validator("subject", "in_reply_to", "reply_to_message_id", "provider_thread_id")
    @classmethod
    def _check_headers(cls, v: str) -> str:
        return _reject_header_injection(v, "email header")

    @field_validator("references")
    @classmethod
    def _check_references(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for item in values:
            val = _reject_header_injection(item, "references")
            if val and val not in cleaned:
                cleaned.append(val)
        return tuple(cleaned[-20:])

    @field_validator("attachment_paths")
    @classmethod
    def _check_attachment_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for item in values:
            val = _reject_header_injection(item, "attachment_paths")
            if val and val not in cleaned:
                cleaned.append(val)
        return tuple(cleaned)


class SendReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    rfc_message_id: str
    provider_msg_id: str = ""
    sent_at: str
    recipients: tuple[str, ...]
    detail: str = ""
