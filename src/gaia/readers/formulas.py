"""Translate BI measure formulas (Power BI DAX, Tableau calculations) into Spark SQL aggregates.

Deterministic for the common shapes: aggregates of one column, ``COUNTROWS``, arithmetic between aggregates,
``CALCULATE`` with simple filters (DAX), and row-level ``IF``/``CASE`` inside an aggregate (Tableau). Anything
else (iterators like ``SUMX``, ``FILTER``, ``ALL``, level-of-detail expressions, time intelligence) is
reported as unsupported; the caller may ask the model (``kpi_formula.v1``) and must validate what comes back.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


class Unsupported(ValueError):
    pass


@dataclass
class Translated:
    expression: str  # Spark SQL aggregate expression over unqualified columns
    tables: set[str] = field(default_factory=set)  # BI table names the formula reads
    filters: list[str] = field(default_factory=list)  # row filters (DAX CALCULATE arguments)


# --- DAX -----------------------------------------------------------------------------------------------
_DAX_COL = re.compile(r"(?:'([^']+)'|([A-Za-z_][\w ]*?))?\[([^\]]+)\]")
_DAX_AGG = {
    "SUM": "SUM",
    "AVERAGE": "AVG",
    "MIN": "MIN",
    "MAX": "MAX",
    "COUNT": "COUNT",
    "COUNTA": "COUNT",
}
_DAX_UNSUPPORTED = re.compile(
    r"\b(SUMX|AVERAGEX|COUNTX|MAXX|MINX|FILTER|ALL|ALLEXCEPT|ALLSELECTED|VALUES|RELATED|RELATEDTABLE|"
    r"SAMEPERIODLASTYEAR|DATEADD|TOTALYTD|DATESYTD|USERELATIONSHIP|VAR|RETURN|SELECTEDVALUE|EARLIER|"
    r"KEEPFILTERS|REMOVEFILTERS|TOPN|SUMMARIZE|ADDCOLUMNS)\s*\(?",
    re.I,
)


def _split_args(text: str) -> list[str]:
    """Split a function's argument list on top-level commas."""
    out, depth, buf, quote = [], 0, [], ""
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf).strip())
    return out


