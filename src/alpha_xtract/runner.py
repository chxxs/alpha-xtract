"""Daily pipeline orchestrator.

Wires the stages together:
  1. fetch bookmarks (or configured folders)
  2. persist raw posts + dedupe
  3. expand parent / quoted context
  4. classify
  5. (if flagged) generate report
  6. persist state + rebuild reports/index.md
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from alpha_xtract.classifier import ClassificationError, Classifier
from alpha_xtract.config import Config
from alpha_xtract.context_expander import ContextExpander
from alpha_xtract.filters import filter_posts
from alpha_xtract.indexer import Indexer
from alpha_xtract.llm import BaseLLM, get_llm
from alpha_xtract.llm.usage import UsageTotals
from alpha_xtract.model_builder import (
    BuildResult,
    ModelBuilder,
    notebook_to_cells_json,
)
from alpha_xtract.model_reviewer import ModelReviewer
from alpha_xtract.models import (
    Classification,
    ContextPackage,
    Post,
    PostProcessing,
    ReportMetadata,
    RunRecord,
)
from alpha_xtract.normalizer import normalize_page
from alpha_xtract.reporter import Reporter, ReportError
from alpha_xtract.storage import get_store
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.utils.dates import iso_utc
from alpha_xtract.utils.files import atomic_write_text, read_text, slugify
from alpha_xtract.utils.hashing import new_run_id
from alpha_xtract.media import collect_context_images
from alpha_xtract.x_client import XClient, client_from_env

log = logging.getLogger(__name__)


# Categories that can trigger a model build. `cfg.modeling.eligible_categories`
# may narrow this further; empty ⇒ all four.
_REPORT_CATEGORIES: tuple[str, ...] = (
    "company_specific",
    "industry_focused",
    "global_macro",
    "event_driven",
)


@dataclass
class RunSummary:
    posts_fetched: int = 0
    posts_new: int = 0
    posts_skipped: int = 0
    posts_classified: int = 0
    posts_reported: int = 0
    posts_failed: int = 0
    notes: list[str] = field(default_factory=list)
    # Populated each time the reporter writes a new report — listed in the
    # run summary.
    reports: list[ReportMetadata] = field(default_factory=list)
    # LLM token/cost totals for the run, read off the shared client's tracker
    # in the finally block. None on dry runs (no LLM constructed).
    usage: UsageTotals | None = None


def run_once(
    cfg: Config,
    x_client: XClient | None = None,
) -> RunSummary:
    """Run the full daily pipeline once and return a summary."""
    store = get_store(cfg)
    try:
        llm = get_llm(cfg.llm, cfg.resolve_api_key()) if not cfg.runtime.dry_run else None
        classifier = Classifier(llm, cfg) if llm else None
        reporter = Reporter(llm, cfg) if llm else None
        model_builder, model_reviewer = _maybe_build_model_stack(llm, cfg)

        if x_client is None and not cfg.runtime.skip_fetch:
            x_client = client_from_env(
                token_cache_path=cfg.abs_path(cfg.x.token_cache_path),
                include_media=cfg.media.analyze_images,
            )

        expander = ContextExpander(x_client, store)
        summary = _run_pipeline(
            cfg,
            store,
            llm=llm,
            classifier=classifier,
            reporter=reporter,
            model_builder=model_builder,
            model_reviewer=model_reviewer,
            expander=expander,
            x_client=x_client,
        )

        if cfg.index.rebuild_on_each_run:
            Indexer(cfg, store).rebuild()

        return summary
    finally:
        store.close()


# ---------- main pipeline -----------------------------------------------------


def _run_pipeline(
    cfg: Config,
    store: BaseStore,
    *,
    llm: BaseLLM | None,
    classifier: Classifier | None,
    reporter: Reporter | None,
    model_builder: ModelBuilder | None,
    model_reviewer: ModelReviewer | None,
    expander: ContextExpander,
    x_client: XClient | None,
) -> RunSummary:
    run = RunRecord(run_id=new_run_id(), started_at=iso_utc(), status="running")
    store.start_run(run)
    summary = RunSummary()
    try:
        if cfg.runtime.skip_fetch:
            # Resume queued + retry failed from storage so the flag isn't a
            # silent no-op when operators want to re-run classification /
            # reporting without re-hitting the X API.
            bookmarks = store.list_unprocessed_posts()
            summary.notes.append(
                f"skip_fetch: resuming {len(bookmarks)} posts from storage"
            )
        else:
            bookmarks = _fetch_all(cfg, x_client)

        raw_count = len(bookmarks)
        bookmarks = filter_posts(
            bookmarks,
            usernames=cfg.runtime.filter_usernames,
            since=cfg.runtime.filter_since,
            until=cfg.runtime.filter_until,
            dates=cfg.runtime.filter_dates,
        )
        if len(bookmarks) != raw_count:
            summary.notes.append(
                f"filters: kept {len(bookmarks)}/{raw_count} posts"
            )
        summary.posts_fetched = len(bookmarks)

        reprocessing = cfg.runtime.skip_fetch
        for post in bookmarks:
            try:
                _process_post(
                    post,
                    cfg=cfg,
                    store=store,
                    classifier=classifier,
                    reporter=reporter,
                    model_builder=model_builder,
                    model_reviewer=model_reviewer,
                    expander=expander,
                    summary=summary,
                    reprocessing=reprocessing,
                )
            except Exception as e:  # noqa: BLE001 — one bad post must not kill the run
                if cfg.runtime.fail_fast:
                    raise
                summary.posts_failed += 1
                log.exception("Failed to process post %s: %s", post.post_id, e)
                store.mark_processed(
                    PostProcessing(
                        post_id=post.post_id,
                        status="failed",
                        last_error=str(e),
                    )
                )

        run.status = "succeeded"
    except Exception as e:
        run.status = "failed"
        summary.notes.append(f"fatal: {e}")
        log.exception("Pipeline fatal error: %s", e)
        raise
    finally:
        run.finished_at = iso_utc()
        run.posts_fetched = summary.posts_fetched
        run.posts_new = summary.posts_new
        run.posts_reported = summary.posts_reported
        run.notes = "; ".join(summary.notes) or None
        if llm is not None:
            summary.usage = llm.usage.totals()
        apply_usage(run, summary.usage)
        if summary.usage is not None and summary.usage.calls:
            log.info("LLM usage: %s", summary.usage.format_line())
        store.finish_run(run)
    return summary


def apply_usage(run: RunRecord, usage: UsageTotals | None) -> None:
    """Copy a run's LLM usage totals onto its RunRecord (no-op when None).

    Shared with manual_markets_runner so both run flavors persist the same fields.
    """
    if usage is None:
        return
    run.llm_calls = usage.calls
    run.input_tokens = usage.input_tokens
    run.output_tokens = usage.output_tokens
    run.cache_read_tokens = usage.cache_read_tokens
    run.cache_write_tokens = usage.cache_write_tokens
    run.cost_usd = usage.cost_usd


# ---------- fetching ----------------------------------------------------------


def _fetch_all(cfg: Config, x_client: XClient | None) -> list[Post]:
    """Fetch bookmarks + folder contents per config. Returns primary posts only."""
    if x_client is None:
        log.warning("No XClient available and skip_fetch is false; yielding no posts")
        return []

    user_id = x_client.me()["id"]
    posts: list[Post] = []
    seen: set[str] = set()

    def _add(page: dict, folder_name: str | None = None, folder_id: str | None = None) -> None:
        primary, _ = normalize_page(page, source_folder=folder_name, source_folder_id=folder_id)
        for p in primary:
            if p.post_id not in seen:
                seen.add(p.post_id)
                posts.append(p)

    if cfg.x.use_folders:
        wanted = _select_folders(cfg, x_client.list_folders(user_id))
        for folder in wanted:
            log.info("Fetching folder %s (%s)", folder.get("name"), folder.get("id"))
            for page in x_client.list_folder(user_id, folder["id"], max_pages=cfg.x.max_pages):
                _add(page, folder.get("name"), folder.get("id"))

    if cfg.x.use_bookmarks:
        for page in x_client.list_bookmarks(user_id, max_pages=cfg.x.max_pages):
            _add(page)

    log.info("Fetched %d bookmarks", len(posts))
    return posts


def _select_folders(cfg: Config, folders: list[dict]) -> list[dict]:
    """Filter folders per config.folder_ids / folder_names (case-insensitive match)."""
    wanted_ids = set(cfg.x.folder_ids)
    wanted_names = {n.casefold() for n in cfg.x.folder_names}
    selected: list[dict] = []
    for f in folders:
        if f.get("id") in wanted_ids or (f.get("name") or "").casefold() in wanted_names:
            selected.append(f)
    missing_names = wanted_names - {(f.get("name") or "").casefold() for f in folders}
    if missing_names:
        log.warning("Configured folder names not found on X: %s", sorted(missing_names))
    return selected


# ---------- per-post pipeline -------------------------------------------------


def _process_post(
    post: Post,
    *,
    cfg: Config,
    store: BaseStore,
    classifier: Classifier | None,
    reporter: Reporter | None,
    model_builder: ModelBuilder | None,
    model_reviewer: ModelReviewer | None,
    expander: ContextExpander,
    summary: RunSummary,
    reprocessing: bool = False,
    allow_retweet_redirect: bool = True,
    count_as_new: bool = True,
) -> None:
    # Dedupe: DB state OR prior report on disk.
    # Skip the dedupe check when reprocessing from storage — the caller already
    # filtered posts to a retryable status, and `failed` would otherwise look
    # terminal to has_processed_post.
    if not reprocessing:
        if store.has_processed_post(post.post_id):
            summary.posts_skipped += 1
            return
        if store.get_report_by_post_id(post.post_id):
            summary.posts_skipped += 1
            store.mark_processed(
                PostProcessing(post_id=post.post_id, status="reported")
            )
            return

        store.save_raw_post(post)
        # posts_new counts new *bookmarks*; a substituted RT original arrives
        # via the redirect recursion (count_as_new=False) and must not inflate
        # the count past posts_fetched.
        if count_as_new:
            summary.posts_new += 1
    else:
        # Post is already in storage; don't double-count as "new".
        # Belt-and-suspenders: if it somehow already produced a report on disk,
        # don't regenerate — just reconcile state and move on.
        if store.get_report_by_post_id(post.post_id):
            summary.posts_skipped += 1
            store.mark_processed(
                PostProcessing(post_id=post.post_id, status="reported")
            )
            return

    # Pure retweet: the wrapper carries no content of its own (the API
    # truncates its text to an "RT @author: ..." stub) — the bookmark's
    # substance is the original post. Mark the wrapper terminally skipped and
    # process the original under its own post_id, so an RT and a direct
    # bookmark of the same post dedupe to one report. Falls through to normal
    # processing of the stub when the original can't be resolved (conservative:
    # never lose a bookmark). One redirect hop only — guards against malformed
    # mutual-RT data looping.
    if post.retweeted_post_id and allow_retweet_redirect:
        original = expander.resolve_retweet(post)
        if original is not None:
            store.mark_processed(PostProcessing(post_id=post.post_id, status="skipped"))
            summary.notes.append(f"rt-redirect {post.post_id} -> {original.post_id}")
            log.info(
                "Pure retweet %s — processing original post %s",
                post.post_id,
                original.post_id,
            )
            _process_post(
                original,
                cfg=cfg,
                store=store,
                classifier=classifier,
                reporter=reporter,
                model_builder=model_builder,
                model_reviewer=model_reviewer,
                expander=expander,
                summary=summary,
                reprocessing=False,
                allow_retweet_redirect=False,
                count_as_new=False,
            )
            return
        if expander.client is None:
            # No client (a --skip-fetch resume) means "can't resolve right
            # now", not "original is gone" — leave the wrapper queued for the
            # next real fetch run instead of burning the bookmark on the stub.
            store.mark_processed(PostProcessing(post_id=post.post_id, status="queued"))
            summary.notes.append(f"rt-defer {post.post_id} (no client)")
            log.info(
                "Pure retweet %s — original %s not in store and no client; deferring",
                post.post_id,
                post.retweeted_post_id,
            )
            return
        log.warning(
            "Could not resolve retweet original %s; processing the RT stub",
            post.retweeted_post_id,
        )

    # Queue marker — makes `queued` distinct from `skipped` in state inspection.
    store.mark_processed(PostProcessing(post_id=post.post_id, status="queued"))

    ctx = expander.expand(post)
    for related in (ctx.parent_post, ctx.quoted_post, *ctx.thread_posts):
        if related is not None:
            store.save_raw_post(related)

    if cfg.runtime.dry_run or classifier is None:
        # Leave the `queued` marker written above untouched so a subsequent
        # real run picks the post up (has_processed_post treats `queued` as
        # not-yet-processed). Writing a terminal "skipped" row here would
        # silently poison all dry-run'd posts for the next real run.
        summary.notes.append(f"dry-run skip {post.post_id}")
        return

    # Fetch photos (ephemeral, in-memory) so the classifier and reporter can both
    # attach them. Covers the bookmarked post plus any freshly-fetched context
    # (parent / thread ancestors / quoted) that carries photos, in the same order
    # they appear in the prompt block — thread photos follow the same toggle as
    # thread text so attachments stay aligned. Off unless analyze_images.
    if cfg.media.analyze_images:
        ctx.images = collect_context_images(
            ctx,
            cfg.media.max_images_per_post,
            include_thread=cfg.reporting.include_thread_context,
        )

    # Classify.
    try:
        classification = classifier.classify(ctx)
    except ClassificationError as e:
        summary.posts_failed += 1
        store.mark_processed(
            PostProcessing(post_id=post.post_id, status="failed", last_error=str(e))
        )
        return

    store.save_classification(post.post_id, classification)
    summary.posts_classified += 1

    if not classification.markets_related or classification.category == "ignore":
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

    if not classification.write_report or reporter is None:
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

    # Generate + persist report.
    try:
        report = reporter.generate_report(ctx, classification)
    except ReportError as e:
        summary.posts_failed += 1
        store.mark_processed(
            PostProcessing(
                post_id=post.post_id,
                status="failed",
                markets_related=True,
                write_report=True,
                category=classification.category,
                last_error=str(e),
            )
        )
        return

    store.save_report_metadata(report)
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

    # Optional: build + review an Excel model for this post.
    _maybe_build_model(
        ctx=ctx,
        classification=classification,
        report=report,
        cfg=cfg,
        builder=model_builder,
        reviewer=model_reviewer,
        summary=summary,
    )


# ---------- modeling stage ---------------------------------------------------


def _maybe_build_model_stack(
    llm: object | None, cfg: Config
) -> tuple[ModelBuilder | None, ModelReviewer | None]:
    """Instantiate the builder + reviewer when the feature is enabled.

    Returns (None, None) when modeling is off, the LLM isn't available
    (dry-run), or when the stack fails to init — the pipeline keeps running
    without Excel output rather than crashing the whole run.
    """
    if not cfg.modeling.build_excel_model or llm is None:
        return None, None
    try:
        builder = ModelBuilder(llm, cfg)
        reviewer = ModelReviewer(llm, cfg)
    except Exception as e:  # noqa: BLE001 — modeling misconfig shouldn't kill run
        log.warning("Modeling stack failed to initialize; skipping: %s", e)
        return None, None
    return builder, reviewer


def _maybe_build_model(
    *,
    ctx: ContextPackage,
    classification: Classification,
    report: ReportMetadata,
    cfg: Config,
    builder: ModelBuilder | None,
    reviewer: ModelReviewer | None,
    summary: RunSummary,
) -> None:
    """Run the builder + reviewer when the classifier flagged needs_model.

    Never-raising wrapper: the markdown report is the primary artifact,
    so an unexpected exception inside the modeling stage must not regress
    the post's `reported` state to `failed` in the outer handler.
    """
    try:
        _maybe_build_model_inner(
            ctx=ctx,
            classification=classification,
            report=report,
            cfg=cfg,
            builder=builder,
            reviewer=reviewer,
            summary=summary,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("Unhandled error in modeling stage for %s", ctx.post.post_id)
        summary.notes.append(f"model:exception {ctx.post.post_id}: {e}")


def _maybe_build_model_inner(
    *,
    ctx: ContextPackage,
    classification: Classification,
    report: ReportMetadata,
    cfg: Config,
    builder: ModelBuilder | None,
    reviewer: ModelReviewer | None,
    summary: RunSummary,
) -> None:
    if builder is None or reviewer is None:
        return
    if not classification.needs_model:
        return
    eligible = tuple(cfg.modeling.eligible_categories) or _REPORT_CATEGORIES
    if classification.category not in eligible:
        return

    analysis_dir = (cfg.root / report.file_path).parent
    try:
        report_body = read_text(cfg.root / report.file_path)
    except OSError as e:
        log.warning("Could not re-read report for modeling: %s", e)
        return

    # Build/review loop, bounded by max_model_runs: every build is reviewed
    # (including the last, so model_review.md always describes the workbook on
    # disk); while the verdict is needs_rework and runs remain, rebuild with
    # the reviewer's repair guidance.
    post_id = ctx.post.post_id
    feedback = ""
    prior_grade = ""  # verdict that triggered the current repair run
    for run_no in range(1, cfg.modeling.max_model_runs + 1):
        # Before a repair run, snapshot the last good artifacts: a failed
        # repair has already overwritten model.ipynb (and the dying notebook
        # may have partially rewritten model.xlsx), which would leave the
        # disk artifacts out of sync with the persisted review.
        snapshot = _snapshot_artifacts(analysis_dir, cfg) if run_no > 1 else []
        # On a repair run, hand the builder the prior working notebook so it
        # makes a targeted edit (preserving the cells that already executed)
        # rather than rebuilding from scratch — far less likely to introduce a
        # fresh execution error than a full regeneration.
        prior_notebook = (
            notebook_to_cells_json(analysis_dir / cfg.modeling.notebook_filename)
            if run_no > 1
            else ""
        )
        build = builder.build(
            analysis_dir=analysis_dir,
            ctx=ctx,
            classification=classification,
            report_body=report_body,
            review_feedback=feedback,
            prior_notebook=prior_notebook,
        )
        if not build.ok:
            if run_no == 1:
                log.warning("Model build failed for %s: %s", post_id, build.error)
                summary.notes.append(f"model:build-failed {post_id}")
            else:
                # Persist the failed repair's full log (header + cell outputs +
                # stderr traceback) before the restore rolls it back — otherwise
                # the only record of why the repair broke is discarded.
                _write_repair_failure_log(analysis_dir, cfg, build)
                _restore_artifacts(snapshot)
                log.warning(
                    "Repair-pass build failed for %s: %s — prior workbook and "
                    "review stand (see %s_repair_failed log)",
                    post_id,
                    build.error,
                    Path(cfg.modeling.log_filename).stem,
                )
                summary.notes.append(f"model:repair-failed {post_id}")
                # The restored workbook's verdict is back on disk and matches
                # it — re-emit the bare graded note so it stays the LAST model
                # note (the manual narrator keys off these prefixes for the
                # review preview).
                summary.notes.append(f"model:{prior_grade} {post_id}")
            return

        review = reviewer.review(
            analysis_dir=analysis_dir,
            classification=classification,
            report_body=report_body,
            build=build,
        )
        if not review.ok:
            # On a repair run the rebuilt workbook stands, but model_review.md
            # still holds the previous verdict — this note flags the gap.
            summary.notes.append(f"model:review-failed {post_id}")
            return

        if not review.needs_rework or run_no == cfg.modeling.max_model_runs:
            # Final verdict. Keep the bare `model:<grade>` shape as the last
            # model note — the manual narrator keys off these prefixes.
            summary.notes.append(f"model:{review.grade} {post_id}")
            return

        summary.notes.append(f"model:r{run_no}:needs_rework {post_id}")
        feedback = review.repair_guidance
        prior_grade = review.grade
        log.info(
            "Rebuilding model for %s per reviewer guidance (run %d/%d)",
            post_id,
            run_no + 1,
            cfg.modeling.max_model_runs,
        )


def _snapshot_artifacts(analysis_dir: Path, cfg: Config) -> list[tuple[Path, bytes | None]]:
    """In-memory copies of the workbook / notebook / log ahead of a repair build.

    `None` records a file that did not exist pre-repair (e.g. model.log after
    a clean first build) so restore can delete what the failed repair wrote —
    otherwise a failed-repair log would sit next to the restored workbook.
    The repair-failure detail still reaches the app log via the caller's
    log.warning with build.error.
    """
    snapshot: list[tuple[Path, bytes | None]] = []
    for name in (
        cfg.modeling.xlsx_filename,
        cfg.modeling.notebook_filename,
        cfg.modeling.log_filename,
    ):
        path = analysis_dir / name
        try:
            snapshot.append((path, path.read_bytes() if path.exists() else None))
        except OSError as e:
            log.warning("Could not snapshot %s before repair build: %s", path, e)
    return snapshot


def _write_repair_failure_log(
    analysis_dir: Path, cfg: Config, build: BuildResult
) -> None:
    """Persist a failed repair build's log so the failure stays diagnosable.

    A failed repair is rolled back by `_restore_artifacts` (the prior good
    model.log returns), which would otherwise discard the only record of why
    the repair broke. Write the full log (header + cell outputs + stderr
    traceback) to a sibling `<log>_repair_failed` file that the restore leaves
    alone.
    """
    log_p = Path(cfg.modeling.log_filename)
    dest = analysis_dir / f"{log_p.stem}_repair_failed{log_p.suffix}"
    try:
        atomic_write_text(dest, build.execution.log_text)
    except OSError as e:
        log.warning("Could not write repair-failure log %s: %s", dest, e)


def _restore_artifacts(snapshot: list[tuple[Path, bytes | None]]) -> None:
    """Put the pre-repair artifacts back after a failed repair build."""
    for path, data in snapshot:
        try:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        except OSError as e:
            log.warning("Could not restore %s after failed repair build: %s", path, e)


def run_index_only(cfg: Config) -> Path:
    """Rebuild reports/index.md without fetching or processing any new posts."""
    store = get_store(cfg)
    try:
        return Indexer(cfg, store).rebuild()
    finally:
        store.close()
