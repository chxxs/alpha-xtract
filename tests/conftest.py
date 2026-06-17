"""Shared pytest fixtures."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from alpha_xtract.config import Config, load_config
from alpha_xtract.models import Author, Post
from alpha_xtract.storage import get_store
from alpha_xtract.storage.base import BaseStore

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def fixture_config_path(tmp_path: Path) -> Path:
    """Copy the example configs + prompts into tmp_path and point at tmp storage.

    Returns the path to the entry file (run_config.yaml); load_config follows its
    `include:` to pipeline_config.yaml in the same dir.
    """
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "data").mkdir()
    (project / "reports").mkdir()
    # Copy prompts verbatim so classifier/reporter can format them.
    shutil.copytree(REPO_ROOT / "config" / "prompts", project / "config" / "prompts")
    # Copy each split example yaml to its live name (run_config.example.yaml ->
    # run_config.yaml, etc.) so the include chain resolves.
    for example in (REPO_ROOT / "config").glob("*.example.yaml"):
        dst = project / "config" / example.name.replace(".example", "")
        dst.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    return project / "config" / "run_config.yaml"


@pytest.fixture
def cfg(fixture_config_path: Path) -> Config:
    return load_config(fixture_config_path)


@pytest.fixture
def sqlite_cfg(cfg: Config) -> Config:
    cfg.storage.backend = "sqlite"
    return cfg


@pytest.fixture
def json_cfg(cfg: Config) -> Config:
    cfg.storage.backend = "json"
    return cfg


@pytest.fixture
def sqlite_store(sqlite_cfg: Config) -> BaseStore:
    store = get_store(sqlite_cfg)
    yield store
    store.close()


@pytest.fixture
def json_store(json_cfg: Config) -> BaseStore:
    store = get_store(json_cfg)
    yield store
    store.close()


@pytest.fixture
def sample_post() -> Post:
    return Post(
        post_id="1892345678901234567",
        author=Author(id="123", username="example_author", name="Example Author"),
        created_at="2026-04-17T08:00:00Z",
        text="Incremental hyperscaler capex suggests NVIDIA demand remains robust.",
        raw_json={"id": "1892345678901234567"},
        conversation_id="1892345678901234567",
        source_folder="semis",
    )


@pytest.fixture
def sample_x_payload() -> dict[str, Any]:
    """Minimal realistic bookmark response (two posts, one quoting another)."""
    return {
        "data": [
            {
                "id": "1001",
                "author_id": "u1",
                "created_at": "2026-04-17T08:00:00.000Z",
                "text": "NVDA capex read: hyperscalers reaccelerating.",
                "conversation_id": "1001",
                "referenced_tweets": [{"type": "quoted", "id": "2002"}],
                "entities": {"cashtags": [{"tag": "NVDA"}]},
                "public_metrics": {"like_count": 100},
            },
            {
                "id": "1002",
                "author_id": "u2",
                "created_at": "2026-04-17T09:00:00.000Z",
                "text": "Anthropic just released a new model.",
                "conversation_id": "1002",
                "public_metrics": {"like_count": 5},
            },
        ],
        "includes": {
            "users": [
                {"id": "u1", "username": "analyst_al", "name": "Analyst Al"},
                {"id": "u2", "username": "ai_news", "name": "AI News"},
            ],
            "tweets": [
                {
                    "id": "2002",
                    "author_id": "u3",
                    "created_at": "2026-04-17T07:30:00.000Z",
                    "text": "Hyperscaler capex guide up.",
                    "conversation_id": "2002",
                }
            ],
        },
        "meta": {"result_count": 2},
    }
