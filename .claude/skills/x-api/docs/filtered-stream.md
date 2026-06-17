# X API v2 — Filtered Stream (optional surface)

Real-time streaming of posts matching a rule set. One long-lived HTTPS connection, newline-delimited JSON, ~6–7s P99 latency.

> **Not the primary workflow for this project.** The main ingest is user bookmarks (see `docs/bookmarks.md`). Use a filtered stream only if you want to widen the top of the funnel — e.g. surface candidate posts for users to bookmark, or auto-bookmark matches via `POST /bookmarks`.

## Endpoints

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET    | `/2/tweets/search/stream` | Consume the stream |
| GET    | `/2/tweets/search/stream/rules` | List active rules |
| POST   | `/2/tweets/search/stream/rules` | Add / delete rules |
| GET    | `/2/tweets/search/stream/rules/counts` | Rule-cap status |
| GET    | `/2/usage/tweets` | Usage / cost monitoring |

Auth: **OAuth 2.0 App-Only Bearer Token.**

---

## Tier limits

### Pay-per-use
| Resource | Limit |
|----------|-------|
| Rules per project | 1,000 |
| Rule length | 1,024 chars |
| Concurrent connections | 1 |

### Enterprise
| Resource | Limit |
|----------|-------|
| Rules per project | 25,000+ |
| Rule length | 2,048 chars |
| Concurrent connections | Multiple |
| Redundant connections | 2 per project |
| Backfill | Up to 5 minutes |
| Recovery | Up to 24 hours |

---

## Stream endpoint

**`GET /2/tweets/search/stream`**

Query parameters:
| Parameter | Type | Notes |
|-----------|------|-------|
| `backfill_minutes` | int | 0–5 (Enterprise only) |
| `start_time` / `end_time` | ISO 8601 | Recovery window (Enterprise only) |
| `tweet.fields` | csv | Post attributes |
| `expansions` | csv | Nested object expansions |
| `user.fields` / `media.fields` / `place.fields` / `poll.fields` | csv | Related object attributes |

### Fields most relevant to investment analysis
- `tweet.fields`: `author_id,created_at,text,entities,public_metrics,referenced_tweets,conversation_id,lang,context_annotations,note_tweet`
- `expansions`: `author_id,referenced_tweets.id,entities.mentions.username`
- `user.fields`: `username,name,verified,verified_type,public_metrics,description`

`context_annotations` returns X's topic classification — useful for filtering to finance/markets/stocks domains.
`entities` surfaces cashtags, URLs, and mentions in a structured form.

### Example request
```bash
curl -X GET "https://api.x.com/2/tweets/search/stream?\
tweet.fields=author_id,created_at,entities,text,public_metrics,context_annotations&\
expansions=author_id,referenced_tweets.id&\
user.fields=username,name,verified,verified_type" \
  -H "Authorization: Bearer $X_BEARER_TOKEN"
```

### Response shape
```json
{
  "data": {
    "id": "1346889436626259968",
    "text": "Post text matching the rule...",
    "author_id": "2244994945",
    "created_at": "2026-04-17T18:40:40.000Z",
    "entities": { "cashtags": [{ "tag": "NVDA" }] },
    "public_metrics": { ... }
  },
  "includes": {
    "users": [{ "id": "2244994945", "username": "handle", "verified": true }]
  },
  "matching_rules": [
    { "id": "120897978112909812", "tag": "example-tag" }
  ]
}
```

---

## Rule management

### Get rules
```bash
curl -X GET "https://api.x.com/2/tweets/search/stream/rules" \
  -H "Authorization: Bearer $X_BEARER_TOKEN"
```

### Add rules (with `dry_run` for validation)
```bash
curl -X POST "https://api.x.com/2/tweets/search/stream/rules?dry_run=true" \
  -H "Authorization: Bearer $X_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "add": [
      {"value": "$NVDA -is:retweet lang:en", "tag": "nvda-cashtag"},
      {"value": "$AMD -is:retweet lang:en", "tag": "amd-cashtag"}
    ]
  }'
```

