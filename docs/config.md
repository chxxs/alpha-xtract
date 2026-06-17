# Configuration reference

Config is split across two files in `config/`, copied from their `.example` versions:

| File | Holds |
|---|---|
| **`run_config.yaml`** | The per-run control panel — the entry file you pass to `--config`. `mode`, `project`, `media`, `classification`, and the `modeling.build_excel_model` on/off switch. |
| **`pipeline_config.yaml`** | The engine, set once and rarely touched. `x`, `storage`, `output`, `llm`, `prompts`, `reporting`, `summarize`, the `modeling` detail knobs, `index`, `runtime`. |

```bash
cp config/run_config.example.yaml config/run_config.yaml
cp config/pipeline_config.example.yaml config/pipeline_config.yaml
xresearch validate-config --config config/run_config.yaml
```

`run_config.yaml` is the entry file; it names the files it pulls in:

```yaml
include:
  - pipeline_config.yaml
```

Includes load first (as the base); the entry file's own keys override them, deep-merged section by section. That's how `modeling` keeps its on/off switch in `run_config.yaml` while its detail knobs sit in `pipeline_config.yaml`. The schema is defined and validated by Pydantic in [`src/alpha_xtract/config.py`](../src/alpha_xtract/config.py) — anything not in the schema is ignored.

**Paths are resolved relative to the project root** (the parent of `config/`). Absolute paths are passed through unchanged.

Each section below is tagged with the file it lives in.

---

## `mode`  — _run_config.yaml_

Top-level scalar selecting which workflow `xresearch run` drives.

| Value | Meaning |
|---|---|
| `markets` (default) | The per-post classify → report pipeline. |
| `summarize` | `run` dispatches to the bookmark-digest workflow (see [`summarize.md`](summarize.md) and the `summarize` section below). |

The explicit `xresearch summarize` command runs the digest regardless of `mode`.

## `project`  — _run_config.yaml_

| Key | Default | Meaning |
|---|---|---|
| `name` | `x-bookmarks-research` | Free-text label, surfaced in run logs and notes. |

## `x`  — _pipeline_config.yaml_

Controls what gets pulled from the X API.

| Key | Default | Meaning |
|---|---|---|
| `use_bookmarks` | `true` | Pull the user's full bookmarks library. |
| `use_folders` | `false` | If true, only pull bookmarks that live inside one of the configured folders. |
| `folder_ids` | `[]` | List of X bookmark folder IDs (numeric strings). |
| `folder_names` | `[]` | Folder names (case-insensitive). Resolved to IDs at fetch time. |
| `max_pages` | `10` | Paginated-page cap per run (100 bookmarks/page). Safety valve vs. rate limits. |
| `token_cache_path` | `data/x_tokens.json` | Where OAuth access + refresh tokens are persisted (chmod 600). |

`use_folders: true` with both `folder_ids` and `folder_names` empty is a validation error.

**Finding your folder IDs / names.** X doesn't show bookmark-folder IDs in the
app. Hit `GET /2/users/:id/bookmarks/folders` with your user-context token to
list them — each entry has the numeric `id` and the display `name`. You can put
either in the config (`folder_names` is resolved to IDs at fetch time). The
[`x-api` skill](../.claude/skills/x-api/SKILL.md) (see its `docs/bookmarks.md`)
covers the auth and the exact request.

## `storage`  — _pipeline_config.yaml_

| Key | Default | Meaning |
|---|---|---|
| `backend` | `sqlite` | `sqlite` (default, fast) or `json` (one-file-per-row for transparency). |
| `sqlite_path` | `data/state.db` | SQLite file path. Uses WAL journaling. |
| `json_dir` | `data/json_state` | Root directory for the JSON backend. |

Backends are interchangeable but not auto-migrating — switching wipes visibility of the old store. See [`storage.md`](storage.md).

## `output`  — _pipeline_config.yaml_

Where reports and the index are written.

