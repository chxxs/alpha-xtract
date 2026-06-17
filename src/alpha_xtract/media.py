"""Ephemeral photo fetching for LLM image analysis.

Photos are downloaded from X's public CDN (pbs.twimg.com — no auth required) at
classify / report time, base64-encoded in memory, and never written to disk.
Failures are swallowed and logged so a dead image URL never kills a run — the
same conservative stance as context expansion.
"""

from __future__ import annotations

import base64
import logging

import requests

from alpha_xtract.models import ContextPackage, ImageData, Post

log = logging.getLogger(__name__)

# Request a bounded rendition from the CDN to keep token cost / latency in check.
_PHOTO_SIZE = "medium"
_TIMEOUT_S = 20
# Providers accept these image media types; anything else is relabeled to a safe
# default rather than risking a rejected request.
_DEFAULT_MEDIA_TYPE = "image/jpeg"
_ALLOWED_MEDIA_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def _sized_url(url: str) -> str:
    """Append the pbs.twimg.com `name=` size hint, preserving any query string."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}name={_PHOTO_SIZE}"


def fetch_image(url: str) -> ImageData | None:
    """Download one photo and return it as base64 ImageData, or None on failure."""
    try:
        resp = requests.get(_sized_url(url), timeout=_TIMEOUT_S)
        resp.raise_for_status()
    except requests.RequestException as e:
        # Don't surface the URL at WARNING — it's derived from a private bookmark
        # (CLAUDE.md: gate raw post content on DEBUG). The exception class name is
        # enough to triage; full detail goes to DEBUG.
        log.warning("Image fetch failed (%s); skipping", type(e).__name__)
        log.debug("Image fetch failed for %s: %s", url, e)
        return None
    content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not content_type:
        # Some CDN responses omit the header; X serves JPEG by default, so be
        # lenient and assume JPEG rather than dropping a likely-valid image.
        media_type = _DEFAULT_MEDIA_TYPE
    elif content_type in _ALLOWED_MEDIA_TYPES:
        media_type = content_type
    else:
        # A non-image 200 (HTML error page, octet-stream, ...) would become a
        # corrupt image block and could hard-fail the LLM call — drop it instead.
        log.warning("Skipping non-image response (%s)", content_type)
        log.debug("Non-image response from %s", url)
        return None
    return ImageData(
        base64=base64.b64encode(resp.content).decode("ascii"),
        media_type=media_type,
    )


def collect_context_images(
    ctx: ContextPackage, max_images_per_post: int, include_thread: bool = True
) -> list[ImageData]:
    """Fetch photos for an LLM call: the bookmarked post + fetched context.

    Order matches the prompt block (bookmarked -> parent -> earlier thread ->
    quoted) so image references in the text line up with the attachment
    sequence. `include_thread` must mirror the prompt's flag
    (`cfg.reporting.include_thread_context`): when thread text is excluded,
    thread photos are too — an unanchored attachment would misalign the
    manifest. Posts reloaded from the store carry no media (never persisted),
    so they contribute nothing. Shared by the daily and manual runners so
    their image scope can't diverge.
    """
    related_posts = (
        ctx.post,
        ctx.parent_post,
        *(ctx.thread_posts if include_thread else ()),
        ctx.quoted_post,
    )
    return [
        img
        for related in related_posts
        if related is not None and related.media
        for img in collect_post_images(related, max_images_per_post)
    ]


def collect_post_images(post: Post, max_images: int) -> list[ImageData]:
    """Fetch up to `max_images` photo attachments from a post.

    Videos / animated GIFs and photos without a resolved URL are skipped. A
    failed download is dropped silently (logged) — partial image context is
    better than failing the post.
    """
    images: list[ImageData] = []
    for m in post.media:
        if len(images) >= max_images:
            break
        if not m.is_photo or not m.url:
            continue
        img = fetch_image(m.url)
        if img is not None:
            images.append(img)
    return images
