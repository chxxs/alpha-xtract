"""Model builder — turns an LLM-written notebook into an executed .xlsx.

Flow per post flagged `needs_model`:
  1. Render the default + category-appropriate system prompt and user prompt
     (with web search enabled so the builder can look up current market data).
  2. Ask the LLM for a `{"cells": [...]}` JSON payload.
  3. Validate shape + AST-scan every code cell.
  4. Serialize to nbformat v4 and write `model.ipynb` inside the analysis dir.
  5. Execute via the sandboxed executor.
  6. On execution failure: regenerate and re-run, bounded by
     `modeling.execution_retries`. The reviewer feedback carries over, but the
     execution error itself is NOT fed back — the goal is a clean notebook from
     a good prompt, not an error-driven repair loop.
  7. Return a `BuildResult` with the artefact paths + execution log.

Review-driven repairs live in the runner — it calls `build` again with the
prior working notebook + the reviewer's `repair_guidance` for a targeted edit
(see "Repair mode" in the system prompt), not a rebuild from scratch.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.model_builder.executor import ExecutionResult, Executor
from alpha_xtract.model_builder.validator import (
    NotebookCells,
    NotebookSpec,
    ValidationError,
    scan_cells,
    validate_cells,
)
from alpha_xtract.models import Classification, ContextPackage
from alpha_xtract.utils.files import atomic_write_text, read_text

log = logging.getLogger(__name__)


_REPORT_CATEGORIES = (
    "company_specific",
    "industry_focused",
    "global_macro",
    "event_driven",
)


@dataclass
class BuildResult:
    ok: bool
    notebook_path: Path
    xlsx_path: Path
    log_path: Path | None
    execution: ExecutionResult
    # Populated when the build fell through every validation / execution
    # attempt so the caller can log a specific failure reason.
    error: str | None = None


class BuilderError(RuntimeError):
    ...


class ModelBuilder:
    def __init__(self, llm: BaseLLM, cfg: Config):
        self.llm = llm
        self.cfg = cfg
        if cfg.prompts.model_system is None or cfg.prompts.model_user is None:
            raise BuilderError(
                "modeling.build_excel_model is true but model prompts are not configured"
            )
        self._executor = Executor(cfg.modeling)
        # Cache prompt text so retries don't re-read from disk. System prompts
        # layer category-specific guidance on top of the default rules.
        self._system_prompts: dict[str, str] = {}
        default_system_path = cfg.abs_path(cfg.prompts.model_system.default)
        default_system = read_text(default_system_path).strip()
        for category in _REPORT_CATEGORIES:
            category_system_path = cfg.abs_path(
                cfg.prompts.model_system.for_category(category)
            )
            if category_system_path == default_system_path:
                self._system_prompts[category] = default_system
            else:
                category_system = read_text(category_system_path).strip()
                self._system_prompts[category] = f"{default_system}\n\n{category_system}"
        self._user_template = read_text(cfg.abs_path(cfg.prompts.model_user.default))

    # ---------- public -------------------------------------------------------

    def build(
        self,
        *,
        analysis_dir: Path,
        ctx: ContextPackage,
        classification: Classification,
        report_body: str,
        review_feedback: str = "",
        prior_notebook: str = "",
    ) -> BuildResult:
        """Generate + execute the notebook. Retries on execution failure only.

        Review-driven repairs are orchestrated one level up; they call back into
        `build` with `review_feedback` AND `prior_notebook` (the last working
        notebook) populated so the builder edits it rather than rebuilding.
        """
        attempts = max(1, self.cfg.modeling.execution_retries + 1)
        last_result: BuildResult | None = None
        for attempt in range(1, attempts + 1):
            exec_feedback = review_feedback
            if last_result is not None and not last_result.ok:
                exec_feedback = _compose_execution_feedback(review_feedback)
            try:
                notebook_cells = self._generate_notebook_cells(
                    analysis_dir=analysis_dir,
                    ctx=ctx,
                    classification=classification,
                    report_body=report_body,
                    review_feedback=exec_feedback,
                    prior_notebook=prior_notebook,
                )
            except (ValidationError, ValueError, RuntimeError) as e:
                # Can't even build a valid notebook — fail the stage.
                log.warning("Model builder failed to generate notebook: %s", e)
                return _failed_result(analysis_dir, self.cfg, error=str(e))

            notebook_path = self._write_notebook(
                analysis_dir=analysis_dir, cells=notebook_cells
            )
            execution = self._executor.execute(notebook_path, analysis_dir)
            xlsx_path = analysis_dir / self.cfg.modeling.xlsx_filename
            log_path = self._write_log(analysis_dir, execution)
            last_result = BuildResult(
                ok=execution.ok and xlsx_path.exists(),
                notebook_path=notebook_path,
                xlsx_path=xlsx_path,
                log_path=log_path,
                execution=execution,
            )
            if last_result.ok:
                return last_result
            log.info(
                "Notebook execution failed (attempt %d/%d): %s",
                attempt,
                attempts,
                execution.stderr[:500] or execution.stdout[:500] or "no output",
            )
        # All attempts failed — return the last result with the error field
        # populated so the runner can surface it without a second guess.
        if last_result is None:
            return _failed_result(analysis_dir, self.cfg, error="no attempts ran")
        last_result.error = (
            "notebook execution failed after "
            f"{attempts} attempt(s): {last_result.execution.stderr[:300] or 'no stderr'}"
        )
        return last_result

    # ---------- internals ---------------------------------------------------

    def _generate_notebook_cells(
        self,
        *,
        analysis_dir: Path,
        ctx: ContextPackage,
        classification: Classification,
        report_body: str,
        review_feedback: str,
        prior_notebook: str = "",
    ) -> NotebookCells:
        system = self._system_prompts.get(
            classification.category, self._system_prompts["company_specific"]
        )
        user = self._render_user_prompt(
            analysis_dir=analysis_dir,
            ctx=ctx,
            classification=classification,
            report_body=report_body,
            review_feedback=review_feedback,
            prior_notebook=prior_notebook,
        )
        raw = self.llm.complete_json(
            system,
            user,
            response_model=NotebookSpec,
            web_search=self.cfg.modeling.enable_web_search_for_builder,
        )
        cells = validate_cells(raw)
        scan_cells(cells, allowed_libraries=self.cfg.modeling.allowed_libraries)
        return cells

    def _render_user_prompt(
        self,
        *,
        analysis_dir: Path,
        ctx: ContextPackage,
        classification: Classification,
        report_body: str,
        review_feedback: str,
        prior_notebook: str = "",
    ) -> str:
        mdl = self.cfg.modeling
        prior_block = (
            f"```json\n{prior_notebook.strip()}\n```"
            if prior_notebook.strip()
            else "(first pass — building from scratch; no prior notebook to edit)"
        )
        return self._user_template.format(
            analysis_dir=str(analysis_dir),
            xlsx_path=str(analysis_dir / mdl.xlsx_filename),
            allowed_libraries=", ".join(mdl.allowed_libraries),
            execution_timeout_s=mdl.execution_timeout_s,
            memory_limit_mb=mdl.memory_limit_mb,
            category=classification.category,
            primary_topic=classification.primary_topic(),
            tickers=", ".join(classification.tickers) or "(none)",
            industries=", ".join(classification.industries) or "(none)",
            macro_topics=", ".join(classification.macro_topics) or "(none)",
            event_type=classification.event_type or "(none)",
            tweet_summary=classification.tweet_summary,
            context_block=ctx.to_prompt_block(
                include_thread=self.cfg.reporting.include_thread_context
            ),
            report_body=report_body,
            review_feedback=review_feedback.strip() or "(first pass — no prior feedback)",
            prior_notebook=prior_block,
            custom_model_instructions=self.cfg.reporting.custom_model_instructions or "(none)",
        )

    def _write_notebook(self, *, analysis_dir: Path, cells: NotebookCells) -> Path:
        nb_path = analysis_dir / self.cfg.modeling.notebook_filename
        nb_json = _cells_to_nbformat(cells)
        atomic_write_text(nb_path, json.dumps(nb_json, indent=1))
        return nb_path

    def _write_log(self, analysis_dir: Path, execution: ExecutionResult) -> Path | None:
        if execution.ok and not execution.stderr:
            return None
        path = analysis_dir / self.cfg.modeling.log_filename
        atomic_write_text(path, execution.log_text)
        return path


# ---------- helpers ----------------------------------------------------------


def _compose_execution_feedback(review_feedback: str) -> str:
    """Feedback for an execution-failure retry.

    Deliberately does NOT echo the error: the goal is a clean notebook from a
    good prompt (and, on a repair, the prior working notebook), not an
    error-driven repair loop. The reviewer feedback (if any) carries over.
    """
    parts: list[str] = []
    if review_feedback.strip():
        parts.append(review_feedback.strip())
    parts.append(
        "The previous notebook attempt did not execute cleanly. Regenerate it "
        "carefully so every cell runs end-to-end."
    )
    return "\n\n".join(parts)


def notebook_to_cells_json(path: Path) -> str:
    """Read an executed notebook back into the builder's `{"cells":[...]}` shape.

    Hands a prior working notebook to a repair pass so it can edit rather than
    rebuild. Drops outputs/metadata, keeps type + source. Returns "" if the
    notebook can't be read.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    cells: list[dict[str, str]] = []
    for c in data.get("cells", []):
        src = c.get("source", "")
        if isinstance(src, list):
            src = "".join(src)
        cells.append({"type": c.get("cell_type", "code"), "source": src})
    return json.dumps({"cells": cells}, indent=1) if cells else ""