| Key | Default | Meaning |
|---|---|---|
| `reports_dir` | `reports` | Root of the generated research folder. |
| `companies_dir` | `reports/companies` | Destination for `company_specific` reports. |
| `industries_dir` | `reports/industries` | Destination for `industry_focused` reports. |
| `macro_dir` | `reports/macro` | Destination for `global_macro` reports. |
| `events_dir` | `reports/events` | Destination for `event_driven` reports. |
| `index_file` | `reports/index.md` | Where the auto-generated index is written. |
| `analysis_folder_format` | `{date}__{slug}__{post_id}` | Per-report leaf-folder template. Tokens: `{date}` (YYYY-MM-DD), `{slug}`, `{post_id}`. |
| `report_filename` | `report.md` | Filename inside each leaf folder. |

A report's full path is `<category_dir>/<primary_topic>/<analysis_folder_format>/<report_filename>`. Changing `analysis_folder_format` breaks relative links in the existing index until the next rebuild.

## `llm`  — _pipeline_config.yaml_

| Key | Default | Meaning |
|---|---|---|
| `provider` | `anthropic` | `openai` \| `anthropic` \| `gemini` \| `claude_code`. |
| `model` | `claude-opus-4-8` | Provider-specific model ID (e.g. `claude-opus-4-8`, `gpt-4o`, `gemini-2.5-pro`). |
| `api_key_env` | `ANTHROPIC_API_KEY` | Env var name that holds the key. Must match what's in `.env`. Ignored by `claude_code`. |
| `temperature` | required | Sampling temperature. No schema default — set it here so the value lives in one place (this file), not duplicated in code. Classification wants determinism; reports want a little breathing room. Ignored by `claude_code`. |
| `max_tokens` | `4000` | Hard cap per LLM call. Reasoning/thinking models (o-series, Gemini 2.5) share this budget with hidden reasoning — keep ≥ 4000. Ignored by `claude_code`. |
| `max_retries` | `2` | Per-stage retry budget on parse failures. Total attempts = `max_retries + 1`. |
| `effort` | unset | `claude_code` only: adaptive-thinking effort per CLI call (`low` \| `medium` \| `high` \| `xhigh` \| `max`). Unset ⇒ CLI default, which is unbounded — long generation calls (model builder) can spend 15+ minutes thinking. Ignored by API providers. |
| `pricing` | `{}` | Optional per-model price overrides for run cost tracking, keyed by model id with `input_usd_per_mtok` / `output_usd_per_mtok` / `cache_read_usd_per_mtok` / `cache_write_usd_per_mtok` (USD per 1M tokens). Merged over the built-in table in `llm/pricing.py` (overrides win), which covers current Claude models and OpenAI's current official lineup (gpt-5.5/-pro, gpt-5.4/-mini/-nano/-pro, gpt-5.3-codex). Delisted OpenAI legacy models (gpt-4o, o3, plain gpt-5, …) and all Gemini models must be added here or their calls report cost as unknown — tokens are still tracked. `claude_code` uses the CLI-reported cost and only falls back to this table. |

LLM-call retries live above the LLM client in the calling stages. The classifier,
reporter, and model reviewer use `llm.max_retries`; the model builder also has
separate notebook execution retries under `modeling.execution_retries`.

**How the stages use it.** A single `llm.provider` / `llm.model` pair drives every
stage. The classifier forces JSON-object output on OpenAI and relies on the system
prompt + a loose parser elsewhere; output quirks are coerced in code, not validated
by the model. Reports are **shell-wrapped** — the LLM produces only the body
markdown, and the reporter adds the front matter, a raw-context appendix, and a
generated-at footer around it.

The `claude_code` provider shells out to the locally-installed, already-logged-in
Claude Code CLI (headless `claude -p`) instead of calling a metered API — usage
bills to the operator's Claude subscription, so no API key is needed. Structured
outputs use the CLI's `--json-schema`; images travel via stream-json input; web
search maps to the built-in WebSearch tool. Every call runs with
`--no-session-persistence` (no transcript of private bookmarks on disk) and
`--strict-mcp-config`, and `ANTHROPIC_API_KEY` is stripped from the subprocess
environment so the CLI can never silently fall back to metered billing. Note the
subscription's usage windows are shared with interactive Claude Code sessions.

