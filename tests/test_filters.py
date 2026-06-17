"""Tests for the runtime filter helper."""

from __future__ import annotations

import pytest

from alpha_xtract.filters import filter_posts
from alpha_xtract.models import Author, Post


def _post(post_id: str, username: str, created_at: str | None) -> Post:
    return Post(
        post_id=post_id,
        author=Author(id=username, username=username),
        created_at=created_at,
        text="",
    )


@pytest.fixture
def posts() -> list[Post]:
    return [
        _post("1", "alice", "2026-04-10T12:00:00.000Z"),
        _post("2", "bob", "2026-04-15T08:30:00.000Z"),
        _post("3", "Alice", "2026-04-20T23:59:00.000Z"),
        _post("4", "carol", None),
        _post("5", "dave", "not-a-date"),
    ]


def test_no_filters_is_identity(posts) -> None:
    assert filter_posts(posts) == posts


def test_username_filter_is_case_insensitive_and_strips_at(posts) -> None:
    out = filter_posts(posts, usernames=["@ALICE"])
    assert [p.post_id for p in out] == ["1", "3"]


def test_multiple_usernames_union(posts) -> None:
    out = filter_posts(posts, usernames=["alice", "bob"])
    assert sorted(p.post_id for p in out) == ["1", "2", "3"]


def test_since_is_inclusive(posts) -> None:
    out = filter_posts(posts, since="2026-04-15")
    assert [p.post_id for p in out] == ["2", "3"]


def test_until_is_inclusive(posts) -> None:
    out = filter_posts(posts, until="2026-04-15")
    assert [p.post_id for p in out] == ["1", "2"]


def test_since_and_until_combined(posts) -> None:
    out = filter_posts(posts, since="2026-04-12", until="2026-04-18")
    assert [p.post_id for p in out] == ["2"]


def test_date_whitelist(posts) -> None:
    out = filter_posts(posts, dates=["2026-04-10", "2026-04-20"])
    assert [p.post_id for p in out] == ["1", "3"]


def test_username_and_date_are_anded(posts) -> None:
    out = filter_posts(posts, usernames=["alice"], since="2026-04-15")
    assert [p.post_id for p in out] == ["3"]


def test_unparseable_created_at_dropped_when_date_active(posts) -> None:
    out = filter_posts(posts, since="2026-04-01")
    assert "4" not in [p.post_id for p in out]
    assert "5" not in [p.post_id for p in out]


def test_unparseable_created_at_kept_when_no_date_filter(posts) -> None:
    out = filter_posts(posts, usernames=["carol", "dave"])
    assert sorted(p.post_id for p in out) == ["4", "5"]


def test_dates_and_since_are_mutually_exclusive(posts) -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        filter_posts(posts, since="2026-04-01", dates=["2026-04-10"])


def test_since_after_until_raises(posts) -> None:
    with pytest.raises(ValueError, match="is after"):
        filter_posts(posts, since="2026-04-20", until="2026-04-10")


def test_invalid_date_string_raises(posts) -> None:
    with pytest.raises(ValueError, match="expected YYYY-MM-DD"):
        filter_posts(posts, since="04/15/2026")
