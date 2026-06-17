# Prompt customization

All prompts live as plain Markdown under [`config/prompts/`](../config/prompts),
split by workflow: [`summarize/`](../config/prompts/summarize) holds the digest +
topic-filter prompts, and [`markets/`](../config/prompts/markets) is grouped into
`classify/`, `report/`, and `model/` (the model-builder and model-reviewer
prompts). The pipeline reads them at startup, injects runtime values into **user
prompt** templates via `str.format(...)`, and sends them to the configured LLM.

System prompts set durable rules: schemas, category logic, writing style, and
notebook constraints. User prompts carry per-post runtime context: tweet text,
classification metadata, report markdown, workbook dumps, and configured user
instructions.

---

## Prompt files

| File | Role |
|---|---|
| **`markets/classify/`** | |
| `classify_system.md` | Classifier system prompt. Owns the classification JSON schema and category rules. |
| `classify_user.md` | Classifier user template rendered once per post. |
| **`markets/report/`** | |
| `report_system_default.md` | Base report-writing rules. |
| `report_system_company.md` | Company-specific report specialization. |
| `report_system_industry.md` | Industry-focused report specialization. |
| `report_system_macro.md` | Global-macro report specialization. |
| `report_system_event.md` | Event-driven report specialization. |
| `report_user_default.md` | Default reporter user template. |
| `report_user_company.md` | Company-specific reporter user template. |
| `report_user_industry.md` | Industry-focused reporter user template. |
| `report_user_macro.md` | Global-macro reporter user template. |
| `report_user_event.md` | Event-driven reporter user template. |
| **`markets/model/`** | |
| `model_system_default.md` | Base Excel-model notebook rules and JSON notebook contract. |
| `model_system_company.md` | Company-specific model specialization. |
| `model_system_industry.md` | Industry/sector model specialization. |
| `model_system_macro.md` | Macro model specialization. |
| `model_system_event.md` | Event-driven model specialization. |
| `model_user_default.md` | Model-builder user template rendered for first builds and repair builds. |
| `review_system_financial_model.md` | Model-reviewer system prompt and JSON verdict contract. |
| `review_user_financial_model.md` | Model-reviewer user template rendered after a workbook build. |
| **`summarize/`** | |
| `summarize_system.md` | Digest-writer system prompt (shared by combined + per-post). |
| `summarize_user_all.md` | Combined-digest user template (many bookmarks → one digest). |
| `summarize_user_each.md` | Per-bookmark user template (one summary per bookmark). |
| `topic_filter_system.md` | Topic-filter system prompt. Owns the `{related, reason}` JSON contract. |
| `topic_filter_user.md` | Topic-filter user template rendered once per bookmark when a topic is set. |

Category-specific files are optional. Missing category user prompts fall back to
`*_default.md`. Report and model **system** prompts are layered as described
below.

---

## Composition

Classifier:

```text
classify_system.md
classify_user.md rendered with post context
```

Reporter:

```text
system = report_system_default.md
       + "\n\n"
       + report_system_<category>.md

user   = report_user_<category>.md if configured, else report_user_default.md
```

If a report category system prompt is unset and resolves to `default`, the
default prompt is used once, not duplicated.

Model builder:

```text
system = model_system_default.md
       + "\n\n"
       + model_system_<category>.md

user   = model_user_default.md rendered with report + source context
```

If a model category system prompt is unset and resolves to `default`, the
default prompt is used once, not duplicated.

Model reviewer:

```text
system = review_system_financial_model.md
user   = review_user_financial_model.md rendered with notebook/workbook context
```

Summarize (digest workflow):

```text
topic filter (only when a topic is set):
  system = topic_filter_system.md
  user   = topic_filter_user.md rendered per bookmark -> {related, reason}

digest:
  system = summarize_system.md
  user   = summarize_user_all.md   (granularity: all)  rendered with every selected bookmark
         | summarize_user_each.md  (granularity: each) rendered per bookmark
```

System prompts are not `str.format(...)` templates today. If a system prompt
contains `{placeholder}` text, the model sees that literal text unless Python is
changed to render it.

---

## Placeholder contract

User prompts are rendered with Python `str.format(...)`.

- If a template references a placeholder that Python does not provide, the run
  raises `KeyError`.
- Python ignores provided values that the template does not use. This is why
  `report_user_company.md` can omit `{include_model_section}` and
  `{custom_model_instructions}` even though other report templates still use
  them.
