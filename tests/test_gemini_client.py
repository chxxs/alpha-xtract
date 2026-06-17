"""GeminiClient tests.

Confirms request wiring (system instruction, JSON mime type, temperature,
max_output_tokens) without hitting the network.
"""

from __future__ import annotations

import base64
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _install_fake_genai(monkeypatch, mock_create: MagicMock) -> MagicMock:
    """Register a fake `google.genai` package so the lazy import succeeds."""

    captured_configs: list[SimpleNamespace] = []

    class _GenerateContentConfig(SimpleNamespace):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured_configs.append(self)

    types_mod = ModuleType("google.genai.types")
    types_mod.GenerateContentConfig = _GenerateContentConfig

    class _GoogleSearch(SimpleNamespace):
        pass

    class _Tool(SimpleNamespace):
        pass

    types_mod.GoogleSearch = _GoogleSearch
    types_mod.Tool = _Tool

    class _Part:
        @staticmethod
        def from_bytes(data, mime_type):
            return SimpleNamespace(data=data, mime_type=mime_type)

    types_mod.Part = _Part

    fake_client = SimpleNamespace(
        models=SimpleNamespace(generate_content=mock_create)
    )
    mock_client_cls = MagicMock(return_value=fake_client)

    genai_mod = ModuleType("google.genai")
    genai_mod.Client = mock_client_cls
    genai_mod.types = types_mod

    google_mod = ModuleType("google")
    google_mod.genai = genai_mod

    monkeypatch.setitem(sys.modules, "google", google_mod)
    monkeypatch.setitem(sys.modules, "google.genai", genai_mod)
    monkeypatch.setitem(sys.modules, "google.genai.types", types_mod)

    mock_client_cls.captured_configs = captured_configs
    return mock_client_cls


@pytest.fixture
def client_factory(monkeypatch):
    from alpha_xtract.llm.gemini_client import GeminiClient

    def _factory(response_text: str = '{"ok": true}'):
        mock_create = MagicMock(return_value=SimpleNamespace(text=response_text))
        mock_client_cls = _install_fake_genai(monkeypatch, mock_create)
        client = GeminiClient(
            api_key="g-test",
            model="gemini-2.5-flash",
            temperature=0.2,
            max_tokens=500,
        )
        return client, mock_create, mock_client_cls

    return _factory


def test_generate_omits_mime_type_and_sends_params(client_factory):
    client, create, _ = client_factory(response_text="hello")
    out = client.generate("sys", "user")
    assert out == "hello"
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "gemini-2.5-flash"
    assert kwargs["contents"] == "user"
    cfg = kwargs["config"]
    assert cfg.system_instruction == "sys"
    assert cfg.temperature == pytest.approx(0.2)
    assert cfg.max_output_tokens == 500
    # Non-JSON path: don't pin Gemini to a specific text mime type.
    assert not hasattr(cfg, "response_mime_type")


def test_complete_json_sets_json_mime_type(client_factory):
    client, create, _ = client_factory(response_text='{"ok": true}')
    parsed = client.complete_json("sys", "user")
    assert parsed == {"ok": True}
    cfg = create.call_args.kwargs["config"]
    assert cfg.response_mime_type == "application/json"


def test_complete_json_tolerates_code_fence(client_factory):
    fenced = "```json\n{\"category\": \"ignore\"}\n```"
    client, _, _ = client_factory(response_text=fenced)
    assert client.complete_json("sys", "user") == {"category": "ignore"}


def test_complete_json_with_response_model_sets_response_schema(client_factory):
    from alpha_xtract.models import Classification

    client, create, _ = client_factory(
        response_text='{"markets_related": false, "write_report": false, "category": "ignore"}'
    )
    out = client.complete_json("sys", "user", response_model=Classification)
    cfg = create.call_args.kwargs["config"]
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_schema is Classification
    assert out["category"] == "ignore"


def test_client_initialized_with_api_key(client_factory):
    _, _, mock_client_cls = client_factory()
    mock_client_cls.assert_called_once_with(api_key="g-test")


def test_empty_response_raises(client_factory):
    client, _, _ = client_factory(response_text="")
    with pytest.raises(ValueError):
        client.complete_json("sys", "user")


def test_blocked_response_surfaces_as_empty(monkeypatch):
    """When Gemini blocks output, `resp.text` raises; we surface it as empty
    so the JSON path returns the standard ValueError for the retry loop."""

    class _RaisingText:
        @property
        def text(self) -> str:
            raise ValueError("response was blocked by safety filter")

    mock_create = MagicMock(return_value=_RaisingText())
    _install_fake_genai(monkeypatch, mock_create)
    from alpha_xtract.llm.gemini_client import GeminiClient

    client = GeminiClient(api_key="g", model="gemini-2.5-flash", temperature=0.0, max_tokens=100)
    assert client.generate("sys", "user") == ""
    with pytest.raises(ValueError):
        client.complete_json("sys", "user")


def test_web_search_adds_google_search_tool(client_factory):
    client, create, _ = client_factory(response_text="hi")
    client.generate("sys", "user", web_search=True)
    cfg = create.call_args.kwargs["config"]
    # `tools` is a list containing a single Tool wrapper around GoogleSearch.
    assert hasattr(cfg, "tools")
    assert len(cfg.tools) == 1
    assert hasattr(cfg.tools[0], "google_search")


def test_web_search_off_by_default(client_factory):
    client, create, _ = client_factory(response_text="hi")
    client.generate("sys", "user")
    cfg = create.call_args.kwargs["config"]
    assert not hasattr(cfg, "tools")


def test_images_appended_as_parts(client_factory):
    from alpha_xtract.models import ImageData

    client, create, _ = client_factory(response_text="ok")
    client.generate("sys", "user", images=[ImageData(base64="QUJD", media_type="image/png")])
    contents = create.call_args.kwargs["contents"]
    assert isinstance(contents, list)
    assert contents[0] == "user"  # text first
    assert contents[1].mime_type == "image/png"
    assert contents[1].data == base64.b64decode("QUJD")  # decoded to raw bytes


def test_no_images_keeps_string_contents(client_factory):
    client, create, _ = client_factory(response_text="ok")
    client.generate("sys", "user")
    assert create.call_args.kwargs["contents"] == "user"


def test_factory_dispatches_to_gemini(monkeypatch):
    """get_llm(provider='gemini') should instantiate GeminiClient."""
    mock_create = MagicMock(return_value=SimpleNamespace(text="ok"))
    _install_fake_genai(monkeypatch, mock_create)

    from alpha_xtract.config import LLMConfig
    from alpha_xtract.llm import get_llm
    from alpha_xtract.llm.gemini_client import GeminiClient

    cfg = LLMConfig(
        provider="gemini",
        model="gemini-2.5-flash",
        api_key_env="GEMINI_API_KEY",
        temperature=0.2,
        max_tokens=500,
    )
    client = get_llm(cfg, api_key="g-test")
    assert isinstance(client, GeminiClient)
    assert client.model == "gemini-2.5-flash"
