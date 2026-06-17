"""Google Gemini provider (google-genai SDK)."""

from __future__ import annotations

import base64
from typing import Any

from alpha_xtract.llm.base import BaseLLM, parse_json_loose
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.models import ImageData


class GeminiClient(BaseLLM):
    def __init__(self, api_key: str, model: str, temperature: float, max_tokens: int):
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _build_config(
        self, system: str, *, json_mode: bool, web_search: bool, response_model: type | None = None
    ) -> Any:
        from google.genai import types

        kwargs: dict[str, Any] = dict(
            system_instruction=system,
            temperature=self.temperature,
            max_output_tokens=self.max_tokens,
        )
        if json_mode:
            kwargs["response_mime_type"] = "application/json"
            # Native structured output: Gemini accepts a pydantic model as the
            # response schema and constrains generation to it.
            if response_model is not None:
                kwargs["response_schema"] = response_model
        if web_search:
            # Google Search grounding tool. Composes with json_mode on 2.5+
            # models but may silently drop JSON formatting on older Geminis.
            kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _contents(user: str, images: list[ImageData] | None) -> Any:
        """Plain string when no images; a [text, *image Parts] list otherwise."""
        if not images:
            return user
        from google.genai import types

        parts: list[Any] = [user]
        for img in images:
            parts.append(
                types.Part.from_bytes(
                    data=base64.b64decode(img.base64), mime_type=img.media_type
                )
            )
        return parts

    def _send(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool,
        web_search: bool,
        response_model: type | None = None,
        images: list[ImageData] | None = None,
    ) -> str:
        resp = self._client.models.generate_content(
            model=self.model,
            contents=self._contents(user, images),
            config=self._build_config(
                system, json_mode=json_mode, web_search=web_search, response_model=response_model
            ),
        )
        tokens = self._usage_from_response(resp)
        if tokens is not None:
            self.usage.record(tokens, model=self.model)
        # `resp.text` is a property that raises on blocked / non-text candidates.
        # Surface as empty string so the JSON path hits the standard "Empty LLM
        # response" ValueError and the classifier/reporter retry loop kicks in.
        try:
            return resp.text or ""
        except (ValueError, AttributeError):
            return ""

    @staticmethod
    def _usage_from_response(resp: Any) -> TokenUsage | None:
        """Standardized usage from `usage_metadata`, None if absent.

        Gemini's `prompt_token_count` INCLUDES cached tokens (subtracted to
        get uncached input) and thinking tokens are billed as output, so they
        fold into `output_tokens`. No billed cache write on Gemini.
        """
        meta = getattr(resp, "usage_metadata", None)
        if meta is None:
            return None
        prompt = getattr(meta, "prompt_token_count", 0) or 0
        cached = getattr(meta, "cached_content_token_count", 0) or 0
        candidates = getattr(meta, "candidates_token_count", 0) or 0
        thoughts = getattr(meta, "thoughts_token_count", 0) or 0
        return TokenUsage(
            input_tokens=max(prompt - cached, 0),
            output_tokens=candidates + thoughts,
            cache_read_tokens=cached,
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
        # Gemini supports native JSON output via `response_mime_type`, and a
        # `response_schema` when a model is given; still run the loose parser so
        # an occasional stray fence or prose prefix doesn't blow up the classifier.
        return parse_json_loose(
            self._send(
                system,
                user,
                json_mode=True,
                web_search=web_search,
                response_model=response_model,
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
        return self._send(system, user, json_mode=False, web_search=web_search, images=images)
