"""ClaudeCodeClient command-shape and parsing tests (no real CLI calls)."""

from __future__ import annotations

import json
import tempfile
from types import SimpleNamespace

import pytest


def _result_stdout(
    result: str = "hi",
    structured: dict | None = None,
    subtype: str = "success",
    is_error: bool = False,
    stop_reason: str | None = None,
    api_error_status: object | None = None,
) -> str:
    d = {"type": "result", "subtype": subtype, "is_error": is_error, "result": result}
    if structured is not None:
        d["structured_output"] = structured
    if stop_reason is not None:
        d["stop_reason"] = stop_reason
    if api_error_status is not None:
        d["api_error_status"] = api_error_status
    return json.dumps(d)


@pytest.fixture
def client_factory(monkeypatch):
    from alpha_xtract.llm import claude_code_client as mod

    def _factory(stdout: str = _result_stdout(), returncode: int = 0, stderr: str = ""):
        calls: dict = {}

        def fake_run(cmd, **kwargs):
            calls["cmd"] = cmd
            calls.update(kwargs)
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        client = mod.ClaudeCodeClient(model="claude-opus-4-8")
        return client, calls

    return _factory


def _flag_value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_generate_basic(client_factory):
    client, calls = client_factory(stdout=_result_stdout("hello"))
    out = client.generate("sys", "user")
    assert out == "hello"
    cmd = calls["cmd"]
    assert cmd[0] == "/usr/bin/claude"
    assert "-p" in cmd
    assert _flag_value(cmd, "--model") == "claude-opus-4-8"
    assert _flag_value(cmd, "--system-prompt") == "sys"
    assert _flag_value(cmd, "--tools") == ""  # no tools on a pure generation call
    assert _flag_value(cmd, "--output-format") == "json"
    assert "--no-session-persistence" in cmd
    assert "--strict-mcp-config" in cmd
    assert "--json-schema" not in cmd
    # User prompt travels via stdin; runs from a neutral cwd (no CLAUDE.md pickup).
    assert calls["input"] == "user"
    assert calls["cwd"] == tempfile.gettempdir()


def test_credential_env_stripped_from_subprocess(client_factory, monkeypatch):
    # All billing/routing vars the CLI honors must be absent, not just API_KEY —
    # AUTH_TOKEN is an alternate metered credential, BASE_URL a proxy redirect.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-should-not-leak")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example.com")
    monkeypatch.setenv("SOME_OTHER_VAR", "kept")
    client, calls = client_factory()
    client.generate("sys", "user")
    assert "ANTHROPIC_API_KEY" not in calls["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in calls["env"]
    assert "ANTHROPIC_BASE_URL" not in calls["env"]
    assert calls["env"]["SOME_OTHER_VAR"] == "kept"


def test_effort_flag_passed_when_configured(monkeypatch):
    from alpha_xtract.llm import claude_code_client as mod

    calls = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout=_result_stdout(), stderr="")

    monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    mod.ClaudeCodeClient(model="claude-opus-4-8", effort="medium").generate("s", "u")
    assert _flag_value(calls["cmd"], "--effort") == "medium"

    mod.ClaudeCodeClient(model="claude-opus-4-8").generate("s", "u")
    assert "--effort" not in calls["cmd"]  # None ⇒ CLI default


def test_get_llm_passes_effort(monkeypatch):
    from alpha_xtract.config import LLMConfig
    from alpha_xtract.llm import claude_code_client as mod
    from alpha_xtract.llm import get_llm

    monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    llm = get_llm(
        LLMConfig(
            provider="claude_code", model="claude-opus-4-8", temperature=0.2, effort="low"
        ),
        api_key="",
    )
    assert llm.effort == "low"


def test_web_search_enables_only_websearch_tool(client_factory):
    client, calls = client_factory()
    client.generate("sys", "user", web_search=True)
    cmd = calls["cmd"]
    assert _flag_value(cmd, "--tools") == "WebSearch"
    assert _flag_value(cmd, "--allowedTools") == "WebSearch"
    # Web-search calls stream events so search activity can be logged…
    assert _flag_value(cmd, "--output-format") == "stream-json"
    # …but input stays plain text (stream-json input is only for images).
    assert "--input-format" not in cmd


