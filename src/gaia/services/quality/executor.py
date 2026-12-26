"""Deterministic rule execution (spec 9.5). No model calls anywhere in this module.

Per asset: one aggregate pass computes every row rule's failure count, freshness ages and the monitor's
column stats (null counts, approximate distinct counts). Dataset rules (unique, referential, custom
dataset SQL) each run one small query. Failure samples are fetched only for failing rules and masked.
When that pass fails because of one rule (it compiles but the data or the engine rejects it), the rules run
in halves until the one at fault stands alone, so only that rule is reported as "could not run".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.domain.rule_words import share
from gaia.domain.scrub import scrub_error
from gaia.domain.sensitivity import NOT_SENSITIVE, Verdict
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity, mask_rows
from gaia.services.profiling import _q, profile_from_rows
from gaia.services.quality.compiler import Compiled, RuleCompileError, compile_rule

log = logging.getLogger(__name__)

ROW_PASS_TAG = "/* gaia:dq-row-pass */"
STAT_PREFIX = "stat:"


@dataclass
class RuleToRun:
    rule_id: str
    version: int
    spec: RuleSpec


@dataclass
class RuleResult:
    rule_id: str
    version: int
    spec: RuleSpec
    rows_checked: int = 0
    rows_failed: int = 0
    fail_rate: float = 0.0
    passed: bool = True
    metric_value: float | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    dimension: str | None = None

    def describe(self) -> str:
        if self.error:
            return f"could not run: {self.error}"
        if self.spec.type == "freshness":
            return (
                f"latest load {self.metric_value:.1f} hours ago"
                if self.metric_value is not None
                else "no data"
            )
        return f"fails {share(self.rows_failed, self.rows_checked)} of rows ({self.rows_failed:,} of {self.rows_checked:,})"


@dataclass
class AssetEvaluation:
    asset_id: str
    row_count: int
    results: list[RuleResult]
    stats: dict[str, float]  # monitor metrics: row_count, null_pct:<col>, distinct:<col>
    schema_snapshot: dict[str, str]
    queries: int = 0
    row_pass_queries: int = 0
    fixes: int = 0  # tested suggestions made for what failed (D-189)
    corrections: int = 0  # corrections drafted for the bad values (D-209)


def _halves(group: list[int]) -> list[list[int]]:
    """``group`` in two parts (one when it has a single member, none when it is empty)."""
    half = (len(group) + 1) // 2
    return [g for g in (group[half:], group[:half]) if g]


def _tolerance(spec: RuleSpec) -> float:
    t = spec.params.get("tolerance", 0)
    return float(t) if isinstance(t, int | float) else 0.0


HOW_MANY = "n"  # beside a repeated value: how many rows have it. A count, not a column of the table
BESIDE = 3  # columns that lead to a row, when its key can't


def _mask_samples(g: Gaia, schema: TableSchema, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Failing-row samples as stored (D-119): one sensitivity check (tags, approved meanings, names, stored
    profile flags); a column the schema doesn't have is treated as sensitive."""
    verdicts = Sensitivity(g).for_schema(schema)
    verdicts.setdefault(HOW_MANY, NOT_SENSITIVE)
    return mask_rows(rows, verdicts, g.cfg.privacy)


def _key_columns(g: Gaia, schema: TableSchema, asset: AssetRef) -> list[str]:
    """The table's own key, so a failing row can be found again (D-227). [] while nobody knows it."""
    if not g.store.table_exists("gaia_table_keys"):
        return []
    has = {c.name.lower(): c.name for c in schema.columns}
    for k in g.store.select(
        "gaia_table_keys", {"asset_id": str(asset), "is_current": True, "kind": "primary"}
    ):
        cols = [str(c).lower() for c in items.loads(k.get("columns_json"), []) or []]
        if cols and k.get("status") not in ("rejected", "retired") and all(c in has for c in cols):
            return [has[c] for c in cols]
    return []


def rows_changed(
    g: Gaia, schema: TableSchema, asset: AssetRef, inner: str, new: Mapping[str, str]
) -> tuple[list[dict[str, Any]], int]:
    """Some of the rows a correction changes, and how many it changes in all: what leads to each row, the value as it was loaded (under the
    column's own name) and ``Becomes``; ``<column> becomes`` for each when it changes two. ``new``: what each
    column becomes. Hidden values are hidden here already."""
    to = {c: "Becomes" if len(new) == 1 else f"{c} becomes" for c in new}
    beside = "".join(f"{_q(x)}, " for x in _beside(g, schema, asset, {c.lower() for c in new}))
    shown = ", ".join([*(_q(c) for c in new), *(f"{x} AS {_q(to[c])}" for c, x in new.items())])
    differs = " OR ".join(f"NOT (CAST({_q(c)} AS STRING) <=> CAST({x} AS STRING))" for c, x in new.items())
    rows = g.engine.sql(
        f"SELECT {beside}{shown}, COUNT(*) OVER () AS _gaia_total FROM {inner} WHERE {differs} "
        f"LIMIT {g.cfg.quality.sample_rows}"
    )
    verdicts = Sensitivity(g).for_schema(schema)
    for c, name in to.items():
        verdicts[name.lower()] = verdicts.get(c.lower(), Verdict(True, ("unknown",)))
    total = int(rows[0]["_gaia_total"]) if rows else 0
    some = [{k: v for k, v in r.items() if k != "_gaia_total"} for r in rows]
    return mask_rows(some, verdicts, g.cfg.privacy), total


