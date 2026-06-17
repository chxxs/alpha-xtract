"""OpenAIClient parameter-routing tests (Responses API).

The gpt-5 / o1 / o3 / o4 families reject `temperature != 1`. The Responses API
already unified `max_tokens` / `max_completion_tokens` under
`max_output_tokens`, so the remaining split is just the temperature omission.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from alpha_xtract.llm.openai_client import OpenAIClient


def _fake_response(content: str) -> SimpleNamespace:
    # `output_text` is the SDK convenience attribute the client reads first.
    return SimpleNamespace(output_text=content, output=[])


@pytest.fixture
def client_factory(monkeypatch):
    """Return a factory that builds an OpenAIClient with a mock OpenAI SDK."""

    def _factory(model: str):
        mock_create = MagicMock(return_value=_fake_response('{"ok": true}'))
        mock_openai_cls = MagicMock(
            return_value=SimpleNamespace(responses=SimpleNamespace(create=mock_create))
        )
        # The client lazy-imports `from openai import OpenAI` inside __init__.
        monkeypatch.setattr("openai.OpenAI", mock_openai_cls, raising=False)

        c = OpenAIClient(api_key="sk-test", model=model, temperature=0.2, max_tokens=500)
        return c, mock_create

    return _factory


@pytest.mark.parametrize("model", ["gpt-5", "gpt-5-mini", "o1", "o3-mini", "o4-mini"])
def test_reasoning_family_omits_temperature(client_factory, model):
    c, create = client_factory(model)
    c.generate("sys", "user")
    kwargs = create.call_args.kwargs
    assert kwargs["max_output_tokens"] == 500
    assert "temperature" not in kwargs  # server defaults to 1 for these models


@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini", "gpt-4-turbo"])
def test_legacy_family_passes_temperature(client_factory, model):
    c, create = client_factory(model)
    c.generate("sys", "user")
    kwargs = create.call_args.kwargs
    assert kwargs["max_output_tokens"] == 500
    assert kwargs["temperature"] == pytest.approx(0.2)


def test_complete_json_sets_text_format(client_factory):
    c, create = client_factory("gpt-5")
    c.complete_json("sys", "user")
    kwargs = create.call_args.kwargs
    assert kwargs["text"] == {"format": {"type": "json_object"}}
    assert kwargs["max_output_tokens"] == 500


def test_input_messages_shape(client_factory):
    c, create = client_factory("gpt-5")
    c.generate("my-system", "my-user")
    kwargs = create.call_args.kwargs
    assert kwargs["input"] == [
        {"role": "system", "content": "my-system"},
        {"role": "user", "content": "my-user"},
    ]


def test_case_insensitive_model_match(client_factory):
    c, create = client_factory("GPT-5")
    c.generate("sys", "user")
    kwargs = create.call_args.kwargs
    assert "temperature" not in kwargs


def test_web_search_adds_tool(client_factory):
    c, create = client_factory("gpt-5")
    c.generate("sys", "user", web_search=True)
    kwargs = create.call_args.kwargs
    assert kwargs["tools"] == [{"type": "web_search"}]


def test_web_search_off_by_default(client_factory):
    c, create = client_factory("gpt-5")
    c.generate("sys", "user")
    kwargs = create.call_args.kwargs
    assert "tools" not in kwargs


def test_web_search_composes_with_json(client_factory):
    c, create = client_factory("gpt-5")
    c.complete_json("sys", "user", web_search=True)
    kwargs = create.call_args.kwargs
    assert kwargs["tools"] == [{"type": "web_search"}]
    assert kwargs["text"] == {"format": {"type": "json_object"}}


def test_images_build_input_image_blocks(client_factory):
    from alpha_xtract.models import ImageData

    c, create = client_factory("gpt-4o")
    c.generate("sys", "user", images=[ImageData(base64="QUJD", media_type="image/png")])
    user_msg = create.call_args.kwargs["input"][1]
    assert user_msg["role"] == "user"
    content = user_msg["content"]
    assert content[0] == {"type": "input_text", "text": "user"}
    assert content[1] == {
        "type": "input_image",
        "image_url": "data:image/png;base64,QUJD",
        "detail": "auto",
    }


def test_no_images_keeps_string_content(client_factory):
    c, create = client_factory("gpt-4o")
    c.generate("sys", "user")
    assert create.call_args.kwargs["input"][1] == {"role": "user", "content": "user"}


def test_extract_text_falls_back_to_output_blocks(monkeypatch):
    # Simulate an SDK response where `output_text` is absent but
    # structured `output` blocks contain the text.
    resp = SimpleNamespace(
        output_text=None,
        output=[
            SimpleNamespace(
                content=[SimpleNamespace(type="output_text", text="hello ")],
            ),
            SimpleNamespace(
                content=[SimpleNamespace(type="output_text", text="world")],
            ),
        ],
    )
    assert OpenAIClient._extract_text(resp) == "hello world"


def test_complete_json_with_response_model_uses_parse(monkeypatch):
    # With a response_model, the client uses Structured Outputs via
    # `responses.parse` (text_format=model) instead of raw json_object mode.
    from alpha_xtract.models import Classification

    parsed = Classification(markets_related=True, write_report=False, category="ignore")
    fake = SimpleNamespace(output_parsed=parsed, output_text="", output=[])
    mock_parse = MagicMock(return_value=fake)
    mock_openai_cls = MagicMock(
        return_value=SimpleNamespace(
            responses=SimpleNamespace(create=MagicMock(), parse=mock_parse)
        )
    )
    monkeypatch.setattr("openai.OpenAI", mock_openai_cls, raising=False)

    c = OpenAIClient(api_key="sk-test", model="gpt-4o", temperature=0.2, max_tokens=500)
    out = c.complete_json("sys", "user", response_model=Classification)

    kwargs = mock_parse.call_args.kwargs
    assert kwargs["text_format"] is Classification
    assert kwargs["max_output_tokens"] == 500
    assert "text" not in kwargs  # parse path doesn't send the raw json_object format
    assert out["category"] == "ignore"
    assert out["markets_related"] is True
