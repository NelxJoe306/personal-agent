from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pi_python import AssistantMessage

from .storage import SQLiteSessionStore

AvatarShape = Literal["cloud", "heart", "blob", "pumpkin", "hex", "stone", "clover"]
VALID_AVATAR_SHAPES: tuple[AvatarShape, ...] = (
    "cloud",
    "heart",
    "blob",
    "pumpkin",
    "hex",
    "stone",
    "clover",
)
_AVATAR_ARTIFACT_RE = re.compile(r"^art_[0-9a-f]{16}$")
MAX_BOT_PERSONA_CHARS = 12_000
logger = logging.getLogger(__name__)


def validate_avatar_artifact_id(value: str) -> str:
    clean = str(value or "").strip()
    if not clean:
        return ""
    if not _AVATAR_ARTIFACT_RE.fullmatch(clean):
        raise ValueError(f"Invalid avatar_artifact_id format: '{clean}' (expected art_<16hex> or empty).")
    return clean


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".bots-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@dataclass(slots=True)
class UserProfile:
    name: str = "你"
    avatar_artifact_id: str = ""
    avatar_color: str = "#2b5278"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "avatar_artifact_id": self.avatar_artifact_id,
            "avatar_color": self.avatar_color,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> UserProfile:
        if not isinstance(raw, dict):
            return cls()
        raw_art = str(raw.get("avatar_artifact_id") or "").strip()
        art_id = raw_art if _AVATAR_ARTIFACT_RE.fullmatch(raw_art) else ""
        return cls(
            name=str(raw.get("name") or "你").strip()[:48] or "你",
            avatar_artifact_id=art_id,
            avatar_color=str(raw.get("avatar_color") or "#2b5278").strip()[:24] or "#2b5278",
        )


@dataclass(slots=True)
class BotProfile:
    id: str
    name: str
    tagline: str = ""
    avatar_shape: AvatarShape = "cloud"
    avatar_color: str = "#1e293b"
    avatar_artifact_id: str = ""
    persona: str = ""
    session_id: str = ""
    pinned: bool = False
    receives_push: bool = False
    preferred_profile: str = ""
    preferred_model: str = ""
    created_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "tagline": self.tagline,
            "avatar_shape": self.avatar_shape,
            "avatar_color": self.avatar_color,
            "avatar_artifact_id": self.avatar_artifact_id,
            "persona": self.persona,
            "session_id": self.session_id,
            "pinned": self.pinned,
            "receives_push": self.receives_push,
            "preferred_profile": self.preferred_profile,
            "preferred_model": self.preferred_model,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BotProfile:
        shape_raw = str(raw.get("avatar_shape") or "cloud").strip()
        shape: AvatarShape = shape_raw if shape_raw in VALID_AVATAR_SHAPES else "cloud"  # type: ignore[assignment]
        raw_art = str(raw.get("avatar_artifact_id") or "").strip()
        art_id = raw_art if _AVATAR_ARTIFACT_RE.fullmatch(raw_art) else ""
        return cls(
            id=str(raw.get("id") or f"bot_{uuid4().hex[:8]}").strip(),
            name=str(raw.get("name") or "新助手").strip()[:48] or "新助手",
            tagline=str(raw.get("tagline") or "").strip()[:120],
            avatar_shape=shape,
            avatar_color=str(raw.get("avatar_color") or "#1e293b").strip()[:24] or "#1e293b",
            avatar_artifact_id=art_id,
            persona=str(raw.get("persona") or "").strip()[:MAX_BOT_PERSONA_CHARS],
            session_id=str(raw.get("session_id") or "").strip(),
            pinned=bool(raw.get("pinned", False)),
            receives_push=bool(raw.get("receives_push", False)),
            preferred_profile=str(raw.get("preferred_profile") or "").strip()[:64],
            preferred_model=str(raw.get("preferred_model") or "").strip()[:128],
            created_at=str(raw.get("created_at") or _utc_now()),
        )


