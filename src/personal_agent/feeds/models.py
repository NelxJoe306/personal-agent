from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

FeedKind = Literal["rss", "github_releases", "json_feed"]
BriefingScheduleKind = Literal["daily", "weekly"]
BriefingDeliveryMode = Literal["proactive_chat", "direct"]

_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_TIME_OF_DAY_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_GH_REPO_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_GH_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git|/releases(?:\.atom)?|/)?$",
    re.IGNORECASE,
)

DEFAULT_COOLDOWN_MINUTES = 30
MIN_COOLDOWN_MINUTES = 5
MAX_COOLDOWN_MINUTES = 720
DEFAULT_MAX_ITEMS = 10
MAX_ITEMS_PER_SOURCE = 30

_FEEDS_CONFIG_LOCK = threading.Lock()

FEED_PRESET_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "preset_id": "hacker-news",
        "label": "Hacker News 热门",
        "kind": "rss",
        "default_id": "hacker-news",
        "default_name": "Hacker News",
        "default_url": "https://hnrss.org/frontpage",
        "placeholder": "https://hnrss.org/frontpage",
        "tags": ["tech", "news"],
    },
    {
        "preset_id": "arxiv-cs-ai",
        "label": "ArXiv cs.AI 最新论文",
        "kind": "rss",
        "default_id": "arxiv-cs-ai",
        "default_name": "ArXiv cs.AI",
        "default_url": "https://rss.arxiv.org/rss/cs.AI",
        "placeholder": "https://rss.arxiv.org/rss/cs.AI",
        "tags": ["ai", "papers"],
    },
    {
        "preset_id": "github-releases",
        "label": "GitHub Releases 订阅",
        "kind": "github_releases",
        "default_id": "",
        "default_name": "",
        "default_url": "",
        "placeholder": "owner/repo（如 anthropics/claude-code 或完整 GitHub 链接）",
        "tags": ["github", "releases"],
    },
    {
        "preset_id": "custom-rss",
        "label": "自定义 RSS / Atom / JSON Feed",
        "kind": "rss",
        "default_id": "",
        "default_name": "",
        "default_url": "",
        "placeholder": "https://example.com/feed.xml",
        "tags": [],
    },
)


def slugify_source_id(raw: str) -> str:
    stripped = raw.strip()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", stripped.lower()).strip("._-")
    has_non_ascii = any(ord(c) > 127 for c in stripped)
    if has_non_ascii or not cleaned:
        import hashlib

        digest = hashlib.sha256(stripped.encode("utf-8", errors="replace")).hexdigest()[:8]
        if cleaned:
            return f"{cleaned[:55]}-{digest}"
        return f"src-{digest}"
    return cleaned[:64]


def normalize_feed_url(kind: FeedKind, raw_url: str) -> str:
    val = raw_url.strip()
    if not val:
        raise ValueError("Feed URL cannot be empty.")
    if kind == "github_releases":
        m_slug = _GH_REPO_RE.match(val)
        if m_slug:
            owner, repo = m_slug.group(1), m_slug.group(2)
            return f"https://github.com/{owner}/{repo}/releases.atom"
        m_url = _GH_URL_RE.match(val)
        if m_url:
            owner, repo = m_url.group(1), m_url.group(2)
            return f"https://github.com/{owner}/{repo}/releases.atom"
    parsed = urlsplit(val)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        if kind == "github_releases":
            raise ValueError("GitHub Releases 源请填写 owner/repo 或有效的 https://github.com/owner/repo 链接。")
        raise ValueError("Feed URL 必须以 http:// 或 https:// 开头并包含有效域名。")
    return val


class FeedSourceConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    kind: FeedKind = "rss"
    url: str = Field(..., min_length=1, max_length=1024)
    enabled: bool = True
    max_items: int = Field(default=DEFAULT_MAX_ITEMS, ge=1, le=MAX_ITEMS_PER_SOURCE)
    tags: tuple[str, ...] = ()

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        raw = str(value or "").strip().lower()
        if not _SOURCE_ID_RE.match(raw):
            raise ValueError("Feed source id must match ^[a-z0-9][a-z0-9._-]{0,63}$")
        return raw

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: Any) -> str:
        clean = " ".join(str(value or "").split()).strip()
        if not clean:
            raise ValueError("Feed source name cannot be empty.")
        return clean[:120]

    @field_validator("tags", mode="before")
    @classmethod
    def _validate_tags(cls, value: Any) -> tuple[str, ...]:
        if not value:
            return ()
        if isinstance(value, str):
            items = [x.strip() for x in value.split(",")]
        elif isinstance(value, (list, tuple)):
            items = [str(x).strip() for x in value]
        else:
            return ()
        out: list[str] = []
        for item in items:
            if item and item not in out:
                out.append(item[:32])
        return tuple(out[:10])

    @model_validator(mode="after")
    def _normalize_url(self) -> FeedSourceConfig:
        self.url = normalize_feed_url(self.kind, self.url)
        return self


class BriefingJobConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    schedule_kind: BriefingScheduleKind = "daily"
    time_of_day: str = "08:00"
    weekday: int = Field(default=0, ge=0, le=6)  # 0=Monday .. 6=Sunday
    enabled: bool = True
    catch_up_on_wakeup: bool = True
    delivery_mode: BriefingDeliveryMode = "proactive_chat"
    content: str = Field(..., min_length=1, max_length=12_000)

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        raw = str(value or "").strip().lower()
        if not _SOURCE_ID_RE.match(raw):
            raise ValueError("Briefing job id must match ^[a-z0-9][a-z0-9._-]{0,63}$")
        return raw

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: Any) -> str:
        clean = " ".join(str(value or "").split()).strip()
        if not clean:
            raise ValueError("Briefing job name cannot be empty.")
        return clean[:120]

    @field_validator("time_of_day", mode="before")
    @classmethod
    def _validate_time_of_day(cls, value: Any) -> str:
        raw = str(value or "").strip()
        m = _TIME_OF_DAY_RE.match(raw)
        if not m:
            raise ValueError("time_of_day must be HH:MM (24-hour, e.g. '07:00').")
        return f"{m.group(1)}:{m.group(2)}"

    @field_validator("weekday", mode="before")
    @classmethod
    def _validate_weekday(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("weekday must be an integer 0..6 (0=Monday..6=Sunday).")
        val = int(value)
        if val < 0 or val > 6:
            raise ValueError("weekday must be between 0 (Monday) and 6 (Sunday).")
        return val

    @field_validator("delivery_mode", mode="before")
    @classmethod
    def _validate_delivery_mode(cls, value: Any) -> str:
        raw = str(value or "proactive_chat").strip().lower()
        if raw not in {"proactive_chat", "direct"}:
            raise ValueError("delivery_mode must be 'proactive_chat' or 'direct'.")
        return raw

    @field_validator("content", mode="before")
    @classmethod
    def _validate_content(cls, value: Any) -> str:
        clean = str(value or "").strip()
        if not clean:
            raise ValueError("Briefing content / subscription instructions cannot be empty.")
        return clean[:12_000]


class FeedsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int = 1
    daily_brief_enabled: bool = True
    cooldown_minutes: int = Field(
        default=DEFAULT_COOLDOWN_MINUTES,
        ge=MIN_COOLDOWN_MINUTES,
        le=MAX_COOLDOWN_MINUTES,
    )
    sources: tuple[FeedSourceConfig, ...] = ()
    briefings: tuple[BriefingJobConfig, ...] = ()

    @model_validator(mode="after")
    def _dedupe_sources(self) -> FeedsConfig:
        seen: set[str] = set()
        unique: list[FeedSourceConfig] = []
        for src in self.sources:
            if src.id in seen:
                continue
            seen.add(src.id)
            unique.append(src)
        self.sources = tuple(unique)
        seen_jobs: set[str] = set()
        unique_jobs: list[BriefingJobConfig] = []
        for job in self.briefings:
            if job.id in seen_jobs:
                continue
            seen_jobs.add(job.id)
            unique_jobs.append(job)
        self.briefings = tuple(unique_jobs)
        return self


@dataclass(frozen=True, slots=True)
class CandidateFeedItem:
    item_hash: str
    title: str
    link: str
    summary: str
    published_at: str


@dataclass(frozen=True, slots=True)
class FeedItemRecord:
    id: str
    source_id: str
    source_name: str
    item_hash: str
    title: str
    link: str
    summary: str
    published_at: str
    fetched_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "item_hash": self.item_hash,
            "title": self.title,
            "link": self.link,
            "summary": self.summary,
            "published_at": self.published_at,
            "fetched_at": self.fetched_at,
        }


