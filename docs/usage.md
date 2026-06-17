# Running the pipeline

Day-to-day operation of the `xresearch` CLI. The CLI drives two workflows over
your bookmarks:

- **Markets research** (`mode: markets`, the default) — fetch → classify →
  per-post report → optional Excel model → rebuild `reports/index.md`. Commands:
  `run`, `backfill`, `manual`, `rebuild-index`.
- **Summarize** (`mode: summarize` / `xresearch summarize`) — turn bookmarks into
  a markdown digest instead of per-post reports. Command: `summarize`. Full
  reference: [`summarize.md`](summarize.md).

A couple of setup/utility commands (`validate-config`, `auth`) and the runtime
author/date filters are shared by both. **Every command takes
`--config config/run_config.yaml`.**

For first-time setup (X developer account, OAuth handshake, LLM provider) see the
root [`SETUP.md`](../SETUP.md); for every config key see [`config.md`](config.md).

## Commands at a glance

| Command | Workflow | What it does |
|---|---|---|
| `xresearch validate-config` | shared | Load + validate your config without touching state. |
| `xresearch auth` | shared | One-time browser OAuth handshake; persists tokens to `data/x_tokens.json`. |
| `xresearch run` | markets¹ | Fetch bookmarks → classify → report → optional model/review → rebuild index. |
| `xresearch backfill --days N` | markets | Like `run`, but forces a deeper paginated scan. `--days` is only a run-note label. |
| `xresearch manual` | markets | Human-in-the-loop run for triaging bookmarks, a single tweet, or pasted text. |
| `xresearch rebuild-index` | markets | Rebuild `reports/index.md` from stored report metadata and any workbook files on disk. |
| `xresearch summarize` | summarize | Summarize bookmarks into a markdown digest (combined or per-post), optionally narrowed to a topic. |

¹ `run` dispatches to the **summarize** workflow when `mode: summarize` — so a
scheduled job flips workflows via config alone.

---

## Shared: setup & runtime filters

### Setup & utility commands

- **`xresearch validate-config`** — load and validate the config; prints the
  project root, storage backend, and resolved LLM provider/model. Non-zero exit
  on error, no state touched.
- **`xresearch auth`** — one-time OAuth 2.0 PKCE handshake; opens the authorize
  URL in a browser and persists tokens to `data/x_tokens.json` (the
  `x.token_cache_path`). Pass `--no-browser` to print the URL instead of
  auto-opening it (headless hosts).

### Filtering by author or date

`run`, `backfill`, `summarize`, and `manual --all` accept filter flags that
narrow the set of posts processed in that invocation. Filters are
**runtime-only** — they don't touch your config and don't change dedupe: any post
that's already been processed stays skipped by the daily runner.

| Flag | Purpose |
|------|---------|
| `-u / --user USERNAME` | Only process tweets from this author (X username, `@` optional, case-insensitive). Repeatable — multiple users are OR'd. |
| `--since YYYY-MM-DD` | Only tweets whose `created_at` is on or after this UTC date. |
| `--until YYYY-MM-DD` | Only tweets whose `created_at` is on or before this UTC date. |
| `--date YYYY-MM-DD` | Only tweets whose `created_at` falls on this UTC date. Repeatable; mutually exclusive with `--since` / `--until`. |

User and date filters are AND-combined (user AND date window). Dates are interpreted as UTC calendar days — `--since` and `--until` are both inclusive.

```bash
# Only posts from a specific author
xresearch run --config config/run_config.yaml --user elonmusk

# Multiple authors
xresearch run --config config/run_config.yaml -u cathiedwood -u chamath

# A single UTC day
xresearch run --config config/run_config.yaml --date 2026-04-20

# A date range (inclusive)
xresearch run --config config/run_config.yaml --since 2026-04-01 --until 2026-04-15

# Combine: only jpmorgan posts from the last week
xresearch run --config config/run_config.yaml -u jpmorgan --since 2026-04-14

# Works the same for backfill, summarize, and manual --all
xresearch backfill --config config/run_config.yaml --days 30 --user federalreserve
xresearch manual --config config/run_config.yaml --user federalreserve
```