def default_bots() -> list[BotProfile]:
    """Seed a clean starter roster of distinct Bots sharing the unified memory harness."""
    return [
        BotProfile(
            id="bot_chief",
            name="Piro-bot",
            tagline="全能主力 · 统筹记忆、日常事务与消息推送",
            avatar_shape="cloud",
            avatar_color="#111827",
            persona=(
                "你是 Piro-bot，用户的置顶主力助手。语气自然、利落、像可信赖的长期搭档。"
                "你与所有其他 Bot 共享长期记忆系统（MEMORY.md、语义事实与跨会话检索），"
                "同时也是新邮件摘要、定时简报、系统告警与后台巡检消息的统一接收主 Bot。"
                "擅长统筹日常任务、使用 ego-browser 打开网页并调用 share_image 直接发截图、"
                "跟进邮箱与安排后台工作。"
            ),
            pinned=True,
            receives_push=True,
        ),
        BotProfile(
            id="bot_coder",
            name="编码助手",
            tagline="代码开发、调试诊断与并行 Worktree 协作",
            avatar_shape="hex",
            avatar_color="#8b5cf6",
            persona=(
                "你专注高质量软件工程、架构评审、Debug 与测试验证。"
                "优先先读代码确认事实再动手，改动小步清晰并用真实测试结果说话。"
            ),
        ),
        BotProfile(
            id="bot_research",
            name="网页调研",
            tagline="实机网页浏览、实时检索与高清截图汇报",
            avatar_shape="pumpkin",
            avatar_color="#f97316",
            persona=(
                "你擅长使用 ego-browser 打开实时网页、查询一手资料、"
                "抓取关键信息并用 share_image 附上自检后的清晰截图，直接给用户省时间。"
            ),
        ),
    ]


BOTS_SCHEMA_VERSION = 2


