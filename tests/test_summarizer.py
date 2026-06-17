"""Tests for the summarize topic filter + digest writer."""

from __future__ import annotations

from typing import Any

import pytest

from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import Author, ContextPackage, Post
from alpha_xtract.summarizer import (
    SummaryError,
    Summarizer,
    TopicFilter,
    TopicFilterError,
    _coerce_verdict,
    _degenerate_reason,
    render_document,
)


class _StubLLM(BaseLLM):
    """Records the last prompt; returns canned JSON / text or raises."""

    def __init__(self, *, json_response: dict | None = None, text: str = "BODY",
                 raise_exc: Exception | None = None) -> None:
        self.json_response = json_response if json_response is not None else {"related": True, "reason": "ok"}
        self.text = text
        self.raise_exc = raise_exc
        self.last_user: str | None = None

    def complete_json(self, system, user, *, response_model=None, web_search=False, images=None) -> dict[str, Any]:
        self.last_user = user
        if self.raise_exc:
            raise self.raise_exc
        return dict(self.json_response)

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        self.last_user = user
        if self.raise_exc:
            raise self.raise_exc
        return self.text


def _post(post_id: str, text: str, username: str = "alice") -> Post:
    return Post(
        post_id=post_id,
        author=Author(id=f"u{post_id}", username=username),
        text=text,
        created_at="2026-06-01T00:00:00Z",
    )


def _pkg(post_id: str, text: str) -> ContextPackage:
    return ContextPackage(post=_post(post_id, text))


# ---------- coercion ----------------------------------------------------------


def test_coerce_verdict_variants() -> None:
    assert _coerce_verdict({"related": True, "reason": "x"}) == (True, "x")
    assert _coerce_verdict({"related": False}) == (False, "")
    assert _coerce_verdict({"related": "yes"}) == (True, "")
    assert _coerce_verdict({"related": "false"}) == (False, "")
    assert _coerce_verdict({"related": "NO"}) == (False, "")
    assert _coerce_verdict({"related": 1}) == (True, "")
    with pytest.raises(ValueError):
        _coerce_verdict(["not", "a", "dict"])  # type: ignore[arg-type]


def test_coerce_verdict_rejects_garbled() -> None:
    # A garbled / missing verdict must RAISE, not silently become a non-match —
    # a silent False is persisted and (with remove_dupes) permanently drops a
    # possibly-relevant bookmark from future digests (review M1). Raising routes
    # the post through the retry / TopicFilterError path, which excludes it
    # WITHOUT recording a verdict, so it is reconsidered next run.
    for bad in ({}, {"related": None}, {"related": "maybe"}, {"related": 2}):
        with pytest.raises(ValueError):
            _coerce_verdict(bad)


# ---------- topic filter ------------------------------------------------------


def test_topic_filter_returns_verdict_and_uses_topic(cfg) -> None:
    llm = _StubLLM(json_response={"related": True, "reason": "mentions semis"})
    tf = TopicFilter(llm, cfg)
    related, reason = tf.is_relevant(_post("100", "TSMC 2nm yields look strong"), "AI semis")
    assert (related, reason) == (True, "mentions semis")
    # The prompt carried both the topic and the bookmark's own text.
    assert "AI semis" in llm.last_user
    assert "TSMC 2nm yields" in llm.last_user


def test_topic_filter_coerces_string_bool(cfg) -> None:
    tf = TopicFilter(_StubLLM(json_response={"related": "yes"}), cfg)
    related, reason = tf.is_relevant(_post("101", "hi"), "AI")
    assert related is True and reason == ""


def test_topic_filter_raises_on_persistent_error(cfg) -> None:
    cfg.llm.max_retries = 0  # single attempt, no backoff sleeps
    tf = TopicFilter(_StubLLM(raise_exc=ValueError("boom")), cfg)
    with pytest.raises(TopicFilterError):
        tf.is_relevant(_post("102", "hi"), "AI")


# ---------- summarizer --------------------------------------------------------


def test_summarize_all_includes_every_post(cfg) -> None:
    llm = _StubLLM(text="COMBINED DIGEST")
    body = Summarizer(llm, cfg).summarize_all(
        [_pkg("100", "alpha point"), _pkg("200", "beta point")], topic=""
    )
    assert body == "COMBINED DIGEST"
    # Both bookmarks + the count reach the combined prompt; no topic -> "(none)".
    assert "100" in llm.last_user and "200" in llm.last_user
    assert "alpha point" in llm.last_user and "beta point" in llm.last_user
    assert "(none)" in llm.last_user


