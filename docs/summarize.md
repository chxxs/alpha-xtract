# Summarize workflow

A lighter sibling of the markets pipeline: instead of classifying each bookmark
and writing a per-post research report, it turns the user's bookmarks into a
**markdown digest**. It reuses the same LLM config, bookmark fetch, author/date
filters, and thread expansion as the markets pipeline, and writes plain digests
under `reports/summaries/` plus a small JSON state file — it never touches the
markets store (`state.db`) or `reports/index.md`.

For the day-to-day CLI see [`usage.md`](usage.md); for every config key see
[`config.md`](config.md). This page is the design + behavior reference.

---

## Two ways to run it

The workflow is reachable two ways (the "Both" of the design):

- **`xresearch summarize`** — the explicit command, always runs the digest
  regardless of `mode`. Has override flags (`--topic`, `--each/--all`,
  `--max-posts`, `--remove-dupes/--no-remove-dupes`, plus the shared
  `--user/--since/--until/--date` filters).
- **`xresearch run` with `mode: summarize`** — `run` dispatches to the digest
  workflow, so a scheduled job (cron) switches workflows by editing config
  alone. `--dry-run` / `--skip-fetch` are markets-only and ignored here.

Default `mode` is `markets`, so existing deployments are unaffected.

---

## Granularity and topic

Two independent dimensions, both configurable and overridable per run:

| Dimension | Config | Values | Default |
|---|---|---|---|
| Granularity | `summarize.granularity` (`--each`/`--all`) | `all` (one combined digest) · `each` (one summary per bookmark) | `all` |
| Topic filter | `summarize.topic` (`--topic`) | blank (everything) · a phrase | blank |

So the default-default is: **every new bookmark, one combined digest.**

### Topic filtering (the lightweight yes/no pass)

When a topic is set, every candidate bookmark first goes through a
**`TopicFilter`** — one cheap LLM call returning `{related, reason}` judged on
the bookmark's *own* content (text + article excerpt + linked-source URLs),
**before** thread expansion. Only the matches are expanded and summarized.

- This pre-expansion stance keeps the scan cheap, matching the design intent
  ("classify the bookmark's content, then accumulate the yes tweets and their
  full threads"). The trade-off: a quote-only post whose substance lives in the
  quoted tweet may read thin to the filter.
- Run the filter on a cheaper model than the summary writer via
  `summarize.filter_llm` (a full provider/model/key block). Unset ⇒ it reuses
  the main `llm`. Its token usage is merged into the run's reported total.

---

## Customizing the filter and prompt

The topic filter and the digest prompt are **two independent knobs**, and both
are global by default — there is no built-in "use this prompt only for this
topic." Say you always want to filter for **AI-infrastructure** posts and write
them up with your own prompt. There are two ways to set that up.

### The two knobs

- **The filter** decides *which* bookmarks get summarized:
  - `summarize.topic` (or `--topic`) turns the yes/no relevance pass on. Setting
    it in config makes *every* run filter — that is the "always filter" part, no
    prompt editing required. `--topic` is just a per-run override.
  - `config/prompts/summarize/topic_filter_system.md` (durable rules — how
    inclusive to be, what counts) and `topic_filter_user.md` (rendered per
    bookmark) let you sharpen what "AI infrastructure" *means* — e.g. datacenters,
    GPUs, networking, power and cooling, but not consumer AI apps. Remember the
    filter judges the bookmark's **own** pre-expansion content (text + article
    excerpt + linked-source URLs), not the quoted tweet (see the trade-off above).
- **The prompt** decides *how* the matches are written up:
  `summarize_system.md` (durable voice / structure / emphasis, shared by `all`
  and `each`) and `summarize_user_all.md` / `summarize_user_each.md` (the per-run
  templates).