@dataclass(frozen=True, slots=True)
class FeedSyncStateRecord:
    source_id: str
    etag: str
    last_modified: str
    last_synced_at: str
    last_error: str
    item_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "last_synced_at": self.last_synced_at,
            "last_error": self.last_error,
            "item_count": self.item_count,
        }


def load_feeds_config(path: Path) -> FeedsConfig:
    if not path.is_file():
        return FeedsConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return FeedsConfig()
        return FeedsConfig.model_validate(raw)
    except Exception:
        return FeedsConfig()


def _write_feeds_config_unlocked(path: Path, cfg: FeedsConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    payload = cfg.model_dump(mode="json")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_feeds_config(path: Path, cfg: FeedsConfig) -> FeedsConfig:
    with _FEEDS_CONFIG_LOCK:
        _write_feeds_config_unlocked(path, cfg)
        return cfg


def upsert_feed_source(path: Path, source: FeedSourceConfig) -> FeedsConfig:
    with _FEEDS_CONFIG_LOCK:
        cfg = load_feeds_config(path)
        updated: list[FeedSourceConfig] = []
        replaced = False
        for existing in cfg.sources:
            if existing.id == source.id:
                updated.append(source)
                replaced = True
            else:
                updated.append(existing)
        if not replaced:
            updated.append(source)
        next_cfg = cfg.model_copy(update={"sources": tuple(updated)})
        _write_feeds_config_unlocked(path, next_cfg)
        return next_cfg


def delete_feed_source(path: Path, source_id: str) -> tuple[FeedsConfig, bool]:
    target = source_id.strip().lower()
    with _FEEDS_CONFIG_LOCK:
        cfg = load_feeds_config(path)
        remaining = tuple(s for s in cfg.sources if s.id != target)
        existed = len(remaining) != len(cfg.sources)
        if existed:
            next_cfg = cfg.model_copy(update={"sources": remaining})
            _write_feeds_config_unlocked(path, next_cfg)
            return next_cfg, True
        return cfg, False


def update_feeds_settings(
    path: Path,
    *,
    daily_brief_enabled: bool | None = None,
    cooldown_minutes: int | None = None,
) -> FeedsConfig:
    with _FEEDS_CONFIG_LOCK:
        cfg = load_feeds_config(path)
        updates: dict[str, Any] = {}
        if daily_brief_enabled is not None:
            updates["daily_brief_enabled"] = bool(daily_brief_enabled)
        if cooldown_minutes is not None:
            if isinstance(cooldown_minutes, bool) or not isinstance(cooldown_minutes, int):
                raise ValueError("cooldown_minutes must be an integer.")
            if cooldown_minutes < MIN_COOLDOWN_MINUTES or cooldown_minutes > MAX_COOLDOWN_MINUTES:
                raise ValueError(
                    f"cooldown_minutes must be between {MIN_COOLDOWN_MINUTES} and {MAX_COOLDOWN_MINUTES}."
                )
            updates["cooldown_minutes"] = cooldown_minutes
        next_cfg = FeedsConfig.model_validate({**cfg.model_dump(mode="json"), **updates})
        _write_feeds_config_unlocked(path, next_cfg)
        return next_cfg


def upsert_briefing_job(path: Path, job: BriefingJobConfig) -> FeedsConfig:
    with _FEEDS_CONFIG_LOCK:
        cfg = load_feeds_config(path)
        updated: list[BriefingJobConfig] = []
        replaced = False
        for existing in cfg.briefings:
            if existing.id == job.id:
                updated.append(job)
                replaced = True
            else:
                updated.append(existing)
        if not replaced:
            updated.append(job)
        next_cfg = cfg.model_copy(update={"briefings": tuple(updated)})
        _write_feeds_config_unlocked(path, next_cfg)
        return next_cfg


def delete_briefing_job(path: Path, job_id: str) -> tuple[FeedsConfig, bool]:
    target = job_id.strip().lower()
    with _FEEDS_CONFIG_LOCK:
        cfg = load_feeds_config(path)
        remaining = tuple(j for j in cfg.briefings if j.id != target)
        existed = len(remaining) != len(cfg.briefings)
        if existed:
            next_cfg = cfg.model_copy(update={"briefings": remaining})
            _write_feeds_config_unlocked(path, next_cfg)
            return next_cfg, True
        return cfg, False
