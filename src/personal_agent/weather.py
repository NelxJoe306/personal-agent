from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from pi_python import tool

from .permissions import PermissionGate
from .web_tools import (
    USER_AGENT,
    DnsResolver,
    _PinnedAsyncHTTPTransport,
    _PinnedDnsBackend,
    validate_public_url,
)

logger = logging.getLogger(__name__)

MAX_WEATHER_CITIES = 2
WEATHER_CACHE_TTL_SECONDS = 1800.0  # 30 minutes
WEATHER_REQUEST_TIMEOUT_SECONDS = 10.0

_OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"

# WMO Weather interpretation codes -> (Chinese label, icon key)
_WMO_CODES: dict[int, tuple[str, str]] = {
    0: ("晴", "sun"),
    1: ("大部晴朗", "sun"),
    2: ("多云", "cloud-sun"),
    3: ("阴", "cloud"),
    45: ("雾", "fog"),
    48: ("冻雾", "fog"),
    51: ("毛毛雨", "rain"),
    53: ("小雨", "rain"),
    55: ("中雨", "rain"),
    56: ("冻毛毛雨", "rain"),
    57: ("冻雨", "rain"),
    61: ("小雨", "rain"),
    63: ("中雨", "rain"),
    65: ("大雨", "rain"),
    66: ("轻冻雨", "rain"),
    67: ("强冻雨", "rain"),
    71: ("小雪", "snow"),
    73: ("中雪", "snow"),
    75: ("大雪", "snow"),
    77: ("雪粒", "snow"),
    80: ("阵雨", "rain"),
    81: ("较强阵雨", "rain"),
    82: ("暴雨", "rain"),
    85: ("阵雪", "snow"),
    86: ("强阵雪", "snow"),
    95: ("雷阵雨", "storm"),
    96: ("雷阵雨伴冰雹", "storm"),
    99: ("强雷阵雨伴冰雹", "storm"),
}


@dataclass(slots=True)
class WeatherCityConfig:
    name: str
    latitude: float
    longitude: float
    timezone: str = "auto"
    is_current_location: bool = False

    def __post_init__(self) -> None:
        self.name = " ".join(str(self.name or "").split()).strip()[:64] or "当前位置"
        self.latitude = round(float(self.latitude), 4)
        self.longitude = round(float(self.longitude), 4)
        if not math.isfinite(self.latitude) or not (-90.0 <= self.latitude <= 90.0):
            raise ValueError(f"Invalid latitude: {self.latitude}")
        if not math.isfinite(self.longitude) or not (-180.0 <= self.longitude <= 180.0):
            raise ValueError(f"Invalid longitude: {self.longitude}")
        self.timezone = str(self.timezone or "auto").strip()[:64] or "auto"
        self.is_current_location = bool(self.is_current_location)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> WeatherCityConfig | None:
        if not isinstance(raw, dict):
            return None
        try:
            lat = float(raw["latitude"])
            lon = float(raw["longitude"])
        except (KeyError, TypeError, ValueError):
            return None
        try:
            return cls(
                name=str(raw.get("name", "")).strip() or "当前位置",
                latitude=lat,
                longitude=lon,
                timezone=str(raw.get("timezone", "auto") or "auto"),
                is_current_location=bool(raw.get("is_current_location", False)),
            )
        except ValueError:
            return None


@dataclass(slots=True)
class WeatherSnapshot:
    city: str
    latitude: float
    longitude: float
    is_current_location: bool
    temperature_c: float | None
    apparent_c: float | None
    temp_min_c: float | None
    temp_max_c: float | None
    weather_code: int
    condition: str
    icon: str
    precip_prob: int | None
    wind_kmh: float | None
    humidity: int | None
    advice: str
    fetched_at: float
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "city": self.city,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "is_current_location": self.is_current_location,
            "temperature_c": self.temperature_c,
            "apparent_c": self.apparent_c,
            "temp_min_c": self.temp_min_c,
            "temp_max_c": self.temp_max_c,
            "weather_code": self.weather_code,
            "condition": self.condition,
            "icon": self.icon,
            "precip_prob": self.precip_prob,
            "wind_kmh": self.wind_kmh,
            "humidity": self.humidity,
            "advice": self.advice,
            "fetched_at": int(self.fetched_at),
            "error": self.error,
        }

    def short_summary(self) -> str:
        if self.error:
            return f"{self.city}：天气获取失败"
        t_part = f"{round(self.temperature_c)}°C" if self.temperature_c is not None else ""
        range_part = (
            f"（{round(self.temp_min_c)}°~{round(self.temp_max_c)}°）"
            if self.temp_min_c is not None and self.temp_max_c is not None
            else ""
        )
        tip = f"，{self.advice}" if self.advice else ""
        return f"{self.city} {self.condition} {t_part}{range_part}{tip}".strip()


