"""Two records side by side, for the person who decides whether they are the same thing (D-211)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.matching import MatchPlan
from gaia.domain.sensitivity import SECRET, SENSITIVE_VALUE_PATTERNS, is_sensitive_value, name_category
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.masking import NO_SECRET, mask_value
from gaia.services.matching.check import matcher, measure
from gaia.services.matching.paths import leaves, resolve
from gaia.services.matching.sets import decided, plan_of

SIDES = ("left", "right")
# A number or code is often as long as a phone or card number (1234567890). In a column that isn't personal it is
# shown, as nobody can look a record up without it (D-219). These two are still what they look like.
IN_CODES = ("email", "ssn")
KEPT_S = 300.0
MORE = 6  # other columns of a record that help to recognize it


def nearly(a: list[str], b: list[str]) -> bool:
    """Two numbers less than 1% apart: rounding, or two measurements of one thing. Only said, never counted: 1998
    and 2001 are as close."""
    try:
        x, y = float(a[0]), float(b[0])
    except (ValueError, IndexError):
        return False
    return len(a) == len(b) == 1 and abs(x - y) <= 0.01 * max(abs(x), abs(y))


def _columns(g: Gaia, plan: MatchPlan) -> dict[str, dict[str, str]]:
    """The tables' columns, kept for five minutes: a person who answers pair after pair doesn't wait for Gaia to
    describe the same tables again each time (D-229)."""
    kept: Any = g.extras.setdefault("match_columns", {})  # table -> (when, column -> type)
    out, schemas = {}, SchemaCache(g)
    for s in plan.sources:
        at, cols = kept.get(s.asset, (0.0, {}))
        if not cols or time.monotonic() - at > KEPT_S:
            cols = schemas.columns(s.asset) or {}
            kept[s.asset] = (time.monotonic(), cols)
        out[s.asset] = cols
    return out


def _source(plan: MatchPlan, asset: str) -> Any:
    return next((s for s in plan.sources if s.asset == asset), None)


def own_number(plan: MatchPlan, name: str, two: list[str], checks: dict[str, Any]) -> bool:
    """Whether these two tables each give out their own value of this field, so that a different one says nothing."""
    if two[0] == two[1]:  # two rows of one list always have two numbers there
        s = _source(plan, two[0])
        cols = plan.field(name).columns.get(two[0]) or []
        return s is not None and [c.lower() for c in cols] == [k.lower() for k in s.key]
    return any(x[0] == name and set(x[1:]) == set(two) for x in checks.get("own") or [])


def verdicts(row: Row, pair: Row) -> dict[str, Any]:
    """How each field compares, without any value."""
    plan, said = plan_of(row), items.loads(pair.get("verdicts_json"), {}) or {}
    checks = items.loads(row.get("checks_json"), {}) or {}
    two = [str(pair[f"{s}_asset"]) for s in SIDES]
    systems = [getattr(_source(plan, str(pair[f"{s}_asset"])), "system", "") for s in SIDES]
    return {
        "systems": systems,
        "assets": [str(pair[f"{s}_asset"]) for s in SIDES],
        "fields": [
            {
                "name": f.name,
                "kind": f.kind,
                "verdict": said.get(f.name, "missing"),
                "own": own_number(plan, f.name, two, checks),
            }
            for f in plan.fields
        ],
    }


def values(g: Gaia, row: Row, pair: Row, sensitive: Callable[..., bool]) -> dict[str, Any]:
    """The records as their tables have them now. ``sensitive`` judges one column of one table;
    with ``ask=False`` nobody is asked about a column it isn't sure of."""
    plan = plan_of(row)
    m = matcher(g, str(row["set_id"]), plan, columns=_columns(g, plan))
    out = verdicts(row, pair)
    shown: dict[str, list[tuple[str, bool]]] = {}
    keys: list[str] = []
    covers: list[bool] = []
    for side in SIDES:
        s = _source(plan, str(pair[f"{side}_asset"]))
        if s is None:
            raise KeyError("The rules don't use this table any more.")
        used = {c.lower() for c in [*s.key, *(c for f in plan.fields for c in f.columns.get(s.asset) or [])]}
        more = [
            c
            for c, _ in leaves(m.columns[s.asset])
            if c.lower() not in used
            and not (steps := resolve(m.columns[s.asset], c)).listed
            and not name_category([*steps.row, *steps.item][-1])
            and not sensitive(s.asset, steps.row[0], ask=False)
        ][:MORE]
        got = g.engine.sql(m.show(s, str(pair[f"{side}_rid"]), more))[0]
        n = int(got["n"] or 0)
        if not n:
            raise KeyError("One of these records isn't in its table any more.")

        def hidden(cols: list[str], asset: str = s.asset) -> bool | str:
            """By the whole column, and by the name of the field that is read inside it."""
            steps = [resolve(m.columns[asset], c) for c in cols]
            if any(name_category([*x.row, *x.item][-1]) == SECRET for x in steps):
                return SECRET  # never shown, also while masking is off
            return any(
                sensitive(asset, x.row[0]) or bool(name_category([*x.row, *x.item][-1])) for x in steps
            )

        def covered(v: Any, hide: bool | str, code: bool) -> bool:
            """Whether ``text`` hides this value: by its column, or by what it looks like itself."""
            looks = (
                any(SENSITIVE_VALUE_PATTERNS[p].search(str(v)) for p in IN_CODES)
                if code
                else is_sensitive_value(str(v))
            )
            return hide == SECRET or (g.cfg.privacy.mask_pii and bool(hide or looks))

        def text(v: Any, hide: bool | str, code: bool) -> str:
            if code and hide != SECRET and not covered(v, hide, code):
                return str(v)[: g.cfg.privacy.max_value_chars]
            if hide == SECRET:
                return NO_SECRET
            return str(mask_value(str(v), sensitive_column=bool(hide), privacy=g.cfg.privacy) or "")

        plain: set[str] = set()  # columns with a value the page shows as it is
        blotted: set[str] = set()  # and those it hides, by their column or by what the value looks like
        shown[side] = [(c, bool(hidden([c]))) for c in s.key]
        covers.append(any(covered(got[f"k{j}"], hidden([k]), True) for j, k in enumerate(s.key)))
        keys.append(" / ".join(text(got[f"k{j}"], hidden([k]), True) for j, k in enumerate(s.key)))
        (blotted if covers[-1] else plain).update(s.key)  # a key is shown whole or not at all
        for j, f in enumerate(plan.fields):
            cols = f.columns.get(s.asset) or []
            # what the rules call an email or a phone number is one, whatever its column is named
            contact, code = f.kind in ("email", "phone"), f.kind == "id"
            found = [
                text(v, hidden(cols) or contact, code) for v in got[f"f{j}"] or [] if v not in (None, "")
            ]
            out["fields"][j][side] = found
            # the page says that a value is hidden instead of showing its shape, which reads like a value
            out["fields"][j].setdefault("hidden", {})[side] = any(
                covered(v, hidden(cols) or contact, code) for v in got[f"f{j}"] or [] if v not in (None, "")
            )
            if found:
                (blotted if out["fields"][j]["hidden"][side] else plain).update(cols)
            if contact or hidden(cols):
                out["fields"][j]["masked"] = True
            shown[side] += [
                (c, contact or bool(hidden([c]))) for c in cols if c not in {x for x, _ in shown[side]}
            ]
        others = []
        for j, c in enumerate(more, len(plan.fields)):
            vals = [str(v) for v in got[f"f{j}"] or [] if str(v or "").strip()]
            if vals and not any(covered(v, False, False) for v in vals):
                others.append((c, text(vals[0], False, False)))
                shown[side].append((c, False))
        # what the access log says has to be what the page did, value by value (D-123)
        out.setdefault("covered", {})[side] = sorted(blotted - plain)
        out.setdefault("more", []).append(others)
        out[f"{side}_rows"] = n
    for f, x in zip(plan.fields, out["fields"], strict=True):
        if x["verdict"] == "different" and f.kind == "number" and not any(x["hidden"].values()):
            x["verdict"] = "near" if nearly(x["left"], x["right"]) else "different"
    return {**out, "keys": keys, "keys_hidden": covers, "shown": shown}


