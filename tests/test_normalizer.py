"""Normalizer tests — raw X JSON -> Post."""

from __future__ import annotations

from alpha_xtract.models import ContextPackage
from alpha_xtract.normalizer import (
    extract_cashtags,
    extract_entities_urls,
    merge_pages,
    normalize_page,
)


def _article_page(plain_text: str) -> dict:
    """A one-post page where the post is an X Article (text is just a t.co link)."""
    return {
        "data": [
            {
                "id": "art1",
                "author_id": "u",
                "text": "https://t.co/abc",
                "article": {
                    "title": "CPO Supply Chain 101",
                    "preview_text": "preview blurb",
                    "plain_text": plain_text,
                },
            }
        ],
        "includes": {"users": [{"id": "u", "username": "jasonschips"}]},
    }


def test_normalize_page_extracts_primary_and_included(sample_x_payload) -> None:
    primary, included = normalize_page(sample_x_payload, source_folder="semis")
    assert len(primary) == 2
    assert len(included) == 1
    nvda_post = next(p for p in primary if p.post_id == "1001")
    assert nvda_post.author.username == "analyst_al"
    assert nvda_post.quoted_post_id == "2002"
    assert nvda_post.source_folder == "semis"
    assert included[0].post_id == "2002"


def test_merge_pages_preserves_order(sample_x_payload) -> None:
    primary, included = merge_pages([sample_x_payload, sample_x_payload])
    assert len(primary) == 4
    assert len(included) == 2


def test_extract_cashtags(sample_x_payload) -> None:
    nvda_tweet = sample_x_payload["data"][0]
    assert extract_cashtags(nvda_tweet) == ["NVDA"]


def test_extract_urls_handles_missing_entities(sample_x_payload) -> None:
    nvda_tweet = sample_x_payload["data"][0]
    assert extract_entities_urls(nvda_tweet) == []


def test_media_parsed_from_includes() -> None:
    # A photo (with alt text) and a video share one tweet; both are tracked but
    # only the photo carries a URL and counts as analyzable.
    page = {
        "data": [
            {
                "id": "5",
                "author_id": "u",
                "text": "chart + clip",
                "attachments": {"media_keys": ["k_photo", "k_video", "k_missing"]},
            }
        ],
        "includes": {
            "users": [{"id": "u", "username": "al"}],
            "media": [
                {
                    "media_key": "k_photo",
                    "type": "photo",
                    "url": "https://pbs.twimg.com/media/a.jpg",
                    "alt_text": "revenue chart",
                },
                {"media_key": "k_video", "type": "video", "preview_image_url": "https://x/p.jpg"},
            ],
        },
    }
    primary, _ = normalize_page(page)
    media = primary[0].media
    # k_missing has no entry in includes.media and is dropped.
    assert [m.media_key for m in media] == ["k_photo", "k_video"]
    photo, video = media
    assert photo.is_photo is True
    assert photo.url == "https://pbs.twimg.com/media/a.jpg"
    assert photo.alt_text == "revenue chart"
    assert video.type == "video"
    assert video.is_photo is False  # tracked, not analyzable


def test_media_null_type_does_not_abort_page() -> None:
    # An explicit `"type": null` in includes.media must coerce to "unknown",
    # not raise a ValidationError that aborts the whole fetch page.
    page = {
        "data": [
            {"id": "6", "author_id": "u", "text": "x", "attachments": {"media_keys": ["k1"]}}
        ],
        "includes": {
            "users": [{"id": "u", "username": "al"}],
            "media": [{"media_key": "k1", "type": None, "url": "https://x/a.jpg"}],
        },
    }
    primary, _ = normalize_page(page)  # must not raise
    assert primary[0].media[0].type == "unknown"


def test_no_media_yields_empty_list(sample_x_payload) -> None:
    # Payloads without a media expansion (the default) produce no media items.
    primary, _ = normalize_page(sample_x_payload)
    assert all(p.media == [] for p in primary)


def test_note_tweet_overrides_text() -> None:
    page = {
        "data": [
            {
                "id": "9",
                "author_id": "u",
                "text": "short truncated…",
                "note_tweet": {"text": "the full long-form version"},
            }
        ],
        "includes": {"users": [{"id": "u", "username": "x"}]},
    }
    primary, _ = normalize_page(page)
    assert primary[0].text == "the full long-form version"


def test_article_full_body_to_post_excerpt_to_raw_json() -> None:
    # An X Article: the full body is kept on the in-memory Post, but only the
    # first 400 chars survive into the persisted raw_json.
    full = "The CPO supply chain is exponential. " * 30  # > 400 chars
    post = normalize_page(_article_page(full))[0][0]
    assert post.article_title == "CPO Supply Chain 101"
    assert post.article_text == full  # full body in memory (for the classifier)
    assert post.article_excerpt == full[:400]
    assert len(post.article_excerpt) == 400
    assert post.text == "https://t.co/abc"  # the tweet's own text is just a link
    # raw_json is persisted verbatim, so its article body must already be trimmed.
    assert post.raw_json["article"]["plain_text"] == full[:400]


def test_article_full_body_reaches_prompt_block() -> None:
    # The classifier renders ContextPackage.to_prompt_block; the entire article
    # body must appear there so the first LLM call sees all of it.
    full = "X" * 500
    post = normalize_page(_article_page(full))[0][0]
    block = ContextPackage(post=post).to_prompt_block()
    assert "article:" in block
    assert full in block


def test_no_article_leaves_fields_empty(sample_x_payload) -> None:
    # Ordinary (non-article) tweets get no article fields and an untouched raw_json.
    post = normalize_page(sample_x_payload)[0][0]
    assert post.article_title is None
    assert post.article_excerpt is None
    assert post.article_text == ""
    assert "article" not in post.raw_json


def test_external_links_filters_x_internal_and_surfaces_in_prompt() -> None:
    # Only genuine outside links survive; quote permalinks and X Article links
    # (both x.com / twitter.com) are filtered, and the survivor reaches the prompt.
    page = {
        "data": [
            {
                "id": "lk1",
                "author_id": "u",
                "text": "must read https://t.co/x",
                "entities": {
                    "urls": [
                        {"url": "https://t.co/x", "expanded_url": "https://www.bloomberg.com/news/article"},
                        {"url": "https://t.co/y", "expanded_url": "https://twitter.com/foo/status/123"},
                        {"url": "https://t.co/z", "expanded_url": "http://x.com/i/article/999"},
                    ]
                },
            }
        ],
        "includes": {"users": [{"id": "u", "username": "al"}]},
    }
    post = normalize_page(page)[0][0]
    assert post.external_links() == ["https://www.bloomberg.com/news/article"]

    block = ContextPackage(post=post).to_prompt_block()
    assert "linked external articles / sources" in block
    assert "bloomberg.com/news/article" in block


def test_retweeted_relation_extracted() -> None:
    # A pure RT carries a `retweeted` reference; the normalizer must name it
    # (retweeted_post_id) so the runner can substitute the original post.
    from alpha_xtract.normalizer import normalize_tweet

    tweet = {
        "id": "rt1",
        "author_id": "u_xyz",
        "text": "RT @abc: original text truncated by the API…",
        "referenced_tweets": [{"type": "retweeted", "id": "900"}],
    }
    post = normalize_tweet(tweet, {})
    assert post.retweeted_post_id == "900"
    assert post.referenced_tweet_ids == ["900"]
    assert post.parent_post_id is None
    assert post.quoted_post_id is None
