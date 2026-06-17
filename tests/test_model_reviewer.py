"""Tests for the financial-model reviewer stage."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.model_builder import BuildResult, ExecutionResult
from alpha_xtract.model_reviewer import ModelReviewer, ReviewError
from alpha_xtract.model_reviewer import (
    _coerce_verdict,
    _read_notebook_source,
)
from alpha_xtract.models import Classification

# ---------- fixtures ---------------------------------------------------------


class _StubLLM(BaseLLM):
    """Records the last call and returns a canned JSON payload."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.last_system: str | None = None
        self.last_user: str | None = None
        self.last_web_search: bool | None = None
        self.calls = 0

    def complete_json(
        self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None
    ) -> dict[str, Any]:
        self.calls += 1
        self.last_system = system
        self.last_user = user
        self.last_web_search = web_search
        self.last_response_model = response_model
        return self.payload

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        return ""


class _RaisingLLM(BaseLLM):
    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def complete_json(
        self, system: str, user: str, *, response_model=None, web_search: bool = False, images=None
    ) -> dict[str, Any]:
        self.calls += 1
        raise self.exc

    def generate(self, system: str, user: str, *, web_search: bool = False, images=None) -> str:
        return ""


@pytest.fixture
def enabled_cfg(cfg: Config) -> Config:
    cfg.modeling.build_excel_model = True
    # Shorten retries so the raising-LLM test doesn't do 3 attempts.
    cfg.llm.max_retries = 0
    return cfg


def _classification() -> Classification:
    return Classification(
        markets_related=True,
        write_report=True,
        category="company_specific",
        tickers=["NVDA"],
        tweet_summary="NVDA capex read.",
        report_title="NVDA capex read",
        report_slug="nvda-capex-read",
        needs_model=True,
    )


