# X API v2 — Bookmarks (primary workflow)

**Primary ingest surface for this project.** Users bookmark posts on X that relate to their investment hypotheses. This API pulls those bookmarks so an AI pipeline can review them and generate investment models, ideas, and hypotheses.

Bookmarks are **private** — only visible to the user who created them. Each user authenticates individually via OAuth 2.0 PKCE.

> Canonical docs index: `https://docs.x.com/llms.txt`

## Endpoints

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET    | `/2/users/:id/bookmarks` | List user's bookmarks |
| POST   | `/2/users/:id/bookmarks` | Bookmark a post |
| DELETE | `/2/users/:id/bookmarks/:tweet_id` | Remove a bookmark |
| GET    | `/2/users/:id/bookmarks/folders` | List bookmark folders |
| GET    | `/2/users/:id/bookmarks/folders/:folder_id` | List posts in a folder |

All bookmark endpoints require **user-context auth** — OAuth 2.0 PKCE (preferred) or OAuth 1.0a. Bearer app-only auth will not work.

Required OAuth 2.0 scopes:
- `bookmark.read` — list bookmarks / folders
- `bookmark.write` — add / remove bookmarks (only needed if the app writes back)
- `tweet.read`, `users.read` — baseline for post / user expansions
- `offline.access` — get a refresh token (access tokens expire ~2h)

`:id` must be the authenticated user's numeric ID. Resolve via `GET /2/users/me` using their access token.

---

## 1. List bookmarks (core read)

**`GET /2/users/:id/bookmarks`**

### Query parameters
| Parameter | Notes |
|-----------|-------|
| `max_results` | 1–100 (default 100) |
| `pagination_token` | Next-page cursor |
| `tweet.fields` | Recommended: `created_at,author_id,text,entities,public_metrics,context_annotations,referenced_tweets,note_tweet,lang` |
| `expansions` | Recommended: `author_id,referenced_tweets.id,entities.mentions.username` |
| `user.fields` | Recommended: `username,name,verified,verified_type,description,public_metrics` |
| `media.fields` / `place.fields` / `poll.fields` | As needed |

### Example
```bash
curl "https://api.x.com/2/users/$ME_ID/bookmarks?\
max_results=100&\
tweet.fields=created_at,author_id,text,entities,public_metrics,context_annotations,referenced_tweets,note_tweet,lang&\
expansions=author_id,referenced_tweets.id&\
user.fields=username,name,verified,verified_type,description" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN"
```

### Python — paginated fetch of all bookmarks
```python
import os, requests

def list_all_bookmarks(user_access_token: str, user_id: str) -> list[dict]:
    url = f"https://api.x.com/2/users/{user_id}/bookmarks"
    headers = {"Authorization": f"Bearer {user_access_token}"}
    params = {
        "max_results": 100,
        "tweet.fields": (
            "created_at,author_id,text,entities,public_metrics,"
            "context_annotations,referenced_tweets,note_tweet,lang"
        ),
        "expansions": "author_id,referenced_tweets.id,entities.mentions.username",
        "user.fields": "username,name,verified,verified_type,description,public_metrics",
    }
    bookmarks: list[dict] = []
    includes_users: dict[str, dict] = {}
    while True:
        resp = requests.get(url, headers=headers, params=params)
        resp.raise_for_status()
        payload = resp.json()
        bookmarks.extend(payload.get("data", []))
        for u in payload.get("includes", {}).get("users", []):
            includes_users[u["id"]] = u
        next_token = payload.get("meta", {}).get("next_token")
        if not next_token:
            break
        params["pagination_token"] = next_token
    # Attach author object to each post for downstream consumers
    for post in bookmarks:
        post["_author"] = includes_users.get(post.get("author_id"), {})
    return bookmarks
```

---

## 2. Add a bookmark

**`POST /2/users/:id/bookmarks`** — needed only if the app writes back to X (e.g., the AI pipeline auto-bookmarks related posts for the user to review).

Body:
```json
{ "tweet_id": "1234567890" }
```

```bash
curl -X POST "https://api.x.com/2/users/$ME_ID/bookmarks" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"tweet_id": "1234567890"}'
```

Response:
```json
{ "data": { "bookmarked": true } }
```

```python
def add_bookmark(user_access_token: str, user_id: str, tweet_id: str) -> dict:
    resp = requests.post(
        f"https://api.x.com/2/users/{user_id}/bookmarks",
        headers={
            "Authorization": f"Bearer {user_access_token}",
            "Content-Type": "application/json",
        },
        json={"tweet_id": tweet_id},
    )
    resp.raise_for_status()
    return resp.json()
```

---

## 3. Remove a bookmark

**`DELETE /2/users/:id/bookmarks/:tweet_id`**

```bash
curl -X DELETE "https://api.x.com/2/users/$ME_ID/bookmarks/1234567890" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN"
```

Response:
```json
{ "data": { "bookmarked": false } }
```

```python
def remove_bookmark(user_access_token: str, user_id: str, tweet_id: str) -> dict:
    resp = requests.delete(
        f"https://api.x.com/2/users/{user_id}/bookmarks/{tweet_id}",
        headers={"Authorization": f"Bearer {user_access_token}"},
    )
    resp.raise_for_status()
    return resp.json()
```

---

## 4. Bookmark folders

Users can organize bookmarks into folders in the X UI. The API exposes a read-only view.

### List folders
**`GET /2/users/:id/bookmarks/folders`**

```bash
curl "https://api.x.com/2/users/$ME_ID/bookmarks/folders" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN"
```

