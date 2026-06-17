"""Summarize workflow orchestrator — a lighter sibling of `runner.run_once`.

Turns the user's bookmarks into a markdown digest instead of per-post reports.
Like `manual_markets_runner`, it reuses the markets pipeline's building blocks rather
than duplicating them — `runner._fetch_all`, `filters.filter_posts`,
`ContextExpander`, `get_store`, `get_llm` — and leaves `runner.py` / `reporter.py`
untouched.

Pipeline:
  1. fetch bookmarks (reusing the markets sweep) + apply author/date filters
  2. substitute pure retweets for their originals (digest quality + dedupe)
  3. drop duplicates per the JSON state tracker (`remove_dupes`)
  4. if a topic is set, run the lightweight yes/no TopicFilter and keep matches
  5. sort newest-first and cap at `max_posts` (loud truncation note)
  6. expand thread/quote context and write the digest(s) under `output_dir`
  7. record state (which bookmarks were summarized / checked) to JSON

Deliberately decoupled from the markets store: it never writes processing /
report / run rows or `reports/index.md`. The store is used only as the fetch
cache `ContextExpander` already populates via `save_raw_post`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from alpha_xtract.config import Config
from alpha_xtract.context_expander import ContextExpander
from alpha_xtract.filters import filter_posts
from alpha_xtract.llm import get_llm
from alpha_xtract.llm.usage import UsageTotals
from alpha_xtract.media import collect_context_images
from alpha_xtract.models import ContextPackage, Post
from alpha_xtract.runner import _fetch_all
from alpha_xtract.storage import get_store
from alpha_xtract.summarize_state import SummaryState
from alpha_xtract.summarizer import (
    SummaryError,
    Summarizer,
    TopicFilter,
    TopicFilterError,
    render_document,
)
from alpha_xtract.utils.dates import date_stamp, iso_utc, parse_x_datetime
from alpha_xtract.utils.files import atomic_write_text, ensure_dir, slugify
from alpha_xtract.x_client import XClient, client_from_env

log = logging.getLogger(__name__)

# Undated posts sort oldest, so they are the first dropped by the max_posts cap.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass
class SummarizeRequest:
    """Run-shape inputs (filters); granularity/topic/etc. come from cfg.summarize."""

    usernames: list[str] = field(default_factory=list)
    since: str | None = None
    until: str | None = None
    dates: list[str] = field(default_factory=list)


@dataclass
class SummarizeSummary:
    posts_fetched: int = 0       # bookmarks after author/date filters
    skipped_dupes: int = 0       # dropped by remove_dupes
    topic_checked: int = 0       # yes/no topic-filter calls made
    topic_matched: int = 0       # of those, how many matched
    selected: int = 0            # bookmarks chosen to summarize (post-cap)
    truncated: int = 0           # bookmarks dropped by the max_posts cap
    summarized: int = 0          # bookmarks actually written into a summary
    files_written: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    usage: UsageTotals | None = None


def run_summarize(
    cfg: Config,
    request: SummarizeRequest,
    *,
    x_client: XClient | None = None,
) -> SummarizeSummary:
    """Run the summarize workflow once and return a summary."""
    store = get_store(cfg)
    state = SummaryState(cfg.abs_path(cfg.summarize.state_path))
    summary = SummarizeSummary()
    topic = cfg.summarize.topic.strip()
    try:
        main_llm = get_llm(cfg.llm, cfg.resolve_api_key())
        summarizer = Summarizer(main_llm, cfg)
        topic_filter, filter_llm = _build_topic_filter(cfg, main_llm, topic)

        if x_client is None:
            x_client = client_from_env(
                token_cache_path=cfg.abs_path(cfg.x.token_cache_path),
                include_media=cfg.media.analyze_images,
            )
        expander = ContextExpander(x_client, store)

        # 1-2. gather + filter.
        bookmarks = _fetch_all(cfg, x_client)
        bookmarks = filter_posts(
            bookmarks,
            usernames=request.usernames,
            since=request.since,
            until=request.until,
            dates=request.dates,
        )
        summary.posts_fetched = len(bookmarks)

        # 3-4. retweet substitution -> dedupe -> topic filter -> selection.
        selected = _select_posts(
            bookmarks, cfg, topic, expander, topic_filter, state, summary
        )

        # 5. newest-first, capped.
        selected = _apply_cap(selected, cfg.summarize.max_posts, summary)
        summary.selected = len(selected)

        # 6-7. expand + write digest(s) + record state.
        if not selected:
            log.info(
                "Nothing to summarize (fetched=%d, skipped_dupes=%d, matched=%d)",
                summary.posts_fetched,
                summary.skipped_dupes,
                summary.topic_matched,
            )
            summary.notes.append("nothing to summarize")
        else:
            packages = _expand_all(selected, expander, store, cfg)
            _write_summaries(packages, cfg, topic, summarizer, state, summary)

        summary.usage = _combine_usage(
            main_llm.usage.totals(),
            filter_llm.usage.totals() if filter_llm is not None else None,
        )
        return summary
    finally:
        # Persist topic-check + summarized state even if generation failed, so a
        # crash mid-run doesn't repeat the work already done.
        state.save()
        store.close()


# ---------- stages ------------------------------------------------------------


def _build_topic_filter(
    cfg: Config, main_llm, topic: str
) -> tuple[TopicFilter | None, object | None]:
    """Build the TopicFilter (and its LLM) when a topic is active.

    Returns (None, None) with no topic. The second element is the *separate*
    filter LLM when an override is configured (so its usage can be merged); it
    is None when the filter reuses the main LLM (usage already counted there).
    """
    if not topic:
        return None, None
    if cfg.summarize.filter_llm is not None:
        filter_llm = get_llm(
            cfg.summarize.filter_llm,
            cfg.resolve_api_key_for(cfg.summarize.filter_llm),
        )
        # The override carries its own retry budget; honor it.
        return (
            TopicFilter(filter_llm, cfg, max_retries=cfg.summarize.filter_llm.max_retries),
            filter_llm,
        )
    return TopicFilter(main_llm, cfg), None


def _select_posts(
    bookmarks: list[Post],
    cfg: Config,
    topic: str,
    expander: ContextExpander,
    topic_filter: TopicFilter | None,
    state: SummaryState,
    summary: SummarizeSummary,
) -> list[Post]:
    """Substitute RTs, drop dupes, run the topic filter — return chosen posts."""
    selected: list[Post] = []
    seen: set[str] = set()
    for post in bookmarks:
        # Pure retweet: summarize the original, not the "RT @x: …" stub. Keyed
        # on the original's id so an RT + a direct bookmark dedupe to one.
        if post.retweeted_post_id:
            original = expander.resolve_retweet(post)
            if original is not None:
                post = original

        pid = post.post_id
        if pid in seen:  # in-batch dup (e.g. RT + direct of the same original)
            continue

        skip_reason = state.should_skip(
            pid, topic=topic, remove_dupes=cfg.summarize.remove_dupes
        )
        if skip_reason:
            summary.skipped_dupes += 1
            continue

        if topic_filter is not None:
            summary.topic_checked += 1
            try:
                related, reason = topic_filter.is_relevant(post, topic)
            except TopicFilterError as e:
                # One bad classification must not kill the run; exclude the post
                # (no verdict recorded, so it gets re-checked next run).
                log.warning("Topic filter failed for %s: %s", pid, e)
                summary.notes.append(f"topic-check-failed {pid}")
                continue
            state.record_check(pid, topic, related)
            if not related:
                continue
            summary.topic_matched += 1

        seen.add(pid)
        selected.append(post)
    return selected


def _apply_cap(
    selected: list[Post], max_posts: int, summary: SummarizeSummary
) -> list[Post]:
    """Sort newest-first and truncate to max_posts, noting any drop loudly."""
    selected.sort(key=_created_at, reverse=True)
    if len(selected) > max_posts:
        summary.truncated = len(selected) - max_posts
        log.warning(
            "Selected %d bookmarks exceeds max_posts=%d — dropping the %d "
            "oldest from this summary. Narrow with --topic/--since/--user or "
            "raise summarize.max_posts.",
            len(selected),
            max_posts,
            summary.truncated,
        )
        summary.notes.append(
            f"truncated {summary.truncated} past max_posts={max_posts}"
        )
        selected = selected[:max_posts]
    return selected


def _expand_all(
    selected: list[Post],
    expander: ContextExpander,
    store,
    cfg: Config,
) -> list[ContextPackage]:
    """Expand thread/quote context for each chosen post (persisting context).

    When media analysis is on, fetch the bookmarked + freshly-fetched context
    photos into `ctx.images` (mirroring the markets runners) so the digest LLM
    sees them. `include_thread` follows `summarize.include_threads` — the same
    toggle the summarizer uses for the prompt block — so thread photos stay
    aligned with the thread text. Off ⇒ `ctx.images` stays empty (text-only).
    """
    packages: list[ContextPackage] = []
    for post in selected:
        ctx = expander.expand(post)
        for related in (ctx.parent_post, ctx.quoted_post, *ctx.thread_posts):
            if related is not None:
                store.save_raw_post(related)
        if cfg.media.analyze_images:
            ctx.images = collect_context_images(
                ctx,
                cfg.media.max_images_per_post,
                include_thread=cfg.summarize.include_threads,
            )
        packages.append(ctx)
    return packages


def _write_summaries(
    packages: list[ContextPackage],
    cfg: Config,
    topic: str,
    summarizer: Summarizer,
    state: SummaryState,
    summary: SummarizeSummary,
) -> None:
    """Generate + write the digest(s) and record which bookmarks were covered."""
    generated_at = iso_utc()
    date = date_stamp()
    out_dir = ensure_dir(
        cfg.abs_path(cfg.summarize.output_dir) / f"{date}__{_topic_slug(topic)}"
    )

    if cfg.summarize.granularity == "all":
        try:
            body = summarizer.summarize_all(packages, topic)
        except SummaryError as e:
            log.error("Combined summary generation failed: %s", e)
            summary.notes.append("summary-failed (all)")
            return
        focus = topic or "all bookmarks"
        doc = render_document(
            title=f"Bookmark digest — {focus} — {date}",
            body=body,
            posts=[p.post for p in packages],
            topic=topic,
            generated_at=generated_at,
        )
        path = out_dir / "summary.md"
        atomic_write_text(path, doc)
        summary.files_written.append(path.relative_to(cfg.root).as_posix())
        for p in packages:
            state.record_summarized(p.post.post_id, when=generated_at)
        summary.summarized = len(packages)
        log.info("Wrote combined digest: %s (%d posts)", path, len(packages))
        return

    # granularity == "each": one file per bookmark; a failure skips just that one.
    for ctx in packages:
        post = ctx.post
        try:
            body = summarizer.summarize_each(ctx, topic)
        except SummaryError as e:
            log.warning("Summary failed for %s: %s", post.post_id, e)
            summary.notes.append(f"summary-failed {post.post_id}")
            continue
        handle = post.author.username or post.author.id
        doc = render_document(
            title=f"Bookmark summary — @{handle} · {post.post_id}",
            body=body,
            posts=[post],
            topic=topic,
            generated_at=generated_at,
        )
        path = out_dir / _each_filename(post)
        atomic_write_text(path, doc)
        summary.files_written.append(path.relative_to(cfg.root).as_posix())
        state.record_summarized(post.post_id, when=generated_at)
        summary.summarized += 1
    log.info("Wrote %d per-bookmark summaries under %s", summary.summarized, out_dir)


# ---------- helpers -----------------------------------------------------------


def _created_at(post: Post) -> datetime:
    return parse_x_datetime(post.created_at) or _EPOCH


def _topic_slug(topic: str) -> str:
    return slugify(topic, max_len=40) if topic else "all"


def _each_filename(post: Post) -> str:
    slug = slugify(post.text, max_len=40) if post.text.strip() else "post"
    return f"{slugify(post.post_id, max_len=32)}__{slug}.md"


def _combine_usage(a: UsageTotals, b: UsageTotals | None) -> UsageTotals:
    """Merge a separate filter-LLM's usage into the main totals (None -> a)."""
    if b is None:
        return a
    cost: float | None = None
    if a.cost_usd is not None or b.cost_usd is not None:
        cost = (a.cost_usd or 0.0) + (b.cost_usd or 0.0)
    return UsageTotals(
        calls=a.calls + b.calls,
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_read_tokens=a.cache_read_tokens + b.cache_read_tokens,
        cache_write_tokens=a.cache_write_tokens + b.cache_write_tokens,
        cost_usd=cost,
        uncosted_calls=a.uncosted_calls + b.uncosted_calls,
    )
