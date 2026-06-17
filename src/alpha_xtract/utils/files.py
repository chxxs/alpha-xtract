"""Filesystem helpers: slug generation, atomic writes, safe-path joins."""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path
import contextlib

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_len: int = 64) -> str:
    """Conservative URL/filename-safe slug: lowercase, ASCII-only, dash-separated."""
    if not text:
        return "untitled"
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = _SLUG_RE.sub("-", ascii_text).strip("-")
    if not slug:
        slug = "untitled"
    return slug[:max_len].strip("-") or "untitled"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write `text` to `path` atomically (tmpfile + rename).

    Avoids leaving half-written markdown if the process is killed mid-write.
    """
    ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def read_text(path: Path, encoding: str = "utf-8") -> str:
    with path.open("r", encoding=encoding) as f:
        return f.read()