Response shape:
```json
{
  "data": [
    { "id": "1603395108976676864", "name": "Long thesis ideas" },
    { "id": "1603395108976676865", "name": "Earnings reactions" }
  ],
  "meta": { "result_count": 2 }
}
```

### List posts in a folder
**`GET /2/users/:id/bookmarks/folders/:folder_id`**

Same query-parameter surface as `GET /bookmarks`.

```bash
curl "https://api.x.com/2/users/$ME_ID/bookmarks/folders/$FOLDER_ID?\
max_results=100&\
tweet.fields=created_at,author_id,text,entities,public_metrics,context_annotations&\
expansions=author_id&\
user.fields=username,name,verified" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN"
```

```python
def list_folder(user_access_token: str, user_id: str, folder_id: str) -> list[dict]:
    url = f"https://api.x.com/2/users/{user_id}/bookmarks/folders/{folder_id}"
    headers = {"Authorization": f"Bearer {user_access_token}"}
    params = {
        "max_results": 100,
        "tweet.fields": (
            "created_at,author_id,text,entities,public_metrics,"
            "context_annotations,referenced_tweets,note_tweet,lang"
        ),
        "expansions": "author_id,referenced_tweets.id",
        "user.fields": "username,name,verified,verified_type,description",
    }
    posts: list[dict] = []
    while True:
        resp = requests.get(url, headers=headers, params=params)
        resp.raise_for_status()
        payload = resp.json()
        posts.extend(payload.get("data", []))
        next_token = payload.get("meta", {}).get("next_token")
        if not next_token:
            break
        params["pagination_token"] = next_token
    return posts
```

Folders can be a natural organizing axis for the AI pipeline — the user's folder structure becomes the hypothesis taxonomy.

---

## Pagination
Cursor-based. Response includes `meta.next_token`; pass it as `pagination_token` on the next call. Stop when absent.

---

## Rate limits
| Endpoint | Limit | Window |
|----------|-------|--------|
| `GET /2/users/:id/bookmarks` | 180 / user | 15 min |
| `POST /2/users/:id/bookmarks` | 50 / user | 15 min |
| `DELETE /2/users/:id/bookmarks/:tweet_id` | 50 / user | 15 min |
| `GET /2/users/:id/bookmarks/folders` | 180 / user | 15 min |
| `GET /2/users/:id/bookmarks/folders/:folder_id` | 180 / user | 15 min |

Back off on 429 using `x-rate-limit-reset`.

---

## AI-review pipeline: recommended architecture

```
[X UI — user bookmarks a post]
          |
          v
[Poller: GET /bookmarks per user] -- (incremental, dedup by tweet_id)
          |
          v
[Raw JSON storage] -- persist full payload + includes (users, referenced_tweets)
          |
          v
[Feature / normalization layer] -- extract text, cashtags, URLs, referenced posts
          |
          v
[AI review layer] -- LLM generates:
  - hypothesis summary
  - supporting / contradicting claims
  - tickers / instruments implicated
  - proposed investment models or ideas
          |
          v
[Hypothesis store] -- link each generated idea back to source tweet_id(s)
```

### Incremental polling strategy
Bookmarks don't support `since_id`. Three practical options:

**Option A — full scan + diff (simplest, recommended to start):**
1. Pull all bookmarks (paginate).
2. Compare against a local set of known `tweet_id`s.
3. Process only the new ones.
4. At ~180 GETs / 15 min and 100 posts per page, most users' entire bookmark library fits in one poll.

**Option B — early-exit on known IDs:**
Walk pages newest-first; stop as soon as you hit a tweet_id you've already seen. Cheaper than a full scan once the library grows, but assumes users don't bookmark old posts — which they do, so add a periodic full-scan reconciliation (e.g. nightly).

**Option C — folder-scoped polling:**
If users organize by folder, poll each folder independently. Good when most activity happens in one "active" folder.

### Dedup rules
- Primary key: `tweet_id`
- A re-bookmark (unbookmark → bookmark) should NOT re-run the full AI review unless content has changed
- Track per-user bookmark state; the same tweet can be bookmarked by multiple users with different hypothesis framings

### What to persist (minimum)
Per bookmark:
- `tweet_id`, `author_id`, `created_at` (post), `bookmarked_at` (local timestamp on first observation)
- Full raw post JSON (includes `entities`, `public_metrics`, `context_annotations`, `referenced_tweets`)
- Expanded author object
- Any `referenced_tweets` content (quoted / replied-to posts — often carry the thesis)
- Folder ID if retrieved via folder endpoint

### AI-review output schema (suggested)
Keep each AI-generated artifact linked back to its source:
```json
{
  "hypothesis_id": "...",
  "user_id": "...",
  "source_tweet_ids": ["..."],
  "folder_id": "optional",
  "summary": "...",
  "tickers": ["NVDA", "AMD"],
  "thesis_direction": "long | short | neutral",
  "supporting_claims": ["..."],
  "open_questions": ["..."],
  "generated_at": "..."
}
```

### Write-back pattern (optional)
If the AI pipeline wants to surface related posts back to the user for review, `POST /bookmarks` can add them directly to the user's library. Respect the 50/15min cap — queue writes and batch them.

---

## Error handling
- `403 not-authorized-for-resource` — access token missing `bookmark.read` / `bookmark.write` scope
- `404 resource-not-found` — tweet deleted or no longer visible to this user
- `409` — re-bookmarking an already-bookmarked post (safe to treat as success)
- `401 invalid_token` — access token expired; use the refresh token to mint a new one

Always store scopes alongside the access token so the client can fail fast if a required scope is missing.
