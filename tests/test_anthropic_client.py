"""AnthropicClient request-shape tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def client_factory(monkeypatch):
    from alpha_xtract.llm.anthropic_client import AnthropicClient

    def _factory(text: str = "hello"):
        fake_resp = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)]
        )
        mock_create = MagicMock(return_value=fake_resp)
        mock_anthropic_cls = MagicMock(
            return_value=SimpleNamespace(
                messages=SimpleNamespace(create=mock_create)
            )
        )
        monkeypatch.setattr("anthropic.Anthropic", mock_anthropic_cls, raising=False)

        client = AnthropicClient(
            api_key="sk-ant-test",
            model="claude-opus-4-7",
            temperature=0.2,
            max_tokens=500,
        )
        return client, mock_create

    return _factory


def test_generate_basic(client_factory):
    client, create = client_factory(text="hi")
    out = client.generate("sys", "user")
    assert out == "hi"
    kwargs = create.call_args.kwargs
    assert kwargs["system"] == "sys"
    assert kwargs["messages"] == [{"role": "user", "content": "user"}]
    assert kwargs["max_tokens"] == 500
    assert kwargs["temperature"] == pytest.approx(0.2)
    assert "tools" not in kwargs


def test_web_search_adds_tool(client_factory):
    client, create = client_factory(text="result")
    client.generate("sys", "user", web_search=True)
    tools = create.call_args.kwargs["tools"]
    assert len(tools) == 1
    assert tools[0]["type"] == "web_search_20250305"
    assert tools[0]["name"] == "web_search"
    assert tools[0]["max_uses"] == 5


def test_text_block_filter(client_factory, monkeypatch):
    # Web-search responses interleave server_tool_use + result blocks with
    # text blocks; only the text blocks should end up in the returned string.
    from alpha_xtract.llm.anthropic_client import AnthropicClient

    fake_resp = SimpleNamespace(
        content=[
            SimpleNamespace(type="server_tool_use", input={"query": "q"}),
            SimpleNamespace(type="web_search_tool_result", content=[]),
            SimpleNamespace(type="text", text="final synthesized answer"),
        ]
    )
    mock_create = MagicMock(return_value=fake_resp)
    monkeypatch.setattr(
        "anthropic.Anthropic",
        MagicMock(
            return_value=SimpleNamespace(
                messages=SimpleNamespace(create=mock_create)
            )
        ),
        raising=False,
    )
    client = AnthropicClient(api_key="k", model="claude-opus-4-7", temperature=0.0, max_tokens=100)
    assert client.generate("sys", "user", web_search=True) == "final synthesized answer"


def test_complete_json_with_response_model_sets_output_config(client_factory):
    from alpha_xtract.models import Classification

    client, create = client_factory(
        text='{"markets_related": true, "write_report": false, "category": "ignore"}'
    )
    out = client.complete_json("sys", "user", response_model=Classification)

    fmt = create.call_args.kwargs["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    schema = fmt["schema"]
    # Strict form: every object closed and every property required.
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"].keys())
    assert {"markets_related", "write_report", "category", "needs_model"} <= set(schema["required"])
    assert out["category"] == "ignore"


def test_complete_json_without_schema_omits_output_config(client_factory):
    client, create = client_factory(text='{"category": "ignore"}')
    client.complete_json("sys", "user")
    assert "output_config" not in create.call_args.kwargs


def test_images_build_content_blocks(client_factory):
    from alpha_xtract.models import ImageData

    client, create = client_factory(text="ok")
    client.generate("user-text", "user", images=[ImageData(base64="QUJD", media_type="image/png")])
    content = create.call_args.kwargs["messages"][0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "user"}
    assert content[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }


def test_no_images_keeps_string_content(client_factory):
    client, create = client_factory(text="ok")
    client.generate("sys", "user")
    # Text-only path is byte-for-byte the original string-content request.
    assert create.call_args.kwargs["messages"][0]["content"] == "user"
