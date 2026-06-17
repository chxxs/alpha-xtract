"""Dedup behavior: already-processed posts are skipped on subsequent runs."""

from __future__ import annotations

from alpha_xtract.models import (
    Classification,
    PostProcessing,
    ReportMetadata,
)
from alpha_xtract.storage.base import BaseStore


def test_skips_after_reported(sqlite_store: BaseStore, sample_post) -> None:
    sqlite_store.save_raw_post(sample_post)
    sqlite_store.save_classification(
        sample_post.post_id,
        Classification(
            markets_related=True,
            write_report=True,
            category="company_specific",
            tickers=["NVDA"],
            tweet_summary="s",
            report_title="t",
            report_slug="t",
            index_summary="i",
        ),
    )
    sqlite_store.save_report_metadata(
        ReportMetadata(
            report_id="r",
            post_id=sample_post.post_id,
            category="company_specific",
            primary_topic="NVDA",
            title="t",
            summary="s",
            file_path="reports/x/y/report.md",
        )
    )
    sqlite_store.mark_processed(
        PostProcessing(post_id=sample_post.post_id, status="reported")
    )
    assert sqlite_store.has_processed_post(sample_post.post_id) is True
    assert sqlite_store.get_report_by_post_id(sample_post.post_id) is not None


def test_failed_row_still_counts_as_processed(sqlite_store: BaseStore) -> None:
    sqlite_store.mark_processed(
        PostProcessing(post_id="x1", status="failed", last_error="boom")
    )
    assert sqlite_store.has_processed_post("x1") is True


def test_queued_does_not_count_as_processed(sqlite_store: BaseStore) -> None:
    sqlite_store.mark_processed(PostProcessing(post_id="x1", status="queued"))
    assert sqlite_store.has_processed_post("x1") is False
