"""Column profiling (spec 8.5). Generates Spark SQL; the ``Engine`` runs it.

Three queries per table: row count, one aggregate pass for scalar stats, and one pass that stacks all
columns as strings for top-k values and pattern shapes.
"""

from __future__ import annotations

import json
import time
import unicodedata
from datetime import UTC, datetime
from typing import Any

from gaia.adapters.base import Engine
from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.blanks import BLANKS
from gaia.domain.config import ProfileConfig
from gaia.domain.scrub import scrub_error
from gaia.services.sqlsafe import text_literal as _lit

STRING_TYPES = ("string", "varchar", "char")
MAX_FAILED_READS = 40  # enough to single out a few bad columns in a wide table, then the table is given up
BATCH = 100  # columns read in one statement
SLOW_FAILURE = (
    60.0  # seconds: a read that ran this long before failing is out of time or memory, not one bad column
)
NUMERIC_TYPES = ("int", "bigint", "smallint", "tinyint", "double", "float", "decimal")

# Share-of-values checks for string columns (spec 8.5: date, email, phone, ZIP, currency).
TYPE_PATTERNS: dict[str, str] = {
    "date": r"^\d{4}-\d{2}-\d{2}([ T].*)?$",
    "email": r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$",
    "phone": r"^\+?[0-9][0-9() .-]{6,}[0-9]$",
    "zip": r"^\d{5}(-\d{4})?$",
    "currency": r"^-?\$?\d{1,3}(,?\d{3})*(\.\d{2})$",
}


def pattern_shape(value: str | None, max_len: int = 30) -> str | None:
    """``AB-1234`` -> ``AA-9999``; ``ab@x.io`` -> ``aa@a.aa``. Same rule as the SQL version below. Letters and
    digits of every script are replaced: only A-Z were, so a masked ``山田`` or ``Åse`` could still be read (D-210)."""
    if value is None:
        return None
    return "".join(_shape_char(c) for c in value[:max_len])


def _shape_char(c: str) -> str:
    kind = unicodedata.category(c)
    if kind in ("Lu", "Lt"):
        return "A"
    if kind[0] in "LM":
        return "a"
    return "9" if kind[0] == "N" else c


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _shape_sql(expr: str) -> str:
    return (
        f"regexp_replace(regexp_replace(regexp_replace(substring({expr}, 1, 30), '[\\\\p{{Lu}}\\\\p{{Lt}}]', 'A'), "
        f"'[\\\\p{{L}}\\\\p{{M}}&&[^A]]', 'a'), '\\\\p{{N}}', '9')"
    )


def _is(t: str, kinds: tuple[str, ...]) -> bool:
    t = t.lower()
    return any(t.startswith(k) for k in kinds) and not (kinds is NUMERIC_TYPES and t.startswith("interval"))


def profile_table(
    engine: Engine, schema: TableSchema, cfg: ProfileConfig | None = None, *, row_limit_sample: bool = True
) -> TableProfile:
    """A column that can't be read is kept with its ``read_error``; it doesn't cost the others their statistics
    (D-210). Raises when nothing in the table could be read."""
    cfg = cfg or ProfileConfig()
    asset: AssetRef = schema.asset
    table = engine.table_name(asset)
    total = int(engine.sql(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])
    sampled = row_limit_sample and total > cfg.max_rows
    source = table
    if sampled:
        pct = max(0.01, min(100.0, 100.0 * cfg.max_rows / total))
        source = f"(SELECT * FROM {table} TABLESAMPLE ({pct:.4f} PERCENT) REPEATABLE (7)) s"  # the same rows in every statement

    left = MAX_FAILED_READS

    def read(cols: list[ColumnSchema]) -> list[ColumnProfile]:
        """All at once; when that fails, by halves, until the columns that can't be read stand alone."""
        nonlocal left
        began = time.monotonic()
        try:
            return _read_columns(engine, cols, source, cfg)
        except Exception as e:
            left -= 1
            if left <= 0 or time.monotonic() - began > SLOW_FAILURE:
                raise
            if len(cols) == 1:
                c = cols[0]
                return [
                    ColumnProfile(
                        column_name=c.name,
                        data_type=c.data_type,
                        row_count=total,
                        read_error=scrub_error(e, 300) or type(e).__name__,
                    )
                ]
        mid = len(cols) // 2
        return read(cols[:mid]) + read(cols[mid:])

    columns = [
        c for i in range(0, len(schema.columns), BATCH) for c in read(schema.columns[i : i + BATCH])
    ]  # a very wide table is read in parts, so one statement never has to hold all of it
    if columns and all(c.read_error for c in columns):
        raise RuntimeError(columns[0].read_error)
    return TableProfile(
        asset=asset, row_count=total, sampled=sampled, columns=columns, profiled_at=datetime.now(UTC)
    )


