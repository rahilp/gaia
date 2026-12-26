"""Reconciliation (spec 10.8 #15): the target against its sources, beyond row counts. Amount sums by month,
distinct business keys, and a row-by-row comparison of a sample of keys. Out of tolerance fails validation,
and an artifact that failed validation can't be written."""

from __future__ import annotations

import contextlib
import re
from typing import Any

from sqlglot import exp

from gaia.domain.mapping import TargetColumn, TargetModel, sql_type
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping.listrows import ListRows
from gaia.services.mapping.reads import as_sql, reads
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.profiling import _q

AMOUNT = ("double", "float", "decimal", "bigint", "int", "smallint")
SIMPLE = {"direct", "cast", "rename", "default"}  # one source column, value carried over
_SUM = re.compile(r"^\s*SUM\s*\((.+)\)\s*$", re.I | re.S)


def _source_col(
    m: dict[str, Any] | None, aliases: dict[str, str], rows: ListRows | None = None
) -> str | None:
    """How the source side reads a column that is only copied: from the source the mapping names, not from its
    SQL, so SQL that reads something else shows up as a difference."""
    if not m or m["transform_type"] not in SIMPLE or m["status"] not in ("approved", "published"):
        return None
    refs = items.loads(m["source_refs_json"], []) or []
    if len(refs) != 1:
        return None
    if any(not r.copied and _through_an_item(str(m["transform_expr"])) for r in reads(m["transform_expr"])):
        return None  # lines[0].sku: the item has no name to compare by
    return as_sql(refs[0], aliases, rows)


def _through_an_item(expr: str) -> bool:
    """The whole expression is a column followed down through an index or a key."""
    node: Any = sqlsafe.parse_one(expr)
    while isinstance(node, exp.Dot | exp.Bracket):
        node = node.this
    return isinstance(node, exp.Column)


def _before_formula(expr: str, by_alias: dict[str, set[str]]) -> tuple[str, str] | None:
    """(the column's name, its SQL) when a formula works a number out from exactly one column. The formula stands on
    both sides of the comparison, so only the column as it is in the source shows what the formula changed."""
    with contextlib.suppress(ExprError, sqlsafe.UnsafeSQL):
        tree = sqlsafe.parse_one(qualify_expr(expr, by_alias)[0])
        while isinstance(tree, exp.Paren | exp.Cast):
            tree = tree.this
        cols = {c.sql(dialect="databricks"): c for c in tree.find_all(exp.Column)}
        if not isinstance(tree, exp.Column) and len(cols) == 1:
            sql, col = next(iter(cols.items()))
            return col.name, sql
    return None


def _default(c: TargetColumn) -> str | bool | None:
    """The column's default as it goes into the SQL; None when it has none, False when it can't be used."""
    if c.null_policy != "default" or c.default is None:
        return None
    try:
        return sqlsafe.standalone(c.default)
    except sqlsafe.UnsafeSQL:
        return False