def groups(g: Gaia, row: Row, most: int, skip: int) -> tuple[int, list[dict[str, Any]]]:
    """(how many there are, ``most`` of them after ``skip``): every group of records that these rules and people's
    answers make one, counted as the table of matches is, the largest first. No value of a record is in it."""
    plan, sid = plan_of(row), str(row["set_id"])
    same, apart = decided(g, sid)
    # the count takes far longer than a page of it, and the pages of one list belong together
    kept: Any = g.extras.setdefault("match_groups", {})
    key = (sid, plan.plan_hash(), tuple(sorted(same)), tuple(sorted(apart)))
    at, got = kept.get(key, (0.0, None))
    if got is None or time.monotonic() - at > KEPT_S:
        got = measure(g, sid, plan, same=same, apart=apart, keep=0)
        if "groups" not in got.checks:
            raise ValueError(" ".join(got.checks["problems"]) or "Gaia couldn't run these rules.")
        if len(kept) > 20:
            kept.clear()
        kept[key] = (time.monotonic(), got)
    m = matcher(g, sid, plan, same, apart, _columns(g, plan))
    out: dict[int, dict[str, Any]] = {}
    total = 0
    for r in g.engine.sql(m.groups(got.rounds, got.overrides, most, skip)):
        total = int(r["total"])
        s = plan.sources[int(r["src"])]
        rules = [int(x) for x in str(r["rules"] or "").split(",") if x]
        one = out.setdefault(
            int(r["at"]),
            {
                "at": int(r["at"]),
                "records": [],
                "by_person": -1 in rules,
                "rules": [plan.rules[i].label() for i in sorted(rules) if i >= 0],
                "fields": [
                    {"name": f.name, "kind": f.kind, "verdict": r[f"v{j}"]} for j, f in enumerate(plan.fields)
                ],
            },
        )
        one["records"].append({"asset": s.asset, "system": s.system, "rid": str(r["rid"])})
    return total, list(out.values())


