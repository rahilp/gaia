"""A tested suggestion for a failing rule (D-189).

When an approved rule fails, one of two things is true: the data is wrong, or the rule is out of date. This is
the second case, worked out by the check run with no model call: a new code as common as the ones already
accepted, values longer than the limit, numbers outside the range for a real share of rows. The suggestion is
the corrected rule, run against the data so it says how many rows would still fail. A person applies it with
one click; that is a new approved version like any change. Wrong data is ``correct``'s job (D-209).

Values of a sensitive column are never read into a suggestion.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef, TableSchema
from gaia.domain.business_rules import true_elsewhere
from gaia.domain.contracts import RuleSpec
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity, mask_value
from gaia.services.profiling import _q
from gaia.services.quality.advice import too_many
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset

log = logging.getLogger(__name__)

TABLE = "gaia_dq_fixes"
CORRECT = "correct_rule"
SUGGESTED, APPLIED, DISMISSED = "suggested", "applied", "dismissed"
MAX_DISTINCT = 200  # more values than this and the column isn't a list of codes
MAX_SHOWN = 6
MAX_NEW = 10
COMMON_SHARE = 0.005  # a new value on this share of rows is not a typo
SYSTEMATIC_SHARE = 0.01  # out-of-range or too-long rows on this share mean the rule is behind, not the data
NUMERIC = ("tinyint", "smallint", "int", "integer", "bigint", "long", "float", "double", "decimal", "numeric")


@dataclass
class Fix:
    kind: str
    summary: str
    edits: dict[str, Any] | None = None  # what ``ReviewService.change`` takes
    after_failed: int | None = None  # rows that would still fail
    detail: list[dict[str, Any]] = field(default_factory=list)  # the values behind it, with row counts

    @property
    def fix_hash(self) -> str:
        text = items.dumps([self.kind, self.edits, None])
        return hashlib.sha256(text.encode()).hexdigest()[:32]


def ready(g: Gaia) -> bool:
    return bool(g.cfg.quality.suggest_fixes) and g.store.table_exists(TABLE)


NEAR_SHARE = 0.5  # of the range's width: a value this close outside it is unusual, not impossible


def _n(x: int, one: str, many: str | None = None) -> str:
    return f"{x:,} {one if x == 1 else many or one + 's'}"


def _quoted(values: list[str]) -> str:
    shown = [f"'{v}'" for v in values[:MAX_SHOWN]]
    more = len(values) - len(shown)
    if more > 0:
        return ", ".join(shown) + f" and {more} more"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _plain(g: Gaia, values: list[str]) -> bool:
    """No value looks personal (an email, a card number) even though the column isn't flagged."""
    return all(mask_value(v, sensitive_column=False, privacy=g.cfg.privacy) == v for v in values)


def _tested(
    g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult, params: dict
) -> int | None:
    """Rows the corrected rule fails on the data as it is now. None when it couldn't run."""
    spec = RuleSpec(**{**res.spec.model_dump(), "params": params})
    ev = evaluate_asset(
        g,
        asset,
        [RuleToRun(res.rule_id, res.version, spec)],
        schema=schema,
        table=table,
        with_stats=False,
        with_samples=False,
    )
    got = ev.results[0]
    return None if got.error else int(got.rows_failed)


