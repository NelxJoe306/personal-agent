from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..daemon.wakeup import WakeupCoordinator
from ..feeds import (
    FEED_PRESET_TEMPLATES,
    FeedSourceConfig,
    FeedsStore,
    delete_feed_source,
    load_feeds_config,
    slugify_source_id,
    sync_all_feeds,
    update_feeds_settings,
    upsert_feed_source,
)
from ..runtime import AgentRuntime
from .serializers import _json_error, _parse_int_param, _read_json_object


def _build_feeds_snapshot(
    runtime: AgentRuntime,
    feeds_store: FeedsStore,
    wakeup: WakeupCoordinator,
    *,
    recent_limit: int = 20,
) -> dict[str, Any]:
    cfg = load_feeds_config(runtime.paths.feeds_config_path)
    sync_states = feeds_store.list_sync_states()
    recent_items = feeds_store.list_recent_items(limit=recent_limit)

    sources_payload: list[dict[str, Any]] = []
    for src in cfg.sources:
        st = sync_states.get(src.id)
        sources_payload.append(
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

    return {
        "config_path": str(runtime.paths.feeds_config_path),
        "daily_brief_enabled": cfg.daily_brief_enabled,
        "cooldown_minutes": cfg.cooldown_minutes,
        "wakeup": wakeup.status_snapshot(),
        "sources": sources_payload,
        "recent_items": [it.to_dict() for it in recent_items],
        "presets": list(FEED_PRESET_TEMPLATES),
    }


def build_feeds_and_lifecycle_routes(
    *,
    runtime: AgentRuntime,
    feeds_store: FeedsStore,
    wakeup: WakeupCoordinator,
    require_auth: Callable[[Request], JSONResponse | None],
) -> list[Route]:
    """Routes for system wakeup/daily-briefing lifecycle and Tier-1 RSS/Atom/GitHub feeds management."""

    async def api_lifecycle_wakeup(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        reason = str(body.get("reason", "app_start")).strip() or "app_start"
        raw_force = body.get("force", False)
        if not isinstance(raw_force, bool):
            return _json_error(400, "force must be a boolean.", code="bad_request")
        try:
            result = await wakeup.handle_wakeup(reason=reason, force=raw_force)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse(result.to_dict())

    async def api_get_feeds(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            limit = _parse_int_param(request, "limit", 20, min_val=1, max_val=100)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        snap = await asyncio.to_thread(_build_feeds_snapshot, runtime, feeds_store, wakeup, recent_limit=limit)
        return JSONResponse(snap)

    async def api_upsert_feed_source(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        raw_name = str(body.get("name", "")).strip()
        raw_url = str(body.get("url", "")).strip()
        raw_kind = str(body.get("kind", "rss")).strip().lower() or "rss"
        raw_id = str(body.get("id", "")).strip().lower()
        if not raw_id:
            seed = raw_name or raw_url
            if not seed:
                return _json_error(400, "Feed source requires name or url.", code="bad_request")
            try:
                raw_id = slugify_source_id(seed)
            except ValueError as exc:
                return _json_error(400, str(exc), code="bad_request")
        if not raw_name:
            raw_name = raw_id
        payload: dict[str, Any] = {
            "id": raw_id,
            "name": raw_name,
            "kind": raw_kind,
            "url": raw_url,
            "enabled": bool(body.get("enabled", True)),
            "max_items": body.get("max_items", 10),
            "tags": body.get("tags", []),
        }
        try:
            src = FeedSourceConfig.model_validate(payload)
        except Exception as exc:
            return _json_error(400, str(exc), code="bad_request")
        await asyncio.to_thread(upsert_feed_source, runtime.paths.feeds_config_path, src)
        snap = await asyncio.to_thread(_build_feeds_snapshot, runtime, feeds_store, wakeup)
        return JSONResponse({"source": src.model_dump(mode="json"), **snap})

    async def api_delete_feed_source(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        source_id = str(request.path_params.get("source_id", "")).strip().lower()
        if not source_id:
            return _json_error(400, "source_id is required.", code="bad_request")
        _cfg, deleted = await asyncio.to_thread(delete_feed_source, runtime.paths.feeds_config_path, source_id)
        if not deleted:
            return _json_error(404, f"Feed source not found: {source_id}", code="not_found")
        await asyncio.to_thread(feeds_store.delete_source_data, source_id)
        snap = await asyncio.to_thread(_build_feeds_snapshot, runtime, feeds_store, wakeup)
        return JSONResponse({"deleted": source_id, **snap})

    async def api_patch_feeds_settings(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        daily_val = body.get("daily_brief_enabled", None)
        if daily_val is not None and not isinstance(daily_val, bool):
            return _json_error(400, "daily_brief_enabled must be a boolean.", code="bad_request")
        cooldown_val = body.get("cooldown_minutes", None)
        try:
            await asyncio.to_thread(
                update_feeds_settings,
                runtime.paths.feeds_config_path,
                daily_brief_enabled=daily_val,
                cooldown_minutes=cooldown_val,
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        snap = await asyncio.to_thread(_build_feeds_snapshot, runtime, feeds_store, wakeup)
        return JSONResponse(snap)

    async def api_sync_feeds(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        cfg = await asyncio.to_thread(load_feeds_config, runtime.paths.feeds_config_path)
        summary = await sync_all_feeds(
            cfg,
            feeds_store,
            transport=runtime._web_transport,
            dns_resolver=runtime._web_dns_resolver,
        )
        snap = await asyncio.to_thread(_build_feeds_snapshot, runtime, feeds_store, wakeup)
        return JSONResponse(
            {
                "sources_checked": summary.sources_checked,
                "new_items_count": len(summary.new_items),
                "new_items": [it.to_dict() for it in summary.new_items],
                "errors": dict(summary.errors),
                **snap,
            }
        )

    return [
        Route("/api/lifecycle/wakeup", api_lifecycle_wakeup, methods=["POST"]),
        Route("/api/feeds", api_get_feeds, methods=["GET"]),
        Route("/api/feeds/sources", api_upsert_feed_source, methods=["POST"]),
        Route("/api/feeds/sources/{source_id}", api_delete_feed_source, methods=["DELETE"]),
        Route("/api/feeds/settings", api_patch_feeds_settings, methods=["PATCH"]),
        Route("/api/feeds/sync", api_sync_feeds, methods=["POST"]),
    ]
