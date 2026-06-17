# Architecture

The 5-minute tour: how a bookmarked X post becomes either a research note or a
digest entry on disk.

---

## Two pipelines

Both pipelines pull the same private X bookmarks; `mode` (and the `summarize`
command) picks which one `xresearch run` drives. They share the fetch, filters,
and thread-expansion building blocks but diverge after that.

### Investment analysis (`mode: markets`)

Classify each bookmark and, when justified, write a per-post research report
(and optionally an Excel model).

```
  X API
    │
    │  (1) fetch
    ▼
┌─────────────┐
│  x_client   │  OAuth 2.0 PKCE, rate-limit backoff, token refresh
└──────┬──────┘
       │  raw X JSON
       ▼
┌─────────────┐
│ normalizer  │  raw dict -> typed Post (raw_json preserved verbatim)
└──────┬──────┘
       │
       │  (2) persist + dedupe
       ▼
┌─────────────┐
│    store    │  posts / post_processing / classifications / reports / runs
└──────┬──────┘
       │
       │  (3) expand
       ▼
┌─────────────────┐
│ context_expander │  fetch missing parent/quoted posts + reply-chain ancestors
└──────┬──────────┘
       │  ContextPackage (post + parent + thread ancestors + quoted)
       │
       │  (4) classify
       ▼
┌─────────────┐
│ classifier  │  LLM -> Classification (category, tickers, topic, summaries)
└──────┬──────┘
       │  Classification
       │
       │  (5) if write_report: report
       ▼
┌─────────────┐
│  reporter   │  LLM body + markdown shell -> atomic write to disk
└──────┬──────┘
       │  report.md written under reports/<category>/<topic>/<folder>/
       │
       │  (6) optional if needs_model: build + review workbook
       ▼
┌─────────────────┐
│ model_builder   │  LLM-authored notebook -> sandbox execution -> model.xlsx
└──────┬──────────┘
       │
       ▼
┌─────────────────┐
│ model_reviewer  │  LLM critique -> model_review.md -> repair loop (max_model_runs)
└──────┬──────────┘
       │
       │  (7) rebuild index
       ▼
┌─────────────┐
│   indexer   │  reports table + workbook probe -> reports/index.md
└─────────────┘
```

[`runner.py::run_once`](../src/alpha_xtract/runner.py) wires these stages. The
modeling stage is skipped unless `modeling.build_excel_model=true`, the
classifier returns `needs_model=true`, and the category is eligible.

### Summarize / digest (`mode: summarize` or `xresearch summarize`)

Turn the selected bookmarks into a markdown digest instead of per-post reports.
[`summarize_runner.py::run_summarize`](../src/alpha_xtract/summarize_runner.py)
reuses the markets fetch/filters/expander but writes its own output and tracks
state in a standalone JSON file — it never writes the markets store or
`reports/index.md`.

```
  X API
    │  fetch (runner._fetch_all) + --user/--since/--until/--date filters
    ▼
  resolve_retweet            substitute pure-RT wrappers with their originals
    │
    ▼
  dedupe                     skip already-summarized posts (summary_state.json)
    │
    ▼
  TopicFilter   (if topic)   cheap yes/no per bookmark, on its OWN content,
    │                        BEFORE expansion — keep only the matches
    ▼
  select                     newest-first, cap at max_posts (loud if truncated)
    │
    ▼
  context_expander           thread/quote context (if include_threads)
    │
    ▼
  summarizer                 LLM digest -> reports/summaries/<date>__<topic>/
    │                          summary.md (all) | <postid>__<slug>.md (each)
    ▼
  record coverage -> summary_state.json   (drives remove_dupes; no store/index)
```

Full behavior reference: [`summarize.md`](summarize.md).

---

## Module responsibilities

| Module | Owns |
|---|---|
| `cli.py` | Click commands (`auth`, `run`, `backfill`, `rebuild-index`, `validate-config`). |
| `config.py` | Pydantic schema, YAML loader, path resolution against `root`. |
| `models.py` | Canonical types: `Post`, `Classification`, `ReportMetadata`, `ContextPackage`, etc. |
| `x_oauth.py` | PKCE handshake, local callback server, token file persistence (chmod 600). |
| `x_client.py` | Bookmarks pagination, folder lookup, `/tweets?ids=`, 401 refresh, 429 reset-aware backoff. |
| `normalizer.py` | X payload → `Post`. Resolves user expansions, note_tweet, `referenced_tweets`. |
| `context_expander.py` | Fetches missing parent + quoted posts, walks the reply chain above the parent (≤ `MAX_THREAD_DEPTH` ancestors), and stores everything idempotently. Never raises — partial context > no run. |
| `media.py` | Fetches bookmarked-post photos in memory for multimodal classifier/reporter calls. No bytes are persisted. |
| `classifier.py` | LLM JSON classification with bounded retries and output coercion. |
| `reporter.py` | LLM body generation + markdown shell + atomic write. Retries on parse failure. |
| `model_builder/` | Optional notebook builder, validator, sandbox executor, and workbook dump helpers. |
| `model_reviewer.py` | Optional workbook reviewer; writes `model_review.md` and can trigger repair builds (each re-reviewed; bounded by `modeling.max_model_runs`). |
| `indexer.py` | Deterministic rebuild of `reports/index.md` grouped by category / primary topic, with workbook links when present. |
| `runner.py` | Top-level `run_once`, `run_index_only`, modeling orchestration, `RunSummary` aggregator. |
| `manual_markets_runner.py` | Manual markets triage/report path for locally supplied decisions or pasted text. |
| `summarize_runner.py` | `run_summarize` — the digest workflow; reuses the markets fetch/filters/expander. |
| `summarizer.py` | `TopicFilter` (yes/no relevance) + `Summarizer` (digest writer) + `render_document`. |
| `summarize_state.py` | Standalone JSON state tracker for the summarize workflow (not the markets store). |
| `llm/` | `BaseLLM` interface + `openai` / `anthropic` / `gemini` / `claude_code` providers + pricing/usage. |
| `storage/` | `BaseStore` contract + `SqliteStore` (default) + `JsonStore`. |
| `utils/` | `files`, `dates`, `hashing`, `markdown`, `retries`, `front_matter`. |