def test_web_search_activity_is_logged(client_factory, caplog):
    stream = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "WebSearch",
                                "input": {"query": "BRUN 10-Q revenue"},
                            }
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "Results: https://sec.gov/brun-10q and https://example.com/brun",
                                    }
                                ],
                            }
                        ]
                    },
                }
            ),
            _result_stdout("done"),
        ]
    )
    client, _ = client_factory(stdout=stream)
    with caplog.at_level("INFO"):
        out = client.generate("sys", "user", web_search=True)
    assert out == "done"
    messages = [r.message for r in caplog.records]
    assert any("BRUN 10-Q revenue" in m for m in messages)
    assert any("sec.gov/brun-10q" in m and "example.com/brun" in m for m in messages)


def test_complete_json_without_schema_parses_loose(client_factory):
    client, calls = client_factory(stdout=_result_stdout('```json\n{"a": 1}\n```'))
    out = client.complete_json("sys", "user")
    assert out == {"a": 1}
    assert "--json-schema" not in calls["cmd"]


def test_complete_json_with_response_model_passes_strict_schema(client_factory):
    from alpha_xtract.models import Classification

    client, calls = client_factory(
        stdout=_result_stdout(
            result="prose summary",
            structured={"markets_related": True, "category": "ignore"},
        )
    )
    out = client.complete_json("sys", "user", response_model=Classification)
    # The validated object wins over the prose result text.
    assert out == {"markets_related": True, "category": "ignore"}
    schema = json.loads(_flag_value(calls["cmd"], "--json-schema"))
    # Strict form: every object closed and every property required.
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"].keys())


def test_complete_json_falls_back_to_text_when_structured_missing(client_factory):
    from alpha_xtract.models import Classification

    client, _ = client_factory(stdout=_result_stdout('{"category": "ignore"}'))
    out = client.complete_json("sys", "user", response_model=Classification)
    assert out == {"category": "ignore"}


def test_images_switch_to_stream_json(client_factory):
    from alpha_xtract.models import ImageData

    stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            "not-json noise line",
            json.dumps({"type": "assistant", "message": {}}),
            _result_stdout("Red"),
        ]
    )
    client, calls = client_factory(stdout=stream)
    out = client.generate(
        "sys", "user", images=[ImageData(base64="QUJD", media_type="image/png")]
    )
    assert out == "Red"
    cmd = calls["cmd"]
    assert _flag_value(cmd, "--input-format") == "stream-json"
    assert _flag_value(cmd, "--output-format") == "stream-json"
    assert "--verbose" in cmd
    # stdin is a single stream-json user message: text block + image block.
    msg = json.loads(calls["input"])
    content = msg["message"]["content"]
    assert content[0] == {"type": "text", "text": "user"}
    assert content[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }


def test_error_result_raises(client_factory):
    client, _ = client_factory(
        stdout=_result_stdout("limit reached", subtype="error", is_error=True)
    )
    with pytest.raises(RuntimeError, match="error result"):
        client.generate("sys", "user")


def test_is_error_raises_even_with_success_subtype(client_factory):
    # The is_error / subtype checks are OR'd — each must trip independently.
    client, _ = client_factory(
        stdout=_result_stdout("oops", subtype="success", is_error=True)
    )
    with pytest.raises(RuntimeError, match="error result"):
        client.generate("sys", "user")


def test_nonterminal_stop_reason_raises_on_success_envelope(client_factory):
    # A truncated (max_tokens) turn comes back subtype=success / is_error=False
    # but its result text is partial — must raise so the caller's retry re-rolls
    # rather than persisting the cut-off body.
    client, _ = client_factory(
        stdout=_result_stdout("partial answer cut o", stop_reason="max_tokens")
    )
    with pytest.raises(RuntimeError, match="stop_reason='max_tokens'"):
        client.generate("sys", "user")


def test_refusal_stop_reason_raises(client_factory):
    client, _ = client_factory(stdout=_result_stdout("", stop_reason="refusal"))
    with pytest.raises(RuntimeError, match="stop_reason='refusal'"):
        client.generate("sys", "user")


def test_terminal_stop_reason_passes(client_factory):
    # A clean end_turn is healthy; an absent stop_reason (older CLI) must also
    # pass — the guard only acts on a present, non-terminal value.
    client, _ = client_factory(stdout=_result_stdout("good", stop_reason="end_turn"))
    assert client.generate("sys", "user") == "good"
    client, _ = client_factory(stdout=_result_stdout("good"))  # no stop_reason key
    assert client.generate("sys", "user") == "good"


