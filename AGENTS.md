# alpha-xtract

## What this project does

alpha-xtract handles different ways of turning a user's curated X bookmarks
into LLM-generated research. The LLM reads the bookmarks — with optional image
support and other configuration — and runs them through one of two workflows:

- **Summarize** (`mode: summarize`, or the `xresearch summarize` command) turns
  the selected bookmarks into a markdown **digest** rather than per-post reports,
  with an optional lightweight topic filter. It's the lighter path, decoupled from
  the markets store and report index, and writes under `reports/summaries/`.
- **Markets / financial analysis** (`mode: markets`, the default) classifies each
  bookmark, writes a per-post research report when one is justified, can build a
  sandboxed Excel model alongside it, and rebuilds a grouped `reports/index.md`.

Both pull the same private bookmarks and share the fetch, filter, and
thread-expansion building blocks; `mode` (or the explicit `summarize` command)
picks which one runs. Everything is configured across `config/run_config.yaml`
(the per-run control panel) and `config/pipeline_config.yaml` (the engine) — see
[`docs/config.md`](docs/config.md) for every knob, including image support and the
modeling toggle.

The **skills** make these runnable end-to-end and interactively: `markets-run`
drives the markets pipeline, `bookmark-summary` drives the digest workflow, and
`x-api` covers the underlying X API surface.

## Where to look

| Topic | Doc |
|---|---|
| Architecture, module map, the two pipelines, load-bearing invariants | [`docs/architecture.md`](docs/architecture.md) |
| Every config key + the run_config / pipeline_config split | [`docs/config.md`](docs/config.md) |
| Storage backends + table schemas | [`docs/storage.md`](docs/storage.md) |
| Running the CLI (run / summarize / manual / backfill / rebuild-index) | [`docs/usage.md`](docs/usage.md) |
| Summarize workflow reference | [`docs/summarize.md`](docs/summarize.md) |
| Prompt customization | [`docs/prompts.md`](docs/prompts.md) |
| Model-builder sandboxing | [`docs/sandboxing.md`](docs/sandboxing.md) |
| Cost expectations (X API + LLM) | [`docs/cost_expectations.md`](docs/cost_expectations.md) |
| First-time setup (X dev account, OAuth, LLM provider) | [`SETUP.md`](SETUP.md) |

[`docs/README.md`](docs/README.md) indexes the developer docs.
