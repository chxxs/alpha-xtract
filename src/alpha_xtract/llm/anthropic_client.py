"""Anthropic provider (Claude Messages API)."""

from __future__ import annotations

from typing import Any

from alpha_xtract.llm.base import BaseLLM, parse_json_loose, to_strict_schema
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.models import ImageData

# Anthropic server-side web-search tool. Max uses caps how many queries the
# model can invoke per call — keeps runtime and cost bounded even when the
# model is inclined to browse aggressively.
_WEB_SEARCH_TOOL = {
    "type": "web_search_20250305",
    "name": "web_search",
    "max_uses": 5,
}


class AnthropicClient(BaseLLM):
    def __init__(self, api_key: str, model: str, temperature: float, max_tokens: int):
        from anthropic import Anthropic

        self._client = Anthropic(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    @staticmethod
    def _user_content(user: str, images: list[ImageData] | None) -> Any:
        """Plain string when no images; a text + image block list otherwise."""
        if not images:
            return user
        content: list[dict[str, Any]] = [{"type": "text", "text": user}]
        for img in images:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.media_type,
                        "data": img.base64,
                    },
                }
            )
        return content

    def _send(
        self,
        system: str,
        user: str,
        *,
        web_search: bool,
        output_config: dict[str, Any] | None = None,
        images: list[ImageData] | None = None,
    ) -> str:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            system=system,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            messages=[{"role": "user", "content": self._user_content(user, images)}],
        )
        if web_search:
            kwargs["tools"] = [_WEB_SEARCH_TOOL]
        if output_config is not None:
            kwargs["output_config"] = output_config
        resp = self._client.messages.create(**kwargs)
        tokens = self._usage_from_response(resp)
        if tokens is not None:
            self.usage.record(tokens, model=self.model)
        # Only concatenate text blocks — server_tool_use / web_search_tool_result
        # blocks are emitted alongside the synthesized answer and would bloat
        # or break downstream parsing if included.
        parts = [b.text for b in resp.content if getattr(b, "type", "") == "text"]
        return "".join(parts)

    @staticmethod
    def _usage_from_response(resp: Any) -> TokenUsage | None:
        """Standardized usage from a Messages API response, None if absent.

        Anthropic's `input_tokens` already excludes cache traffic, so the
        fields map 1:1; every read is guarded so usage capture can never
        fail a call.
        """
        u = getattr(resp, "usage", None)
        if u is None:
            return None
        return TokenUsage(
            input_tokens=getattr(u, "input_tokens", 0) or 0,
            output_tokens=getattr(u, "output_tokens", 0) or 0,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
        )

    def complete_json(
        self,
        system: str,
        user: str,
        *,
        response_model: type | None = None,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> dict[str, Any]:
        # With a schema, use Anthropic Structured Outputs (`output_config.format`,
        # GA — no beta header) to constrain the response to the model's JSON
        # schema. Without one, rely on a "respond with JSON only" system prompt.
        # The loose parser is the safety net for the schema-less path.
        output_config = None
        if response_model is not None:
            output_config = {
                "format": {
                    "type": "json_schema",
                    "schema": to_strict_schema(response_model.model_json_schema()),
                }
            }
        return parse_json_loose(
            self._send(
                system,
                user,
                web_search=web_search,
                output_config=output_config,
                images=images,
            )
        )

    def generate(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> str:
        return self._send(system, user, web_search=web_search, images=images)
