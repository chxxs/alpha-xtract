"""Runtime post filters — applied after fetch, before classification.

Users can narrow a manual run to specific authors and / or date windows via
CLI flags. The X API does not support server-side filtering of bookmarks by
author or tweet date, so filtering is always client-side and runs after the
paginated fetch (or after loading from storage in `--skip-fetch` mode).
"""

from __future__ import annotations

import logging
from datetime import date

from alpha_xtract.models import Post
from alpha_xtract.utils.dates import parse_x_datetime

log = logging.getLogger(__name__)


def _normalize_username(value: str) -> str:
    return value.strip().lstrip("@").casefold()


def _parse_iso_date(value: str) -> date:
    """Parse a YYYY-MM-DD string. Raises ValueError with a clear message."""
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"invalid date {value!r}, expected YYYY-MM-DD") from e


def filter_posts(
    posts: list[Post],
    *,
    usernames: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    dates: list[str] | None = None,
) -> list[Post]:
    """Filter posts by author username and / or tweet created-at date (UTC).

    All filters are AND-combined. `since`/`until` are inclusive UTC calendar-day
    bounds; `dates` is a whitelist of UTC calendar days. `dates` is mutually
    exclusive with `since`/`until`.

    Posts whose `created_at` cannot be parsed are dropped when any date filter
    is active, and kept otherwise.
    """
    if dates and (since or until):
        raise ValueError("--date is mutually exclusive with --since / --until")

    wanted_users = {_normalize_username(u) for u in usernames or [] if u}
    since_d = _parse_iso_date(since) if since else None
    until_d = _parse_iso_date(until) if until else None
    if since_d and until_d and since_d > until_d:
        raise ValueError(f"--since {since} is after --until {until}")
    wanted_dates = {_parse_iso_date(d) for d in dates or [] if d}

    date_filter_active = bool(since_d or until_d or wanted_dates)
    kept: list[Post] = []
    for post in posts:
        if wanted_users:
            handle = _normalize_username(post.author.username or "")
            if handle not in wanted_users:
                continue
        if date_filter_active:
            dt = parse_x_datetime(post.created_at)
            if dt is None:
                continue
            day = dt.date()
            if since_d and day < since_d:
                continue
            if until_d and day > until_d:
                continue
            if wanted_dates and day not in wanted_dates:
                continue
        kept.append(post)

    dropped = len(posts) - len(kept)
    if dropped or wanted_users or date_filter_active:
        log.info(
            "Applied filters (users=%s, since=%s, until=%s, dates=%s): kept %d, dropped %d",
            sorted(wanted_users) or None,
            since,
            until,
            sorted(str(d) for d in wanted_dates) or None,
            len(kept),
            dropped,
        )
    return kept