## `media`  — _run_config.yaml_

Controls optional image handling for classifier and reporter LLM calls.

| Key | Default | Meaning |
|---|---|---|
| `analyze_images` | `false` | If true, request bookmarked-post photo attachments from X, fetch photo bytes from X's public CDN, and pass them to the classifier/reporter LLM calls in memory. |
| `max_images_per_post` | `4` | Hard cap on photos analyzed per bookmarked post. |

**Behavior.** Only photos are analyzed — videos and animated GIFs are surfaced
as present in the prompt manifest but never downloaded or parsed. Photos are
base64-encoded **in memory** and discarded after the call; nothing is persisted,
so parent/quoted posts reloaded from the store and `--skip-fetch` resumes carry
no images. Scope is the bookmarked post plus context posts fetched *this run*
(parent / thread ancestors / quoted); thread photos follow
`reporting.include_thread_context`. Fetching **fails soft** — a dead image URL is
logged and dropped, never raised — and both the classifier and reporter forward
the images natively (Anthropic `image`/base64, OpenAI `input_image` data-URL,
Gemini `Part.from_bytes`). With `analyze_images: false` the requests, payloads,
and LLM calls are byte-for-byte identical to the text-only pipeline.

### X Articles (long-form)

Distinct from a `note_tweet` (just a >280-char post, folded into the tweet text):
an **X Article** is the separate long-form composer, and its substance arrives in
the tweet's `article` block. The full body flows to the LLM only on freshly-fetched
posts; only the title + a 400-char excerpt are persisted (`article_title` /
`article_excerpt`), and the verbatim `raw_json` is trimmed to that excerpt too, so
the full body never lands in storage (a generated `report.md` does embed the full
body in its raw-context appendix — intended). Non-X links a bookmark points at are
surfaced separately so the model can recognize a bookmark whose value is an outside
article. Article-internal figures are **not** captured — the media path covers a
post's own photo attachments, not an Article's inline images.

## `prompts`  — _pipeline_config.yaml_

File paths to the Markdown prompt files. `report_system`, `report_user`,
`model_system`, and `model_user` are `PromptSet` objects: `default` is required
when the set is used and the four category overrides are optional.

```yaml
prompts:
  classify_system: config/prompts/markets/classify/classify_system.md
  classify_user:   config/prompts/markets/classify/classify_user.md
  report_system:
    default:          config/prompts/markets/report/report_system_default.md
    company_specific: config/prompts/markets/report/report_system_company.md
    industry_focused: config/prompts/markets/report/report_system_industry.md
    global_macro:     config/prompts/markets/report/report_system_macro.md
    event_driven:     config/prompts/markets/report/report_system_event.md
  report_user:
    default:          config/prompts/markets/report/report_user_default.md
    company_specific: config/prompts/markets/report/report_user_company.md
    ...
  model_system:
    default:          config/prompts/markets/model/model_system_default.md
    company_specific: config/prompts/markets/model/model_system_company.md
    ...
  model_user:
    default:          config/prompts/markets/model/model_user_default.md
  review_system: config/prompts/markets/model/review_system_financial_model.md
  review_user:   config/prompts/markets/model/review_user_financial_model.md
```

Missing category user-prompt overrides fall back to `default`. Report and model
system prompts are layered as `default + category-specific` when a category
override exists, and use the default only once when the override is absent.

Model and review prompts are required only when `modeling.build_excel_model=true`.
See [`prompts.md`](prompts.md) for the placeholder contract and customization
workflow.

## `classification`  — _run_config.yaml_