def _read_columns(
    engine: Engine, cols: list[ColumnSchema], source: str, cfg: ProfileConfig
) -> list[ColumnProfile]:
    # --- pass 1: scalar stats -------------------------------------------------------------------
    blank = f"lower(trim({{}})) IN ({', '.join(map(_lit, sorted(BLANKS)))})"
    exprs = ["COUNT(*) AS __rows"]
    for i, col in enumerate(cols):
        c, t = _q(col.name), col.data_type
        exprs += [
            f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END) AS n{i}",
        ]
        if not _is(t, ("array", "map", "struct", "variant", "binary", "boolean")):
            exprs += [f"CAST(MIN({c}) AS STRING) AS mn{i}", f"CAST(MAX({c}) AS STRING) AS mx{i}"]
        if _is(t, STRING_TYPES):
            exprs += [
                f"MIN(length({c})) AS ln{i}",
                f"MAX(length({c})) AS lx{i}",
                f"AVG(length({c})) AS la{i}",
                f"SUM(CASE WHEN {blank.format(c)} THEN 1 ELSE 0 END) AS b{i}",
                f"array_join(sort_array(collect_set(CASE WHEN {blank.format(c)} THEN trim({c}) END)), '\\n') AS bt{i}",
            ]
            for kind, rx in TYPE_PATTERNS.items():
                exprs.append(
                    f"AVG(CASE WHEN {c} IS NULL THEN NULL WHEN {c} RLIKE {_lit(rx)} THEN 1.0 ELSE 0.0 END) AS t{i}_{kind}"
                )
        if _is(t, NUMERIC_TYPES):
            exprs.append(f"percentile_approx({c}, array(0.001, 0.5, 0.999)) AS q{i}")
    stats = engine.sql(f"SELECT {', '.join(exprs)} FROM {source}")[0]
    rows = int(stats["__rows"])

    # --- pass 2: top-k values and shapes over all columns at once -------------------------------
    top_k = cfg.top_k_values
    stack_args = ", ".join(f"{_lit(c.name)}, CAST({_same_zero(c)} AS STRING)" for c in cols)
    stacked = f"SELECT stack({len(cols)}, {stack_args}) AS (col, v) FROM {source}"
    top_sql = (
        f"SELECT col, v, n, d FROM (SELECT col, v, n, row_number() OVER (PARTITION BY col ORDER BY n DESC, v) AS rk, "
        # Exact distinct counts for free. One COUNT(DISTINCT) per column copies every row once per column, each
        # copy as wide as the table: 130 columns took five minutes, more than 1,000 ran out of memory (D-214).
        f"COUNT(*) OVER (PARTITION BY col) AS d FROM (SELECT col, v, COUNT(*) AS n FROM ({stacked}) x WHERE v IS NOT NULL GROUP BY col, v) g) r "
        f"WHERE rk <= {top_k}"
    )
    shape_sql = (
        f"SELECT col, v, n FROM (SELECT col, v, n, row_number() OVER (PARTITION BY col ORDER BY n DESC, v) AS rk "
        f"FROM (SELECT col, {_shape_sql('v')} AS v, COUNT(*) AS n FROM ({stacked}) x WHERE v IS NOT NULL "
        f"GROUP BY col, {_shape_sql('v')}) g) r WHERE rk <= 5"
    )
    tops: dict[str, list[ValueCount]] = {}
    distinct: dict[str, int] = {}
    for r in engine.sql(top_sql):
        distinct[r["col"]] = int(r.get("d") or 0)
        tops.setdefault(r["col"], []).append(ValueCount(value=r["v"], count=int(r["n"])))
    shapes: dict[str, list[ValueCount]] = {}
    for r in engine.sql(shape_sql):
        shapes.setdefault(r["col"], []).append(ValueCount(value=r["v"], count=int(r["n"])))

    columns = []
    for i, col in enumerate(cols):
        nulls = int(stats.get(f"n{i}") or 0)
        cp = ColumnProfile(
            column_name=col.name,
            data_type=col.data_type,
            row_count=rows,
            null_count=nulls,
            null_pct=round(nulls / rows, 6) if rows else 0.0,
            distinct_count=distinct.get(col.name, 0),
            min_value=stats.get(f"mn{i}"),
            max_value=stats.get(f"mx{i}"),
            top_values=sorted(tops.get(col.name, []), key=lambda v: (-v.count, v.value or "")),
            pattern_shapes=sorted(shapes.get(col.name, []), key=lambda v: (-v.count, v.value or "")),
        )
        if _is(col.data_type, STRING_TYPES):
            cp.min_length = _int(stats.get(f"ln{i}"))
            cp.max_length = _int(stats.get(f"lx{i}"))
            cp.avg_length = _float(stats.get(f"la{i}"))
            cp.blank_text_count = int(stats.get(f"b{i}") or 0)
            if cp.blank_text_count:
                cp.blank_texts = str(stats.get(f"bt{i}") or "").split("\n")
            cp.type_shares = {
                k: round(float(stats[f"t{i}_{k}"]), 4)
                for k in TYPE_PATTERNS
                if stats.get(f"t{i}_{k}") is not None
            }
        q = stats.get(f"q{i}")
        if q:
            cp.quantiles = {"p001": float(q[0]), "p50": float(q[1]), "p999": float(q[2])}
        columns.append(cp)
    return columns