The full file tree lives in the repo root; this table is the responsibility map.

---

## Invariants worth knowing

These are load-bearing — break them and something downstream breaks.

1. **`Post.raw_json` is preserved verbatim.** Re-parsing is always cheap; downstream consumers read the typed `Post` but the dict is there if you need to re-derive something.
2. **Dedupe is `post_id` only.** Don't invent secondary dedupe keys.
3. **`queued` is not terminal.** `has_processed_post()` returns false for queued rows so a crashed run resumes.
4. **Context expansion never kills the run — and never fails the post.** Any failure while fetching related posts (an `XAPIError`, a transport error, a token-refresh failure, or malformed-data errors during normalize/save) is caught in `_fetch_and_store`; the post continues to classification with whatever context is already on disk rather than being marked `failed`.
5. **Retries live above the LLM client.** `BaseLLM` makes one call; `Classifier`, `Reporter`, and `ModelReviewer` own LLM retry loops where needed. The model builder separately retries notebook execution failures.
6. **The classifier is not the validator.** Pydantic enforces shape; common model-output quirks (trailing commas, wrong category strings) are coerced in `_coerce_classification`. Add new quirks there, not in the `Classification` model.
7. **The index is rebuilt from scratch.** It uses `store.list_reports()` plus a filesystem probe for `model.xlsx` in each report folder.
8. **Report `file_path` is relative to project root.** Indexer computes relative links from `reports/index.md` to each report; changing the leaf folder format breaks existing links until the next rebuild.
9. **Modeling artifacts live on disk, not in the store.** `model.ipynb`, `model.xlsx`, `model.log`, and `model_review.md` sit beside `report.md`.

---

## Where state lives

| State | Where | Lifetime |
|---|---|---|
| OAuth tokens | `data/x_tokens.json` (chmod 600, gitignored) | Rotated on every run. |
| Raw + normalized posts | `posts` table / `posts/*.json` | Forever. |
| Per-post pipeline status | `post_processing` table / `processed_posts.json` | Forever; drives dedupe. |
| Classifications | `classifications` table / `classifications/*.json` | Forever. |
| Report metadata | `reports` table / `reports_index.json` | Forever; drives the index. |
| Report markdown | `reports/<category>/<topic>/<folder>/report.md` | Forever unless you delete it — then it disappears from the next index rebuild. |
| Model notebook | Same report leaf folder, usually `model.ipynb` | Optional; overwritten by successful repair builds (a failed repair restores the prior copy). |
| Excel workbook | Same report leaf folder, usually `model.xlsx` | Optional; linked by the index when present. |
| Model execution log | Same report leaf folder, usually `model.log` | Optional; written when execution emits stderr/stdout or fails. |
| Model review | Same report leaf folder, usually `model_review.md` | Optional; written after a usable reviewer verdict. |
| Daily run summaries | `runs` table / `runs.json` | Forever. |
| Digests (summarize) | `reports/summaries/<date>__<topic>/` | Forever unless deleted; not in the markets store. |
| Summarize coverage | `data/summary_state.json` (gitignored) | Forever; drives `remove_dupes`. |

See [`storage.md`](storage.md) for the markets-store schemas and [`summarize.md`](summarize.md) for the digest state file.

---

## Things that are intentionally not here

- **No downstream thread continuation.** Upstream context (the chain a bookmarked reply descends from) *is* collected — `ContextExpander._walk_ancestors` follows each post's `replied_to` reference hop by hop (capped at `MAX_THREAD_DEPTH`) into `ContextPackage.thread_posts`. But posts *after* the bookmark and sibling replies need the X API recent-search (`conversation_id:X`), a paid tier — out of scope. Noted in [`context_expander.py`](../src/alpha_xtract/context_expander.py).
- **No semantic dedupe.** Two bookmarks of the same thesis produce two reports. By design.
- **No HTML / PDF / email output.** Markdown is the format of record.
- **No safety filter on LLM output.** Reports go straight to disk; git history is the rollback.
- **No persisted media.** Photo bytes and media metadata used for LLM image analysis are in-memory only.
- **No model artifact table.** The index discovers `model.xlsx` from the filesystem.
- **No multi-tenant separation.** Single user, single machine.