> **Placeholder contract.** The `summarize_user_*.md` templates are rendered with
> `str.format`, so keep the placeholders they reference — `{topic}`, `{count}`,
> `{posts_block}` (for `all`) and `{topic}`, `{post_block}` (for `each`). A
> referenced placeholder that goes missing raises `KeyError` at runtime; adding a
> brand-new placeholder needs a Python change. System prompts are *not* formatted,
> so literal `{...}` there is shown to the model verbatim. Full contract in
> [`prompts.md`](prompts.md#placeholder-contract).

### Option A — edit the shipped files in place

Simplest when this is the *only* way you summarize.

1. Set the standing topic in `config/pipeline_config.yaml`:
   ```yaml
   summarize:
     topic: "AI infrastructure"
   ```
2. Sharpen `config/prompts/summarize/topic_filter_system.md` to nail down what
   counts as AI infrastructure (and what doesn't).
3. Rewrite `config/prompts/summarize/summarize_system.md` (and the body of the
   `summarize_user_*.md` templates, around the placeholders) to your house style.
4. Run it — `xresearch summarize` now filters for AI infrastructure and writes
   with your prompt on every run.

The catch: these edits are global. The topic and prompt changes apply to *all*
summarize runs (and the `topic_filter_*` edits affect any topic you pass).

### Option B — a separate config preset (reusable, non-destructive)

Better when you want this as one reusable setup that leaves the defaults alone.
The entry config deep-merges over its `include:`s (see [`config.md`](config.md)),
so a small overlay file can repoint the topic and the prompt paths without
touching the shipped ones.

1. Copy the prompts you want to change to new paths, e.g.
   `config/prompts/summarize/ai_infra_system.md` and
   `config/prompts/summarize/ai_infra_topic_filter_system.md`, and edit those.
2. Create `config/ai_infra.yaml` overriding only what changes:
   ```yaml
   include:
     - pipeline_config.yaml

   summarize:
     topic: "AI infrastructure"

   prompts:
     summarize_system: config/prompts/summarize/ai_infra_system.md
     topic_filter_system: config/prompts/summarize/ai_infra_topic_filter_system.md
   ```
   Everything you don't list falls through to `pipeline_config.yaml`.
3. Run with that entry file:
   ```bash
   xresearch summarize --config config/ai_infra.yaml
   ```

Your default `xresearch summarize --config config/run_config.yaml` is unaffected,
and you can keep one preset file per theme.

---

## Pipeline

`run_summarize` (in `summarize_runner.py`) mirrors `manual_markets_runner`'s discipline:
reuse the markets building blocks, leave `runner.py`/`reporter.py` untouched.

1. **Fetch** bookmarks (reuses `runner._fetch_all`) and apply `--user/--since/--until/--date` (`filters.filter_posts`).
2. **Substitute pure retweets** for their originals (`ContextExpander.resolve_retweet`) — a digest of an "RT @x: …" stub is useless, and an RT + a direct bookmark of the same post dedupe to one.
3. **Drop duplicates** per the JSON state tracker (`remove_dupes`).
4. **Topic filter** (if a topic is set): yes/no per bookmark; keep matches, record each verdict.
5. **Select**: sort newest-first and cap at `max_posts`, with a loud truncation note when the selection is trimmed.
6. **Expand** thread/quote context for the selected posts (honoring `summarize.include_threads`) and **write** the digest(s) under `output_dir`.
7. **Record** coverage to the JSON state file (saved in a `finally`, so a crash mid-run doesn't repeat completed work).

The `max_posts` cap is on the **summarized** set (the expensive expand+generate
stage), not the cheap topic scan — the topic filter still reads every bookmark.
Keep the combined call sane by pairing the cap with `--topic`/date filters.

---

## Images

Digests are **multimodal when `media.analyze_images` is on** (the shipped
default is `true`). There is no summarize-specific image switch — the digest
workflow reuses the same `media` block as the markets pipeline, so the same
toggle governs both. With it off, every digest is text-only.

When enabled, during the expand step (pipeline step 6) the photos on each
selected bookmark **and its fetched context** (parent / earlier-thread /
quoted posts) are downloaded in memory via `collect_context_images` and passed
to the summary LLM call:

- **Scope mirrors the markets runners.** Up to `media.max_images_per_post`
  photos per post; thread photos are included only when `summarize.include_threads`
  is on (so image attachments stay aligned with the thread text in the prompt).
  Videos / GIFs and photos whose URL fails to fetch are dropped silently — a
  dead image never fails a digest.
- **`each` granularity** sends each bookmark's own images with its summary.
- **`all` granularity** concatenates every selected bookmark's photos into the
  one combined call, in the same order as the digest blocks. Volume scales with
  the batch (**≤ `max_posts` × `max_images_per_post`** images), so pair a large
  combined digest with `--topic` / `--max-posts` to keep token cost in check.

Photos are fetched fresh each run (never persisted — `Post.media` is ephemeral),
and image-token usage is included in the run's reported total. See the `media`
section of [`config.md`](config.md) for the keys.

---

## Output

```
reports/summaries/<date>__<topic-or-"all">/
  summary.md                       # granularity: all (one combined digest)
  <postid>__<slug>.md              # granularity: each (one per bookmark)
```

Each document is a shell around the LLM body (`summarizer.render_document`): an
H1 title, an optional `> Topic focus:` line, the body, a **Bookmarks covered**
provenance list (author · `post_id` · URL), and a generated-at footer. A
same-day re-run overwrites that day's folder — though with `remove_dupes` on
(the default) there is usually nothing new to write anyway.

---

## State tracker

`data/summary_state.json` (path: `summarize.state_path`) is a standalone JSON
file — **not** the markets store. `SummaryState` (in `summarize_state.py`)
records, per `post_id`:

```json
{
  "version": 1,
  "updated_at": "2026-06-09T14:03:00Z",
  "bookmarks": {
    "1234567890": {
      "summarized_at": "2026-06-09T14:03:00Z",
      "topic_checked": true,
      "topic": "AI semiconductors",
      "topic_match": true
    }
  }
}
```

- `summarized_at` — when the post was last read into a written summary (`null` if only topic-checked, or never touched).
- `topic_checked` / `topic` / `topic_match` — whether a keyword/topic check ran, against which topic, and the yes/no verdict.

### `remove_dupes` rules (default `true`)

- Skip any post already summarized (`summarized_at` set) → "don't read in duplicates."
- With a topic, also skip a post previously checked against the **same** topic that did **not** match (re-checking immutable bookmark text reaches the same verdict — saves the call).
- A post that **matched** the topic but was cut by `max_posts` (`topic_match: true`, `summarized_at: null`) is **not** skipped — it gets reconsidered next run, so the cap never permanently drops a match.
- `remove_dupes: false` → read everything (a full re-digest), still recording state.

A missing or corrupt state file starts fresh (logged); saves are atomic.

---

## What it deliberately does NOT do

- **No markets-store writes.** No `post_processing` / report / run rows. The
  store is used only as the fetch cache `ContextExpander` already populates via
  `save_raw_post`.
- **No `reports/index.md` changes.** Digests live in their own tree.
- **No `--skip-fetch`/offline re-digest.** Every run fetches; `remove_dupes`
  prevents re-work. (Adding offline mode would need a new "list all posts" store
  method — out of scope until asked.)

---

## Examples

```bash
# Combined digest of all new bookmarks (the default)
xresearch summarize --config config/run_config.yaml

# One summary per bookmark
xresearch summarize --config config/run_config.yaml --each

# Topic-filtered digest (lightweight yes/no pass, then summarize the matches)
xresearch summarize --config config/run_config.yaml --topic "AI semiconductors"

# Re-digest a date window, ignoring the dedupe tracker
xresearch summarize --config config/run_config.yaml --since 2026-06-01 --no-remove-dupes

# Scheduled (cron): see scripts/run_summarize.sh
XRESEARCH_SUMMARIZE_TOPIC="AI semiconductors" scripts/run_summarize.sh
```
