"""Pluggable storage backends (SQLite default, JSON optional)."""

from __future__ import annotations

from alpha_xtract.config import Config
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.storage.json_store import JsonStore
from alpha_xtract.storage.sqlite_store import SqliteStore

__all__ = ["BaseStore", "SqliteStore", "JsonStore", "get_store"]


def get_store(cfg: Config) -> BaseStore:
    """Instantiate the configured storage backend."""
    if cfg.storage.backend == "sqlite":
        return SqliteStore(cfg.abs_path(cfg.storage.sqlite_path))
    if cfg.storage.backend == "json":
        return JsonStore(cfg.abs_path(cfg.storage.json_dir))
    raise ValueError(f"Unknown storage backend: {cfg.storage.backend}")
