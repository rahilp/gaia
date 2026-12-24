"""Why a check of the generated code failed, in words a person can act on (D-222)."""

from __future__ import annotations

from typing import Any

NAMES = {
    "compiles": "The code runs",
    "row_count": "Row counts match",
    "required_not_null": "Required columns filled",
    "types": "Types are right",
    "values_fit": "Values fit their columns",
    "business_key_unique": "One row for each key",
    "existing_table": "Fits the table that exists",
    "reconciliation": "Totals match the source",
    "quality_rules": "Quality rules pass",
}


def _some(names: list[str], n: int = 3) -> str:
    more = len(names) - n
    return ", ".join(names[:n]) + (f" and {more} more" if more > 0 else "")


def _totals(rec: dict[str, Any]) -> list[str]:
    if rec.get("error"):
        return [f"Gaia couldn't compare the totals: {rec['error']}"]
    out = []
    worst: dict[str, dict[str, Any]] = {}
    for r in rec.get("amounts") or []:
        if not r.get("ok") and r["diff_pct"] >= worst.get(r["column"], {"diff_pct": -1})["diff_pct"]:
            worst[r["column"]] = r
    for col, r in list(worst.items())[:3]:
        when = "" if r["period"] == "all" else f" in {r['period']}"
        out.append(f"{col} adds up to {r['target']:,.2f}{when}, but to {r['source']:,.2f} in the source.")
    keys = rec.get("distinct_keys")
    if keys and int(keys["target"]) + int(keys.get("left_out_by_null_policy") or 0) != int(keys["source"]):
        out.append(f"The source has {keys['source']:,} different keys, and the new table {keys['target']:,}.")
    s = rec.get("sample") or {}
    for col, n in list((s.get("mismatches") or {}).items())[:3]:
        out.append(f"{col} differs from the source in {n:,} of the {s['rows']:,} rows compared.")
    if n := s.get("keys_not_in_source"):
        out.append(f"{n:,} of the {s['rows']:,} rows compared aren't in the source.")
    return out


def why(name: str, c: dict[str, Any]) -> str:
    """What the failed check found. "" when it passed or has nothing to add."""
    if c.get("ok"):
        return ""
    if name == "reconciliation":
        return " ".join(_totals(c))
    if name == "row_count":
        return (
            f"The new table has {c['target_rows']:,} rows, and {c['driving_rows']:,} were expected from "
            f"{str(c.get('driving_source') or 'the source').split('.', 1)[-1]}."
        )
    if name == "required_not_null":
        return " ".join(
            f"{col} must be filled, but is empty in {n:,} rows."
            for col, n in list((c.get("nulls") or {}).items())[:3]
        )
    if name == "types":
        return " ".join(
            f"{col} should be {t['expected']}, but its SQL gives {t['got']}."
            for col, t in list((c.get("mismatches") or {}).items())[:3]
        )
    if name == "business_key_unique":
        return f"{c['rows']:,} rows share {c['distinct_keys']:,} different keys, so some rows repeat."
    if name == "values_fit":
        long = [f"{n:,} values of {col} are too long." for col, n in (c.get("truncated") or {}).items()]
        lost = [f"{n:,} values of {col} lose digits." for col, n in (c.get("precision_lost") or {}).items()]
        return " ".join([*long, *lost][:3])
    if name == "quality_rules":
        failed = [str(r).split(":", 1)[-1].replace("_", " ") for r in c.get("failed_error_rules") or []]
        return f"The new table would break {_some(failed)}." if failed else ""
    if name == "existing_table" and not c.get("error"):
        gone = [str(x) for x in c.get("missing_columns") or []]
        clash = [
            f"{col} is {t['table']} there and {t['code']} in the code."
            for col, t in list((c.get("type_clashes") or {}).items())[:3]
        ]
        return " ".join([*([f"The existing table has no {_some(gone)}."] if gone else []), *clash])
    return str(c.get("error") or c.get("reason") or "")