| Key | Default | Meaning |
|---|---|---|
| `allowed_categories` | 5 canonical labels | Whitelist used to coerce model output. Classifications outside this list get forced to `ignore`. |
| `user_guidance` | `""` | Free-text block appended into the classifier user-prompt. Good place to steer category choice without editing prompt files. |

## `reporting`  — _pipeline_config.yaml_

| Key | Default | Meaning |
|---|---|---|
| `include_front_matter` | `true` | YAML front matter at the top of each report. |
| `include_thread_context` | `true` | Include parent/quoted post text in the prompt context. |
| `custom_research_instructions` | `""` | Free-text injected into report user prompts. Use it to steer what reports dig into, such as valuation implications, second-order effects, or open research questions. |
| `include_model_section` | `true` | Passed to report user templates as `yes` / `no`. Only templates that still reference `{include_model_section}` use it. |
| `custom_model_instructions` | `""` | Passed to report user templates that reference it and always passed into the Excel-model notebook builder. Use it to steer workbook design or modeling inputs. |

## `summarize`  — _pipeline_config.yaml_

Settings for the bookmark-digest workflow (`mode: summarize` or
`xresearch summarize`). Full behavior in [`summarize.md`](summarize.md).

| Key | Default | Meaning |
|---|---|---|
| `granularity` | `all` | `all` → one combined digest over the selected bookmarks; `each` → one summary file per bookmark. |
| `topic` | `""` | Blank → summarize everything selected. A phrase → run a lightweight yes/no relevance pass over each bookmark's own text and keep only the matches. |
| `output_dir` | `reports/summaries` | Root for written digests: `<output_dir>/<date>__<topic-or-"all">/`. |
| `state_path` | `data/summary_state.json` | Standalone JSON state tracker (separate from the markets store): which bookmarks were summarized / topic-checked. Drives `remove_dupes`. |
| `remove_dupes` | `true` | Skip bookmarks already summarized (and, with a topic, same-topic known non-matches). `false` → full re-digest every run. |
| `include_threads` | `true` | Expand + include upstream thread/quoted context in the summary prompt (the summarize analog of `reporting.include_thread_context`). |
| `max_posts` | `50` | Hard cap on bookmarks summarized per run (newest first). A loud note fires when the selection is truncated. Caps the expensive summarize stage, not the cheap topic scan. |
| `filter_llm` | unset | Optional cheaper model for the yes/no topic pass — a full provider/model/key block (same shape as `llm`). Unset → reuse the main `llm`. Its usage is merged into the run total. |

Summarize prompts (`prompts.summarize_*`) are required when `mode: summarize`;
the `prompts.topic_filter_*` pair is required only when a topic is set.

## `modeling`  — _`build_excel_model` in run_config.yaml; rest in pipeline_config.yaml_

Controls the optional Excel-model builder and reviewer stage. This stage only
runs after a markdown report is written, and only when the classifier returned
`needs_model=true`.