def _write_notebook(path: Path) -> None:
    nb = {
        "cells": [
            {
                "cell_type": "code",
                "source": "import pandas as pd\nXLSX_PATH = 'model.xlsx'",
                "metadata": {},
                "outputs": [],
                "execution_count": None,
            },
            {"cell_type": "markdown", "source": "## Assumptions", "metadata": {}},
            {
                "cell_type": "code",
                "source": "pd.DataFrame({'a':[1]}).to_excel(XLSX_PATH)",
                "metadata": {},
                "outputs": [],
                "execution_count": None,
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    path.write_text(json.dumps(nb), encoding="utf-8")


def _build_result(analysis_dir: Path, ok: bool = True) -> BuildResult:
    notebook_path = analysis_dir / "model.ipynb"
    xlsx_path = analysis_dir / "model.xlsx"
    _write_notebook(notebook_path)
    return BuildResult(
        ok=ok,
        notebook_path=notebook_path,
        xlsx_path=xlsx_path,
        log_path=None,
        execution=ExecutionResult(ok=ok, stdout="ok", stderr=""),
    )


def test_write_review_archives_prior_verdict(enabled_cfg: Config, tmp_path: Path) -> None:
    """model_review.md always describes the workbook next to it; earlier
    verdicts move aside as model_review__rN.md (the report __rN convention)."""
    reviewer = ModelReviewer(_StubLLM(_valid_payload()), enabled_cfg)
    first = reviewer._write_review(tmp_path, "## Verdict 1")
    second = reviewer._write_review(tmp_path, "## Verdict 2")
    third = reviewer._write_review(tmp_path, "## Verdict 3")

    assert first == second == third  # canonical path is stable
    assert (tmp_path / "model_review.md").read_text(encoding="utf-8").startswith("## Verdict 3")
    assert (tmp_path / "model_review__r1.md").read_text(encoding="utf-8").startswith("## Verdict 1")
    assert (tmp_path / "model_review__r2.md").read_text(encoding="utf-8").startswith("## Verdict 2")


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "grade": "pass",
        "needs_rework": False,
        "summary": "Clean DCF with sensible drivers.",
        "coverage": ["Valuation approach (EV/ARR) — COVERED — Valuation sheet"],
        "smart_points": ["Separates inputs from outputs"],
        "design_flaws": [],
        "calc_errors": [],
        "repair_guidance": "",
        "markdown_body": "## Summary\nLooks good.\n",
    }
    base.update(overrides)
    return base


# ---------- _coerce_verdict --------------------------------------------------


def test_coerce_verdict_happy_path():
    out = _coerce_verdict(_valid_payload())
    assert out["grade"] == "pass"
    assert out["needs_rework"] is False
    assert out["smart_points"] == ["Separates inputs from outputs"]


def test_coerce_verdict_missing_key_raises():
    payload = _valid_payload()
    del payload["summary"]
    with pytest.raises(ValueError, match="missing keys"):
        _coerce_verdict(payload)


def test_coerce_verdict_rejects_bad_grade():
    with pytest.raises(ValueError, match="grade"):
        _coerce_verdict(_valid_payload(grade="terrible"))


def test_coerce_verdict_harmonizes_needs_rework_with_grade():
    # grade says needs_rework but the boolean disagrees → force to True
    out = _coerce_verdict(_valid_payload(grade="needs_rework", needs_rework=False))
    assert out["needs_rework"] is True
    # grade says pass but needs_rework True → force to False
    out = _coerce_verdict(_valid_payload(grade="pass", needs_rework=True))
    assert out["needs_rework"] is False


def test_coerce_verdict_coerces_scalar_list_fields():
    out = _coerce_verdict(
        _valid_payload(smart_points="Good sensitivity table", design_flaws=None)
    )
    assert out["smart_points"] == ["Good sensitivity table"]
    assert out["design_flaws"] == []


def test_coerce_verdict_parses_coverage():
    # coverage is a required compliance field, scalar-coerced like the others
    out = _coerce_verdict(_valid_payload(coverage="June 8 unlock — MISSING — not modeled"))
    assert out["coverage"] == ["June 8 unlock — MISSING — not modeled"]
    # a payload missing coverage is rejected like any required key
    payload = _valid_payload()
    del payload["coverage"]
    with pytest.raises(ValueError, match="missing keys"):
        _coerce_verdict(payload)


def test_coerce_verdict_rejects_empty_markdown_body():
    with pytest.raises(ValueError, match="markdown_body"):
        _coerce_verdict(_valid_payload(markdown_body=""))


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("true", True),
        ("True", True),
        ("YES", True),
        ("1", True),
        ("false", False),
        ("False", False),
        ("no", False),
        ("", False),
    ],
)
def test_coerce_verdict_handles_stringified_bool(raw_value, expected):
    # `bool("false") == True` — the naive coercion would flip a model's
    # stringified `"false"` into True and wrongly trigger a repair pass.
    out = _coerce_verdict(
        _valid_payload(
            grade="needs_rework" if expected else "pass",
            needs_rework=raw_value,
        )
    )
    assert out["needs_rework"] is expected


# ---------- _read_notebook_source -------------------------------------------


def test_read_notebook_source_quotes_markdown(tmp_path: Path):
    nb_path = tmp_path / "model.ipynb"
    _write_notebook(nb_path)
    out = _read_notebook_source(nb_path)
    assert "import pandas as pd" in out
    assert "# ## Assumptions" in out  # markdown line prefixed
    assert "cell 0 (code)" in out
    assert "cell 2 (code)" in out


def test_read_notebook_source_missing_file(tmp_path: Path):
    assert "missing" in _read_notebook_source(tmp_path / "nope.ipynb")


def test_read_notebook_source_handles_list_source(tmp_path: Path):
    nb = {
        "cells": [
            {"cell_type": "code", "source": ["line1\n", "line2\n"]},
        ]
    }
    p = tmp_path / "a.ipynb"
    p.write_text(json.dumps(nb), encoding="utf-8")
    out = _read_notebook_source(p)
    assert "line1" in out and "line2" in out


# ---------- ModelReviewer.review --------------------------------------------


