"""Find KPI observations in SQL (spec 11.3 steps 1-2): every named aggregate, normalized without a model.

For each ``SELECT`` projection that is an aliased aggregate over one table, record:
- the canonical expression (columns unqualified, real case, ``IN`` lists sorted),
- the business filters from ``WHERE`` (date-range filters are split off as the time window),
- the time column (a date column in the group-by or in the date-range filter),
- the grain (other group-by expressions) and the base columns.

Unaliased aggregates (``SELECT COUNT(*) FROM t``) are housekeeping, not KPIs, and are skipped.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from gaia.adapters.base import QueryRecord
from gaia.readers.query_history import SchemaLookup, _table_id

log = logging.getLogger(__name__)

_DATE_TYPES = ("date", "timestamp")
_DATE_LITERAL = re.compile(r"^\d{4}-\d{2}-\d{2}")
_AUTO_ALIAS = re.compile(r"^_col_\d+$")
_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)


@dataclass
class KPIObservation:
    name: str
    expression: str
    aggregation: str
    base_asset: str
    base_columns: list[str]
    filters: list[str] = field(default_factory=list)
    time_column: str | None = None
    grain: list[str] = field(default_factory=list)
    statement: str = ""
    executed_by: str | None = None
    start_time: str | None = None
    source: str = "query_history"  # query_history | metric_view | dashboard | powerbi | tableau
    ai_call_id: str | None = None  # the AI call that translated a BI measure into this SQL (D-132)

    @property
    def logic_key(self) -> tuple[str, str, tuple[str, ...], str]:
        """What makes two observations the same variant: expression, filters and time column."""
        return (
            self.base_asset,
            self.expression,
            tuple(sorted(self.filters)),
            (self.time_column or "").upper(),
        )


def _is_date_literal(node: exp.Expression) -> bool:
    if isinstance(node, exp.Cast):
        node = node.this
    return isinstance(node, exp.Literal) and node.is_string and bool(_DATE_LITERAL.match(node.this))


def extract_observations(
    records: Iterable[QueryRecord], schema_lookup: SchemaLookup, *, default_catalog: str | None = None
) -> list[KPIObservation]:
    out: list[KPIObservation] = []
    for rec in records:
        try:
            out.extend(_from_statement(rec, schema_lookup, default_catalog))
        except SqlglotError as e:  # pragma: no cover - defensive; one bad statement never stops discovery
            log.debug("skip statement: %s", e)
    return out


def _from_statement(
    rec: QueryRecord, schema_lookup: SchemaLookup, default_catalog: str | None
) -> list[KPIObservation]:
    try:
        tree = sqlglot.parse_one(rec.statement_text, dialect="databricks")
    except SqlglotError:
        return []
    if tree is None or not any(True for _ in tree.find_all(exp.AggFunc)):
        return []
    schema: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
    real: dict[str, dict[str, str]] = {}
    types: dict[str, dict[str, str]] = {}
    for t in tree.find_all(exp.Table):
        aid = _table_id(t, default_catalog)
        col_types = schema_lookup(aid) if aid else None
        if not aid or col_types is None:
            continue
        real[aid] = {c.lower(): c for c in col_types}
        types[aid] = {c.lower(): str(v).lower() for c, v in col_types.items()}
        cat, db, name = aid.split(".")
        schema.setdefault(cat, {}).setdefault(db, {})[name] = {c.lower(): v for c, v in col_types.items()}
    if not schema:
        return []
    tree = qualify(
        tree,
        schema=cast(dict[str, object], schema),
        dialect="databricks",
        catalog=default_catalog,
        validate_qualify_columns=False,
        quote_identifiers=False,
    )
    found: list[KPIObservation] = []
    for scope in traverse_scope(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue

        def table_of(col: exp.Column, scope: Any = scope) -> str | None:
            src = scope.sources.get(col.table)
            return _table_id(src, default_catalog) if isinstance(src, exp.Table) else None

        def canon(node: exp.Expression, base: str) -> str:
            """Unqualified real-case columns of ``base``; other tables' columns keep their table name."""
            node = node.copy()
            for c in list(node.find_all(exp.Column)):
                aid = table_of(c)
                if aid is None:
                    continue
                name = real.get(aid, {}).get(c.name.lower(), c.name)
                prefix = None if aid == base else aid.split(".")[-1]
                new = exp.column(name, table=prefix)
                if c is node:
                    node = new
                else:
                    c.replace(new)
            for in_ in node.find_all(exp.In):
                vals = in_.args.get("expressions") or []
                if vals:
                    in_.set("expressions", sorted(vals, key=lambda v: v.sql()))
            return node.sql(dialect="databricks")

        def is_date_col(col: exp.Column) -> bool:
            aid = table_of(col)
            return bool(aid) and types.get(aid or "", {}).get(col.name.lower(), "").startswith(_DATE_TYPES)

        where = select.args.get("where")
        preds: list[Any] = []
        if where is not None:
            cond = where.this
            preds = list(cond.flatten()) if isinstance(cond, exp.And) else [cond]
        group = select.args.get("group")
        group_exprs: list[exp.Expression] = list(group.expressions) if group is not None else []

        for proj in select.expressions:
            if not isinstance(proj, exp.Alias) or not any(True for _ in proj.this.find_all(exp.AggFunc)):
                continue
            if _AUTO_ALIAS.match(str(proj.alias)):
                continue  # qualify() named an unaliased aggregate: housekeeping, not a KPI
            agg_node = proj.this
            cols = list(agg_node.find_all(exp.Column))
            tables = {table_of(c) for c in cols} - {None}
            if len(tables) > 1:
                continue  # a measure across tables is out of scope for v1 (DECISIONS D-030)
            if tables:
                base = str(next(iter(tables)))
            else:  # COUNT(*): the single table in FROM, if there is one
                froms = {
                    _table_id(s, default_catalog) for s in scope.sources.values() if isinstance(s, exp.Table)
                }
                froms.discard(None)
                if len(froms) != 1:
                    continue
                base = str(next(iter(froms)))
            filters: list[str] = []
            time_col: str | None = None
            for p in preds:
                pcols: list[Any] = list(p.find_all(exp.Column))
                if (
                    isinstance(p, _RANGE)
                    and len(pcols) == 1
                    and is_date_col(pcols[0])
                    and any(_is_date_literal(x) for x in p.iter_expressions())
                ):
                    if table_of(pcols[0]) == base:
                        time_col = real[base].get(pcols[0].name.lower(), pcols[0].name)
                    continue  # the time window is not part of the definition
                filters.append(canon(p, base))
            grain: list[str] = []
            for gexp in group_exprs:
                gcols = list(gexp.find_all(exp.Column))
                if len(gcols) == 1 and is_date_col(gcols[0]) and table_of(gcols[0]) == base:
                    time_col = real[base].get(gcols[0].name.lower(), gcols[0].name)
                    continue
                grain.append(canon(gexp, base))
            agg = next(iter(agg_node.find_all(exp.AggFunc)))
            agg_name = agg.key.upper()
            if isinstance(agg, exp.Count) and isinstance(agg.this, exp.Distinct):
                agg_name = "COUNT_DISTINCT"
            found.append(
                KPIObservation(
                    name=str(proj.alias),
                    expression=canon(agg_node, base),
                    aggregation=agg_name,
                    base_asset=base,
                    base_columns=sorted({real[base].get(c.name.lower(), c.name) for c in cols}),
                    filters=sorted(filters),
                    time_column=time_col,
                    grain=grain,
                    statement=rec.statement_text,
                    executed_by=rec.executed_by,
                    start_time=rec.start_time,
                )
            )
    return found
