"""OAuth 2.0 PKCE flow for the X API.

First-run flow (invoked via `xresearch auth`):
  1. Generate a PKCE code_verifier / code_challenge.
  2. Print the authorize URL and spin up a tiny local HTTP server on the
     redirect URI to capture the `?code=...` callback.
  3. Exchange the auth code for access/refresh tokens.
  4. Persist the tokens to `token_cache_path`.

Subsequent runs load tokens from the cache and refresh on 401/expiry.

Store tokens on disk with 0600 permissions — they give full bookmark access
to the authenticated user.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import socket
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
import contextlib

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.x.com/2/oauth2/token"
AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
DEFAULT_SCOPES = [
    "tweet.read",
    "users.read",
    "bookmark.read",
    "offline.access",
]


@dataclass
class OAuthTokens:
    access_token: str
    refresh_token: str | None
    expires_at: int | None = None  # epoch seconds
    scope: str | None = None
    token_type: str = "bearer"

    def to_dict(self) -> dict:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scope": self.scope,
            "token_type": self.token_type,
        }

    @classmethod
    def from_dict(cls, d: dict) -> OAuthTokens:
        return cls(
            access_token=d["access_token"],
            refresh_token=d.get("refresh_token"),
            expires_at=d.get("expires_at"),
            scope=d.get("scope"),
            token_type=d.get("token_type", "bearer"),
        )


# ---------- PKCE + auth url ---------------------------------------------------


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def build_authorize_url(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: list[str] | None = None,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes or DEFAULT_SCOPES),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# ---------- local redirect server ---------------------------------------------


class _CallbackHandler(BaseHTTPRequestHandler):
    """Single-shot handler that stores the received code on the server instance."""

    # attributes injected on the server:
    # server.received_code: Optional[str]
    # server.received_state: Optional[str]
    # server.expected_state: str

    def do_GET(self) -> None:  # noqa: N802 (http lib requires this name)
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        code = qs.get("code", [None])[0]
        state = qs.get("state", [None])[0]
        err = qs.get("error", [None])[0]
        expected_state = getattr(self.server, "expected_state", None)

        # Validate state before accepting the code — catches CSRF / replay at
        # the earliest point and shows the user an error page in the browser
        # instead of a misleading "auth complete". The outer server loop still
        # does a post-check as defense-in-depth.
        self.server.received_state = state  # type: ignore[attr-defined]
        if expected_state is not None and state != expected_state:
            self.server.received_code = None  # type: ignore[attr-defined]
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<h1>alpha-xtract: auth failed</h1>"
                b"<p>OAuth state mismatch. This can happen if you opened the "
                b"authorize link in a different session, or someone is trying "
                b"to replay an old callback. Start the flow again.</p>"
            )
            return

        self.server.received_code = code  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        if err:
            self.wfile.write(
                f"<h1>Auth error</h1><pre>{err}</pre>".encode()
            )
            return
        self.wfile.write(
            b"<h1>alpha-xtract: auth complete</h1>"
            b"<p>You can close this tab and return to the terminal.</p>"
        )

    def log_message(self, format: str, *args: object) -> None:  # pragma: no cover
        # Silence default stderr noise.
        return


def _run_local_callback_server(redirect_uri: str, expected_state: str) -> str | None:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    # Sanity: ensure the port is free before starting the browser flow.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError as e:
            raise RuntimeError(
                f"Cannot bind {host}:{port} for OAuth callback: {e}. "
                "Close other services on that port or change X_REDIRECT_URI."
            ) from e
    server = HTTPServer((host, port), _CallbackHandler)
    server.received_code = None  # type: ignore[attr-defined]
    server.received_state = None  # type: ignore[attr-defined]
    server.expected_state = expected_state  # type: ignore[attr-defined]
    try:
        server.handle_request()  # serve exactly one request
    finally:
        server.server_close()
    code = getattr(server, "received_code", None)
    state = getattr(server, "received_state", None)
    if state != expected_state:
        raise RuntimeError("OAuth state mismatch — possible CSRF or browser replay. Aborting.")
    return code


# ---------- token exchange / refresh ------------------------------------------


def _exchange_code(
    code: str,
    verifier: str,
    client_id: str,
    redirect_uri: str,
    client_secret: str | None = None,
) -> OAuthTokens:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    auth = (client_id, client_secret) if client_secret else None
    resp = requests.post(
        TOKEN_URL,
        data=data,
        auth=auth,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    resp.raise_for_status()
    return _tokens_from_response(resp.json())


def refresh_tokens(
    refresh_token: str,
    client_id: str,
    client_secret: str | None = None,
) -> OAuthTokens:
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    auth = (client_id, client_secret) if client_secret else None
    resp = requests.post(
        TOKEN_URL,
        data=data,
        auth=auth,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    resp.raise_for_status()
    # Some providers only include a new refresh_token on rotation and omit it on
    # subsequent refreshes. Fall back to the previous one so we don't lose the
    # only way to re-auth without a full browser handshake.
    return _tokens_from_response(resp.json(), previous_refresh_token=refresh_token)


def _tokens_from_response(
    payload: dict, *, previous_refresh_token: str | None = None
) -> OAuthTokens:
    import time

    expires_in = int(payload.get("expires_in", 7200))
    return OAuthTokens(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token") or previous_refresh_token,
        expires_at=int(time.time()) + expires_in - 60,  # refresh a bit early
        scope=payload.get("scope"),
        token_type=payload.get("token_type", "bearer"),
    )


# ---------- token persistence -------------------------------------------------


def load_tokens(path: Path) -> OAuthTokens | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        return OAuthTokens.from_dict(json.load(f))


def save_tokens(path: Path, tokens: OAuthTokens) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # `os.open` only applies the 0o600 mode to newly created files; on overwrite
    # the permissions of any pre-existing file survive. fchmod unconditionally so
    # refreshed tokens can't silently leak under a looser mode.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        # Some filesystems (e.g. FAT on mounted volumes) reject fchmod; the
        # restricted mode we requested via os.open is still the best we can do.
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(tokens.to_dict(), f, indent=2)


# ---------- interactive login -------------------------------------------------


def interactive_login(
    client_id: str,
    redirect_uri: str,
    token_cache_path: Path,
    client_secret: str | None = None,
    scopes: list[str] | None = None,
    open_browser: bool = True,
) -> OAuthTokens:
    """Run the full PKCE handshake and persist tokens.

    The local redirect server handles exactly one request and then exits.
    If the redirect_uri is not on 127.0.0.1 / localhost, the user must copy
    the resulting code manually (covered by the `fallback_paste` branch).
    """
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    url = build_authorize_url(client_id, redirect_uri, challenge, state, scopes)

    parsed = urlparse(redirect_uri)
    use_server = parsed.hostname in {"127.0.0.1", "localhost"}

    print("\n==== X OAuth ====")
    print("Visit this URL in your browser to authorize alpha-xtract:")
    print(url)
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(url, new=2)

    if use_server:
        print(f"\nListening for the OAuth callback on {redirect_uri} ...")
        code = _run_local_callback_server(redirect_uri, state)
        if not code:
            raise RuntimeError("Did not receive an authorization code from the callback.")
    else:
        print("\nAfter authorizing, paste the full redirect URL you land on:")
        landed = input("> ").strip()
        qs = parse_qs(urlparse(landed).query)
        code = qs.get("code", [None])[0]
        got_state = qs.get("state", [None])[0]
        if got_state != state:
            raise RuntimeError("OAuth state mismatch; aborting.")
        if not code:
            raise RuntimeError("No `code` found in pasted URL.")

    tokens = _exchange_code(code, verifier, client_id, redirect_uri, client_secret)
    save_tokens(token_cache_path, tokens)
    log.info("Saved OAuth tokens to %s", token_cache_path)
    return tokens