- Adding a new placeholder to a user prompt requires updating the rendering code.

### `classify_user.md`

Rendered by [`Classifier._render_user_prompt`](../src/alpha_xtract/classifier.py).

| Placeholder | Source |
|---|---|
| `{context_block}` | `ContextPackage.to_prompt_block()` — bookmarked post, parent, quoted post, and best-effort thread text. |
| `{user_guidance}` | `cfg.classification.user_guidance`, or `(none)`. |
| `{allowed_categories}` | Comma-joined `cfg.classification.allowed_categories`. |
| `{source_folder}` | Bookmark folder name, or `n/a`. |
| `{author_username}` | Post author handle. |

### `report_user_*.md`

Rendered by [`Reporter._invoke_llm`](../src/alpha_xtract/reporter.py).
Not every report user template uses every value.

| Placeholder | Source |
|---|---|
| `{context_block}` | `ContextPackage.to_prompt_block()` for the bookmarked post and expanded context. |
| `{category}` | Classification category. |
| `{primary_topic}` | Classification grouping label: ticker, industry, macro topic, or event. |
| `{tickers}` | Comma-joined classification tickers, or `(none)`. |
| `{industries}` | Comma-joined industries, or `(none)`. |
| `{macro_topics}` | Comma-joined macro topics, or `(none)`. |
| `{event_type}` | Event label, or `(none)`. |
| `{tweet_summary}` | Summary from the classifier. |
| `{report_title}` | Suggested title from the classifier. |
| `{custom_research_instructions}` | `cfg.reporting.custom_research_instructions`, or `(none)`. |
| `{custom_model_instructions}` | `cfg.reporting.custom_model_instructions`, or `(none)`; only used by templates that still ask for a model/framework section. |
| `{include_model_section}` | `yes` / `no` from `cfg.reporting.include_model_section`; only used by templates that still ask for a model/framework section. |

The reporter writes the model's returned markdown body into a shell with optional
front matter, a title, a raw-context appendix, and a generated-at footer. The
body headings are prompt guidance only; they are not parsed by the code.

### `model_user_default.md`

Rendered by
[`ModelBuilder._render_user_prompt`](../src/alpha_xtract/model_builder/builder.py).
It is used for the first workbook build and for repair builds.

| Placeholder | Source |
|---|---|
| `{analysis_dir}` | Report leaf folder where model artifacts should be written. |
| `{xlsx_path}` | Full path to the target workbook file. |
| `{allowed_libraries}` | Comma-joined `cfg.modeling.allowed_libraries`. |
| `{execution_timeout_s}` | Notebook execution timeout. |
| `{memory_limit_mb}` | Sandbox memory cap. |
| `{category}` | Classification category. |
| `{primary_topic}` | Classification grouping label. |
| `{tickers}` | Comma-joined tickers, or `(none)`. |
| `{industries}` | Comma-joined industries, or `(none)`. |
| `{macro_topics}` | Comma-joined macro topics, or `(none)`. |
| `{event_type}` | Event label, or `(none)`. |
| `{tweet_summary}` | Classifier summary. |
| `{context_block}` | Source post + expanded context. |
| `{report_body}` | Full `report.md` text read back from disk. |
| `{review_feedback}` | `(first pass — no prior feedback)` or reviewer repair guidance. |
| `{custom_model_instructions}` | `cfg.reporting.custom_model_instructions`, or `(none)`. |

### `review_user_financial_model.md`

Rendered by
[`ModelReviewer._render_user_prompt`](../src/alpha_xtract/model_reviewer.py) after
the builder successfully produces a workbook.

| Placeholder | Source |
|---|---|
| `{category}` | Classification category. |
| `{primary_topic}` | Classification grouping label. |
| `{tickers}` | Comma-joined tickers, or `(none)`. |
| `{industries}` | Comma-joined industries, or `(none)`. |
| `{macro_topics}` | Comma-joined macro topics, or `(none)`. |
| `{event_type}` | Event label, or `(none)`. |
| `{report_body}` | Full report markdown the workbook should serve. |
| `{notebook_source}` | Generated notebook cells flattened into reviewable source text. |
| `{xlsx_filename}` | Configured workbook filename. |
| `{xlsx_dump}` | Text serialization of the generated workbook. |
| `{execution_log}` | Notebook execution stdout/stderr. |

### `topic_filter_user.md`

