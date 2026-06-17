"""Manual "heavy" run — a human-in-the-loop alternative to the daily pipeline.

Where `runner.run_once` lets the LLM classifier decide everything (markets
related?, category, tickers, write a report?, build a model?) across the whole
bookmark batch, a *manual* run inverts that for posts the operator picks by
hand: the human supplies the classification and the LLM only does the heavy
lifting it's good at (context expansion, report writing, the Excel model).

Design notes / deliberate constraints
--------------------------------------
- **Nothing in `runner.py` or `reporter.py` is modified.** This module reuses
  their building blocks instead of duplicating them:
    * `runner._fetch_all`            — the `--all` bookmark sweep
    * `runner._maybe_build_model*`   — the entire Excel-model stage, as-is
    * `Reporter` / `Classifier` / `ContextExpander` / `get_store` / `get_llm`
  If those three `runner` helpers are ever renamed, the import below is the one
  line to update.
- **Thesis** (a per-post research steer) is injected by temporarily setting
  `cfg.reporting.custom_research_instructions` around the reporter call — the
  same runtime-cfg-mutation pattern the daily CLI uses for `--user/--since`.
- **History is kept** on regenerate by archiving the prior report folder to a
  `__rN` sibling before the reporter writes the fresh one (we can't change the
  reporter's deterministic folder naming, so we move the old one aside).

Interaction lives in a `decide(post, status) -> ManualDecision` callback so the
orchestration here stays non-interactive and testable; the CLI command at the
bottom provides the real (Click-prompt) implementation.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import click

from alpha_xtract.classifier import ClassificationError, Classifier
from alpha_xtract.config import Config, load_config
from alpha_xtract.context_expander import ContextExpander
from alpha_xtract.filters import filter_posts
from alpha_xtract.indexer import Indexer
from alpha_xtract.llm import BaseLLM, get_llm
from alpha_xtract.llm.usage import UsageTotals
from alpha_xtract.logging_config import configure_logging
from alpha_xtract.media import collect_context_images
from alpha_xtract.models import (
    Author,
    Classification,
    ContextPackage,
    Post,
    PostProcessing,
    ReportMetadata,
    RunRecord,
)
from alpha_xtract.normalizer import normalize_page
from alpha_xtract.reporter import Reporter, ReportError
from alpha_xtract.runner import (
    RunSummary,
    _fetch_all,
    _maybe_build_model,
    _maybe_build_model_stack,
    apply_usage,
)
from alpha_xtract.storage import get_store
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.utils.dates import iso_utc
from alpha_xtract.utils.files import read_text, slugify
from alpha_xtract.utils.hashing import new_run_id, stable_short_id
from alpha_xtract.x_client import XClient, client_from_env

log = logging.getLogger(__name__)

ManualAction = Literal["skip", "manual", "auto", "quit"]
_STATUS_URL_RE = re.compile(r"/status(?:es)?/(\d+)")


# ---------- request / decision plumbing --------------------------------------


@dataclass
class ManualRequest:
    """What the operator wants to triage and how to narrow it."""

    mode: Literal["all", "single", "text"] = "all"
    tweet_id: str | None = None
    text: str | None = None
    include_done: bool = False
    # Reuse the daily filters verbatim (only meaningful for mode == "all").
    usernames: list[str] = field(default_factory=list)
    since: str | None = None
    until: str | None = None
    dates: list[str] = field(default_factory=list)


@dataclass
class PostStatus:
    """Prior state of a candidate post, shown to the operator before deciding."""

    new: bool
    has_report: bool
    label: str


@dataclass
class ManualDecision:
    """The operator's call for a single candidate post."""

    action: ManualAction
    classification: Classification | None = None  # required for action == "manual"
    extra_instructions: str | None = None  # per-post thesis, merged into the prompt


# The interaction seam: given a post and its prior status, return a decision.
Decider = Callable[[Post, PostStatus], ManualDecision]


# ---------- verbose narration -------------------------------------------------


