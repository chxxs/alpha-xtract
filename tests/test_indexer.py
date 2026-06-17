"""Indexer tests."""

from __future__ import annotations

from alpha_xtract.indexer import Indexer
from alpha_xtract.models import ReportMetadata


def _report(**kw) -> ReportMetadata:
    base = dict(
        report_id="rid",
        post_id="pid",
        category="company_specific",
        primary_topic="NVDA",
        title="x",
        summary="y",
        file_path="reports/companies/nvda/2026-04-17__x__pid/report.md",
        created_at="2026-04-17T10:00:00Z",
    )
    base.update(kw)
    return ReportMetadata(**base)


def test_index_groups_and_lists_reports(sqlite_cfg, sqlite_store) -> None:
    sqlite_store.save_report_metadata(
        _report(report_id="a", post_id="p1", title="NVDA A", primary_topic="NVDA")
    )
    sqlite_store.save_report_metadata(
        _report(
            report_id="b",
            post_id="p2",
            title="Rates Update",
            category="global_macro",
            primary_topic="US Rates",
            file_path="reports/macro/us-rates/2026-04-17__r__p2/report.md",
        )
    )
    path = Indexer(sqlite_cfg, sqlite_store).rebuild()
    text = path.read_text(encoding="utf-8")
    assert "# Research Index" in text
    assert "## Companies" in text
    assert "## Global Macro" in text
    assert "### NVDA" in text
    assert "### US Rates" in text
    assert "NVDA A" in text and "Rates Update" in text
    assert "Total reports: 2" in text


def test_index_renders_empty_sections(sqlite_cfg, sqlite_store) -> None:
    text = Indexer(sqlite_cfg, sqlite_store).render([])
    assert "_No reports yet._" in text
    assert "Total reports: 0" in text


def test_index_flat_mode_skips_category_headings(sqlite_cfg) -> None:
    """Regression (bug_003): group_by_category=False should emit a flat date-sorted list."""
    sqlite_cfg.index.group_by_category = False
    reports = [
        _report(
            report_id="a",
            post_id="p1",
            title="Older NVDA",
            created_at="2026-04-15T10:00:00Z",
        ),
        _report(
            report_id="b",
            post_id="p2",
            title="Newer Rates",
            category="global_macro",
            primary_topic="US Rates",
            file_path="reports/macro/us-rates/2026-04-17__r__p2/report.md",
            created_at="2026-04-17T10:00:00Z",
        ),
    ]
    # Pass a dummy store — we're calling the pure render method directly.
    from alpha_xtract.storage import get_store

    text = Indexer(sqlite_cfg, get_store(sqlite_cfg)).render(reports)

    assert "## Companies" not in text
    assert "## Global Macro" not in text
    assert "### NVDA" not in text
    # Both reports should still appear, with the newer one first (reverse-date).
    older_idx = text.index("Older NVDA")
    newer_idx = text.index("Newer Rates")
    assert newer_idx < older_idx
    assert "Total reports: 2" in text


def test_index_flat_mode_with_no_reports(sqlite_cfg) -> None:
    sqlite_cfg.index.group_by_category = False
    from alpha_xtract.storage import get_store

    text = Indexer(sqlite_cfg, get_store(sqlite_cfg)).render([])
    assert "_No reports yet._" in text
    # No category heading should appear in flat mode even when empty.
    assert "## Companies" not in text
    assert "Total reports: 0" in text


def test_index_links_workbook_when_present(sqlite_cfg, sqlite_store) -> None:
    report = _report(report_id="a", post_id="p1", title="NVDA A")
    sqlite_store.save_report_metadata(report)
    # Drop an Excel model in the report's leaf folder, as the modeling stage would.
    leaf = (sqlite_cfg.root / report.file_path).parent
    leaf.mkdir(parents=True, exist_ok=True)
    (leaf / sqlite_cfg.modeling.xlsx_filename).write_bytes(b"xlsx")

    text = Indexer(sqlite_cfg, sqlite_store).rebuild().read_text(encoding="utf-8")
    assert "[Excel model](" in text
    assert sqlite_cfg.modeling.xlsx_filename in text


def test_index_omits_workbook_when_absent(sqlite_cfg, sqlite_store) -> None:
    sqlite_store.save_report_metadata(_report(report_id="a", post_id="p1"))
    text = Indexer(sqlite_cfg, sqlite_store).rebuild().read_text(encoding="utf-8")
    assert "Excel model" not in text
