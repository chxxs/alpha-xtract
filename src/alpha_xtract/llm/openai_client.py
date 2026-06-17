"""OpenAI provider (Responses API)."""

from __future__ import annotations

from typing import Any

from alpha_xtract.llm.base import BaseLLM, parse_json_loose
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.models import ImageData

# Reasoning-family models reject any `temperature` other than 1. Matched by
# prefix on the lowercased model id. The Responses API unified `max_tokens`
# and `max_completion_tokens` under `max_output_tokens`, so only the
# temperature split remains.
_REASONING_PREFIXES = ("gpt-5", "o1", "o3", "o4")

# Responses API web-search tool shape. Provider handles the tool loop
# internally; we only need to declare the tool.
_WEB_SEARCH_TOOL = {"type": "web_search"}


class OpenAIClient(BaseLLM):
    def __init__(self, api_key: str, model: str, temperature: float, max_tokens: int):
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _common_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"max_output_tokens": self.max_tokens}
        if not self.model.lower().startswith(_REASONING_PREFIXES):
            kwargs["temperature"] = self.temperature
        return kwargs

    @staticmethod
    def _extract_text(resp: Any) -> str:
        # `output_text` is the SDK convenience accessor that concatenates any
        # text blocks; walk the output list if it's absent for robustness
        # against minor SDK version drift.
        text = getattr(resp, "output_text", None)
        if text:
            return text
        parts: list[str] = []
        for item in getattr(resp, "output", None) or []:
            for block in getattr(item, "content", None) or []:
                if getattr(block, "type", "") == "output_text":
                    parts.append(getattr(block, "text", "") or "")
        return "".join(parts)

    @staticmethod
    def _user_content(user: str, images: list[ImageData] | None) -> Any:
        """Plain string when no images; a text + input_image list otherwise."""
        if not images:
            return user
        content: list[dict[str, Any]] = [{"type": "input_text", "text": user}]
        for img in images:
            content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{img.media_type};base64,{img.base64}",
                    # `detail` is marked required on the Responses image param;
                    # "auto" matches the server-side default.
                    "detail": "auto",
                }
            )
        return content

    def _input_messages(
        self, system: str, user: str, images: list[ImageData] | None = None
    ) -> list[dict[str, Any]]:
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": self._user_content(user, images)},
        ]

    def _maybe_tools(self, web_search: bool) -> dict[str, Any]:
        return {"tools": [_WEB_SEARCH_TOOL]} if web_search else {}

    @staticmethod
    def _usage_from_response(resp: Any) -> TokenUsage | None:
        """Standardized usage from a Responses API response, None if absent.

        OpenAI's `input_tokens` INCLUDES cached tokens; subtract the cached
        count so `input_tokens` means uncached-only like the other providers.
        OpenAI has no billed cache write, so that field stays 0.
        """
        u = getattr(resp, "usage", None)
        if u is None:
            return None
        details = getattr(u, "input_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) or 0
        total_in = getattr(u, "input_tokens", 0) or 0
        return TokenUsage(
            input_tokens=max(total_in - cached, 0),
            output_tokens=getattr(u, "output_tokens", 0) or 0,
            cache_read_tokens=cached,
        )

    def _record_usage(self, resp: Any) -> None:
        tokens = self._usage_from_response(resp)
        if tokens is not None:
            self.usage.record(tokens, model=self.model)

    def complete_json(
        self,
        system: str,
        user: str,
        *,
        response_model: type | None = None,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> dict[str, Any]:
        # With a schema, use Structured Outputs via `responses.parse`: the SDK
        # generates the strict JSON schema from the pydantic model and validates
        # the response. Without one, fall back to JSON mode (`json_object`).
        if response_model is not None:
            resp = self._client.responses.parse(
                model=self.model,
                input=self._input_messages(system, user, images),
                text_format=response_model,
                **self._maybe_tools(web_search),
                **self._common_kwargs(),
            )
            self._record_usage(resp)
            parsed = getattr(resp, "output_parsed", None)
            if parsed is not None:
                return parsed.model_dump()
            return parse_json_loose(self._extract_text(resp))
        resp = self._client.responses.create(
            model=self.model,
            input=self._input_messages(system, user, images),
            text={"format": {"type": "json_object"}},
            **self._maybe_tools(web_search),
            **self._common_kwargs(),
        )
        self._record_usage(resp)
        return parse_json_loose(self._extract_text(resp))

    def generate(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> str:
        resp = self._client.responses.create(
            model=self.model,
            input=self._input_messages(system, user, images),
            **self._maybe_tools(web_search),
            **self._common_kwargs(),
        )
        self._record_usage(resp)
        return self._extract_text(resp)
