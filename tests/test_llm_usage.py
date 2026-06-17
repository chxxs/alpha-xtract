"""Unit tests for token-usage tracking, pricing math, and per-provider
usage extraction. Pure logic — no network, no provider SDK objects (responses
are faked with SimpleNamespace; the claude_code envelope is a plain dict)."""

from types import SimpleNamespace

from alpha_xtract.config import ModelPricing
from alpha_xtract.llm.anthropic_client import AnthropicClient
from alpha_xtract.llm.claude_code_client import ClaudeCodeClient
from alpha_xtract.llm.gemini_client import GeminiClient
from alpha_xtract.llm.openai_client import OpenAIClient
from alpha_xtract.llm.pricing import compute_cost, resolve_pricing
from alpha_xtract.llm.usage import TokenUsage, UsageTotals, UsageTracker

_OPUS = "claude-opus-4-8"


# ---------- pricing resolution -------------------------------------------------


def test_resolve_exact_match():
    p = resolve_pricing(_OPUS)
    assert p is not None
    assert p.input_usd_per_mtok == 5.0
    assert p.output_usd_per_mtok == 25.0


def test_resolve_prefix_match_tolerates_dated_ids():
    p = resolve_pricing("claude-haiku-4-5-20251001")
    assert p is not None
    assert p.input_usd_per_mtok == 1.0


def test_resolve_override_beats_default():
    override = {_OPUS: ModelPricing(input_usd_per_mtok=9.0, output_usd_per_mtok=99.0)}
    p = resolve_pricing(_OPUS, override)
    assert p is not None and p.input_usd_per_mtok == 9.0


def test_resolve_unknown_returns_none():
    assert resolve_pricing("gpt-5-unpriced") is None


def test_resolve_openai_entries():
    p = resolve_pricing("gpt-5.5")
    assert p is not None
    assert (p.input_usd_per_mtok, p.output_usd_per_mtok) == (5.0, 30.0)
    assert p.cache_read_usd_per_mtok == 0.50
    assert p.cache_write_usd_per_mtok == 0.0  # OpenAI never bills cache writes
    # Pro tier has no cached input at all.
    pro = resolve_pricing("gpt-5.5-pro")
    assert pro is not None and pro.cache_read_usd_per_mtok == 0.0
    # Longest-prefix keeps a dated mini id on the mini entry, not the base.
    mini = resolve_pricing("gpt-5.4-mini-2026-03-01")
    assert mini is not None and mini.input_usd_per_mtok == 0.75


def test_compute_cost_math():
    p = resolve_pricing(_OPUS)
    cost = compute_cost(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        pricing=p,
    )
    assert cost == 5.0 + 25.0 + 0.50 + 6.25


# ---------- tracker -------------------------------------------------------------


def test_tracker_accumulates_and_prices():
    tracker = UsageTracker()
    tracker.record(
        TokenUsage(input_tokens=1000, output_tokens=500, cache_read_tokens=200),
        model=_OPUS,
    )
    tracker.record(TokenUsage(input_tokens=100, output_tokens=50), model=_OPUS)
    t = tracker.totals()
    assert t.calls == 2
    assert t.input_tokens == 1100
    assert t.output_tokens == 550
    assert t.cache_read_tokens == 200
    assert t.uncosted_calls == 0
    expected = (1100 * 5.0 + 550 * 25.0 + 200 * 0.50) / 1_000_000
    assert abs(t.cost_usd - expected) < 1e-12


def test_tracker_unpriced_model_counts_tokens_but_not_cost():
    tracker = UsageTracker()
    tracker.record(TokenUsage(input_tokens=10, output_tokens=5), model="mystery-model")
    t = tracker.totals()
    assert t.calls == 1
    assert t.input_tokens == 10
    assert t.cost_usd is None
    assert t.uncosted_calls == 1


def test_tracker_provider_cost_wins_over_table():
    tracker = UsageTracker()
    tracker.record(
        TokenUsage(input_tokens=1_000_000), model=_OPUS, provider_cost_usd=0.42
    )
    assert tracker.totals().cost_usd == 0.42


def test_tracker_pricing_overrides_apply():
    tracker = UsageTracker(
        {"my-model": ModelPricing(input_usd_per_mtok=2.0, output_usd_per_mtok=4.0)}
    )
    tracker.record(
        TokenUsage(input_tokens=500_000, output_tokens=250_000), model="my-model"
    )
    assert tracker.totals().cost_usd == 1.0 + 1.0


def test_totals_delta():
    tracker = UsageTracker()
    tracker.record(TokenUsage(input_tokens=100, output_tokens=10), model=_OPUS)
    before = tracker.totals()
    tracker.record(TokenUsage(input_tokens=30, output_tokens=3), model=_OPUS)
    d = tracker.totals().delta(before)
    assert d.calls == 1
    assert d.input_tokens == 30
    assert d.output_tokens == 3
    assert d.cost_usd is not None and d.cost_usd > 0


def test_format_line_renders_cost_states():
    assert "cost n/a" in UsageTotals(calls=1).format_line()
    line = UsageTotals(calls=2, input_tokens=1500, cost_usd=0.0042).format_line()
    assert "~$0.0042" in line and "1,500 in" in line
    line = UsageTotals(calls=3, cost_usd=1.25, uncosted_calls=1).format_line()
    assert "~$1.25" in line and "1 call(s) unpriced" in line


# ---------- per-provider extraction ---------------------------------------------


def test_anthropic_usage_mapping():
    resp = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=120,
            output_tokens=45,
            cache_read_input_tokens=900,
            cache_creation_input_tokens=300,
        )
    )
    t = AnthropicClient._usage_from_response(resp)
    assert t == TokenUsage(
        input_tokens=120,
        output_tokens=45,
        cache_read_tokens=900,
        cache_write_tokens=300,
    )


def test_anthropic_usage_missing_returns_none():
    assert AnthropicClient._usage_from_response(SimpleNamespace(usage=None)) is None


def test_openai_usage_subtracts_cached_from_input():
    resp = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=200,
            input_tokens_details=SimpleNamespace(cached_tokens=600),
        )
    )
    t = OpenAIClient._usage_from_response(resp)
    assert t == TokenUsage(input_tokens=400, output_tokens=200, cache_read_tokens=600)


def test_gemini_usage_folds_thoughts_and_subtracts_cache():
    resp = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=1000,
            cached_content_token_count=250,
            candidates_token_count=80,
            thoughts_token_count=40,
        )
    )
    t = GeminiClient._usage_from_response(resp)
    assert t == TokenUsage(input_tokens=750, output_tokens=120, cache_read_tokens=250)


def test_claude_code_usage_from_result_envelope():
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "ok",
        "total_cost_usd": 0.1234,
        "usage": {
            "input_tokens": 11,
            "output_tokens": 22,
            "cache_read_input_tokens": 33,
            "cache_creation_input_tokens": 44,
        },
    }
    extracted = ClaudeCodeClient._usage_from_result(result)
    assert extracted is not None
    tokens, cost = extracted
    assert tokens == TokenUsage(
        input_tokens=11, output_tokens=22, cache_read_tokens=33, cache_write_tokens=44
    )
    assert cost == 0.1234


def test_claude_code_usage_absent_or_costless():
    assert ClaudeCodeClient._usage_from_result({"type": "result"}) is None
    tokens, cost = ClaudeCodeClient._usage_from_result(
        {"usage": {"input_tokens": 5, "output_tokens": 1}}
    )
    assert tokens.input_tokens == 5
    assert cost is None
