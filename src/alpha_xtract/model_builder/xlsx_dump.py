"""Text serialization of an .xlsx workbook for the reviewer LLM.

The reviewer needs to see the workbook's structure, values, and formulas
without literal binary bytes. We walk every sheet, cap the row/column window,
and emit a compact, stable text dump.
"""

from __future__ import annotations

from pathlib import Path

# Cap the cells we dump per sheet so an oversized workbook can't blow up the
# reviewer's prompt. A 50-column x 200-row window covers any reasonable
# research model; larger outputs get truncated with a note.
_MAX_ROWS = 200
_MAX_COLS = 50


def dump_xlsx(path: Path) -> str:
    """Return a readable text dump of the workbook at `path`.

    Lazy-imports openpyxl so environments that disable modeling don't need it.
    Catches openpyxl's own errors and surfaces them as a short dump rather
    than raising — the reviewer should still run even if the workbook is
    malformed (that's part of what it will critique).
    """
    try:
        import openpyxl
    except ImportError:
        return "(openpyxl not available — cannot serialize workbook)"

    if not path.exists():
        return f"(workbook missing at {path})"

    try:
        wb = openpyxl.load_workbook(path, data_only=False)
    except Exception as e:  # noqa: BLE001 — surface any load failure to the reviewer
        return f"(failed to load workbook: {e})"

    parts: list[str] = []
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        parts.append(f"=== Sheet: {sheet_name} ===")
        max_row = min(ws.max_row or 0, _MAX_ROWS)
        max_col = min(ws.max_column or 0, _MAX_COLS)
        if max_row == 0 or max_col == 0:
            parts.append("(empty)")
            continue
        for row in ws.iter_rows(
            min_row=1, max_row=max_row, min_col=1, max_col=max_col
        ):
            for cell in row:
                v = cell.value
                if v is None:
                    continue
                # `value` on a formula cell is the formula string (starts
                # with `=`) when the workbook is loaded with data_only=False.
                parts.append(f"  {cell.coordinate}: {v!r}")
        if (ws.max_row or 0) > _MAX_ROWS:
            parts.append(f"  ... (truncated; {ws.max_row} total rows)")
        if (ws.max_column or 0) > _MAX_COLS:
            parts.append(f"  ... (truncated; {ws.max_column} total columns)")
    return "\n".join(parts) if parts else "(no sheets)"