@dataclass
class _Narrator:
    """Verbose per-post progress printer for a manual run.

    All output goes through `click.echo`. When `enabled` is False every method
    is a no-op, so callers don't have to guard each call site. On a default run
    this narrates the tweet, the classification (LLM or manual), whether photos
    were attached, a short report preview, and the model build + review outcome.

    It reads the report / review previews back off disk on purpose — the
    reporter and reviewer write those artifacts there, and pulling from disk
    keeps this module from reaching into `runner`'s untouched modeling stage.
    """

    enabled: bool = True

    def line(self, msg: str = "") -> None:
        if not self.enabled:
            return
        # Narration must never be load-bearing: a closed pipe (BrokenPipeError)
        # or an encoding-hostile terminal (UnicodeEncodeError) must not bubble
        # into _process_manual, whose only except boundary would then flip an
        # already-reported post to `failed`.
        with contextlib.suppress(OSError, UnicodeError):
            click.echo(msg)

    def _block(self, lines: list[str], prefix: str = "    | ") -> None:
        for ln in lines:
            self.line(f"{prefix}{ln}")

    def tweet(self, post: Post) -> None:
        if not self.enabled:
            return
        handle = post.author.username or post.author.id
        self.line("")
        self.line(f"> @{handle} · {post.created_at or 'unknown'} · id={post.post_id}")
        url = _tweet_url(post)
        if url:
            self.line(f"  {url}")
        self.line(f"  tweet: {post.text}")

    def images(self, cfg: Config, post: Post, ctx: ContextPackage) -> None:
        if not self.enabled:
            return
        if not cfg.media.analyze_images:
            self.line("  images: none (media analysis disabled)")
        elif ctx.images:
            self.line(
                f"  images: {len(ctx.images)} photo(s) fetched "
                "-> attached to classify + report calls"
            )
        elif post.media:
            # Media present but nothing resolved: video-only attachments, or
            # every photo URL failed to fetch (media.py drops dead URLs).
            self.line("  images: none attached (no photos resolved)")
        else:
            self.line("  images: none on this post")

    def classification(self, cls: Classification, *, source: str) -> None:
        if not self.enabled:
            return

        def _j(items: list[str]) -> str:
            return ", ".join(items) if items else "-"

        self.line("")
        self.line(f"  classification ({source}):")
        self.line(
            f"    markets_related={cls.markets_related}  category={cls.category}  "
            f"write_report={cls.write_report}  needs_model={cls.needs_model}"
        )
        self.line(
            f"    tickers: {_j(cls.tickers)}  industries: {_j(cls.industries)}  "
            f"macro: {_j(cls.macro_topics)}  event: {cls.event_type or '-'}"
        )
        if cls.tweet_summary:
            self.line(f"    summary: {cls.tweet_summary}")

    def report(self, cfg: Config, report: ReportMetadata) -> None:
        if not self.enabled:
            return
        self.line(f"    -> {report.file_path}")
        self._block(_preview_lines(cfg.root / report.file_path, 8, strip_front_matter=True))

    def model_start(self, cls: Classification, builder: object) -> None:
        if not self.enabled:
            return
        self.line("")
        if cls.needs_model and builder is not None:
            self.line("  building Excel model...")
        elif not cls.needs_model:
            self.line("  model: skipped (needs_model=False)")
        else:
            self.line("  model: skipped (modeling disabled)")

    def model_result(
        self,
        cfg: Config,
        report: ReportMetadata,
        cls: Classification,
        builder: object,
        new_notes: list[str],
    ) -> None:
        # Only narrate when a build was actually attempted (mirrors model_start).
        if not self.enabled or not (cls.needs_model and builder is not None):
            return
        # `_maybe_build_model` records the outcome as a `model:...` breadcrumb in
        # the run notes. Treat those notes as authoritative — NOT file existence,
        # which could be a stale model.xlsx / model_review.md left in the same
        # date+slug folder by a prior regenerate that we didn't archive.
        notes = [n for n in new_notes if n.startswith("model:")]
        build_failed = any(
            n.startswith(("model:build-failed", "model:exception")) for n in notes
        )
        graded = any(
            n.startswith(("model:pass", "model:needs_rework", "model:fail")) for n in notes
        )
        analysis_dir = (cfg.root / report.file_path).parent
        xlsx = analysis_dir / cfg.modeling.xlsx_filename
        if not build_failed and xlsx.exists():
            self.line(f"    -> model complete: {xlsx.relative_to(cfg.root).as_posix()}")
        else:
            self.line("    -> model not produced")
        for note in notes:
            self.line(f"    {note}")
        # A graded note is appended only after the reviewer produced a usable
        # verdict (review.ok) and wrote model_review.md this run; gate the preview
        # on that so a leftover review file isn't shown as the current verdict.
        review_path = analysis_dir / cfg.modeling.review_filename
        if graded and review_path.exists():
            self.line("    review (LLM):")
            self._block(_preview_lines(review_path, 8))

    def usage(self, label: str, delta: UsageTotals) -> None:
        """Token/cost spend of one LLM stage (a delta of the run tracker).

        Silent when the stage made no LLM call — a manual-override
        classification, or a model stage that's disabled.
        """
        if not self.enabled or not delta.calls:
            return
        self.line(f"    tokens [{label}]: {delta.format_line()}")

    def outcome(self, msg: str, *, ok: bool = True) -> None:
        if not self.enabled:
            return
        self.line(f"  {'✓' if ok else '✗'} {msg}")


