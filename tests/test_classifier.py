"""Classifier tests with a stub LLM."""

from __future__ import annotations

from typing import Any

import pytest

from alpha_xtract.classifier import ClassificationError, Classifier
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import ContextPackage


class _StubLLM(BaseLLM):
    def __init__(self, json_responses: list[dict[str, Any]]):
        self.json_responses = list(json_responses)
        self.generated: list[str] = []

    def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
        if not self.json_responses:
            raise RuntimeError("no more canned responses")
        return self.json_responses.pop(0)

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        return "## Why This Was Flagged\n\nStub body."


def _context(sample_post) -> ContextPackage:
    return ContextPackage(post=sample_post)


def test_classifier_happy_path(cfg, sample_post) -> None:
    llm = _StubLLM([
        {
            "markets_related": True,
            "write_report": True,
            "category": "company_specific",
            "secondary_topics": ["AI capex"],
            "tickers": ["$NVDA", "amd"],
            "industries": [],
            "macro_topics": [],
            "event_type": None,
            "tweet_summary": "NVDA capex read.",
            "report_title": "NVIDIA Capex Signal",
            "report_slug": "",
            "index_summary": "Bullish NVDA.",
        }
    ])
    c = Classifier(llm, cfg)
    result = c.classify(_context(sample_post))
    assert result.category == "company_specific"
    assert result.tickers == ["NVDA", "AMD"]          # uppercased + $ stripped
    assert result.report_slug == "nvidia-capex-signal"  # filled from title


def test_classifier_coerces_non_markets_to_ignore(cfg, sample_post) -> None:
    llm = _StubLLM([
        {
            "markets_related": False,
            "write_report": True,                 # model contradiction — we fix it
            "category": "company_specific",
            "tickers": [],
            "tweet_summary": "Personal meme.",
            "report_title": "x",
            "report_slug": "x",
            "index_summary": "x",
        }
    ])
    c = Classifier(llm, cfg).classify(_context(sample_post))
    assert c.category == "ignore"
    assert c.write_report is False


def test_classifier_retries_on_bad_json(cfg, sample_post) -> None:
    class Flaky(BaseLLM):
        calls = 0

        def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise ValueError("malformed JSON")
            return {
                "markets_related": True,
                "write_report": False,
                "category": "ignore",
                "tickers": [],
                "tweet_summary": "x",
                "report_title": "x",
                "report_slug": "x",
                "index_summary": "x",
            }

        def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
            return ""

    c = Classifier(Flaky(), cfg).classify(_context(sample_post))
    assert c.category == "ignore"
    assert Flaky.calls == 2


def test_classifier_bails_after_max_retries(cfg, sample_post) -> None:
    cfg.llm.max_retries = 1

    class Always(BaseLLM):
        def complete_json(self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None) -> dict[str, Any]:
            raise ValueError("never parses")

        def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
            return ""

    with pytest.raises(ClassificationError):
        Classifier(Always(), cfg).classify(_context(sample_post))


def test_needs_model_false_when_write_report_false(cfg, sample_post) -> None:
    llm = _StubLLM([
        {
            "markets_related": True,
            "write_report": False,        # no report ⇒ no model
            "category": "global_macro",
            "tickers": [],
            "tweet_summary": "Meh thematic.",
            "report_title": "",
            "report_slug": "",
            "index_summary": "",
            "needs_model": True,         # classifier contradiction — we fix it
        }
    ])
    c = Classifier(llm, cfg).classify(_context(sample_post))
    assert c.write_report is False
    assert c.needs_model is False


def test_needs_model_preserved_on_happy_path(cfg, sample_post) -> None:
    llm = _StubLLM([
        {
            "markets_related": True,
            "write_report": True,
            "category": "company_specific",
            "tickers": ["NVDA"],
            "tweet_summary": "Quant thesis.",
            "report_title": "NVIDIA",
            "report_slug": "nvidia",
            "index_summary": "n",
            "needs_model": True,
        }
    ])
    c = Classifier(llm, cfg).classify(_context(sample_post))
    assert c.needs_model is True


def test_needs_model_string_coerced() -> None:
    from alpha_xtract.classifier import _coerce_classification

    raw = {
        "markets_related": True,
        "write_report": True,
        "category": "company_specific",
        "tickers": ["NVDA"],
        "tweet_summary": "x",
        "report_title": "t",
        "report_slug": "t",
        "index_summary": "i",
        "needs_model": "true",
    }
    c = _coerce_classification(
        raw,
        allowed=["company_specific", "industry_focused", "global_macro", "event_driven", "ignore"],
    )
    assert c.needs_model is True


def test_needs_model_defaults_false_when_absent() -> None:
    from alpha_xtract.classifier import _coerce_classification

    raw = {
        "markets_related": True,
        "write_report": True,
        "category": "company_specific",
        "tickers": ["NVDA"],
        "tweet_summary": "x",
        "report_title": "t",
        "report_slug": "t",
        "index_summary": "i",
        # needs_model intentionally omitted
    }
    c = _coerce_classification(
        raw,
        allowed=["company_specific", "industry_focused", "global_macro", "event_driven", "ignore"],
    )
    assert c.needs_model is False


def test_coerces_string_list() -> None:
    from alpha_xtract.classifier import _coerce_classification

    raw = {
        "markets_related": "true",
        "write_report": "false",
        "category": "industry_focused",
        "tickers": "NVDA, AMD",
        "industries": "Semiconductors",
        "macro_topics": None,
        "event_type": None,
        "tweet_summary": "x",
        "report_title": "t",
        "report_slug": "t",
        "index_summary": "i",
    }
    c = _coerce_classification(
        raw,
        allowed=["company_specific", "industry_focused", "global_macro", "event_driven", "ignore"],
    )
    assert c.tickers == ["NVDA", "AMD"]
    assert c.industries == ["Semiconductors"]
    assert c.markets_related is True
    assert c.write_report is False
