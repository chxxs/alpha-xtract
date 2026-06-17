"""Convert X API v2 payloads into our internal `Post` objects.

Handles:
- user expansions (attach author metadata by author_id)
- referenced_tweets (reply/quote/retweet relationships ->
  parent_post_id / quoted_post_id / retweeted_post_id)
- note_tweet (long-form tweet text overrides truncated `text`)
- per-response user / includes merging
"""

from __future__ import annotations

from collections.abc import Iterable

from alpha_xtract.models import Author, MediaItem, Post

# Chars of an X Article body kept in storage. The full body is large (often
# 10k+ chars); we persist only this prefix (typed `Post.article_excerpt` and a
# matching trim of `raw_json['article']['plain_text']`) and let the full text
# ride the ephemeral `Post.article_text` into the classifier.
ARTICLE_EXCERPT_CHARS = 400


def users_index(includes: dict) -> dict[str, dict]:
    return {u["id"]: u for u in includes.get("users", []) or []}


def media_index(includes: dict) -> dict[str, dict]:
    """Index `includes.media` by media_key for attachment lookup."""
    return {
        m["media_key"]: m
        for m in includes.get("media", []) or []
        if m.get("media_key")
    }


def _author_from_includes(author_id: str, users: dict[str, dict]) -> Author:
    u = users.get(author_id, {})
    return Author(
        id=author_id,
        username=u.get("username"),
        name=u.get("name"),
        verified=u.get("verified"),
        description=u.get("description"),
    )


def _relations(tweet: dict) -> tuple[str | None, str | None, str | None, list[str]]:
    """Return (parent_post_id, quoted_post_id, retweeted_post_id, all_referenced_ids).

    A `retweeted` reference marks a pure RT — the tweet's own `text` is just a
    truncated "RT @author: ..." stub, so the runner substitutes the original.
    """
    parent_id: str | None = None
    quoted_id: str | None = None
    retweeted_id: str | None = None
    all_ids: list[str] = []
    for ref in tweet.get("referenced_tweets") or []:
        ref_id = ref.get("id")
        if not ref_id:
            continue
        all_ids.append(ref_id)
        kind = ref.get("type")
        if kind == "replied_to":
            parent_id = ref_id
        elif kind == "quoted":
            quoted_id = ref_id
        elif kind == "retweeted":
            retweeted_id = ref_id
    return parent_id, quoted_id, retweeted_id, all_ids


def _text(tweet: dict) -> str:
    """Prefer `note_tweet.text` (long-form) over truncated `text`."""
    note = (tweet.get("note_tweet") or {}).get("text")
    return note or tweet.get("text") or ""


def _article(tweet: dict) -> tuple[str | None, str, str | None]:
    """Extract X Article (long-form) content as (title, full_text, excerpt).

    `full_text` is the entire article body (kept in memory for the classifier);
    `excerpt` is its first `ARTICLE_EXCERPT_CHARS` chars (the only body text
    persisted). All empty/None when the tweet carries no article. An article
    tweet's own `text` is just a `t.co` link — the substance lives here.
    """
    art = tweet.get("article") or {}
    title = art.get("title")
    full = art.get("plain_text") or art.get("preview_text") or ""
    excerpt = full[:ARTICLE_EXCERPT_CHARS] or None
    return title, full, excerpt


def _persistable_raw(tweet: dict, excerpt: str | None) -> dict:
    """Return a copy of the raw tweet safe to persist verbatim.

    `Post.raw_json` is stored as-is by both backends, so the full article body
    would otherwise reach the DB through it. Trim `article.plain_text` down to
    the excerpt; everything else is left untouched. Returns the original dict
    unchanged when there is no article body to trim.
    """
    art = tweet.get("article")
    if not isinstance(art, dict) or "plain_text" not in art:
        return tweet
    trimmed = dict(tweet)
    trimmed_art = dict(art)
    trimmed_art["plain_text"] = excerpt or ""
    trimmed["article"] = trimmed_art
    return trimmed


def _media(tweet: dict, media: dict[str, dict]) -> list[MediaItem]:
    """Resolve a tweet's `attachments.media_keys` against the media index.

    Videos / animated GIFs are kept (so the model can be told they exist) but
    only photos carry a `url`; everything else is tracked, never downloaded.
    """
    keys = (tweet.get("attachments") or {}).get("media_keys") or []
    items: list[MediaItem] = []
    for key in keys:
        m = media.get(key)
        if not m:
            continue
        items.append(
            MediaItem(
                # `or "unknown"` (not a get-default) so an explicit `null` type
                # coerces too — otherwise a single bad media row would raise a
                # ValidationError and abort the entire fetch page.
                media_key=key,
                type=m.get("type") or "unknown",
                url=m.get("url"),
                alt_text=m.get("alt_text"),
            )
        )
    return items


def normalize_tweet(
    tweet: dict,
    users: dict[str, dict],
    source_folder: str | None = None,
    source_folder_id: str | None = None,
    media: dict[str, dict] | None = None,
) -> Post:
    """Turn one raw X tweet dict into a Post."""
    parent_id, quoted_id, retweeted_id, refs = _relations(tweet)
    article_title, article_text, article_excerpt = _article(tweet)
    return Post(
        post_id=tweet["id"],
        author=_author_from_includes(tweet.get("author_id", ""), users),
        created_at=tweet.get("created_at"),
        text=_text(tweet),
        raw_json=_persistable_raw(tweet, article_excerpt),
        conversation_id=tweet.get("conversation_id"),
        parent_post_id=parent_id,
        quoted_post_id=quoted_id,
        retweeted_post_id=retweeted_id,
        referenced_tweet_ids=refs,
        media=_media(tweet, media or {}),
        article_title=article_title,
        article_excerpt=article_excerpt,
        article_text=article_text,
        source_folder=source_folder,
        source_folder_id=source_folder_id,
    )


def normalize_page(
    payload: dict,
    source_folder: str | None = None,
    source_folder_id: str | None = None,
) -> tuple[list[Post], list[Post]]:
    """Normalize one paginated response.

    Returns (primary_posts, include_posts):
    - primary_posts: bookmarks the user asked for
    - include_posts: referenced posts in `includes.tweets` (parent / quoted)
    """
    includes = payload.get("includes", {}) or {}
    users = users_index(includes)
    media = media_index(includes)

    primary = [
        normalize_tweet(t, users, source_folder, source_folder_id, media=media)
        for t in payload.get("data", []) or []
    ]
    included = [
        normalize_tweet(t, users, media=media)
        for t in includes.get("tweets", []) or []
    ]
    return primary, included


def merge_pages(pages: Iterable[dict]) -> tuple[list[Post], list[Post]]:
    """Flatten an iterable of response pages into two post lists."""
    primary: list[Post] = []
    included: list[Post] = []
    for page in pages:
        p, i = normalize_page(page)
        primary.extend(p)
        included.extend(i)
    return primary, included


def extract_entities_urls(tweet: dict) -> list[str]:
    """Pull out URLs embedded in the tweet entities (handy for prompts)."""
    entities = tweet.get("entities") or {}
    urls = [u.get("expanded_url") or u.get("url") for u in (entities.get("urls") or [])]
    return [u for u in urls if u]


def extract_cashtags(tweet: dict) -> list[str]:
    """Pull out `$CASHTAG` tokens if X labeled them as entities."""
    entities = tweet.get("entities") or {}
    return [t.get("tag", "").upper() for t in (entities.get("cashtags") or []) if t.get("tag")]
