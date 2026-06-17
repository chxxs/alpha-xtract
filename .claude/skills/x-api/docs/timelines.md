# X API v2 — Timelines (optional surface)

Retrieve posts from a specific user's authored timeline, their mentions, or the authenticated user's reverse-chronological home feed.

> **Not the primary workflow for this project.** The main ingest is user bookmarks (see `docs/bookmarks.md`). Timelines are useful as a widening surface — e.g. pulling a handle's recent posts to help the user decide what to bookmark, or to enrich an existing hypothesis with related context from the same author.

> Canonical docs index: `https://docs.x.com/llms.txt` — fetch it if you need endpoints not covered here.

## Endpoints

| Method | Endpoint | Purpose | Auth |
|--------|----------|---------|------|
| GET | `/2/users/:id/tweets` | Posts authored by a user | Bearer (app-only) |
| GET | `/2/users/:id/mentions` | Posts mentioning a user | Bearer (app-only) |
| GET | `/2/users/:id/timelines/reverse_chronological` | Authenticated user's home timeline | OAuth 2.0 PKCE or OAuth 1.0a |

`:id` is the numeric user ID. To resolve a handle to an ID, use `GET /2/users/by/username/:username`.

---

## 1. User posts timeline

**`GET /2/users/:id/tweets`** — up to the 3,200 most recent posts by a user.

### Features
- Up to 3,200 most recent posts
- Filter replies / retweets via `exclude`
- Cursor pagination
- Time-based filtering (`start_time` / `end_time` / `since_id` / `until_id`)

### Query parameters
| Parameter | Notes |
|-----------|-------|
| `max_results` | 5–100 per page (default 10) |
| `pagination_token` | Token for next page |
| `since_id` | Only posts *after* this ID |
| `until_id` | Only posts *before* this ID |
| `start_time` / `end_time` | ISO 8601 UTC |
| `exclude` | `retweets`, `replies`, or both comma-separated |
| `tweet.fields` | See SKILL.md recommended set |
| `expansions` | `author_id`, `referenced_tweets.id`, etc. |
| `user.fields` / `media.fields` / `place.fields` / `poll.fields` | As needed |

### Example — originals from a target handle
```bash
curl "https://api.x.com/2/users/$USER_ID/tweets?\
max_results=100&\
exclude=retweets,replies&\
tweet.fields=created_at,text,entities,public_metrics,context_annotations&\
expansions=author_id" \
  -H "Authorization: Bearer $X_BEARER_TOKEN"
```

### Python helper — paginated fetch
```python
import os, requests

def get_user_posts(user_id: str, max_total: int = 500, exclude: str = "retweets,replies") -> list[dict]:
    url = f"https://api.x.com/2/users/{user_id}/tweets"
    headers = {"Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}"}
    params = {
        "max_results": 100,
        "exclude": exclude,
        "tweet.fields": "created_at,text,entities,public_metrics,context_annotations,referenced_tweets",
        "expansions": "author_id,referenced_tweets.id",
        "user.fields": "username,name,verified,verified_type",
    }
    posts: list[dict] = []
    while len(posts) < max_total:
        resp = requests.get(url, headers=headers, params=params)
        resp.raise_for_status()
        payload = resp.json()
        posts.extend(payload.get("data", []))
        next_token = payload.get("meta", {}).get("next_token")
        if not next_token:
            break
        params["pagination_token"] = next_token
    return posts[:max_total]
```

---

## 2. User mentions timeline

**`GET /2/users/:id/mentions`** — up to 800 most recent posts that mention this user.

### Features
- Up to 800 most recent mentions
- Includes replies and quote posts
- Cursor pagination

### Query parameters
Same surface as user posts, **except** no `exclude` parameter (you get replies and quotes).

### Example — track mentions of a target handle
```bash
curl "https://api.x.com/2/users/$TARGET_USER_ID/mentions?\
max_results=100&\
tweet.fields=created_at,text,entities,public_metrics,author_id&\
expansions=author_id&\
user.fields=username,verified,public_metrics" \
  -H "Authorization: Bearer $X_BEARER_TOKEN"
```

Useful for:
- Watching what's being said *to* or *about* an account tied to an existing hypothesis
- Surfacing replies and quotes that might be worth bookmarking
- Volume / attention signal on a specific account

---

## 3. Reverse-chronological home timeline

**`GET /2/users/:id/timelines/reverse_chronological`** — the authenticated user's home feed in time order (no algorithmic ranking).

### Auth requirement
Requires **OAuth 2.0 Authorization Code with PKCE** or **OAuth 1.0a user context**. Bearer (app-only) will not work — this is per-user data.

The `:id` must match the authenticated user's ID. The easiest pattern: call `GET /2/users/me` first to get the ID.