### Delete rules
By ID:
```bash
curl -X POST "https://api.x.com/2/tweets/search/stream/rules" \
  -H "Authorization: Bearer $X_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"delete": {"ids": ["1165037377523306498"]}}'
```

By value:
```bash
curl -X POST "https://api.x.com/2/tweets/search/stream/rules" \
  -H "Authorization: Bearer $X_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"delete": {"values": ["$NVDA -is:retweet lang:en"]}}'
```

Delete ALL rules (useful during dev):
```bash
curl -X POST "https://api.x.com/2/tweets/search/stream/rules?delete_all=true" \
  -H "Authorization: Bearer $X_BEARER_TOKEN" \
  -H "Content-Type: application/json" -d '{}'
```

---

## Rule-building guide

### Operator categories

**Standalone** (can be used alone):
Keywords, phrases, hashtags, mentions, cashtags, `from:`, `to:`, `retweets_of:`, `url:`, `context:`, `entity:`, `conversation_id:`, `bio:`, `bio_name:`, `bio_location:`, `place:`, `place_country:`, `point_radius:`, `bounding_box:`

**Conjunction-required** (must combine with a standalone):
`is:retweet`, `is:reply`, `is:quote`, `is:verified`, `-is:nullcast`, `has:hashtags`, `has:cashtags`, `has:links`, `has:mentions`, `has:media`, `has:images`, `has:video_link`, `has:geo`, `url_title:`, `url_description:`, `url_contains:`, `sample:`, `lang:`, `followers_count:`, `tweets_count:`, `following_count:`, `listed_count:`, `in_reply_to_tweet_id:`, `retweets_of_tweet_id:`, `source:`

### Boolean logic
| Operator | Syntax | Example |
|----------|--------|---------|
| AND | space | `$NVDA earnings` |
| OR | `OR` | `$NVDA OR $AMD` |
| NOT | `-` | `$NVDA -is:retweet` |
| Group | `()` | `($NVDA OR $AMD) -is:retweet` |

AND binds tighter than OR. Use parentheses when mixing.

**Negation rules:**
- Everything except `sample:` can be negated
- `-is:nullcast` MUST always be negated
- Negated operators cannot stand alone
- Don't negate groups: use `stocks -crypto -nft`, not `stocks -(crypto OR nft)`

### Matching behavior
- **Case insensitive** — `OUT` matches `out`, `Out`
- **Diacritics sensitive** — `café` does NOT match `cafe`
- Quote posts match against both the quoted and quoting text
- Proximity operator: `"earnings beat"~3` matches those words within 3 tokens (max 6)

### Example rule strategies

#### 1. Ticker / cashtag monitoring
```json
{
  "add": [
    {"value": "$NVDA -is:retweet lang:en", "tag": "nvda-cashtag"},
    {"value": "($AMD OR $INTC OR $TSM) -is:retweet lang:en", "tag": "semis-peers"}
  ]
}
```

#### 2. Handle + keyword filter
```json
{
  "add": [
    {
      "value": "from:<handle> (upgrade OR downgrade OR \"price target\" OR reiterate OR initiate)",
      "tag": "rating-actions"
    }
  ]
}
```

#### 3. Context annotations (X-classified finance content)
```json
{
  "add": [
    {"value": "context:131.840791837089779712 -is:retweet lang:en", "tag": "financial-markets-topic"}
  ]
}
```
(131 = Business & finance domain; sub-ID selects topic — look them up in the X docs when needed.)

**Tagging convention:** Tags route posts to the right processor. The `matching_rules` array in each streamed post lists every rule that matched, so your handler can branch on `tag`.

---

## Stream consumption

