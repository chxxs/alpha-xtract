"""Date helpers — keep timezone handling in one place."""

from __future__ import annotations

from datetime import datetime, timezone


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None = None) -> str:
    """ISO-8601 UTC string with trailing Z (never a +00:00 suffix)."""
    dt = dt or now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def date_stamp(dt: datetime | None = None) -> str:
    """YYYY-MM-DD stamp, used in generated file / folder names."""
    dt = dt or now_utc()
    return dt.strftime("%Y-%m-%d")


def parse_x_datetime(value: str | None) -> datetime | None:
    """Best-effort parse for X's ISO-8601 `created_at`. Returns None on failure."""
    if not value:
        return None
    try:
        # X returns e.g. "2026-04-16T22:15:31.000Z"
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
