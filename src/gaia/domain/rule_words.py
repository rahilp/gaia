"""A quality rule as one sentence a person can agree or disagree with, written from what the rule checks.

The sentence comes from the rule's type and settings, never from the model: what a person approves is then what
runs (D-222). Only ``custom_sql`` keeps the model's own words, because nothing else can put SQL into words.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

SHOWN_VALUES = 8
OPS = {
    ">=": "is never less than",
    ">": "is always more than",
    "<=": "is never more than",
    "<": "is always less than",
    "=": "always equals",
    "!=": "is never the same as",
}
DATE_OPS = {
    ">=": "is never before",
    ">": "is always after",
    "<=": "is never after",
    "<": "is always before",
}
_DATEY = re.compile(r"(^|_)(dt|date|ts|time|timestamp|day)($|_)|date$|timestamp$", re.IGNORECASE)
_DATE_NAME = re.compile(r"\b(date|time|timestamp|day)\b|\bat$", re.IGNORECASE)
_CLASSES = {
    "[A-Z]": ("capital letter", "capital letters"),
    "[a-z]": ("small letter", "small letters"),
    "[A-Za-z]": ("letter", "letters"),
    "[a-zA-Z]": ("letter", "letters"),
    "[0-9]": ("digit", "digits"),
    "\\d": ("digit", "digits"),
    "[A-Z0-9]": ("capital letter or digit", "capital letters or digits"),
    "[0-9A-Z]": ("capital letter or digit", "capital letters or digits"),
    "[A-Za-z0-9]": ("letter or digit", "letters or digits"),
    "[a-zA-Z0-9]": ("letter or digit", "letters or digits"),
}
_TOKEN = re.compile(
    r"(?P<cls>\[[^\]\\^]+\]|\\d)(?P<n>\{\d+(?:,\d*)?\}|\+|\*|\?)?|\\(?P<esc>[^A-Za-z0-9])|(?P<lit>[^\\\[\](){}|.*+?^$])"
)


def number(v: Any) -> str:
    """A bound as people write it: 5,000 and 0.25, never 5000.0."""
    if isinstance(v, bool) or not isinstance(v, int | float):
        return str(v)
    return f"{v:,.6g}" if v != int(v) else f"{int(v):,}"


def share(n: int, of: int) -> str:
    """``n`` of ``of`` as a percentage. Two rows of 7,200 aren't 0.0%, and all but two aren't 100%."""
    pct = 100 * n / of if of else 0.0
    if n and pct < 0.1:
        return "less than 0.1%"
    if n < of and pct > 99.9:
        return "more than 99.9%"
    return f"{pct:.1f}%"


def _either(xs: list[str]) -> str:
    return xs[0] if len(xs) == 1 else f"{', '.join(xs[:-1])} or {xs[-1]}"


_ENDING = re.compile(r"\^([^()|]+)\((?:\?:)?([^()|]+)\)\?\$")  # one part at the end that may be missing


def pattern_words(regex: str) -> str | None:
    """``^[A-Z]{2}-[0-9]{4}$`` -> ``2 capital letters, then “-”, then 4 digits``. None when it has no plain form."""
    if not (regex.startswith("^") and regex.endswith("$")):
        return None
    if tail := _ENDING.fullmatch(regex):  # 12345 or 12345-6789
        first, more = pattern_words(f"^{tail[1]}$"), pattern_words(f"^{tail[2]}$")
        return f"{first}, sometimes followed by {more}" if first and more else None
    body, at, literal = regex[1:-1], 0, ""
    parts: list[str] = []
    while at < len(body):
        t = _TOKEN.match(body, at)
        if t is None:
            return None
        at = t.end()
        if t["cls"] is None:
            if at < len(body) and body[at] in "{+*?":
                return None  # a repeated character has no short plain form
            literal += t["esc"] or t["lit"]
            continue
        if literal:
            parts, literal = [*parts, f"“{literal}”"], ""
        names = _CLASSES.get(t["cls"])
        if names is None:
            return None
        n = t["n"] or "{1}"
        one, many = names
        if n == "?":
            parts.append(f"at most 1 {one}")
        elif n == "+":
            parts.append(f"1 or more {many}")
        elif n == "*":
            parts.append(f"any number of {many}")
        else:
            lo, _, hi = n[1:-1].partition(",")
            if "," not in n:
                parts.append(f"{lo} {one if lo == '1' else many}")
            else:
                parts.append(f"{lo} to {hi} {many}" if hi else f"{lo} or more {many}")
    if literal:
        parts.append(f"“{literal}”")
    return ", then ".join(parts) or None


def _params(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def rule_words(
    type_: str,
    column: str | None,
    params: Any,
    names: Mapping[str, str] | None = None,
    *,
    sensitive: bool = False,
    tables: Mapping[str, str] | None = None,
    usual: bool = False,
) -> str | None:
    """``names``: lower column name -> business name; ``tables``: lower asset id -> business name.
    ``usual``: a range Gaia took from today's values, which says what is usual and not what is allowed.
    ``sensitive``: the column's values stay out of the sentence. None when the rule has no plain form."""
    p = _params(params)

    def name(c: Any) -> str:
        return str((names or {}).get(str(c or "").lower()) or c or "")

    x = name(column)
    if type_ == "not_null":
        return f"{x} is always filled in."
    if type_ == "unique":
        return f"No two rows have the same {x}."
    if type_ == "unique_combination":
        cols = [name(c) for c in p.get("columns") or []]
        return f"No two rows have the same {' and '.join(cols)} together." if cols else None
    if type_ == "accepted_values":
        values = [str(v) for v in p.get("values") or []]
        if not values:
            return None
        if sensitive:
            return f"{x} is always one of {len(values)} allowed values."
        if len(values) > SHOWN_VALUES:
            return f"{x} is always one of {len(values)} values, such as {', '.join(values[:3])}."
        return f"{x} is always {_either(values)}."
    if type_ == "range":
        lo, hi = p.get("min"), p.get("max")
        if lo is None and hi is None:
            return None
        if any(re.match(r"\d{4}-\d\d-\d\d", str(b)) for b in (lo, hi)):
            parts = [f"before {lo}"] * (lo is not None) + [f"after {hi}"] * (hi is not None)
            return f"{x} is never {' or '.join(parts)}."
        if hi is None:
            return f"{x} is never {'negative' if lo == 0 else f'less than {number(lo)}'}."
        if lo is None:
            return f"{x} is never more than {number(hi)}."
        if usual:
            return f"{x} stays in its usual range, from {number(lo)} to {number(hi)}."
        return f"{x} is always between {number(lo)} and {number(hi)}."
    if type_ == "pattern":
        regex = str(p.get("regex") or "")
        if "@" in regex:
            return f"{x} is always written like an email address."
        said = pattern_words(regex)
        return f"{x} is always written as {said}." if said else f"{x} always fits the pattern {regex}"
    if type_ == "max_length":
        return f"{x} is never longer than {number(p.get('max'))} characters."
    if type_ == "not_future":
        return f"{x} is never in the future."
    if type_ == "column_comparison":
        left, right, op = p.get("left") or column, p.get("right"), str(p.get("op") or "")
        dates = all(_DATEY.search(str(c)) or _DATE_NAME.search(name(c)) for c in (left, right))
        words = (DATE_OPS if dates else {}).get(op) or OPS.get(op)
        return f"{name(left)} {words} {name(right)}." if words else None
    if type_ == "referential":
        ref = str(p.get("ref_asset") or "")
        table = (tables or {}).get(ref.lower()) or ".".join(ref.split(".")[1:])
        return f"Every {x} exists in {table}."
    if type_ == "freshness":
        hours = p.get("max_age_hours")
        return f"New data arrives at least every {number(hours)} hours." if hours else None
    if type_ == "row_count_change":
        pct = p.get("max_change_pct")
        return f"The number of rows never changes by more than {number(pct)}% between runs." if pct else None
    return None


