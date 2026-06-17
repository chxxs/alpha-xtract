"""Verify both storage backends satisfy the same BaseStore contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from alpha_xtract.config import load_config
from alpha_xtract.models import Classification, PostProcessing, ReportMetadata, RunRecord
from alpha_xtract.storage.base import BaseStore


@pytest.fixture(params=["sqlite", "json"])
def store(request, fixture_config_path: Path):
    # Load a fresh Config per parametrization so the two backends don't race
    # on the same in-memory Config instance (prior bug: both iterations ended
    # up running JsonStore because sqlite_cfg / json_cfg mutated a shared cfg).
    from alpha_xtract.storage import get_store

    cfg = load_config(fixture_config_path)
    cfg.storage.backend = request.param
    s = get_store(cfg)
    yield s
    s.close()


def test_post_roundtrip(store: BaseStore, sample_post) -> None:
    assert store.get_post(sample_post.post_id) is None
    store.save_raw_post(sample_post)
    got = store.get_post(sample_post.post_id)
    assert got is not None
    assert got.post_id == sample_post.post_id
    assert got.text == sample_post.text
    assert got.author.username == sample_post.author.username


def test_media_never_persisted(store: BaseStore) -> None:
    # Photo URLs / alt text are private-bookmark-derived and must never hit disk
    # (the JSON backend serializes the whole Post). Both backends must drop media.
    from alpha_xtract.models import Author, MediaItem, Post

    post = Post(
        post_id="m1",
        author=Author(id="u", username="al"),
        text="has a chart",
        media=[
            MediaItem(
                media_key="k",
                type="photo",
                url="https://pbs.twimg.com/media/a.jpg",
                alt_text="revenue chart",
            )
        ],
    )
    store.save_raw_post(post)
    got = store.get_post("m1")
    assert got is not None
    assert got.media == []


def test_post_full_fidelity_roundtrip(store: BaseStore) -> None:
    # Author name/verified/description and referenced_tweet_ids must survive a
    # round-trip on BOTH backends (SQLite previously dropped them).
    from alpha_xtract.models import Author, Post

    post = Post(
        post_id="ff1",
        author=Author(
            id="u9",
            username="analyst",
            name="The Analyst",
            verified=True,
            description="markets commentary",
        ),
        text="full fidelity",
        referenced_tweet_ids=["100", "200"],
        retweeted_post_id="100",
    )
    store.save_raw_post(post)
    got = store.get_post("ff1")
    assert got is not None
    assert got.author.name == "The Analyst"
    assert got.author.verified is True
    assert got.author.description == "markets commentary"
    assert got.referenced_tweet_ids == ["100", "200"]
    assert got.retweeted_post_id == "100"


def test_article_excerpt_persisted_full_body_dropped(store: BaseStore) -> None:
    # Only the article title + 400-char excerpt persist; the full body rides the
    # ephemeral `article_text` field and must never hit storage (like media).
    from alpha_xtract.models import Author, ContextPackage, Post

    full = "Z" * 500
    store.save_raw_post(
        Post(
            post_id="art1",
            author=Author(id="u", username="jasonschips"),
            text="https://t.co/abc",
            article_title="CPO Supply Chain 101",
            article_excerpt=full[:400],
            article_text=full,
        )
    )
    got = store.get_post("art1")
    assert got is not None
    assert got.article_title == "CPO Supply Chain 101"
    assert got.article_excerpt == full[:400]
    assert got.article_text == ""  # ephemeral — never persisted

    # A reloaded article (e.g. quoted / --skip-fetch resume) surfaces only the
    # excerpt in the prompt, never the full body it no longer carries.
    block = ContextPackage(post=got).to_prompt_block()
    assert full[:400] in block
    assert full not in block


def test_resave_preserves_inserted_at_and_folder(store: BaseStore) -> None:
    # A bookmark re-encountered as expansion context (no folder, later time)
    # must keep its first-seen inserted_at and its known source_folder on both
    # backends (mirrors SQLite ON CONFLICT; JSON previously overwrote wholesale).
    from alpha_xtract.models import Author, Post

    store.save_raw_post(
        Post(
            post_id="rs1",
            author=Author(id="u", username="al"),
            text="bookmarked with folder",
            source_folder="semis",
            inserted_at="2026-01-01T00:00:00Z",
        )
    )
    store.save_raw_post(
        Post(
            post_id="rs1",
            author=Author(id="u", username="al"),
            text="bookmarked with folder",
            source_folder=None,
            inserted_at="2026-02-02T00:00:00Z",
        )
    )
    got = store.get_post("rs1")
    assert got is not None
    assert got.inserted_at == "2026-01-01T00:00:00Z"  # first-seen kept
    assert got.source_folder == "semis"  # not wiped by the context re-save


def test_processing_and_dedupe(store: BaseStore) -> None:
    assert store.has_processed_post("x1") is False
    store.mark_processed(PostProcessing(post_id="x1", status="queued"))
    # `queued` is not terminal — don't consider it processed.
    assert store.has_processed_post("x1") is False
    store.mark_processed(PostProcessing(post_id="x1", status="reported"))
    assert store.has_processed_post("x1") is True


def test_classification_roundtrip(store: BaseStore) -> None:
    c = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        tweet_summary="s",
        report_title="t",
        report_slug="t",
        index_summary="i",
    )
    store.save_classification("p1", c)
    got = store.get_classification("p1")
    assert got is not None
    assert got.tickers == ["NVDA"]
    assert got.category == "company_specific"


def test_report_roundtrip(store: BaseStore) -> None:
    r = ReportMetadata(
        report_id="abc",
        post_id="p1",
        category="company_specific",
        primary_topic="NVDA",
        title="t",
        summary="s",
        file_path="reports/companies/NVDA/x/report.md",
    )
    store.save_report_metadata(r)
    assert store.get_report_by_post_id("p1") is not None
    assert len(store.list_reports()) == 1
    # Re-save same report_id should not duplicate.
    store.save_report_metadata(r)
    assert len(store.list_reports()) == 1


def test_run_roundtrip(store: BaseStore) -> None:
    r = RunRecord(run_id="run1", started_at="2026-04-17T00:00:00Z")
    store.start_run(r)
    r.finished_at = "2026-04-17T00:05:00Z"
    r.status = "succeeded"
    r.posts_fetched = 3
    r.posts_new = 2
    r.posts_reported = 1
    r.llm_calls = 4
    r.input_tokens = 1200
    r.output_tokens = 300
    r.cache_read_tokens = 900
    r.cache_write_tokens = 100
    r.cost_usd = 0.42
    store.finish_run(r)
    # Both backends should be tolerant of update-then-finish with no exception.


def test_run_usage_persisted_sqlite(sqlite_store) -> None:
    r = RunRecord(
        run_id="ru",
        started_at="2026-04-17T00:00:00Z",
        llm_calls=2,
        input_tokens=1000,
        output_tokens=250,
        cache_read_tokens=400,
        cache_write_tokens=50,
        cost_usd=0.1234,
    )
    sqlite_store.finish_run(r)
    row = sqlite_store._conn.execute(
        "SELECT llm_calls, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, cost_usd FROM runs WHERE run_id = 'ru'"
    ).fetchone()
    assert (row["llm_calls"], row["input_tokens"], row["output_tokens"]) == (2, 1000, 250)
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == (400, 50)
    assert row["cost_usd"] == 0.1234
    sqlite_store.close()


def test_run_usage_persisted_json(json_store) -> None:
    import json as _json

    r = RunRecord(run_id="ru", started_at="2026-04-17T00:00:00Z", llm_calls=3, cost_usd=1.5)
    json_store.finish_run(r)
    data = _json.loads(json_store.runs_file.read_text(encoding="utf-8"))
    row = next(x for x in data if x["run_id"] == "ru")
    assert row["llm_calls"] == 3
    assert row["cost_usd"] == 1.5
    json_store.close()


def test_runs_migration_adds_usage_columns(tmp_path) -> None:
    """A DB created before usage tracking gains the columns on open; old rows read NULL."""
    import sqlite3

    from alpha_xtract.storage.sqlite_store import SqliteStore

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT,
            status TEXT, posts_fetched INTEGER, posts_new INTEGER,
            posts_reported INTEGER, notes TEXT
        );
        INSERT INTO runs (run_id, started_at, status) VALUES ('old1', '2026-01-01T00:00:00Z', 'succeeded');
        """
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db)
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(runs)")}
    assert {
        "llm_calls",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
    } <= cols
    row = store._conn.execute("SELECT * FROM runs WHERE run_id = 'old1'").fetchone()
    assert row["status"] == "succeeded"  # pre-existing row intact
    assert row["llm_calls"] is None  # no backfill
    store.close()


