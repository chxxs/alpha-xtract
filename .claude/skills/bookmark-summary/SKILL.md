---
name: bookmark-summary
description: Interactive, guided run of the X bookmark summarize/digest workflow (`xresearch summarize`). Use when the user wants a summary review of their bookmarks. The skill first peeks at the user's bookmarks (count + date span + newest samples), then asks how far back to go, which topics to cover, combined-vs-per-post detail, and whether to track state across runs or run one-off — then runs the digest and presents the result in the chat.
---

# Bookmark summary review

A guided wrapper around the project's `summarize` workflow (`xresearch summarize`).
It turns the user's curated X bookmarks into a markdown **digest** and shows the
result back in the chat. The heavy markets pipeline (per-post research reports,
`reports/index.md`, the SQLite store) is **not** touched — see `docs/summarize.md`
for the underlying design.

## When to use
- The user asks to "review / summarize / digest my bookmarks", wants a quick
  read-out of what they've recently saved, or wants a topic-focused digest.
- Do **not** use this for the full classify-and-report pipeline (`xresearch run`)
  or for building Excel models — this is the lightweight digest path only.

## Preconditions (check once, fix loudly)
- Run from the project root `/path/to/alpha-xtract`.
- Use the project venv binary `.venv/bin/xresearch` and config `config/run_config.yaml`.
- OAuth must be done. If the peek (Step 1) fails with a token/`X_CLIENT_ID` error,
  stop and tell the user to run `.venv/bin/xresearch auth --config config/run_config.yaml`
  (or `! .venv/bin/xresearch auth --config config/run_config.yaml` so the browser flow
  runs in their session). Don't try to summarize without working auth.

---

## Step 1 — Peek at the bookmarks first

Before asking anything, do a lightweight read so the user can choose an informed
"how far back". Run this snippet (it performs a **real** X API fetch):

```bash
.venv/bin/python - <<'PY'
from alpha_xtract.config import load_config
from alpha_xtract.x_client import client_from_env
from alpha_xtract.runner import _fetch_all
from alpha_xtract.utils.dates import parse_x_datetime

cfg = load_config("config/run_config.yaml")
client = client_from_env(token_cache_path=cfg.abs_path(cfg.x.token_cache_path))
posts = _fetch_all(cfg, client)  # paginates up to cfg.x.max_pages
print(f"Total bookmarks fetched: {len(posts)} (max_pages={cfg.x.max_pages})")
dated = sorted(
    ((parse_x_datetime(p.created_at), p) for p in posts if p.created_at),
    key=lambda t: t[0],
)
if dated:
    print(f"Date span: {dated[0][0].date()} (oldest) -> {dated[-1][0].date()} (newest)")
print("Newest 10 bookmarks:")
for dt, p in reversed(dated[-10:]):
    txt = " ".join((p.text or "").split())[:100]
    print(f"  {dt.date()} @{p.author.username or p.author.id}: {txt}")
PY
```

Report the count, the date span, and the newest-10 sample to the user.

> **Cost note (tell the user if relevant):** this peek hits the X API, and the
> actual summarize run (Step 3) fetches again — two passes against tight
> bookmark rate limits (180/15m). If that's a concern, they can skip the peek or
> lower `x.max_pages` in config. Bookmarks are private; only the sample lines
> above are surfaced, never logged.

---

## Step 2 — Ask the four questions

Ask all four in a **single `AskUserQuestion` call** (one multi-question prompt).
Map the answers to `xresearch summarize` flags per the table below.

1. **How far back?** — based on the date span from Step 1.
   - A date (e.g. "since June 1") → `--since YYYY-MM-DD` (also offer `--until` / `--date` for a window or single day).
   - A count (e.g. "the latest 20") → `--max-posts N`.
   - "Everything" → no date filter, but set `--max-posts` to cover the count seen
     in the peek. ⚠️ A large *combined* (`--all`) digest can blow the token
     budget — if the count is big and they want everything, recommend `--each`
     or a date/topic narrowing. `max_posts` defaults to 50 and silently caps the
     newest-first selection otherwise.

2. **Any topics to cover?** — free text.
   - A phrase → `--topic "phrase"`. This runs a cheap yes/no relevance pass per
     bookmark (on the bookmark's own text) and keeps only matches before
     summarizing. Quote-only posts may read thin to this filter.
   - Multiple topics → the filter takes **one** phrase. Either combine them into
     one phrase, or run the skill once per topic for clean separation (ask which).
   - "No / everything" → omit `--topic`.

3. **Detail level (granularity)?** — present the two clearly:
   - **Combined digest (`--all`, default)** — one document that synthesizes
     across all selected bookmarks and connects themes. More concise.
   - **One summary per bookmark (`--each`)** — a separate file per bookmark. More
     granular and thorough, but longer total output and more LLM calls.

4. **Track across runs, or one-off?**
   - **Tracked (`--remove-dupes`, default)** — uses the JSON state tracker
     (`data/summary_state.json`) to skip bookmarks already summarized (and known
     same-topic non-matches), so repeated runs only cover what's new.
   - **One-off (`--no-remove-dupes`)** — re-digests everything in scope, ignoring
     what was covered before. (The state file is still updated either way.)

---

## Step 3 — Run the digest

Build the command from the answers (omit a flag to take its default):

```bash
.venv/bin/xresearch summarize --config config/run_config.yaml \
  [--topic "<phrase>"] \
  [--each | --all] \
  [--since YYYY-MM-DD | --until YYYY-MM-DD | --date YYYY-MM-DD | --max-posts N] \
  [--remove-dupes | --no-remove-dupes]
```

Echo the exact command you're about to run. The CLI prints a one-line summary
(`fetched / skipped_dupes / topic_checked / matched / summarized / files`),
followed by `  -> <path>` for each file written, optional `notes:`, and `LLM usage:`.

- If it prints `notes: nothing to summarize` and writes no files, relay that and
  offer to widen the window or re-run with `--no-remove-dupes` (everything in
  scope was already covered, or the topic filter matched nothing).
- If it reports `truncated=...`, tell the user the `max_posts` cap trimmed the
  set (newest-first) and offer to raise `--max-posts` or narrow with `--topic`/dates.

---

## Step 4 — Present the results in chat

Read the file(s) from the `  -> <path>` lines the CLI printed (default output
under `reports/summaries/<date>__<topic-or-"all">/`):

- **Combined (`--all`)** — one `summary.md`. Read it and present the digest body
  in the chat (drop the front-matter shell / "Bookmarks covered" provenance list
  unless asked). Mention the file path.
- **Per-post (`--each`)** — one `<postid>__<slug>.md` per bookmark. Give a short
  indexed list (author + one-line gist + path) and offer to expand any in full,
  rather than pasting everything at once. If there are only a few, show them all.

Close by stating where the files live and the LLM usage line, so the user knows
the run cost.

---

## Flag reference

| Question | Answer shape | Flag |
|---|---|---|
| How far back | date / window / day | `--since` / `--until` / `--date` |
| How far back | count | `--max-posts N` |
| Topics | a phrase | `--topic "..."` (omit for everything) |
| Detail | combined vs per-post | `--all` (default) / `--each` |
| Tracking | tracked vs one-off | `--remove-dupes` (default) / `--no-remove-dupes` |

Shared filter flags also accept `--user <handle>` (repeatable) to restrict to
specific authors. `--date` is mutually exclusive with `--since`/`--until`.
