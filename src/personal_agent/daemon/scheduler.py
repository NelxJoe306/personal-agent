from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta, timezone as dt_timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from .models import CronJobRecord, EventPriority, InboundEventSpec
from .store import DaemonStore, _fmt_ts, _now_utc

logger = logging.getLogger(__name__)

_FIXED_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


def resolve_cron_timezone(tz_name: str = "local") -> tzinfo:
    """Resolve 'local', 'UTC', fixed UTC offset (e.g. '+08:00', 'UTC+8'), or an IANA timezone name."""
    clean = (tz_name or "local").strip()
    if clean.lower() == "local":
        return datetime.now().astimezone().tzinfo or UTC
    if clean.upper() in {"UTC", "GMT", "Z"}:
        return UTC
    m = _FIXED_OFFSET_RE.match(clean)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        mins = int(m.group(3) or "0")
        if hours > 23 or mins > 59:
            raise ValueError(f"Invalid UTC offset timezone: {tz_name!r}")
        return dt_timezone(timedelta(minutes=sign * (hours * 60 + mins)))
    return ZoneInfo(clean)


def _parse_cron_field(expr: str, min_val: int, max_val: int) -> set[int]:
    """Parse one standard Vixie 5-field cron component (*, */n, a, a/n, a-b, a-b/n, comma-separated)."""
    values: set[int] = set()
    for part in expr.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Empty cron field token in {expr!r}")
        has_step = "/" in token
        step = 1
        if has_step:
            base, step_str = token.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron step must be > 0 in {expr!r}")
        else:
            base = token
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            start, end = int(s_str), int(e_str)
        elif has_step:
            # Standard Vixie cron: `5/15` means start at 5, repeat every 15 up to max_val (5, 20, 35, 50)
            start, end = int(base), max_val
        else:
            start = end = int(base)
        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron value out of range [{min_val}..{max_val}] in {expr!r}")
        for v in range(start, end + 1, step):
            values.add(v)
    if not values:
        raise ValueError(f"Cron field {expr!r} matched no values")
    return values


def _is_unrestricted_field(raw: str) -> bool:
    return raw.strip() in {"*", "*/1"}


def parse_cron_expression(
    cron_expr: str,
) -> tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]:
    """Validate and parse a 5-field Vixie cron expression (minute hour dom month dow, 0/7=Sun).

    Returns (minutes, hours, doms, months, dows, dom_unrestricted, dow_unrestricted).
    """
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression {cron_expr!r}: expected 5 fields (min hour dom month dow).")
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    raw_dows = _parse_cron_field(parts[4], 0, 7)
    # Normalize Sunday 7 -> 0; Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
    dows = {0 if d == 7 else d for d in raw_dows}
    return (
        minutes,
        hours,
        doms,
        months,
        dows,
        _is_unrestricted_field(parts[2]),
        _is_unrestricted_field(parts[4]),
    )


def compute_next_run(cron_expr: str, after: datetime, *, timezone: str = "local") -> datetime:
    """Compute the next UTC datetime strictly after `after` matching `cron_expr` in `timezone`.

    Follows standard Vixie cron semantics:
    - When BOTH day-of-month and day-of-week are restricted, either matching triggers (OR semantics).
    - Scans up to 8 years so leap-day schedules (`0 0 29 2 *`) work across 4-year and century gaps (2096->2104).
    """
    minutes, hours, doms, months, dows, dom_any, dow_any = parse_cron_expression(cron_expr)
    tz = resolve_cron_timezone(timezone)
    after_utc = _now_utc(after)
    after_local = after_utc.astimezone(tz)

    # Step forward in naive wall-clock time inside `tz` to avoid DST offset drift, then re-attach `tz`.
    cur = after_local.replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
    max_year = cur.year + 8

    while cur.year <= max_year:
        if cur.month not in months:
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue

        cron_dow = (cur.weekday() + 1) % 7
        dom_match = cur.day in doms
        dow_match = cron_dow in dows
        if not dom_any and not dow_any:
            day_ok = dom_match or dow_match
        else:
            day_ok = dom_match and dow_match
        if not day_ok:
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if cur.hour not in hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue

        if cur.minute in minutes:
            for fold in (0, 1):
                candidate_local = cur.replace(tzinfo=tz, fold=fold)
                candidate_utc = candidate_local.astimezone(UTC)
                if candidate_utc > after_utc:
                    return candidate_utc
        cur += timedelta(minutes=1)

    raise ValueError(f"Cron expression {cron_expr!r} has no matching occurrence within 8 years.")


class CronScheduler:
    """Durable, timezone-aware, wake-safe Cron scheduler that enqueues idempotent events without burst storms."""

    def __init__(self, store: DaemonStore) -> None:
        self.store = store

    def register_job(
        self,
        *,
        name: str,
        cron_expr: str,
        event_type: str,
        title: str,
        timezone: str = "local",
        payload: dict[str, Any] | None = None,
        priority: EventPriority = EventPriority.NORMAL,
        enabled: bool = True,
        now: datetime | None = None,
    ) -> CronJobRecord:
        now_dt = _now_utc(now)
        next_dt = compute_next_run(cron_expr, now_dt, timezone=timezone)
        return self.store.upsert_cron_job(
            name=name,
            cron_expr=cron_expr,
            timezone=timezone,
            event_type=event_type,
            title=title,
            next_run_at=_fmt_ts(next_dt),
            payload=payload,
            priority=priority,
            enabled=enabled,
            now=now_dt,
        )

    def tick(self, *, now: datetime | None = None) -> list[str]:
        """Fire all due cron jobs once for the current window (isolated per job so one bad job never crashes tick)."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        fired_ids: list[str] = []
        for job in self.store.list_cron_jobs(enabled_only=True):
            if not job.next_run_at or job.next_run_at > now_iso:
                continue
            try:
                next_dt = compute_next_run(job.cron_expr, now_dt, timezone=job.timezone)
            except Exception as exc:
                logger.warning("Disabling/skipping broken cron job '%s' (%s): %s", job.name, job.cron_expr, exc)
                self.store.upsert_cron_job(
                    name=job.name,
                    cron_expr=job.cron_expr,
                    timezone=job.timezone,
                    event_type=job.event_type,
                    title=job.title,
                    next_run_at="",
                    payload=job.payload,
                    priority=job.priority,
                    enabled=False,
                    now=now_dt,
                )
                continue

            # Idempotent key bound to the scheduled slot so restarts never fire twice for the same slot,
            # and advancing next_run_at past `now_dt` prevents burst storms after laptop sleep/wake.
            slot_key = job.next_run_at[:16]  # YYYY-MM-DDTHH:MM
            spec = InboundEventSpec(
                source="cron",
                event_type=job.event_type,
                dedupe_key=f"cron:{job.id}:{slot_key}",
                title=job.title,
                summary=f"Scheduled cron job '{job.name}' ({job.cron_expr} · {job.timezone})",
                priority=job.priority,
                payload={
                    **job.payload,
                    "cron_job_id": job.id,
                    "cron_job_name": job.name,
                    "scheduled_at": job.next_run_at,
                    "timezone": job.timezone,
                },
            )
            record, created = self.store.enqueue_event(spec, now=now_dt)
            self.store.advance_cron_job(
                job.id,
                last_run_at=now_iso,
                next_run_at=_fmt_ts(next_dt),
                now=now_dt,
            )
            if created:
                fired_ids.append(record.id)
        return fired_ids
