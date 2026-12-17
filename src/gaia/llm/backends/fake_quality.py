"""Heuristic answers for the Quality prompts (``dq_rules``, ``dq_incident_explain``) in the fake backend.

Like ``fake_heuristics``, they read only the prompt context: column meanings, profile stats, the joins
seen in query history and the incident numbers.
"""

from __future__ import annotations

from typing import Any

US_STATES = [
    "AK",
    "AL",
    "AR",
    "AZ",
    "CA",
    "CO",
    "CT",
    "DC",
    "DE",
    "FL",
    "GA",
    "HI",
    "IA",
    "ID",
    "IL",
    "IN",
    "KS",
    "KY",
    "LA",
    "MA",
    "MD",
    "ME",
    "MI",
    "MN",
    "MO",
    "MS",
    "MT",
    "NC",
    "ND",
    "NE",
    "NH",
    "NJ",
    "NM",
    "NV",
    "NY",
    "OH",
    "OK",
    "OR",
    "PA",
    "RI",
    "SC",
    "SD",
    "TN",
    "TX",
    "UT",
    "VA",
    "VT",
    "WA",
    "WI",
    "WV",
    "WY",
]
NOT_FUTURE_WORDS = ("order", "join", "open", "invoice", "since", "signup", "birth")
CONF = 0.8


def _m(col: dict[str, Any]) -> tuple[str, str]:
    m = col.get("meaning") or {}
    return str(m.get("business_name") or col["name"]).lower(), str(m.get("semantic_type") or "")


def _display(col: dict[str, Any]) -> str:
    return str((col.get("meaning") or {}).get("business_name") or col["name"])


def _rule(
    id_: str, type_: str, column: str | None, params: dict[str, Any], severity: str, desc: str, why: str
) -> dict[str, Any]:
    return {
        "id": id_,
        "type": type_,
        "column": column,
        "params": params,
        "severity": severity,
        "description": desc,
        "rationale": why,
        "confidence": CONF,
    }