def _accepted_values(g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult) -> list[Fix]:
    col = _q(str(res.spec.column))
    accepted = [str(v) for v in res.spec.params.get("values") or []]
    rows = g.engine.sql(
        f"SELECT CAST({col} AS STRING) AS v, COUNT(*) AS n FROM {table} WHERE {col} IS NOT NULL "
        f"GROUP BY 1 ORDER BY n DESC, v LIMIT {MAX_DISTINCT + 1}"
    )
    if len(rows) > MAX_DISTINCT:
        return []
    counts = {str(r["v"]): int(r["n"]) for r in rows}
    failing = {v: n for v, n in counts.items() if v not in accepted}
    if not failing or not _plain(g, list(failing)):
        return []
    from gaia.services.quality.correct import NOTHING, match

    # An accepted value written differently, or a word for nothing, is wrong data and not a new code
    variants = {v for v in failing if match(v, accepted) or v.strip().casefold() in NOTHING}
    # A new value is a code, not a typo, when a real share of rows use it or it is as common as one the
    # rule already accepts. Never fewer than three rows.
    used = [counts[a] for a in accepted if counts.get(a)]
    common = max(3, math.ceil(COMMON_SHARE * res.rows_checked))
    if used:
        common = min(common, max(3, min(used)))
    new = [v for v, n in failing.items() if v not in variants and v.strip() and n >= common]
    out: list[Fix] = []
    if 0 < len(new) <= MAX_NEW:  # more than that and the column isn't the short list the rule thinks it is
        params = {**res.spec.params, "values": [*res.spec.params["values"], *new]}
        after = _tested(g, asset, schema, table, res, params)
        if after is not None:
            rows_new = sum(failing[v] for v in new)
            left = "the rule passes" if after == 0 else f"{_n(after, 'row')} would still fail"
            out.append(
                Fix(
                    CORRECT,
                    f"Also accept {_quoted(new)}. {_n(rows_new, 'row uses', 'rows use')} "
                    f"{'it' if len(new) == 1 else 'them'}, too many to be typing mistakes, so "
                    f"{'it looks like a new code' if len(new) == 1 else 'they look like new codes'}. "
                    f"With this {left}.",
                    edits={"params_json": items.dumps(params)},
                    after_failed=after,
                    detail=[{"value": v, "rows": failing[v]} for v in new],
                )
            )
    return out


def _systematic(res: RuleResult) -> bool:
    return res.rows_checked > 0 and res.rows_failed / res.rows_checked >= SYSTEMATIC_SHARE


def _many(g: Gaia, res: RuleResult) -> str:
    """What the share of rows says, by the same yardstick as everywhere."""
    if too_many(res.rows_failed, res.rows_checked, g.cfg.quality.max_dryrun_fail_rate):
        return ", which is too many to be mistakes"
    return ""


def _max_length(g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult) -> list[Fix]:
    if not _systematic(res):
        return []  # a few long values are the data's problem
    col = _q(str(res.spec.column))
    longest = g.engine.sql(f"SELECT MAX(length(CAST({col} AS STRING))) AS m FROM {table}")[0]["m"]
    if longest is None or int(longest) <= int(res.spec.params.get("max") or 0):
        return []
    params = {**res.spec.params, "max": int(longest)}
    after = _tested(g, asset, schema, table, res, params)
    if after is None:
        return []
    return [
        Fix(
            CORRECT,
            f"Allow up to {int(longest):,} characters. {_n(res.rows_failed, 'row is', 'rows are')} longer "
            f"than the {int(res.spec.params['max']):,} the rule allows{_many(g, res)}. The column may have been "
            "widened where it is loaded. Apply this only if those values are complete and right. With this the rule "
            "passes.",
            edits={"params_json": items.dumps(params)},
            after_failed=after,
        )
    ]


def _range(g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult) -> list[Fix]:
    c = schema.column(str(res.spec.column))
    p = res.spec.params
    if c is None or not c.data_type.lower().startswith(NUMERIC):
        return []
    col = _q(c.name)
    got = g.engine.sql(f"SELECT MIN({col}) AS lo, MAX({col}) AS hi FROM {table}")[0]
    lo, hi = got.get("lo"), got.get("hi")
    if not _systematic(res) and not _just_outside(p, lo, hi):
        return []
    params, said = dict(p), []
    if p.get("min") is not None and lo is not None and float(lo) < float(p["min"]):
        params.update(min=_number(lo), exclusive_min=False)
        said.append(f"from {_number(lo):,}")
    if p.get("max") is not None and hi is not None and float(hi) > float(p["max"]):
        params.update(max=_number(hi), exclusive_max=False)
        said.append(f"up to {_number(hi):,}")
    if not said:
        return []
    after = _tested(g, asset, schema, table, res, params)
    if after is None:
        return []
    if not _systematic(res):
        return [
            Fix(
                CORRECT,
                f"Allow {' and '.join(said)}. {_n(res.rows_failed, 'row is', 'rows are')} just outside the usual "
                "range, close enough to be real values, so the range looks too tight. Look at the rows first. "
                "With this the rule passes.",
                edits={"params_json": items.dumps(params)},
                after_failed=after,
            )
        ]
    share = res.rows_failed / res.rows_checked
    return [
        Fix(
            CORRECT,
            f"Allow {' and '.join(said)}. {_n(res.rows_failed, 'row is', 'rows are')} outside the range "
            f"({share:.0%} of the table){_many(g, res)}. Apply this only if those "
            "values are real, such as refunds or corrections. With this the rule passes.",
            edits={"params_json": items.dumps(params)},
            after_failed=after,
        )
    ]