Rendered by [`TopicFilter.is_relevant`](../src/alpha_xtract/summarizer.py), once
per bookmark, only when a topic is active.

| Placeholder | Source |
|---|---|
| `{topic}` | The active topic/keyword phrase (`summarize.topic` or `--topic`). |
| `{post_block}` | Compact pre-expansion view of the bookmark: author, text, X Article excerpt, and linked external sources. |

### `summarize_user_all.md`

Rendered by [`Summarizer.summarize_all`](../src/alpha_xtract/summarizer.py) for
the combined digest (`granularity: all`).

| Placeholder | Source |
|---|---|
| `{topic}` | The active topic, or `(none)`. |
| `{count}` | Number of bookmarks in this digest. |
| `{posts_block}` | Every selected bookmark's `ContextPackage.to_prompt_block()` (thread context per `summarize.include_threads`), concatenated and numbered. |

### `summarize_user_each.md`

Rendered by [`Summarizer.summarize_each`](../src/alpha_xtract/summarizer.py) for
per-bookmark summaries (`granularity: each`).

| Placeholder | Source |
|---|---|
| `{topic}` | The active topic, or `(none)`. |
| `{post_block}` | The single bookmark's `ContextPackage.to_prompt_block()`. |

The summarizer writes the model's returned markdown body into a shell with a
title, optional topic line, a "Bookmarks covered" provenance list, and a
generated-at footer (`render_document`). The body is not section-parsed.

---

## Runtime behavior

### Classifier schema

`classify_system.md` tells the model what JSON shape to return. The code still
validates and normalizes the response in
[`_coerce_classification`](../src/alpha_xtract/classifier.py):

- Forces unknown categories to `ignore`.
- Splits comma-string lists into real lists.
- Uppercases tickers and strips leading `$`.
- Coerces `"true"` / `"false"` strings into booleans.
- Forces non-market posts and non-report posts to `needs_model=false`.

Adding a new classifier field requires updating the `Classification` model in
[`models.py`](../src/alpha_xtract/models.py).

### Report generation

The report LLM receives the bookmarked tweet text, classification metadata,
custom research instructions, and expanded context. Images are attached to the
LLM call when `media.analyze_images=true` and photos were available for the
bookmarked post.

The generated report body is not section-parsed. Downstream code stores report
metadata separately and writes the body to disk.

### Model generation

The model-builder LLM only runs when:

- `cfg.modeling.build_excel_model=true`
- the classifier returned `needs_model=true`
- the category is eligible under `cfg.modeling.eligible_categories`

It sees the full generated `report.md`, source post context, classification
metadata, custom model instructions, and optional reviewer repair guidance. It
returns JSON notebook cells, which are validated, written to `model.ipynb`, and
executed to produce `model.xlsx`.

### Model review

The reviewer LLM reads the full report, generated notebook source, workbook dump,
and execution log. It returns a JSON verdict and a markdown review body. The
markdown body is written to `model_review.md`. While the verdict is
`needs_rework=true` and builder runs remain, the runner rebuilds with the
reviewer's `repair_guidance`, bounded by `modeling.max_model_runs` (default 2).
Every build is reviewed — including the last — so `model_review.md` always
describes the current `model.xlsx`; earlier verdicts are archived as
`model_review__rN.md`.

---

## Customization workflows

**I want a different report structure.**
Edit `report_system_default.md` for global body rules and the category-specific
`report_system_*.md` files for category guidance. The reporter always adds the
outer shell around the returned body.

**I want a different report user context.**
Edit the relevant `report_user_*.md`. You may remove placeholders you do not
want. Adding a new placeholder requires a Python change.

**I want to nudge classification without editing prompts.**
Use `classification.user_guidance` in `run_config.yaml`.

**I want the report to focus on specific research questions.**
Use `reporting.custom_research_instructions`. It is injected into report user
prompts.

**I want to steer workbook construction.**
Use `reporting.custom_model_instructions` or edit `model_system_*.md` /
`model_user_default.md`.

**I want to add a brand-new classification category.**
Update the `Category` literal, allowed categories, report output directory
mapping, prompt config, and any category-specific model/report prompt routing.

---

## Tips

- Prompt edits do not require a database migration.
- Use `--skip-fetch` to reprocess local state without spending X API quota.
- If reports end abruptly, increase `llm.max_tokens`.
- If the report body looks thin but the appendix is rich, the issue is prompt
  behavior rather than retrieval.