def labels(
    g: Gaia, row: Row, pairs: list[Row], sensitive: Callable[..., bool]
) -> tuple[dict[tuple[str, str], str], dict[str, tuple[list[str], bool]]]:
    """What tells the records of ``pairs`` apart in a list (D-227): (table, record) -> its key, "" when the key is
    hidden; and per table its key columns and whether they are hidden. One query per table."""
    plan = plan_of(row)
    m = matcher(g, str(row["set_id"]), plan, columns=_columns(g, plan))
    out: dict[tuple[str, str], str] = {}
    shown: dict[str, tuple[list[str], bool]] = {}
    for s in plan.sources:
        rids = sorted({str(p[f"{x}_rid"]) for p in pairs for x in SIDES if str(p[f"{x}_asset"]) == s.asset})
        if not rids:
            continue
        steps = [resolve(m.columns[s.asset], c) for c in s.key]
        hide = any(sensitive(s.asset, x.row[0]) or bool(name_category([*x.row, *x.item][-1])) for x in steps)
        shown[s.asset] = (list(s.key), hide)
        if hide and g.cfg.privacy.mask_pii:
            continue
        for r in g.engine.sql(m.labels(s, rids)):
            vals = [str(r[f"k{j}"]) for j in range(len(s.key))]
            if g.cfg.privacy.mask_pii and any(
                SENSITIVE_VALUE_PATTERNS[p].search(v) for v in vals for p in IN_CODES
            ):
                continue
            out[s.asset, str(r["rid"])] = " / ".join(v[: g.cfg.privacy.max_value_chars] for v in vals)
    return out, shown