def said(row: Mapping[str, Any]) -> str:
    """What a stored rule says must be true: its own sentence, or one made from what it checks."""
    if text := str(row.get("description") or "").strip():
        # a sentence that was stored with its pattern as code, before Gaia knew the words for it
        head, _, regex = text.partition(" always fits the pattern ")
        known = pattern_words(regex) if regex else None
        return f"{head} is always written as {known}." if known else text
    col = row.get("column_name")
    names = {str(col).lower(): str(row["column_label"])} if col and row.get("column_label") else {}
    kind = str(row.get("rule_type") or "")
    # the masking of a stored row isn't known here, so a list of values is counted, not shown
    usual = row.get("origin") == "baseline"
    if words := rule_words(kind, col, row.get("params_json"), names, sensitive=True, usual=usual):
        return words
    if sql := _params(row.get("params_json")).get("row_condition"):
        return f"Every row meets this condition: {sql}"
    return kind.replace("_", " ").capitalize()


PEOPLE = ("manual", "import", "words")  # origins whose sentence somebody wrote
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)")


def _plain_number(x: str) -> str:
    return x.rstrip("0").rstrip(".") if "." in x else x


def reworded(old: Mapping[str, Any], new: Mapping[str, Any]) -> str | None:
    """Somebody's own sentence after they changed only a number of the rule: "at least 15" becomes "at least 12".
    None when the change is another one, or the sentence doesn't say that number exactly once."""
    text = str(old.get("description") or "")
    a, b = (json.dumps(_params(x.get("params_json")), sort_keys=True) for x in (old, new))
    same = all(old.get(k) == new.get(k) for k in ("rule_type", "column_name"))
    was, now = _NUMBER.findall(a), _NUMBER.findall(b)
    if not text or not same or _NUMBER.sub("#", a) != _NUMBER.sub("#", b):
        return None
    changed = {(_plain_number(x), _plain_number(y)) for x, y in zip(was, now, strict=True) if x != y}
    if len(changed) != 1:
        return None
    ((x, y),) = changed
    said = [m for m in re.finditer(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", text)]
    hits = [m for m in said if _plain_number(m[0].replace(",", "").rstrip(".")) == x]
    if len(hits) != 1:
        return None
    m = hits[0]
    return f"{text[: m.start()]}{number(float(y))}{text[m.end() :]}"


def _afresh(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
    """Gaia's sentence for the changed check, with the name the old sentence gave the column."""
    name = re.match(
        r"((?:[^\W\d_][\w-]*)(?: [\w-]+){0,4}) (?:is (?:always|never)|stays in) ",
        str(old.get("description") or ""),
    )
    new = {**new, "description": None}
    if name and not new.get("column_label") and old.get("column_name") == new.get("column_name"):
        new["column_label"] = name[1]
    # the old sentence named the values, so the new one may as well
    before = [str(v) for v in _params(old.get("params_json")).get("values") or []]
    if before and old.get("description") and _either(before) in str(old["description"]):
        col = new.get("column_name")
        label = {str(col).lower(): str(new["column_label"])} if new.get("column_label") else {}
        named = rule_words(str(new.get("rule_type") or ""), col, new.get("params_json"), label)
        return named or said(new)
    return said(new)


def offer(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
    """The sentence to suggest to somebody who changed what a rule checks: theirs with the new number, theirs as it is,
    or Gaia's for the new check."""
    if said_so := reworded(old, new):
        return said_so
    if old.get("origin") in PEOPLE and old.get("description"):
        return str(old["description"])
    return _afresh(old, new)


def after_edit(old: Mapping[str, Any], new: Mapping[str, Any], *, kept: bool = False) -> str | None:
    """The sentence of a rule a person changed. When they changed what it checks and left its words alone, the
    old words would describe another rule. ``kept``: they were asked, and say that the words still hold."""
    words = new.get("description")
    same_check = all(old.get(k) == new.get(k) for k in ("rule_type", "column_name", "params_json"))
    if kept or same_check or words != old.get("description"):
        return words
    return reworded(old, new) or _afresh(old, new)


_CODE = re.compile(r"(?<![\w.`'\"])[A-Za-z][A-Za-z0-9_]*(?![\w'\"]|\.\w)")


def with_names(text: str, names: Mapping[str, str]) -> str:
    """``text`` with what people call a column in place of its code: "Order Date (DT1)" the first time, then "Order
    Date". Only codes are replaced, never a column name that is also a word."""
    said: set[str] = set()

    def one(m: re.Match[str]) -> str:
        code = m.group(0)
        name = names.get(code.lower())
        if not name or not re.search(r"[A-Z0-9_]", code[1:]) or name.lower() == code.lower():
            return code
        if text[: m.start()].endswith(f"{name} ("):
            said.add(code)
            return code
        first = code not in said
        said.add(code)
        return f"{name} ({code})" if first else name

    return _CODE.sub(one, text)