| Key | Default | Meaning |
|---|---|---|
| `build_excel_model` | `false` | Master switch for the modeling stage. |
| `allowed_libraries` | pandas, numpy, openpyxl, xlsxwriter, matplotlib, yfinance, requests, bs4, datetime, math, json, pathlib | Top-level imports allowed in generated notebooks. Any other import is rejected before execution. |
| `execution_timeout_s` | `120` | Notebook execution timeout in seconds. |
| `memory_limit_mb` | `2048` | Sandbox memory cap. |
| `execution_retries` | `1` | Extra attempts after notebook execution failure. `1` means up to two total execution attempts. |
| `max_model_runs` | `2` | Total builder runs per post, each followed by a review (recommended max 2–3). `1` never iterates; `2` allows one repair pass guided by the review, then a final review — so `model_review.md` always matches `model.xlsx`. Prior verdicts are archived as `model_review__rN.md`; a failed repair build restores the previous workbook/notebook. Replaces `review_repair_attempts` (= runs − 1), which now fails config validation with a rename hint. |
| `enable_web_search_for_builder` | `true` | Enable provider-native web search/grounding for the model-builder LLM call. |
| `enable_web_search_for_reviewer` | `false` | Enable provider-native web search/grounding for the reviewer LLM call. |
| `notebook_filename` | `model.ipynb` | Notebook artifact name in the report leaf folder. |
| `xlsx_filename` | `model.xlsx` | Workbook artifact name in the report leaf folder. The index links this file when present. |
| `log_filename` | `model.log` | Execution log artifact name. |
| `review_filename` | `model_review.md` | Reviewer markdown artifact name. |
| `eligible_categories` | `[]` | Empty means all report categories are eligible. Otherwise list categories such as `[company_specific, event_driven]`. |
| `executor` | `bwrap` | Sandbox backend selector: `bwrap`, `docker`, `nsjail`, or `sandbox-exec`. `bwrap` (Linux, default) and `sandbox-exec` (macOS, lighter / install-free) are implemented; `docker`/`nsjail` are reserved and fail clearly if selected while modeling is enabled. See [docs/sandboxing.md](sandboxing.md). |
| `python_path` | `.venv/bin/python` schema fallback; `.venv-modeling/bin/python` in `pipeline_config.example.yaml` | Python interpreter used by notebook execution. The fallback keeps older configs working; the recommended project setup is a dedicated `.venv-modeling` with Jupyter and modeling libraries installed. Relative paths resolve against the project root at load time. When `build_excel_model` is true, config load fails fast if the interpreter is missing and warns if it points at the app `.venv`. |
| `sandbox_binary` | `bwrap` | Sandbox executable for the `bwrap` backend. Blank disables the sandbox prefix. |
| `sandbox_exec_binary` | `sandbox-exec` | Sandbox executable for the macOS `sandbox-exec` backend (only used when `executor: sandbox-exec`). Blank disables the sandbox prefix. |
| `require_sandbox` | `true` | If true, a missing/unusable sandbox (binary absent, or `sandbox-exec` on a non-macOS host) skips/fails the modeling stage rather than running notebooks unsandboxed. |
| `network_access` | `null` | Whether the sandboxed notebook may reach the network. `null` uses the backend default (`bwrap`: on, for market data; `sandbox-exec`: off). Set `true`/`false` to override. |
| `sandbox_extra_args` | `[]` | Extra arguments appended to the sandbox command. |

Artifacts are written beside the report in the report leaf folder. They are not
stored in the database.

## `index`  — _pipeline_config.yaml_

Controls `reports/index.md` generation.

| Key | Default | Meaning |
|---|---|---|
| `rebuild_on_each_run` | `true` | Rebuild the index at the end of `run_once`. |
| `group_by_category` | `true` | `## Companies` / `## Industries` / etc. If false, one flat date-sorted list. |
| `group_by_primary_topic` | `true` | Under each category, sub-group by ticker / theme (`### NVDA`). |
| `include_summary` | `true` | Render each entry's one-line `summary` as a sub-bullet. |

## `runtime`  — _pipeline_config.yaml_

Logging + CLI-filter state. Most `runtime` keys are set by CLI flags, not the YAML file.

| Key | Default | Meaning |
|---|---|---|
| `log_level` | `INFO` | Python log level. `DEBUG` is chatty but gates raw-post-content logging on by design. |
| `fail_fast` | `false` | Stop the run on the first per-post error. Default `false` so one bad post doesn't kill a run. |
| `dry_run` | `false` | Set by `run --dry-run`: fetch + store, skip LLM. |
| `skip_fetch` | `false` | Set by `run --skip-fetch`: reprocess local state without calling X. |
| `filter_usernames` | `[]` | Set by `--user`. Case-insensitive match against `Post.author.username`. |
| `filter_since` / `filter_until` | `null` | Set by `--since` / `--until`. Inclusive UTC-day bounds on `Post.created_at`. |
| `filter_dates` | `[]` | Set by `--date` (repeatable). Mutually exclusive with since/until. |

These filters are **runtime-only** — they do not affect dedupe and never touch the config file.