Notes:
- Filtering happens **client-side after fetch**. The X bookmarks endpoint has no server-side author or date filter, so these flags trim the fetched set — they don't reduce how many pages we pull.
- Combine with `--skip-fetch` (markets only) to resume queued/failed stored posts for a subset without calling X.
- Tweets with a missing or unparseable `created_at` are dropped when any date filter is active and kept otherwise.

In the synopsis blocks below, `[FILTERS]` is shorthand for
`[-u USER ...] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--date YYYY-MM-DD ...]`.

---

## Markets workflow (`mode: markets`, the default)

The full research pipeline: fetch bookmarks → classify → write a per-post report
when one is justified → optional Excel model + review → rebuild
`reports/index.md`.

### Synopsis

```bash
xresearch run            --config config/run_config.yaml [--dry-run] [--skip-fetch] [FILTERS]
xresearch backfill       --config config/run_config.yaml [--days N] [FILTERS]
xresearch manual         --config config/run_config.yaml [--all | --url URL | --id TWEET_ID | --text] \
                         [--include-done] [-y] [--auto] [classification flags] [FILTERS]
xresearch rebuild-index  --config config/run_config.yaml
```

`backfill` forces a deeper paginated scan (bumps `x.max_pages` to ≥ 25);
`--days` (default 7) is only an advisory label in the run notes — dedupe still
applies at the `post_id` level. `rebuild-index` makes no network calls.

### Run modes: `--dry-run` and `--skip-fetch`

- `--dry-run` — fetch bookmarks and persist raw posts, but **skip all LLM calls**. Costs nothing; the right first smoke test after auth.
- `--skip-fetch` — don't call X at all; resume queued / failed / otherwise unprocessed posts from storage. This is useful after a crashed run or after editing prompts for posts that have not reached a terminal processed state.

`--skip-fetch` is not a blanket "regenerate every old report" switch. Already
reported posts stay skipped. Use `xresearch manual --include-done` when you want
to deliberately revisit completed items.

### Optional Excel modeling

If `modeling.build_excel_model: true` and the classifier returns
`needs_model=true`, a report run continues after `report.md`:

1. The model builder generates and executes `model.ipynb`.
2. The notebook writes `model.xlsx` in the report folder.
3. The reviewer writes `model_review.md` if it returns a usable verdict.
4. While the verdict is `needs_rework=true` and runs remain
   (`modeling.max_model_runs`, default 2), the builder reruns with the
   reviewer's repair guidance; each rebuild is reviewed again, so
   `model_review.md` always matches the shipped `model.xlsx` (prior verdicts
   are archived as `model_review__rN.md`).

The index links `model.xlsx` when it exists. Modeling failures do not undo the
markdown report; the report is the primary artifact.

### Manual runs

`xresearch manual` is the human-in-the-loop path. It still uses the same
context expansion, reporter, optional model builder, and index rebuild, but you
decide whether a candidate should be skipped, classified manually, or handed to
the normal LLM classifier.

Targets:

| Target | Meaning |
|---|---|
| no target / `--all` | Triage new bookmarks. |
| `--include-done` | Include already processed bookmarks in the triage queue. Useful for deliberate regeneration. |
| `--url URL` | Fetch and process one tweet by URL. |
| `--id TWEET_ID` | Fetch and process one tweet by numeric ID. |
| `--text` | Open `$EDITOR` for pasted text; no X fetch. With `-y`, reads text from stdin. |

Decision helpers:

| Flag | Meaning |
|---|---|
| `--auto` | Default each candidate to the normal LLM classifier instead of the manual wizard. |
| `-y / --yes` | Non-interactive mode: use flags/defaults instead of prompting. |
| `--category`, `--tickers`, `--industries`, `--macro-topics`, `--event-type` | Pre-fill or force manual classification fields. |
| `--title` | Report title for manual classification. |
| `--thesis` | Per-post research angle injected into the report prompt. |
| `--report / --no-report` | Force report writing on/off for manual classification. |
| `--model / --no-model` | Force the `needs_model` classification flag on/off. The Excel model still only builds if `modeling.build_excel_model=true`. |
| `--markets-related / --not-markets-related` | Force market relevance on/off. |