def too_tight(rule: Mapping[str, Any], f: Mapping[str, Any]) -> bool:
    """Whether this suggestion widens a usual range that a few values only just miss: the one Gaia recommends itself."""
    seen, bad = int(f.get("rows_checked") or 0), int(f.get("before_failed") or 0)
    return (
        rule.get("rule_type") == "range" and 0 < bad < SYSTEMATIC_SHARE * seen and bool(f.get("edits_json"))
    )


def _just_outside(p: dict[str, Any], lo: Any, hi: Any) -> bool:
    """A usual range (both ends set) that a few values only just miss. A limit a person gave on one side, and a
    first negative value where there were none, stay the data's problem (D-269)."""
    if p.get("min") is None or p.get("max") is None or lo is None or hi is None:
        return False
    low, high, lo, hi = float(p["min"]), float(p["max"]), float(lo), float(hi)
    near = NEAR_SHARE * (high - low)
    return near > 0 and lo >= low - near and hi <= high + near and not lo < 0 <= low


def _number(x: Any) -> int | float:
    f = float(x)
    return int(f) if f.is_integer() else f


def _left(after: int) -> str:
    return "the rule passes" if after == 0 else f"{_n(after, 'row')} would still fail"


def _comparison(g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult) -> list[Fix]:
    """Two columns compared the wrong way round, or a comparison that should allow equal values. Only the number of
    rows that would still fail is read, never a value."""
    p = res.spec.params
    op = str(p.get("op", ">="))
    if op in STRICT:
        params = {**p, "op": STRICT[op]}
        after = _tested(g, asset, schema, table, res, params)
        if after is not None and after <= 0.1 * res.rows_failed:
            return [
                Fix(
                    CORRECT,
                    f"Allow equal values. {_n(res.rows_failed - after, 'row has', 'rows have')} the same value in both "
                    f"columns. With this {_left(after)}.",
                    edits={"params_json": items.dumps(params)},
                    after_failed=after,
                )
            ]
    if op in REVERSED and res.rows_checked and res.rows_failed >= 0.5 * res.rows_checked:
        params = {**p, "op": REVERSED[op]}
        after = _tested(g, asset, schema, table, res, params)
        if after is not None and after <= 0.05 * res.rows_checked:
            return [
                Fix(
                    CORRECT,
                    f"Turn the comparison around. The rule fails on {res.rows_failed / res.rows_checked:.0%} of the "
                    "rows, so it was probably written the wrong way round. "
                    f"With this {_left(after)}.",
                    edits={"params_json": items.dumps(params)},
                    after_failed=after,
                )
            ]
    return []


def about_some(rule: RuleSpec) -> dict[str, Any] | None:
    """The settings of "when A then B" that was written as "A and B", corrected, or None: rows the sentence isn't
    about don't break the rule."""
    condition = str(rule.params.get("row_condition") or "")
    if rule.type != "custom_sql" or not condition or not rule.description:
        return None
    fixed = true_elsewhere(rule.description, condition)
    return {**rule.params, "row_condition": fixed} if fixed else None


def _custom(g: Gaia, asset: AssetRef, schema: TableSchema, table: str, res: RuleResult) -> list[Fix]:
    params = about_some(res.spec)
    after = _tested(g, asset, schema, table, res, params) if params else None
    if params is None or after is None or after >= res.rows_failed:
        return []
    other = res.rows_failed - after
    return [
        Fix(
            CORRECT,
            f"Check only the rows the rule is about. {_n(other, 'row that breaks', 'rows that break')} it now "
            f"{'is' if other == 1 else 'are'} about something else, and the rule says nothing about "
            f"{'it' if other == 1 else 'them'}. With this {_left(after)}.",
            edits={"params_json": items.dumps(params)},
            after_failed=after,
        )
    ]


STRICT = {">": ">=", "<": "<="}
REVERSED = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}
_BY_TYPE = {
    "accepted_values": _accepted_values,
    "max_length": _max_length,
    "range": _range,
    "column_comparison": _comparison,
    "custom_sql": _custom,
}


