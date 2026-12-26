"""Baseline rules (spec 9.3): deterministic code from the profile and column meanings, no model."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from gaia.domain.assets import ColumnProfile, TableProfile, TableSchema
from gaia.domain.blanks import shown, surely_blank
from gaia.domain.contracts import DraftedRule
from gaia.domain.sensitivity import Verdict, name_category
from gaia.services.quality.rules import default_rule_slug

KEY_TYPES = {"identifier", "foreign_key"}
DATE_TYPES = {"date", "timestamp"}
CODE_TYPES = {"code", "category", "flag"}
MEASURE_TYPES = {"amount", "quantity", "percentage"}
BASELINE_CONFIDENCE = 0.9
_SPECIAL = set(".^$*+?()[]{}|\\/")
_CODE_NAME = re.compile(r"(^|_)(cd|code|sts|stat|status|type|typ|flag|flg|ind)($|_)", re.IGNORECASE)
_NOT_CODE = KEY_TYPES | DATE_TYPES | MEASURE_TYPES | {"name", "address", "email", "phone", "free_text"}
_COUNTER = re.compile(r"\b(line|row|sequence|item) (number|no|nbr)\b|\bsequence$", re.IGNORECASE)
_LOAD_NAME = re.compile(r"load|ingest|updated|upd_|modified|etl|_ts$", re.IGNORECASE)


@dataclass
class Draft:
    rule: DraftedRule
    evidence: list[str] = field(default_factory=list)
    origin: str = "baseline"


def shape_to_regex(shape: str) -> str:
    """``AA-9999`` -> ``^[A-Z]{2}-[0-9]{4}$`` (the inverse of ``pattern_shape``)."""
    out = []
    for m in re.finditer(r"(A+|a+|9+|[^Aa9])", shape):
        tok = m.group(0)
        cls = {"A": "[A-Z]", "a": "[a-z]", "9": "[0-9]"}.get(tok[0])
        if cls is None:
            out.append("\\" + tok if tok in _SPECIAL else tok)
        else:
            out.append(cls + (f"{{{len(tok)}}}" if len(tok) > 1 else ""))
    return "^" + "".join(out) + "$"


def _mk(
    type_: str, column: str | None, params: dict[str, Any], severity: str, desc: str, why: str
) -> DraftedRule:
    r = DraftedRule(
        id="x",
        type=type_,
        column=column,
        params=params,
        severity=severity,
        description=desc,
        rationale=why,
        confidence=BASELINE_CONFIDENCE,
    )
    r.id = default_rule_slug(r)
    return r


def _name(m: dict[str, Any] | None, col: str) -> str:
    return str((m or {}).get("business_name") or col)


def _stype(m: dict[str, Any] | None) -> str:
    return str((m or {}).get("semantic_type") or "")


HISTORY = 90 * 24  # hours without a newer value: a finished set of data, not a late load
OLD = 10  # times the expected cadence without a newer value: no longer "late"


def _old_data(profile: TableProfile, column: str, hours: float) -> str | None:
    """The day of the newest value, when it is so long ago that the table may hold past data (D-214)."""
    p = profile.column(column)
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(p.max_value or "")) if p else None
    if m is None:
        return None
    try:
        newest = date.fromisoformat(m.group(0))
    except ValueError:
        return None
    today = (profile.profiled_at or datetime.now(UTC)).date()
    return m.group(0) if (today - newest).days * 24 > OLD * hours else None


def past_data(profile: TableProfile, column: str) -> str | None:
    """The day of the newest value, when nobody seems to add to the table any more (D-258)."""
    return _old_data(profile, column, HISTORY / OLD)


def whole_of(p: ColumnProfile) -> int | None:
    """What stands for the whole in a column of shares: 1 or 100, by the values that are there. One table can hold
    0.93 and another 93 under the same name. None when the values fit neither."""
    try:
        lo, hi = float(str(p.min_value)), float(str(p.max_value))
    except ValueError:  # hidden, or no number
        return None
    if lo < 0 or hi <= 0 or p.distinct_count < 2:
        return None
    return 1 if hi <= 1 else 100 if 10 < hi <= 100 else None


def baseline_rules(
    schema: TableSchema,
    profile: TableProfile | None,
    meanings: dict[str, dict[str, Any]],
    *,
    freshness_hours: float = 30.0,
    verdicts: Mapping[str, Verdict] | None = None,
) -> list[Draft]:
    """``verdicts``: lower column name -> sensitivity verdict. A sensitive column never gets an accepted-values
    rule: the rule would have to keep its raw values (D-119)."""
    if profile is None:
        return []
    out: list[Draft] = []
    rows = profile.row_count
    for col in schema.columns:
        p: ColumnProfile | None = profile.column(col.name)
        if p is None or rows == 0:
            continue
        m = meanings.get(col.name.lower())
        st = _stype(m)
        name = _name(m, col.name)
        mean_ev = f"meaning: {name} ({st or 'unknown type'})"
        dtype = col.data_type.lower()
        if p.null_count == 0 and not p.blank_text_count and (st in KEY_TYPES or st in DATE_TYPES):
            out.append(
                Draft(
                    _mk(
                        "not_null",
                        col.name,
                        {},
                        "error" if st == "identifier" else "warn",
                        f"{name} is always filled in.",
                        "No nulls today and the column is a key or date.",
                    ),
                    [f"profile: 0 nulls in {rows:,} rows", mean_ev],
                )
            )
        non_null = rows - p.null_count
        if st == "identifier" and non_null and p.distinct_count == non_null:
            out.append(
                Draft(
                    _mk(
                        "unique",
                        col.name,
                        {},
                        "error",
                        f"Each {name} appears once.",
                        "Every value is distinct today and the column identifies a row.",
                    ),
                    [f"profile: {p.distinct_count:,} distinct of {non_null:,} non-null rows", mean_ev],
                )
            )
        # A code is a short list of values. Trust the meaning when it says so; otherwise a column with a
        # code-like name and few values is still a code (D-064), so it gets "one of these values",
        # never a pattern like "A" that only describes the shape of one letter.
        looks_code = st not in _NOT_CODE and bool(_CODE_NAME.search(col.name)) and 0 < p.distinct_count <= 20
        # One value in every row doesn't say that another is wrong: the first trailer to be sold isn't an error (D-248).
        # "true or false" is what the type already says, and a line number goes on counting (D-222)
        counts = bool(_COUNTER.search(name)) and all(
            str(v.value).isdigit() for v in p.top_values if v.value is not None
        )
        is_code = (st in CODE_TYPES or looks_code) and dtype != "boolean" and not counts
        v = (verdicts or {}).get(col.name.lower())
        sensitive = bool(v) or bool(p.sensitive) or bool(name_category(col.name))
        if is_code and sensitive:
            pass  # values not kept: the column is sensitive
        elif is_code and 1 < p.distinct_count <= 50 and p.distinct_count <= len(p.top_values):
            values = sorted(
                v.value for v in p.top_values if v.value is not None and not surely_blank(v.value)
            )
            blank_ev = (
                [f"left out: {shown(gone)}, which stands for no value"]
                if (gone := [v for v in p.blank_texts if surely_blank(v)])
                else []
            )
            if maybe := [v for v in p.blank_texts if not surely_blank(v)]:
                blank_ev.append(f"check: {shown(maybe)} may stand for no value")
            if not values:
                continue
            out.append(
                Draft(
                    _mk(
                        "accepted_values",
                        col.name,
                        {"values": values},
                        "warn",
                        f"{name} is one of the {len(values)} values seen today.",
                        "Observed value set of a code.",
                    ),
                    [f"profile: {p.distinct_count} distinct values", mean_ev, *blank_ev],
                )
            )
        if (
            st in MEASURE_TYPES
            and p.quantiles.get("p001") is not None
            and p.quantiles.get("p999") is not None
        ):
            lo, hi = p.quantiles["p001"], p.quantiles["p999"]
            if st == "percentage" and (whole := whole_of(p)):
                out.append(
                    Draft(
                        _mk(
                            "range",
                            col.name,
                            {"min": 0, "max": whole},
                            "warn",
                            f"{name} is between 0 and {whole}.",
                            f"Every value today is between 0 and {whole}, so here {whole} stands for the whole.",
                        ),
                        [f"profile: p0.1 {lo}, p99.9 {hi}", mean_ev],
                    )
                )
                continue
            margin = max((hi - lo) * 0.1, abs(hi) * 0.05, 1.0)
            lo_b = round(lo - margin, 2) if lo < 0 else max(0.0, round(lo - margin, 2))
            out.append(
                Draft(
                    _mk(
                        "range",
                        col.name,
                        {"min": lo_b, "max": round(hi + margin, 2)},
                        "warn",
                        f"{name} stays within its usual range.",
                        "Observed p0.1 to p99.9, widened by a margin.",
                    ),
                    [f"profile: p0.1 {lo}, p99.9 {hi}", mean_ev],
                )
            )
        if (
            dtype.startswith(("string", "varchar", "char"))
            and st not in {"name", "address", "free_text", "email"} | DATE_TYPES
            and not is_code
            and p.pattern_shapes
            and non_null
            and (p.max_length or 0) <= 30
        ):
            top = p.pattern_shapes[0]
            share = top.count / non_null
            # a shape of one or two characters ("A", "99") says nothing useful
            if share >= 0.99 and top.value and len(top.value) > 2:
                out.append(
                    Draft(
                        _mk(
                            "pattern",
                            col.name,
                            {"regex": shape_to_regex(top.value)},
                            "warn",
                            f"{name} follows the pattern {top.value}.",
                            "At least 99% of values share one shape.",
                        ),
                        [f"profile: shape {top.value} on {share:.1%} of values", mean_ev],
                    )
                )
    # freshness on the table's load timestamp
    ts_cols = [
        c
        for c in schema.columns
        if c.data_type.lower().startswith("timestamp") or _stype(meanings.get(c.name.lower())) == "timestamp"
    ]
    if ts_cols:
        ts_cols.sort(key=lambda c: (0 if _LOAD_NAME.search(c.name) else 1, c.name))
        c = ts_cols[0]
        newest = _old_data(profile, c.name, freshness_hours)
        if past_data(profile, c.name):
            return out  # past data nobody adds to: the rule could only ever fail (D-258)
        out.append(
            Draft(
                _mk(
                    "freshness",
                    None,
                    {"timestamp_column": c.name, "max_age_hours": freshness_hours},
                    "warn" if newest else "error",
                    f"The table loads at least every {freshness_hours:g} hours.",
                    f"The newest value is {newest}, so this may be past data nobody adds to. Reject the rule if so."
                    if newest
                    else "Latest timestamp column; default cadence until load history says otherwise.",
                ),
                [f"timestamp column: {c.name}", "cadence: default (no load history yet)"],
            )
        )
    return out
