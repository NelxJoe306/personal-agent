from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from .models import CronJobRecord, EventPriority, InboundEventSpec
from .store import DaemonStore, _fmt_ts, _now_utc


def _parse_cron_field(expr: str, min_val: int, max_val: int) -> set[int]:
    """Parse one standard 5-field cron component (*, */n, a, a-b, a-b/n, comma-separated)."""
    values: set[int] = set()
    for part in expr.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Empty cron field token in {expr!r}")
        step = 1
        if "/" in token:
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
        else:
            start = end = int(base)
        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron value out of range [{min_val}..{max_val}] in {expr!r}")
        for v in range(start, end + 1, step):
            values.add(v)
    if not values:
        raise ValueError(f"Cron field {expr!r} matched no values")
    return values


def parse_cron_expression(cron_expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Validate and parse a 5-field cron expression (minute hour dom month dow, 0/7=Sun)."""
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
    return minutes, hours, doms, months, dows


def compute_next_run(cron_expr: str, after: datetime) -> datetime:
    """Compute the next UTC datetime strictly after `after` matching `cron_expr` (bounded 366-day scan)."""
    minutes, hours, doms, months, dows = parse_cron_expression(cron_expr)
    base = _now_utc(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = base + timedelta(days=366)
    cur = base
    while cur <= limit:
        if cur.month not in months:
            # Jump to first day of next month
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        cron_dow = (cur.weekday() + 1) % 7
        if cur.day not in doms or cron_dow not in dows:
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute in minutes:
            return cur
        cur += timedelta(minutes=1)
    raise ValueError(f"Cron expression {cron_expr!r} has no matching occurrence within 366 days.")


class CronScheduler:
    """Durable, wake-safe Cron scheduler that enqueues idempotent events without burst storms after sleep."""

    def __init__(self, store: DaemonStore) -> None:
        self.store = store

    def register_job(
        self,
        *,
        name: str,
        cron_expr: str,
        event_type: str,
        title: str,
        payload: dict[str, Any] | None = None,
        priority: EventPriority = EventPriority.NORMAL,
        enabled: bool = True,
        now: datetime | None = None,
    ) -> CronJobRecord:
        now_dt = _now_utc(now)
        next_dt = compute_next_run(cron_expr, now_dt)
        return self.store.upsert_cron_job(
            name=name,
            cron_expr=cron_expr,
            event_type=event_type,
            title=title,
            next_run_at=_fmt_ts(next_dt),
            payload=payload,
            priority=priority,
            enabled=enabled,
            now=now_dt,
        )

    def tick(self, *, now: datetime | None = None) -> list[str]:
        """Fire all due cron jobs once for the current window (idempotent dedupe_key) and advance next_run_at."""
        now_dt = _now_utc(now)
        now_iso = _fmt_ts(now_dt)
        fired_ids: list[str] = []
        for job in self.store.list_cron_jobs(enabled_only=True):
            if not job.next_run_at or job.next_run_at > now_iso:
                continue
            # Idempotent key bound to the scheduled slot so restarts never fire twice for the same slot,
            # and advancing next_run_at past `now_dt` prevents burst storms after laptop sleep/wake.
            slot_key = job.next_run_at[:16]  # YYYY-MM-DDTHH:MM
            spec = InboundEventSpec(
                source="cron",
                event_type=job.event_type,
                dedupe_key=f"cron:{job.id}:{slot_key}",
                title=job.title,
                summary=f"Scheduled cron job '{job.name}' ({job.cron_expr})",
                priority=job.priority,
                payload={**job.payload, "cron_job_id": job.id, "cron_job_name": job.name, "scheduled_at": job.next_run_at},
            )
            record, created = self.store.enqueue_event(spec, now=now_dt)
            next_dt = compute_next_run(job.cron_expr, now_dt)
            self.store.advance_cron_job(
                job.id,
                last_run_at=now_iso,
                next_run_at=_fmt_ts(next_dt),
                now=now_dt,
            )
            if created:
                fired_ids.append(record.id)
        return fired_ids