### Minimal connection
```python
import requests

def connect_stream(params: dict) -> requests.Response:
    resp = requests.get(
        "https://api.x.com/2/tweets/search/stream",
        headers={
            "Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}",
            "User-Agent": "alpha-xtraction/1.0",
        },
        params=params,
        stream=True,
        timeout=20,  # match X's heartbeat interval
    )
    resp.raise_for_status()
    return resp
```

### Heartbeat + parsing
- X sends `\r\n` every 20s as a keep-alive
- If 20s elapse with neither data nor heartbeat, the connection is dead
- Posts arrive as newline-delimited JSON

```python
import json

def process_stream(resp):
    for line in resp.iter_lines():
        if not line:
            continue  # heartbeat
        handle_post(json.loads(line))
```

### Production architecture
```
[Stream reader thread] -> [FIFO queue] -> [Processor worker(s)]
   reads fast,            absorbs spikes    JSON parse, feature
   never blocks           (5–10x normal)    extraction, signals
```

If the client reads too slowly, X's server-side buffer fills and **disconnects you** — buffered posts are lost. Keep the reader thread lean.

### Routing on matching_rules
```python
def handle_post(post):
    tags = [r["tag"] for r in post.get("matching_rules", [])]
    if "rating-actions" in tags:
        handle_rating_action(post)
    elif "nvda-cashtag" in tags:
        handle_ticker_mention(post)
```

---

## Disconnection handling

### Detection
- 20-second silence (no data + no heartbeat)
- In-stream error JSON messages
- Sudden volume drop (buffer-full disconnects may not surface as errors)

### Error types
| Error | Meaning |
|-------|---------|
| `UpstreamOperationalDisconnect` | Server operational disconnect |
| `TooManyConnections` | Exceeded concurrent-connection cap |
| `RuleConfigurationIssue` | Rule set problem |
| `UsageCapped` | Hit usage/rate cap |

### Backoff strategies
| Error class | Strategy | Start | Cap |
|-------------|----------|-------|-----|
| TCP/network | Linear +250ms | 250ms | 16s |
| HTTP 5xx | Exponential x2 | 5s | 320s |
| HTTP 429 | Exponential x2 | 60s | use `x-rate-limit-reset` |

### Rate-limit headers (every response)
- `x-rate-limit-limit`
- `x-rate-limit-remaining`
- `x-rate-limit-reset` (unix timestamp)

### Stream with retry skeleton
```python
import time, json, requests

STREAM_URL = "https://api.x.com/2/tweets/search/stream"

def stream_with_retry(params: dict, on_post):
    backoff = 1
    max_backoff = 320
    while True:
        try:
            resp = requests.get(
                STREAM_URL,
                headers={
                    "Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}",
                    "User-Agent": "alpha-xtraction/1.0",
                },
                params=params, stream=True, timeout=20,
            )
            if resp.status_code == 429:
                reset = int(resp.headers.get("x-rate-limit-reset", 0))
                time.sleep(max(reset - int(time.time()), 60))
                continue
            resp.raise_for_status()
            backoff = 1
            for line in resp.iter_lines():
                if line:
                    on_post(json.loads(line))
        except requests.exceptions.Timeout:
            pass  # heartbeat miss
        except requests.exceptions.ConnectionError:
            time.sleep(min(backoff * 0.25, 16))
            backoff += 1
        except requests.exceptions.HTTPError:
            time.sleep(min(backoff * 5, max_backoff))
            backoff *= 2
```

---

## Recovery options

### Backfill (Enterprise)
`?backfill_minutes=5` on reconnect replays matches from the last N minutes. Posts are NOT deduplicated — dedupe by tweet ID client-side.

### Recovery (Enterprise)
`start_time` / `end_time` to replay a specific window (up to 24h lookback). Max 2 concurrent recovery jobs.

### Search fallback (all tiers)
If disconnected without backfill, use `GET /2/tweets/search/recent` with the same keywords/handles. Operator support differs slightly from the stream — validate rules.

---

