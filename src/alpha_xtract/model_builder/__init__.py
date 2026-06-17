"""Model-builder: LLM-generated notebook -> executed Excel workbook.

Public surface:
  * `ModelBuilder.build(...)` — run the full pipeline once. The runner calls
    this again after the reviewer if a repair pass is warranted.
  * `BuildResult` — artefact paths + execution log bundled for the runner.
"""

from alpha_xtract.model_builder.builder import (
    BuilderError,
    BuildResult,
    ModelBuilder,
    notebook_to_cells_json,
)
from alpha_xtract.model_builder.executor import ExecutionResult, Executor
from alpha_xtract.model_builder.validator import (
    NotebookCells,
    ValidationError,
    scan_cells,
    validate_cells,
)
from alpha_xtract.model_builder.xlsx_dump import dump_xlsx

__all__ = [
    "BuilderError",
    "BuildResult",
    "Executor",
    "ExecutionResult",
    "ModelBuilder",
    "NotebookCells",
    "ValidationError",
    "dump_xlsx",
    "notebook_to_cells_json",
    "scan_cells",
    "validate_cells",
]
