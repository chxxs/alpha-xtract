"""End-to-end tests for the summarize workflow — stubbed XClient + LLM.

Verifies digests land under reports/summaries/, the JSON state tracker records
coverage, remove_dupes/topic-filter/max_posts behave, and the markets store /
reports index are left untouched.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.models import ImageData
from alpha_xtract.summarize_runner import SummarizeRequest, run_summarize
from alpha_xtract.summarize_state import SummaryState


class _FakeXClient:
    def __init__(self, pages: list[dict]):
        self._pages = pages

    def me(self) -> dict:
        return {"id": "me", "username": "me"}

    def list_bookmarks(self, user_id: str, max_pages: int = 10) -> Iterator[dict]:
        yield from self._pages

    def list_folders(self, user_id: str) -> list[dict]:
        return []

    def list_folder(self, user_id: str, folder_id: str, **_: Any) -> Iterator[dict]:
        yield {"data": [], "includes": {}, "meta": {}}

    def get_tweets(self, ids: list[str]) -> dict:
        return {
            "data": [{"id": i, "author_id": "u99", "text": f"expansion of {i}"} for i in ids],
            "includes": {"users": [{"id": "u99", "username": "expansion_acct"}]},
        }


class _StubLLM(BaseLLM):
    """Topic filter via complete_json (routes on `match_substr`); digest via generate."""

    def __init__(self, *, match_substr: str | None = None, garbled: bool = False) -> None:
        self.match_substr = match_substr
        self.garbled = garbled

    def _record(self) -> None:
        self.usage.record(
            TokenUsage(input_tokens=50, output_tokens=10),
            model="stub-model",
            provider_cost_usd=0.005,
        )

    def complete_json(self, system, user, *, response_model=None, web_search=False, images=None) -> dict[str, Any]:
        self._record()
        if self.garbled:  # simulate a schema-unenforced provider emitting junk
            return {"related": "maybe", "reason": "unsure"}
        related = True if self.match_substr is None else (self.match_substr in user)
        return {"related": related, "reason": "stub"}

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        self._record()
        return "## Digest\n\nStub summary body."


def _patch(monkeypatch, stub: _StubLLM) -> None:
    from alpha_xtract import summarize_runner as sr
    from alpha_xtract.config import Config

    monkeypatch.setattr(sr, "get_llm", lambda *a, **k: stub)
    monkeypatch.setattr(Config, "resolve_api_key", lambda self: "sk-test")
    monkeypatch.setattr(Config, "resolve_api_key_for", lambda self, llm: "sk-test")


def _summaries(cfg) -> list:
    return sorted((cfg.root / cfg.summarize.output_dir).rglob("*.md"))


# ---------- all mode ----------------------------------------------------------


def test_summarize_all_writes_one_digest(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM())
    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.posts_fetched == 2
    assert summary.selected == 2
    assert summary.summarized == 2
    assert len(summary.files_written) == 1

    files = _summaries(cfg)
    assert len(files) == 1 and files[0].name == "summary.md"
    body = files[0].read_text(encoding="utf-8")
    assert "Stub summary body." in body
    # Provenance lists both covered bookmarks.
    assert "`1001`" in body and "`1002`" in body

    # State records both as summarized; the markets index is never written.
    state = SummaryState(cfg.abs_path(cfg.summarize.state_path))
    assert state.is_summarized("1001") and state.is_summarized("1002")
    assert not (cfg.root / cfg.output.index_file).exists()

    # One combined generate call.
    assert summary.usage is not None and summary.usage.calls == 1


def test_summarize_all_dedupes_on_second_run(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM())
    run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    second = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))
    assert second.skipped_dupes == 2
    assert second.selected == 0
    assert second.summarized == 0
    assert second.files_written == []
    assert "nothing to summarize" in second.notes


def test_remove_dupes_off_resummarizes(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM())
    cfg.summarize.remove_dupes = False
    run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))
    second = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))
    assert second.skipped_dupes == 0
    assert second.summarized == 2


# ---------- each mode ---------------------------------------------------------


def test_summarize_each_writes_one_file_per_post(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM())
    cfg.summarize.granularity = "each"
    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.summarized == 2
    files = _summaries(cfg)
    assert len(files) == 2
    assert all(f.name != "summary.md" for f in files)
    # One generate call per post.
    assert summary.usage.calls == 2


# ---------- topic mode --------------------------------------------------------


def test_topic_filter_keeps_only_matches(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM(match_substr="NVDA"))
    cfg.summarize.topic = "AI semiconductors"
    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.topic_checked == 2
    assert summary.topic_matched == 1
    assert summary.summarized == 1

    # 2 filter calls + 1 combined generate.
    assert summary.usage.calls == 3

    state = SummaryState(cfg.abs_path(cfg.summarize.state_path))
    assert state.is_summarized("1001") is True
    assert state.topic_verdict("1001", "AI semiconductors") is True
    # The non-match was checked but not summarized.
    assert state.is_summarized("1002") is False
    assert state.topic_verdict("1002", "AI semiconductors") is False


def test_topic_nonmatch_skipped_on_rerun(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM(match_substr="NVDA"))
    cfg.summarize.topic = "AI semiconductors"
    run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    # Re-run: 1001 already summarized, 1002 a known non-match -> both skipped,
    # no new topic-filter calls.
    second = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))
    assert second.skipped_dupes == 2
    assert second.topic_checked == 0
    assert second.summarized == 0


def test_garbled_topic_verdict_excludes_without_recording(cfg, sample_x_payload, monkeypatch) -> None:
    # review M1: a garbled verdict ("maybe") must NOT be persisted as a non-match
    # — that would permanently drop the bookmark with remove_dupes on. It should
    # be excluded for this run with no verdict recorded, so a later clean run
    # reconsiders it.
    cfg.llm.max_retries = 0  # single attempt, no backoff
    _patch(monkeypatch, _StubLLM(garbled=True))
    cfg.summarize.topic = "AI semiconductors"
    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.topic_checked == 2
    assert summary.topic_matched == 0
    assert summary.summarized == 0
    assert summary.files_written == []
    assert any("topic-check-failed" in n for n in summary.notes)

    # No verdict recorded for either post -> not skippable as a known non-match.
    state = SummaryState(cfg.abs_path(cfg.summarize.state_path))
    assert state.get("1001") is None
    assert state.get("1002") is None


# ---------- max_posts cap -----------------------------------------------------


def test_max_posts_truncates_oldest(cfg, sample_x_payload, monkeypatch) -> None:
    _patch(monkeypatch, _StubLLM())
    cfg.summarize.max_posts = 1
    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.truncated == 1
    assert summary.selected == 1
    assert summary.summarized == 1

    # Newest (1002 @ 09:00) is kept; oldest (1001 @ 08:00) is dropped and stays
    # un-summarized so it is reconsidered next run.
    state = SummaryState(cfg.abs_path(cfg.summarize.state_path))
    assert state.is_summarized("1002") is True
    assert state.is_summarized("1001") is False
    assert any("truncated 1" in n for n in summary.notes)


# ---------- media handling (honors cfg.media.analyze_images) -------------------


class _CaptureLLM(_StubLLM):
    """Like _StubLLM but records the images passed to the digest generate call."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.captured_images: object = "unset"

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        self.captured_images = images
        return super().generate(system, user, web_search=web_search, images=images)


