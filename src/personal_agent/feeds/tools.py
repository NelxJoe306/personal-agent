from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from pi_python import tool

from ..permissions import PermissionGate
from ..web_tools import DnsResolver
from .fetcher import sync_all_feeds
from .models import (
    FEED_PRESET_TEMPLATES,
    FeedSourceConfig,
    delete_feed_source,
    load_feeds_config,
    slugify_source_id,
    update_feeds_settings,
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
) -> list[Any]:
    """Create the `manage_feeds` built-in tool so Piro-bot can manage Tier-1 RSS/Atom/GitHub subscriptions directly."""

    @tool
    async def manage_feeds(
        action: str,
        name: str = "",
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
        """Manage Tier-1 RSS/Atom/GitHub Releases/JSON Feed subscriptions and wakeup briefing settings.

        Args:
            action: One of:
                - "list": List configured feed sources, sync status, wakeup settings, presets, and recent cached items.
                - "add": Add or update a feed source (requires `url`, plus optional `name`, `kind`="rss"|"github_releases"|"json_feed", `source_id`, `enabled`, `max_items`, comma-separated `tags`). For GitHub Releases, pass `kind="github_releases"` and `url="owner/repo"`.
                - "remove": Delete a feed source and its cached items (requires `source_id`).
                - "toggle": Enable or disable a feed source (requires `source_id`; optional `enabled` bool, defaults to flipping current state).
                - "settings": Update `daily_brief_enabled` (bool) and/or `cooldown_minutes` (int 5..720).
                - "sync": Immediately sync all enabled Tier-1 feeds and return newly fetched items and any per-source errors.
            name: Human-readable feed name (for "add").
            url: Public http(s) feed URL, or "owner/repo" when kind="github_releases" (for "add").
            kind: "rss" (RSS 2.0 / Atom 1.0), "github_releases", or "json_feed" (for "add").
            source_id: Explicit slug ID (optional for "add", required for "remove"/"toggle").
            enabled: Whether the source is enabled (optional for "add"/"toggle").
            max_items: Maximum items to retain per sync (1..30, default 10, for "add").
            tags: Optional comma-separated tags (for "add").
            daily_brief_enabled: Enable/disable automatic daily-first-open briefing (for "settings").
            cooldown_minutes: Reconnect delta check cooldown in minutes, 5..720 (for "settings").
            limit: Max recent items to include in "list" output (1..50, default 15).
        """
        act = action.strip().lower()
        if act not in {"list", "add", "remove", "toggle", "settings", "sync"}:
            raise ValueError(
                f"Unsupported action '{action}'. Use one of: list, add, remove, toggle, settings, sync."
            )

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
            summary = await sync_all_feeds(
                cfg,
                feeds_store,
                transport=transport,
                dns_resolver=dns_resolver,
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
                {
                    "status": "updated",
                    "source": updated_src.model_dump(mode="json"),
                },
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
