"""End-to-end integration test — mocked XClient + stubbed LLM + SQLite store.

Runs `run_once` and verifies:
  - reports land on disk under the expected folder structure,
  - reports/index.md is rebuilt and contains the new entries,
  - dedupe: a second run produces no additional reports.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.runner import run_once

# ---------- test doubles ------------------------------------------------------


class _FakeXClient:
    """Minimal stand-in for the real XClient."""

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
            "data": [
                {"id": i, "author_id": "u99", "text": f"expansion of {i}"}
                for i in ids
            ],
            "includes": {"users": [{"id": "u99", "username": "expansion_acct"}]},
        }


class _DeterministicLLM(BaseLLM):
    """Routes based on tweet text so the test can assert category-specific output."""

    # Fixed per-call usage so tests can assert exact run totals. provider_cost
    # is passed so the tracker never consults the real pricing table.
    def _record(self) -> None:
        self.usage.record(
            TokenUsage(input_tokens=100, output_tokens=20),
            model="stub-model",
            provider_cost_usd=0.01,
        )

    def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
        self._record()
        if "NVDA capex" in user or "hyperscaler" in user.lower():
            return {
                "markets_related": True,
                "write_report": True,
                "category": "company_specific",
                "secondary_topics": ["AI capex"],
                "tickers": ["NVDA"],
                "industries": ["Semiconductors"],
                "macro_topics": [],
                "event_type": None,
                "tweet_summary": "NVDA capex read.",
                "report_title": "NVIDIA AI Capex Signal",
                "report_slug": "nvidia-ai-capex-signal",
                "index_summary": "Bullish NVDA read.",
            }
        # Default -> ignore (so AI-news tweet is skipped).
        return {
            "markets_related": False,
            "write_report": False,
            "category": "ignore",
            "tickers": [],
            "tweet_summary": "Non-markets content.",
            "report_title": "",
            "report_slug": "",
            "index_summary": "",
        }

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        self._record()
        return (
            "## Why This Was Flagged\n\n"
            "Deterministic body for test.\n\n"
            "## Source Summary\n\nHyperscaler capex reaccelerating.\n"
        )


# ---------- test --------------------------------------------------------------


@pytest.fixture
def patched_llm(monkeypatch):
    """Patch alpha_xtract.llm.get_llm to always return the deterministic stub."""
    from alpha_xtract import runner as runner_mod

    def fake_get_llm(*_args, **_kwargs):
        return _DeterministicLLM()

    monkeypatch.setattr(runner_mod, "get_llm", fake_get_llm)
    # Also bypass `resolve_api_key` so we don't need a real env var.
    from alpha_xtract.config import Config

    monkeypatch.setattr(Config, "resolve_api_key", lambda self: "sk-test")
    yield


def test_end_to_end_run(cfg, sample_x_payload, patched_llm) -> None:
    fake = _FakeXClient([sample_x_payload])

    summary = run_once(cfg, x_client=fake)

    assert summary.posts_fetched == 2
    assert summary.posts_new == 2
    assert summary.posts_reported == 1
    # One post is ignored, one is reported.
    assert summary.posts_skipped == 0 or summary.posts_skipped == 0

    # Report file is on disk under the per-topic + per-analysis folder.
    reports = cfg.root / cfg.output.reports_dir
    report_files = list(reports.rglob("report.md"))
    assert len(report_files) == 1
    body = report_files[0].read_text(encoding="utf-8")
    assert "Deterministic body" in body
    assert report_files[0].parent.parent.name == "nvda"

    # Index.md exists and lists the new entry.
    index = cfg.root / cfg.output.index_file
    text = index.read_text(encoding="utf-8")
    assert "# Research Index" in text
    assert "NVIDIA AI Capex Signal" in text

    # Second run with the same payload -> no new reports (dedupe).
    fake2 = _FakeXClient([sample_x_payload])
    summary2 = run_once(cfg, x_client=fake2)
    assert summary2.posts_reported == 0
    assert summary2.posts_skipped >= 1


def test_run_usage_propagates_to_runs_table(cfg, sample_x_payload, patched_llm) -> None:
    """Stub-recorded usage flows client tracker -> RunSummary -> persisted run row."""
    fake = _FakeXClient([sample_x_payload])
    summary = run_once(cfg, x_client=fake)

    # Two classify calls (one per post) + one report generate call.
    assert summary.usage is not None
    assert summary.usage.calls == 3
    assert summary.usage.input_tokens == 300
    assert summary.usage.output_tokens == 60
    assert summary.usage.cost_usd == pytest.approx(0.03)

    from alpha_xtract.storage import get_store

    store = get_store(cfg)
    try:
        row = store._conn.execute(
            "SELECT llm_calls, input_tokens, output_tokens, cost_usd FROM runs "
            "ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        assert (row["llm_calls"], row["input_tokens"], row["output_tokens"]) == (3, 300, 60)
        assert row["cost_usd"] == pytest.approx(0.03)
    finally:
        store.close()


def test_images_flow_to_classifier_and_reporter(cfg, monkeypatch) -> None:
    """Pipeline-level image plumbing: photos on the bookmarked post AND on a
    freshly-fetched quoted post are collected in prompt-block order
    (bookmarked -> quoted) and forwarded to both the classify and the report
    LLM calls. Provider-level image support is covered per-client; this pins
    the runner-side wiring."""
    from alpha_xtract import media as media_mod
    from alpha_xtract import runner as runner_mod
    from alpha_xtract.config import Config
    from alpha_xtract.models import ImageData

    cfg.media.analyze_images = True
    # Encode the URL into the payload so order is assertable without bytes.
    monkeypatch.setattr(
        media_mod, "fetch_image", lambda url: ImageData(base64=url, media_type="image/jpeg")
    )

    class _RecordingLLM(_DeterministicLLM):
        def __init__(self) -> None:
            self.images_seen: dict[str, list[ImageData]] = {}

        def complete_json(self, system, user, *, response_model=None, web_search=False, images=None):
            self.images_seen["classify"] = list(images or [])
            return super().complete_json(
                system, user, response_model=response_model, web_search=web_search, images=images
            )

        def generate(self, system, user, *, web_search=False, images=None):
            self.images_seen["report"] = list(images or [])
            return super().generate(system, user, web_search=web_search, images=images)

    llm = _RecordingLLM()
    monkeypatch.setattr(runner_mod, "get_llm", lambda *a, **k: llm)
    monkeypatch.setattr(Config, "resolve_api_key", lambda self: "sk-test")

    payload = {
        "data": [
            {
                "id": "1001",
                "author_id": "u1",
                "text": "NVDA capex read: hyperscalers reaccelerating.",
                "conversation_id": "1001",
                "referenced_tweets": [{"type": "quoted", "id": "2002"}],
                "attachments": {"media_keys": ["m1"]},
            }
        ],
        "includes": {
            "users": [{"id": "u1", "username": "analyst_al"}],
            "media": [
                {
                    "media_key": "m1",
                    "type": "photo",
                    "url": "https://pbs.twimg.com/media/bookmarked.jpg",
                }
            ],
        },
        "meta": {"result_count": 1},
    }

    class _MediaXClient(_FakeXClient):
        def get_tweets(self, ids: list[str]) -> dict:
            return {
                "data": [
                    {
                        "id": i,
                        "author_id": "u99",
                        "text": f"expansion of {i}",
                        "attachments": {"media_keys": ["m2"]},
                    }
                    for i in ids
                ],
                "includes": {
                    "users": [{"id": "u99", "username": "expansion_acct"}],
                    "media": [
                        {
                            "media_key": "m2",
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/quoted.jpg",
                        }
                    ],
                },
            }

    summary = run_once(cfg, x_client=_MediaXClient([payload]))
    assert summary.posts_reported == 1

    expected = [
        "https://pbs.twimg.com/media/bookmarked.jpg",
        "https://pbs.twimg.com/media/quoted.jpg",
    ]
    assert [i.base64 for i in llm.images_seen["classify"]] == expected
    assert [i.base64 for i in llm.images_seen["report"]] == expected


class _TweetMapXClient(_FakeXClient):
    """get_tweets serves from an id -> raw-tweet map; unknown ids are omitted
    (mirrors the real API's behavior for deleted / inaccessible tweets)."""

    def __init__(self, pages: list[dict], tweet_map: dict[str, dict]):
        super().__init__(pages)
        self._tweet_map = tweet_map

    def get_tweets(self, ids: list[str]) -> dict:
        return {
            "data": [self._tweet_map[i] for i in ids if i in self._tweet_map],
            "includes": {"users": [{"id": "u_abc", "username": "abc"}]},
        }


def _rt_payload(rt_id: str, original_id: str) -> dict:
    return {
        "data": [
            {
                "id": rt_id,
                "author_id": "u_xyz",
                "text": "RT @abc: truncated stub the API hands back…",
                "referenced_tweets": [{"type": "retweeted", "id": original_id}],
            }
        ],
        "includes": {"users": [{"id": "u_xyz", "username": "xyz"}]},
        "meta": {"result_count": 1},
    }


def test_pure_retweet_substitutes_original(cfg, patched_llm) -> None:
    """B18: a pure-RT bookmark is processed as its original post — classified
    and reported under the original's id with the wrapper terminally skipped —
    and a mid-thread original gets its upstream chain walked too."""
    tweet_map = {
        "4001": {
            "id": "4001",
            "author_id": "u_abc",
            "text": "NVDA capex read: hyperscalers reaccelerating.",
            "referenced_tweets": [{"type": "replied_to", "id": "4000"}],
        },
        "4000": {"id": "4000", "author_id": "u_abc", "text": "Thread on AI capex."},
    }
    summary = run_once(cfg, x_client=_TweetMapXClient([_rt_payload("3001", "4001")], tweet_map))
    assert summary.posts_reported == 1
    # Count coherence: the substituted original is not a fetched bookmark, so
    # it must not inflate posts_new past posts_fetched.
    assert summary.posts_fetched == 1
    assert summary.posts_new == 1

    from alpha_xtract.storage import get_store

    store = get_store(cfg)
    try:
        # Report and classification belong to the original, not the wrapper.
        assert store.get_report_by_post_id("4001") is not None
        assert store.get_report_by_post_id("3001") is None
        assert store.get_classification("3001") is None
        wrapper_proc = store.get_processing("3001")
        assert wrapper_proc is not None and wrapper_proc.status == "skipped"
        orig_proc = store.get_processing("4001")
        assert orig_proc is not None and orig_proc.status == "reported"
        # The original is a mid-thread reply: its parent was walked + persisted.
        assert store.get_post("4000") is not None
    finally:
        store.close()

    # Re-run: wrapper and original both dedupe — no second report.
    summary2 = run_once(cfg, x_client=_TweetMapXClient([_rt_payload("3001", "4001")], tweet_map))
    assert summary2.posts_reported == 0


def test_retweet_dedupes_against_directly_bookmarked_original(cfg, patched_llm) -> None:
    """An RT of a post that was already bookmarked directly produces no second
    report — dedupe keys on the original's post_id."""
    original = {
        "id": "4001",
        "author_id": "u_abc",
        "text": "NVDA capex read: hyperscalers reaccelerating.",
    }
    direct_payload = {
        "data": [original],
        "includes": {"users": [{"id": "u_abc", "username": "abc"}]},
        "meta": {"result_count": 1},
    }
    summary1 = run_once(cfg, x_client=_TweetMapXClient([direct_payload], {}))
    assert summary1.posts_reported == 1

    summary2 = run_once(
        cfg, x_client=_TweetMapXClient([_rt_payload("3001", "4001")], {"4001": original})
    )
    assert summary2.posts_reported == 0


def test_skip_fetch_defers_rt_wrapper_when_original_unavailable(cfg, patched_llm) -> None:
    """A --skip-fetch resume has no XClient, so a queued RT wrapper whose
    original isn't in the store cannot be substituted. It must stay `queued`
    for the next real fetch run — not be burned as a stub classification."""
    from alpha_xtract.models import Author, Post, PostProcessing
    from alpha_xtract.storage import get_store

    store = get_store(cfg)
    try:
        store.save_raw_post(
            Post(
                post_id="3003",
                author=Author(id="u_xyz", username="xyz"),
                text="RT @abc: truncated stub…",
                retweeted_post_id="4777",
            )
        )
        store.mark_processed(PostProcessing(post_id="3003", status="queued"))
    finally:
        store.close()

    cfg.runtime.skip_fetch = True
    summary = run_once(cfg, x_client=None)
    assert summary.posts_reported == 0

    store = get_store(cfg)
    try:
        proc = store.get_processing("3003")
        assert proc is not None and proc.status == "queued"  # still resumable
        assert store.get_classification("3003") is None  # stub never classified
    finally:
        store.close()


def test_retweet_with_unresolvable_original_processes_stub(cfg, patched_llm) -> None:
    """If the original can't be fetched (deleted account etc.), the RT wrapper
    is processed as-is — conservative: never lose a bookmark."""
    summary = run_once(
        cfg, x_client=_TweetMapXClient([_rt_payload("3002", "4999")], {})  # empty map
    )
    assert summary.posts_reported == 0  # stub text routes to ignore

    from alpha_xtract.storage import get_store

    store = get_store(cfg)
    try:
        # The wrapper itself went through classification (fallback path).
        assert store.get_classification("3002") is not None
        proc = store.get_processing("3002")
        assert proc is not None and proc.markets_related is False
    finally:
        store.close()


def test_skip_fetch_resumes_queued_posts_from_storage(
    cfg, sample_x_payload, patched_llm
) -> None:
    """Regression (bug_001): --skip-fetch must reprocess stored queued/failed posts.

    Previously skip_fetch just yielded an empty iterable, so a crashed run
    whose posts were stuck in `queued` could only be recovered by a manual
    DB edit or by re-fetching from X (which wastes bookmarks-endpoint
    quota).
    """
    # Dry-run first to populate storage with queued posts.
    cfg.runtime.dry_run = True
    fake = _FakeXClient([sample_x_payload])
    run_once(cfg, x_client=fake)

    # Now switch to skip_fetch + real classification. No XClient should be used.
    cfg.runtime.dry_run = False
    cfg.runtime.skip_fetch = True
    summary = run_once(cfg, x_client=None)

    assert summary.posts_fetched == 2  # both queued posts get re-driven
    # save_raw_post already happened during dry-run, so posts_new stays 0.
    assert summary.posts_new == 0
    assert summary.posts_classified >= 1
    assert summary.posts_reported == 1


def test_skip_fetch_with_empty_store_is_noop(cfg, patched_llm) -> None:
    cfg.runtime.skip_fetch = True
    summary = run_once(cfg, x_client=None)
    assert summary.posts_fetched == 0
    assert summary.posts_new == 0
    assert summary.posts_reported == 0


def test_dry_run_leaves_posts_resumable(cfg, sample_x_payload, patched_llm) -> None:
    """Regression: dry-run must not write a terminal status that blocks future runs.

    Prior bug: the dry-run branch wrote status='skipped' for every post, which
    `has_processed_post` treats as terminal — meaning a post touched by a
    dry-run could never be classified/reported by a subsequent real run without
    manual DB cleanup.
    """
    cfg.runtime.dry_run = True
    fake = _FakeXClient([sample_x_payload])

    summary = run_once(cfg, x_client=fake)

    assert summary.posts_fetched == 2
    assert summary.posts_new == 2
    assert summary.posts_classified == 0
    assert summary.posts_reported == 0

    # Every dry-run'd post should still be treated as un-processed so the next
    # real run picks it back up.
    from alpha_xtract.storage import get_store

    store = get_store(cfg)
    try:
        for post_id in ("1001", "1002"):
            assert store.has_processed_post(post_id) is False, (
                f"{post_id} was marked terminal by dry-run"
            )
            processing = store.get_processing(post_id)
            assert processing is not None
            assert processing.status == "queued"
    finally:
        store.close()

    # Second run without dry_run -> same posts get classified and reported.
    cfg.runtime.dry_run = False
    fake2 = _FakeXClient([sample_x_payload])
    summary2 = run_once(cfg, x_client=fake2)
    assert summary2.posts_classified >= 1
    assert summary2.posts_reported == 1