def _tweet_url(post: Post) -> str | None:
    """Public X URL for a real (numeric-id) tweet; None for synthetic text posts."""
    if post.post_id.isdigit() and post.author.username:
        return f"https://x.com/{post.author.username}/status/{post.post_id}"
    return None


def _preview_lines(path: Path, n: int, *, strip_front_matter: bool = False) -> list[str]:
    """First `n` lines of a file (skipping leading blanks), optionally past YAML front matter."""
    try:
        text = read_text(path)
    except (OSError, UnicodeError):
        return []
    lines = text.splitlines()
    if strip_front_matter and lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines = lines[i + 1 :]
                break
    out: list[str] = []
    for ln in lines:
        if not out and not ln.strip():  # drop leading blank lines
            continue
        out.append(ln)
        if len(out) >= n:
            break
    return out


# ---------- orchestration -----------------------------------------------------


def run_manual(
    cfg: Config,
    request: ManualRequest,
    *,
    decide: Decider,
    x_client: XClient | None = None,
    verbose: bool = True,
) -> RunSummary:
    """Drive a manual run: gather candidates, ask `decide` per post, act on it.

    Mirrors `runner.run_once`'s lifecycle (RunRecord + index rebuild) but routes
    each post through `decide` instead of the batch classifier. Always needs an
    LLM (a manual run exists to produce reports), so there is no dry-run path.

    `verbose` (on by default) narrates each post's stages to stdout; pass False
    for a quiet run (tests use this).
    """
    store = get_store(cfg)
    try:
        llm = get_llm(cfg.llm, cfg.resolve_api_key())
        classifier = Classifier(llm, cfg)
        reporter = Reporter(llm, cfg)
        builder, reviewer = _maybe_build_model_stack(llm, cfg)

        if x_client is None and request.mode in ("all", "single"):
            x_client = client_from_env(
                token_cache_path=cfg.abs_path(cfg.x.token_cache_path),
                include_media=cfg.media.analyze_images,
            )
        expander = ContextExpander(x_client, store)

        run = RunRecord(run_id=new_run_id(), started_at=iso_utc(), status="running")
        store.start_run(run)
        summary = RunSummary()
        try:
            candidates = _gather_candidates(cfg, store, request, x_client)
            summary.posts_fetched = len(candidates)
            for post in candidates:
                status = _post_status(store, post)
                decision = decide(post, status)
                if decision.action == "quit":
                    summary.notes.append("manual:quit")
                    break
                if decision.action == "skip":
                    summary.posts_skipped += 1
                    continue
                if status.new:
                    summary.posts_new += 1
                try:
                    _process_manual(
                        post,
                        decision,
                        cfg=cfg,
                        store=store,
                        llm=llm,
                        classifier=classifier,
                        reporter=reporter,
                        builder=builder,
                        reviewer=reviewer,
                        expander=expander,
                        summary=summary,
                        verbose=verbose,
                    )
                except Exception as e:  # noqa: BLE001 — one bad post must not kill the run
                    summary.posts_failed += 1
                    log.exception("Manual processing failed for %s: %s", post.post_id, e)
                    store.mark_processed(
                        PostProcessing(
                            post_id=post.post_id, status="failed", last_error=str(e)
                        )
                    )
            run.status = "succeeded"
        except Exception as e:
            run.status = "failed"
            summary.notes.append(f"fatal: {e}")
            log.exception("Manual run fatal error: %s", e)
            raise
        finally:
            run.finished_at = iso_utc()
            run.posts_fetched = summary.posts_fetched
            run.posts_new = summary.posts_new
            run.posts_reported = summary.posts_reported
            run.notes = "; ".join(summary.notes) or None
            summary.usage = llm.usage.totals()
            apply_usage(run, summary.usage)
            store.finish_run(run)

        if verbose and summary.usage.calls:
            # Same suppression stance as _Narrator.line — a closed pipe must
            # not fail an already-persisted run.
            with contextlib.suppress(OSError, UnicodeError):
                click.echo(f"\nLLM usage this run: {summary.usage.format_line()}")
        if cfg.index.rebuild_on_each_run:
            Indexer(cfg, store).rebuild()
        return summary
    finally:
        store.close()