def dq_rules(ctx: dict[str, Any]) -> dict[str, Any]:
    cols = ctx.get("columns", [])
    rules: list[dict[str, Any]] = []
    dates: dict[str, str] = {}
    amounts: dict[str, str] = {}
    for c in cols:
        name, (bname, st) = c["name"], _m(c)
        disp = _display(c)
        stats = c.get("stats") or {}
        null_pct, uniq = float(stats.get("null_pct") or 0), float(stats.get("unique_ratio") or 0)
        low = name.lower()
        if st == "identifier":
            if 0 < null_pct < 0.05:
                rules.append(
                    _rule(
                        f"{low}_not_null",
                        "not_null",
                        name,
                        {},
                        "error",
                        f"Every row has a {disp}.",
                        f"{disp} identifies the row but {null_pct:.1%} are blank.",
                    )
                )
            if 0.98 <= uniq < 1:
                rules.append(
                    _rule(
                        f"{low}_unique",
                        "unique",
                        name,
                        {},
                        "error",
                        f"Each {disp} appears once.",
                        f"{disp} identifies the row; {uniq:.2%} of values are distinct, so a few repeat.",
                    )
                )
        if st in ("date", "timestamp"):
            dates[bname] = name
            if any(w in bname for w in NOT_FUTURE_WORDS):
                rules.append(
                    _rule(
                        f"{low}_not_future",
                        "not_future",
                        name,
                        {},
                        "error" if "order" in bname else "warn",
                        f"{disp} can't be in the future.",
                        f"A {bname} records something that already happened.",
                    )
                )
        if st == "amount":
            amounts[bname] = name
            rules.append(
                _rule(
                    f"{low}_not_negative",
                    "range",
                    name,
                    {"min": 0},
                    "warn",
                    f"{disp} is not negative.",
                    "Money amounts on a sale are zero or more; refunds are their own column.",
                )
            )
        if "state" in bname and st in ("code", "address", "category"):
            rules.append(
                _rule(
                    f"{low}_valid_state",
                    "accepted_values",
                    name,
                    {"values": US_STATES},
                    "warn",
                    f"{disp} is a valid US state code.",
                    "Two-letter US state codes (including DC).",
                )
            )
        if ("zip" in bname or "postal" in bname) and st in ("code", "address"):
            rules.append(
                _rule(
                    f"{low}_five_digits",
                    "pattern",
                    name,
                    {"regex": "^[0-9]{5}(-[0-9]{4})?$"},
                    "warn",
                    f"{disp} is a 5-digit US ZIP code.",
                    "US ZIP codes have five digits, optionally ZIP+4.",
                )
            )
        if st == "email":
            rules.append(
                _rule(
                    f"{low}_email_format",
                    "pattern",
                    name,
                    {"regex": r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$"},
                    "warn",
                    f"{disp} looks like an email address.",
                    "Email format check.",
                )
            )
        if st == "foreign_key":
            joins = [j for j in ctx.get("joins_seen", []) if str(j.get("column", "")).lower() == low]
            if joins:
                j = max(joins, key=lambda x: x.get("count", 0))
                rules.append(
                    _rule(
                        f"{low}_exists",
                        "referential",
                        name,
                        {"ref_asset": j["other_asset"], "ref_column": j["other_column"]},
                        "warn",
                        f"{disp} exists in {j['other_asset']}.",
                        f"Queries join {name} to {j['other_asset']}.{j['other_column']} ({j.get('count', 0)} times).",
                    )
                )
    ship = next((v for k, v in dates.items() if "ship" in k), None)
    order = next((v for k, v in dates.items() if "order" in k), None)
    if ship and order:
        rules.append(
            _rule(
                f"{ship.lower()}_after_{order.lower()}",
                "column_comparison",
                None,
                {"left": ship, "op": ">=", "right": order, "allow_null": True},
                "warn",
                "Ship date is on or after the order date.",
                "Orders ship after they are placed.",
            )
        )
    refund = next((v for k, v in amounts.items() if "refund" in k), None)
    base = next(
        (
            v
            for k, v in amounts.items()
            if k in ("amount", "transaction amount", "order amount", "sale amount")
        ),
        None,
    )
    if refund and base:
        rules.append(
            _rule(
                f"{refund.lower()}_lte_{base.lower()}",
                "column_comparison",
                None,
                {"left": refund, "op": "<=", "right": base, "allow_null": True},
                "error",
                "Refund amount is not more than the original amount.",
                "A refund can't exceed what was paid.",
            )
        )
    return {"rules": rules}


def _pct(v: float | None) -> str:
    if v is None:
        return "unknown"
    return f"{v:.0%}" if v >= 0.01 or v == 0 else f"{v:.1%}"


def dq_incident_explain(ctx: dict[str, Any]) -> dict[str, Any]:
    inc = ctx.get("incident", {})
    meaning = ctx.get("column_meaning") or {}
    col = inc.get("column")
    name = meaning.get("business_name") or col or inc.get("asset")
    latest, base = inc.get("latest"), inc.get("baseline_median")
    up = ctx.get("upstream_tables") or []
    metric, kind = inc.get("metric"), inc.get("kind")
    proposed = None
    if kind == "schema_change":
        summary = f"The columns of {inc.get('asset')} changed in the latest load: {'; '.join(ctx.get('schema_changes', []))}."
        action = "Confirm the change with the source team, then update the affected rules and meanings."
    elif metric == "null_pct":
        verb = "jumped" if (latest or 0) > (base or 0) else "dropped"
        summary = f"Blanks in {name} {verb} from {_pct(base)} to {_pct(latest)} in the latest load."
        action = f"Check the latest load for rows missing {name} and fix them at the source."
        if col:
            tol = round(max(0.02, (base or 0) * 2), 4)
            proposed = {
                "id": f"{col.lower()}_blanks_under_{int(tol * 100)}pct",
                "type": "not_null",
                "column": col,
                "params": {"tolerance": tol},
                "severity": "warn",
                "description": f"Blanks in {name} stay under {tol:.0%}.",
            }
    elif metric == "fail_rate":
        rule = ctx.get("rule") or {}
        summary = (
            f'The rule "{rule.get("description") or rule.get("type")}" now fails {_pct(latest)} of rows, '
            f"up from {_pct(base)}."
        )
        action = "Look at the failing examples in the latest run and fix the source rows or the rule."
    elif metric == "row_count":
        summary = f"{inc.get('asset')} has {int(latest or 0):,} rows, against a usual {int(base or 0):,}."
        action = "Check whether the latest load was partial or loaded twice."
    else:
        label = inc.get("metric_label") or metric
        summary = f"The {label} of {name} changed from {base} to {latest}."
        action = f"Check recent changes to {name}."
    cause = (
        f"A change in the upstream load ({', '.join(up)}) is the most likely cause."
        if up
        else f"Most likely a change in the source system or load job for {inc.get('asset')}; the evidence shows no upstream table change."
    )
    return {"summary": summary, "likely_cause": cause, "suggested_action": action, "proposed_rule": proposed}
