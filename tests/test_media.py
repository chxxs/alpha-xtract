"""Media handling — model markers, photo/video distinction, ephemeral fetch."""

from __future__ import annotations

import base64

from alpha_xtract.models import Author, ContextPackage, ImageData, MediaItem, Post


def _post_with_media(media: list[MediaItem]) -> Post:
    return Post(post_id="1", author=Author(id="u", username="al"), text="hi", media=media)


def test_is_photo_requires_url() -> None:
    assert MediaItem(media_key="m", type="photo", url="http://x/a.jpg").is_photo is True
    # A photo with no resolved URL can't be fetched, so it isn't analyzable.
    assert MediaItem(media_key="m", type="photo", url=None).is_photo is False
    assert MediaItem(media_key="m", type="video").is_photo is False


def test_prompt_block_notes_photos_and_videos() -> None:
    post = _post_with_media(
        [
            MediaItem(media_key="m1", type="photo", url="http://x/a.jpg", alt_text="a chart"),
            MediaItem(media_key="m2", type="video"),
        ]
    )
    block = ContextPackage(post=post).to_prompt_block()
    assert "attached media:" in block
    assert 'image 1 (photo) — alt: "a chart"' in block
    assert "video attached — not analyzed" in block


def test_prompt_block_omits_media_section_when_none() -> None:
    block = ContextPackage(post=_post_with_media([])).to_prompt_block()
    assert "attached media" not in block


# ---------- ephemeral fetch / collect ----------------------------------------


class _FakeResp:
    def __init__(self, content: bytes, content_type: str | None = "image/png") -> None:
        self.content = content
        # content_type=None models a response with no Content-Type header.
        self.headers = {"Content-Type": content_type} if content_type is not None else {}

    def raise_for_status(self) -> None:  # pragma: no cover - trivial
        pass


def test_collect_post_images_only_photos_and_caps(monkeypatch) -> None:
    from alpha_xtract import media as media_mod

    monkeypatch.setattr(media_mod.requests, "get", lambda url, timeout: _FakeResp(b"abc"))
    post = _post_with_media(
        [
            MediaItem(media_key="m1", type="photo", url="https://pbs.twimg.com/media/a.jpg"),
            MediaItem(media_key="m2", type="video"),  # skipped
            MediaItem(media_key="m3", type="photo", url="https://pbs.twimg.com/media/b.jpg"),
        ]
    )
    out = media_mod.collect_post_images(post, max_images=1)
    assert len(out) == 1  # capped before the second photo
    assert isinstance(out[0], ImageData)
    assert out[0].media_type == "image/png"
    assert base64.b64decode(out[0].base64) == b"abc"


def test_collect_context_images_covers_context_posts_in_prompt_order(monkeypatch) -> None:
    """Bookmarked -> parent -> quoted, matching the prompt block. Regression:
    the manual runner used to collect only the bookmarked post's photos."""
    from alpha_xtract import media as media_mod

    # Encode the URL into the payload so order is assertable.
    monkeypatch.setattr(
        media_mod, "fetch_image", lambda url: ImageData(base64=url, media_type="image/jpeg")
    )

    def _post(pid: str, url: str | None) -> Post:
        media = [MediaItem(media_key=f"m-{pid}", type="photo", url=url)] if url else []
        return Post(post_id=pid, author=Author(id="u", username="al"), text="t", media=media)

    ctx = ContextPackage(
        post=_post("1", "https://pbs/bookmarked.jpg"),
        parent_post=_post("2", "https://pbs/parent.jpg"),
        quoted_post=_post("3", "https://pbs/quoted.jpg"),
        thread_posts=[_post("4", "https://pbs/ancestor.jpg")],
    )
    out = media_mod.collect_context_images(ctx, max_images_per_post=4)
    assert [i.base64 for i in out] == [
        "https://pbs/bookmarked.jpg",
        "https://pbs/parent.jpg",
        "https://pbs/ancestor.jpg",
        "https://pbs/quoted.jpg",
    ]

    # Absent / media-less context posts contribute nothing.
    ctx2 = ContextPackage(post=_post("1", None), quoted_post=_post("3", "https://pbs/q.jpg"))
    assert [i.base64 for i in media_mod.collect_context_images(ctx2, 4)] == ["https://pbs/q.jpg"]

    # When thread text is excluded from the prompt (reporting.include_thread_context
    # = false), thread photos must be excluded too — otherwise the attachment
    # sequence misaligns with the prompt's photo manifest and the model
    # misattributes images to the wrong post.
    out = media_mod.collect_context_images(ctx, max_images_per_post=4, include_thread=False)
    assert [i.base64 for i in out] == [
        "https://pbs/bookmarked.jpg",
        "https://pbs/parent.jpg",
        "https://pbs/quoted.jpg",
    ]


def test_fetch_image_swallows_failure(monkeypatch) -> None:
    import requests

    from alpha_xtract import media as media_mod

    def _boom(url, timeout):
        raise requests.RequestException("CDN down")

    monkeypatch.setattr(media_mod.requests, "get", _boom)
    # A dead image URL must never raise — it returns None and the run continues.
    assert media_mod.fetch_image("https://pbs.twimg.com/media/x.jpg") is None


def test_fetch_image_missing_content_type_defaults_jpeg(monkeypatch) -> None:
    from alpha_xtract import media as media_mod

    # No Content-Type header: lenient — assume JPEG rather than drop a likely image.
    monkeypatch.setattr(
        media_mod.requests, "get", lambda url, timeout: _FakeResp(b"xyz", content_type=None)
    )
    img = media_mod.fetch_image("https://pbs.twimg.com/media/x.jpg")
    assert img is not None
    assert img.media_type == "image/jpeg"


def test_fetch_image_drops_non_image_content_type(monkeypatch) -> None:
    from alpha_xtract import media as media_mod

    # A non-image 200 (e.g. an HTML error page) would become a corrupt image
    # block — it must be dropped, not relabeled and sent.
    monkeypatch.setattr(
        media_mod.requests,
        "get",
        lambda url, timeout: _FakeResp(b"<html>nope</html>", content_type="text/html"),
    )
    assert media_mod.fetch_image("https://pbs.twimg.com/media/x.jpg") is None


def test_sized_url_appends_name_param() -> None:
    from alpha_xtract import media as media_mod

    assert media_mod._sized_url("https://pbs.twimg.com/media/a.jpg").endswith("?name=medium")
    # Respects an existing query string.
    assert "&name=medium" in media_mod._sized_url("https://pbs.twimg.com/media/a.jpg?format=jpg")
