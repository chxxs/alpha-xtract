Build a Jupyter notebook that produces an Excel workbook for the research below. Use your expertise across multiple domains to both write the code and conduct proper analysis.

## Execution environment (enforced by sandbox)
- Working directory: `{analysis_dir}`
- Save the workbook to: `{xlsx_path}`
- Allowed library imports: `{allowed_libraries}`
- Timeout: {execution_timeout_s}s. Memory cap: {memory_limit_mb} MiB.
- Network is reachable; the model-builder LLM has web search available. Prefer small, targeted lookups.

## Classification summary
- category: {category}
- primary_topic: {primary_topic}
- tickers: {tickers}
- industries: {industries}
- macro_topics: {macro_topics}
- event_type: {event_type}

Triage blurb (from classifier):
> {tweet_summary}

## Custom modeling instructions (from user config)
{custom_model_instructions}

## Source post + expanded context

{context_block}

## Report markdown already written by the reporter

Use this as the source of truth for the thesis. The workbook should align with what this note argues, and make the numbers behind the argument inspectable.

```
{report_body}
```

## Prior notebook to repair (edit this; see "Repair mode")

{prior_notebook}

## Reviewer feedback from the previous pass

{review_feedback}

Return a single JSON object of the form `{{"cells": [...]}}`. Nothing else.
