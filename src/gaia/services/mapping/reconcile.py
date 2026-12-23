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
from gaia.services.mapping.joins import colref
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.profiling import _q

AMOUNT = ("double", "float", "decimal", "bigint", "int", "smallint")
SIMPLE = {"direct", "cast", "rename", "default"}  # one source column, value carried over
_SUM = re.compile(r"^\s*SUM\s*\((.+)\)\s*$", re.I | re.S)


def _source_col(
    m: dict[str, Any] | None,
    aliases: dict[str, str],
    by_alias: dict[str, set[str]],
    of_list: dict[str, str] | None = None,
) -> str | None:
    """How the source side reads a column that is only copied. ``of_list``: the columns added for the items of a
    list -> the list's own column."""
    if not m or m["transform_type"] not in SIMPLE or m["status"] not in ("approved", "published"):
        return None
    refs = items.loads(m["source_refs_json"], []) or []
    if len(refs) != 1:
        return None
    if refs[0].count(".") != 3 or _part_of(refs[0], str(m["transform_expr"] or ""), of_list or {}):
        # a field inside a column, an item of a list, or a name with a dot (D-215)
        if m["transform_type"] not in ("direct", "rename"):
            return None
        try:
            return qualify_expr(str(m["transform_expr"]), by_alias)[0]
        except ExprError:
            return None
    asset = ".".join(refs[0].split(".")[:3]).lower()
    al = {a.lower(): v for a, v in aliases.items()}
    return colref(al[asset], refs[0].split(".")[-1]) if asset in al else None


def _part_of(ref: str, expr: str, of_list: dict[str, str]) -> bool:
    """The mapping names a column as its source and copies a field inside it, or an item of it."""
    try:
        tree = sqlsafe.parse_one(expr)
    except sqlsafe.UnsafeSQL:
        return False
    if not isinstance(tree, exp.Column):
        return False
    column = ref.split(".")[-1].lower()
    parts = [p.name.lower() for p in tree.parts]
    return (len(parts) > 2 and parts[1] == column) or any(of_list.get(p) == column for p in parts[:2])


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
    of_list: dict[str, str] | None = None,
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
        s = _source_col(maps.get(c.name.lower()), aliases, by_alias, of_list)
        if s:
            src[c.name] = s
    period = next(
        (
            c.name
            for c in model.columns
            if c.type in ("date", "timestamp") and c.name in src and not c.business_key
        ),
        None,
    )
    amounts = [
        c.name
        for c in model.columns
        if c.name in src and c.type.split("(")[0] in AMOUNT and not c.business_key and c.name != period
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
    rn = ""
    if order and keys:
        rn = f", ROW_NUMBER() OVER (PARTITION BY {', '.join(keys.values())} ORDER BY {order}) AS gaia_rn"
    inner = f"SELECT {', '.join(cols) or '1 AS one'}{rn} {frm}{where}"
    one = " WHERE gaia_rn = 1" if rn else ""
    per = "date_trunc('MONTH', CAST(gaia_period AS TIMESTAMP))" if period else "CAST(NULL AS TIMESTAMP)"
    sums = ", ".join(f"SUM(CAST(a{i} AS DOUBLE)) AS a{i}" for i in range(len(amounts)))
    out: dict[str, Any] = {"period": period, "amounts": amounts, "sample": sample, "keys": list(keys)}
    if amounts:
        out["source_sql"] = f"SELECT {per} AS period, {sums} FROM ({inner}) s{one} GROUP BY 1"
        if rn:
            out["all_rows_sql"] = f"SELECT {per} AS period, {sums} FROM ({inner}) s GROUP BY 1"
    if keys:
        kl = ", ".join(f"k{i}" for i in range(len(keys)))
        out["keys_sql"] = f"SELECT COUNT(DISTINCT {kl}) AS n FROM ({inner}) s"
        if sample:
            out["sample_sql"] = f"SELECT * FROM ({inner}) s{one}"
    return out


def _period(v: Any) -> str:
    return str(v)[:7] if v is not None else "all"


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
        out["ok"] &= not mism and not r["unmatched"]
    return out
