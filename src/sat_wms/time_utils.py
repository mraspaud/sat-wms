"""Time utility functions."""
import re
from datetime import datetime, timedelta, timezone

_DURATION_RE = re.compile(r"(\d+)(m|h|d)")


def parse_duration(s: str) -> timedelta:
    """Parse a duration string like '30m', '2h', '1d' into a timedelta.

    Falls back to 1 hour for unrecognised formats.

    Raises:
        OverflowError: if the duration is too long to be represented.
    """
    m = _DURATION_RE.fullmatch(s)
    if not m:
        return timedelta(hours=1)
    value, unit = int(m.group(1)), m.group(2)
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[unit]: value})


def parse_interval_min(s: str) -> int:
    """Parse a human-readable interval string into minutes (e.g. '5m' → 5, '1h' → 60)."""
    m = re.fullmatch(r"(\d+)(m|h)", s)
    if not m:
        msg = f"Invalid interval {s!r}; expected format like '10m' or '1h'."
        raise ValueError(msg)
    value, unit = int(m.group(1)), m.group(2)
    return value if unit == "m" else value * 60


def _to_iso_duration(interval_min: int) -> str:
    """Return an ISO 8601 duration string for an interval given in minutes.

    Outputs canonical form: PT1H for 60 minutes, PT2H for 120, PT5M for 5, etc.
    """
    if interval_min % 60 == 0:
        return f"PT{interval_min // 60}H"
    return f"PT{interval_min}M"


def floor_dt(dt: datetime, interval_min: int = 10) -> datetime:
    """Floor datetime to the nearest grid interval (e.g., 12:08 -> 12:00)."""
    return dt.replace(minute=(dt.minute // interval_min) * interval_min,
                      second=0, microsecond=0)


def compute_snapshot_times(latest: datetime, step: timedelta, count: int) -> list[datetime]:
    """Return the times a client can ask for in stepped mode, oldest first: `count` steps, then `latest`.

    The steps lie `step` apart, counted from midnight UTC of the day of `latest`, and the newest
    of them is the last one that is not after `latest`: with 6-hour steps and data from 20:18,
    the steps are 00:00, 06:00, 12:00 and 18:00 of that day. A step that is `latest` itself is
    given once.
    """
    midnight = latest.replace(hour=0, minute=0, second=0, microsecond=0)
    newest = midnight + ((latest - midnight) // step) * step
    snapshots = {newest - i * step for i in range(count)}
    return sorted(snapshots | {latest})


def ceil_dt(dt: datetime, interval_min: int = 10) -> datetime:
    """Ceil datetime to the next grid interval (e.g., 12:05 -> 12:10, 12:00 -> 12:00)."""
    floored = floor_dt(dt, interval_min)
    if dt.minute % interval_min == 0 and dt.second == 0 and dt.microsecond == 0:
        return floored
    return floored + timedelta(minutes=interval_min)


def parse_end_time(time_str: str | None) -> datetime:
    """Parse a WMS/WMTS TIME parameter string into the end datetime.

    Returns the latest timestamp when the value is comma-separated (as sent by QGIS),
    the single parsed timestamp when only one is given, or now() if absent.
    Timestamps without a time zone are taken as UTC.

    Raises:
        ValueError: if a timestamp is not a valid ISO 8601 time.
    """
    if time_str is None:
        return datetime.now(timezone.utc)
    return max(_parse_timestamp(t.strip()) for t in time_str.split(","))


def _parse_timestamp(timestamp: str) -> datetime:
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_time_window(time_str: str | None, duration: timedelta) -> tuple[datetime, datetime]:
    """Return the (start, end) of the time window that ends at the TIME parameter.

    Raises:
        ValueError: if TIME is not a valid ISO 8601 time, or the window starts before the calendar does.
    """
    try:
        end = parse_end_time(time_str)
        return end - duration, end
    except (ValueError, OverflowError) as exc:
        msg = f"TIME must be an ISO 8601 time within reach of the service's time window: {exc}"
        raise ValueError(msg) from exc