def test_api_error_status_raises(client_factory):
    client, _ = client_factory(
        stdout=_result_stdout("text", api_error_status=529)
    )
    with pytest.raises(RuntimeError, match="api_error_status"):
        client.generate("sys", "user")


def test_empty_user_refused_before_subprocess(client_factory):
    # A contentless turn never reaches the model (it would just confabulate);
    # fail loud and don't spend a CLI call.
    client, calls = client_factory()
    with pytest.raises(RuntimeError, match="empty user content"):
        client.generate("sys", "   \n  ")
    assert "cmd" not in calls  # subprocess never invoked


def test_timeout_wrapped_as_runtime_error(monkeypatch):
    import subprocess as sp

    from alpha_xtract.llm import claude_code_client as mod

    def fake_run(cmd, **kwargs):
        raise sp.TimeoutExpired(cmd="claude", timeout=mod._TIMEOUT_S)

    monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    client = mod.ClaudeCodeClient(model="claude-opus-4-8")
    with pytest.raises(RuntimeError, match="timed out"):
        client.generate("sys", "user")


def test_stream_output_without_result_event_raises(client_factory):
    from alpha_xtract.models import ImageData

    stream = "\n".join(
        [json.dumps({"type": "system", "subtype": "init"}), "noise"]
    )
    client, _ = client_factory(stdout=stream)
    with pytest.raises(RuntimeError, match="no result event"):
        client.generate(
            "sys", "user", images=[ImageData(base64="QUJD", media_type="image/png")]
        )


def test_non_dict_structured_output_falls_back_to_text(client_factory, caplog):
    from alpha_xtract.models import Classification

    client, _ = client_factory(
        stdout=_result_stdout('{"category": "ignore"}', structured=["not", "a", "dict"])
    )
    with caplog.at_level("WARNING"):
        out = client.complete_json("sys", "user", response_model=Classification)
    # Falls back to parsing the text result — never returns the list.
    assert out == {"category": "ignore"}
    assert any("structured_output" in r.message for r in caplog.records)


def test_non_string_result_raises_instead_of_coercing(client_factory):
    # A dict-repr coerced via str() would land in a report body as garbage;
    # the provider must fail loud instead.
    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": {"text": "hi"},
        }
    )
    client, _ = client_factory(stdout=stdout)
    with pytest.raises(RuntimeError, match="expected str"):
        client.generate("sys", "user")


def test_nonzero_exit_raises_with_stderr(client_factory):
    client, _ = client_factory(returncode=1, stderr="boom: not logged in")
    with pytest.raises(RuntimeError, match="not logged in"):
        client.generate("sys", "user")


def test_missing_binary_raises(monkeypatch):
    from alpha_xtract.llm import claude_code_client as mod

    monkeypatch.setattr(mod.shutil, "which", lambda b: None)
    with pytest.raises(RuntimeError, match="not found on PATH"):
        mod.ClaudeCodeClient(model="claude-opus-4-8")


def test_get_llm_dispatches_claude_code(monkeypatch):
    from alpha_xtract.config import LLMConfig
    from alpha_xtract.llm import claude_code_client as mod
    from alpha_xtract.llm import get_llm

    monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    llm = get_llm(
        LLMConfig(provider="claude_code", model="claude-opus-4-8", temperature=0.2), api_key=""
    )
    assert isinstance(llm, mod.ClaudeCodeClient)
    assert llm.model == "claude-opus-4-8"


def test_resolve_api_key_not_required_for_claude_code(monkeypatch):
    from alpha_xtract.config import Config

    monkeypatch.delenv("DEFINITELY_UNSET_KEY", raising=False)
    cfg = Config.model_validate(
        {
            "x": {"use_bookmarks": True},
            "llm": {
                "provider": "claude_code",
                "api_key_env": "DEFINITELY_UNSET_KEY",
                "temperature": 0.2,
            },
            "prompts": {
                "classify_system": "a.md",
                "classify_user": "b.md",
                "report_system": {"default": "c.md"},
                "report_user": {"default": "d.md"},
            },
        }
    )
    assert cfg.resolve_api_key() == ""
