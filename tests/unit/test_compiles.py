"""Customers install a compiled wheel, which only the release job builds. What Python takes and Cython refuses has
to show here, not when a release is due."""

from __future__ import annotations

import ast
from pathlib import Path

import gaia


def test_no_name_is_given_inside_an_index() -> None:
    """``x[a := 1]``: Cython says "assignment expression not allowed in this context"."""
    found = []
    for path in Path(gaia.__file__).parent.rglob("*.py"):
        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.NamedExpr):
                found.append(f"{path.name}:{n.lineno}")
    assert not found
