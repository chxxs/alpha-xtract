"""Unit + lightweight-integration tests for the manual heavy-run feature.

These cover the code-review findings the manual path introduced:
  C1 — regenerating a post with a changed title must update in place, not
       collide on the UNIQUE post_id (sqlite) or append a duplicate row (json).
  S2 — a failed regenerate must not strand the prior report behind a __rN
       archive rename.
  S4 — `failed` posts stay visible in default --all triage (retry candidates).
  N5 — a manual classification with write_report=False can't carry needs_model.
  S3 — --url and --id are mutually exclusive.

All runs use a stubbed XClient + LLM (no network / no real LLM), mirroring
tests/integration/test_runner.py.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from click.testing import CliRunner

import alpha_xtract.manual_markets_runner as mr
from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.manual_markets_runner import (
    ManualDecision,
    ManualRequest,
    build_manual_classification,
    manual_cmd,
    run_manual,
)
from alpha_xtract.models import Author, Post, PostProcessing
from alpha_xtract.storage import get_store

POST_ID = "1001"

PAYLOAD: dict[str, Any] = {
    "data": [
        {
            "id": POST_ID,
            "author_id": "u1",
            "created_at": "2026-04-17T08:00:00.000Z",
            "text": "NVDA capex read: hyperscalers reaccelerating.",
            "conversation_id": POST_ID,
        }
    ],
    "includes": {"users": [{"id": "u1", "username": "analyst_al"}]},
    "meta": {"result_count": 1},
}


# ---------- stubs -------------------------------------------------------------


class _FakeX:
    def __init__(self, pages: list[dict]):
        self._pages = pages

    def me(self) -> dict:
        return {"id": "me"}

    def list_bookmarks(self, user_id: str, max_pages: int = 10) -> Iterator[dict]:
        yield from self._pages

    def list_folders(self, user_id: str) -> list[dict]:
        return []

    def list_folder(self, user_id: str, folder_id: str, **_: Any) -> Iterator[dict]:
        yield {"data": [], "includes": {}}

    def get_tweets(self, ids: list[str]) -> dict:
        return {"data": [], "includes": {}}


class _GoodLLM(BaseLLM):
    def complete_json(self, system, user, *, response_model=None, web_search=False, images=None):
        return {"markets_related": True, "write_report": True, "category": "company_specific",
                "tickers": ["NVDA"], "report_title": "x", "report_slug": "x",
                "tweet_summary": "x", "index_summary": "x"}

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        return "## Body\n\nDeterministic manual body.\n"


class _BadLLM(BaseLLM):
    """generate() always raises so the reporter exhausts retries -> ReportError."""

    def complete_json(self, system, user, *, response_model=None, web_search=False, images=None):
        return {}

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        raise RuntimeError("boom")


def _manual_decider(title: str):
    def decide(post: Post, status) -> ManualDecision:
        cls = build_manual_classification(
            markets_related=True,
            category="company_specific",
            tickers=["NVDA"],
            industries=[],
            macro_topics=[],
            event_type=None,
            title=title,
            write_report=True,
            needs_model=False,
            summary_text="manual sum",
        )
        return ManualDecision("manual", classification=cls)

    return decide


@pytest.fixture
def stub_env(monkeypatch):
    """Patch the LLM factory + api-key resolution; default to a working LLM."""
    monkeypatch.setattr(mr, "get_llm", lambda *a, **k: _GoodLLM())
    monkeypatch.setattr(Config, "resolve_api_key", lambda self: "sk-test")
    return monkeypatch


# ---------- C1: regenerate with a changed title -------------------------------


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_regenerate_changed_title_updates_in_place(cfg, stub_env, backend) -> None:
    cfg.storage.backend = backend

    s1 = run_manual(cfg, ManualRequest(mode="all"), decide=_manual_decider("Title A"), x_client=_FakeX([PAYLOAD]))
    assert s1.posts_reported == 1

    # Regenerate the same post with a DIFFERENT title (=> different slug/report_id).
    s2 = run_manual(
        cfg,
        ManualRequest(mode="all", include_done=True),
        decide=_manual_decider("Title B"),
        x_client=_FakeX([PAYLOAD]),
    )
    assert s2.posts_reported == 1, "regenerate should report, not fail (C1)"
    assert s2.posts_failed == 0

    store = get_store(cfg)
    try:
        rows = [r for r in store.list_reports() if r.post_id == POST_ID]
        assert len(rows) == 1, f"expected one report row per post_id, got {len(rows)}"
        latest = store.get_report_by_post_id(POST_ID)
        assert latest.title == "Title B", "store must surface the regenerated report"
    finally:
        store.close()


# ---------- S2: archive-then-fail must not strand the prior report ------------


def test_failed_regenerate_preserves_prior_report(cfg, stub_env) -> None:
    cfg.storage.backend = "sqlite"

    run_manual(cfg, ManualRequest(mode="all"), decide=_manual_decider("Title A"), x_client=_FakeX([PAYLOAD]))
    store = get_store(cfg)
    try:
        original = (cfg.root / store.get_report_by_post_id(POST_ID).file_path)
    finally:
        store.close()
    assert original.exists()

    # Second run regenerates but report generation fails.
    stub_env.setattr(mr, "get_llm", lambda *a, **k: _BadLLM())
    s2 = run_manual(
        cfg,
        ManualRequest(mode="all", include_done=True),
        decide=_manual_decider("Title B"),
        x_client=_FakeX([PAYLOAD]),
    )
    assert s2.posts_failed == 1

    # Prior report must still be at its original path (archive restored), not
    # stranded behind a __rN rename.
    assert original.exists(), "failed regenerate stranded the prior report (S2)"
    archives = list((cfg.root / cfg.output.reports_dir).rglob("*__r1"))
    assert not archives, "archive should have been restored after failure"


# ---------- atomic regenerate: failure leaves the store untouched -------------


def test_failed_regenerate_leaves_store_untouched(cfg, stub_env) -> None:
    """When regeneration fails, neither the classification row nor the
    processing row may change — the store must keep describing the prior
    (still-on-disk) report rather than a report that was never generated."""
    cfg.storage.backend = "sqlite"

    run_manual(cfg, ManualRequest(mode="all"), decide=_manual_decider("Title A"), x_client=_FakeX([PAYLOAD]))

    stub_env.setattr(mr, "get_llm", lambda *a, **k: _BadLLM())
    s2 = run_manual(
        cfg,
        ManualRequest(mode="all", include_done=True),
        decide=_manual_decider("Title B"),
        x_client=_FakeX([PAYLOAD]),
    )
    assert s2.posts_failed == 1

    store = get_store(cfg)
    try:
        cls = store.get_classification(POST_ID)
        assert cls is not None and cls.report_title == "Title A", (
            "failed regenerate must not persist the new classification"
        )
        proc = store.get_processing(POST_ID)
        assert proc is not None and proc.status == "reported"
        report = store.get_report_by_post_id(POST_ID)
        assert report is not None and report.title == "Title A"
    finally:
        store.close()


# ---------- image scope parity with the daily runner --------------------------


def test_manual_run_attaches_context_images(cfg, stub_env, monkeypatch) -> None:
    """Manual runs share the daily runner's image scope: photos on the
    bookmarked post AND on freshly-fetched quoted context reach the LLM.
    Regression — only the bookmarked post's photos used to be collected."""
    from alpha_xtract import media as media_mod
    from alpha_xtract.models import ImageData

    cfg.media.analyze_images = True
    monkeypatch.setattr(
        media_mod, "fetch_image", lambda url: ImageData(base64=url, media_type="image/jpeg")
    )

    seen: dict[str, list[ImageData]] = {}

    class _RecordingLLM(_GoodLLM):
        def generate(self, system, user, *, web_search=False, images=None) -> str:
            seen["report"] = list(images or [])
            return super().generate(system, user, web_search=web_search, images=images)

    stub_env.setattr(mr, "get_llm", lambda *a, **k: _RecordingLLM())

    payload = {
        "data": [
            {
                "id": POST_ID,
                "author_id": "u1",
                "text": "NVDA capex read: hyperscalers reaccelerating.",
                "conversation_id": POST_ID,
                "referenced_tweets": [{"type": "quoted", "id": "2002"}],
                "attachments": {"media_keys": ["m1"]},
            }
        ],
        "includes": {
            "users": [{"id": "u1", "username": "analyst_al"}],
            "media": [
                {"media_key": "m1", "type": "photo", "url": "https://pbs.twimg.com/media/bm.jpg"}
            ],
        },
        "meta": {"result_count": 1},
    }

    class _MediaX(_FakeX):
        def get_tweets(self, ids: list[str]) -> dict:
            return {
                "data": [
                    {
                        "id": i,
                        "author_id": "u9",
                        "text": "quoted context",
                        "attachments": {"media_keys": ["m2"]},
                    }
                    for i in ids
                ],
                "includes": {
                    "users": [{"id": "u9", "username": "quoted_acct"}],
                    "media": [
                        {"media_key": "m2", "type": "photo", "url": "https://pbs.twimg.com/media/quoted.jpg"}
                    ],
                },
            }

    summary = run_manual(
        cfg, ManualRequest(mode="all"), decide=_manual_decider("Title A"), x_client=_MediaX([payload])
    )
    assert summary.posts_reported == 1
    assert [i.base64 for i in seen["report"]] == [
        "https://pbs.twimg.com/media/bm.jpg",
        "https://pbs.twimg.com/media/quoted.jpg",
    ]