def test_digest_forwards_images_when_media_on(cfg, sample_x_payload, monkeypatch) -> None:
    """analyze_images on -> each selected bookmark's photos are collected and
    forwarded to the digest call (combined = concatenated across bookmarks)."""
    from alpha_xtract import summarize_runner as sr

    cfg.media.analyze_images = True
    fake = [ImageData(base64="aGk=", media_type="image/jpeg")]
    # Stub the fetch so no network; each package contributes one image.
    monkeypatch.setattr(
        sr, "collect_context_images", lambda ctx, n, include_thread=True: list(fake)
    )
    stub = _CaptureLLM()
    _patch(monkeypatch, stub)

    summary = run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert summary.summarized == 2
    # One image per selected bookmark, concatenated in bookmark order.
    assert stub.captured_images is not None
    assert len(stub.captured_images) == 2


def test_digest_text_only_when_media_off(cfg, sample_x_payload, monkeypatch) -> None:
    """analyze_images off -> no fetch; generate receives images=None (text-only)."""
    from alpha_xtract import summarize_runner as sr

    cfg.media.analyze_images = False

    def _boom(*a: Any, **k: Any) -> None:
        raise AssertionError("collect_context_images must not run with media off")

    monkeypatch.setattr(sr, "collect_context_images", _boom)
    stub = _CaptureLLM()
    _patch(monkeypatch, stub)

    run_summarize(cfg, SummarizeRequest(), x_client=_FakeXClient([sample_x_payload]))

    assert stub.captured_images is None
