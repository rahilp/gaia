"""Search patterns inside SQL that a model or a person wrote (D-238).

Spark reads a text constant before the pattern in it: in ``RLIKE '[^@\\s]+'`` the ``\\s`` becomes a plain ``s``,
so the pattern means "no letter s" instead of "no space", and nothing fails. People and models both write the
pattern the way regular expressions are documented, with one backslash. ``keep_escapes`` writes it so that Spark
hands on what was meant."""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import AfterValidator

# A comment, a quoted name, a raw constant, a constant, a word, or any other single character.
_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|`(?:[^`]|``)*`|[rR]'[^']*'|[rR]"[^"]*"|'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.)*"|\w+|\s+|.""",
    re.S,
)
_LONE = re.compile(r"\\(.)", re.S)  # what is escaped, read in pairs, so \\s stays as it is
_MEANS = frozenset("sSdDwWbBpP.+*?()[]{}|^$-/")  # what a backslash means something for in a pattern
_OPERATORS = frozenset({"rlike", "regexp"})
_CALLS = frozenset(
    {"rlike", "regexp", "regexp_like", "regexp_count", "regexp_extract", "regexp_extract_all", "regexp_instr"}
    | {"regexp_replace", "regexp_substr", "split"}
)  # each takes the pattern second


def _doubled(constant: str) -> str:
    return _LONE.sub(lambda m: "\\" + m[0] if m[1] in _MEANS else m[0], constant)


def keep_escapes(sql: str) -> str:
    """``sql`` with every lone backslash in a search pattern doubled. Anything else stays as it was written."""
    if "\\" not in sql:
        return sql
    out: list[str] = []
    calls: list[list[object]] = []  # the open brackets: [the function before it, which argument this is]
    word, pattern_next = "", False
    for m in _TOKEN.finditer(sql):
        tok = m[0]
        if tok.isspace() or tok.startswith(("--", "/*")):
            out.append(tok)
            continue
        if tok[0] in "'\"":
            second = bool(calls) and calls[-1][0] in _CALLS and calls[-1][1] == 1
            tok = _doubled(tok) if pattern_next or second else tok
        elif tok == "(":
            calls.append([word, 0])
        elif tok == ")":
            calls = calls[:-1]
        elif tok == "," and calls:
            calls[-1][1] = int(str(calls[-1][1])) + 1
        word = tok.lower()
        # RLIKE 'x' and RLIKE ('x'), but not the first argument of the function rlike(text, 'x')
        pattern_next = word in _OPERATORS
        out.append(tok)
    return "".join(out)


WrittenSql = Annotated[str, AfterValidator(keep_escapes)]
