"""Model builder prompt-composition tests."""

from __future__ import annotations

from typing import Any

import pytest

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.model_builder import ModelBuilder


class _StubLLM(BaseLLM):
    def complete_json(
        self,
        system: str,
        user: str,
        *,
        response_model=None,
        web_search: bool = False,
        images=None,
    ) -> dict[str, Any]:
        return {"cells": []}

    def generate(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        images=None,
    ) -> str:
        return ""


@pytest.mark.parametrize(
    "category",
    ["company_specific", "industry_focused", "global_macro", "event_driven"],
)
def test_model_builder_layers_default_and_category_system_prompts(
    cfg: Config, category: str
) -> None:
    builder = ModelBuilder(_StubLLM(), cfg)
    default_path = cfg.abs_path(cfg.prompts.model_system.default)
    category_path = cfg.abs_path(cfg.prompts.model_system.for_category(category))
    default_system = default_path.read_text(encoding="utf-8").strip()
    category_system = category_path.read_text(encoding="utf-8").strip()

    assert builder._system_prompts[category] == f"{default_system}\n\n{category_system}"


def test_model_builder_uses_default_system_prompt_once_when_category_prompt_unset(
    cfg: Config,
) -> None:
    cfg.prompts.model_system.global_macro = None
    builder = ModelBuilder(_StubLLM(), cfg)
    default_system = cfg.abs_path(
        cfg.prompts.model_system.default
    ).read_text(encoding="utf-8").strip()

    assert builder._system_prompts["global_macro"] == default_system


def test_generate_notebook_cells_passes_notebook_spec_schema(cfg: Config, tmp_path) -> None:
    """The builder must request native structured output (NotebookSpec).

    Schema-less generation bit us in production twice (claude_code provider):
    prompt-enforced JSON came back malformed / with trailing text. Pin the
    response_model so the structured-output path stays wired.
    """
    from alpha_xtract.model_builder.validator import NotebookSpec
    from alpha_xtract.models import Author, Classification, ContextPackage, Post

    class _RecordingLLM(_StubLLM):
        def __init__(self) -> None:
            self.seen_response_model = None

        def complete_json(self, system, user, *, response_model=None, web_search=False, images=None):
            self.seen_response_model = response_model
            return {
                "cells": [
                    {"type": "markdown", "source": "intro"},
                    {"type": "code", "source": "import pandas as pd\nx = 1"},
                ]
            }

    llm = _RecordingLLM()
    builder = ModelBuilder(llm, cfg)
    ctx = ContextPackage(
        post=Post(post_id="1", author=Author(id="a", username="u"), text="tweet")
    )
    cls = Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        report_title="t",
    )
    cells = builder._generate_notebook_cells(
        analysis_dir=tmp_path,
        ctx=ctx,
        classification=cls,
        report_body="body",
        review_feedback="",
    )
    assert llm.seen_response_model is NotebookSpec
    assert cells.code_sources() == ["import pandas as pd\nx = 1"]


def test_cells_to_nbformat_assigns_unique_cell_ids() -> None:
    """nbformat >= 4.5 requires a per-cell id; omitting it lands a
    MissingIDFieldWarning in every model.log today and becomes a hard error
    in future nbformat versions."""
    from alpha_xtract.model_builder.builder import _cells_to_nbformat
    from alpha_xtract.model_builder.validator import validate_cells

    cells = validate_cells(
        {
            "cells": [
                {"type": "markdown", "source": "intro"},
                {"type": "code", "source": "x = 1"},
                {"type": "code", "source": "y = 2"},
            ]
        }
    )
    nb = _cells_to_nbformat(cells)
    ids = [c.get("id") for c in nb["cells"]]
    assert all(ids), "every cell must carry an id"
    assert len(set(ids)) == len(ids), "cell ids must be unique"