def suggest(
    g: Gaia, asset: AssetRef, schema: TableSchema, res: RuleResult, *, table: str | None = None
) -> list[Fix]:
    """Suggestions for one failing result. Empty when Gaia can't tell, or mustn't look at the values."""
    how = _BY_TYPE.get(res.spec.type)
    if how is None or res.passed or res.error or not res.rows_failed:
        return []
    if res.spec.type in ("column_comparison", "custom_sql"):  # only counts are read
        return how(g, asset, schema, table or g.engine.table_name(asset), res)
    if not res.spec.column:
        return []
    if Sensitivity(g).verdict(asset.asset_id, schema.column(res.spec.column) or res.spec.column).sensitive:
        return []
    return how(g, asset, schema, table or g.engine.table_name(asset), res)


def record(
    g: Gaia, asset: AssetRef, results: list[RuleResult], run_id: str, *, table: str | None = None
) -> int:
    """After a check run: replace this table's open suggestions with what its failing rules need now. A
    suggestion a person dismissed isn't made again. Never fails the run."""
    if not ready(g):
        return 0
    made = 0
    try:
        checked = [r.rule_id for r in results]
        if not checked:
            return 0
        old = g.store.select(TABLE, {"rule_id": checked})
        dismissed = {(str(r["rule_id"]), str(r["fix_hash"])) for r in old if r["status"] == DISMISSED}
        if any(r["status"] == SUGGESTED for r in old):
            g.store.delete(TABLE, {"rule_id": checked, "status": SUGGESTED})
        failing = [r for r in results if not r.passed and not r.error and r.spec.type in _BY_TYPE]
        if not failing:
            return 0
        schema = g.collector.describe(asset)
        rows: list[Row] = []
        for res in failing:
            try:
                fixes = suggest(g, asset, schema, res, table=table)
            except Exception as e:
                log.warning("no suggestion for %s: %s", res.rule_id, scrub_error(e, 300))
                continue
            for f in fixes:
                if (res.rule_id, f.fix_hash) in dismissed:
                    continue
                rows.append(
                    {
                        "fix_id": items.new_id(),
                        "rule_id": res.rule_id,
                        "rule_version": res.version,
                        "asset_id": asset.asset_id,
                        "run_id": run_id,
                        "kind": f.kind,
                        "summary": f.summary,
                        "detail_json": items.dumps(f.detail),
                        "edits_json": items.dumps(f.edits) if f.edits else None,
                        "rows_checked": res.rows_checked,
                        "before_failed": res.rows_failed,
                        "after_failed": f.after_failed,
                        "fix_hash": f.fix_hash,
                        "status": SUGGESTED,
                        "created_at": items.now(),
                    }
                )
        if rows:
            g.store.insert(TABLE, rows)
        made = len(rows)
    except Exception as e:
        log.warning("fix suggestions skipped for %s: %s", asset.asset_id, scrub_error(e, 300))
    return made


def open_for(g: Gaia, rule_ids: list[str] | None = None) -> dict[str, list[Row]]:
    """Open suggestions by rule, corrected rules first. Only for the rule version they were made for."""
    if not ready(g):
        return {}
    where: Row = {"status": SUGGESTED}
    if rule_ids is not None:
        if not rule_ids:
            return {}
        where["rule_id"] = rule_ids
    current = {
        str(r["rule_id"]): int(r["version"])
        for r in g.store.select("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]})
    }
    out: dict[str, list[Row]] = {}
    for r in g.store.select(TABLE, where, order_by="created_at"):
        if current.get(str(r["rule_id"])) == int(r["rule_version"]):
            out.setdefault(str(r["rule_id"]), []).append(r)
    for rows in out.values():
        rows.sort(key=lambda r: r["kind"] != CORRECT)
    return out


def get(g: Gaia, fix_id: str) -> Row:
    rows = g.store.select(TABLE, {"fix_id": fix_id}) if g.store.table_exists(TABLE) else []
    if not rows:
        raise KeyError(f"no suggestion {fix_id}")
    return rows[0]


def decided(g: Gaia, fix_id: str, status: str, actor: str) -> None:
    g.store.update(
        TABLE, {"status": status, "decided_by": actor, "decided_at": items.now()}, {"fix_id": fix_id}
    )