def spec(
    model: TargetModel,
    maps: dict[str, dict[str, Any]],
    aliases: dict[str, str],
    by_alias: dict[str, set[str]],
    frm: str,
    conds: list[str],
    keys: dict[str, str],
    order: str | None,
    agg_exprs: dict[str, str],
    rows: ListRows | None = None,
) -> dict[str, Any]:
    """SQL for the source side, built from the same FROM and filters as the code. ``keys`` maps business
    key columns to their expressions; ``order`` is the dedupe order (None when keys aren't deduped)."""
    src: dict[str, str] = {}
    for c in model.columns:
        if c.name.lower() in agg_exprs:
            m = _SUM.match(agg_exprs[c.name.lower()])
            if m:
                with contextlib.suppress(ExprError):
                    src[c.name] = qualify_expr(m.group(1), by_alias)[0]
            continue
        s = _source_col(maps.get(c.name.lower()), aliases, rows)
        if s:
            src[c.name] = s
    dates = [c for c in model.columns if c.type in ("date", "timestamp") and c.name in src]
    # in a summary the day is part of the key, and another date is a detail such as when the store opened
    period = next((c.name for c in dates if c.business_key == bool(agg_exprs)), None)
    amounts = [
        c.name
        for c in model.columns
        if c.name in src
        and c.type.split("(")[0] in AMOUNT
        and not c.business_key
        and c.name != period
        # a summary has a number it doesn't add up, such as the store's size, once for many source rows
        and (not agg_exprs or c.name.lower() in agg_exprs)
    ]
    sample = [
        c.name
        for c in model.columns
        if c.name in src
        and not c.business_key
        and c.name.lower() not in agg_exprs
        and (maps.get(c.name.lower()) or {}).get("transform_type") != "default"  # COALESCE changes nulls
        and _default(c) is not False  # a default that can't be used stops the code (target.finish)
    ]
    # in a summary, an amount taken over as it is stands once for several source rows: compared row by row, not added
    once = [
        c.name
        for c in model.columns
        if agg_exprs and c.name in sample and c.type.split("(")[0] in AMOUNT and c.name != period
    ]
    raw: dict[str, tuple[str, str]] = {}
    for c in model.columns:
        k, held = c.name.lower(), maps.get(c.name.lower()) or {}
        if c.type.split("(")[0] not in AMOUNT or c.business_key or c.name == period:
            continue
        summed = _SUM.match(agg_exprs.get(k, ""))
        if summed or (not agg_exprs and held.get("status") in ("approved", "published")):
            formula = summed.group(1) if summed else str(held.get("transform_expr") or "")
            if formula and (got := _before_formula(formula, by_alias)):
                raw[c.name] = got
    where = f" WHERE {' AND '.join(conds)}" if conds else ""
    cols = [f"{e} AS k{i}" for i, e in enumerate(keys.values())]
    if period:
        cols.append(f"{src[period]} AS gaia_period")
    cols += [f"{src[a]} AS a{i}" for i, a in enumerate(amounts)]
    for i, n in enumerate(sample):
        tc = model.column(n)
        assert tc is not None
        v = f"CAST({src[n]} AS {sql_type(tc.type)})"
        if default := _default(tc):
            v = f"COALESCE({v}, CAST({default} AS {sql_type(tc.type)}))"
        cols.append(f"CAST({v} AS STRING) AS c{i}")
    cols += [f"{sql} AS r{i}" for i, (_, sql) in enumerate(raw.values())]
    rn = ""
    if order and keys:
        rn = f", ROW_NUMBER() OVER (PARTITION BY {', '.join(keys.values())} ORDER BY {order}) AS gaia_rn"
    inner = f"SELECT {', '.join(cols) or '1 AS one'}{rn} {frm}{where}"
    one = " WHERE gaia_rn = 1" if rn else ""
    per = "date_trunc('MONTH', CAST(gaia_period AS TIMESTAMP))" if period else "CAST(NULL AS TIMESTAMP)"
    sums = ", ".join(f"SUM(CAST(a{i} AS DOUBLE)) AS a{i}" for i in range(len(amounts)))
    out: dict[str, Any] = {"period": period, "amounts": amounts, "sample": sample, "keys": list(keys)}
    if once:
        out["not_added"] = once
    if amounts:
        out["source_sql"] = f"SELECT {per} AS period, {sums} FROM ({inner}) s{one} GROUP BY 1"
        if rn:
            out["all_rows_sql"] = f"SELECT {per} AS period, {sums} FROM ({inner}) s GROUP BY 1"
    if raw:
        out["raw"] = [{"column": c, "source_column": name} for c, (name, _) in raw.items()]
        # a text that isn't a number counts as none: a formula may read one to work a number out
        adds = ", ".join(f"SUM(TRY_CAST(CAST(r{i} AS STRING) AS DOUBLE)) AS r{i}" for i in range(len(raw)))
        out["raw_sql"] = f"SELECT {adds} FROM ({inner}) s{one}"
    if keys:
        kl = ", ".join(f"k{i}" for i in range(len(keys)))
        out["keys_sql"] = f"SELECT COUNT(DISTINCT {kl}) AS n FROM ({inner}) s"
        if sample:
            out["sample_sql"] = f"SELECT * FROM ({inner}) s{one}"
    return out


def _period(v: Any) -> str:
    return str(v)[:7] if v is not None else "all"


def _raw_totals(g: Gaia, rec: dict[str, Any], view: str) -> list[dict[str, Any]]:
    """Each source column a formula reads, added up as it is, beside what the new table has. Never a failure: a
    formula is there to change a number. A column that holds no numbers is left out."""
    names = [r["column"] for r in rec["raw"]]
    adds = ", ".join(f"SUM(CAST({_q(c)} AS DOUBLE)) AS t{i}" for i, c in enumerate(names))
    was = g.engine.sql(rec["raw_sql"])[0]
    now = g.engine.sql(f"SELECT {adds} FROM {view}")[0]
    return [
        {**r, "source": round(float(was[f"r{i}"]), 2), "target": round(float(now[f"t{i}"] or 0), 2)}
        for i, r in enumerate(rec["raw"])
        if was.get(f"r{i}") is not None
    ]


