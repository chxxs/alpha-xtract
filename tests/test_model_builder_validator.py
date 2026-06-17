"""AST + shape validation tests for the model-builder."""

from __future__ import annotations

import pytest

from alpha_xtract.model_builder.validator import (
    ValidationError,
    scan_cells,
    scan_code,
    validate_cells,
)

_ALLOWED = ["pandas", "numpy", "openpyxl", "datetime", "math", "json", "pathlib"]


# ---------- shape validation --------------------------------------------------


def test_validate_cells_happy_path():
    raw = {
        "cells": [
            {"type": "code", "source": "import pandas as pd"},
            {"type": "markdown", "source": "## heading"},
            {"type": "code", "source": "pd.DataFrame().to_excel('x.xlsx')"},
        ]
    }
    cells = validate_cells(raw)
    assert len(cells.cells) == 3
    assert cells.code_sources() == [
        "import pandas as pd",
        "pd.DataFrame().to_excel('x.xlsx')",
    ]


def test_validate_cells_rejects_empty():
    with pytest.raises(ValidationError):
        validate_cells({"cells": []})


def test_validate_cells_allows_leading_markdown():
    cells = validate_cells(
        {
            "cells": [
                {"type": "markdown", "source": "# heading"},
                {"type": "code", "source": "pass"},
            ]
        }
    )
    assert [c["type"] for c in cells.cells] == ["markdown", "code"]


def test_validate_cells_allows_trailing_markdown():
    cells = validate_cells(
        {
            "cells": [
                {"type": "code", "source": "pass"},
                {"type": "markdown", "source": "# done"},
            ]
        }
    )
    assert [c["type"] for c in cells.cells] == ["code", "markdown"]


def test_validate_cells_requires_at_least_one_code_cell():
    with pytest.raises(ValidationError):
        validate_cells(
            {
                "cells": [
                    {"type": "markdown", "source": "# only prose"},
                    {"type": "markdown", "source": "# still prose"},
                ]
            }
        )


def test_validate_cells_rejects_bad_type():
    with pytest.raises(ValidationError):
        validate_cells(
            {"cells": [{"type": "raw", "source": "x"}, {"type": "code", "source": "y"}]}
        )


def test_validate_cells_rejects_non_string_source():
    with pytest.raises(ValidationError):
        validate_cells(
            {
                "cells": [
                    {"type": "code", "source": 123},
                    {"type": "code", "source": "y"},
                ]
            }
        )


# ---------- AST scans ---------------------------------------------------------


def test_scan_code_allows_whitelisted_imports():
    scan_code(
        "import pandas as pd\nfrom openpyxl import Workbook\n",
        allowed_libraries=_ALLOWED,
    )


def test_scan_code_rejects_unwhitelisted_import():
    with pytest.raises(ValidationError):
        scan_code("import os\n", allowed_libraries=_ALLOWED)


def test_scan_code_rejects_wildcard_import():
    with pytest.raises(ValidationError):
        scan_code("from pandas import *\n", allowed_libraries=_ALLOWED)


def test_scan_code_rejects_relative_import():
    with pytest.raises(ValidationError):
        scan_code("from . import foo\n", allowed_libraries=_ALLOWED)


@pytest.mark.parametrize(
    "snippet",
    [
        "eval('1+1')",
        "exec('x = 1')",
        "compile('pass', '<>', 'exec')",
        "__import__('os')",
        "breakpoint()",
    ],
)
def test_scan_code_rejects_banned_calls(snippet):
    with pytest.raises(ValidationError):
        scan_code(snippet, allowed_libraries=_ALLOWED)


def test_scan_code_rejects_bare_name_reference_to_eval():
    with pytest.raises(ValidationError):
        scan_code("f = eval\n", allowed_libraries=_ALLOWED)


def test_scan_code_rejects_dunder_attr_access():
    with pytest.raises(ValidationError):
        scan_code("x = ().__class__.__bases__\n", allowed_libraries=_ALLOWED)


def test_scan_code_allows_inner_regular_attr_access():
    # Normal attribute access like .iloc or .values must still pass.
    scan_code(
        "import pandas as pd\n"
        "df = pd.DataFrame({'a': [1, 2]})\n"
        "v = df.iloc[0].values\n",
        allowed_libraries=_ALLOWED,
    )


def test_scan_code_rejects_subprocess_call_even_if_not_imported():
    # Even if the import is blocked, a dotted-call like subprocess.run would
    # also be blocked at the call-site layer.
    with pytest.raises(ValidationError):
        scan_code(
            "import subprocess\nsubprocess.run(['ls'])\n", allowed_libraries=_ALLOWED
        )


def test_scan_code_rejects_syntax_error():
    with pytest.raises(ValidationError):
        scan_code("def (: pass\n", allowed_libraries=_ALLOWED)


@pytest.mark.parametrize(
    "snippet",
    [
        # getattr-style reflection escape
        "getattr(x, '__class__')",
        "setattr(x, '__class__', y)",
        "delattr(x, '__dict__')",
        # globals/vars/dir — reflection hooks that return dicts with builtins
        "globals()['__import__']('os')",
        "vars()['__builtins__']",
        "dir(object)",
        # Dunder strings used as subscripts or comparisons
        "x['__class__']",
        "'__import__' in globals()",
        # Extended dunders
        "type(x).__base__",
        "x.__dict__",
        "x.__reduce__()",
        "x.__code__",
    ],
)
def test_scan_code_rejects_reflection_bypasses(snippet):
    with pytest.raises(ValidationError):
        scan_code(snippet, allowed_libraries=_ALLOWED)


def test_scan_cells_points_to_failing_cell():
    cells = validate_cells(
        {
            "cells": [
                {"type": "code", "source": "import pandas as pd"},
                {"type": "code", "source": "import os"},
            ]
        }
    )
    with pytest.raises(ValidationError) as exc:
        scan_cells(cells, allowed_libraries=_ALLOWED)
    assert "code cell 1" in str(exc.value)
