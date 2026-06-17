"""Static validation of an LLM-generated notebook before it is executed.

Two layers:
  * `CellContract` — shape check on the `{"cells": [...]}` JSON the LLM returns
    before we convert it to nbformat. Catches obvious schema drift early.
  * `scan_code` — AST walk over every code cell that rejects forbidden
    imports, builtins, and attribute accesses.

The AST scan is a cheap first line of defence; the sandbox (bubblewrap) is
the authoritative one. The two work together — the AST catches obvious bad
actors up front so we don't spend a kernel session on something we were going
to throw away anyway.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

# Bare builtin names that must never appear as a call target.
# Reflection builtins (`getattr`, `globals`, `vars`, `dir`) are banned because
# they sidestep the attribute scanner — `getattr(x, "__class__")` hides the
# dunder inside an `ast.Constant` string rather than an `ast.Attribute`.
_BANNED_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "exit",
        "quit",
        "breakpoint",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "vars",
        "dir",
    }
)

# Attribute names that unlock reflection / sandbox escapes. We reject any
# access to these anywhere in the tree, and also reject `getattr`-style
# string arguments that name them (see _scan_reflection_string_args below).
_BANNED_ATTRS: frozenset[str] = frozenset(
    {
        "__import__",
        "__subclasses__",
        "__globals__",
        "__class__",
        "__base__",
        "__bases__",
        "__mro__",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__dict__",
        "__getattribute__",
        "__init_subclass__",
        "__reduce__",
        "__reduce_ex__",
        "__code__",
        "__closure__",
        "__func__",
        "__wrapped__",
    }
)

# Module.function pairs that bypass the sandbox even though the module itself
# might be allowed (e.g. `os` is not in the allowed list, but catching this
# early gives a clearer error than "import os is banned").
_BANNED_DOTTED: frozenset[str] = frozenset(
    {
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
        "os.system",
        "os.popen",
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.execv",
        "os.execvp",
        "os.spawn",
        "os.fork",
        "shutil.rmtree",
        "ctypes.CDLL",
        "sys.exit",
    }
)


class ValidationError(ValueError):
    """Raised when a cell fails the shape or AST contract."""


class NotebookCellSpec(BaseModel):
    """One cell of the requested notebook (structured-output contract)."""

    type: Literal["code", "markdown"]
    source: str


class NotebookSpec(BaseModel):
    """The `{"cells": [...]}` payload the builder asks the LLM for.

    Passed as `response_model` to `complete_json` so providers with native
    structured outputs (claude_code --json-schema, Anthropic output_config,
    OpenAI) enforce the shape at generation time instead of relying on
    prompt-enforced JSON + loose parsing. `validate_cells` remains the
    provider-agnostic backstop on the parsed dict.
    """

    cells: list[NotebookCellSpec]


@dataclass(frozen=True)
class NotebookCells:
    """Validated `{"cells": [...]}` payload from the LLM."""

    cells: list[dict[str, str]]

    def code_sources(self) -> list[str]:
        return [c["source"] for c in self.cells if c["type"] == "code"]


def validate_cells(raw: dict[str, Any]) -> NotebookCells:
    """Shape-check the LLM's JSON before we try to construct a notebook.

    A valid payload is `{"cells": [{"type": "code"|"markdown", "source": str}, ...]}`.
    Markdown cells may lead or trail (e.g. a title or summary); we only require
    at least one code cell, since a notebook with no code produces no workbook.
    """
    if not isinstance(raw, dict):
        raise ValidationError("expected a JSON object")
    cells = raw.get("cells")
    if not isinstance(cells, list) or not cells:
        raise ValidationError("'cells' must be a non-empty list")
    cleaned: list[dict[str, str]] = []
    for idx, cell in enumerate(cells):
        if not isinstance(cell, dict):
            raise ValidationError(f"cell {idx} is not an object")
        ctype = cell.get("type")
        if ctype not in ("code", "markdown"):
            raise ValidationError(f"cell {idx} has invalid type {ctype!r}")
        source = cell.get("source")
        if not isinstance(source, str):
            raise ValidationError(f"cell {idx} source must be a string")
        cleaned.append({"type": ctype, "source": source})
    if not any(c["type"] == "code" for c in cleaned):
        raise ValidationError("notebook must contain at least one code cell")
    return NotebookCells(cells=cleaned)


def scan_code(source: str, *, allowed_libraries: list[str]) -> None:
    """AST-scan a single code cell. Raise ValidationError on any violation.

    The set of allowed top-level module names is supplied by config. Anything
    imported that isn't on the list, any banned builtin call, or any banned
    attribute access, raises.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        raise ValidationError(f"cell did not parse as Python: {e}") from e

    allowed = {lib.split(".")[0] for lib in allowed_libraries}

    for node in ast.walk(tree):
        # Catch dunder strings anywhere in the source — `obj["__class__"]`,
        # `globals()["__import__"]`, `"__globals__" in dir(x)` all rely on a
        # literal dunder string at some point.
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in _BANNED_ATTRS
        ):
            raise ValidationError(
                f"forbidden reflection string: {node.value!r}"
            )

        # Imports — top-level module must be in the whitelist.
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in allowed:
                    raise ValidationError(f"forbidden import: {alias.name!r}")
        elif isinstance(node, ast.ImportFrom):
            if node.module is None:
                # `from . import foo` — relative import makes no sense here.
                raise ValidationError("relative imports are not allowed")
            top = node.module.split(".")[0]
            if top not in allowed:
                raise ValidationError(f"forbidden import: from {node.module!r}")
            if any(alias.name == "*" for alias in node.names):
                raise ValidationError(f"wildcard import forbidden: from {node.module!r} import *")

        # Bare-name calls: eval(...), exec(...), __import__(...), ...
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _BANNED_NAMES:
                raise ValidationError(f"forbidden call: {node.func.id}(...)")

        # Dotted calls: subprocess.run, os.system, shutil.rmtree, ...
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            dotted = _dotted_name(node.func)
            if dotted is not None and dotted in _BANNED_DOTTED:
                raise ValidationError(f"forbidden call: {dotted}(...)")

        # Attribute access on dunder reflection hooks, anywhere in the tree.
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_ATTRS:
                raise ValidationError(f"forbidden attribute access: .{node.attr}")

        # `foo = __import__` — referencing a banned name as a bare load (e.g.
        # `f = eval`) smuggles in a hidden handle even without a Call node.
        elif (
            isinstance(node, ast.Name)
            and isinstance(getattr(node, "ctx", None), ast.Load)
            and node.id in _BANNED_NAMES
        ):
            raise ValidationError(f"forbidden reference: {node.id}")


def scan_cells(cells: NotebookCells, *, allowed_libraries: list[str]) -> None:
    """Scan every code cell. First failure surfaces immediately."""
    for idx, source in enumerate(cells.code_sources()):
        try:
            scan_code(source, allowed_libraries=allowed_libraries)
        except ValidationError as e:
            raise ValidationError(f"code cell {idx}: {e}") from e


def _dotted_name(node: ast.Attribute) -> str | None:
    """Reconstruct a dotted path like `os.system` from an Attribute node.

    Returns None for complex expressions (e.g. `obj.method`) where the
    receiver is not a plain Name — we only match static module.function
    patterns here; dynamic dispatch is caught by the sandbox.
    """
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    return ".".join(reversed(parts))
