from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..bots import BotStore
from ..documents import IMAGE_SUFFIX_BY_MIME, MAX_IMAGE_BYTES, detect_image_mime
from ..runtime import AgentRuntime
from ..weather import MAX_WEATHER_CITIES, WeatherCityConfig
from .approvals import ApprovalBroker
from .bot_pool import BotPool
from .serializers import (
    MAX_UPLOAD_BODY_BYTES,
    _json_error,
    _read_json_object,
    _serialize_email_summary,
    _serialize_message,
    _serialize_notification,
)


def build_bot_and_home_routes(
    *,
    runtime: AgentRuntime,
    bot_store: BotStore,
    bot_pool: BotPool,
    broker: ApprovalBroker,
    chat_busy: list[bool],
    require_auth: Callable[[Request], JSONResponse | None],
) -> list[Route]:
    """Routes for Bot identities CRUD/activation, user profile/avatars, Home dashboard, and mail sync."""

    async def api_list_bots(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        user, bots = await asyncio.to_thread(bot_store.list_bots_enriched)
        for item in bots:
            slot = bot_pool.slot_for(str(item.get("id", "")))
            item["busy"] = bool(slot and slot.busy)
            item["live_status"] = slot.live_status if slot and slot.busy else ""
        return JSONResponse({"user_profile": user.to_dict(), "bots": bots})

    async def api_create_bot(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
            bot = await asyncio.to_thread(
                bot_store.create_bot,
                name=str(body.get("name", "")),
                tagline=str(body.get("tagline", "")),
                avatar_shape=str(body.get("avatar_shape", "blob")),
                avatar_color=str(body.get("avatar_color", "#3b82f6")),
                persona=str(body.get("persona", "")),
                pinned=bool(body.get("pinned", False)),
                receives_push=bool(body.get("receives_push", False)),
                preferred_profile=str(body.get("preferred_profile", "")),
                preferred_model=str(body.get("preferred_model", "")),
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse({"bot": bot_store.enrich_bot(bot)}, status_code=201)

    async def api_update_bot(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        try:
            body = await _read_json_object(request)
            bot = await asyncio.to_thread(bot_store.update_bot, bot_id, body)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        slot = bot_pool.slot_for(bot_id)
        if slot is not None:
            slot.runtime.set_active_bot_persona(bot.name, bot.persona)
            if "preferred_profile" in body or "preferred_model" in body:
                await bot_pool.sync_slot_config(slot, bot)
        elif bot.session_id == runtime.session.id:
            runtime.set_active_bot_persona(bot.name, bot.persona)
        return JSONResponse({"bot": bot_store.enrich_bot(bot)})

    async def api_delete_bot(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        slot = bot_pool.slot_for(bot_id)
        if (slot is not None and slot.busy) or (slot is None and bot_pool.is_primary_busy()):
            return _json_error(409, "Cannot delete a Bot while a chat turn is running.", code="busy")
        existing = await asyncio.to_thread(bot_store.get_bot, bot_id)
        try:
            await asyncio.to_thread(bot_store.delete_bot, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        await bot_pool.drop_slot(bot_id)
        if existing is not None and existing.session_id == runtime.session.id:
            runtime.set_active_bot_persona("", "")
        return JSONResponse({"deleted": bot_id})

    async def api_activate_bot(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        bot = await asyncio.to_thread(bot_store.get_bot, bot_id)
        if bot is None:
            return _json_error(404, f"Bot not found: {bot_id}", code="not_found")
        slot = await bot_pool.ensure_slot(bot)
        async with slot.send_lock:
            if not slot.busy and not slot.runtime._prompt_running and not (slot.runtime is runtime and chat_busy[0]):
                if slot.runtime.session.id != bot.session_id:
                    try:
                        await slot.runtime.resume_session(bot.session_id, restore_model=False)
                    except KeyError:
                        bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
                        await slot.runtime.resume_session(bot.session_id, restore_model=False)
                await bot_pool.sync_slot_config(slot, bot)
        msgs_with_ids = await asyncio.to_thread(runtime.store.load_messages_with_ids, bot.session_id)
        telemetry_map = await asyncio.to_thread(runtime.store.list_turn_telemetry, bot.session_id)
        enriched_bot = bot_store.enrich_bot(bot)
        enriched_bot["busy"] = slot.busy
        enriched_bot["live_status"] = slot.live_status if slot.busy else ""
        return JSONResponse(
            {
                "bot": enriched_bot,
                "context_window": slot.runtime.harness.context_window,
                "busy": slot.busy,
                "active_turn_id": slot.active_turn_id,
                "live_status": slot.live_status if slot.busy else "",
                "messages": [
                    _serialize_message(m, message_id=mid, telemetry=telemetry_map.get(mid))
                    for mid, m in msgs_with_ids[-200:]
                ],
            }
        )

    async def api_reset_bot(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        bot_id = request.path_params["bot_id"]
        slot = bot_pool.slot_for(bot_id)
        if slot is not None:
            async with slot.send_lock:
                if slot.busy or slot.runtime._prompt_running or (slot.runtime is runtime and chat_busy[0]):
                    return _json_error(409, "Cannot reset Bot while a chat turn is running.", code="busy")
                try:
                    bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
                except KeyError as exc:
                    return _json_error(404, str(exc), code="not_found")
                await slot.runtime.resume_session(bot.session_id, restore_model=False)
                slot.runtime.set_active_bot_persona(bot.name, bot.persona)
            return JSONResponse({"bot": bot_store.enrich_bot(bot)})

        # Un-activated Bot (no slot yet): reset only its stored session record without hijacking primary runtime.
        try:
            bot = await asyncio.to_thread(bot_store.reset_bot_session, bot_id)
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse({"bot": bot_store.enrich_bot(bot)})

    async def api_get_profile(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        user, _ = await asyncio.to_thread(bot_store.load)
        return JSONResponse({"user_profile": user.to_dict()})

    async def api_update_profile(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
            user = await asyncio.to_thread(
                bot_store.update_user_profile,
                name=str(body["name"]) if "name" in body else None,
                avatar_artifact_id=str(body["avatar_artifact_id"]) if "avatar_artifact_id" in body else None,
                avatar_color=str(body["avatar_color"]) if "avatar_color" in body else None,
            )
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        return JSONResponse({"user_profile": user.to_dict()})

    async def api_upload_avatar(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_UPLOAD_BODY_BYTES:
                return _json_error(413, "Avatar upload exceeds maximum allowed size.", code="payload_too_large")
        try:
            body = json.loads(bytes(buf).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_error(400, f"Invalid JSON body: {exc}", code="bad_request")
        if not isinstance(body, dict):
            return _json_error(400, "JSON body must be an object.", code="bad_request")
        b64_data = str(body.get("content_base64", "")).strip()
        if not b64_data:
            return _json_error(400, "content_base64 is required.", code="bad_request")
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, ValueError):
            return _json_error(400, "Invalid base64 image data.", code="bad_request")
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            return _json_error(413, f"Avatar image exceeds {MAX_IMAGE_BYTES} bytes.", code="payload_too_large")
        mime = detect_image_mime(raw_bytes)
        if mime is None:
            return _json_error(400, "Avatar must be a valid PNG, JPEG, WebP, or GIF image.", code="bad_request")
        stored = await asyncio.to_thread(
            runtime.blobs.put_bytes,
            raw_bytes,
            namespace="avatars",
            suffix=IMAGE_SUFFIX_BY_MIME[mime],
        )
        target = str(body.get("target", "user")).strip() or "user"
        if target == "user":
            user = await asyncio.to_thread(bot_store.update_user_profile, avatar_artifact_id=stored.artifact_id)
            return JSONResponse({"artifact_id": stored.artifact_id, "user_profile": user.to_dict()}, status_code=201)
        try:
            bot = await asyncio.to_thread(bot_store.update_bot, target, {"avatar_artifact_id": stored.artifact_id})
        except KeyError as exc:
            return _json_error(404, str(exc), code="not_found")
        return JSONResponse({"artifact_id": stored.artifact_id, "bot": bot_store.enrich_bot(bot)}, status_code=201)

    async def api_home_dashboard(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        user, _ = await asyncio.to_thread(bot_store.load)
        recent_emails_raw = await asyncio.to_thread(runtime.mail_store.search_messages, "", limit=5)
        notifs = await asyncio.to_thread(runtime.daemon_store.list_notifications, limit=10)
        counts = await asyncio.to_thread(runtime.daemon_store.summary_counts)
        weather_cities = list(getattr(runtime.config, "weather_cities", []))
        weather_snaps: list[dict[str, Any]] = []
        if weather_cities:
            try:
                snaps = await asyncio.wait_for(
                    runtime.weather_service.fetch_cities(weather_cities, timeout=4.0),
                    timeout=4.5,
                )
                weather_snaps = [s.to_dict() for s in snaps]
            except Exception:
                weather_snaps = []
        return JSONResponse(
            {
                "workspace": str(runtime.cwd),
                "user_profile": user.to_dict(),
                "mail_configured": bool(runtime.mail_config.accounts),
                "recent_emails": [_serialize_email_summary(m) for m in recent_emails_raw],
                "notifications": [_serialize_notification(n) for n in notifs],
                "unread_notifications": int(counts.get("unread_notifications", 0)),
                "pending_approvals": len(broker.list_pending()),
                "browser": runtime.probe_browser_status().to_dict(),
                "weather_cities": [c.to_dict() for c in weather_cities],
                "weather": weather_snaps,
            }
        )

    async def api_get_weather(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        force_refresh = request.query_params.get("refresh", "").lower() in {"1", "true", "yes"}
        cities = list(getattr(runtime.config, "weather_cities", []))
        snaps = await runtime.weather_service.fetch_cities(cities, force_refresh=force_refresh)
        return JSONResponse(
            {
                "max_cities": MAX_WEATHER_CITIES,
                "cities": [c.to_dict() for c in cities],
                "snapshots": [s.to_dict() for s in snaps],
            }
        )

    async def api_update_weather_cities(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        try:
            body = await _read_json_object(request)
        except ValueError as exc:
            return _json_error(400, str(exc), code="bad_request")
        action = str(body.get("action", "add")).strip().lower()
        current = list(getattr(runtime.config, "weather_cities", []))

        try:
            if action == "add":
                city_name = str(body.get("city", "")).strip()
                if not city_name:
                    return _json_error(400, "city cannot be empty.", code="bad_request")
                resolved = await runtime.weather_service.geocode_city(city_name)
                deduped = [c for c in current if c.name.lower() != resolved.name.lower()]
                if len(deduped) < MAX_WEATHER_CITIES:
                    next_cities = [*deduped, resolved]
                else:
                    next_cities = [deduped[0], resolved]
            elif action == "set_location":
                raw_lat = body.get("latitude")
                raw_lon = body.get("longitude")
                if isinstance(raw_lat, bool) or isinstance(raw_lon, bool) or raw_lat is None or raw_lon is None:
                    return _json_error(400, "latitude and longitude are required numbers.", code="bad_request")
                lat = float(raw_lat)
                lon = float(raw_lon)
                given_name = str(body.get("name", "")).strip()
                loc_name = given_name or await runtime.weather_service.reverse_geocode(lat, lon)
                loc_cfg = WeatherCityConfig(
                    name=loc_name,
                    latitude=lat,
                    longitude=lon,
                    timezone="auto",
                    is_current_location=True,
                )
                others = [
                    c for c in current if not c.is_current_location and c.name.lower() != loc_cfg.name.lower()
                ]
                next_cities = [loc_cfg, *others][:MAX_WEATHER_CITIES]
            elif action == "remove":
                if "index" in body and body["index"] is not None:
                    raw_idx = body["index"]
                    if isinstance(raw_idx, bool):
                        return _json_error(400, "index must be an integer.", code="bad_request")
                    idx = int(raw_idx)
                    if idx < 0 or idx >= len(current):
                        return _json_error(404, f"City index out of range: {idx}", code="not_found")
                    next_cities = [c for i, c in enumerate(current) if i != idx]
                else:
                    target_name = str(body.get("name", "")).strip().lower()
                    if not target_name:
                        return _json_error(400, "index or name is required.", code="bad_request")
                    next_cities = [c for c in current if c.name.lower() != target_name]
            elif action == "replace":
                raw_cities = body.get("cities")
                if not isinstance(raw_cities, list):
                    return _json_error(400, "cities must be a list.", code="bad_request")
                parsed: list[WeatherCityConfig] = []
                for item in raw_cities[:MAX_WEATHER_CITIES]:
                    if isinstance(item, str) and item.strip():
                        parsed.append(await runtime.weather_service.geocode_city(item.strip()))
                    else:
                        cfg_item = WeatherCityConfig.from_dict(item)
                        if cfg_item is not None:
                            parsed.append(cfg_item)
                next_cities = parsed
            else:
                return _json_error(400, f"Unsupported action: {action}", code="bad_request")
        except LookupError as exc:
            return _json_error(404, str(exc), code="not_found")
        except (ValueError, TypeError) as exc:
            return _json_error(400, str(exc), code="bad_request")
        except Exception as exc:
            return _json_error(502, f"天气或城市定位查询失败：{exc}", code="weather_error")

        persisted = runtime.set_weather_cities(next_cities, persist=True)
        await bot_pool.sync_all_idle()
        snaps = await runtime.weather_service.fetch_cities(persisted, force_refresh=True)
        return JSONResponse(
            {
                "max_cities": MAX_WEATHER_CITIES,
                "cities": [c.to_dict() for c in persisted],
                "snapshots": [s.to_dict() for s in snaps],
            }
        )

    async def api_mail_sync_now(request: Request) -> JSONResponse:
        if err := require_auth(request):
            return err
        adapters = runtime.get_mail_adapters()
        synced_total = 0
        errors: list[str] = []
        for aid, ad in adapters.items():
            if getattr(getattr(ad, "account", None), "adapter", "") != "imap_smtp":
                continue
            try:
                new_msgs = await asyncio.wait_for(ad.sync_and_enqueue(runtime.mail_store, None), timeout=15.0)
                synced_total += len(new_msgs)
            except Exception as exc:
                errors.append(f"{aid}: {type(exc).__name__}: {exc}")
        recent = await asyncio.to_thread(runtime.mail_store.search_messages, "", limit=5)
        return JSONResponse(
            {
                "synced_count": synced_total,
                "errors": errors,
                "recent_emails": [_serialize_email_summary(m) for m in recent],
            }
        )

    return [
        Route("/api/home", api_home_dashboard, methods=["GET"]),
        Route("/api/weather", api_get_weather, methods=["GET"]),
        Route("/api/weather/cities", api_update_weather_cities, methods=["POST"]),
        Route("/api/mail/sync", api_mail_sync_now, methods=["POST"]),
        Route("/api/bots", api_list_bots, methods=["GET"]),
        Route("/api/bots", api_create_bot, methods=["POST"]),
        Route("/api/bots/{bot_id}", api_update_bot, methods=["PATCH"]),
        Route("/api/bots/{bot_id}", api_delete_bot, methods=["DELETE"]),
        Route("/api/bots/{bot_id}/activate", api_activate_bot, methods=["POST"]),
        Route("/api/bots/{bot_id}/reset", api_reset_bot, methods=["POST"]),
        Route("/api/profile", api_get_profile, methods=["GET"]),
        Route("/api/profile", api_update_profile, methods=["PATCH"]),
        Route("/api/profile/avatar", api_upload_avatar, methods=["POST"]),
    ]
