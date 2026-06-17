"""Summarize workflow — topic filter + digest writer.

Two LLM-backed pieces, both reusing the shared `BaseLLM` surface and the same
retry discipline as the classifier / reporter:

  - `TopicFilter`: a lightweight yes/no relevance check on a single bookmark's
    own content (text + article excerpt + linked sources). Used to narrow the
    bookmark set to a topic before summarizing. Can run on a cheaper model than
    the summary writer (see SummarizeConfig.filter_llm).
  - `Summarizer`: turns expanded bookmark context into a markdown digest, either
    one combined document over many bookmarks (`summarize_all`) or one per
    bookmark (`summarize_each`).

`render_document` wraps a generated body in a consistent shell (title, optional
topic line, a "bookmarks covered" provenance list, and a generated-at footer) —
the summarize equivalent of `Reporter._render_template`. Nothing here writes to
disk or to storage; the runner owns paths, files, and the JSON state tracker.
"""

from __future__ import annotations

import logging

from tenacity import RetryError

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import ContextPackage, ImageData, Post, TopicVerdict
from alpha_xtract.utils.dates import iso_utc
from alpha_xtract.utils.files import read_text
from alpha_xtract.utils.retries import max_attempts_from, with_retries

log = logging.getLogger(__name__)


class TopicFilterError(RuntimeError):
    """Raised after all topic-filter retries fail."""


class SummaryError(RuntimeError):
    """Raised after all summary-generation retries fail."""


# ---------- topic filter ------------------------------------------------------


class TopicFilter:
    """Yes/no relevance check on a bookmark's own content against a topic."""

    def __init__(self, llm: BaseLLM, cfg: Config, *, max_retries: int | None = None):
        self.llm = llm
        self.cfg = cfg
        # Honor the filter LLM's own retry budget when running on an override
        # (summarize.filter_llm); fall back to the main llm's for the reuse case.
        self._max_retries = cfg.llm.max_retries if max_retries is None else max_retries
        self._system = read_text(cfg.abs_path(cfg.prompts.topic_filter_system))
        self._user_template = read_text(cfg.abs_path(cfg.prompts.topic_filter_user))

    def is_relevant(self, post: Post, topic: str) -> tuple[bool, str]:
        """Return (related, reason). Judges the bookmark's own text only.

        Deliberately pre-expansion (no parent/quoted/thread fetch) so the check
        stays cheap — the runner expands threads only for the matches. A
        quote-only post whose substance lives in the quoted tweet may therefore
        read thin here; that is the documented cost/accuracy trade-off.

        A garbled / unparseable verdict raises `TopicFilterError` (after retries)
        rather than defaulting to "not related" — the caller excludes the post
        for this run WITHOUT recording a verdict, so it is reconsidered next run
        instead of being silently dropped forever. Coercion runs inside the
        retried unit so a malformed response gets another shot before giving up.
        """
        user = self._user_template.format(topic=topic, post_block=_filter_block(post))
        max_attempts = max_attempts_from(self._max_retries)

        def _attempt() -> tuple[bool, str]:
            raw = self.llm.complete_json(self._system, user, response_model=TopicVerdict)
            return _coerce_verdict(raw)

        try:
            return with_retries(
                _attempt,
                max_attempts=max_attempts,
                exc_types=(ValueError, RuntimeError),
            )
        except (ValueError, RuntimeError, RetryError) as e:
            raise TopicFilterError(
                f"Topic filter failed after {max_attempts} attempts: {e}"
            ) from e


def _filter_block(post: Post) -> str:
    """Compact, pre-expansion view of a bookmark for the relevance check."""
    parts = [f"author: @{post.author.username or post.author.id}", f"text:\n{post.text}"]
    article = post.article_block()
    if article:
        parts.append(f"article:\n{article}")
    links = post.external_links()
    if links:
        parts.append("linked sources:\n" + "\n".join(f"- {u}" for u in links))
    return "\n".join(parts)


def _coerce_verdict(raw: dict) -> tuple[bool, str]:
    """Extract (related, reason), tolerating bools / 0-1 / yes-no strings.

    Anything else — a missing key, null, "maybe", an unexpected type — RAISES
    rather than silently defaulting to "not related". A silent False would be
    persisted as a non-match and, with remove_dupes on, permanently drop a
    possibly-relevant bookmark from future digests (review M1). Raising routes
    the post through the retry / TopicFilterError path instead.
    """
    if not isinstance(raw, dict):
        raise ValueError("Expected a JSON object from topic filter")
    value = raw.get("related")
    reason = str(raw.get("reason") or "")
    if isinstance(value, bool):  # before int — bool is an int subclass
        return value, reason
    if isinstance(value, int) and value in (0, 1):
        return bool(value), reason
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "yes", "y", "1"):
            return True, reason
        if token in ("false", "no", "n", "0"):
            return False, reason
    raise ValueError(f"Topic filter returned an unrecognized 'related' value: {value!r}")


# ---------- summarizer --------------------------------------------------------


