---
name: markets-run
description: Interactive, guided run of the full X bookmark markets pipeline (`xresearch run` in mode=markets — fetch, classify, per-post research reports, optional Excel models, index rebuild). Use when the user wants to run the markets/research pipeline over their bookmarks. The skill does a pre-flight (config state + bookmark counts, new-vs-already-processed, newest samples), then asks about scope (incremental / date window / authors / backfill), execution mode (full run / dry-run preview / skip-fetch resume), Excel models, and image analysis — then runs the right command and presents the new reports in the chat.
---

# Markets pipeline run

A guided wrapper around the **markets** pipeline: `xresearch run` (and its sibling
`xresearch backfill`). Unlike the lighter `bookmark-summary` digest, this run
classifies every bookmark, writes a per-post markdown research **report** when
justified, optionally builds a sandboxed **Excel model**, persists state to the
markets store (`state.db`), and rebuilds `reports/index.md`. Full design:
`docs/usage.md`, `docs/architecture.md`, `docs/sandboxing.md`.

This is more involved than the summarize digest — read the **edge cases** section
at the bottom; several decisions (modeling, media, mode) are config-level, not
per-run flags.

## When to use
- The user wants to "run the pipeline / do the research run / classify and report
  my bookmarks", or to backfill / resume a run.
- For a quick read-out instead of full reports, use **`bookmark-summary`**.

## Preconditions (check, fix loudly)
- Run from project root `/path/to/alpha-xtract`, using
  `.venv/bin/xresearch` and `config/run_config.yaml`.