def test_posts_migration_adds_retweeted_column_and_backfills(tmp_path) -> None:
    """A DB created before retweet handling gains the column on open. Unlike the
    author sub-fields, retweeted_post_id is recoverable from raw_json — so the
    migration backfills it, letting a pre-feature queued RT wrapper redirect."""
    import json as json_mod
    import sqlite3

    from alpha_xtract.storage.sqlite_store import SqliteStore

    rt_raw = json_mod.dumps(
        {
            "id": "old_rt",
            "text": "RT @abc: stub…",
            "referenced_tweets": [{"type": "retweeted", "id": "888"}],
        }
    )
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        f"""
        CREATE TABLE posts (
            post_id TEXT PRIMARY KEY, author_id TEXT, author_username TEXT,
            created_at TEXT, text TEXT, raw_json TEXT, source_folder TEXT,
            source_folder_id TEXT, quoted_post_id TEXT, parent_post_id TEXT,
            conversation_id TEXT, inserted_at TEXT
        );
        INSERT INTO posts (post_id, text) VALUES ('old1', 'pre-migration row');
        INSERT INTO posts (post_id, text, raw_json) VALUES ('old_rt', 'RT @abc: stub…', '{rt_raw}');
        """
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db)
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(posts)")}
    assert "retweeted_post_id" in cols
    # Non-RT row: nothing to backfill.
    got = store.get_post("old1")
    assert got is not None and got.retweeted_post_id is None
    # RT row: backfilled from raw_json.
    rt = store.get_post("old_rt")
    assert rt is not None and rt.retweeted_post_id == "888"
    store.close()

    # Idempotent: reopening leaves the backfilled value intact.
    store2 = SqliteStore(db)
    rt2 = store2.get_post("old_rt")
    assert rt2 is not None and rt2.retweeted_post_id == "888"
    store2.close()