## Rate limits (pay-per-use)
| Endpoint | Method | Limit | Window |
|----------|--------|-------|--------|
| `/2/tweets/search/stream` | GET | 1 persistent connection | — |
| `/2/tweets/search/stream/rules` | GET | 450 | 15 min |
| `/2/tweets/search/stream/rules` | POST | 450 | 15 min |
| `/2/tweets/search/stream/rules/counts` | GET | 450 | 15 min |
| `/2/usage/tweets` | GET | 300 | 15 min |

### 429 error body
```json
{ "errors": [{ "code": 88, "message": "Rate limit exceeded" }] }
```

### Helpers
```python
def check_rate_limit(resp) -> dict:
    return {
        "limit": int(resp.headers.get("x-rate-limit-limit", 0)),
        "remaining": int(resp.headers.get("x-rate-limit-remaining", 0)),
        "reset": int(resp.headers.get("x-rate-limit-reset", 0)),
        "reset_in": max(0, int(resp.headers.get("x-rate-limit-reset", 0)) - int(time.time())),
    }
```

---

## Usage / cost monitoring

**`GET /2/usage/tweets`** — essential when running on pay-per-use.

Query params:
| Parameter | Default | Notes |
|-----------|---------|-------|
| `days` | 7 | 1–90 |
| `usage.fields` | all | `cap_reset_day`, `daily_client_app_usage`, `daily_project_usage`, `project_cap`, `project_id`, `project_usage` |

```bash
curl -X GET "https://api.x.com/2/usage/tweets?\
days=7&\
usage.fields=daily_project_usage,project_usage,project_cap,cap_reset_day" \
  -H "Authorization: Bearer $X_BEARER_TOKEN"
```

```python
def get_usage(days: int = 7) -> dict:
    resp = requests.get(
        "https://api.x.com/2/usage/tweets",
        headers={"Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}"},
        params={
            "days": days,
            "usage.fields": "daily_project_usage,project_usage,project_cap,cap_reset_day",
        },
    )
    resp.raise_for_status()
    return resp.json()
```

Instrumentation norms for this project:
- Call `get_usage()` at the start and end of every stream session; log delta
- Emit a daily burn-rate line to logs
- Alert when daily usage crosses a configurable threshold
- ~$0.005/request ≈ $5 per 1,000 posts — size rules accordingly

---

## Common error codes
| Type | HTTP | Notes |
|------|------|-------|
| `invalid-request` | 400 | Bad params / malformed request |
| `not-authorized-for-field` | 403 | Field requires higher access |
| `not-authorized-for-resource` | 403 | Resource not accessible |
| `resource-not-found` | 404 | Rule/resource missing |
| `duplicate-rules` | 409 | Rule already exists |
| `invalid-rules` | 400 | Bad rule syntax |
| `rule-cap` | 400 | Hit the 1,000 rule cap |
| `usage-capped` | 429 | Usage cap reached |
| `streaming-connection` | 503 | Connection issue |
| `operational-disconnect` | 503 | Server-side disconnect |

---

## Rule-management Python helpers

```python
import os, requests

RULES_URL = "https://api.x.com/2/tweets/search/stream/rules"

def _headers():
    return {
        "Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}",
        "Content-Type": "application/json",
    }

def get_rules() -> dict:
    resp = requests.get(RULES_URL, headers=_headers())
    resp.raise_for_status()
    return resp.json()

def add_rules(rules: list[dict], dry_run: bool = False) -> dict:
    params = {"dry_run": "true"} if dry_run else {}
    resp = requests.post(RULES_URL, headers=_headers(), params=params, json={"add": rules})
    resp.raise_for_status()
    return resp.json()

def delete_rules(ids: list[str]) -> dict:
    resp = requests.post(RULES_URL, headers=_headers(), json={"delete": {"ids": ids}})
    resp.raise_for_status()
    return resp.json()

def delete_all_rules() -> dict:
    resp = requests.post(RULES_URL, headers=_headers(), params={"delete_all": "true"}, json={})
    resp.raise_for_status()
    return resp.json()
```
