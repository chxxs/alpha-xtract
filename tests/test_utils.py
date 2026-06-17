"""Unit tests for small utility helpers."""

from __future__ import annotations

from pathlib import Path

from alpha_xtract.utils.dates import date_stamp, iso_utc, parse_x_datetime
from alpha_xtract.utils.files import atomic_write_text, slugify
from alpha_xtract.utils.hashing import report_id_for, stable_short_id
from alpha_xtract.utils.markdown import escape_link_text, front_matter


def test_slugify_basic() -> None:
    assert slugify("NVIDIA — AI Capex Demand") == "nvidia-ai-capex-demand"
    assert slugify("") == "untitled"
    assert slugify("!!!") == "untitled"
    assert slugify("español cañón") == "espanol-canon"


def test_slugify_truncates() -> None:
    long = "x" * 500
    out = slugify(long, max_len=32)
    assert len(out) <= 32


def test_date_stamp_is_yyyy_mm_dd() -> None:
    stamp = date_stamp()
    assert len(stamp) == 10 and stamp[4] == "-" and stamp[7] == "-"


def test_iso_utc_has_z_suffix() -> None:
    assert iso_utc().endswith("Z")


def test_parse_x_datetime() -> None:
    dt = parse_x_datetime("2026-04-17T08:00:00.000Z")
    assert dt is not None and dt.year == 2026
    assert parse_x_datetime(None) is None
    assert parse_x_datetime("not-a-date") is None


def test_stable_short_id_deterministic() -> None:
    assert stable_short_id("x") == stable_short_id("x")
    assert stable_short_id("x") != stable_short_id("y")


def test_report_id_combines_post_and_slug() -> None:
    rid = report_id_for("1001", "nvidia")
    assert len(rid) == 16
    assert rid != report_id_for("1001", "amd")


def test_escape_link_text() -> None:
    assert escape_link_text("A [b] thing") == "A \\[b\\] thing"


def test_front_matter_round_trips() -> None:
    out = front_matter({"tickers": ["NVDA"], "primary": "NVIDIA"})
    assert out.startswith("---\n")
    assert out.endswith("---\n")
    assert "NVDA" in out


def test_atomic_write_text(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "foo.md"
    atomic_write_text(target, "hello")
    assert target.read_text() == "hello"
    atomic_write_text(target, "world")
    assert target.read_text() == "world"
