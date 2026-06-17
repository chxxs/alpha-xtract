"""Command-line entry point — `xresearch ...`

Commands:
  auth               One-time OAuth 2.0 PKCE handshake; persists tokens.
  run                Fetch + classify + report + rebuild index (or, when
                     mode=summarize, run the bookmark-digest workflow).
  summarize          Summarize bookmarks into a digest (combined or per-post),
                     optionally narrowed to a topic. Lighter sibling of `run`.
  manual             Human-in-the-loop heavy run: triage bookmarks / a single post by hand.
  rebuild-index      Regenerate reports/index.md from stored report metadata.
  validate-config    Load and validate your config without touching state.
  backfill           Like `run` but forces a full paginated scan for the last N days.

`run`, `summarize`, and `backfill` all support runtime filters: --user / --since
/ --until / --date to restrict a manual invocation to specific authors or date
windows. See README.md for usage examples.
"""

from __future__ import annotations

import os
import sys

import click

from alpha_xtract.config import Config, load_config, require_summarize_prompts
from alpha_xtract.logging_config import configure_logging
from alpha_xtract.manual_markets_runner import manual_cmd
from alpha_xtract.runner import run_index_only, run_once
from alpha_xtract.summarize_runner import SummarizeRequest, run_summarize
from alpha_xtract.x_oauth import interactive_login


@click.group()
@click.version_option(package_name="alpha-xtract")
def main() -> None:
    """alpha-xtract — daily X bookmark -> LLM research pipeline."""


# ---------- helpers ----------------------------------------------------------


def _load(config_path: str) -> Config:
    cfg = load_config(config_path)
    configure_logging(cfg.runtime.log_level)
    return cfg


# Shared --config option — every command needs it with the same semantics.
_config_option = click.option(
    "--config", "config_path", required=True, type=click.Path(exists=True)
)


def _filter_options(func):
    """Shared --user / --since / --until / --date flags for run + backfill."""
    func = click.option(
        "--user",
        "-u",
        "usernames",
        multiple=True,
        help="Only process tweets from this author (X username, without @). Repeatable.",
    )(func)
    func = click.option(
        "--since",
        "since",
        default=None,
        help="Only tweets with created_at on or after this UTC date (YYYY-MM-DD).",
    )(func)
    func = click.option(
        "--until",
        "until",
        default=None,
        help="Only tweets with created_at on or before this UTC date (YYYY-MM-DD).",
    )(func)
    func = click.option(
        "--date",
        "dates",
        multiple=True,
        help="Only tweets whose created_at UTC date matches. Repeatable. Mutually exclusive with --since/--until.",
    )(func)
    return func


def _apply_filters(cfg: Config, usernames, since, until, dates) -> None:
    """Push CLI filter flags into cfg.runtime. Validates mutual exclusion early."""
    if dates and (since or until):
        raise click.UsageError("--date is mutually exclusive with --since / --until")
    cfg.runtime.filter_usernames = list(usernames)
    cfg.runtime.filter_since = since
    cfg.runtime.filter_until = until
    cfg.runtime.filter_dates = list(dates)


def _summarize_and_echo(cfg: Config, usernames, since, until, dates) -> None:
    """Run the summarize workflow and print a one-line summary + artifacts."""
    request = SummarizeRequest(
        usernames=list(usernames), since=since, until=until, dates=list(dates)
    )
    summary = run_summarize(cfg, request)
    line = (
        f"Summarize complete: fetched={summary.posts_fetched} "
        f"skipped_dupes={summary.skipped_dupes} "
        f"topic_checked={summary.topic_checked} matched={summary.topic_matched} "
        f"summarized={summary.summarized} files={len(summary.files_written)}"
    )
    if summary.truncated:
        line += f" truncated={summary.truncated}"
    click.echo(line)
    for path in summary.files_written:
        click.echo(f"  -> {path}")
    if summary.notes:
        click.echo("  notes: " + "; ".join(summary.notes))
    if summary.usage is not None and summary.usage.calls:
        click.echo(f"LLM usage: {summary.usage.format_line()}")


# ---------- commands ---------------------------------------------------------


@main.command("validate-config")
@_config_option
def validate_config(config_path: str) -> None:
    """Load and validate the config file. Non-zero exit on error."""
    try:
        cfg = _load(config_path)
    except Exception as e:
        click.echo(f"Config invalid: {e}", err=True)
        sys.exit(1)
    click.echo(f"Config OK. Project root: {cfg.root}")
    click.echo(f"Storage backend: {cfg.storage.backend}")
    click.echo(f"LLM: {cfg.llm.provider}/{cfg.llm.model}")


@main.command("auth")
@_config_option
@click.option("--no-browser", is_flag=True, help="Do not auto-open the authorize URL.")
def auth_cmd(config_path: str, no_browser: bool) -> None:
    """Run a one-time OAuth 2.0 PKCE handshake. Persists tokens to the cache path."""
    cfg = _load(config_path)
    client_id = os.environ.get("X_CLIENT_ID")
    if not client_id:
        click.echo("X_CLIENT_ID env var not set. Copy .env.example to .env and fill it in.", err=True)
        sys.exit(2)
    redirect_uri = os.environ.get("X_REDIRECT_URI", "http://127.0.0.1:8765/callback")
    client_secret = os.environ.get("X_CLIENT_SECRET") or None
    token_path = cfg.abs_path(cfg.x.token_cache_path)
    tokens = interactive_login(
        client_id=client_id,
        redirect_uri=redirect_uri,
        token_cache_path=token_path,
        client_secret=client_secret,
        open_browser=not no_browser,
    )
    click.echo(f"Saved tokens to {token_path}")
    click.echo(f"Scope: {tokens.scope}")


