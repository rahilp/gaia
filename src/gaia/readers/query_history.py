"""Turn raw SQL statements into per-table usage evidence (spec 8.5 "Query usage").

Parses with sqlglot (dialect ``databricks``), qualifies columns against the table schemas, then walks
every SELECT scope to collect column aliases, filters, joins, aggregations and group-bys. Only counts
are kept, never full statements.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any, cast

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from gaia.adapters.base import QueryRecord
from gaia.domain.assets import ColumnUsage, JoinUsage, QueryUsage

log = logging.getLogger(__name__)

SchemaLookup = Callable[[str], dict[str, str] | None]
"""asset_id -> {column_name: data_type} (any case), or None if unknown."""

_DATE_LIT = re.compile(r"'\d{4}-\d{2}-\d{2}[^']*'")
_NUM_LIT = re.compile(r"(?<![\w.])\d+(\.\d+)?(?![\w.])")


def normalize_predicate(sql: str) -> str:
    """Keep code literals (they carry meaning, e.g. status 'A'), hide dates and numbers."""
    s = _DATE_LIT.sub("<date>", sql)
    return _NUM_LIT.sub("<n>", s)


def _table_id(t: exp.Table, default_catalog: str | None) -> str | None:
    if not t.name or not t.db:
        return None
    cat = t.catalog or default_catalog
    return f"{cat}.{t.db}.{t.name}".lower() if cat else None


class _Acc:
    def __init__(self) -> None:
        self.query_count = 0
        self.aliases: dict[str, Counter[str]] = defaultdict(Counter)
        self.expr_aliases: dict[str, Counter[str]] = defaultdict(Counter)
        self.filters: dict[str, Counter[str]] = defaultdict(Counter)
        self.aggs: dict[str, Counter[str]] = defaultdict(Counter)
        self.group_by: Counter[str] = Counter()
        self.selected: Counter[str] = Counter()
        self.joins: Counter[tuple[str, str, str]] = Counter()


def analyze_statements(
    records: Iterable[QueryRecord],
    schema_lookup: SchemaLookup,
    *,
    default_catalog: str | None = None,
) -> dict[str, QueryUsage]:
    """Return usage keyed by lower-case asset id, for every table the statements touch."""
    accs: dict[str, _Acc] = defaultdict(_Acc)
    real_case: dict[str, dict[str, str]] = {}

    def col_name(asset: str, lower: str) -> str:
        return real_case.get(asset, {}).get(lower, lower)

    for rec in records:
        try:
            tree = sqlglot.parse_one(rec.statement_text, dialect="databricks")
        except SqlglotError as e:
            log.debug("skip unparsable statement: %s", e)
            continue
        if tree is None:
            continue
        schema: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
        touched: set[str] = set()
        for t in tree.find_all(exp.Table):
            aid = _table_id(t, default_catalog)
            if not aid:
                continue
            touched.add(aid)
            col_types = schema_lookup(aid)
            if col_types is None:
                continue
            real_case.setdefault(aid, {c.lower(): c for c in col_types})
            cat, db, name = aid.split(".")
            schema.setdefault(cat, {}).setdefault(db, {})[name] = {
                c.lower(): t_ for c, t_ in col_types.items()
            }
        if not touched:
            continue
        try:
            tree = qualify(
                tree,
                schema=cast(dict[str, object], schema) if schema else None,
                dialect="databricks",
                catalog=default_catalog,
                validate_qualify_columns=False,
                quote_identifiers=False,
            )
        except SqlglotError as e:
            log.debug("could not qualify statement: %s", e)
            continue
        for aid in touched:
            accs[aid].query_count += 1
        try:
            scopes = traverse_scope(tree)
        except SqlglotError:
            continue
        for scope in scopes:
            select = scope.expression
            if not isinstance(select, exp.Select):
                continue

            def resolve(col: exp.Column, scope: Any = scope) -> tuple[str, str] | None:
                src = scope.sources.get(col.table)
                if isinstance(src, exp.Table):
                    aid = _table_id(src, default_catalog)
                    if aid:
                        return aid, col.name.lower()
                return None

            for proj in select.expressions:
                inner = proj.this if isinstance(proj, exp.Alias) else proj
                alias = proj.alias if isinstance(proj, exp.Alias) else None
                proj_cols: list[exp.Column] = (
                    list(inner.find_all(exp.Column)) if not isinstance(inner, exp.Column) else [inner]
                )
                agg = (
                    next(iter(inner.find_all(exp.AggFunc)), None)
                    if not isinstance(inner, exp.Column)
                    else None
                )
                for c in proj_cols:
                    r = resolve(c)
                    if not r:
                        continue
                    aid, cname = r
                    accs[aid].selected[cname] += 1
                    if agg is not None:
                        accs[aid].aggs[cname][agg.key.upper()] += 1
                    elif alias and len(proj_cols) == 1 and alias.lower() != cname:
                        target = (
                            accs[aid].aliases if isinstance(inner, exp.Column) else accs[aid].expr_aliases
                        )
                        target[cname][alias.lower()] += 1

            where = select.args.get("where")
            if where is not None:
                cond = where.this
                preds = list(cond.flatten()) if isinstance(cond, exp.And) else [cond]
                for p in preds:
                    for c in p.find_all(exp.Column):
                        r = resolve(c)
                        if r:
                            text = normalize_predicate(p.sql(dialect="databricks"))
                            # show the predicate with the real column name, unqualified
                            text = re.sub(r"\b\w+\.(\w+)\b", r"\1", text)
                            accs[r[0]].filters[r[1]][text] += 1

            for j in select.args.get("joins") or []:
                on = j.args.get("on")
                if on is None:
                    continue
                for eq in on.find_all(exp.EQ):
                    left, right = eq.this, eq.expression
                    if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                        rl, rr = resolve(left), resolve(right)
                        if rl and rr and rl[0] != rr[0]:
                            accs[rl[0]].joins[(rl[1], rr[0], rr[1])] += 1
                            accs[rr[0]].joins[(rr[1], rl[0], rl[1])] += 1

            group = select.args.get("group")
            if group is not None:
                for c in group.find_all(exp.Column):
                    r = resolve(c)
                    if r:
                        accs[r[0]].group_by[r[1]] += 1

    out: dict[str, QueryUsage] = {}
    for aid, acc in accs.items():
        usages: dict[str, ColumnUsage] = {}
        names = set(acc.aliases) | set(acc.filters) | set(acc.aggs) | set(acc.group_by) | set(acc.selected)
        for n in names:
            usages[col_name(aid, n)] = ColumnUsage(
                aliases=dict(acc.aliases[n].most_common(5)),
                expression_aliases=dict(acc.expr_aliases[n].most_common(5)),
                filters=dict(acc.filters[n].most_common(5)),
                aggregations=dict(acc.aggs[n]),
                group_by_count=acc.group_by[n],
                select_count=acc.selected[n],
            )
        joins = [
            JoinUsage(column=col_name(aid, c), other_asset=oa, other_column=col_name(oa, oc), count=n)
            for (c, oa, oc), n in acc.joins.most_common()
        ]
        out[aid] = QueryUsage(query_count=acc.query_count, columns=usages, joins=joins)
    return out