def _call_body(text: str, start: int) -> tuple[str, int]:
    """``text[start]`` is ``(``: the body up to its matching ``)`` and the index after it."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1 : i], i + 1
    raise Unsupported("unbalanced parentheses")


def _dax_scalar(text: str, tables: set[str]) -> str:
    """DAX row-level / filter syntax to SQL: Table[Col] -> `Col`, "x" -> 'x', &&/||, IN { }."""

    def col(m: re.Match[str]) -> str:
        table = (m.group(1) or m.group(2) or "").strip()
        if table:
            tables.add(table)
        return f"`{m.group(3)}`"

    s = _DAX_COL.sub(col, text)
    s = re.sub(  # DAX has no backslash escape; Spark does, so a backslash is doubled to stay a backslash
        r'"((?:[^"]|"")*)"',
        lambda m: "'" + m.group(1).replace('""', '"').replace("\\", "\\\\").replace("'", "\\'") + "'",
        s,
    )
    s = s.replace("&&", " AND ").replace("||", " OR ")
    s = re.sub(r"\bIN\s*\{([^}]*)\}", lambda m: f"IN ({m.group(1)})", s, flags=re.I)
    s = re.sub(r"\bBLANK\s*\(\s*\)", "NULL", s, flags=re.I)
    s = re.sub(r"\bTRUE\s*\(\s*\)", "true", s, flags=re.I)
    s = re.sub(r"\bFALSE\s*\(\s*\)", "false", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def translate_dax(formula: str) -> Translated:
    text = formula.strip()
    if text.startswith("="):
        text = text[1:].strip()
    if _DAX_UNSUPPORTED.search(text):
        raise Unsupported("uses a DAX function GAIA does not translate")
    tables: set[str] = set()
    filters: list[str] = []
    m = re.match(r"CALCULATE\s*\(", text, re.I)
    if m:
        body, end = _call_body(text, m.end() - 1)
        if text[end:].strip():
            raise Unsupported("CALCULATE must be the whole measure")
        args = _split_args(body)
        if not args:
            raise Unsupported("empty CALCULATE")
        text = args[0]
        for f in args[1:]:
            if not re.search(r"(=|<>|<|>|\bIN\b)", f, re.I):
                raise Unsupported(f"CALCULATE filter {f!r} is not a simple comparison")
            filters.append(_dax_scalar(f, tables))
    out: list[str] = []
    i = 0
    while i < len(text):
        fm = re.match(r"(DISTINCTCOUNT|COUNTROWS|DIVIDE|[A-Z]+)\s*\(", text[i:], re.I)
        if fm and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            fn = fm.group(1).upper()
            body, end = _call_body(text, i + fm.end() - 1)
            if fn == "DISTINCTCOUNT":
                out.append(f"COUNT(DISTINCT {_dax_scalar(body, tables)})")
            elif fn == "COUNTROWS":
                t = body.strip().strip("'")
                if not re.fullmatch(r"[\w ]+", t):
                    raise Unsupported("COUNTROWS of a table expression")
                tables.add(t)
                out.append("COUNT(*)")
            elif fn == "DIVIDE":
                args = _split_args(body)
                if len(args) not in (2, 3):
                    raise Unsupported("DIVIDE needs 2 or 3 arguments")
                num, den = (translate_dax(a) for a in args[:2])
                if num.filters or den.filters:
                    raise Unsupported("DIVIDE of filtered measures")
                tables |= num.tables | den.tables
                out.append(f"({num.expression}) / NULLIF({den.expression}, 0)")
            elif fn in _DAX_AGG:
                out.append(f"{_DAX_AGG[fn]}({_dax_scalar(body, tables)})")
            else:
                raise Unsupported(f"DAX function {fn} is not translated")
            i = end
            continue
        if text[i] == "[" or text[i] == "'" or text[i].isalpha():
            raise Unsupported("a column reference outside an aggregate (or a measure reference)")
        out.append(text[i])
        i += 1
    expr = re.sub(r"\s+", " ", "".join(out)).strip()
    if not re.search(r"\b(SUM|AVG|MIN|MAX|COUNT)\(", expr):
        raise Unsupported("no aggregate")
    return Translated(expr, tables, filters)


# --- Tableau ---------------------------------------------------------------------------------------------
_TB_AGG = {
    "SUM": "SUM",
    "AVG": "AVG",
    "MIN": "MIN",
    "MAX": "MAX",
    "COUNT": "COUNT",
    "COUNTD": "COUNT_DISTINCT",
    "MEDIAN": "MEDIAN",
}
_TB_UNSUPPORTED = re.compile(
    r"\{\s*(FIXED|INCLUDE|EXCLUDE)|\b(WINDOW_\w+|RUNNING_\w+|LOOKUP|INDEX|RANK\w*|TOTAL|ATTR)\s*\(", re.I
)


def _tableau_scalar(text: str) -> str:
    s = re.sub(r"\[([^\]]+)\]", lambda m: f"`{m.group(1)}`", text)
    s = re.sub(r'"((?:[^"\\]|\\.)*)"', lambda m: "'" + m.group(1).replace("'", "\\'") + "'", s)
    s = re.sub(r"\bELSEIF\b", "WHEN", s, flags=re.I)
    s = re.sub(r"\bIF\b", "CASE WHEN", s, flags=re.I)
    s = re.sub(r"\bZN\s*\(([^()]*)\)", r"COALESCE(\1, 0)", s, flags=re.I)
    s = re.sub(r"\bISNULL\s*\(([^()]*)\)", r"(\1 IS NULL)", s, flags=re.I)
    s = re.sub(r"==", "=", s)
    s = re.sub(r"\bAND\b", "AND", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def translate_tableau(formula: str) -> Translated:
    text = formula.strip()
    if _TB_UNSUPPORTED.search(text):
        raise Unsupported("level-of-detail or table calculation")
    out: list[str] = []
    i = 0
    found = False
    while i < len(text):
        fm = re.match(r"([A-Z]+)\s*\(", text[i:], re.I)
        if fm and fm.group(1).upper() == "ZN" and (i == 0 or not text[i - 1].isalnum()):
            body, end = _call_body(text, i + fm.end() - 1)  # ZN(aggregate): an empty result becomes 0
            out.append(f"COALESCE({translate_tableau(body).expression}, 0)")
            found = True
            i = end
            continue
        if fm and fm.group(1).upper() in _TB_AGG and (i == 0 or not text[i - 1].isalnum()):
            body, end = _call_body(text, i + fm.end() - 1)
            agg = _TB_AGG[fm.group(1).upper()]
            inner = _tableau_scalar(body)
            if "CASE WHEN" in inner and "END" not in inner.upper():
                raise Unsupported("IF without END")
            out.append(f"COUNT(DISTINCT {inner})" if agg == "COUNT_DISTINCT" else f"{agg}({inner})")
            found = True
            i = end
            continue
        if text[i] == "[":
            raise Unsupported("a field outside an aggregate")
        out.append(text[i])
        i += 1
    if not found:
        raise Unsupported("no aggregate")
    return Translated(re.sub(r"\s+", " ", "".join(out)).strip())
