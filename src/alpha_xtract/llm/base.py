"""LLM provider interface.

Two entry points:
  - complete_json(system, user, response_model=..., images=...) -> dict from JSON
  - generate(system, user, images=...)                          -> markdown string

Providers are responsible for:
  - using native structured outputs when `response_model` is given, else
    best-effort JSON-mode / response_format,
  - cleaning up occasional code-fence wrappers around JSON,
  - surfacing transport errors as exceptions (caller retries with tenacity).
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from typing import Any

from alpha_xtract.llm.usage import UsageTracker
from alpha_xtract.models import ImageData


class BaseLLM(ABC):
    """Abstract LLM client — minimal surface area the pipeline needs.

    `web_search` enables the provider's native web-search / grounding tool
    when supported (OpenAI Responses `web_search`, Anthropic `web_search_*`,
    Gemini `google_search`). Providers that cannot enable it raise at call
    time rather than silently ignoring the flag.

    `images` attaches base64 photos to the user turn as native multimodal
    content blocks (Anthropic image / OpenAI input_image / Gemini Part). When
    omitted or empty the request stays text-only and byte-for-byte unchanged.

    `usage` accumulates every call's token counts + cost on the instance —
    providers record into it from their transport layer, callers read totals.
    """

    @property
    def usage(self) -> UsageTracker:
        """Per-instance usage accumulator, created lazily so subclasses (and
        test stubs) don't need to call ``super().__init__()``."""
        tracker = getattr(self, "_usage_tracker", None)
        if tracker is None:
            tracker = UsageTracker()
            self._usage_tracker = tracker
        return tracker

    @abstractmethod
    def complete_json(
        self,
        system: str,
        user: str,
        *,
        response_model: type | None = None,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> dict[str, Any]:
        """Return a JSON object parsed from the model's response.

        When `response_model` (a pydantic ``BaseModel`` subclass) is provided,
        the provider constrains the response to that schema via its native
        structured-output mode. Otherwise it falls back to best-effort JSON.
        """

    @abstractmethod
    def generate(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> str:
        """Return free-form text / markdown."""


# ---------- parsing helpers shared across providers ---------------------------


_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def parse_json_loose(raw: str) -> dict[str, Any]:
    """Parse JSON from a model response. Strip code fences if present.

    Raises ValueError on unrecoverable content so the caller can retry.
    """
    if not raw or not raw.strip():
        raise ValueError("Empty LLM response")
    text = raw.strip()
    m = _CODE_FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
    # Some models prefix with chatty text; grab the first `{...}` block.
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError(f"No JSON object found in response: {raw[:200]!r}")
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"Malformed JSON in LLM response: {e}") from e
    if not isinstance(parsed, dict):
        raise ValueError("LLM response parsed to non-object; expected JSON object")
    return parsed


def to_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Transform a pydantic JSON schema into the strict form structured-output
    APIs expect: every object gets ``additionalProperties: false`` and lists all
    its properties in ``required``. Recurses into nested objects and array items,
    and drops ``default`` / ``title`` keys that strict validators reject.
    """

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            cleaned = {k: _walk(v) for k, v in node.items() if k not in ("default", "title")}
            if cleaned.get("type") == "object" and "properties" in cleaned:
                cleaned["additionalProperties"] = False
                cleaned["required"] = list(cleaned["properties"].keys())
            return cleaned
        if isinstance(node, list):
            return [_walk(v) for v in node]
        return node

    return _walk(schema)
