from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from pi_python import tool

from ..permissions import PermissionGate
from ..web_tools import DnsResolver
from .fetcher import sync_all_feeds
from .models import (
    FEED_PRESET_TEMPLATES,
    BriefingJobConfig,
    FeedSourceConfig,
    delete_briefing_job,
    delete_feed_source,
    load_feeds_config,
    slugify_source_id,
    update_feeds_settings,
    upsert_briefing_job,
    upsert_feed_source,
)
from .store import FeedsStore


def create_feeds_tools(
    *,
    feeds_config_path: Path,
    feeds_store: FeedsStore,
    permission_gate: PermissionGate | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
    allow_fake_ip: bool | Callable[[], bool | None] | None = None,
    trigger_briefing_fn: Callable[[BriefingJobConfig], dict[str, Any]] | None = None,
    on_briefing_deleted: Callable[[str], None] | None = None,
) -> list[Any]:
    """Create `manage_feeds` so Piro-bot can directly manage scheduled briefings (natural-language subscriptions) and Tier-1 RSS feeds."""

    @tool
    async def manage_feeds(
        action: str,
        name: str = "",
        content: str = "",
        schedule_kind: str = "daily",
        time_of_day: str = "08:00",
        weekday: int = 0,
        catch_up_on_wakeup: bool = True,
        delivery_mode: str = "proactive_chat",
        job_id: str = "",
        url: str = "",
        kind: str = "rss",
        source_id: str = "",
        enabled: bool | None = None,
        max_items: int = 10,
        tags: str = "",
        daily_brief_enabled: bool | None = None,
        cooldown_minutes: int | None = None,
        limit: int = 15,
    ) -> str:
        """Manage scheduled briefing subscriptions (natural-language source lists & schedules) and Tier-1 RSS/Atom/GitHub feeds.

        Args:
            action: One of:
                Briefing schedule actions (PRIMARY — supports arbitrary websites, X accounts, GitHub, newsletters, custom rules):
                - "list_briefings": List all scheduled briefing jobs with their full `content`, schedule, and enabled status.
                - "save_briefing": Create or update a scheduled briefing job (requires `name` and `content`; optional `job_id`, `schedule_kind`="daily"|"weekly", `time_of_day`="HH:MM", `weekday`=0..6 where 0=Monday, `delivery_mode`="proactive_chat"|"direct" where "proactive_chat" lets Piro-bot initiate a conversation with memory/context and "direct" pushes verbatim content directly without re-summarizing, `enabled`, `catch_up_on_wakeup`). To edit an existing briefing's sources/accounts/exclusions, read it with `list_briefings` first, update `content`, and pass its `job_id`.
                - "delete_briefing": Delete a scheduled briefing job (requires `job_id`).
                - "toggle_briefing": Enable/disable a scheduled briefing job (requires `job_id`; optional `enabled`).
                - "run_briefing": Trigger an immediate background Worker run for `job_id` and push the result to chat.
                Wakeup & Tier-1 RSS/Atom actions:
                - "list": List both scheduled briefings AND Tier-1 RSS sources, wakeup settings, and recent cached items.
                - "add": Add/update a Tier-1 RSS/Atom/GitHub Releases source (`url`, optional `name`, `kind`, `source_id`, `max_items`, `tags`).
                - "remove": Delete a Tier-1 RSS source (`source_id`).
                - "toggle": Enable/disable a Tier-1 RSS source (`source_id`, optional `enabled`).
                - "settings": Update `daily_brief_enabled` (bool) and/or `cooldown_minutes` (5..720).
                - "sync": Immediately sync all enabled Tier-1 RSS sources.
            name: Briefing name (e.g. "AI 早报") or RSS source name.
            content: Full Markdown instructions/sources/accounts/exclusions/format for `save_briefing`.
            schedule_kind: "daily" or "weekly" (for `save_briefing`).
            time_of_day: Local 24-hour time "HH:MM", e.g. "07:00" or "12:00" (for `save_briefing`).
            weekday: 0=Monday .. 6=Sunday when `schedule_kind="weekly"` (for `save_briefing`).
            catch_up_on_wakeup: If true, missed scheduled runs auto-catch-up once on PC wakeup/startup.
            delivery_mode: "proactive_chat" (Piro-bot initiates chat turn, default) or "direct" (push verbatim content directly).
            job_id: Existing briefing job slug ID (optional for `save_briefing`, required for `delete_briefing`/`toggle_briefing`/`run_briefing`).
            url: Public http(s) RSS/Atom/JSON feed URL or "owner/repo" for `add`.
            kind: "rss", "github_releases", or "json_feed" for `add`.
            source_id: Tier-1 RSS source ID for `add`/`remove`/`toggle`.
            enabled: Optional enable flag.
            max_items: Max items per Tier-1 RSS sync (1..30).
            tags: Comma-separated tags for Tier-1 RSS source.
            daily_brief_enabled: Enable/disable automatic wakeup mail/briefing check.
            cooldown_minutes: Reconnect check cooldown in minutes (5..720).
            limit: Max recent RSS items in `list` output (1..50).
        """
        act = action.strip().lower()
        valid_actions = {
            "list",
            "list_briefings",
            "save_briefing",
            "delete_briefing",
            "toggle_briefing",
            "run_briefing",
            "add",
            "remove",
            "toggle",
            "settings",
            "sync",
        }
        if act not in valid_actions:
            raise ValueError(f"Unsupported action '{action}'. Use one of: {', '.join(sorted(valid_actions))}.")

        if act == "list_briefings":
            if permission_gate is not None:
                await permission_gate.authorize("manage_feeds", "read-only", {"action": "list_briefings"})
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            return json.dumps(
                {
                    "config_path": str(feeds_config_path),
                    "briefings": [j.model_dump(mode="json") for j in cfg.briefings],
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "save_briefing":
            clean_name = name.strip()
            clean_content = content.strip()
            clean_id = job_id.strip().lower()
            if not clean_name:
                raise ValueError("action='save_briefing' requires a non-empty `name`.")
            if not clean_content:
                raise ValueError("action='save_briefing' requires non-empty `content` (sources & rules).")
            if not clean_id:
                clean_id = slugify_source_id(clean_name)
            job = BriefingJobConfig.model_validate(
                {
                    "id": clean_id,
                    "name": clean_name,
                    "schedule_kind": schedule_kind.strip().lower() or "daily",
                    "time_of_day": time_of_day.strip() or "08:00",
                    "weekday": weekday,
                    "enabled": True if enabled is None else bool(enabled),
                    "catch_up_on_wakeup": bool(catch_up_on_wakeup),
                    "delivery_mode": delivery_mode.strip().lower() or "proactive_chat",
                    "content": clean_content,
                }
            )
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "save_briefing", "job_id": job.id, "name": job.name},
                )
            next_cfg = await asyncio.to_thread(upsert_briefing_job, feeds_config_path, job)
            return json.dumps(
                {
                    "status": "saved",
                    "briefing": job.model_dump(mode="json"),
                    "total_briefings": len(next_cfg.briefings),
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "delete_briefing":
            target_id = (job_id or source_id).strip().lower()
            if not target_id:
                raise ValueError("action='delete_briefing' requires `job_id`.")
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "delete_briefing", "job_id": target_id},
                )
            next_cfg, deleted = await asyncio.to_thread(delete_briefing_job, feeds_config_path, target_id)
            if not deleted:
                raise KeyError(f"Briefing job not found: {target_id}")
            if on_briefing_deleted is not None:
                await asyncio.to_thread(on_briefing_deleted, target_id)
            return json.dumps(
                {"status": "deleted", "job_id": target_id, "total_briefings": len(next_cfg.briefings)},
                ensure_ascii=False,
                indent=2,
            )

        if act == "toggle_briefing":
            target_id = (job_id or source_id).strip().lower()
            if not target_id:
                raise ValueError("action='toggle_briefing' requires `job_id`.")
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            existing = next((j for j in cfg.briefings if j.id == target_id), None)
            if existing is None:
                raise KeyError(f"Briefing job not found: {target_id}")
            new_enabled = (not existing.enabled) if enabled is None else bool(enabled)
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "toggle_briefing", "job_id": target_id, "enabled": new_enabled},
                )
            updated_job = existing.model_copy(update={"enabled": new_enabled})
            await asyncio.to_thread(upsert_briefing_job, feeds_config_path, updated_job)
            return json.dumps(
                {"status": "updated", "briefing": updated_job.model_dump(mode="json")},
                ensure_ascii=False,
                indent=2,
            )

        if act == "run_briefing":
            target_id = (job_id or source_id).strip().lower()
            if not target_id:
                raise ValueError("action='run_briefing' requires `job_id`.")
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            existing = next((j for j in cfg.briefings if j.id == target_id), None)
            if existing is None:
                raise KeyError(f"Briefing job not found: {target_id}")
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "web-fetch",
                    {"action": "run_briefing", "job_id": target_id},
                )
            if trigger_briefing_fn is None:
                return json.dumps(
                    {
                        "status": "unavailable",
                        "message": "Background briefing scheduler is only active in Desktop / --serve mode. "
                        "You can execute this briefing directly now via run_worker using its `content`.",
                        "briefing": existing.model_dump(mode="json"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            res = trigger_briefing_fn(existing)
            return json.dumps(res, ensure_ascii=False, indent=2)

        if act == "list":
            if permission_gate is not None:
                await permission_gate.authorize("manage_feeds", "read-only", {"action": "list"})
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            states = await asyncio.to_thread(feeds_store.list_sync_states)
            cap = max(1, min(limit, 50))
            recent = await asyncio.to_thread(feeds_store.list_recent_items, limit=cap)
            sources_out = []
            for src in cfg.sources:
                st = states.get(src.id)
                sources_out.append(
                    {
                        "id": src.id,
                        "name": src.name,
                        "kind": src.kind,
                        "url": src.url,
                        "enabled": src.enabled,
                        "max_items": src.max_items,
                        "tags": list(src.tags),
                        "last_synced_at": st.last_synced_at if st else "",
                        "last_error": st.last_error if st else "",
                        "item_count": st.item_count if st else 0,
                    }
                )
            return json.dumps(
                {
                    "config_path": str(feeds_config_path),
                    "daily_brief_enabled": cfg.daily_brief_enabled,
                    "cooldown_minutes": cfg.cooldown_minutes,
                    "briefings": [j.model_dump(mode="json") for j in cfg.briefings],
                    "sources": sources_out,
                    "recent_items": [it.to_dict() for it in recent],
                    "presets": list(FEED_PRESET_TEMPLATES),
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "sync":
            if permission_gate is not None:
                await permission_gate.authorize("manage_feeds", "web-fetch", {"action": "sync"})
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            effective_fake_ip = allow_fake_ip() if callable(allow_fake_ip) else allow_fake_ip
            summary = await sync_all_feeds(
                cfg,
                feeds_store,
                transport=transport,
                dns_resolver=dns_resolver,
                allow_fake_ip=effective_fake_ip,
            )
            return json.dumps(
                {
                    "sources_checked": summary.sources_checked,
                    "new_items_count": len(summary.new_items),
                    "new_items": [it.to_dict() for it in summary.new_items],
                    "errors": dict(summary.errors),
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "add":
            clean_url = url.strip()
            clean_name = name.strip()
            clean_kind = kind.strip().lower() or "rss"
            clean_id = source_id.strip().lower()
            if not clean_url:
                raise ValueError("action='add' requires a non-empty `url` (or 'owner/repo' for github_releases).")
            if not clean_id:
                clean_id = slugify_source_id(clean_name or clean_url)
            if not clean_name:
                clean_name = clean_id
            tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
            src = FeedSourceConfig.model_validate(
                {
                    "id": clean_id,
                    "name": clean_name,
                    "kind": clean_kind,
                    "url": clean_url,
                    "enabled": True if enabled is None else bool(enabled),
                    "max_items": max_items,
                    "tags": tag_list,
                }
            )
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "add", "id": src.id, "url": src.url},
                )
            next_cfg = await asyncio.to_thread(upsert_feed_source, feeds_config_path, src)
            return json.dumps(
                {
                    "status": "saved",
                    "source": src.model_dump(mode="json"),
                    "total_sources": len(next_cfg.sources),
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "remove":
            target_id = source_id.strip().lower()
            if not target_id:
                raise ValueError("action='remove' requires `source_id`.")
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "remove", "source_id": target_id},
                )
            next_cfg, deleted = await asyncio.to_thread(delete_feed_source, feeds_config_path, target_id)
            if not deleted:
                raise KeyError(f"Feed source not found: {target_id}")
            await asyncio.to_thread(feeds_store.delete_source_data, target_id)
            return json.dumps(
                {
                    "status": "deleted",
                    "source_id": target_id,
                    "total_sources": len(next_cfg.sources),
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "toggle":
            target_id = source_id.strip().lower()
            if not target_id:
                raise ValueError("action='toggle' requires `source_id`.")
            cfg = await asyncio.to_thread(load_feeds_config, feeds_config_path)
            existing = next((s for s in cfg.sources if s.id == target_id), None)
            if existing is None:
                raise KeyError(f"Feed source not found: {target_id}")
            new_enabled = (not existing.enabled) if enabled is None else bool(enabled)
            if permission_gate is not None:
                await permission_gate.authorize(
                    "manage_feeds",
                    "workspace-write",
                    {"action": "toggle", "source_id": target_id, "enabled": new_enabled},
                )
            updated_src = existing.model_copy(update={"enabled": new_enabled})
            await asyncio.to_thread(upsert_feed_source, feeds_config_path, updated_src)
            return json.dumps(
                {"status": "updated", "source": updated_src.model_dump(mode="json")},
                ensure_ascii=False,
                indent=2,
            )

        # act == "settings"
        if daily_brief_enabled is None and cooldown_minutes is None:
            raise ValueError("action='settings' requires `daily_brief_enabled` and/or `cooldown_minutes`.")
        if permission_gate is not None:
            await permission_gate.authorize(
                "manage_feeds",
                "workspace-write",
                {
                    "action": "settings",
                    "daily_brief_enabled": daily_brief_enabled,
                    "cooldown_minutes": cooldown_minutes,
                },
            )
        next_cfg = await asyncio.to_thread(
            update_feeds_settings,
            feeds_config_path,
            daily_brief_enabled=daily_brief_enabled,
            cooldown_minutes=cooldown_minutes,
        )
        return json.dumps(
            {
                "status": "updated",
                "daily_brief_enabled": next_cfg.daily_brief_enabled,
                "cooldown_minutes": next_cfg.cooldown_minutes,
            },
            ensure_ascii=False,
            indent=2,
        )

    setattr(manage_feeds, "permission_tier", "workspace-write")
    return [manage_feeds]