class Summarizer:
    """Generate markdown digests from expanded bookmark context."""

    def __init__(self, llm: BaseLLM, cfg: Config):
        self.llm = llm
        self.cfg = cfg
        self._system = read_text(cfg.abs_path(cfg.prompts.summarize_system))
        self._user_all = read_text(cfg.abs_path(cfg.prompts.summarize_user_all))
        self._user_each = read_text(cfg.abs_path(cfg.prompts.summarize_user_each))

    def summarize_all(self, packages: list[ContextPackage], topic: str) -> str:
        """One combined digest over many bookmarks. Returns the LLM body."""
        if not packages:
            raise SummaryError("summarize_all called with no posts")
        blocks: list[str] = []
        # Concatenate photos across bookmarks in the same order as the blocks so
        # the attachment sequence tracks the digest text. Volume scales with the
        # batch (≤ max_posts × max_images_per_post) — scope with --topic/--max-posts.
        images: list[ImageData] = []
        for i, ctx in enumerate(packages, start=1):
            block = ctx.to_prompt_block(include_thread=self.cfg.summarize.include_threads)
            blocks.append(f"### Bookmark {i} — post_id {ctx.post.post_id}\n\n{block}")
            images.extend(ctx.images)
        user = self._user_all.format(
            topic=topic or "(none)",
            count=len(packages),
            posts_block="\n\n".join(blocks),
        )
        return self._generate(user, images)

    def summarize_each(self, ctx: ContextPackage, topic: str) -> str:
        """One summary for a single bookmark. Returns the LLM body."""
        user = self._user_each.format(
            topic=topic or "(none)",
            post_block=ctx.to_prompt_block(
                include_thread=self.cfg.summarize.include_threads
            ),
        )
        return self._generate(user, ctx.images)

    def _generate(self, user: str, images: list[ImageData] | None = None) -> str:
        max_attempts = max_attempts_from(self.cfg.llm.max_retries)
        try:
            # Retry on any Exception — provider transport errors aren't always
            # Value/RuntimeError (same stance as Reporter.generate_report).
            return with_retries(
                lambda: self._invoke(user, images),
                max_attempts=max_attempts,
                exc_types=(Exception,),
            )
        except Exception as e:
            raise SummaryError(
                f"Summary generation failed after {max_attempts} attempts: {e}"
            ) from e

    def _invoke(self, user: str, images: list[ImageData] | None = None) -> str:
        body = self.llm.generate(self._system, user, images=images or None).strip()
        if not body:
            raise RuntimeError("LLM returned an empty summary body")
        reason = _degenerate_reason(body)
        if reason is not None:
            # Non-empty but clearly not a summary (prompt echo / corrupted decode).
            # Raise so the existing retry re-rolls instead of writing garbage to
            # disk — the gap the 2026-06-09 garbled Dune summary slipped through.
            raise RuntimeError(f"LLM returned a degenerate summary body: {reason}")
        return body


def _is_scaffold_line(line: str) -> bool:
    """True for a '=== TEXT ===' prompt-block delimiter line.

    Our prompt blocks fence sections with `=== … ===` rails; a faithful summary
    never emits one, so its presence means the model echoed the input. Requires
    real (non-'=') content between the rails so a markdown setext underline
    ('====') is not mistaken for scaffolding.
    """
    s = line.strip()
    if not (s.startswith("==") and s.endswith("==")):
        return False
    return bool(s.strip("=").strip())


def _degenerate_reason(body: str) -> str | None:
    """A short reason if `body` is non-empty but not a usable summary, else None."""
    if "�" in body:
        return "contains Unicode replacement characters (corrupted decode)"
    if any(_is_scaffold_line(ln) for ln in body.splitlines()):
        return "echoes prompt scaffolding (a '=== … ===' delimiter line)"
    return None


# ---------- document rendering (pure) -----------------------------------------


def render_document(
    *,
    title: str,
    body: str,
    posts: list[Post],
    topic: str,
    generated_at: str | None = None,
) -> str:
    """Wrap a generated summary body in the digest shell.

    Adds an H1 title, an optional topic-focus line, the body, a "Bookmarks
    covered" provenance list (author · id · url), and a generated-at footer.
    Pure — no I/O — so it is easy to golden-test.
    """
    out = f"# {title}\n\n"
    if topic:
        out += f"> Topic focus: {topic}\n\n"
    out += body.rstrip("\n") + "\n"
    if posts:
        out += "\n---\n\n## Bookmarks covered\n\n"
        for p in posts:
            out += f"- {_provenance_line(p)}\n"
    out += f"\n---\n_Generated by alpha-xtract on {generated_at or iso_utc()}._\n"
    return out


def _provenance_line(post: Post) -> str:
    handle = post.author.username or post.author.id
    url = _tweet_url(post)
    line = f"@{handle} · `{post.post_id}`"
    if url:
        line += f" · {url}"
    return line


def _tweet_url(post: Post) -> str | None:
    """Public X URL for a real (numeric-id) tweet; None for synthetic posts."""
    if post.post_id.isdigit() and post.author.username:
        return f"https://x.com/{post.author.username}/status/{post.post_id}"
    return None
