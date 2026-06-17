"""Standardized per-call token usage + per-run accumulation.

Every provider maps its native usage metadata onto `TokenUsage`:
  - input_tokens:  UNCACHED input tokens (billed at full input price)
  - output_tokens: output, including provider-billed reasoning/thinking
  - cache_read_tokens / cache_write_tokens: prompt-cache traffic
    (cache writes exist only on the Anthropic family; 0 elsewhere)

One `UsageTracker` lives on each client instance (`BaseLLM.usage`). Because a
single client flows through classifier -> reporter -> model builder -> model
reviewer, its totals are the run's totals — retries included. Recording must
never raise into a call path: providers guard their own field extraction, and
a model with no price entry just counts as an unpriced call.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from alpha_xtract.config import ModelPricing
from alpha_xtract.llm.pricing import compute_cost, resolve_pricing

log = logging.getLogger(__name__)


class TokenUsage(BaseModel):
    """One call's token counts in the standardized fields above."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class UsageTotals(BaseModel):
    """Accumulated usage over any number of calls (a run, or one stage)."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Sum over priced calls; None until at least one call carried a cost.
    cost_usd: float | None = None
    # Calls whose model had no price entry — their tokens are counted above
    # but contribute nothing to cost_usd, so cost is a floor when > 0.
    uncosted_calls: int = 0

    def delta(self, prev: UsageTotals) -> UsageTotals:
        """Totals accrued since `prev` (an earlier snapshot of the same tracker)."""
        cost: float | None = None
        if self.cost_usd is not None:
            cost = self.cost_usd - (prev.cost_usd or 0.0)
        return UsageTotals(
            calls=self.calls - prev.calls,
            input_tokens=self.input_tokens - prev.input_tokens,
            output_tokens=self.output_tokens - prev.output_tokens,
            cache_read_tokens=self.cache_read_tokens - prev.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens - prev.cache_write_tokens,
            cost_usd=cost,
            uncosted_calls=self.uncosted_calls - prev.uncosted_calls,
        )

    def format_line(self) -> str:
        """One-line rendering shared by the runner log, CLI, and narrator."""
        if self.cost_usd is None:
            cost = "cost n/a"
        elif 0 < self.cost_usd < 0.095:
            cost = f"~${self.cost_usd:.4f}"  # cents-scale: 2dp would show $0.00
        else:
            cost = f"~${self.cost_usd:,.2f}"
        line = (
            f"{self.calls} call(s) · "
            f"{self.input_tokens:,} in / {self.output_tokens:,} out · "
            f"cache {self.cache_read_tokens:,}r/{self.cache_write_tokens:,}w · {cost}"
        )
        if self.uncosted_calls:
            line += f" ({self.uncosted_calls} call(s) unpriced)"
        return line


class UsageTracker:
    """Accumulates per-call usage (and cost) for one LLM client instance."""

    def __init__(self, pricing_overrides: dict[str, ModelPricing] | None = None):
        # Config price overrides; the llm factory assigns these after
        # construction so the clients themselves stay config-free.
        self.pricing_overrides: dict[str, ModelPricing] = pricing_overrides or {}
        self._totals = UsageTotals()
        self._warned_models: set[str] = set()

    def record(
        self,
        tokens: TokenUsage,
        *,
        model: str,
        provider_cost_usd: float | None = None,
    ) -> None:
        """Add one call. `provider_cost_usd` (claude_code's CLI-reported
        figure) wins over the pricing-table computation when given."""
        t = self._totals
        t.calls += 1
        t.input_tokens += tokens.input_tokens
        t.output_tokens += tokens.output_tokens
        t.cache_read_tokens += tokens.cache_read_tokens
        t.cache_write_tokens += tokens.cache_write_tokens

        cost = provider_cost_usd
        if cost is None:
            pricing = resolve_pricing(model, self.pricing_overrides)
            if pricing is None:
                t.uncosted_calls += 1
                if model not in self._warned_models:
                    self._warned_models.add(model)
                    log.warning(
                        "No pricing for model %r — run cost will be "
                        "underreported (add it under llm.pricing in pipeline_config.yaml)",
                        model,
                    )
            else:
                cost = compute_cost(
                    input_tokens=tokens.input_tokens,
                    output_tokens=tokens.output_tokens,
                    cache_read_tokens=tokens.cache_read_tokens,
                    cache_write_tokens=tokens.cache_write_tokens,
                    pricing=pricing,
                )
        if cost is not None:
            t.cost_usd = (t.cost_usd or 0.0) + cost

    def totals(self) -> UsageTotals:
        """Snapshot of the running totals (a copy — safe to keep for deltas)."""
        return self._totals.model_copy()