def _same_zero(col: ColumnSchema) -> str:
    """-0.0 and 0.0 are one number with two texts."""
    c = _q(col.name)
    return f"CASE WHEN {c} = 0 THEN abs({c}) ELSE {c} END" if _is(col.data_type, ("float", "double")) else c


def _int(v: Any) -> int | None:
    return None if v is None else int(v)


def _float(v: Any) -> float | None:
    return None if v is None else round(float(v), 3)


def profile_rows(profile: TableProfile, run_id: str) -> list[dict[str, Any]]:
    """Rows for ``gaia_profiles``."""
    return [
        {
            "asset_id": profile.asset.asset_id,
            "column_name": c.column_name,
            "data_type": c.data_type,
            "profile_json": json.dumps(
                {
                    **c.model_dump(mode="json"),
                    "table_row_count": profile.row_count,
                    "sampled": profile.sampled,
                }
            ),
            "profiled_at": profile.profiled_at,
            "run_id": run_id,
        }
        for c in profile.columns
    ]


def profile_from_rows(asset: AssetRef, rows: list[dict[str, Any]]) -> TableProfile | None:
    if not rows:
        return None
    cols, total, sampled, at = [], 0, False, None
    for r in rows:
        data = json.loads(r["profile_json"])
        total = int(data.pop("table_row_count", 0))
        sampled = bool(data.pop("sampled", False))
        cols.append(ColumnProfile.model_validate(data))
        at = r.get("profiled_at")
    return TableProfile(asset=asset, row_count=total, sampled=sampled, columns=cols, profiled_at=at)
