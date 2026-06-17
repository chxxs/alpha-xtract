"""OAuth token helpers — token rotation preservation + persistence mode."""

from __future__ import annotations

import json
import os
import stat
import threading
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from alpha_xtract.x_oauth import (
    OAuthTokens,
    _CallbackHandler,
    _tokens_from_response,
    load_tokens,
    refresh_tokens,
    save_tokens,
)


def test_tokens_from_response_prefers_new_refresh_token() -> None:
    tokens = _tokens_from_response(
        {"access_token": "a2", "refresh_token": "r_new", "expires_in": 7200},
        previous_refresh_token="r_old",
    )
    assert tokens.access_token == "a2"
    assert tokens.refresh_token == "r_new"


def test_tokens_from_response_falls_back_to_previous_refresh_token() -> None:
    """Regression (bug_011): providers that omit refresh_token on refresh must not lose it."""
    tokens = _tokens_from_response(
        {"access_token": "a2", "expires_in": 7200},
        previous_refresh_token="r_old",
    )
    assert tokens.access_token == "a2"
    assert tokens.refresh_token == "r_old"


def test_refresh_tokens_preserves_previous_refresh_token_across_http() -> None:
    """Integration: the public refresh_tokens() entry point passes the old
    refresh_token through to _tokens_from_response for the fallback case."""
    fake_response = Mock()
    fake_response.raise_for_status = Mock()
    fake_response.json.return_value = {"access_token": "a2", "expires_in": 7200}
    with patch("alpha_xtract.x_oauth.requests.post", return_value=fake_response):
        tokens = refresh_tokens(refresh_token="r_old", client_id="cid")
    assert tokens.access_token == "a2"
    assert tokens.refresh_token == "r_old"


def test_save_tokens_overwrites_with_0600_mode(tmp_path: Path) -> None:
    """save_tokens must fchmod on overwrite — O_CREAT-only mode wouldn't retighten.

    Write once with a loose mode, then save_tokens(): the resulting file must
    be 0600 regardless of the pre-existing mode.
    """
    path = tmp_path / "tok.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o644)
    save_tokens(path, OAuthTokens(access_token="a", refresh_token="r"))
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
    loaded = load_tokens(path)
    assert loaded is not None
    assert loaded.access_token == "a"
    assert loaded.refresh_token == "r"


def test_load_tokens_missing_returns_none(tmp_path: Path) -> None:
    assert load_tokens(tmp_path / "nonexistent.json") is None


def _serve_one_callback(expected_state: str) -> tuple[HTTPServer, int]:
    """Spin up the callback server on a random port; return (server, port)."""
    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.received_code = None  # type: ignore[attr-defined]
    server.received_state = None  # type: ignore[attr-defined]
    server.expected_state = expected_state  # type: ignore[attr-defined]
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    return server, port


def test_callback_handler_rejects_state_mismatch_with_400() -> None:
    """Regression (bug_006): callback must render an error page and drop the code."""
    server, port = _serve_one_callback(expected_state="expected_xyz")
    try:
        resp = requests.get(
            f"http://127.0.0.1:{port}/callback",
            params={"code": "should_be_dropped", "state": "wrong_state"},
            timeout=5,
        )
    finally:
        server.server_close()
    assert resp.status_code == 400
    assert b"state mismatch" in resp.content
    assert server.received_code is None, "code must not be stored on state mismatch"


def test_callback_handler_accepts_matching_state() -> None:
    server, port = _serve_one_callback(expected_state="good_state")
    try:
        resp = requests.get(
            f"http://127.0.0.1:{port}/callback",
            params={"code": "ok_code", "state": "good_state"},
            timeout=5,
        )
    finally:
        server.server_close()
    assert resp.status_code == 200
    assert b"auth complete" in resp.content
    assert server.received_code == "ok_code"


def test_oauth_tokens_roundtrip_json(tmp_path: Path) -> None:
    path = tmp_path / "tok.json"
    src = OAuthTokens(
        access_token="a", refresh_token="r", expires_at=1234567890, scope="tweet.read"
    )
    save_tokens(path, src)
    with path.open() as f:
        payload = json.load(f)
    assert payload["access_token"] == "a"
    assert payload["refresh_token"] == "r"
