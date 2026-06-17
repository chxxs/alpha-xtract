"""Financial-model reviewer stage.

Reads the builder's notebook + resulting .xlsx + execution log, asks a
senior-reviewer LLM for an honest critique (JSON-shaped), persists the
markdown verdict, and returns a structured result the runner uses to
decide whether to rebuild with `repair_guidance` (bounded by
`modeling.max_model_runs`; every build is reviewed, including the last).

The reviewer never raises on an unhappy verdict — a `"fail"` grade is a
legitimate outcome. It only raises when the LLM stage itself can't be
coerced into a usable response after retries.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.model_builder import BuildResult, dump_xlsx
from alpha_xtract.models import Classification
from alpha_xtract.utils.files import atomic_write_text, read_text
from alpha_xtract.utils.retries import max_attempts_from, with_retries

log = logging.getLogger(__name__)


_VALID_GRADES = {"pass", "needs_rework", "fail"}


class ReviewVerdict(BaseModel):
    """The verdict payload the reviewer asks the LLM for.

    Passed as `response_model` so providers with native structured outputs
    enforce the shape at generation time — `markdown_body` embeds an entire
    markdown document in a JSON string, the most escaping-hostile payload in
    the pipeline. `_coerce_verdict` remains the provider-agnostic backstop.
    """

    grade: Literal["pass", "needs_rework", "fail"]
    needs_rework: bool
    summary: str
    coverage: list[str]
    smart_points: list[str]
    design_flaws: list[str]
    calc_errors: list[str]
    repair_guidance: str
    markdown_body: str


@dataclass
class ReviewResult:
    ok: bool
    grade: str
    needs_rework: bool
    summary: str
    coverage: list[str]
    smart_points: list[str]
    design_flaws: list[str]
    calc_errors: list[str]
    repair_guidance: str
    markdown_body: str
    review_path: Path | None
    # Populated when the reviewer couldn't produce a usable JSON verdict. The
    # runner treats this as a soft failure (keeps the workbook, skips repair).
    error: str | None = None


class ReviewError(RuntimeError):
    ...


class ModelReviewer:
    def __init__(self, llm: BaseLLM, cfg: Config):
        self.llm = llm
        self.cfg = cfg
        if cfg.prompts.review_system is None or cfg.prompts.review_user is None:
            raise ReviewError(
                "modeling.build_excel_model is true but review prompts are not configured"
            )
        # Cache prompt text so a rerun inside the same process doesn't re-hit disk.
        self._system_prompt = read_text(cfg.abs_path(cfg.prompts.review_system))
        self._user_template = read_text(cfg.abs_path(cfg.prompts.review_user))

    # ---------- public -------------------------------------------------------

    def review(
        self,
        *,
        analysis_dir: Path,
        classification: Classification,
        report_body: str,
        build: BuildResult,
    ) -> ReviewResult:
        """Run the reviewer LLM once and persist its verdict."""
        notebook_source = _read_notebook_source(build.notebook_path)
        xlsx_dump = dump_xlsx(build.xlsx_path)
        execution_log = build.execution.log_text

        user = self._render_user_prompt(
            classification=classification,
            report_body=report_body,
            notebook_source=notebook_source,
            xlsx_dump=xlsx_dump,
            execution_log=execution_log,
        )

        max_attempts = max_attempts_from(self.cfg.llm.max_retries)
        try:
            raw = with_retries(
                lambda: self.llm.complete_json(
                    self._system_prompt,
                    user,
                    response_model=ReviewVerdict,
                    web_search=self.cfg.modeling.enable_web_search_for_reviewer,
                ),
                max_attempts=max_attempts,
                exc_types=(Exception,),
                # Wider waits than the default 1-10s: a transient provider/CLI
                # window can outlive three fast back-to-back attempts (seen in
                # production); 5-60s gives the window time to clear.
                wait_min_s=5.0,
                wait_max_s=60.0,
            )
        except Exception as e:
            log.warning("Reviewer LLM failed after %d attempts: %s", max_attempts, e)
            return _failed_review(analysis_dir, self.cfg, error=str(e))

        try:
            verdict = _coerce_verdict(raw)
        except ValueError as e:
            log.warning("Reviewer returned unusable JSON: %s", e)
            return _failed_review(analysis_dir, self.cfg, error=str(e))

        review_path = self._write_review(analysis_dir, verdict["markdown_body"])
        return ReviewResult(
            ok=True,
            grade=verdict["grade"],
            needs_rework=verdict["needs_rework"],
            summary=verdict["summary"],
            coverage=verdict["coverage"],
            smart_points=verdict["smart_points"],
            design_flaws=verdict["design_flaws"],
            calc_errors=verdict["calc_errors"],
            repair_guidance=verdict["repair_guidance"],
            markdown_body=verdict["markdown_body"],
            review_path=review_path,
        )

    # ---------- internals ---------------------------------------------------

    def _render_user_prompt(
        self,
        *,
        classification: Classification,
        report_body: str,
        notebook_source: str,
        xlsx_dump: str,
        execution_log: str,
    ) -> str:
        return self._user_template.format(
            category=classification.category,
            primary_topic=classification.primary_topic(),
            tickers=", ".join(classification.tickers) or "(none)",
            industries=", ".join(classification.industries) or "(none)",
            macro_topics=", ".join(classification.macro_topics) or "(none)",
            event_type=classification.event_type or "(none)",
            report_body=report_body,
            notebook_source=notebook_source,
            xlsx_filename=self.cfg.modeling.xlsx_filename,
            xlsx_dump=xlsx_dump,
            execution_log=execution_log,
        )

    def _write_review(self, analysis_dir: Path, markdown_body: str) -> Path:
        path = analysis_dir / self.cfg.modeling.review_filename
        if path.exists():
            # Keep history: model_review.md always describes the workbook next
            # to it; the prior verdict moves aside (mirrors the report-folder
            # __rN archive convention).
            path.rename(_next_review_archive(path))
        atomic_write_text(path, markdown_body.rstrip() + "\n")
        return path


# ---------- helpers ----------------------------------------------------------


def _next_review_archive(path: Path) -> Path:
    n = 1
    while True:
        candidate = path.with_name(f"{path.stem}__r{n}{path.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def _read_notebook_source(notebook_path: Path) -> str:
    """Concatenate the notebook's cell sources back into a reviewable script.

    We don't need a perfect round-trip — the reviewer just needs to see the
    code the builder produced. Markdown cells are quoted so the boundary is
    obvious.
    """
    if not notebook_path.exists():
        return "(notebook missing)"
    try:
        data = json.loads(notebook_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return f"(failed to read notebook: {e})"
    parts: list[str] = []
    for idx, cell in enumerate(data.get("cells", [])):
        kind = cell.get("cell_type", "?")
        source = cell.get("source", "")
        if isinstance(source, list):
            source = "".join(source)
        header = f"# --- cell {idx} ({kind}) ---"
        if kind == "markdown":
            # Prefix every line so the reviewer sees it's prose, not code.
            body = "\n".join(f"# {line}" for line in source.splitlines())
        else:
            body = source
        parts.append(f"{header}\n{body}")
    return "\n\n".join(parts) if parts else "(empty notebook)"


def _coerce_verdict(raw: dict) -> dict:
    """Validate + normalize the reviewer JSON so the rest of the stage is total.

    Enforces: required keys present, `grade` is in the allowed set,
    `needs_rework` is a bool coherent with `grade`, list fields are lists of
    strings, and markdown_body is non-empty.
    """
    required = {
        "grade",
        "needs_rework",
        "summary",
        "coverage",
        "smart_points",
        "design_flaws",
        "calc_errors",
        "repair_guidance",
        "markdown_body",
    }
    missing = required - raw.keys()
    if missing:
        raise ValueError(f"reviewer response missing keys: {sorted(missing)}")

    grade = str(raw["grade"]).strip().lower()
    if grade not in _VALID_GRADES:
        raise ValueError(f"reviewer grade {grade!r} not in {_VALID_GRADES}")

    # `bool("false") == True` — if the model stringifies its boolean we have
    # to parse it explicitly. Anything that isn't clearly truthy falls to False.
    raw_rework = raw["needs_rework"]
    if isinstance(raw_rework, str):
        needs_rework = raw_rework.strip().lower() in {"true", "yes", "1"}
    else:
        needs_rework = bool(raw_rework)
    # Keep `needs_rework` coherent with `grade` — the prompt says they must
    # match; if they don't, trust the grade since it's more specific.
    if grade == "needs_rework" and not needs_rework:
        needs_rework = True
    if grade != "needs_rework" and needs_rework:
        needs_rework = False

    def _as_str_list(v: object) -> list[str]:
        if v is None:
            return []
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        # Some models return a single string; wrap it.
        s = str(v).strip()
        return [s] if s else []

    markdown_body = str(raw["markdown_body"]).strip()
    if not markdown_body:
        raise ValueError("reviewer markdown_body is empty")

    return {
        "grade": grade,
        "needs_rework": needs_rework,
        "summary": str(raw["summary"]).strip(),
        "coverage": _as_str_list(raw["coverage"]),
        "smart_points": _as_str_list(raw["smart_points"]),
        "design_flaws": _as_str_list(raw["design_flaws"]),
        "calc_errors": _as_str_list(raw["calc_errors"]),
        "repair_guidance": str(raw["repair_guidance"]).strip(),
        "markdown_body": markdown_body,
    }


def _failed_review(analysis_dir: Path, cfg: Config, *, error: str) -> ReviewResult:
    return ReviewResult(
        ok=False,
        grade="fail",
        needs_rework=False,
        summary="Reviewer stage failed — no usable verdict.",
        coverage=[],
        smart_points=[],
        design_flaws=[],
        calc_errors=[],
        repair_guidance="",
        markdown_body="",
        review_path=None,
        error=error,
    )