def test_review_writes_markdown_and_returns_verdict(
    enabled_cfg: Config, tmp_path: Path
):
    analysis_dir = tmp_path / "analysis"
    analysis_dir.mkdir()
    build = _build_result(analysis_dir)
    llm = _StubLLM(_valid_payload())
    reviewer = ModelReviewer(llm, enabled_cfg)

    result = reviewer.review(
        analysis_dir=analysis_dir,
        classification=_classification(),
        report_body="## Thesis\nBuy NVDA.",
        build=build,
    )

    assert result.ok
    assert result.grade == "pass"
    assert not result.needs_rework
    assert result.review_path is not None
    assert result.review_path.read_text().startswith("## Summary")
    # Respects the config default — reviewer web search is off by default.
    assert llm.last_web_search is False
    # The prompt was actually rendered with the notebook + dump.
    assert "import pandas as pd" in llm.last_user
    # xlsx_dump substring — either the workbook-missing marker (openpyxl
    # installed) or the openpyxl-unavailable marker (CI without the dep).
    assert ("workbook missing" in llm.last_user) or (
        "openpyxl not available" in llm.last_user
    )


def test_review_passes_web_search_flag_when_enabled(
    enabled_cfg: Config, tmp_path: Path
):
    enabled_cfg.modeling.enable_web_search_for_reviewer = True
    analysis_dir = tmp_path / "analysis"
    analysis_dir.mkdir()
    build = _build_result(analysis_dir)
    llm = _StubLLM(_valid_payload())
    reviewer = ModelReviewer(llm, enabled_cfg)

    reviewer.review(
        analysis_dir=analysis_dir,
        classification=_classification(),
        report_body="body",
        build=build,
    )
    assert llm.last_web_search is True


def test_review_soft_fails_on_llm_error(enabled_cfg: Config, tmp_path: Path):
    analysis_dir = tmp_path / "analysis"
    analysis_dir.mkdir()
    build = _build_result(analysis_dir)
    llm = _RaisingLLM(RuntimeError("boom"))
    reviewer = ModelReviewer(llm, enabled_cfg)

    result = reviewer.review(
        analysis_dir=analysis_dir,
        classification=_classification(),
        report_body="body",
        build=build,
    )
    assert not result.ok
    assert result.grade == "fail"
    assert not result.needs_rework
    assert result.review_path is None
    assert "boom" in (result.error or "")


def test_review_soft_fails_on_unusable_json(enabled_cfg: Config, tmp_path: Path):
    analysis_dir = tmp_path / "analysis"
    analysis_dir.mkdir()
    build = _build_result(analysis_dir)
    bad = _valid_payload()
    del bad["calc_errors"]
    reviewer = ModelReviewer(_StubLLM(bad), enabled_cfg)

    result = reviewer.review(
        analysis_dir=analysis_dir,
        classification=_classification(),
        report_body="body",
        build=build,
    )
    assert not result.ok
    assert result.error and "calc_errors" in result.error


def test_review_raises_when_prompts_missing(cfg: Config):
    # Default cfg has review prompts unset — reviewer should refuse to init.
    cfg.prompts.review_system = None
    with pytest.raises(ReviewError):
        ModelReviewer(_StubLLM(_valid_payload()), cfg)


def test_review_requests_structured_verdict(enabled_cfg: Config, tmp_path: Path):
    """The reviewer must pass ReviewVerdict as response_model.

    markdown_body embeds a whole markdown document inside a JSON string — the
    most escaping-hostile payload in the pipeline — so providers with native
    structured outputs must be allowed to enforce the shape.
    """
    from alpha_xtract.model_reviewer import ReviewVerdict

    analysis_dir = tmp_path / "analysis"
    analysis_dir.mkdir()
    llm = _StubLLM(_valid_payload())
    reviewer = ModelReviewer(llm, enabled_cfg)
    result = reviewer.review(
        analysis_dir=analysis_dir,
        classification=_classification(),
        report_body="## Thesis",
        build=_build_result(analysis_dir),
    )
    assert result.ok
    assert llm.last_response_model is ReviewVerdict
    # The pydantic contract mirrors _coerce_verdict's required keys exactly.
    from alpha_xtract.model_reviewer import _coerce_verdict

    verdict = ReviewVerdict.model_validate(_valid_payload())
    assert _coerce_verdict(verdict.model_dump())["grade"] == "pass"