# ---------- S4: failed posts visible in default --all triage ------------------


def test_failed_post_visible_in_default_triage(cfg, stub_env) -> None:
    cfg.storage.backend = "sqlite"
    # Seed a post in `failed` state directly.
    store = get_store(cfg)
    try:
        store.save_raw_post(
            Post(post_id=POST_ID, author=Author(id="u1", username="analyst_al"), text="x")
        )
        store.mark_processed(PostProcessing(post_id=POST_ID, status="failed", last_error="prior"))
    finally:
        store.close()

    seen: list[str] = []

    def decide(post, status) -> ManualDecision:
        seen.append(post.post_id)
        return ManualDecision("skip")

    # Default visibility (include_done=False) must still surface the failed post.
    run_manual(cfg, ManualRequest(mode="all"), decide=decide, x_client=_FakeX([PAYLOAD]))
    assert POST_ID in seen, "failed post should be visible by default (S4)"


# ---------- N5: no report => no model -----------------------------------------


def test_build_classification_drops_model_when_no_report() -> None:
    cls = build_manual_classification(
        markets_related=True,
        category="company_specific",
        tickers=["NVDA"],
        industries=[],
        macro_topics=[],
        event_type=None,
        title="t",
        write_report=False,
        needs_model=True,
        summary_text="",
    )
    assert cls.needs_model is False, "needs_model must be forced off when write_report is False (N5)"


