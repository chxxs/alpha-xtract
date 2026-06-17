"""Markdown helpers — YAML front matter, safe link text."""

from __future__ import annotations

from typing import Any

import yaml


def front_matter(data: dict[str, Any]) -> str:
    """Serialize `data` as a YAML front-matter block (delimited by ---)."""
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{body}\n---\n"


def escape_link_text(text: str) -> str:
    """Escape characters that would break a markdown link label."""
    return text.replace("[", "\\[").replace("]", "\\]").replace("\n", " ").strip()
