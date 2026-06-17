"""Hash / ID helpers."""

from __future__ import annotations

import hashlib
import uuid


def stable_short_id(seed: str, length: int = 12) -> str:
    """Return a short, deterministic ID from a seed string (lowercase hex)."""
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:length]


def new_run_id() -> str:
    """Random run_id for a daily run record."""
    return uuid.uuid4().hex[:16]


def report_id_for(post_id: str, slug: str) -> str:
    """Deterministic report_id so re-runs don't create duplicate rows."""
    return stable_short_id(f"{post_id}:{slug}", length=16)