def _describe_wmo(code: int) -> tuple[str, str]:
    return _WMO_CODES.get(code, ("多云", "cloud-sun"))


def _build_weather_advice(
    *,
    code: int,
    temp_c: float | None,
    temp_min_c: float | None,
    temp_max_c: float | None,
    precip_prob: int | None,
    wind_kmh: float | None,
) -> str:
    if code >= 95:
        return "有雷雨天气，注意避雨防雷"
    if code in {71, 73, 75, 77, 85, 86}:
        return "有降雪，注意保暖和路面湿滑"
    if code in {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}:
        return "有降雨，出门记得带伞"
    if precip_prob is not None and precip_prob >= 50:
        return f"降水概率 {precip_prob}%，建议带伞"
    if temp_c is not None and temp_c >= 33:
        return "气温较高，注意防晒补水"
    if temp_c is not None and temp_c <= 2:
        return "气温偏冷，注意防寒保暖"
    if wind_kmh is not None and wind_kmh >= 35:
        return "风力较大，外出注意防风"
    if temp_min_c is not None and temp_max_c is not None and (temp_max_c - temp_min_c) >= 12:
        return "昼夜温差较大，注意添减衣物"
    return "体感舒适"


class WeatherService:
    """SSRF-safe Open-Meteo weather & geocoding service with 30-minute TTL caching (supports up to 2 cities)."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: DnsResolver | None = None,
        allow_fake_ip: bool | Callable[[], bool | None] | None = None,
        cache_ttl_seconds: float = WEATHER_CACHE_TTL_SECONDS,
    ) -> None:
        self._transport = transport
        self._dns_resolver = dns_resolver
        self._allow_fake_ip = allow_fake_ip
        self._cache_ttl = max(10.0, float(cache_ttl_seconds))
        self._cache: dict[tuple[float, float], tuple[float, WeatherSnapshot]] = {}

    def _effective_fake_ip(self) -> bool | None:
        return self._allow_fake_ip() if callable(self._allow_fake_ip) else self._allow_fake_ip

    async def _http_get_json(self, url: str, *, timeout: float = WEATHER_REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
        # Hardcoded official weather/geocoding hosts are not user-controlled URLs; permit Clash/Mihomo
        # TUN fake-ip (198.18.0.0/15) by default while still blocking loopback/RFC1918/link-local IPs.
        configured_fake_ip = self._effective_fake_ip()
        effective_fake_ip = True if configured_fake_ip is None else configured_fake_ip
        validated = await validate_public_url(
            url,
            dns_resolver=self._dns_resolver,
            allow_fake_ip=effective_fake_ip,
        )
        if self._transport is not None:
            active_transport: httpx.AsyncBaseTransport = self._transport
        else:
            pinned = _PinnedDnsBackend()
            pinned.set_pin(validated.host, validated.port, validated.ips)
            active_transport = _PinnedAsyncHTTPTransport(pinned)

        async with httpx.AsyncClient(
            transport=active_transport,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            resp = await client.get(validated.url)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected non-object JSON response from weather endpoint.")
            return data

    async def geocode_city(self, city_query: str) -> WeatherCityConfig:
        clean = " ".join(city_query.split()).strip()
        if not clean:
            raise ValueError("城市名称不能为空。")
        qs = urlencode({"name": clean, "count": 5, "language": "zh", "format": "json"})
        data = await self._http_get_json(f"{_OPEN_METEO_GEOCODE_URL}?{qs}")
        results = data.get("results")
        if not isinstance(results, list) or not results:
            raise LookupError(f"未找到城市「{clean}」，请检查拼写或改用标准城市名（如 北京 / 上海 / Tokyo）。")
        top = results[0]
        name = str(top.get("name") or clean).strip()
        lat = float(top["latitude"])
        lon = float(top["longitude"])
        tz = str(top.get("timezone") or "auto").strip() or "auto"
        return WeatherCityConfig(name=name, latitude=lat, longitude=lon, timezone=tz, is_current_location=False)

    async def reverse_geocode(self, latitude: float, longitude: float) -> str:
        """Best-effort reverse geocoding of GPS coordinates to a readable city name (falls back to '当前位置')."""
        qs = urlencode(
            {
                "lat": f"{latitude:.4f}",
                "lon": f"{longitude:.4f}",
                "format": "json",
                "accept-language": "zh-CN",
                "zoom": 10,
            }
        )
        try:
            data = await self._http_get_json(f"{_NOMINATIM_REVERSE_URL}?{qs}", timeout=5.0)
            addr = data.get("address")
            if isinstance(addr, dict):
                for key in ("city", "town", "municipality", "county", "state", "suburb", "district"):
                    val = str(addr.get(key) or "").strip()
                    if val:
                        # Trim common Chinese administrative suffix only if long
                        return val[:32]
            disp = str(data.get("name") or "").strip()
            if disp:
                return disp[:32]
        except Exception:
            logger.debug("Reverse geocoding failed; falling back to generic label", exc_info=True)
        return "当前位置"

    async def fetch_city(
        self,
        city: WeatherCityConfig,
        *,
        force_refresh: bool = False,
        timeout: float = WEATHER_REQUEST_TIMEOUT_SECONDS,
    ) -> WeatherSnapshot:
        key = (round(city.latitude, 3), round(city.longitude, 3))
        now_mono = time.monotonic()
        cached = self._cache.get(key)
        if not force_refresh and cached is not None and (now_mono - cached[0]) <= self._cache_ttl:
            snap = cached[1]
            # Keep latest display name & current-location flag
            return WeatherSnapshot(
                city=city.name,
                latitude=city.latitude,
                longitude=city.longitude,
                is_current_location=city.is_current_location,
                temperature_c=snap.temperature_c,
                apparent_c=snap.apparent_c,
                temp_min_c=snap.temp_min_c,
                temp_max_c=snap.temp_max_c,
                weather_code=snap.weather_code,
                condition=snap.condition,
                icon=snap.icon,
                precip_prob=snap.precip_prob,
                wind_kmh=snap.wind_kmh,
                humidity=snap.humidity,
                advice=snap.advice,
                fetched_at=snap.fetched_at,
                error=snap.error,
            )

        qs = urlencode(
            {
                "latitude": f"{city.latitude:.4f}",
                "longitude": f"{city.longitude:.4f}",
                "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": city.timezone or "auto",
                "forecast_days": 1,
            }
        )
        try:
            data = await self._http_get_json(f"{_OPEN_METEO_FORECAST_URL}?{qs}", timeout=timeout)
            cur = data.get("current") if isinstance(data.get("current"), dict) else {}
            daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}

            def _first_float(mapping: dict[str, Any], field: str) -> float | None:
                val = mapping.get(field)
                if isinstance(val, list):
                    val = val[0] if val else None
                try:
                    return round(float(val), 1) if val is not None else None
                except (TypeError, ValueError):
                    return None

            def _first_int(mapping: dict[str, Any], field: str) -> int | None:
                val = mapping.get(field)
                if isinstance(val, list):
                    val = val[0] if val else None
                try:
                    return int(round(float(val))) if val is not None else None
                except (TypeError, ValueError):
                    return None

            temp_c = _first_float(cur, "temperature_2m")
            apparent_c = _first_float(cur, "apparent_temperature")
            wind_kmh = _first_float(cur, "wind_speed_10m")
            humidity = _first_int(cur, "relative_humidity_2m")
            code = _first_int(cur, "weather_code")
            if code is None:
                code = _first_int(daily, "weather_code") or 0
            temp_min = _first_float(daily, "temperature_2m_min")
            temp_max = _first_float(daily, "temperature_2m_max")
            precip_prob = _first_int(daily, "precipitation_probability_max")
            condition, icon = _describe_wmo(code)
            advice = _build_weather_advice(
                code=code,
                temp_c=temp_c,
                temp_min_c=temp_min,
                temp_max_c=temp_max,
                precip_prob=precip_prob,
                wind_kmh=wind_kmh,
            )
            snap = WeatherSnapshot(
                city=city.name,
                latitude=city.latitude,
                longitude=city.longitude,
                is_current_location=city.is_current_location,
                temperature_c=temp_c,
                apparent_c=apparent_c,
                temp_min_c=temp_min,
                temp_max_c=temp_max,
                weather_code=code,
                condition=condition,
                icon=icon,
                precip_prob=precip_prob,
                wind_kmh=wind_kmh,
                humidity=humidity,
                advice=advice,
                fetched_at=time.time(),
            )
            self._cache[key] = (now_mono, snap)
            return snap
        except Exception as exc:
            if cached is not None:
                return cached[1]
            return WeatherSnapshot(
                city=city.name,
                latitude=city.latitude,
                longitude=city.longitude,
                is_current_location=city.is_current_location,
                temperature_c=None,
                apparent_c=None,
                temp_min_c=None,
                temp_max_c=None,
                weather_code=-1,
                condition="暂无数据",
                icon="cloud",
                precip_prob=None,
                wind_kmh=None,
                humidity=None,
                advice="",
                fetched_at=time.time(),
                error=f"{type(exc).__name__}: {exc}",
            )

    async def fetch_cities(
        self,
        cities: list[WeatherCityConfig],
        *,
        force_refresh: bool = False,
        timeout: float = WEATHER_REQUEST_TIMEOUT_SECONDS,
    ) -> list[WeatherSnapshot]:
        if not cities:
            return []
        capped = cities[:MAX_WEATHER_CITIES]
        results = await asyncio.gather(
            *(self.fetch_city(c, force_refresh=force_refresh, timeout=timeout) for c in capped),
            return_exceptions=False,
        )
        return list(results)


def create_weather_tools(
    *,
    weather_service: WeatherService,
    get_cities: Callable[[], list[WeatherCityConfig]],
    save_cities: Callable[[list[WeatherCityConfig]], list[WeatherCityConfig]],
    permission_gate: PermissionGate | None = None,
) -> list[Any]:
    """Create `manage_weather` so Piro-bot can inspect live weather and configure up to 2 Home weather cities directly."""

    @tool
    async def manage_weather(
        action: str = "get",
        city: str = "",
        cities: list[str] | None = None,
        slot: int | None = None,
    ) -> str:
        """Query live weather and manage up to 2 saved Home Dashboard weather cities.

        Args:
            action: One of:
                - "get": Fetch current weather for all saved cities (or an ad-hoc `city` without changing config).
                - "add_city": Geocode `city` and add it (or replace `slot` 1 or 2 when 2 cities are already saved).
                - "set_cities": Replace saved weather cities with 1-2 city names in `cities` (e.g. ["北京", "上海"]).
                - "remove_city": Remove a saved city by name (`city`) or 1-based position (`slot`).
            city: City name (e.g. "北京", "上海", "San Francisco").
            cities: List of 1-2 city names for `action="set_cities"`.
            slot: Optional 1-based slot index (1 or 2) for `add_city` or `remove_city`.
        """
        act = action.strip().lower() or "get"
        if act not in {"get", "add_city", "set_cities", "remove_city"}:
            raise ValueError("Unsupported action. Use one of: get, add_city, set_cities, remove_city.")

        if act == "get":
            if permission_gate is not None:
                await permission_gate.authorize("manage_weather", "web-fetch", {"action": "get", "city": city.strip()})
            clean_city = city.strip()
            if clean_city:
                resolved = await weather_service.geocode_city(clean_city)
                snap = await weather_service.fetch_city(resolved, force_refresh=True)
                return json.dumps({"city": resolved.to_dict(), "weather": snap.to_dict()}, ensure_ascii=False, indent=2)
            saved = list(get_cities())
            if not saved:
                return json.dumps(
                    {
                        "cities": [],
                        "snapshots": [],
                        "message": "尚未配置天气城市，可用 action='add_city' 或 action='set_cities' 添加最多 2 个城市。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            snaps = await weather_service.fetch_cities(saved)
            return json.dumps(
                {
                    "cities": [c.to_dict() for c in saved],
                    "snapshots": [s.to_dict() for s in snaps],
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "add_city":
            clean_city = city.strip()
            if not clean_city:
                raise ValueError("action='add_city' requires a non-empty `city`.")
            if permission_gate is not None:
                await permission_gate.authorize("manage_weather", "workspace-write", {"action": "add_city", "city": clean_city})
            resolved = await weather_service.geocode_city(clean_city)
            current = list(get_cities())
            # Deduplicate by name (case-insensitive)
            deduped = [c for c in current if c.name.lower() != resolved.name.lower()]
            if slot in (1, 2):
                idx = slot - 1
                if idx < len(deduped):
                    deduped[idx] = resolved
                else:
                    deduped.append(resolved)
                next_cities = deduped[:MAX_WEATHER_CITIES]
            elif len(deduped) < MAX_WEATHER_CITIES:
                next_cities = [*deduped, resolved]
            else:
                # Replace the last slot so slot 1 (often current location) stays intact
                next_cities = [deduped[0], resolved]
            persisted = save_cities(next_cities)
            snaps = await weather_service.fetch_cities(persisted, force_refresh=True)
            return json.dumps(
                {
                    "status": "updated",
                    "cities": [c.to_dict() for c in persisted],
                    "snapshots": [s.to_dict() for s in snaps],
                },
                ensure_ascii=False,
                indent=2,
            )

        if act == "set_cities":
            raw_list = [str(x).strip() for x in (cities or []) if str(x).strip()]
            if not raw_list and city.strip():
                raw_list = [x.strip() for x in city.replace("，", ",").split(",") if x.strip()]
            if not raw_list:
                raise ValueError("action='set_cities' requires 1-2 city names in `cities`.")
            if len(raw_list) > MAX_WEATHER_CITIES:
                raise ValueError(f"At most {MAX_WEATHER_CITIES} weather cities can be configured.")
            if permission_gate is not None:
                await permission_gate.authorize("manage_weather", "workspace-write", {"action": "set_cities", "cities": raw_list})
            resolved_list = list(await asyncio.gather(*(weather_service.geocode_city(name) for name in raw_list)))
            persisted = save_cities(resolved_list)
            snaps = await weather_service.fetch_cities(persisted, force_refresh=True)
            return json.dumps(
                {
                    "status": "updated",
                    "cities": [c.to_dict() for c in persisted],
                    "snapshots": [s.to_dict() for s in snaps],
                },
                ensure_ascii=False,
                indent=2,
            )

        # remove_city
        current = list(get_cities())
        if permission_gate is not None:
            await permission_gate.authorize(
                "manage_weather", "workspace-write", {"action": "remove_city", "city": city.strip(), "slot": slot}
            )
        if slot in (1, 2):
            idx = slot - 1
            if idx >= len(current):
                raise KeyError(f"No weather city at slot {slot}.")
            removed = current.pop(idx)
        elif city.strip():
            target = city.strip().lower()
            idx_found = next((i for i, c in enumerate(current) if c.name.lower() == target), -1)
            if idx_found == -1:
                raise KeyError(f"Weather city not found: {city.strip()}")
            removed = current.pop(idx_found)
        else:
            raise ValueError("action='remove_city' requires `city` or `slot` (1 or 2).")
        persisted = save_cities(current)
        return json.dumps(
            {
                "status": "removed",
                "removed": removed.to_dict(),
                "cities": [c.to_dict() for c in persisted],
            },
            ensure_ascii=False,
            indent=2,
        )

    setattr(manage_weather, "permission_tier", "workspace-write")
    return [manage_weather]