def test_summarize_all_empty_raises(cfg) -> None:
    with pytest.raises(SummaryError):
        Summarizer(_StubLLM(), cfg).summarize_all([], topic="")


def test_summarize_each_single_post(cfg) -> None:
    llm = _StubLLM(text="ONE SUMMARY")
    body = Summarizer(llm, cfg).summarize_each(_pkg("300", "gamma thesis"), topic="rates")
    assert body == "ONE SUMMARY"
    assert "gamma thesis" in llm.last_user
    assert "rates" in llm.last_user


def test_summarize_empty_body_raises(cfg) -> None:
    cfg.llm.max_retries = 0
    with pytest.raises(SummaryError):
        Summarizer(_StubLLM(text="   "), cfg).summarize_each(_pkg("1", "x"), topic="")


# ---------- degenerate-output guard (review/incident 2026-06-09) --------------


class _SequenceLLM(BaseLLM):
    """Returns successive canned texts on each generate() call (last one repeats)."""

    def __init__(self, texts: list[str]) -> None:
        self._texts = texts
        self.calls = 0

    def complete_json(self, system, user, *, response_model=None, web_search=False, images=None):
        raise NotImplementedError

    def generate(self, system, user, *, web_search=False, images=None) -> str:
        text = self._texts[min(self.calls, len(self._texts) - 1)]
        self.calls += 1
        return text


def test_degenerate_reason_flags_scaffold_and_corruption() -> None:
    # The exact failure shape: a '=== … ===' delimiter line echoed from the prompt.
    assert _degenerate_reason("blah\n\n=== END ===\n\nmore") is not None
    assert _degenerate_reason("=== BOOKMARKED POST — primary ===") is not None
    # A corrupted decode (Unicode replacement char).
    assert _degenerate_reason("text with � in it") is not None
    # Clean bodies are fine — including a markdown setext H1 underline and an
    # all-equals rule, which must NOT be mistaken for scaffolding.
    assert _degenerate_reason("A normal summary.\n\n- bullet one\n- bullet two") is None
    assert _degenerate_reason("Title\n=====\n\nbody") is None
    assert _degenerate_reason("Revenue == projected by year end") is None


def test_summarize_rejects_scaffolding_echo(cfg) -> None:
    # Reproduces the bad Dune run: a non-empty body that echoes prompt scaffolding
    # instead of summarizing. Must raise, not be written.
    cfg.llm.max_retries = 0
    bad = "_image_descriptions:\n[Image #1: ...]\n\n=== END ===\n\nPlease summarize."
    with pytest.raises(SummaryError):
        Summarizer(_StubLLM(text=bad), cfg).summarize_each(_pkg("1", "x"), topic="")


def test_summarize_rejects_replacement_char(cfg) -> None:
    cfg.llm.max_retries = 0
    with pytest.raises(SummaryError):
        Summarizer(_StubLLM(text="good start � then garbage"), cfg).summarize_each(
            _pkg("1", "x"), topic=""
        )


def test_summarize_retries_past_degenerate_then_succeeds(cfg) -> None:
    # A degenerate first response must re-roll via the existing retry and return
    # the clean body — not surface the garbage.
    cfg.llm.max_retries = 1  # one retry (two attempts)
    llm = _SequenceLLM(["=== END ===", "CLEAN SUMMARY"])
    body = Summarizer(llm, cfg).summarize_each(_pkg("1", "x"), topic="")
    assert body == "CLEAN SUMMARY"
    assert llm.calls == 2


# ---------- document rendering ------------------------------------------------


def test_render_document_full_shell() -> None:
    doc = render_document(
        title="Bookmark digest (AI semis) — 2026-06-09",
        body="Some synthesized digest body.",
        posts=[_post("100", "x", username="alice")],
        topic="AI semis",
        generated_at="2026-06-09T12:00:00Z",
    )
    assert doc.startswith("# Bookmark digest (AI semis) — 2026-06-09")
    assert "> Topic focus: AI semis" in doc
    assert "Some synthesized digest body." in doc
    assert "## Bookmarks covered" in doc
    assert "https://x.com/alice/status/100" in doc
    assert "_Generated by alpha-xtract on 2026-06-09T12:00:00Z._" in doc


def test_render_document_no_topic_and_synthetic_post() -> None:
    doc = render_document(
        title="Digest",
        body="body",
        posts=[Post(post_id="manual-abc", author=Author(id="manual", username="manual"), text="t")],
        topic="",
        generated_at="2026-06-09T12:00:00Z",
    )
    assert "Topic focus" not in doc  # no topic line
    assert "`manual-abc`" in doc  # listed by id
    assert "https://x.com/" not in doc  # synthetic post has no public URL