def check(g: Gaia, rec: dict[str, Any], view: str, rejected: int) -> dict[str, Any]:
    """Compare the target (``view``) with the source side of ``rec``."""
    cfg = g.cfg.mapping
    tol = cfg.reconcile_tolerance
    out: dict[str, Any] = {"ok": True, "tolerance": tol}
    amounts, period = rec["amounts"], rec["period"]
    if amounts and rec.get("source_sql"):
        per = f"date_trunc('MONTH', CAST({_q(period)} AS TIMESTAMP))" if period else "CAST(NULL AS TIMESTAMP)"
        tsql = (
            f"SELECT {per} AS period, "
            + ", ".join(f"SUM(CAST({_q(a)} AS DOUBLE)) AS a{i}" for i, a in enumerate(amounts))
            + f" FROM {view} GROUP BY 1"
        )
        src = {_period(r["period"]): r for r in g.engine.sql(rec["source_sql"])}
        tgt = {_period(r["period"]): r for r in g.engine.sql(tsql)}
        allr = (
            {_period(r["period"]): r for r in g.engine.sql(rec["all_rows_sql"])}
            if rec.get("all_rows_sql")
            else {}
        )
        rows = []
        for p in sorted(set(src) | set(tgt)):
            for i, a in enumerate(amounts):
                s = float((src.get(p) or {}).get(f"a{i}") or 0.0)
                t = float((tgt.get(p) or {}).get(f"a{i}") or 0.0)
                diff = abs(t - s) / abs(s) if s else (0.0 if not t else 1.0)
                row = {
                    "period": p,
                    "column": a,
                    "source": round(s, 2),
                    "target": round(t, 2),
                    "diff_pct": round(diff * 100, 4),
                }
                dup = float((allr.get(p) or {}).get(f"a{i}") or 0.0) - s if allr else 0.0
                if abs(dup) > 0.005:
                    row["collapsed_duplicates"] = round(dup, 2)
                row["ok"] = diff <= tol
                rows.append(row)
        out["amounts"] = rows
        out["ok"] &= all(r["ok"] for r in rows)
    if rec.get("raw_sql"):
        out["raw"] = _raw_totals(g, rec, view)
    if rec.get("keys_sql"):
        s = int(g.engine.sql(rec["keys_sql"])[0]["n"] or 0)
        kl = ", ".join(_q(k) for k in rec["keys"])
        t = int(g.engine.sql(f"SELECT COUNT(DISTINCT {kl}) AS n FROM {view}")[0]["n"] or 0)
        out["distinct_keys"] = {"source": s, "target": t, "left_out_by_null_policy": rejected}
        out["ok"] &= t + rejected == s
    if rec.get("sample_sql"):
        n = g.cfg.mapping.reconcile_sample
        keys = [_q(k) for k in rec["keys"]]
        tcols = ", ".join(
            [f"{k} AS k{i}" for i, k in enumerate(keys)]
            + [f"CAST({_q(c)} AS STRING) AS c{i}" for i, c in enumerate(rec["sample"])]
        )
        on = " AND ".join(f"t.k{i} <=> s.k{i}" for i in range(len(keys)))
        miss = ", ".join(
            f"SUM(CASE WHEN NOT (t.c{i} <=> s.c{i}) THEN 1 ELSE 0 END) AS m{i}"
            for i in range(len(rec["sample"]))
        )
        sql = (
            f"SELECT COUNT(*) AS n, SUM(CASE WHEN s.k0 IS NULL THEN 1 ELSE 0 END) AS unmatched, {miss} FROM "
            f"(SELECT {tcols} FROM {view} ORDER BY xxhash64({', '.join(keys)}) LIMIT {n}) t "
            f"LEFT JOIN ({rec['sample_sql']}) s ON {on}"
        )
        r = g.engine.sql(sql)[0]
        mism = {c: int(r.get(f"m{i}") or 0) for i, c in enumerate(rec["sample"]) if r.get(f"m{i}")}
        out["sample"] = {
            "rows": int(r["n"] or 0),
            "keys_not_in_source": int(r["unmatched"] or 0),
            "columns": rec["sample"],
            "mismatches": mism,
        }
        if rec.get("not_added"):
            out["not_added"] = rec["not_added"]
        out["ok"] &= not mism and not r["unmatched"]
    return out