@main.command("run")
@_config_option
@click.option("--dry-run", is_flag=True, help="Fetch + persist posts but skip LLM calls.")
@click.option("--skip-fetch", is_flag=True, help="Skip X API; process only what is already stored.")
@_filter_options
def run_cmd(
    config_path: str,
    dry_run: bool,
    skip_fetch: bool,
    usernames: tuple[str, ...],
    since: str | None,
    until: str | None,
    dates: tuple[str, ...],
) -> None:
    """One full daily run: fetch bookmarks, classify, report, rebuild index.

    When config sets mode=summarize, this dispatches to the bookmark-digest
    workflow instead (so a scheduled job flips workflows via config alone).
    """
    cfg = _load(config_path)
    _apply_filters(cfg, usernames, since, until, dates)
    if cfg.mode == "summarize":
        if dry_run or skip_fetch:
            click.echo(
                "Note: --dry-run / --skip-fetch are markets-only and ignored "
                "under mode=summarize.",
                err=True,
            )
        _summarize_and_echo(cfg, usernames, since, until, dates)
        return
    if dry_run:
        cfg.runtime.dry_run = True
    if skip_fetch:
        cfg.runtime.skip_fetch = True
    summary = run_once(cfg)
    click.echo(
        f"Run complete: fetched={summary.posts_fetched} "
        f"new={summary.posts_new} classified={summary.posts_classified} "
        f"reported={summary.posts_reported} skipped={summary.posts_skipped} "
        f"failed={summary.posts_failed}"
    )
    if summary.usage is not None and summary.usage.calls:
        click.echo(f"LLM usage: {summary.usage.format_line()}")


@main.command("rebuild-index")
@_config_option
def rebuild_index_cmd(config_path: str) -> None:
    """Rebuild reports/index.md from stored report metadata. No network calls."""
    cfg = _load(config_path)
    out = run_index_only(cfg)
    click.echo(f"Rebuilt index: {out}")


@main.command("backfill")
@_config_option
@click.option("--days", default=7, show_default=True, help="(Advisory) report bucket for the run notes.")
@_filter_options
def backfill_cmd(
    config_path: str,
    days: int,
    usernames: tuple[str, ...],
    since: str | None,
    until: str | None,
    dates: tuple[str, ...],
) -> None:
    """Force a full paginated scan. Dedupe still applies at the post_id level."""
    cfg = _load(config_path)
    cfg.x.max_pages = max(cfg.x.max_pages, 25)
    _apply_filters(cfg, usernames, since, until, dates)
    summary = run_once(cfg)
    click.echo(
        f"Backfill window ≈ {days}d; fetched={summary.posts_fetched} "
        f"new={summary.posts_new} reported={summary.posts_reported}"
    )


@main.command("summarize")
@_config_option
@click.option("--topic", default=None, help="Only summarize bookmarks a lightweight yes/no check finds relevant to this topic/keyword.")
@click.option("--each/--all", "each_mode", default=None, help="--each: one summary per bookmark; --all: one combined digest. Overrides config.")
@click.option("--max-posts", "max_posts", type=int, default=None, help="Cap bookmarks summarized this run (newest first). Overrides config.")
@click.option("--remove-dupes/--no-remove-dupes", "remove_dupes", default=None, help="Skip / re-include bookmarks already summarized. Overrides config.")
@_filter_options
def summarize_cmd(
    config_path: str,
    topic: str | None,
    each_mode: bool | None,
    max_posts: int | None,
    remove_dupes: bool | None,
    usernames: tuple[str, ...],
    since: str | None,
    until: str | None,
    dates: tuple[str, ...],
) -> None:
    """Summarize bookmarks into a markdown digest (combined or per-post).

    Examples:
      xresearch summarize --config config/run_config.yaml                  # combined digest of new bookmarks
      xresearch summarize --config config/run_config.yaml --each           # one summary per bookmark
      xresearch summarize --config config/run_config.yaml --topic "AI semis"  # topic-filtered digest
      xresearch summarize --config config/run_config.yaml --since 2026-06-01 --no-remove-dupes
    """
    cfg = _load(config_path)
    _apply_filters(cfg, usernames, since, until, dates)  # validates --date vs --since/--until
    if topic is not None:
        cfg.summarize.topic = topic
    if each_mode is not None:
        cfg.summarize.granularity = "each" if each_mode else "all"
    if max_posts is not None:
        if max_posts < 1:
            raise click.UsageError("--max-posts must be >= 1")
        cfg.summarize.max_posts = max_posts
    if remove_dupes is not None:
        cfg.summarize.remove_dupes = remove_dupes
    # Validate prompts now that --topic may have turned the filter on/off.
    require_summarize_prompts(cfg, need_topic=bool(cfg.summarize.topic.strip()))
    _summarize_and_echo(cfg, usernames, since, until, dates)


# `manual` is a standalone click.command defined in manual_markets_runner.py; register
# it on the group here so it shares the `xresearch` entry point with the rest.
main.add_command(manual_cmd)


def _entry() -> None:
    # Exposed for `python -m alpha_xtract` friendliness.
    main(prog_name="xresearch")


if __name__ == "__main__":  # pragma: no cover
    _entry()
