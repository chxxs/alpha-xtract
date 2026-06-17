"""Typed data models used throughout the pipeline.

Distinction between X API raw payloads and internal objects:
- Raw X JSON is preserved untouched for auditability (`Post.raw_json`).
- All downstream code (classifier, reporter, indexer) consumes the typed models
  defined here so we have a single canonical shape.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

# Hosts treated as "internal" to X when surfacing a post's outbound links — quote
# permalinks, X Article links, and bare t.co shorteners are not outside sources.
_X_INTERNAL_HOSTS = {"x.com", "twitter.com", "t.co", "pic.twitter.com", "pic.x.com"}

Category = Literal[
    "company_specific",
    "industry_focused",
    "global_macro",
    "event_driven",
    "ignore",
]

ProcessingStatus = Literal[
    "queued",
    "skipped",
    "classified",
    "reported",
    "failed",
]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Author(BaseModel):
    """User metadata attached to a post."""

    id: str
    username: str | None = None
    name: str | None = None
    verified: bool | None = None
    description: str | None = None


class MediaItem(BaseModel):
    """A media attachment on a post.

    `type` is one of "photo", "video", "animated_gif". Only photos carry a
    usable `url`; video / animated_gif are tracked for context but never
    downloaded or sent to the LLM (see CLAUDE.md "Media handling").
    """

    media_key: str
    type: str
    url: str | None = None
    alt_text: str | None = None

    @property
    def is_photo(self) -> bool:
        """True for a photo with a fetchable URL (the only analyzable media)."""
        return self.type == "photo" and bool(self.url)


class ImageData(BaseModel):
    """A fetched image ready to attach to an LLM call (base64, in-memory only)."""

    base64: str
    media_type: str  # e.g. "image/jpeg", "image/png"


class Post(BaseModel):
    """Normalized X post.

    Raw referenced/quoted/parent posts are stored as separate Post rows — this
    object only carries IDs, and the orchestrator stitches context by looking
    them up in the store.
    """

    post_id: str
    author: Author
    created_at: str | None = None
    text: str = ""
    raw_json: dict[str, Any] = Field(default_factory=dict)

    conversation_id: str | None = None
    quoted_post_id: str | None = None
    parent_post_id: str | None = None  # replied_to
    retweeted_post_id: str | None = None  # pure RT wrapper -> the original post
    referenced_tweet_ids: list[str] = Field(default_factory=list)

    # Media attachments resolved from the API response's `includes.media`.
    # `exclude=True` keeps it out of model_dump() so neither storage backend
    # persists it (the JSON backend serializes the whole model) — it is
    # ephemeral and survives only on the in-memory primary post that flows
    # straight into classification.
    media: list[MediaItem] = Field(default_factory=list, exclude=True)

    # X Article (long-form) content. `article_title` and the truncated
    # `article_excerpt` are persisted; the full body (`article_text`) is
    # ephemeral (`exclude=True`, like `media`) so it reaches the classifier —
    # the first LLM call — on the in-memory primary post without bloating
    # storage. Reloaded / quoted / resumed posts carry only the excerpt.
    article_title: str | None = None
    article_excerpt: str | None = None
    article_text: str = Field(default="", exclude=True)

    source_folder: str | None = None  # bookmark folder name (if known)
    source_folder_id: str | None = None

    inserted_at: str = Field(default_factory=_utcnow_iso)

    def article_block(self) -> str | None:
        """Render the post's X Article content for a prompt, or None if absent.

        Prefers the full in-memory body (`article_text`); falls back to the
        persisted 400-char `article_excerpt` for reloaded / quoted / resumed
        posts that no longer carry the full text.
        """
        body = self.article_text or self.article_excerpt
        if not (self.article_title or body):
            return None
        parts: list[str] = []
        if self.article_title:
            parts.append(f"title: {self.article_title}")
        if body:
            parts.append(f"body:\n{body}")
        return "\n".join(parts)

    def external_links(self) -> list[str]:
        """Outbound non-X URLs the post links to, for prompt display.

        Surfaces genuine outside articles / sources so the model can recognize a
        post whose value is the external piece it points to. X-internal links
        (quote-tweet permalinks, X Article links, bare t.co) are filtered out.
        Derived from `raw_json` entities (the typed surface omits them); empty
        when the post has no outbound links.
        """
        entities = self.raw_json.get("entities") or {}
        links: list[str] = []
        seen: set[str] = set()
        for u in entities.get("urls") or []:
            link = u.get("expanded_url") or u.get("unwound_url") or u.get("url") or ""
            if not link:
                continue
            host = urlparse(link).netloc.lower().removeprefix("www.")
            if host in _X_INTERNAL_HOSTS or host.endswith((".twitter.com", ".x.com")):
                continue
            if link not in seen:
                seen.add(link)
                links.append(link)
        return links


class Classification(BaseModel):
    """Structured classifier output. Matches schema in config/prompts/markets/classify/classify_system.md."""

    markets_related: bool
    write_report: bool
    category: Category
    secondary_topics: list[str] = Field(default_factory=list)
    tickers: list[str] = Field(default_factory=list)
    industries: list[str] = Field(default_factory=list)
    macro_topics: list[str] = Field(default_factory=list)
    event_type: str | None = None
    tweet_summary: str = ""
    report_title: str = ""
    report_slug: str = ""
    index_summary: str = ""
    # True when the post has enough quantifiable substance (drivers, catalysts,
    # sized impacts) that a generated Excel workbook would meaningfully extend
    # the markdown report. Defaults to False so a post without this signal
    # never triggers the model-builder stage.
    needs_model: bool = False

    def primary_topic(self) -> str:
        """Return the best single label for grouping (ticker > industry > macro > event)."""
        if self.tickers:
            return self.tickers[0].upper()
        if self.industries:
            return self.industries[0]
        if self.macro_topics:
            return self.macro_topics[0]
        if self.event_type:
            return self.event_type
        return "General"


class TopicVerdict(BaseModel):
    """Lightweight yes/no output of the summarize topic filter.

    `related` is the only load-bearing field; `reason` is a short audit clause.
    Used as the `response_model` for the TopicFilter's `complete_json` call.
    """

    related: bool
    reason: str = ""


class ReportMetadata(BaseModel):
    """Bookkeeping for a generated report. The markdown body lives on disk."""

    report_id: str
    post_id: str
    category: Category
    primary_topic: str
    title: str
    summary: str
    file_path: str  # relative to project root
    source_folder: str | None = None
    created_at: str = Field(default_factory=_utcnow_iso)


class PostProcessing(BaseModel):
    """Per-post pipeline state — used to drive dedupe and the daily-run summary."""

    post_id: str
    status: ProcessingStatus
    markets_related: bool | None = None
    write_report: bool | None = None
    category: Category | None = None
    primary_topic: str | None = None
    report_slug: str | None = None
    last_error: str | None = None
    processed_at: str = Field(default_factory=_utcnow_iso)


class RunRecord(BaseModel):
    """One daily-run row. Useful for auditing and for exposing progress in the CLI."""

    run_id: str
    started_at: str
    finished_at: str | None = None
    status: Literal["running", "succeeded", "failed"] = "running"
    posts_fetched: int = 0
    posts_new: int = 0
    posts_reported: int = 0
    notes: str | None = None
    # LLM usage totals across the run (standardized fields — see llm/usage.py).
    # cost_usd is None when no call carried a price (dry-run, unpriced model);
    # for provider=claude_code it is the CLI-reported API-equivalent figure,
    # not actual spend (billing is the operator's subscription).
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None


class ContextPackage(BaseModel):
    """Consolidated context handed to the LLM for classification / report writing."""

    post: Post
    parent_post: Post | None = None
    quoted_post: Post | None = None
    # Ancestors above the direct parent (oldest first), collected by walking the
    # reply chain — see ContextExpander._walk_ancestors. Empty when the bookmark
    # is not a reply or its parent is a thread root.
    thread_posts: list[Post] = Field(default_factory=list)

    # Photos fetched (base64) for the bookmarked post and any freshly-fetched
    # context (parent / thread ancestors / quoted), attached to the LLM call
    # alongside the text in the same order they appear in the prompt block.
    # Populated by the runner only when media analysis is on; empty otherwise so
    # the pipeline stays text-only.
    images: list[ImageData] = Field(default_factory=list)

    def to_prompt_block(self, include_thread: bool = True) -> str:
        """Render context as a plaintext block suitable for prompt injection."""
        parts: list[str] = [
            _post_section(
                self.post,
                "=== BOOKMARKED POST — saved by the user; this is the primary signal ===",
                show_meta=True,
            )
        ]
        if self.parent_post:
            parts.append(
                _post_section(
                    self.parent_post,
                    "=== Parent (replied-to) post — what the bookmark replies to ===",
                )
            )
        if include_thread and self.thread_posts:
            parts.append(
                "=== Earlier posts in this thread (oldest first) ===\n"
                "(These precede the parent post above — the parent replies to the "
                "last of them. Attribute each to its own author.)"
            )
            for p in self.thread_posts:
                parts.append(
                    _post_section(
                        p,
                        f"--- earlier thread post by @{p.author.username or p.author.id} ---",
                    )
                )
        if self.quoted_post:
            parts.append(
                _post_section(
                    self.quoted_post,
                    "=== Quoted post — referenced by the bookmark ===",
                    note=(
                        "(The text / article / media below belong to the post QUOTED by "
                        "the bookmark above — context the user pulled in, not the "
                        "bookmark's own words.)"
                    ),
                )
            )
        return "\n\n".join(parts)


def _post_section(
    post: Post,
    header: str,
    *,
    note: str | None = None,
    show_meta: bool = False,
) -> str:
    """Render one post (bookmarked / parent / quoted) as a labelled prompt block.

    Includes the post text plus, when present, its X Article body, any external
    article / source links, and an attached-media manifest. `show_meta` adds the
    bookmark's created_at / folder; `note` prepends a clarifying line (used to
    flag that a quoted post's content is not the bookmark's own words).
    """
    out = f"{header}\n"
    if note:
        out += f"{note}\n"
    out += f"post_id: {post.post_id}\n"
    out += f"author: @{post.author.username or post.author.id}\n"
    if show_meta:
        out += f"created_at: {post.created_at or 'unknown'}\n"
        out += f"folder: {post.source_folder or 'n/a'}\n"
    out += f"text:\n{post.text}\n"
    article = post.article_block()
    if article:
        out += f"\narticle:\n{article}\n"
    links = post.external_links()
    if links:
        joined = "\n".join(f"- {url}" for url in links)
        out += (
            "\nlinked external articles / sources "
            f"(the user may be flagging these):\n{joined}\n"
        )
    if post.media:
        out += f"\nattached media:\n{_media_manifest(post.media)}\n"
    return out


def _media_manifest(media: list[MediaItem]) -> str:
    """One line per attachment so the LLM knows what media exists.

    Photos are enumerated (with alt text when present) because their bytes are
    sent separately when image analysis is on. Videos / animated GIFs are flagged
    as present but explicitly not analyzed, so the model doesn't assume it saw
    everything.
    """
    lines: list[str] = []
    photo_n = 0
    for m in media:
        if m.type == "photo":
            photo_n += 1
            alt = f' — alt: "{m.alt_text}"' if m.alt_text else ""
            lines.append(f"- image {photo_n} (photo){alt}")
        else:
            lines.append(f"- {m.type} attached — not analyzed")
    return "\n".join(lines)
