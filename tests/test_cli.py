"""CLI tests for the summarize command + run mode-dispatch (stubbed runners)."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from alpha_xtract.cli import main
from alpha_xtract.runner import RunSummary
from alpha_xtract.summarize_runner import SummarizeSummary

runner = CliRunner()


def test_summarize_cmd_applies_overrides(fixture_config_path: Path, monkeypatch) -> None:
    captured: dict = {}

    def fake_run_summarize(cfg, request, **_):
        captured["cfg"] = cfg
        captured["request"] = request
        return SummarizeSummary(posts_fetched=3, summarized=2, files_written=["reports/summaries/x/summary.md"])

    monkeypatch.setattr("alpha_xtract.cli.run_summarize", fake_run_summarize)

    result = runner.invoke(
        main,
        ["summarize", "--config", str(fixture_config_path),
         "--each", "--topic", "AI semis", "--max-posts", "5", "--no-remove-dupes",
         "--user", "alice"],
    )
    assert result.exit_code == 0, result.output
    cfg = captured["cfg"]
    assert cfg.summarize.granularity == "each"
    assert cfg.summarize.topic == "AI semis"
    assert cfg.summarize.max_posts == 5
    assert cfg.summarize.remove_dupes is False
    assert captured["request"].usernames == ["alice"]
    assert "summarized=2" in result.output
    assert "reports/summaries/x/summary.md" in result.output


def test_summarize_rejects_zero_max_posts(fixture_config_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("alpha_xtract.cli.run_summarize", lambda *a, **k: SummarizeSummary())
    result = runner.invoke(
        main, ["summarize", "--config", str(fixture_config_path), "--max-posts", "0"]
    )
    assert result.exit_code != 0
    assert "max-posts" in result.output.lower()


def test_summarize_topic_requires_topic_prompts(fixture_config_path: Path, monkeypatch) -> None:
    # Removing a topic_filter prompt must fail fast once --topic turns it on.
    (fixture_config_path.parent / "prompts" / "summarize" / "topic_filter_user.md").unlink()
    monkeypatch.setattr("alpha_xtract.cli.run_summarize", lambda *a, **k: SummarizeSummary())
    result = runner.invoke(
        main, ["summarize", "--config", str(fixture_config_path), "--topic", "AI"]
    )
    assert result.exit_code != 0
    assert "topic_filter_user" in str(result.exception)


def test_run_dispatches_to_summarize_when_mode_summarize(
    fixture_config_path: Path, monkeypatch
) -> None:
    raw = fixture_config_path.read_text().replace("mode: markets", "mode: summarize")
    fixture_config_path.write_text(raw)

    called: dict = {}
    monkeypatch.setattr(
        "alpha_xtract.cli.run_summarize",
        lambda cfg, request, **k: called.__setitem__("summarize", True) or SummarizeSummary(),
    )
    monkeypatch.setattr(
        "alpha_xtract.cli.run_once",
        lambda cfg, **k: called.__setitem__("markets", True) or RunSummary(),
    )

    result = runner.invoke(main, ["run", "--config", str(fixture_config_path)])
    assert result.exit_code == 0, result.output
    assert called.get("summarize") is True
    assert "markets" not in called


def test_run_uses_markets_by_default(fixture_config_path: Path, monkeypatch) -> None:
    called: dict = {}
    monkeypatch.setattr(
        "alpha_xtract.cli.run_once",
        lambda cfg, **k: called.__setitem__("markets", True) or RunSummary(),
    )
    monkeypatch.setattr(
        "alpha_xtract.cli.run_summarize",
        lambda cfg, request, **k: called.__setitem__("summarize", True) or SummarizeSummary(),
    )
    result = runner.invoke(main, ["run", "--config", str(fixture_config_path)])
    assert result.exit_code == 0, result.output
    assert called.get("markets") is True
    assert "summarize" not in called


def test_run_summarize_ignores_dry_run_flag(fixture_config_path: Path, monkeypatch) -> None:
    raw = fixture_config_path.read_text().replace("mode: markets", "mode: summarize")
    fixture_config_path.write_text(raw)
    monkeypatch.setattr("alpha_xtract.cli.run_summarize", lambda *a, **k: SummarizeSummary())
    result = runner.invoke(
        main, ["run", "--config", str(fixture_config_path), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "markets-only and ignored" in result.output