def _beside(g: Gaia, schema: TableSchema, asset: AssetRef, own: set[str]) -> list[str]:
    """The columns shown beside the ones a rule is about (``own``), so a person finds the row: the table's key, and
    where that is unknown or its values are hidden, the visible columns that differ most from row to row."""
    key = [k for k in _key_columns(g, schema, asset) if k.lower() not in own]
    hidden = {
        c for c, v in Sensitivity(g).for_schema(schema).items() if v.sensitive and g.cfg.privacy.mask_pii
    }
    if any(k.lower() not in hidden for k in key):
        return key
    kept = g.store.table_exists("gaia_profiles")
    rows = g.store.select("gaia_profiles", {"asset_id": asset.asset_id}) if kept else []
    known = profile_from_rows(asset, rows)
    differ = {c.column_name.lower(): c.distinct_count for c in known.columns} if known else {}
    rest = [c.name for c in schema.columns if c.name.lower() not in own | {k.lower() for k in key}]
    seen = sorted((c for c in rest if c.lower() not in hidden), key=lambda c: -differ.get(c.lower(), 0))
    return [*key, *(seen[:BESIDE] or ([] if key else rest[:BESIDE]))]


def evaluate_asset(
    g: Gaia,
    asset: AssetRef,
    rules: list[RuleToRun],
    *,
    schema: TableSchema | None = None,
    table: str | None = None,
    previous_row_count: int | None = None,
    with_stats: bool = True,
    with_samples: bool = True,
) -> AssetEvaluation:
    engine = g.engine
    schema = schema or g.collector.describe(asset)
    table = table or engine.table_name(asset)
    queries = 0
    results: dict[str, RuleResult] = {}
    compiled: list[tuple[RuleToRun, Compiled]] = []
    for r in rules:
        res = RuleResult(r.rule_id, r.version, r.spec)
        results[r.rule_id] = res
        ref_table = None
        if r.spec.type == "referential":
            try:
                ref_table = engine.table_name(AssetRef.parse(str(r.spec.params.get("ref_asset"))))
            except Exception as e:  # malformed ref_asset
                res.error, res.passed = f"bad ref_asset: {scrub_error(e)}", False
                continue
        try:
            c = compile_rule(r.spec, schema, table, ref_table=ref_table)
        except RuleCompileError as e:
            res.error, res.passed = str(e), False
            continue
        res.dimension = c.dimension
        compiled.append((r, c))

    # --- one pass: row rules + freshness ages + monitor stats ----------------------------------------
    base = ["COUNT(*) AS __n"]
    per_rule: dict[int, str] = {}
    for i, (_, c) in enumerate(compiled):
        if c.kind == "row":
            per_rule[i] = f"SUM(CASE WHEN {c.fail_expr} THEN 1 ELSE 0 END) AS r{i}"
        elif c.kind == "freshness":
            per_rule[i] = f"{c.age_expr} AS a{i}"
    if with_stats:
        for j, col in enumerate(schema.columns):
            q = _q(col.name)
            base.append(f"SUM(CASE WHEN {q} IS NULL THEN 1 ELSE 0 END) AS sn{j}")
            if not col.data_type.lower().startswith(("array", "map", "struct", "binary")):
                base.append(f"approx_count_distinct({q}) AS sd{j}")

    def one_pass(parts: list[str]) -> dict[str, Any]:
        return engine.sql(f"SELECT {ROW_PASS_TAG} {', '.join(parts)} FROM {table}")[0]

    row_passes = 1
    broken: dict[int, str] = {}
    try:
        agg = one_pass([*base, *per_rule.values()])
    except Exception as whole:
        # A rule that compiles can still fail on the data (a pattern the engine rejects, text that isn't a
        # number). It must not take the table's other rules and its score with it. The table's own numbers
        # run first: if the table can't be read that raises again and nothing else is tried. Then the rules
        # run in halves until each one at fault stands alone. Only this path costs more than one pass.
        log.warning(
            "the checks on %s failed as one query; finding the rule at fault: %s",
            asset.asset_id,
            scrub_error(whole, 300),
        )
        agg = one_pass(base)
        row_passes += 1
        pending = _halves(list(per_rule))
        while pending:
            group = pending.pop()
            row_passes += 1
            try:
                agg.update(one_pass([per_rule[i] for i in group]))
            except Exception as e:
                if len(group) > 1:
                    pending += _halves(group)
                    continue
                broken[group[0]] = scrub_error(e, 500)  # platform errors can quote row values (D-121)
                log.warning("rule %s failed to run: %s", compiled[group[0]][0].rule_id, broken[group[0]])
    queries += row_passes
    n = int(agg["__n"] or 0)

    for i, (r, c) in enumerate(compiled):
        res = results[r.rule_id]
        try:
            if i in broken:
                res.error = broken[i]
            elif c.kind == "row":
                res.rows_checked = n
                res.rows_failed = int(agg.get(f"r{i}") or 0)
            elif c.kind == "freshness":
                age = agg.get(f"a{i}")
                res.rows_checked = 1
                res.metric_value = None if age is None else round(float(age), 3)
                res.rows_failed = (
                    0 if age is not None and float(age) <= float(r.spec.params["max_age_hours"]) else 1
                )
            elif r.spec.type == "row_count_change":
                res.rows_checked = 1
                if previous_row_count:
                    change = abs(n - previous_row_count) / previous_row_count * 100
                    res.metric_value = round(change, 3)
                    res.rows_failed = int(change > float(r.spec.params["max_change_pct"]))
            elif c.count_sql:
                row = engine.sql(c.count_sql)[0]
                queries += 1
                res.rows_checked = int(row.get("checked") or 0)
                res.rows_failed = int(row.get("failed") or 0)
        except Exception as e:  # a broken rule must not stop the others
            res.error = scrub_error(e, 500)  # platform errors can quote row values (D-121)
            log.warning("rule %s failed to run: %s", r.rule_id, res.error)
        res.fail_rate = res.rows_failed / res.rows_checked if res.rows_checked else 0.0
        if res.metric_value is None and c.kind != "freshness" and r.spec.type != "row_count_change":
            res.metric_value = round(res.fail_rate, 6)
        res.passed = res.error is None and res.fail_rate <= _tolerance(r.spec)
        if not res.passed and res.error is None and with_samples:
            sql = None
            limit = g.cfg.quality.sample_rows
            if c.kind == "row":
                names = {x.lower(): x for x in c.columns if x}
                shown = [*(_beside(g, schema, asset, set(names)) if names else []), *names.values()]
                cols = ", ".join(_q(x) for x in shown) if names else ""
                sql = f"SELECT {cols or '*'} FROM {table} WHERE {c.fail_expr} LIMIT {limit}"
            elif c.sample_sql:
                sql = c.sample_sql.format(limit=limit)
                if r.spec.type == "referential":  # one value alone doesn't lead anyone to the row
                    more = _beside(g, schema, asset, {str(r.spec.column or "").lower()})
                    sql = sql.replace("SELECT t.", f"SELECT {''.join(f't.{_q(x)}, ' for x in more)}t.", 1)
            if sql:
                try:
                    res.samples = _mask_samples(g, schema, engine.sql(sql))
                    queries += 1
                except Exception as e:
                    log.warning("samples for %s failed: %s", r.rule_id, e)

    stats: dict[str, float] = {"row_count": float(n)}
    if with_stats:
        for j, col in enumerate(schema.columns):
            stats[f"null_pct:{col.name}"] = round(int(agg.get(f"sn{j}") or 0) / n, 6) if n else 0.0
            if agg.get(f"sd{j}") is not None:
                stats[f"distinct:{col.name}"] = float(agg[f"sd{j}"])
    snapshot = {c.name: c.data_type for c in schema.columns}
    return AssetEvaluation(asset.asset_id, n, list(results.values()), stats, snapshot, queries, row_passes)


