"""Reporter tests — renders markdown, writes to disk, returns metadata."""

from __future__ import annotations

from typing import Any

import pytest

from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import Author, Classification, ContextPackage, Post
from alpha_xtract.reporter import Reporter, ReportError, _backtick_fence_for


class _StubLLM(BaseLLM):
    def __init__(self, body: str):
        self.body = body
        self.system = ""
        self.user = ""

    def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
        return {}

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        self.system = system
        self.user = user
        return self.body


def test_reporter_writes_expected_folder_structure(cfg, sample_post) -> None:
    llm = _StubLLM("## Why This Was Flagged\n\nTest body.")
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        tweet_summary="s",
        report_title="NVIDIA AI Capex Demand",
        report_slug="nvidia-ai-capex-demand",
        index_summary="i",
    )
    ctx = ContextPackage(post=sample_post)

    meta = Reporter(llm, cfg).generate_report(ctx, cls)

    out = cfg.root / meta.file_path
    assert out.exists()
    assert out.name == "report.md"
    # Expected layout: reports/companies/nvda/<date>__<slug>__<postid>/report.md
    assert "companies" in out.parts
    assert "nvda" in out.parts
    body = out.read_text(encoding="utf-8")
    assert body.startswith("---\n")  # front matter
    assert "# NVIDIA AI Capex Demand" in body
    assert "Test body." in body
    assert "## Appendix: Raw Source Context" in body  # thread_context block


@pytest.mark.parametrize(
    "category",
    ["company_specific", "industry_focused", "global_macro", "event_driven"],
)
def test_reporter_layers_default_and_category_system_prompts(cfg, category) -> None:
    reporter = Reporter(_StubLLM("## Why This Was Flagged\n\nTest body."), cfg)
    default_path = cfg.abs_path(cfg.prompts.report_system.default)
    category_path = cfg.abs_path(cfg.prompts.report_system.for_category(category))
    default_system = default_path.read_text(encoding="utf-8").strip()
    category_system = category_path.read_text(encoding="utf-8").strip()

    assert reporter._system_prompts[category] == f"{default_system}\n\n{category_system}"


def test_reporter_uses_default_system_prompt_once_when_category_prompt_unset(cfg) -> None:
    cfg.prompts.report_system.global_macro = None
    reporter = Reporter(_StubLLM("## Why This Was Flagged\n\nTest body."), cfg)
    default_system = cfg.abs_path(
        cfg.prompts.report_system.default
    ).read_text(encoding="utf-8").strip()

    assert reporter._system_prompts["global_macro"] == default_system


def test_company_user_prompt_excludes_model_section_controls(cfg, sample_post) -> None:
    cfg.reporting.include_model_section = True
    cfg.reporting.custom_model_instructions = "Add a DCF sensitivity table."
    llm = _StubLLM("## Why This Was Flagged\n\nTest body.")
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        industries=["Semiconductors"],
        tweet_summary="s",
        report_title="NVIDIA AI Capex Demand",
        report_slug="nvidia-ai-capex-demand",
        index_summary="i",
    )

    Reporter(llm, cfg).generate_report(ContextPackage(post=sample_post), cls)

    assert "custom research instructions" in llm.user
    assert "include a model/framework section" not in llm.user
    assert "custom model instructions" not in llm.user
    assert "Add a DCF sensitivity table." not in llm.user


class _FakeProviderError(Exception):
    """Stand-in for a provider SDK transport error — inherits Exception, not RuntimeError."""


class _RaisingLLM(BaseLLM):
    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
        return {}

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        self.calls += 1
        raise self.exc


def test_reporter_wraps_provider_exception_as_report_error(cfg, sample_post) -> None:
    """Regression (bug_004): reporter must wrap non-RuntimeError provider errors.

    Previously `except (RuntimeError, RetryError)` didn't catch arbitrary
    Exception subclasses raised by provider SDKs, so the error propagated out
    of `generate_report` and killed the entire run instead of being logged as
    a single-post failure.
    """
    # Minimize retries so the test is fast.
    cfg.llm.max_retries = 0
    llm = _RaisingLLM(_FakeProviderError("429 from provider"))
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        tweet_summary="s",
        report_title="t",
        report_slug="t",
        index_summary="i",
    )
    with pytest.raises(ReportError):
        Reporter(llm, cfg).generate_report(ContextPackage(post=sample_post), cls)
    assert llm.calls == 1


