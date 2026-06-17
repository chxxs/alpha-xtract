---
name: x-api
description: Build and work with the X (Twitter) API v2 — bookmark retrieval (list, folders, add/remove), user timelines, mentions, filtered streams, OAuth 2.0 PKCE authentication and token refresh, rate-limit backoff, and usage/cost monitoring. Use when writing or extending any X API v2 client code, handling auth, or pulling posts for downstream processing.
---

# X API v2 Skill

This skill covers the X (Twitter) API v2 surfaces this project relies on: bookmark retrieval (the primary ingest), user timelines, mentions, filtered streams, OAuth 2.0 PKCE authentication with token refresh, rate-limit backoff, and usage/cost monitoring.

## Primary workflow

Bookmarks are the curated human-in-the-loop input. Everything else (timelines, filtered streams) is an optional ingest surface if you want to widen the funnel before a user bookmarks.

## When to use this skill
- Building or extending the bookmark-ingest pipeline (auth, polling, pagination, dedup)
- Adding optional surfaces: user timelines (specific analyst/CEO handles), mentions, reverse-chronological home feed, or a filtered stream of keywords/cashtags
- Writing X API client code, handling rate limits, OAuth 2.0 PKCE flows, token refresh
- Instrumenting cost / usage monitoring

## Documentation index
Canonical X API docs index: `https://docs.x.com/llms.txt` — fetch when exploring endpoints not covered here.

Skill-local docs:
- `docs/bookmarks.md` — **primary.** List, add, remove, folder-scoped bookmark retrieval for the AI-review pipeline
- `docs/authentication.md` — OAuth 2.0 Bearer, OAuth 2.0 PKCE user context, OAuth 1.0a, token handling
- `docs/timelines.md` — user posts, user mentions, reverse-chronological home timeline
- `docs/filtered-stream.md` — `/2/tweets/search/stream` rules, operators, stream consumption, reconnection logic

## Base URL
```
https://api.x.com/2/
```

## Recommended fields for investment content
When pulling posts for AI review, include:

```
tweet.fields=author_id,created_at,text,entities,public_metrics,referenced_tweets,conversation_id,lang,context_annotations,note_tweet
expansions=author_id,referenced_tweets.id,entities.mentions.username
user.fields=username,name,verified,verified_type,public_metrics,description
```

- `entities` surfaces cashtags, hashtags, URLs, mentions
- `context_annotations` = X's topic classification (the Business & finance domain is useful for filtering)
- `public_metrics` gives impressions/likes/replies (social-signal strength)
- `referenced_tweets` distinguishes originals from replies/quotes/retweets
- `note_tweet` pulls the full text of long (>280 char) posts

## Auth quick reference

| Workflow | Auth method | Notes |
|----------|-------------|-------|
| **Bookmarks (read/write)** | OAuth 2.0 PKCE user context | Scopes: `bookmark.read`, `bookmark.write`, `tweet.read`, `users.read`, `offline.access` |
| Home timeline (reverse_chronological) | OAuth 2.0 PKCE user context | Per-authenticated-user |
| User posts / user mentions | OAuth 2.0 App-Only Bearer | Public data |
| Filtered stream | OAuth 2.0 App-Only Bearer | Public data |

The bookmark-first workflow needs user-context OAuth 2.0 PKCE. Store the access token + refresh token per user; access tokens expire in ~2h.

See `docs/authentication.md` for setup.

## Cost monitoring
Pay-per-use is billable per request/tweet. Instrument `/2/usage/tweets` checks around any batch job or stream session (helper in `docs/filtered-stream.md`).

## Important general rules
- All operators are case-insensitive
- `from:` uses the handle, not the display name or numeric user ID
- A single post matching multiple stream rules is delivered ONCE with all matching rule IDs in `matching_rules`
- Rule tags are immutable — to change a tag, delete and recreate the rule
- Stream rules can be added/removed WITHOUT disconnecting an active stream
- Bookmarks are **private** — only the authenticated user can read their own
- Never commit tokens — load from env or secrets manager

## Integration checklist (any new X API client)
1. [ ] Credentials loaded from `.env`, not hardcoded
2. [ ] `User-Agent` header set to identify the app (helps X diagnose issues)
3. [ ] Usage endpoint wired in and logged per session
4. [ ] Rate-limit headers (`x-rate-limit-remaining`, `x-rate-limit-reset`) checked on every response
5. [ ] Backoff on 429 uses `x-rate-limit-reset`, not a fixed sleep
6. [ ] Tweet / bookmark IDs deduped client-side (pagination overlap, re-bookmarks)
7. [ ] Persist raw JSON before parsing — cheap to re-parse, expensive to re-fetch
8. [ ] OAuth 2.0 refresh tokens rotate — always persist the new one returned by refresh