# --- persistence -------------------------------------------------------------------------------------
def result_rows(ev: AssetEvaluation, run_id: str) -> list[dict[str, Any]]:
    at = items.now()
    rows = [
        {
            "run_id": run_id,
            "rule_id": r.rule_id,
            "rule_version": r.version,
            "asset_id": ev.asset_id,
            "evaluated_at": at,
            "rows_checked": r.rows_checked,
            "rows_failed": r.rows_failed,
            "fail_rate": round(r.fail_rate, 6),
            "passed": r.passed,
            "metric_value": r.metric_value,
            "samples_json": json.dumps({"error": r.error} if r.error else r.samples, default=str),
        }
        for r in ev.results
    ]
    for key, value in ev.stats.items():
        rows.append(
            {
                "run_id": run_id,
                "rule_id": STAT_PREFIX + key,
                "rule_version": 0,
                "asset_id": ev.asset_id,
                "evaluated_at": at,
                "rows_checked": ev.row_count,
                "rows_failed": None,
                "fail_rate": None,
                "passed": None,
                "metric_value": value,
                "samples_json": None,
            }
        )
    rows.append(
        {
            "run_id": run_id,
            "rule_id": STAT_PREFIX + "schema",
            "rule_version": 0,
            "asset_id": ev.asset_id,
            "evaluated_at": at,
            "rows_checked": ev.row_count,
            "rows_failed": None,
            "fail_rate": None,
            "passed": None,
            "metric_value": float(len(ev.schema_snapshot)),
            "samples_json": json.dumps(ev.schema_snapshot),
        }
    )
    return rows
