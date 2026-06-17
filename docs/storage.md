# Storage

alpha-xtract stores data differently for its two workflows. The **markets**
pipeline persists posts, classifications, reports, and run records through a
pluggable `BaseStore`; the **summarize** workflow keeps only a small standalone
JSON state file and treats the markets store purely as a fetch cache. This page
covers both.

---

## Summarize workflow storage

The summarize workflow (`mode: summarize` / `xresearch summarize`) does **not**
write its pipeline state to the markets store. Coverage is tracked in one
standalone JSON file, and the markets store is touched only as a fetch cache.

### `data/summary_state.json` — coverage tracker

A standalone JSON file (path: `summarize.state_path`), written directly by
`SummaryState` and **independent of `storage.backend`** — it is always JSON,
even when the markets store is SQLite. It records, per `post_id`, whether the
post has been summarized and the result of any topic check (`topic_checked` /
`topic` / `topic_match`); together these drive the `remove_dupes` dedupe. Writes
are atomic (tempfile + rename), and a missing or corrupt file starts fresh
(logged).

See the [State tracker](summarize.md#state-tracker) section of `summarize.md`
for the full record schema and the `remove_dupes` rules — this page only places
it in the storage map.

### The markets store as a fetch cache

A summarize run still opens the configured `BaseStore` (via `get_store`, so it
honors `storage.backend`), but uses it **only** as the post cache that
`ContextExpander` already populates: bookmarked posts and their fetched context
are persisted with `save_raw_post`, so the `posts` table/files stay populated and
re-fetches stay idempotent. No `post_processing`, `classifications`, `reports`,
or `runs` rows are written, and `reports/index.md` is never rebuilt — that
bookkeeping is exclusive to the markets workflow below.

---

## Markets workflow storage

Two backends implement the same [`BaseStore`](../src/alpha_xtract/storage/base.py) interface. They hold the same data — pick based on how you want to poke at it.

| | SQLite (default) | JSON |
|---|---|---|
| Config | `storage.backend: sqlite` | `storage.backend: json` |
| Footprint | one `.db` file | a directory tree of `.json` files |
| Inspect | `sqlite3 data/state.db` or [`notebooks/query_all_tables.ipynb`](../notebooks/query_all_tables.ipynb) | `cat data/json_state/posts/<post_id>.json` |
| Concurrency | WAL, safe for parallel reads | single-process only |
| Atomicity | transactions | tempfile + rename |
| Good for | daily production | debugging, diffing, committing state to git |

**Switching backends does not migrate data.** Flipping `backend: sqlite → json` tells the next run to ignore the existing store and start writing the other one. Export/import yourself if you need both in sync.

---

### SQLite schema (`data/state.db`)

Journaling is WAL (`PRAGMA journal_mode=WAL`); foreign keys on. Tables are created by [`SqliteStore._ensure_schema`](../src/alpha_xtract/storage/sqlite_store.py) (`CREATE TABLE IF NOT EXISTS`), then `_migrate` runs on every open to add columns introduced after a DB was first created — each step is idempotent (guarded on `PRAGMA table_info`). Late-added columns (author name/verified/description, `referenced_tweet_ids`, the article and usage/cost fields) have **no backfill**, so old rows read NULL/`[]` until re-saved. The one exception is `retweeted_post_id`, which `_migrate` backfills from `raw_json` so a pre-feature retweet wrapper can still redirect.

For a quick read-only snapshot of every table (row counts, columns, sample rows), open [`notebooks/query_all_tables.ipynb`](../notebooks/query_all_tables.ipynb) — it discovers tables dynamically and uses only the stdlib `sqlite3`, so the five tables below are just today's set.

#### `posts` — one row per unique X post

Primary key: `post_id`. Upserted on every re-fetch so replayed bookmarks stay idempotent.

| Column | Type | Notes |
|---|---|---|
| `post_id` | TEXT PK | X tweet ID (snowflake). The sole dedupe key. |
| `author_id` | TEXT | X user ID. |
| `author_username` | TEXT | `@handle` without the `@`. |
| `author_name` | TEXT | Display name. |
| `author_verified` | INTEGER | 0/1/NULL (bool coerced). |
| `author_description` | TEXT | Author bio. |
| `created_at` | TEXT | ISO-8601 UTC from X. |
| `text` | TEXT | Full-length tweet text (note_tweet expanded when present). |
| `article_title` | TEXT | X Article headline, when the post is long-form. |
| `article_excerpt` | TEXT | First `ARTICLE_EXCERPT_CHARS` (400) of an Article body — the only article body persisted (full body is ephemeral). |
| `raw_json` | TEXT | Verbatim X API response for this tweet. Always re-parsed cheaply. |
| `source_folder` | TEXT | Bookmark folder name if the post came via folder polling. |
| `source_folder_id` | TEXT | Folder ID companion. |
| `quoted_post_id` | TEXT | If this post quotes another, the quoted post's ID. |
| `parent_post_id` | TEXT | If this is a reply, the replied-to ID. |
| `retweeted_post_id` | TEXT | If this is a pure retweet wrapper, the original post's ID (drives RT substitution). |
| `referenced_tweet_ids` | TEXT | JSON array of all `referenced_tweets` IDs. |
| `conversation_id` | TEXT | X thread root ID. Indexed. |
| `inserted_at` | TEXT | When we first stored this row (ISO UTC). |

On `ON CONFLICT(post_id)`: most fields overwrite, but `source_folder` / `source_folder_id` use `COALESCE` so a later folder-free fetch doesn't erase known provenance, and `inserted_at` is preserved from first sight.

#### `post_processing` — per-post pipeline state

Primary key: `post_id`. Drives dedupe and the daily-run summary.

| Column | Type | Notes |
|---|---|---|
| `post_id` | TEXT PK | |
| `status` | TEXT | `queued` / `skipped` / `classified` / `reported` / `failed`. **`queued` is not terminal** — `has_processed_post()` returns false for it so a crashed run can resume. |
| `markets_related` | INTEGER | 0/1/NULL (bool coerced). |
| `write_report` | INTEGER | 0/1/NULL. |
| `category` | TEXT | One of the 5 canonical labels. |
| `primary_topic` | TEXT | Ticker / industry / macro theme / event. |
| `report_slug` | TEXT | Slugified title, used in the report folder name. |
| `last_error` | TEXT | Stringified exception for `status=failed` rows. |
| `processed_at` | TEXT | ISO UTC. |

#### `classifications` — full classifier output

Primary key: `post_id`. One row per (successfully parsed) classification.

| Column | Type | Notes |
|---|---|---|
| `post_id` | TEXT PK | |
| `classification_json` | TEXT NOT NULL | Serialized `Classification` (all fields: tickers, industries, macro_topics, event_type, summaries, report_title/slug, `needs_model`). |

Just two columns — a `created_at` existed once but was dropped (nothing read it) for parity with the JSON backend.

#### `reports` — bookkeeping for generated research notes

Primary key: `report_id`. `post_id` is UNIQUE (one report per post). This table is the sole input to `Indexer.rebuild()`.

| Column | Type | Notes |
|---|---|---|
| `report_id` | TEXT PK | |
| `post_id` | TEXT NOT NULL UNIQUE | Foreign key in spirit (not enforced). |
| `category` | TEXT | Indexed. |
| `primary_topic` | TEXT | Indexed. |
| `title` / `summary` | TEXT | As rendered in the index. |
| `file_path` | TEXT | Path to `report.md` **relative to project root**. |
| `source_folder` | TEXT | Copied through from the post. |
| `created_at` | TEXT | ISO UTC. |

Indexes: `idx_reports_category`, `idx_reports_topic`.

#### `runs` — one row per daily run

Primary key: `run_id`. Both `start_run` and `finish_run` upsert so crash-recovery is safe.

| Column | Type | Notes |
|---|---|---|
| `run_id` | TEXT PK | Typically a UUID generated at `run_once` start. |
| `started_at` / `finished_at` | TEXT | ISO UTC. |
| `status` | TEXT | `running` / `succeeded` / `failed`. |
| `posts_fetched` / `posts_new` / `posts_reported` | INTEGER | Tallies for the run summary. |
| `notes` | TEXT | Free text. |
| `llm_calls` | INTEGER | LLM calls made during the run (retries included). |
| `input_tokens` / `output_tokens` / `cache_read_tokens` / `cache_write_tokens` | INTEGER | Standardized token totals (see `llm/usage.py`; `input_tokens` is uncached input only). |
| `cost_usd` | REAL | Run cost from the pricing table (`llm.pricing` config + built-ins); for `provider=claude_code` it's the CLI-reported API-equivalent figure, not actual spend. NULL on rows that predate usage tracking (no backfill — the usage was never captured). |

---

### JSON layout (`data/json_state/`)

```
data/json_state/
├── posts/
│   └── {post_id}.json              # one Post per file (Pydantic model_dump)
├── classifications/
│   └── {post_id}.json              # one Classification per file
├── reports/
│   └── reports_index.json          # list of ReportMetadata rows
├── processed_posts.json            # {post_id: PostProcessing}
└── runs.json                       # list of RunRecord rows
```

All writes are atomic (tempfile + rename via [`atomic_write_text`](../src/alpha_xtract/utils/files.py)) — you will never see a half-written file. Reads fall back to an empty default on `JSONDecodeError` so a manually mangled file doesn't crash the pipeline (it silently loses state — edit carefully).

**Upsert semantics** for list-shaped files (`reports_index.json`, `runs.json`): filter out any row with the same key (`report_id` / `run_id`), append the new one. Order is not preserved.

---

### Implementation notes

- **`BaseStore` is the contract.** Both backends store the same typed surface at full parity — posts, classifications, reports, processing, and runs round-trip every persisted field. The only field neither persists is `Post.media` (`exclude=True`, ephemeral); an Article's full body is also trimmed to the 400-char excerpt before storage.
- **Dedupe is driven by `post_id` only.** `has_processed_post()` returns false for `status=queued` so interrupted runs resume on the next invocation.
- **`raw_json` is sacred** — always persisted verbatim. Downstream code reads the typed `Post`, not the raw dict, but the dict is there if you ever need to re-derive something.
- **`save_raw_post` is re-save-safe and identical across backends.** Re-saving keeps the first-seen `inserted_at` and never overwrites a known `source_folder` / `source_folder_id` with a context save's `None` (SQLite via `ON CONFLICT`, JSON via read-merge-write). SQLite writes are `INSERT … ON CONFLICT DO UPDATE`; JSON writes are atomic (tempfile + rename) — both safe to call repeatedly.
- **The SQLite store uses `check_same_thread=False`** so a single `SqliteStore` instance is safe to share across threads. The pipeline is single-threaded today; this just removes a foot-gun if that changes.
- **Paths in `ReportMetadata.file_path` are relative to project root.** The indexer resolves them against `cfg.root` and then computes a relative link from `reports/index.md` to each report.
- **Adding a new backend**: subclass `BaseStore`, implement every abstract method, add a branch in [`storage/__init__.py`](../src/alpha_xtract/storage/__init__.py)'s `get_store()`. Tests in [`tests/test_storage.py`](../tests/test_storage.py) are parametrized over backends — plug yours in there to get coverage for free.