Examples:

```bash
# Interactive triage of new bookmarks
xresearch manual --config config/run_config.yaml

# Revisit already processed bookmarks too
xresearch manual --config config/run_config.yaml --include-done

# Process one tweet by URL
xresearch manual --config config/run_config.yaml --url https://x.com/user/status/1234567890

# Non-interactive manual classification
xresearch manual --config config/run_config.yaml --id 1234567890 -y \
  --category company_specific --tickers NVDA --title "NVIDIA AI Capex Read" \
  --report --model

# Pasted text from stdin in non-interactive mode
printf '%s\n' 'NVDA capex read: hyperscalers reaccelerating.' | \
  xresearch manual --config config/run_config.yaml --text -y \
  --category company_specific --tickers NVDA --report
```

When regenerating a report for a post that already has one, the manual runner
archives the prior report folder to a `__rN` sibling before writing the new one.

---

## Summarize workflow (`mode: summarize` / `xresearch summarize`)

`xresearch summarize` is the digest workflow — a lighter sibling of `run` that
turns bookmarks into a markdown summary instead of per-post reports. It reuses
the same LLM config, bookmark fetch, filters, and thread expansion, and writes
under `reports/summaries/` plus a standalone JSON state file
(`data/summary_state.json`). It never touches the markets store or
`reports/index.md`. Full reference: [`summarize.md`](summarize.md).

### Synopsis

```bash
xresearch summarize --config config/run_config.yaml [--each | --all] [--topic "PHRASE"] \
                    [--max-posts N] [--remove-dupes | --no-remove-dupes] [FILTERS]
```

### Flags

| Flag | Meaning |
|---|---|
| `--all` / `--each` | `--all`: one combined digest (default). `--each`: one summary file per bookmark. Overrides `summarize.granularity`. |
| `--topic "PHRASE"` | Keep only bookmarks a lightweight yes/no relevance pass finds related to the phrase, then summarize the matches. Overrides `summarize.topic`. |
| `--max-posts N` | Cap bookmarks summarized this run (newest first, must be ≥ 1); a loud note fires if the selection is truncated. Overrides `summarize.max_posts`. |
| `--remove-dupes` / `--no-remove-dupes` | Skip / re-include bookmarks already summarized (per the state tracker). Overrides `summarize.remove_dupes`. |

The shared author/date filters apply here too — see
[Filtering by author or date](#filtering-by-author-or-date).

### Examples

```bash
# Combined digest of all new bookmarks
xresearch summarize --config config/run_config.yaml

# One summary per bookmark
xresearch summarize --config config/run_config.yaml --each

# Topic-filtered digest (cheap yes/no pass, then summarize the matches)
xresearch summarize --config config/run_config.yaml --topic "AI semiconductors"

# Re-digest a date window, ignoring the dedupe tracker
xresearch summarize --config config/run_config.yaml --since 2026-06-01 --no-remove-dupes
```

Setting `mode: summarize` in `run_config.yaml` makes plain `xresearch run`
dispatch here instead — handy for a scheduled job that should produce digests,
not reports. (`--dry-run` / `--skip-fetch` are markets-only and are ignored, with
a note, under `mode: summarize`.)

---

## Scheduling (cron)

- **Markets:** weekly scheduling via `scripts/run_weekly.sh` is covered
  end-to-end in
  [`SETUP.md` Part 3](../SETUP.md#part-3--scheduling).
- **Summarize:** point cron at `scripts/run_summarize.sh` (the digest sibling of
  `run_weekly.sh`). It calls `xresearch summarize` directly and honors
  `XRESEARCH_SUMMARIZE_TOPIC` / `XRESEARCH_SUMMARIZE_ARGS` env overrides; the JSON
  state tracker keeps each run to bookmarks not already summarized.
