"""Reconcile fixed-time download reservations and consume them through the usual runner."""

import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.repository import scheduled_download as slots
from app.schedule_config import JobSchedule, VALID_DAYS
from app.scheduler.download_job import DOWNLOAD_TARGET_PLATFORMS, run_scheduled_platform

_KST = ZoneInfo("Asia/Seoul")
_RECOVERY_WINDOW = timedelta(hours=24)


def _rule_key(platform: str, weekday: int, minute: int) -> str:
    return f"{platform}:{weekday}:{minute}"


def apply_rules(schedules: list[JobSchedule], now: datetime | None = None) -> None:
    keys = set()
    for schedule in schedules:
        if schedule.mode != "cron":
            continue
        for time in schedule.cron_times:
            minute = time["hour"] * 60 + time["minute"]
            weekdays = (VALID_DAYS.index(day) for day in time["days"]) if time.get("days") else range(7)
            for weekday in weekdays:
                keys.update(_rule_key(platform, weekday, minute) for platform in DOWNLOAD_TARGET_PLATFORMS[schedule.target])
    # On upgrade, a legacy history row does not reliably identify a scheduled slot.
    # A newly tracked rule starts prospectively, so upgrade cannot replay a completed download.
    slots.sync_rules(keys, math.ceil((now or datetime.now(timezone.utc)).timestamp()))


def _latest_slots(now: datetime) -> dict[str, int]:
    local = now.astimezone(_KST)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    latest: dict[str, int] = {}
    for key, active_since in slots.active_rules().items():
        platform, weekday, minute = key.split(":")
        days_ago = (local.weekday() - int(weekday)) % 7
        due = midnight + timedelta(days=-days_ago, minutes=int(minute))
        if now - _RECOVERY_WINDOW <= due <= now:
            scheduled_at = int(due.timestamp())
            if scheduled_at >= active_since:
                latest[platform] = max(latest.get(platform, scheduled_at), scheduled_at)
    return latest


async def run_scheduled_downloads(target: str = "both", *, now: datetime | None = None) -> None:
    current = now or datetime.now(timezone.utc)
    pending = slots.prepare_slots(_latest_slots(current), int(current.timestamp()))
    for slot in pending:
        platform, scheduled_at = slot["platform"], slot["scheduled_at"]
        if platform in DOWNLOAD_TARGET_PLATFORMS[target]:
            local = datetime.fromtimestamp(scheduled_at, _KST)
            key = _rule_key(platform, local.weekday(), local.hour * 60 + local.minute)
            await run_scheduled_platform(slot, key, now=int(now.timestamp()) if now is not None else None)