def test_backtick_fence_for_empty_and_simple_text() -> None:
    assert _backtick_fence_for("") == "```"
    assert _backtick_fence_for("no fences here") == "```"


def test_backtick_fence_for_escapes_embedded_triple_backticks() -> None:
    """Regression (bug_012): a 3-backtick run inside content must force a 4-backtick fence."""
    assert _backtick_fence_for("before ``` after") == "````"
    assert _backtick_fence_for("````four````") == "`````"


def test_reporter_fences_post_text_containing_triple_backticks(cfg, sample_post) -> None:
    """End-to-end: a post body with ``` must still render inside an appendix fence."""
    post = Post(
        post_id="1999999999999999999",
        author=Author(id="42", username="coder"),
        created_at="2026-04-17T08:00:00Z",
        text="Check this out:\n```python\nprint('hi')\n```",
        raw_json={},
    )
    llm = _StubLLM("## Why This Was Flagged\n\nLooks legit.")
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        tweet_summary="s",
        report_title="t",
        report_slug="t",
        index_summary="i",
    )
    meta = Reporter(llm, cfg).generate_report(ContextPackage(post=post), cls)
    body = (cfg.root / meta.file_path).read_text(encoding="utf-8")

    # The inner ``` from the tweet text must appear verbatim inside the appendix.
    assert "```python" in body
    # And the surrounding fence must be at least 4 backticks so CommonMark
    # doesn't close the block early.
    assert "````" in body
    # Quick sanity: the appendix is balanced — equal count of the opening and
    # closing 4+-backtick fences.
    fence_4 = body.count("\n````\n")
    assert fence_4 >= 2, f"expected balanced 4-backtick fences, got {fence_4}"


def test_reporter_appendix_embeds_full_article_body_not_excerpt(cfg) -> None:
    """D25: when the bookmarked post is an X Article, the report's raw-context
    appendix embeds the FULL article body (`article_text`) — the deliberate
    'the report is the archive' exception to excerpt-to-disk. A reloaded post
    that carries only the 400-char `article_excerpt` degrades to that excerpt.
    """
    intro = "A" * 400  # stands in for the 400-char persisted excerpt
    full_body = intro + " UNIQUE_FULL_BODY_SENTINEL — content beyond the excerpt."
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="global_macro",
        macro_topics=["Global Macro"],
        tweet_summary="s",
        report_title="Dalio Macro Essay",
        report_slug="dalio-macro-essay",
        index_summary="i",
    )
    llm = _StubLLM("## Why This Was Flagged\n\nBody.")

    # Fresh in-memory Article post: full body present (as after a live fetch).
    article = Post(
        post_id="2000000000000000001",
        author=Author(id="7", username="raydalio"),
        created_at="2026-06-16T08:00:00Z",
        text="https://t.co/abc",  # the tweet's own text is just the t.co link
        article_title="Why Macro Matters",
        article_excerpt=intro,
        article_text=full_body,
        raw_json={},
    )
    meta = Reporter(llm, cfg).generate_report(ContextPackage(post=article), cls)
    appendix = (cfg.root / meta.file_path).read_text(encoding="utf-8").split(
        "## Appendix: Raw Source Context", 1
    )[1]
    # The full body — including content past the excerpt — is archived in the report.
    assert "UNIQUE_FULL_BODY_SENTINEL" in appendix

    # A reloaded post (storage drops `article_text`) degrades to the excerpt only.
    reloaded = article.model_copy(
        update={"article_text": "", "post_id": "2000000000000000002"}
    )
    appendix2 = (
        cfg.root
        / Reporter(llm, cfg).generate_report(ContextPackage(post=reloaded), cls).file_path
    ).read_text(encoding="utf-8").split("## Appendix: Raw Source Context", 1)[1]
    assert "UNIQUE_FULL_BODY_SENTINEL" not in appendix2  # full body is gone
    assert intro[:50] in appendix2  # but the excerpt still renders


def test_reporter_respects_disable_frontmatter(cfg, sample_post) -> None:
    cfg.reporting.include_front_matter = False
    llm = _StubLLM("## Why This Was Flagged\n\nBody.")
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="global_macro",
        macro_topics=["US Rates"],
        tweet_summary="s",
        report_title="Rates Read",
        report_slug="rates-read",
        index_summary="i",
    )
    meta = Reporter(llm, cfg).generate_report(ContextPackage(post=sample_post), cls)
    body = (cfg.root / meta.file_path).read_text(encoding="utf-8")
    assert not body.startswith("---\n")
    assert body.startswith("# Rates Read")
