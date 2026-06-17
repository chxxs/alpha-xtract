"""Lightweight JSON state tracker for the summarize workflow.

Deliberately separate from the markets store (`storage/`): summarize is a
digest generator, not a per-post report pipeline, so its bookkeeping is a
single human-readable JSON file rather than rows in `state.db`. It records,
per bookmark `post_id`, two facts:

  - ``summarized_at`` — when the post was last read into a written summary
    (``None`` if it has only been topic-checked, or not yet touched).
  - ``topic_checked`` / ``topic`` / ``topic_match`` — whether a keyword/topic
    relevance check ran on the post, against which topic, and its yes/no verdict.

Those two facts drive ``remove_dupes`` (see ``should_skip``). The file shape::

    {
      "version": 1,
      "updated_at": "2026-06-09T14:03:00Z",
      "bookmarks": {
        "1234567890": {
          "summarized_at": "2026-06-09T14:03:00Z",
          "topic_checked": true,
          "topic": "AI semiconductors",
          "topic_match": true
        }
      }
    }

Mutations are in-memory; call ``save()`` to persist atomically. A missing or
corrupt file starts fresh (logged) rather than raising — losing the digest
log is never worth failing a run over.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from alpha_xtract.utils.dates import iso_utc
from alpha_xtract.utils.files import atomic_write_text, read_text

log = logging.getLogger(__name__)

STATE_VERSION = 1


def _blank_record() -> dict[str, Any]:
    """A record with every field present (None / False where not yet known)."""
    return {
        "summarized_at": None,
        "topic_checked": False,
        "topic": None,
        "topic_match": None,
    }


def _norm_topic(topic: str | None) -> str:
    """Normalize a topic for equality (case- and whitespace-insensitive).

    Collapses internal runs of whitespace too, so a config edit that only
    changes spacing ("AI semis" -> "AI  semis") still matches a stored verdict.
    """
    return " ".join((topic or "").split()).casefold()


class SummaryState:
    """In-memory view of the summarize JSON state, loaded from / saved to disk."""

    def __init__(self, path: Path):
        self.path = path
        self._bookmarks: dict[str, dict[str, Any]] = {}
        self._load()

    # ---------- load / save ----------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(read_text(self.path))
        except (OSError, ValueError) as e:
            log.warning(
                "Could not read summary state %s (%s); starting fresh", self.path, e
            )
            return
        bookmarks = data.get("bookmarks") if isinstance(data, dict) else None
        if isinstance(bookmarks, dict):
            for post_id, rec in bookmarks.items():
                if isinstance(rec, dict):
                    merged = _blank_record()
                    merged.update(rec)
                    self._bookmarks[str(post_id)] = merged

    def save(self) -> None:
        """Persist the current state atomically (tempfile + rename)."""
        payload = {
            "version": STATE_VERSION,
            "updated_at": iso_utc(),
            "bookmarks": self._bookmarks,
        }
        atomic_write_text(
            self.path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
        )

    # ---------- queries ---------------------------------------------------

    def get(self, post_id: str) -> dict[str, Any] | None:
        """A copy of the post's record, or None if untracked (for tests / audit)."""
        rec = self._bookmarks.get(post_id)
        return dict(rec) if rec is not None else None

    def is_summarized(self, post_id: str) -> bool:
        """True once the post has been read into a written summary."""
        rec = self._bookmarks.get(post_id)
        return bool(rec and rec.get("summarized_at"))

    def topic_verdict(self, post_id: str, topic: str) -> bool | None:
        """Prior yes/no verdict for this post against `topic`.

        Returns None when the post was never checked against this exact topic
        (case/whitespace-insensitive), so the caller knows to (re)check it.
        """
        rec = self._bookmarks.get(post_id)
        if not rec or not rec.get("topic_checked"):
            return None
        if _norm_topic(rec.get("topic")) != _norm_topic(topic):
            return None
        return rec.get("topic_match")

    def should_skip(self, post_id: str, *, topic: str, remove_dupes: bool) -> str | None:
        """Return a short skip reason if this bookmark should be excluded, else None.

        With ``remove_dupes`` on:
          - an already-summarized post is skipped ("don't read in duplicates");
          - with a topic, a post previously checked against the *same* topic that
            did NOT match is skipped (re-checking immutable bookmark text would
            reach the same verdict).
        A post that matched the topic before but was never summarized (e.g. cut
        by ``max_posts``) is NOT skipped — it gets reconsidered next run.
        """
        if not remove_dupes:
            return None
        if self.is_summarized(post_id):
            return "already summarized"
        if topic and self.topic_verdict(post_id, topic) is False:
            return "prior topic non-match"
        return None

    # ---------- mutations (in-memory; call save() to persist) ------------

    def record_check(self, post_id: str, topic: str, match: bool) -> None:
        """Record that a keyword/topic check ran on this post, with its verdict."""
        rec = self._bookmarks.setdefault(post_id, _blank_record())
        rec["topic_checked"] = True
        rec["topic"] = topic
        rec["topic_match"] = bool(match)

    def record_summarized(self, post_id: str, when: str | None = None) -> None:
        """Mark the post as read into a summary at `when` (defaults to now)."""
        rec = self._bookmarks.setdefault(post_id, _blank_record())
        rec["summarized_at"] = when or iso_utc()