def _cells_to_nbformat(cells: NotebookCells) -> dict[str, Any]:
    """Convert the LLM's `{"cells": [...]}` payload into an nbformat v4 notebook.

    We build this by hand rather than importing nbformat — it's a stable spec
    and the LLM-side schema is already simple.
    """
    nb_cells: list[dict[str, Any]] = []
    for idx, cell in enumerate(cells.cells):
        base = {
            # nbformat >= 4.5 requires a unique per-cell id. Omitting it makes
            # nbconvert emit MissingIDFieldWarning on stderr (which lands in
            # every model.log) and becomes a hard error in future nbformat.
            "id": f"cell-{idx}",
            "cell_type": cell["type"],
            "metadata": {},
            "source": cell["source"],
        }
        if cell["type"] == "code":
            base["outputs"] = []
            base["execution_count"] = None
        nb_cells.append(base)
    return {
        "cells": nb_cells,
        "metadata": {
            "kernelspec": {
                "name": "python3",
                "display_name": "Python 3",
                "language": "python",
            },
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def _failed_result(analysis_dir: Path, cfg: Config, *, error: str) -> BuildResult:
    mdl = cfg.modeling
    return BuildResult(
        ok=False,
        notebook_path=analysis_dir / mdl.notebook_filename,
        xlsx_path=analysis_dir / mdl.xlsx_filename,
        log_path=None,
        execution=ExecutionResult(ok=False, stdout="", stderr=error),
        error=error,
    )