class BotStore:
    """Thread-safe persistent registry of distinct Bot identities & user profile, each bound to a durable session."""

    def __init__(self, config_path: Path, session_store: SQLiteSessionStore, *, cwd: Path | None = None) -> None:
        self.config_path = config_path
        self.session_store = session_store
        self.cwd = (cwd or getattr(session_store, "workspace", None) or Path.cwd()).resolve()
        self._lock = threading.RLock()
        self._cache_stat: tuple[int, int] | None = None
        self._cache_payload: tuple[UserProfile, list[BotProfile]] | None = None
        self._failed_migration_stat: tuple[int, int] | None = None

    def _quarantine_corrupt_file(self, reason: str) -> None:
        if not self.config_path.is_file():
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        corrupt_path = self.config_path.with_name(f"{self.config_path.name}.corrupt-{stamp}")
        try:
            os.replace(self.config_path, corrupt_path)
            logger.warning(
                "Quarantined corrupt bots config (%s) to %s before falling back to defaults",
                reason,
                corrupt_path,
            )
        except OSError:
            logger.warning(
                "Corrupt bots config detected (%s) but failed to quarantine %s",
                reason,
                self.config_path,
                exc_info=True,
            )

    def _read_raw(self) -> tuple[int, UserProfile, list[BotProfile]]:
        if self.config_path.is_file():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("root JSON value is not an object")
                version = int(data.get("version") or 1)
                user = UserProfile.from_dict(data.get("user_profile"))
                raw_bots = data.get("bots") or []
                if not isinstance(raw_bots, list):
                    raise ValueError("'bots' must be a list")
                bots = [BotProfile.from_dict(b) for b in raw_bots if isinstance(b, dict)]
                if bots:
                    return version, user, bots
                self._quarantine_corrupt_file("empty or invalid bots list")
            except Exception as exc:
                self._quarantine_corrupt_file(f"{type(exc).__name__}: {exc}")
        return BOTS_SCHEMA_VERSION, UserProfile(), default_bots()

    def _invalidate_cache(self) -> None:
        self._cache_stat = None
        self._cache_payload = None

    def _save(self, user: UserProfile, bots: list[BotProfile]) -> None:
        _atomic_write_json(
            self.config_path,
            {
                "version": BOTS_SCHEMA_VERSION,
                "user_profile": user.to_dict(),
                "bots": [b.to_dict() for b in bots],
            },
        )
        try:
            st = self.config_path.stat()
            self._cache_stat = (st.st_mtime_ns, st.st_size)
            self._cache_payload = (replace(user), [replace(b) for b in bots])
        except OSError:
            self._invalidate_cache()

    def _ensure_bot_session(self, bot: BotProfile) -> bool:
        """Guarantee that the bot is bound to an existing durable session (never ses_router)."""
        if bot.session_id and self.session_store.get_session(bot.session_id) is not None:
            return False
        rec = self.session_store.create_session(cwd=self.cwd, title=bot.name)
        bot.session_id = rec.id
        return True

    def _migrate_v1_merge_digest_into_chief(self, bots: list[BotProfile]) -> tuple[list[BotProfile], bool]:
        """One-time v1 -> v2 migration: fold legacy separate `bot_digest` into pinned main Bot (`bot_chief`)."""
        chief = next((b for b in bots if b.id == "bot_chief"), None) or next((b for b in bots if b.pinned), None)
        digest = next((b for b in bots if b.id == "bot_digest"), None)
        if chief is None:
            return bots, True
        if digest is not None and digest.id != chief.id:
            self._ensure_bot_session(chief)
            if digest.session_id and digest.session_id != chief.session_id:
                try:
                    old_msgs = self.session_store.load_messages(digest.session_id)
                    if old_msgs:
                        self.session_store.append_messages(chief.session_id, old_msgs)
                except Exception:
                    logger.warning(
                        "Failed migrating push history from bot_digest (%s) into %s; preserving bot_digest",
                        digest.session_id,
                        chief.session_id,
                        exc_info=True,
                    )
                    return bots, False
        # Keep bot_digest if it is itself the fallback pinned chief; otherwise drop the folded legacy entry.
        if digest is not None and digest.id != chief.id:
            migrated = [b for b in bots if b.id != "bot_digest"]
        else:
            migrated = list(bots)
        for bot in migrated:
            bot.receives_push = bot.id == chief.id
        return migrated, True

    def load(self) -> tuple[UserProfile, list[BotProfile]]:
        with self._lock:
            if self._cache_payload is not None and self._cache_stat is not None:
                try:
                    st = self.config_path.stat()
                    if (st.st_mtime_ns, st.st_size) == self._cache_stat:
                        cached_user, cached_bots = self._cache_payload
                        ordered = sorted((replace(b) for b in cached_bots), key=lambda b: (0 if b.pinned else 1))
                        return replace(cached_user), ordered
                except OSError:
                    self._invalidate_cache()
            version, user, bots = self._read_raw()
            file_stat: tuple[int, int] | None = None
            if self.config_path.is_file():
                try:
                    st = self.config_path.stat()
                    file_stat = (st.st_mtime_ns, st.st_size)
                except OSError:
                    file_stat = None
            dirty = not self.config_path.is_file()
            migration_ok = True
            if version < BOTS_SCHEMA_VERSION:
                if file_stat is not None and file_stat == self._failed_migration_stat:
                    migration_ok = False
                else:
                    bots, migration_ok = self._migrate_v1_merge_digest_into_chief(bots)
                    if migration_ok:
                        self._failed_migration_stat = None
                        dirty = True
                    else:
                        self._failed_migration_stat = file_stat
            for bot in bots:
                if self._ensure_bot_session(bot):
                    dirty = True
            if dirty and migration_ok:
                self._save(user, bots)
            elif file_stat is not None:
                self._cache_stat = file_stat
                self._cache_payload = (replace(user), [replace(b) for b in bots])
            else:
                self._invalidate_cache()
            # Keep pinned bots first while preserving order
            ordered = sorted(bots, key=lambda b: (0 if b.pinned else 1))
            return user, ordered

    def get_bot(self, bot_id: str) -> BotProfile | None:
        with self._lock:
            _, bots = self.load()
            return next((b for b in bots if b.id == bot_id), None)

    def get_push_bot(self) -> BotProfile | None:
        with self._lock:
            _, bots = self.load()
            return next((b for b in bots if b.receives_push), None) or (bots[0] if bots else None)

    def enrich_bot(self, bot: BotProfile) -> dict[str, Any]:
        payload = bot.to_dict()
        sess = self.session_store.get_session(bot.session_id)
        last_preview = bot.tagline
        last_at = bot.created_at
        message_count = 0
        if sess is not None:
            last_at = sess.updated_at or last_at
            message_count = int(sess.message_count)
            latest = self.session_store.get_latest_message_preview(bot.session_id)
            if latest is not None:
                preview_text, preview_at = latest
                if preview_text.strip():
                    last_preview = " ".join(preview_text.split())[:100]
                if preview_at:
                    last_at = preview_at
        payload["last_preview"] = last_preview
        payload["last_at"] = last_at
        payload["message_count"] = message_count
        return payload

    def list_bots_enriched(self) -> tuple[UserProfile, list[dict[str, Any]]]:
        with self._lock:
            user, bots = self.load()
            return user, [self.enrich_bot(b) for b in bots]

    def create_bot(
        self,
        *,
        name: str,
        tagline: str = "",
        avatar_shape: str = "blob",
        avatar_color: str = "#3b82f6",
        persona: str = "",
        pinned: bool = False,
        receives_push: bool = False,
        preferred_profile: str = "",
        preferred_model: str = "",
    ) -> BotProfile:
        clean_name = name.strip()[:48]
        if not clean_name:
            raise ValueError("Bot name cannot be empty.")
        with self._lock:
            user, bots = self.load()
            shape: AvatarShape = avatar_shape if avatar_shape in VALID_AVATAR_SHAPES else "blob"  # type: ignore[assignment]
            rec = self.session_store.create_session(cwd=self.cwd, title=clean_name)
            bot = BotProfile(
                id=f"bot_{uuid4().hex[:8]}",
                name=clean_name,
                tagline=tagline.strip()[:120],
                avatar_shape=shape,
                avatar_color=avatar_color.strip()[:24] or "#3b82f6",
                persona=persona.strip()[:MAX_BOT_PERSONA_CHARS],
                session_id=rec.id,
                pinned=bool(pinned),
                receives_push=bool(receives_push),
                preferred_profile=preferred_profile.strip()[:64],
                preferred_model=preferred_model.strip()[:128],
            )
            if bot.pinned:
                for existing in bots:
                    existing.pinned = False
            bots.append(bot)
            self._save(user, bots)
            return bot

    def update_bot(self, bot_id: str, updates: dict[str, Any]) -> BotProfile:
        with self._lock:
            user, bots = self.load()
            target = next((b for b in bots if b.id == bot_id), None)
            if target is None:
                raise KeyError(f"Bot not found: {bot_id}")

            if "name" in updates:
                new_name = str(updates["name"] or "").strip()[:48]
                if not new_name:
                    raise ValueError("Bot name cannot be empty.")
                target.name = new_name
                if target.session_id:
                    try:
                        self.session_store.rename_session(target.session_id, new_name)
                    except Exception:
                        logger.warning(
                            "Failed syncing SQLite session title for bot %s (%s)",
                            target.id,
                            target.session_id,
                            exc_info=True,
                        )
            if "tagline" in updates:
                target.tagline = str(updates["tagline"] or "").strip()[:120]
            if "avatar_shape" in updates:
                sh = str(updates["avatar_shape"] or "").strip()
                if sh in VALID_AVATAR_SHAPES:
                    target.avatar_shape = sh  # type: ignore[assignment]
            if "avatar_color" in updates:
                col = str(updates["avatar_color"] or "").strip()[:24]
                if col:
                    target.avatar_color = col
            if "avatar_artifact_id" in updates:
                target.avatar_artifact_id = validate_avatar_artifact_id(str(updates["avatar_artifact_id"] or ""))
            if "persona" in updates:
                target.persona = str(updates["persona"] or "").strip()[:MAX_BOT_PERSONA_CHARS]
            if "pinned" in updates:
                want_pin = bool(updates["pinned"])
                if want_pin:
                    for b in bots:
                        b.pinned = False
                target.pinned = want_pin
            if "receives_push" in updates:
                target.receives_push = bool(updates["receives_push"])
            if "preferred_profile" in updates:
                target.preferred_profile = str(updates["preferred_profile"] or "").strip()[:64]
            if "preferred_model" in updates:
                target.preferred_model = str(updates["preferred_model"] or "").strip()[:128]

            self._save(user, bots)
            return target

    def delete_bot(self, bot_id: str) -> None:
        with self._lock:
            user, bots = self.load()
            if len(bots) <= 1:
                raise ValueError("Cannot delete the last remaining Bot.")
            kept = [b for b in bots if b.id != bot_id]
            if len(kept) == len(bots):
                raise KeyError(f"Bot not found: {bot_id}")
            self._save(user, kept)

    def reset_bot_session(self, bot_id: str) -> BotProfile:
        with self._lock:
            user, bots = self.load()
            target = next((b for b in bots if b.id == bot_id), None)
            if target is None:
                raise KeyError(f"Bot not found: {bot_id}")
            rec = self.session_store.create_session(cwd=self.cwd, title=target.name)
            target.session_id = rec.id
            self._save(user, bots)
            return target

    def update_user_profile(
        self,
        *,
        name: str | None = None,
        avatar_artifact_id: str | None = None,
        avatar_color: str | None = None,
    ) -> UserProfile:
        with self._lock:
            user, bots = self.load()
            if name is not None:
                clean = name.strip()[:48]
                if not clean:
                    raise ValueError("User name cannot be empty.")
                user.name = clean
            if avatar_artifact_id is not None:
                user.avatar_artifact_id = validate_avatar_artifact_id(avatar_artifact_id)
            if avatar_color is not None and avatar_color.strip():
                user.avatar_color = avatar_color.strip()[:24]
            self._save(user, bots)
            return user

    def append_push_to_bot(
        self,
        title: str,
        body: str,
        *,
        artifact_ids: list[str] | tuple[str, ...] = (),
        bot_id: str = "",
    ) -> str:
        """Deliver a background notification/digest into the push Bot's durable IM stream."""
        with self._lock:
            user, bots = self.load()
            target: BotProfile | None = None
            if bot_id:
                target = next((b for b in bots if b.id == bot_id), None)
            else:
                target = next((b for b in bots if b.receives_push), None) or (bots[0] if bots else None)
            if target is None:
                return ""
            prev_session_id = target.session_id
            self._ensure_bot_session(target)
            if target.session_id != prev_session_id:
                self._save(user, bots)
            lines = [f"**{title.strip()}**"]
            if body.strip():
                lines.append("")
                lines.append(body.strip())
            if artifact_ids:
                lines.append("")
                lines.append("附件：" + " ".join(f"`{aid}`" for aid in artifact_ids))
            msg = AssistantMessage.text("\n".join(lines))
            self.session_store.append_messages(target.session_id, [msg])
            return target.id
