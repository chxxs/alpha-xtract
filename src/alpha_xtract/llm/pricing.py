"""Built-in model price table + cost math for usage tracking.

Prices are USD per **million** tokens, split into input / output / cache-read /
cache-write (`ModelPricing` in config.py). `llm.pricing` in pipeline_config.yaml
overrides or extends this table; a model found in neither yields no cost —
tokens are still tracked and the tracker counts the call as unpriced.
"""

from __future__ import annotations

from alpha_xtract.config import ModelPricing

# Rates as of 2026-06, verified against the official provider pricing pages.
# Anthropic: cache read = 0.1x input, cache write (5-min TTL) = 1.25x input.
# OpenAI: cached input = 0.1x input, no billed cache write (cache_write 0);
# only the currently-listed official lineup is included — delisted legacy
# models (gpt-4o, o3, plain gpt-5, ...) must go through `llm.pricing` in
# pipeline_config.yaml. Gemini models are deliberately absent — add them via
# `llm.pricing` too, rather than baking in numbers that would silently go
# stale.
DEFAULT_PRICING: dict[str, ModelPricing] = {
    "claude-opus-4-8": ModelPricing(
        input_usd_per_mtok=5.0,
        output_usd_per_mtok=25.0,
        cache_read_usd_per_mtok=0.50,
        cache_write_usd_per_mtok=6.25,
    ),
    "claude-opus-4-7": ModelPricing(
        input_usd_per_mtok=5.0,
        output_usd_per_mtok=25.0,
        cache_read_usd_per_mtok=0.50,
        cache_write_usd_per_mtok=6.25,
    ),
    "claude-opus-4-6": ModelPricing(
        input_usd_per_mtok=5.0,
        output_usd_per_mtok=25.0,
        cache_read_usd_per_mtok=0.50,
        cache_write_usd_per_mtok=6.25,
    ),
    "claude-sonnet-4-6": ModelPricing(
        input_usd_per_mtok=3.0,
        output_usd_per_mtok=15.0,
        cache_read_usd_per_mtok=0.30,
        cache_write_usd_per_mtok=3.75,
    ),
    "claude-haiku-4-5": ModelPricing(
        input_usd_per_mtok=1.0,
        output_usd_per_mtok=5.0,
        cache_read_usd_per_mtok=0.10,
        cache_write_usd_per_mtok=1.25,
    ),
    "gpt-5.5": ModelPricing(
        input_usd_per_mtok=5.0,
        output_usd_per_mtok=30.0,
        cache_read_usd_per_mtok=0.50,
    ),
    # Pro tiers offer no cached input at all, so cache_read stays 0.
    "gpt-5.5-pro": ModelPricing(
        input_usd_per_mtok=30.0,
        output_usd_per_mtok=180.0,
    ),
    "gpt-5.4": ModelPricing(
        input_usd_per_mtok=2.5,
        output_usd_per_mtok=15.0,
        cache_read_usd_per_mtok=0.25,
    ),
    "gpt-5.4-mini": ModelPricing(
        input_usd_per_mtok=0.75,
        output_usd_per_mtok=4.5,
        cache_read_usd_per_mtok=0.075,
    ),
    "gpt-5.4-nano": ModelPricing(
        input_usd_per_mtok=0.20,
        output_usd_per_mtok=1.25,
        cache_read_usd_per_mtok=0.02,
    ),
    "gpt-5.4-pro": ModelPricing(
        input_usd_per_mtok=30.0,
        output_usd_per_mtok=180.0,
    ),
    "gpt-5.3-codex": ModelPricing(
        input_usd_per_mtok=1.75,
        output_usd_per_mtok=14.0,
        cache_read_usd_per_mtok=0.175,
    ),
}


def resolve_pricing(
    model: str, overrides: dict[str, ModelPricing] | None = None
) -> ModelPricing | None:
    """Price entry for `model`, or None if unpriced.

    Overrides beat built-ins; an exact match beats prefix matches; among
    prefix matches the longest key wins (tolerates dated ids like
    "claude-haiku-4-5-20251001").
    """
    tables = (overrides or {}, DEFAULT_PRICING)
    for table in tables:
        if model in table:
            return table[model]
    best: tuple[int, ModelPricing] | None = None
    for table in tables:
        for key, pricing in table.items():
            if model.startswith(key) and (best is None or len(key) > best[0]):
                best = (len(key), pricing)
    return best[1] if best else None


def compute_cost(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    pricing: ModelPricing,
) -> float:
    """Dollar cost of one call's token counts under `pricing`."""
    return (
        input_tokens * pricing.input_usd_per_mtok
        + output_tokens * pricing.output_usd_per_mtok
        + cache_read_tokens * pricing.cache_read_usd_per_mtok
        + cache_write_tokens * pricing.cache_write_usd_per_mtok
    ) / 1_000_000
