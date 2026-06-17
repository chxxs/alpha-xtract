"""Pluggable LLM providers."""

from __future__ import annotations

from alpha_xtract.config import LLMConfig
from alpha_xtract.llm.base import BaseLLM

__all__ = ["BaseLLM", "get_llm"]


def get_llm(llm_cfg: LLMConfig, api_key: str) -> BaseLLM:
    """Instantiate the configured LLM provider."""
    client = _build_client(llm_cfg, api_key)
    # Cost tracking: config price overrides reach the per-instance tracker
    # here so the clients themselves stay config-free.
    client.usage.pricing_overrides = llm_cfg.pricing
    return client


def _build_client(llm_cfg: LLMConfig, api_key: str) -> BaseLLM:
    if llm_cfg.provider == "openai":
        from alpha_xtract.llm.openai_client import OpenAIClient

        return OpenAIClient(
            api_key=api_key,
            model=llm_cfg.model,
            temperature=llm_cfg.temperature,
            max_tokens=llm_cfg.max_tokens,
        )
    if llm_cfg.provider == "anthropic":
        from alpha_xtract.llm.anthropic_client import AnthropicClient

        return AnthropicClient(
            api_key=api_key,
            model=llm_cfg.model,
            temperature=llm_cfg.temperature,
            max_tokens=llm_cfg.max_tokens,
        )
    if llm_cfg.provider == "gemini":
        from alpha_xtract.llm.gemini_client import GeminiClient

        return GeminiClient(
            api_key=api_key,
            model=llm_cfg.model,
            temperature=llm_cfg.temperature,
            max_tokens=llm_cfg.max_tokens,
        )
    if llm_cfg.provider == "claude_code":
        from alpha_xtract.llm.claude_code_client import ClaudeCodeClient

        # Subscription-authenticated via the local `claude` login — no api_key,
        # and the CLI manages temperature / max_tokens itself.
        return ClaudeCodeClient(model=llm_cfg.model, effort=llm_cfg.effort)
    raise ValueError(f"Unknown LLM provider: {llm_cfg.provider}")