def _process_manual(
    post: Post,
    decision: ManualDecision,
    *,
    cfg: Config,
    store: BaseStore,
    llm: BaseLLM,
    classifier: Classifier,
    reporter: Reporter,
    builder,
    reviewer,
    expander: ContextExpander,
    summary: RunSummary,
    verbose: bool = True,
) -> None:
    """Run one chosen post through expand -> classify/override -> report -> model.

    A lean manual cousin of `runner._process_post`. It deliberately does NOT
    consult `has_processed_post` for dedupe — the operator already opted in, so
    a manual run is always allowed to (re)process and regenerate.

    When `verbose` (the default), narrates each stage to stdout via `_Narrator`
    — the tweet, the classification, image attachment, a short report preview,
    and the model build + review outcome — so a hands-on run shows its work.
    """
    nar = _Narrator(enabled=verbose)
    nar.tweet(post)

    # Same pure-retweet substitution as runner._process_post: the RT wrapper
    # has no content of its own, so review the original instead. Manual runs
    # skip dedupe by design — the wrapper is just persisted + marked skipped.
    if post.retweeted_post_id:
        original = expander.resolve_retweet(post)
        if original is not None:
            store.save_raw_post(post)
            store.mark_processed(
                PostProcessing(post_id=post.post_id, status="skipped")
            )
            nar.line(
                f"pure retweet — substituting original post {original.post_id}"
            )
            post = original
            nar.tweet(post)

    store.save_raw_post(post)
    ctx = expander.expand(post)
    for related in (ctx.parent_post, ctx.quoted_post, *ctx.thread_posts):
        if related is not None:
            store.save_raw_post(related)

    # Same image scope as the daily runner: bookmarked post + freshly-fetched
    # context (parent / thread ancestors / quoted), in prompt-block order, with
    # thread photos following the thread-text toggle.
    if cfg.media.analyze_images:
        ctx.images = collect_context_images(
            ctx,
            cfg.media.max_images_per_post,
            include_thread=cfg.reporting.include_thread_context,
        )
    nar.images(cfg, post, ctx)

    # "auto" hands the post to the normal LLM classifier; "manual" uses the
    # human-built classification carried on the decision. Snapshot the run
    # tracker around each LLM stage so the narrator can show its spend.
    usage_before = llm.usage.totals()
    if decision.action == "auto":
        try:
            classification = classifier.classify(ctx)
        except ClassificationError as e:
            nar.usage("classify", llm.usage.totals().delta(usage_before))
            nar.outcome(f"classification failed: {e}", ok=False)
            summary.posts_failed += 1
            store.mark_processed(
                PostProcessing(post_id=post.post_id, status="failed", last_error=str(e))
            )
            return
    else:
        classification = decision.classification
        if classification is None:  # defensive — a manual decision must carry one
            raise ValueError("manual decision is missing its classification")

    nar.classification(
        classification,
        source="LLM" if decision.action == "auto" else "manual override",
    )
    nar.usage("classify", llm.usage.totals().delta(usage_before))

    # NOTE: the classification is persisted only on the paths that reach a
    # terminal store write below. A regenerate whose report generation then
    # fails must leave the store exactly as it found it — saving up front
    # would leave a classification row describing a report that was never
    # generated (stale until the next successful run).
    summary.posts_classified += 1

    if not classification.markets_related or classification.category == "ignore":
        nar.outcome("skipped (not markets-related / category=ignore)")
        store.save_classification(post.post_id, classification)
        store.mark_processed(
            PostProcessing(
                post_id=post.post_id,
                status="skipped",
                markets_related=classification.markets_related,
                write_report=False,
                category=classification.category,
            )
        )
        return

    if not classification.write_report:
        nar.outcome("classified, no report")
        store.save_classification(post.post_id, classification)
        store.mark_processed(
            PostProcessing(
                post_id=post.post_id,
                status="classified",
                markets_related=True,
                write_report=False,
                category=classification.category,
                primary_topic=classification.primary_topic(),
            )
        )
        return

    # Regenerate keeps history. Capture the prior report first so we can both
    # restore the archive if generation fails (S2) and reuse its report_id so
    # the store updates in place rather than colliding on UNIQUE(post_id) /
    # appending a duplicate row when the title (hence slug-derived id) changed
    # (C1).
    existing = store.get_report_by_post_id(post.post_id)
    archived = _archive_existing_report(cfg, existing, summary)

    nar.line("")
    nar.line("  generating report...")
    usage_before = llm.usage.totals()
    report = _generate_with_thesis(
        reporter, ctx, classification, cfg, decision.extra_instructions, summary
    )
    if report is None:
        nar.usage("report", llm.usage.totals().delta(usage_before))
        nar.outcome("report generation failed", ok=False)
        _restore_archived_report(archived, cfg, existing)
        return

    if existing is not None:
        # report_id is only ever looked up by post_id downstream, so pinning it
        # to the prior id keeps report identity stable per post across renames.
        report.report_id = existing.report_id

    store.save_classification(post.post_id, classification)
    store.save_report_metadata(report)
    nar.report(cfg, report)
    nar.usage("report", llm.usage.totals().delta(usage_before))
    store.mark_processed(
        PostProcessing(
            post_id=post.post_id,
            status="reported",
            markets_related=True,
            write_report=True,
            category=classification.category,
            primary_topic=classification.primary_topic(),
            report_slug=classification.report_slug or slugify(classification.report_title),
        )
    )
    summary.posts_reported += 1
    summary.reports.append(report)

    # Reuses the daily pipeline's modeling stage untouched. Note: a forced
    # `needs_model` only builds when `modeling.build_excel_model` is enabled in
    # config (otherwise builder/reviewer are None and this is a no-op).
    notes_before = len(summary.notes)
    usage_before = llm.usage.totals()
    nar.model_start(classification, builder)
    _maybe_build_model(
        ctx=ctx,
        classification=classification,
        report=report,
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    nar.model_result(cfg, report, classification, builder, summary.notes[notes_before:])
    nar.usage("model build+review", llm.usage.totals().delta(usage_before))
    nar.outcome("done · reported")


def _generate_with_thesis(
    reporter: Reporter,
    ctx,
    classification: Classification,
    cfg: Config,
    thesis: str | None,
    summary: RunSummary,
) -> ReportMetadata | None:
    """Call the (untouched) reporter, injecting a per-post thesis via cfg.

    The reporter reads `cfg.reporting.custom_research_instructions` live when it
    renders the user prompt, so we append the thesis there for the duration of
    this one call and restore it afterwards. Returns None (and marks the post
    failed) if generation errors.
    """
    base = cfg.reporting.custom_research_instructions
    if thesis:
        cfg.reporting.custom_research_instructions = f"{base}\n\n{thesis}".strip()
    try:
        return reporter.generate_report(ctx, classification)
    except ReportError as e:
        summary.posts_failed += 1
        log.warning("Manual report generation failed for %s: %s", ctx.post.post_id, e)
        return None
    finally:
        cfg.reporting.custom_research_instructions = base


def _archive_existing_report(
    cfg: Config, existing: ReportMetadata | None, summary: RunSummary
) -> Path | None:
    """Rename a prior report folder to a `__rN` sibling so history is kept.

    The reporter would otherwise overwrite the same-day folder for the same
    post/slug. Returns the archive path (or None when nothing was archived) so
    the caller can restore it should regeneration then fail (see
    `_restore_archived_report`). Archived folders remain on disk as history; the
    index points at the latest report.
    """
    if existing is None:
        return None
    old_dir = (cfg.root / existing.file_path).parent
    if not old_dir.exists():
        return None
    archive = _next_archive_path(old_dir)
    old_dir.rename(archive)
    summary.notes.append(f"manual:archived {existing.post_id} -> {archive.name}")
    log.info("Archived prior report folder %s -> %s", old_dir, archive)
    return archive


def _restore_archived_report(
    archive: Path | None, cfg: Config, existing: ReportMetadata | None
) -> None:
    """Undo `_archive_existing_report` when regeneration failed (S2).

    A failed regenerate must not strand the prior report behind a `__rN` rename
    while its stored `file_path` still points at the original folder. The
    reporter raises before writing anything on failure, so the original path is
    normally free; guard against clobbering just in case.
    """
    if archive is None or existing is None:
        return
    original = (cfg.root / existing.file_path).parent
    if original.exists():
        log.warning(
            "Not restoring archive %s: %s already exists", archive.name, original
        )
        return
    archive.rename(original)
    log.info("Restored archived report folder %s -> %s", archive, original)


def _next_archive_path(old_dir: Path) -> Path:
    n = 1
    while True:
        candidate = old_dir.with_name(f"{old_dir.name}__r{n}")
        if not candidate.exists():
            return candidate
        n += 1


# ---------- candidate gathering ----------------------------------------------


def _gather_candidates(
    cfg: Config, store: BaseStore, request: ManualRequest, x_client: XClient | None
) -> list[Post]:
    """Resolve the request into the list of posts to triage."""
    if request.mode == "text":
        return [_post_from_text(request.text or "")]

    if request.mode == "single":
        if x_client is None:
            raise RuntimeError("Single-post mode needs an X client but none is available")
        payload = x_client.get_tweets([request.tweet_id or ""])
        primary, _ = normalize_page(payload)
        if not primary:
            raise RuntimeError(f"X returned no tweet for id {request.tweet_id!r}")
        return primary

    # mode == "all": reuse the daily sweep + filters, then hide done posts.
    posts = _fetch_all(cfg, x_client)
    posts = filter_posts(
        posts,
        usernames=request.usernames,
        since=request.since,
        until=request.until,
        dates=request.dates,
    )
    if not request.include_done:
        posts = [p for p in posts if not _is_done(store, p)]
    return posts


def _post_from_text(text: str) -> Post:
    """Synthesize a minimal Post from pasted text (no X, no context/media)."""
    text = text.strip()
    return Post(
        post_id=f"manual-{stable_short_id(text)}",
        author=Author(id="manual", username="manual"),
        text=text,
    )


def _is_done(store: BaseStore, post: Post) -> bool:
    """True when a post should be hidden from default --all triage.

    A post with a report, or in a terminal non-failed state (classified /
    skipped / reported), is 'done'. `failed` and `queued` posts stay visible —
    they are the prime manual-retry candidates (S4) — and `_post_status` shows
    them with their status label.
    """
    if store.get_report_by_post_id(post.post_id) is not None:
        return True
    proc = store.get_processing(post.post_id)
    if proc is None:
        return False
    return proc.status not in ("queued", "failed")


def _post_status(store: BaseStore, post: Post) -> PostStatus:
    has_report = store.get_report_by_post_id(post.post_id) is not None
    processed = store.has_processed_post(post.post_id)
    if has_report:
        label = "already ran · report produced"
    elif processed:
        proc = store.get_processing(post.post_id)
        st = proc.status if proc else "?"
        label = f"already ran · no report (status={st})"
    else:
        label = "new"
    return PostStatus(new=not (has_report or processed), has_report=has_report, label=label)


# ---------- classification builder (shared by the CLI wizard) ----------------


def build_manual_classification(
    *,
    markets_related: bool,
    category: str,
    tickers: list[str],
    industries: list[str],
    macro_topics: list[str],
    event_type: str | None,
    title: str,
    write_report: bool,
    needs_model: bool,
    summary_text: str = "",
) -> Classification:
    """Assemble a Classification from human-supplied fields (no LLM call)."""
    # Mirror the classifier's invariants (classifier._coerce_classification):
    # a non-markets post has no category, and a no-report post can't need a model.
    if not markets_related:
        category = "ignore"
        write_report = False
    if not write_report:
        needs_model = False
    return Classification(
        markets_related=markets_related,
        write_report=write_report,
        category=category,
        tickers=[t.upper().lstrip("$") for t in tickers],
        industries=industries,
        macro_topics=macro_topics,
        event_type=event_type or None,
        needs_model=needs_model,
        report_title=title,
        report_slug=slugify(title) if title else "",
        tweet_summary=summary_text,
        index_summary=summary_text,
    )


def tweet_id_from_url(url: str) -> str:
    """Extract the numeric tweet id from an X/Twitter status URL."""
    m = _STATUS_URL_RE.search(url)
    if not m:
        raise click.BadParameter(f"Could not find a tweet id in URL: {url}")
    return m.group(1)


# ---------- CLI command (register into the `xresearch` group) -----------------


@dataclass
class _WizardDefaults:
    """Flag-supplied overrides. None ⇒ prompt for that field interactively."""

    markets_related: bool | None = None
    category: str | None = None
    tickers: str | None = None
    industries: str | None = None
    macro_topics: str | None = None
    event_type: str | None = None
    title: str | None = None
    thesis: str | None = None
    write_report: bool | None = None
    needs_model: bool | None = None


def _make_decider(
    cfg: Config, defaults: _WizardDefaults, *, yes: bool, default_auto: bool
) -> Decider:
    """Build the interactive `decide` callback used by the CLI command.

    Each wizard field is taken from its flag when provided, else prompted for
    (or, under --yes, defaulted). The top-level skip/manual/auto/quit choice is
    prompted unless --yes is set.
    """
    allowed = list(cfg.classification.allowed_categories)
    cat_default = "company_specific" if "company_specific" in allowed else allowed[0]

    def _ask_list(label: str, flag: str | None) -> list[str]:
        if flag is not None:
            raw = flag
        elif yes:
            raw = ""
        else:
            raw = click.prompt(label, default="", show_default=False)
        return [x.strip() for x in raw.split(",") if x.strip()]

    def _ask_text(label: str, flag: str | None, *, default: str = "") -> str:
        if flag is not None:
            return flag
        if yes:
            return default
        return click.prompt(label, default=default, show_default=bool(default))

    def _ask_bool(label: str, flag: bool | None, *, default: bool) -> bool:
        if flag is not None:
            return flag
        if yes:
            return default
        return click.confirm(label, default=default)

    def decide(post: Post, status: PostStatus) -> ManualDecision:
        body = " ".join((post.text or "").split())[:140]
        click.echo("")
        click.echo(f"@{post.author.username or post.author.id} · {post.created_at or 'unknown'}")
        click.echo(f'  "{body}"')
        click.echo(f"  status: {status.label}")

        if yes:
            action: ManualAction = "auto" if default_auto else "manual"
        else:
            choice = click.prompt(
                "  process? [s]kip / [m]anual / [a]uto / [q]uit",
                type=click.Choice(["s", "m", "a", "q"]),
                default="a" if default_auto else "s",
                show_choices=False,
            )
            action = {"s": "skip", "m": "manual", "a": "auto", "q": "quit"}[choice]

        if action in ("skip", "quit", "auto"):
            return ManualDecision(action=action)

        markets = _ask_bool("  markets-related?", defaults.markets_related, default=True)
        if not markets:
            cls = build_manual_classification(
                markets_related=False,
                category="ignore",
                tickers=[],
                industries=[],
                macro_topics=[],
                event_type=None,
                title="",
                write_report=False,
                needs_model=False,
            )
            return ManualDecision(action="manual", classification=cls)

        category = defaults.category or (
            cat_default
            if yes
            else click.prompt(
                "  category", type=click.Choice(allowed), default=cat_default
            )
        )
        tickers = _ask_list("  tickers (comma-separated)", defaults.tickers)
        industries = _ask_list("  industries (comma-separated)", defaults.industries)
        macro = _ask_list("  macro topics (comma-separated)", defaults.macro_topics)
        event_type = _ask_text("  event type", defaults.event_type) or None
        title = _ask_text("  report title", defaults.title, default=body[:60])
        thesis = _ask_text("  thesis / research angle (optional)", defaults.thesis)
        write_report = _ask_bool("  write report?", defaults.write_report, default=True)
        needs_model = _ask_bool("  build Excel model?", defaults.needs_model, default=False)

        cls = build_manual_classification(
            markets_related=True,
            category=category,
            tickers=tickers,
            industries=industries,
            macro_topics=macro,
            event_type=event_type,
            title=title,
            write_report=write_report,
            needs_model=needs_model,
        )
        return ManualDecision(
            action="manual", classification=cls, extra_instructions=thesis or None
        )

    return decide


@click.command("manual")
@click.option("--config", "config_path", required=True, type=click.Path(exists=True))
@click.option("--all", "all_", is_flag=True, help="Triage every bookmark (default if no target given).")
@click.option("--url", default=None, help="Run on a single tweet by its URL.")
@click.option("--id", "tweet_id", default=None, help="Run on a single tweet by its numeric id.")
@click.option("--text", "text_flag", is_flag=True, help="Run on pasted text (opens $EDITOR); no X fetch.")
@click.option("--include-done", is_flag=True, help="Also show bookmarks that already ran (default: only new).")
@click.option("--user", "-u", "usernames", multiple=True, help="Only triage tweets from this author. Repeatable.")
@click.option("--since", default=None, help="Only tweets on/after this UTC date (YYYY-MM-DD).")
@click.option("--until", default=None, help="Only tweets on/before this UTC date (YYYY-MM-DD).")
@click.option("--date", "dates", multiple=True, help="Only this UTC date. Repeatable; excludes --since/--until.")
@click.option("-y", "--yes", is_flag=True, help="Non-interactive: use flags/defaults, don't prompt.")
@click.option("--auto", "default_auto", is_flag=True, help="Default each post to the LLM classifier instead of the manual wizard.")
@click.option("--category", default=None, help="Override category (skips the selector prompt).")
@click.option("--tickers", default=None, help="Comma-separated tickers/tags.")
@click.option("--industries", default=None, help="Comma-separated industries.")
@click.option("--macro-topics", "macro_topics", default=None, help="Comma-separated macro topics.")
@click.option("--event-type", "event_type", default=None, help="Event type (event_driven posts).")
@click.option("--title", default=None, help="Report title.")
@click.option("--thesis", default=None, help="Research angle injected into the report prompt.")
@click.option("--report/--no-report", "write_report", default=None, help="Force write/skip the report.")
@click.option("--model/--no-model", "needs_model", default=None, help="Force build/skip the Excel model.")
@click.option("--markets-related/--not-markets-related", "markets_related", default=None, help="Force markets-related yes/no.")
def manual_cmd(
    config_path: str,
    all_: bool,
    url: str | None,
    tweet_id: str | None,
    text_flag: bool,
    include_done: bool,
    usernames: tuple[str, ...],
    since: str | None,
    until: str | None,
    dates: tuple[str, ...],
    yes: bool,
    default_auto: bool,
    category: str | None,
    tickers: str | None,
    industries: str | None,
    macro_topics: str | None,
    event_type: str | None,
    title: str | None,
    thesis: str | None,
    write_report: bool | None,
    needs_model: bool | None,
    markets_related: bool | None,
) -> None:
    """Manual heavy run: triage bookmarks (or one post) with human-supplied calls.

    Examples:
      xresearch manual --config config/run_config.yaml                 # triage new bookmarks
      xresearch manual --config config/run_config.yaml --include-done  # revisit reported ones too
      xresearch manual --config config/run_config.yaml --url https://x.com/u/status/123
      xresearch manual --config config/run_config.yaml --id 123 -y --category company_specific \\
          --tickers NVDA,AMD --title "NVDA thesis" --report --model
    """
    cfg = load_config(config_path)
    configure_logging(cfg.runtime.log_level)

    if dates and (since or until):
        raise click.UsageError("--date is mutually exclusive with --since / --until")
    if url and tweet_id:
        raise click.UsageError("--url and --id are mutually exclusive")
    if (url or tweet_id) and text_flag:
        raise click.UsageError("--text cannot be combined with --url / --id")
    if (url or tweet_id) and all_:
        raise click.UsageError("--all cannot be combined with --url / --id")
    if category is not None and category not in cfg.classification.allowed_categories:
        raise click.UsageError(
            f"--category must be one of {cfg.classification.allowed_categories}"
        )

    if url or tweet_id:
        request = ManualRequest(mode="single", tweet_id=tweet_id or tweet_id_from_url(url))
    elif text_flag:
        text = click.edit() if not yes else click.get_text_stream("stdin").read()
        if not text or not text.strip():
            raise click.UsageError("No text supplied for --text run.")
        request = ManualRequest(mode="text", text=text)
    else:
        request = ManualRequest(
            mode="all",
            include_done=include_done,
            usernames=list(usernames),
            since=since,
            until=until,
            dates=list(dates),
        )

    defaults = _WizardDefaults(
        markets_related=markets_related,
        category=category,
        tickers=tickers,
        industries=industries,
        macro_topics=macro_topics,
        event_type=event_type,
        title=title,
        thesis=thesis,
        write_report=write_report,
        needs_model=needs_model,
    )
    decide = _make_decider(cfg, defaults, yes=yes, default_auto=default_auto)

    summary = run_manual(cfg, request, decide=decide)
    click.echo(
        f"\nManual run complete: fetched={summary.posts_fetched} "
        f"new={summary.posts_new} classified={summary.posts_classified} "
        f"reported={summary.posts_reported} skipped={summary.posts_skipped} "
        f"failed={summary.posts_failed}"
    )
