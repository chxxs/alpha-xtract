Review the model below.

## Context
- category: {category}
- primary_topic: {primary_topic}
- tickers: {tickers}
- industries: {industries}
- macro_topics: {macro_topics}
- event_type: {event_type}

## Report this workbook should serve

```
{report_body}
```

## Notebook source (what the builder generated)

```python
{notebook_source}
```

## Workbook dump (text serialization of {xlsx_filename})

```
{xlsx_dump}
```

## Execution log (stdout / stderr of the notebook run)

```
{execution_log}
```

Return a single JSON object with the schema in the system prompt.