# ---------- narrator: review preview after a failed repair (M1) ---------------


def test_narrator_shows_review_preview_after_failed_repair(cfg, capsys) -> None:
    """M1 regression: a failed repair restores the run-1 workbook and verdict —
    the runner re-emits the bare `model:<grade>` note, and the narrator must
    surface the (matching) review preview off those notes."""
    from alpha_xtract.models import ReportMetadata

    analysis_dir = cfg.root / "reports" / "a"
    analysis_dir.mkdir(parents=True, exist_ok=True)
    report_file = analysis_dir / cfg.output.report_filename
    report_file.write_text("## Thesis\n", encoding="utf-8")
    (analysis_dir / cfg.modeling.xlsx_filename).write_bytes(b"restored")
    (analysis_dir / cfg.modeling.review_filename).write_text(
        "## Verdict\nNeeds rework: fix the WACC reference.\n", encoding="utf-8"
    )
    report = ReportMetadata(
        report_id="r1",
        post_id=POST_ID,
        category="company_specific",
        primary_topic="NVDA",
        title="t",
        summary="s",
        file_path=report_file.relative_to(cfg.root).as_posix(),
    )
    cls = build_manual_classification(
        markets_related=True,
        category="company_specific",
        tickers=["NVDA"],
        industries=[],
        macro_topics=[],
        event_type=None,
        title="t",
        write_report=True,
        needs_model=True,
        summary_text="",
    )

    nar = mr._Narrator(enabled=True)
    nar.model_result(
        cfg,
        report,
        cls,
        builder=object(),  # a build was attempted
        new_notes=[
            f"model:r1:needs_rework {POST_ID}",
            f"model:repair-failed {POST_ID}",
            f"model:needs_rework {POST_ID}",
        ],
    )
    out = capsys.readouterr().out
    assert "model complete" in out, "restored workbook should read as present"
    assert "review (LLM):" in out, "restored verdict must be previewed (M1)"


# ---------- narration must never be load-bearing ------------------------------


def test_narration_failure_does_not_regress_reported_post(cfg, stub_env, monkeypatch) -> None:
    """A crash while printing (closed pipe / bad encoding) must not flip a
    successfully-reported post to `failed` — verbose narration is not
    load-bearing on the processing path."""
    import click as _click

    def _boom(*_a, **_k):
        raise BrokenPipeError("stdout closed")

    monkeypatch.setattr(_click, "echo", _boom)

    summary = run_manual(
        cfg,
        ManualRequest(mode="all"),
        decide=_manual_decider("Title A"),
        x_client=_FakeX([PAYLOAD]),
    )
    assert summary.posts_reported == 1, "report still produced despite print failure"
    assert summary.posts_failed == 0

    store = get_store(cfg)
    try:
        proc = store.get_processing(POST_ID)
        assert proc is not None and proc.status == "reported"
    finally:
        store.close()


# ---------- S3: --url and --id are mutually exclusive -------------------------


def test_url_and_id_mutually_exclusive(fixture_config_path) -> None:
    result = CliRunner().invoke(
        manual_cmd,
        ["--config", str(fixture_config_path), "--url", "https://x.com/a/status/1", "--id", "2"],
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output.lower()
