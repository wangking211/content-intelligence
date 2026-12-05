"""Deterministic schedule calculation for the foreground collection runner."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any

def _schedule_spec(value: dict[str, Any], inherited: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Resolve one interval/daily schedule, allowing a source to replace its dataset plan."""
    from content_intelligence.config import ConfigError
    inherited = inherited or {}
    raw_schedule = value.get("schedule")
    legacy = value.get("interval_seconds")
    if raw_schedule is not None:
        if not isinstance(raw_schedule, dict):
            raise ConfigError("schedule must be a mapping")
        if legacy is not None:
            raise ConfigError("use either interval_seconds or schedule, not both at one level")
        keys = set(raw_schedule) - {"interval", "daily", "timezone"}
        if keys:
            raise ConfigError(f"schedule has unknown option(s): {', '.join(sorted(keys))}")
        interval = raw_schedule.get("interval")
        daily = raw_schedule.get("daily")
        if (interval is None) == (daily is None):
            raise ConfigError("schedule must define exactly one of interval or daily")
        zone = raw_schedule.get("timezone", inherited.get("timezone", "UTC"))
        if not isinstance(zone, str) or not zone:
            raise ConfigError("schedule.timezone must be an IANA timezone")
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"timezone data for {zone!r} is unavailable; on Windows install the optional tzdata package") from exc
        if interval is not None:
            if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
                raise ConfigError("schedule.interval must be a positive number of seconds")
            return {"kind": "interval", "seconds": interval, "timezone": zone}
        if not isinstance(daily, str):
            raise ConfigError("schedule.daily must be HH:MM local time")
        try:
            parsed = time.fromisoformat(daily)
            if parsed.second or parsed.microsecond or parsed.tzinfo:
                raise ValueError
        except ValueError as exc:
            raise ConfigError("schedule.daily must be HH:MM local time") from exc
        return {"kind": "daily", "hour": parsed.hour, "minute": parsed.minute, "timezone": zone}
    if legacy is not None:
        if isinstance(legacy, bool) or not isinstance(legacy, int) or legacy < 1:
            raise ConfigError("interval_seconds must be a positive integer")
        return {"kind": "interval", "seconds": legacy, "timezone": inherited.get("timezone", "UTC")}
    return dict(inherited) if inherited else None


def effective_schedule(dataset: dict[str, Any], source: dict[str, Any]) -> dict[str, Any] | None:
    """Return source override, otherwise the dataset schedule (including legacy interval_seconds)."""
    dataset_schedule = _schedule_spec(dataset)
    return _schedule_spec(source, dataset_schedule) if source.get("schedule") is not None or source.get("interval_seconds") is not None else dataset_schedule


def _as_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _valid_local(day: date, hour: int, minute: int, zone: ZoneInfo) -> datetime:
    """Pick the first valid wall minute; for a repeated wall time, choose fold=0."""
    wall = datetime.combine(day, time(hour, minute))
    for _ in range(181):
        candidate = wall.replace(tzinfo=zone, fold=0)
        if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == wall:
            return candidate
        wall += timedelta(minutes=1)
    raise ValueError("timezone transition made daily schedule invalid for more than three hours")


def first_due(spec: dict[str, Any], now: datetime) -> datetime:
    """A new schedule is immediately due; caller persists the result before execution."""
    return _as_utc(now)


def next_due(spec: dict[str, Any], now: datetime, previous_due: datetime | None = None) -> datetime:
    """Advance after an attempt, coalescing missed intervals into one execution."""
    now_utc = _as_utc(now)
    if spec["kind"] == "interval":
        return now_utc + timedelta(seconds=spec["seconds"])
    zone = ZoneInfo(spec.get("timezone", "UTC"))
    local_now = now_utc.astimezone(zone)
    target_day = local_now.date()
    candidate = _valid_local(target_day, spec["hour"], spec["minute"], zone)
    if candidate.astimezone(timezone.utc) <= now_utc:
        target_day += timedelta(days=1)
        candidate = _valid_local(target_day, spec["hour"], spec["minute"], zone)
    return candidate.astimezone(timezone.utc)


def is_due(value: str | None, now: datetime) -> bool:
    if not value:
        return True
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc) <= _as_utc(now)


def iso_utc(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")