### Features
- Posts from accounts the authenticated user follows
- Up to 3,200 most recent posts (or last 7 days)
- No algorithmic ranking — pure chronological
- Excludes the user's own posts

### Query parameters
| Parameter | Notes |
|-----------|-------|
| `max_results` | 1–100 (default 100) |
| `pagination_token` | Next-page cursor |
| `since_id` / `until_id` | Post ID bounds |
| `start_time` / `end_time` | ISO 8601 UTC |
| `exclude` | `retweets`, `replies` |
| `tweet.fields` / `expansions` / `user.fields` etc. | Same as user posts |

### Example
```bash
curl "https://api.x.com/2/users/$ME_ID/timelines/reverse_chronological?\
max_results=100&\
tweet.fields=created_at,text,entities,public_metrics,author_id,context_annotations&\
expansions=author_id,referenced_tweets.id&\
user.fields=username,name,verified" \
  -H "Authorization: Bearer $X_USER_ACCESS_TOKEN"
```

### Python helper — home timeline since last poll
```python
import os, requests

def home_timeline(user_access_token: str, user_id: str, since_id: str | None = None) -> dict:
    url = f"https://api.x.com/2/users/{user_id}/timelines/reverse_chronological"
    headers = {"Authorization": f"Bearer {user_access_token}"}
    params = {
        "max_results": 100,
        "tweet.fields": "created_at,text,entities,public_metrics,author_id,context_annotations,referenced_tweets",
        "expansions": "author_id,referenced_tweets.id",
        "user.fields": "username,name,verified,verified_type",
    }
    if since_id:
        params["since_id"] = since_id
    resp = requests.get(url, headers=headers, params=params)
    resp.raise_for_status()
    return resp.json()

def get_me(user_access_token: str) -> dict:
    resp = requests.get(
        "https://api.x.com/2/users/me",
        headers={"Authorization": f"Bearer {user_access_token}"},
    )
    resp.raise_for_status()
    return resp.json()["data"]
```

---

## Filtering options (all three endpoints)

### `exclude` — filter out post types
| Value | Effect |
|-------|--------|
| `retweets` | Exclude retweets |
| `replies` | Exclude replies |

Combine with commas: `exclude=retweets,replies`.

(Not available on `/mentions` — mentions inherently include replies.)

### Time-based
| Parameter | Notes |
|-----------|-------|
| `start_time` | Oldest post timestamp (ISO 8601) |
| `end_time` | Newest post timestamp (ISO 8601) |
| `since_id` | Only posts after this post ID (good for polling) |
| `until_id` | Only posts before this post ID |

`since_id` is the preferred cursor for incremental polling — it's exact and not timezone-ambiguous.

---

## Pagination

All three endpoints use cursor pagination. Response includes:
```json
{
  "data": [ ... ],
  "meta": {
    "result_count": 100,
    "newest_id": "...",
    "oldest_id": "...",
    "next_token": "7140dibdnow9c7btw3z6m5k3vw1yuaw9s3m3u1z28mke1"
  }
}
```

Pass `meta.next_token` back as `pagination_token` for the next page. Stop when `next_token` is absent.

---

## Rate limits (app-only / pay-per-use)

| Endpoint | Limit | Window |
|----------|-------|--------|
| `/2/users/:id/tweets` | 1500 / app, 900 / user | 15 min |
| `/2/users/:id/mentions` | 450 / app, 180 / user | 15 min |
| `/2/users/:id/timelines/reverse_chronological` | 180 / user | 15 min |

Always check `x-rate-limit-remaining` and back off on 429 using `x-rate-limit-reset`.

---

## Patterns for this project

### Enriching a bookmarked post with author context
When a user bookmarks a post, pull the author's recent timeline to give the AI reviewer more context on the author's prior positions / tone / consistency.

### Polling a target handle for new posts
1. On first run: resolve handle → user_id, fetch most recent, store `newest_id`.
2. On each subsequent run: pass `since_id=<last newest_id>`, update after the fetch.
3. Persist raw JSON. You can re-derive features later; you cannot re-fetch.

### Mentions as an "attention" signal
Mention volume on a handle tied to an active hypothesis can act as a lightweight attention proxy. Deltas matter more than absolute levels — build a rolling baseline before alerting.

### Home timeline as a curated feed
If the user follows a vetted set of finance/macro accounts, the reverse-chronological endpoint becomes a low-noise firehose curated by their own follow graph — useful as a candidate pool of posts to surface for bookmarking.

---

## Related endpoints (for reference)
- `GET /2/users/by/username/:username` — resolve handle → ID
- `GET /2/users/:id/followers` / `/following` — graph endpoints
- `GET /2/tweets/:id` — single post lookup
- `GET /2/tweets/search/recent` — last 7 days search (operator-based, similar to filtered-stream rules)
