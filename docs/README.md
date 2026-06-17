# docs/

Developer-facing documentation for alpha-xtract. The generated research notes live in `reports/`; this folder is for humans editing the codebase.

| File | When to read |
|------|--------------|
| [`usage.md`](usage.md) | You want the day-to-day CLI: commands, run modes, author/date filters. |
| [`summarize.md`](summarize.md) | You want the bookmark-digest workflow: `mode: summarize` / `xresearch summarize`, topic filtering, the JSON state tracker. |
| [`config.md`](config.md) | You want to know what a config key does, or how the run_config / pipeline_config files split. |
| [`storage.md`](storage.md) | You're inspecting `data/state.db`, switching to the JSON backend, or writing a new store. |
| [`architecture.md`](architecture.md) | You want the 5-minute end-to-end tour of both pipelines — how a bookmark becomes a report or a digest. |
| [`prompts.md`](prompts.md) | You want to customize what the LLM sees or how reports are structured. |
| [`sandboxing.md`](sandboxing.md) | You're enabling Excel modeling or planning Docker / nsjail / sandbox-exec executor backends. |
| [`cost_expectations.md`](cost_expectations.md) | You want to know what a run costs: which X API endpoints bill, rate limits, how the context expander grows cost with thread depth, and per-stage LLM cost (incl. modeling). |

For install / first-run / troubleshooting, see the root [`README.md`](../README.md) and [`SETUP.md`](../SETUP.md) — those are user-facing and kept intentionally separate.