def test_classifications_has_no_created_at_column(sqlite_store) -> None:
    # The write-only created_at column was dropped for parity with the JSON store.
    cols = {
        r["name"]
        for r in sqlite_store._conn.execute("PRAGMA table_info(classifications)")
    }
    assert "created_at" not in cols
    sqlite_store.close()


def test_start_run_preserves_counts_sqlite(sqlite_store) -> None:
    r = RunRecord(run_id="rc", started_at="2026-04-17T00:00:00Z")
    sqlite_store.start_run(r)
    r.posts_fetched, r.posts_new, r.posts_reported = 5, 4, 2
    sqlite_store.finish_run(r)
    # A second start_run (crash-restart) must not clobber recorded counts.
    sqlite_store.start_run(RunRecord(run_id="rc", started_at="2026-04-17T01:00:00Z"))
    row = sqlite_store._conn.execute(
        "SELECT posts_fetched, posts_new, posts_reported, started_at "
        "FROM runs WHERE run_id = 'rc'"
    ).fetchone()
    assert (row["posts_fetched"], row["posts_new"], row["posts_reported"]) == (5, 4, 2)
    assert row["started_at"] == "2026-04-17T01:00:00Z"
    sqlite_store.close()


def test_start_run_preserves_counts_json(json_store) -> None:
    import json as _json

    r = RunRecord(run_id="rc", started_at="2026-04-17T00:00:00Z")
    json_store.start_run(r)
    r.posts_fetched, r.posts_new, r.posts_reported = 5, 4, 2
    json_store.finish_run(r)
    json_store.start_run(RunRecord(run_id="rc", started_at="2026-04-17T01:00:00Z"))
    data = _json.loads(json_store.runs_file.read_text(encoding="utf-8"))
    row = next(x for x in data if x["run_id"] == "rc")
    assert (row["posts_fetched"], row["posts_new"], row["posts_reported"]) == (5, 4, 2)
    assert row["started_at"] == "2026-04-17T01:00:00Z"
    json_store.close()
