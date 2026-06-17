"""Thin X API v2 client.

Handles token refresh on 401, rate-limit backoff via `x-rate-limit-reset`,
and exposes the three endpoints the pipeline needs:
  - me(): current user id
  - list_bookmarks(): paginated bookmark fetch
  - list_folders(): list bookmark folders
  - list_folder(folder_id): paginated fetch of one folder
  - get_tweets(ids): bulk expansion for referenced / parent / quoted posts

All responses are returned as raw dicts; normalization lives in `normalizer.py`.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import requests

from alpha_xtract.x_oauth import OAuthTokens, load_tokens, refresh_tokens, save_tokens

log = logging.getLogger(__name__)

BASE_URL = "https://api.x.com/2"
USER_AGENT = "alpha-xtract/0.1"

DEFAULT_TWEET_FIELDS = (
    "created_at,author_id,text,entities,public_metrics,"
    "context_annotations,referenced_tweets,note_tweet,article,lang,conversation_id"
)
DEFAULT_USER_FIELDS = "username,name,verified,verified_type,description,public_metrics"
DEFAULT_EXPANSIONS = "author_id,referenced_tweets.id,entities.mentions.username"

# Media is opt-in (cfg.media.analyze_images). When enabled we add the media-key
# expansion + media.fields so `includes.media` is populated; otherwise we leave
# them off to keep the payload / cost identical to the no-media path.
MEDIA_EXPANSION = "attachments.media_keys"
DEFAULT_MEDIA_FIELDS = "media_key,type,url,alt_text"


class XAPIError(RuntimeError):
    def __init__(self, status: int, payload: Any):
        super().__init__(f"X API error {status}: {payload}")
        self.status = status
        self.payload = payload


class XClient:
    """Minimal X API v2 client focused on the bookmark-ingest workflow."""

    def __init__(
        self,
        client_id: str,
        token_cache_path: Path,
        client_secret: str | None = None,
        session: requests.Session | None = None,
        include_media: bool = False,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.include_media = include_media
        self.token_cache_path = Path(token_cache_path)
        self._session = session or requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT})
        self._tokens: OAuthTokens | None = load_tokens(self.token_cache_path)
        if self._tokens is None:
            raise RuntimeError(
                f"No OAuth tokens found at {self.token_cache_path}. "
                "Run `xresearch auth --config <config>` first."
            )

    # ---------- auth ------------------------------------------------------

    def _ensure_fresh_token(self) -> str:
        tokens = self._tokens
        assert tokens is not None  # set in __init__
        now = int(time.time())
        if tokens.expires_at and tokens.expires_at <= now:
            if not tokens.refresh_token:
                raise RuntimeError("Access token expired and no refresh token available.")
            tokens = refresh_tokens(tokens.refresh_token, self.client_id, self.client_secret)
            save_tokens(self.token_cache_path, tokens)
            self._tokens = tokens
            log.info("Refreshed X access token")
        return tokens.access_token

    def _force_refresh(self) -> None:
        tokens = self._tokens
        if not tokens or not tokens.refresh_token:
            raise RuntimeError("Cannot refresh: no refresh token.")
        self._tokens = refresh_tokens(tokens.refresh_token, self.client_id, self.client_secret)
        save_tokens(self.token_cache_path, self._tokens)

    # ---------- transport -------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        max_retries: int = 3,
    ) -> dict:
        url = f"{BASE_URL}{path}" if path.startswith("/") else f"{BASE_URL}/{path}"
        attempt = 0
        refreshed_once = False
        # Defense-in-depth cap: every retry path explicitly bounds itself, but a
        # hard ceiling guarantees we never loop forever if a future edit forgets
        # to increment one of the branch counters.
        hard_cap = max_retries + 2
        while attempt < hard_cap:
            attempt += 1
            token = self._ensure_fresh_token()
            resp = self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )

            if resp.status_code == 401 and not refreshed_once:
                log.info("401 from X — forcing token refresh and retrying")
                self._force_refresh()
                refreshed_once = True
                continue

            if resp.status_code == 429:
                reset = resp.headers.get("x-rate-limit-reset")
                sleep_for = _seconds_until(reset) if reset else min(60 * attempt, 900)
                # Check the retry budget before logging a sleep we won't
                # actually perform — on the terminal attempt we raise instead
                # of sleeping and the previous log.warning was misleading.
                if attempt >= max_retries:
                    raise XAPIError(429, resp.text)
                log.warning("Rate limited by X; sleeping %ss (attempt %d)", sleep_for, attempt)
                time.sleep(sleep_for)
                continue

            if 500 <= resp.status_code < 600 and attempt < max_retries:
                sleep_for = min(2**attempt, 30)
                log.warning("X %d; sleeping %ss (attempt %d)", resp.status_code, sleep_for, attempt)
                time.sleep(sleep_for)
                continue

            try:
                payload = resp.json()
            except ValueError:
                payload = resp.text

            if resp.status_code >= 400:
                raise XAPIError(resp.status_code, payload)
            return payload  # type: ignore[return-value]
        raise XAPIError(
            599,
            f"exceeded retry budget after {attempt} attempts",
        )

    # ---------- endpoints -------------------------------------------------

    def _list_params(self, page_size: int) -> dict:
        """Common query params for the paginated post-list endpoints.

        Adds the media expansion + media.fields only when `include_media` is set
        so the no-media path is byte-for-byte the original request.
        """
        expansions = DEFAULT_EXPANSIONS
        params = {
            "max_results": page_size,
            "tweet.fields": DEFAULT_TWEET_FIELDS,
            "expansions": expansions,
            "user.fields": DEFAULT_USER_FIELDS,
        }
        if self.include_media:
            params["expansions"] = f"{DEFAULT_EXPANSIONS},{MEDIA_EXPANSION}"
            params["media.fields"] = DEFAULT_MEDIA_FIELDS
        return params

    def me(self) -> dict:
        return self._request("GET", "/users/me")["data"]

    def list_bookmarks(
        self,
        user_id: str,
        max_pages: int = 10,
        page_size: int = 100,
    ) -> Iterator[dict]:
        """Yield paginated bookmark response pages (raw dicts incl. `includes`)."""
        params = self._list_params(page_size)
        path = f"/users/{user_id}/bookmarks"
        page = 0
        next_token: str | None = None
        while page < max_pages:
            if next_token:
                params["pagination_token"] = next_token
            payload = self._request("GET", path, params=params)
            yield payload
            next_token = payload.get("meta", {}).get("next_token")
            if not next_token:
                return
            page += 1

    def list_folders(self, user_id: str) -> list[dict]:
        """Return the list of bookmark folders (may be empty)."""
        payload = self._request("GET", f"/users/{user_id}/bookmarks/folders")
        return payload.get("data", []) or []

    def list_folder(
        self,
        user_id: str,
        folder_id: str,
        max_pages: int = 10,
        page_size: int = 100,
    ) -> Iterator[dict]:
        params = self._list_params(page_size)
        path = f"/users/{user_id}/bookmarks/folders/{folder_id}"
        page = 0
        next_token: str | None = None
        while page < max_pages:
            if next_token:
                params["pagination_token"] = next_token
            payload = self._request("GET", path, params=params)
            yield payload
            next_token = payload.get("meta", {}).get("next_token")
            if not next_token:
                return
            page += 1

    def get_tweets(self, ids: list[str]) -> dict:
        """Bulk lookup (up to 100 ids per call) for thread/parent/quoted expansion."""
        if not ids:
            return {"data": [], "includes": {}}
        if len(ids) > 100:
            raise ValueError("X /tweets?ids accepts at most 100 ids per call")
        params = {
            "ids": ",".join(ids),
            "tweet.fields": DEFAULT_TWEET_FIELDS,
            "expansions": DEFAULT_EXPANSIONS,
            "user.fields": DEFAULT_USER_FIELDS,
        }
        # Mirror the list endpoints: pull media for expansion posts too when image
        # analysis is on, so a quoted / parent post's photos can reach the LLM.
        # Left byte-for-byte identical to the original request when media is off.
        if self.include_media:
            params["expansions"] = f"{DEFAULT_EXPANSIONS},{MEDIA_EXPANSION}"
            params["media.fields"] = DEFAULT_MEDIA_FIELDS
        return self._request("GET", "/tweets", params=params)


# ---------- helpers -----------------------------------------------------------


def _seconds_until(reset_epoch: str) -> int:
    try:
        target = int(reset_epoch)
    except ValueError:
        return 60
    return max(1, target - int(time.time()))


def client_from_env(
    client_id: str | None = None,
    token_cache_path: Path | None = None,
    client_secret: str | None = None,
    include_media: bool = False,
) -> XClient:
    """Convenience constructor that reads creds from environment variables."""
    cid = client_id or os.environ.get("X_CLIENT_ID")
    if not cid:
        raise RuntimeError("X_CLIENT_ID not set")
    return XClient(
        client_id=cid,
        token_cache_path=token_cache_path or Path("data/x_tokens.json"),
        client_secret=client_secret or os.environ.get("X_CLIENT_SECRET") or None,
        include_media=include_media,
    )
