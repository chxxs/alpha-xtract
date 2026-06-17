"""Tests for the summarize JSON state tracker."""

from __future__ import annotations

import json
from pathlib import Path

from alpha_xtract.summarize_state import SummaryState


def _new(tmp_path: Path) -> SummaryState:
    return SummaryState(tmp_path / "summary_state.json")


def test_missing_file_starts_empty(tmp_path: Path) -> None:
    state = _new(tmp_path)
    assert state.get("123") is None
    assert state.is_summarized("123") is False


def test_record_and_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "summary_state.json"
    state = SummaryState(path)
    state.record_check("100", topic="AI semis", match=True)
    state.record_summarized("100", when="2026-06-09T14:03:00Z")
    state.save()

    # On-disk shape is the documented dict-keyed-by-post_id.
    raw = json.loads(path.read_text())
    assert raw["version"] == 1
    assert raw["bookmarks"]["100"] == {
        "summarized_at": "2026-06-09T14:03:00Z",
        "topic_checked": True,
        "topic": "AI semis",
        "topic_match": True,
    }

    # Reloads with the same facts.
    reloaded = SummaryState(path)
    assert reloaded.is_summarized("100") is True
    assert reloaded.topic_verdict("100", "AI semis") is True


def test_summarized_independent_of_topic_check(tmp_path: Path) -> None:
    # A no-topic run records summarized_at but no topic check.
    state = _new(tmp_path)
    state.record_summarized("200")
    rec = state.get("200")
    assert rec["summarized_at"] is not None
    assert rec["topic_checked"] is False
    assert rec["topic"] is None
    assert rec["topic_match"] is None


def test_topic_verdict_matches_only_same_topic(tmp_path: Path) -> None:
    state = _new(tmp_path)
    state.record_check("300", topic="China property", match=False)
    # Same topic (case- and whitespace-insensitive, including inner runs) -> stored verdict.
    assert state.topic_verdict("300", "  china   PROPERTY ") is False
    # Different topic -> None (must be re-checked).
    assert state.topic_verdict("300", "AI semis") is None
    # Never-checked post -> None.
    assert state.topic_verdict("999", "China property") is None


def test_should_skip_disabled_when_remove_dupes_off(tmp_path: Path) -> None:
    state = _new(tmp_path)
    state.record_summarized("400")
    assert state.should_skip("400", topic="", remove_dupes=False) is None


def test_should_skip_already_summarized(tmp_path: Path) -> None:
    state = _new(tmp_path)
    state.record_summarized("400")
    assert state.should_skip("400", topic="", remove_dupes=True) == "already summarized"
    # Even with a topic, a summarized post is a duplicate.
    assert (
        state.should_skip("400", topic="AI semis", remove_dupes=True)
        == "already summarized"
    )


def test_should_skip_prior_topic_non_match(tmp_path: Path) -> None:
    state = _new(tmp_path)
    state.record_check("500", topic="AI semis", match=False)
    # Known non-match for the same topic -> skip the re-check.
    assert (
        state.should_skip("500", topic="AI semis", remove_dupes=True)
        == "prior topic non-match"
    )
    # A different topic must still be evaluated.
    assert state.should_skip("500", topic="defense", remove_dupes=True) is None


def test_should_skip_matched_but_not_summarized_is_reconsidered(tmp_path: Path) -> None:
    # The capped-but-matched case: topic_match True, never summarized. Must NOT
    # be skipped, so a post cut by max_posts gets a second chance next run.
    state = _new(tmp_path)
    state.record_check("600", topic="AI semis", match=True)
    assert state.is_summarized("600") is False
    assert state.should_skip("600", topic="AI semis", remove_dupes=True) is None


def test_corrupt_file_starts_fresh(tmp_path: Path) -> None:
    path = tmp_path / "summary_state.json"
    path.write_text("{not valid json", encoding="utf-8")
    state = SummaryState(path)  # must not raise
    assert state.get("1") is None
    # And it can be saved over cleanly.
    state.record_summarized("1", when="2026-06-09T00:00:00Z")
    state.save()
    assert json.loads(path.read_text())["bookmarks"]["1"]["summarized_at"]


def test_legacy_partial_record_backfills_missing_fields(tmp_path: Path) -> None:
    # A hand-written / older record missing some keys must read back with all
    # four fields present (merged over the blank template).
    path = tmp_path / "summary_state.json"
    path.write_text(
        json.dumps({"bookmarks": {"7": {"summarized_at": "2026-01-01T00:00:00Z"}}}),
        encoding="utf-8",
    )
    state = SummaryState(path)
    rec = state.get("7")
    assert rec == {
        "summarized_at": "2026-01-01T00:00:00Z",
        "topic_checked": False,
        "topic": None,
        "topic_match": None,
    }
