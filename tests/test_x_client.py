"""XClient transport tests — retry budget + 429 log ordering."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from alpha_xtract.x_client import XAPIError, XClient
from alpha_xtract.x_oauth import OAuthTokens, save_tokens


def _make_client(tmp_path: Path) -> XClient:
    # Seed the token cache so XClient.__init__ doesn't bail.
    save_tokens(
        tmp_path / "tok.json",
        OAuthTokens(
            access_token="a", refresh_token="r", expires_at=9_999_999_999
        ),
    )
    return XClient(client_id="cid", token_cache_path=tmp_path / "tok.json")


def _fake_response(status: int, body: dict | str = "", headers: dict | None = None) -> Mock:
    resp = Mock()
    resp.status_code = status
    resp.headers = headers or {}
    resp.text = body if isinstance(body, str) else str(body)
    if isinstance(body, dict):
        resp.json = Mock(return_value=body)
    else:
        resp.json = Mock(side_effect=ValueError("not json"))
    return resp


def test_429_does_not_log_sleep_on_terminal_attempt(tmp_path, caplog) -> None:
    """Regression (bug_007): budget-exhausting 429 must not log a sleep we won't take."""
    client = _make_client(tmp_path)
    # Reset header ~5 min out so the log message would say "sleeping ~300s"
    # — a clearly-noticeable value we can assert didn't get logged.
    resp = _fake_response(429, "rate limited", headers={"x-rate-limit-reset": "99999999999"})

    with patch.object(client._session, "request", return_value=resp), \
         patch("alpha_xtract.x_client.time.sleep") as mock_sleep, \
         caplog.at_level(logging.WARNING, logger="alpha_xtract.x_client"):
        with pytest.raises(XAPIError) as excinfo:
            # max_retries=1 -> first 429 attempt is immediately terminal.
            client._request("GET", "/users/me", max_retries=1)

    assert excinfo.value.status == 429
    # No sleep should have been called on the terminal path.
    mock_sleep.assert_not_called()
    # And no "sleeping" warning should have been emitted.
    sleep_warnings = [
        r for r in caplog.records
        if "sleeping" in r.getMessage().lower() and "rate limited" in r.getMessage().lower()
    ]
    assert sleep_warnings == []


def test_media_fields_only_when_enabled(tmp_path) -> None:
    """Media expansion + media.fields are sent only when include_media=True."""
    save_tokens(
        tmp_path / "tok.json",
        OAuthTokens(access_token="a", refresh_token="r", expires_at=9_999_999_999),
    )

    def _params(include_media: bool) -> dict:
        client = XClient(
            client_id="cid",
            token_cache_path=tmp_path / "tok.json",
            include_media=include_media,
        )
        ok = _fake_response(200, {"data": [], "meta": {}})
        with patch.object(client._session, "request", return_value=ok) as req:
            next(client.list_bookmarks("u1", max_pages=1))
        return req.call_args.kwargs["params"]

    off = _params(False)
    assert "media.fields" not in off
    assert "attachments.media_keys" not in off["expansions"]

    on = _params(True)
    assert on["media.fields"] == "media_key,type,url,alt_text"
    assert "attachments.media_keys" in on["expansions"]
    # The original expansions are preserved alongside the media one.
    assert "author_id" in on["expansions"]


def test_get_tweets_media_fields_only_when_enabled(tmp_path) -> None:
    """Quoted/parent expansion (get_tweets) requests media only when enabled."""
    save_tokens(
        tmp_path / "tok.json",
        OAuthTokens(access_token="a", refresh_token="r", expires_at=9_999_999_999),
    )

    def _params(include_media: bool) -> dict:
        client = XClient(
            client_id="cid",
            token_cache_path=tmp_path / "tok.json",
            include_media=include_media,
        )
        ok = _fake_response(200, {"data": [], "includes": {}})
        with patch.object(client._session, "request", return_value=ok) as req:
            client.get_tweets(["123"])
        return req.call_args.kwargs["params"]

    off = _params(False)
    assert "media.fields" not in off
    assert "attachments.media_keys" not in off["expansions"]

    on = _params(True)
    assert on["media.fields"] == "media_key,type,url,alt_text"
    assert "attachments.media_keys" in on["expansions"]
    assert "author_id" in on["expansions"]


def test_429_then_success_sleeps_and_retries(tmp_path) -> None:
    """Non-terminal 429 still sleeps and proceeds to the next attempt."""
    client = _make_client(tmp_path)
    first = _fake_response(429, "slow down", headers={"x-rate-limit-reset": "0"})
    ok = _fake_response(200, {"data": {"id": "u1"}})

    with patch.object(client._session, "request", side_effect=[first, ok]), \
         patch("alpha_xtract.x_client.time.sleep") as mock_sleep:
        result = client._request("GET", "/users/me", max_retries=3)

    assert result == {"data": {"id": "u1"}}
    assert mock_sleep.call_count == 1
