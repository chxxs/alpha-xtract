"""LLM classifier — step 6 of the pipeline.

Given a ContextPackage, produce a Classification. Retries on parse failure
because small models occasionally emit mildly malformed JSON on the first shot.
"""

from __future__ import annotations

import logging

from tenacity import RetryError

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import Classification, ContextPackage
from alpha_xtract.utils.files import read_text, slugify
from alpha_xtract.utils.retries import max_attempts_from, with_retries

log = logging.getLogger(__name__)


class ClassificationError(RuntimeError):
    """Raised after all retries fail."""


class Classifier:
    def __init__(self, llm: BaseLLM, cfg: Config):
        self.llm = llm
        self.cfg = cfg
        self._system_prompt = read_text(cfg.abs_path(cfg.prompts.classify_system))
        self._user_template = read_text(cfg.abs_path(cfg.prompts.classify_user))

    def classify(self, ctx: ContextPackage) -> Classification:
        """Run classification with bounded retries and schema validation."""
        max_attempts = max_attempts_from(self.cfg.llm.max_retries)
        try:
            return with_retries(
                lambda: self._classify_once(ctx),
                max_attempts=max_attempts,
                # Retry schema / parse failures AND provider RuntimeErrors. The
                # claude_code provider raises RuntimeError for transient CLI
                # failures (timeout, rate-window bump), so excluding it would
                # drop a post on the first hiccup. The cost — a permanent error
                # (auth, model-not-found) burns max_retries attempts before
                # surfacing — matches what reporter/reviewer already accept.
                exc_types=(ValueError, RuntimeError),
            )
        except (ValueError, RuntimeError, RetryError) as e:
            raise ClassificationError(
                f"Classification failed after {max_attempts} attempts: {e}"
            ) from e

    # ---------- internals --------------------------------------------------

    def _classify_once(self, ctx: ContextPackage) -> Classification:
        user_prompt = self._render_user_prompt(ctx)
        raw = self.llm.complete_json(
            self._system_prompt,
            user_prompt,
            response_model=Classification,
            images=ctx.images or None,
        )
        classification = _coerce_classification(
            raw, allowed=self.cfg.classification.allowed_categories
        )
        if not classification.report_slug and classification.report_title:
            classification.report_slug = slugify(classification.report_title)
        return classification

    def _render_user_prompt(self, ctx: ContextPackage) -> str:
        context_block = ctx.to_prompt_block(
            include_thread=self.cfg.reporting.include_thread_context
        )
        return self._user_template.format(
            context_block=context_block,
            user_guidance=self.cfg.classification.user_guidance or "(none)",
            allowed_categories=", ".join(self.cfg.classification.allowed_categories),
            source_folder=ctx.post.source_folder or "n/a",
            author_username=ctx.post.author.username or ctx.post.author.id,
        )


# ---------- coercion ----------------------------------------------------------


def _coerce_classification(raw: dict, allowed: list[str]) -> Classification:
    """Clean up common model output quirks before pydantic validation."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a JSON object from classifier")

    # Force a default category if the model forgot.
    category = raw.get("category") or "ignore"
    if category not in allowed:
        category = "ignore"
    raw["category"] = category

    # Coerce list fields — sometimes models emit a string "NVDA, AMD".
    for key in ("secondary_topics", "tickers", "industries", "macro_topics"):
        value = raw.get(key, [])
        if isinstance(value, str):
            raw[key] = [v.strip() for v in value.split(",") if v.strip()]
        elif value is None:
            raw[key] = []

    # Normalize tickers to uppercase.
    raw["tickers"] = [str(t).upper().lstrip("$") for t in raw.get("tickers", [])]

    # Booleans — some providers emit "true"/"false" strings.
    for key in ("markets_related", "write_report", "needs_model"):
        v = raw.get(key)
        if isinstance(v, str):
            raw[key] = v.strip().lower() == "true"

    # If not markets_related, force a clean skip outcome.
    if not raw.get("markets_related", False):
        raw["category"] = "ignore"
        raw["write_report"] = False
        raw["needs_model"] = False

    # A post that won't generate a report can never need a model either.
    if not raw.get("write_report", False):
        raw["needs_model"] = False

    return Classification.model_validate(raw)