- **`mode` must be `markets`.** If config has `mode: summarize`, `xresearch run`
  dispatches to the digest workflow, **not** this pipeline (the pre-flight prints
  the mode — stop and confirm with the user if it isn't `markets`).
- OAuth must be done **unless** the run is `--skip-fetch`. If the pre-flight fetch
  fails on a token/`X_CLIENT_ID` error, stop and have the user run
  `! .venv/bin/xresearch auth --config config/run_config.yaml`.

---

## Step 1 — Pre-flight (config state + bookmark peek)

Run this before asking anything. It prints the run-shaping config, then fetches
bookmarks and reports how many are **new** vs **already processed** (dedupe means
a re-run only touches new/queued posts), plus the newest 10:

```bash
.venv/bin/python - <<'PY'
from alpha_xtract.config import load_config
from alpha_xtract.x_client import client_from_env
from alpha_xtract.runner import _fetch_all
from alpha_xtract.storage import get_store
from alpha_xtract.utils.dates import parse_x_datetime

cfg = load_config("config/run_config.yaml")
print(f"mode={cfg.mode}  llm={cfg.llm.provider}/{cfg.llm.model}")
print(f"modeling.build_excel_model={cfg.modeling.build_excel_model} "
      f"(executor={cfg.modeling.executor}, require_sandbox={cfg.modeling.require_sandbox})  "
      f"media.analyze_images={cfg.media.analyze_images}")
if cfg.mode != "markets":
    print("!! WARNING: mode is not 'markets' — `xresearch run` will run the SUMMARIZE digest, not this pipeline.")
client = client_from_env(
    token_cache_path=cfg.abs_path(cfg.x.token_cache_path),
    include_media=cfg.media.analyze_images,
)
posts = _fetch_all(cfg, client)  # paginates up to cfg.x.max_pages
store = get_store(cfg)
try:
    done = {p.post_id for p in posts if store.has_processed_post(p.post_id)}
finally:
    store.close()
new = len(posts) - len(done)
dated = sorted(
    ((parse_x_datetime(p.created_at), p) for p in posts if p.created_at),
    key=lambda t: t[0],
)
print(f"Bookmarks fetched: {len(posts)}  (~{new} new this run, {len(done)} already processed)")
if dated:
    print(f"Date span: {dated[0][0].date()} (oldest) -> {dated[-1][0].date()} (newest)")
print("Newest 10 (* = already processed):")
for dt, p in reversed(dated[-10:]):
    mark = "*" if p.post_id in done else " "
    txt = " ".join((p.text or "").split())[:90]
    print(f"  {mark} {dt.date()} @{p.author.username or p.author.id}: {txt}")
PY
```

Report mode, LLM, modeling/media state, the new-vs-processed counts, the date
span, and the sample. The "~new" count is **approximate** — pure retweets get
substituted to their original, which may already be processed.

> **Cost note:** this peek hits the X API, and the run re-fetches (two passes vs
> the 180/15m bookmark limit). Also flag the X API **read costs** of a real run —
> see `docs/cost_expectations.md` if present.

---

## Step 2 — Ask the questions

Ask in a **single `AskUserQuestion`** call. Fill the current config value into the
"keep current" options for Q3/Q4 from the pre-flight output.

1. **Scope — which bookmarks to process?**
   - **New only (incremental, default)** — fetch the normal pages; dedupe skips
     already-processed posts. Cheapest, the everyday run.
   - **Date window** — collect `--since` / `--until` (or a single `--date`).
     Filters by tweet `created_at` after fetch. (`--date` is mutually exclusive
     with `--since`/`--until`.)
   - **Specific authors** — collect handles → `--user <h>` (repeatable). Combinable
     with a date window.
   - **Full backfill** — uses `xresearch backfill --days N` (forces a full
     paginated scan, `max_pages≥25`) when bookmarks span more than
     `max_pages×100`. Dedupe still applies, so it re-scans but only processes new.

2. **Execution mode — how much work / cost?**
   - **Full run (default)** — classify + write reports (+ models if on). Spends LLM.
   - **Dry-run preview (`--dry-run`)** — fetch + persist posts, **no LLM calls**
     (free). Use to preview volume before spending; a later `--skip-fetch` run then
     does the LLM pass on the stored posts without re-fetching.
   - **Resume / offline (`--skip-fetch`)** — process only what's already stored
     (no X API). Use to resume a crashed run or to run the LLM pass after a dry-run.

3. **Excel models?** — current config: `build_excel_model=<value>`.
   - **Keep current** (recommended).
   - **Turn on** — build a sandboxed Excel model where the classifier flags a post
     `needs_model`. Requires `bwrap` (present check below) + model prompts; costs
     extra LLM calls (builder + reviewer + repair). Persistent config edit.
   - **Turn off** — markdown reports only.

4. **Image analysis?** — current config: `analyze_images=<value>`.
   - **Keep current** (recommended).
   - **Turn on** — analyze photos on the bookmarked/context posts (extra CDN
     bandwidth; videos are never analyzed). Persistent config edit.
   - **Turn off** — text-only.

---

## Step 3 — Apply config changes (only if Q3/Q4 differ from current)

`build_excel_model` / `analyze_images` are **config keys, not CLI flags**. If the
user kept the current values, skip this step. If they asked to change one:

1. Tell the user this is a **persistent** edit to `config/run_config.yaml` (offer to
   set it back after the run if they wanted a one-off).
2. Edit the key in `config/run_config.yaml`.
3. If turning modeling **on**, confirm `bwrap` is available
   (`command -v bwrap`) — with `require_sandbox=true`, a missing `bwrap` makes the
   modeling stage a hard skip (no models, logged), so warn rather than promise models.
4. Validate before running: `.venv/bin/xresearch validate-config --config config/run_config.yaml`
   (turning modeling on requires the model prompts to be set — validation catches it).

---

## Step 4 — Run

Drop a marker (used in Step 5 to find new reports), then run the command the
answers imply. Echo the exact command first.

```bash
touch /tmp/markets_run.marker

# Incremental / date / author run:
.venv/bin/xresearch run --config config/run_config.yaml \
  [--dry-run | --skip-fetch] \
  [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--date YYYY-MM-DD] \
  [--user handle ...]

# Full backfill instead:
.venv/bin/xresearch backfill --config config/run_config.yaml --days N [filters...]
```

The CLI prints one line — `fetched / new / classified / reported / skipped /
failed` — plus an `LLM usage:` line. Note: `--dry-run` shows `classified=0
reported=0` (no LLM); `--dry-run` + `--skip-fetch` together do nothing useful.

---

## Step 5 — Present results

- **Dry-run:** no reports are written. Relay the fetched/new counts and explain
  the next step (`--skip-fetch` run to classify + report the now-stored posts).
- **Full / backfill run:** list the reports written this run, then read + present them:

```bash
find reports -name 'report.md' -newer /tmp/markets_run.marker 2>/dev/null
# Excel models / reviews land next to a report.md in the same leaf folder:
find reports \( -name 'model.xlsx' -o -name 'model_review.md' \) -newer /tmp/markets_run.marker 2>/dev/null
```

For each new `report.md`: read it and present the title + 2-3 line gist + path;
offer to show full bodies on request rather than pasting everything. Note any
`model.xlsx` (+ `model_review.md` grade) that was built. Point to the regenerated
`reports/index.md` for the full grouped directory, and relay the `LLM usage:` line
so the user sees the run cost. If `reported=0` but `new>0`, say why if visible in
the run notes (e.g. everything classified `ignore`).

---

## Decision reference

| Question | Choice | How |
|---|---|---|
| Scope | new only | plain `run` (dedupe skips processed) |
| Scope | date window | `--since` / `--until` / `--date` |
| Scope | authors | `--user <handle>` (repeatable) |
| Scope | full backfill | `backfill --days N` |
| Execution | full | `run` |
| Execution | preview, no LLM | `run --dry-run` |
| Execution | resume / offline | `run --skip-fetch` |
| Excel models | on/off | config `modeling.build_excel_model` (+ `bwrap`, validate) |
| Image analysis | on/off | config `media.analyze_images` |

---

## Edge cases (handle these)

- **Wrong mode.** `mode != markets` ⇒ `run` runs the digest. Stop and confirm; do
  not silently produce a summary when the user asked for the markets pipeline.
- **Auth only when fetching.** `--skip-fetch` needs no client; every other path
  needs valid OAuth. A token error in the pre-flight ⇒ run `auth` first.
- **Re-runs are safe + cheap.** Dedupe (`has_processed_post`) means a re-run only
  processes new/`queued` posts — it won't rewrite existing reports. `queued`
  (crashed mid-run) is **not** terminal, so a plain re-run resumes it.
- **Empty `--skip-fetch`.** If nothing is stored yet, a skip-fetch run processes
  nothing — warn instead of presenting an empty result as success.
- **Backfill is a different command** (`backfill`, not `run --backfill`) and bumps
  `max_pages`; it still dedupes, so it's a re-scan, not a re-report. Warn on cost
  for large windows.
- **Modeling needs the sandbox.** With `require_sandbox=true`, no `bwrap` ⇒ the
  modeling stage is hard-skipped (logged), so reports are written but no models.
  Modeling also only fires when the classifier sets `needs_model` and the category
  is in `modeling.eligible_categories` (empty ⇒ all four). Modeling never raises —
  a model failure won't regress a report.
- **Config edits persist.** Changing modeling/media writes to `run_config.yaml`; say so
  and offer to revert. Always `validate-config` after editing.
- **Don't move report paths.** The indexer computes relative links to each
  `report.md` (and `model.xlsx`); don't rename the folder format or
  `xlsx_filename`, or existing links break until the next rebuild.
- **Privacy.** Bookmarks are private — the pre-flight surfaces only short samples
  to the user and never logs full content.
