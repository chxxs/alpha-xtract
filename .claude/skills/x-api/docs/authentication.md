# X API v2 — Authentication

The X API supports three auth methods. Which one you need depends on the endpoint and whether you're acting as an app or on behalf of a specific user.

## Quick decision table

| If you need... | Use |
|----------------|-----|
| Filtered stream, user posts, user mentions, recent search | OAuth 2.0 App-Only (Bearer) |
| Home timeline (reverse_chronological) | OAuth 2.0 PKCE **or** OAuth 1.0a |
| Bookmarks (read/write) | OAuth 2.0 PKCE **or** OAuth 1.0a |
| Posting tweets, managing follows, DMs | OAuth 2.0 PKCE **or** OAuth 1.0a |

---

## 1. OAuth 2.0 App-Only (Bearer Token)

For public-read endpoints where no user context is required.

**Header:**
```
Authorization: Bearer <BEARER_TOKEN>
```

**Generate:** Developer Console (console.x.com) → your Project → your App → Keys and Tokens → Bearer Token.

**Store as:** `X_BEARER_TOKEN` in `.env`.

```python
import os
import requests

def app_auth_headers() -> dict:
    return {
        "Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}",
        "User-Agent": "alpha-xtraction/1.0",
    }
```

---

## 2. OAuth 2.0 Authorization Code Flow with PKCE (user context)

Required for user-scoped endpoints (home timeline, bookmarks, posting). PKCE avoids needing a backend to hold a client secret, so it's preferred for desktop/CLI/local scripts.

### Scopes you'll likely need
| Scope | Purpose |
|-------|---------|
| `tweet.read` | Read posts |
| `users.read` | Read user objects |
| `bookmark.read` | List bookmarks |
| `bookmark.write` | Add / remove bookmarks |
| `offline.access` | Get a refresh token (important — access tokens expire in 2h) |

### Flow summary
1. Generate a `code_verifier` (random 43-128 char string) and `code_challenge = BASE64URL(SHA256(code_verifier))`.
2. Redirect user to:
   ```
   https://x.com/i/oauth2/authorize
     ?response_type=code
     &client_id=<CLIENT_ID>
     &redirect_uri=<REDIRECT_URI>
     &scope=tweet.read users.read bookmark.read bookmark.write offline.access
     &state=<random>
     &code_challenge=<code_challenge>
     &code_challenge_method=S256
   ```
3. X redirects back with `?code=<authcode>&state=<state>`.
4. Exchange the code for tokens:
   ```
   POST https://api.x.com/2/oauth2/token
   Content-Type: application/x-www-form-urlencoded

   grant_type=authorization_code
   &code=<authcode>
   &client_id=<CLIENT_ID>
   &redirect_uri=<REDIRECT_URI>
   &code_verifier=<code_verifier>
   ```
5. Response contains `access_token`, `refresh_token`, `expires_in` (typically 7200s).

### Refresh flow
Access tokens last ~2 hours. Use the refresh token to mint a new one:
```
POST https://api.x.com/2/oauth2/token
grant_type=refresh_token
&refresh_token=<refresh_token>
&client_id=<CLIENT_ID>
```

### Python skeleton
```python
import base64, hashlib, os, secrets, requests

def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge

def exchange_code(code: str, verifier: str, client_id: str, redirect_uri: str) -> dict:
    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    resp.raise_for_status()
    return resp.json()

def refresh(refresh_token: str, client_id: str) -> dict:
    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    resp.raise_for_status()
    return resp.json()
```

Store tokens securely (filesystem with 600 perms, OS keychain, or a secrets manager). Refresh tokens rotate — always persist the new one returned by the refresh call.

---

## 3. OAuth 1.0a (3-legged, legacy)

Still supported for user-context endpoints. Requires four credentials:
- Consumer Key / Consumer Secret (from your App)
- Access Token / Access Token Secret (per user, generated via 3-legged flow)

Use `requests_oauthlib.OAuth1` to sign requests:
```python
from requests_oauthlib import OAuth1
import requests

auth = OAuth1(
    os.environ["X_CONSUMER_KEY"],
    os.environ["X_CONSUMER_SECRET"],
    os.environ["X_ACCESS_TOKEN"],
    os.environ["X_ACCESS_TOKEN_SECRET"],
)
resp = requests.get("https://api.x.com/2/users/me", auth=auth)
```

Prefer OAuth 2.0 PKCE for new code. OAuth 1.0a is mainly here for legacy compatibility or cases where PKCE flows don't fit.

---

## Env var conventions (this project)

```
X_BEARER_TOKEN=...          # App-only
X_CLIENT_ID=...             # OAuth 2.0 PKCE
X_CLIENT_SECRET=...         # OAuth 2.0 (only needed for confidential clients)
X_USER_ACCESS_TOKEN=...     # Current user access token (rotates)
X_USER_REFRESH_TOKEN=...    # Rotates on each refresh
```

Never commit `.env`. Add it to `.gitignore` before the first commit.
