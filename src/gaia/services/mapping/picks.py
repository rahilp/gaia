"""One value out of several: a column read from a table with many rows for each row of the new table.

"billing city" was filled with MAX(CITY) over every address of a customer, and Gaia called it sure. The data says
when there is something to pick (how many keys have more than one different value). Then the pick follows the column's
meaning: the rows a small code column marks as billing. Without such a column it is the newest row. All columns taken
from one table come from the same row, and what is looked up in another table goes by that row too: the order that gives
the payment type also gives the store. It is always a question with a recommendation, never a sure draft."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import TargetColumn
from gaia.domain.nested import table_and_column
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping import refdata
from gaia.services.mapping.grain import _driving_side, _over_rows, coarser, key_repeats, unique_keys
from gaia.services.mapping.joins import CHANGED_NAME, colref
from gaia.services.mapping.mapfix import Attempt
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import (
    ExprError,
    asset_by_alias,
    checked,
    from_clause,
    join_path,
    qualify_expr,
)
from gaia.services.masking import Sensitivity
from gaia.services.profiling import _q
from gaia.services.sqlsafe import text_literal

log = logging.getLogger(__name__)
ONE_OF_MANY = {"max", "min", "first", "first_value", "last", "last_value", "any_value"}
NUMERIC = ("int", "bigint", "smallint", "tinyint", "double", "float", "decimal", "long")
MAX_CODES = 10
CHOSEN_CONFIDENCE = 0.75  # a condition the column's own words name
NEWEST_CONFIDENCE = 0.5
MAIN_NAME = re.compile(r"(^|_)(PRIMARY|PRIM|PRI|PREF|PREFERRED|DEFAULT|DFLT|MAIN)(_|$)", re.I)
YES = {"y", "yes", "1", "true", "t", "x"}
KIND_NAME = re.compile(r"(^|_)(TYPE|TYP|KIND|KND|ROLE|USAGE|PURPOSE|CLASS|CD|CODE)(_|$)", re.I)
FILLER = {
    "the",
    "and",
    "for",
    "from",
    "with",
    "that",
    "this",
    "each",
    "their",
    "its",
    "one",
    "row",
    "value",
    "name",
}


@dataclass
class Pick:
    name: str
    target: TargetColumn
    asset: str
    sql: str  # the value on one row
    refs: list[str]


@dataclass
class Way:
    """How one row is chosen among several. ``when``: a condition on the table; else the newest by ``order``."""

    said: str
    when: str = ""
    order: str = ""
    single: bool = True  # the condition leaves one set of values for each key
    confidence: float = CHOSEN_CONFIDENCE
    kinds: str = ""  # what tells the rows apart, when nothing says which one is meant

    def sql(self, value: str) -> str:
        if self.when and self.single:
            return f"MAX(CASE WHEN {self.when} THEN {value} END)"
        by = f"CASE WHEN {self.when} THEN {self.order} END" if self.when else self.order
        return f"MAX_BY({value}, {by})"


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) > 2 and w not in FILLER]


def _one_value(expr: str, name: str, typ: str) -> str | None:
    """The value a pick is made of, or None when the SQL adds up, counts, or its name says which one it takes."""
    tree = sqlsafe.parse_one(expr)
    if not sqlsafe.adds_up(tree):
        return expr if sqlsafe.row_wise(tree) else None
    while isinstance(tree, exp.Cast | exp.TryCast | exp.Paren):
        tree = tree.this
    if not isinstance(tree, exp.Anonymous) or tree.name.lower() not in ONE_OF_MANY or not tree.expressions:
        return None
    inner = tree.expressions[0]
    return sqlsafe.render(inner) if sqlsafe.row_wise(inner) else None


def _says_which(name: str, typ: str, src: str, value: str) -> bool:
    """``last_order_date`` and ``highest_price`` name the largest value themselves; ``last_name`` doesn't."""
    words = set(re.split(r"[_\W]+", name.lower()))
    if typ.lower().startswith(("string", "boolean")):
        words -= {"first", "last"}
    if words & {"min", "minimum", "lowest", "first", "earliest", "oldest"} or words & {
        "max",
        "maximum",
        "highest",
        "last",
        "latest",
        "newest",
    }:
        return True
    numeric = typ.lower().startswith(NUMERIC)
    return numeric and not _over_rows(name, src, numeric, value)[0].startswith("MAX(")


def _meaning_of(value: str, says: str) -> set[str]:
    """The words a column's description gives for one of its codes: "BIL = billing, SHP: shipping"."""
    m = re.search(
        rf"(?<!\w)['\"]?{re.escape(value)}['\"]?\s*(?:=|:|-|\(|means|is|for)\s*([^,;.)]+)", says, re.I
    )
    return set(_words(m[1])) if m else set()


def _like(word: str, value: str) -> bool:
    w, v = word.lower(), value.lower()
    return (len(v) >= 3 and w.startswith(v)) or (len(w) >= 4 and v.startswith(w))


def names_it(words: Sequence[str], value: str, says: str, column: str, others: Sequence[str]) -> bool:
    """Whether the words of a target column stand for one value of a code column and for none of the others."""

    def fits(v: str) -> bool:
        told = _meaning_of(v, says)
        if any(_like(w, x) for w in words for x in _words(v) or [v]):
            return True
        if any(_like(w, t) for w in words for t in told):
            return True
        return len(v) <= 2 and bool(KIND_NAME.search(column)) and any(w.startswith(v.lower()) for w in words)

    return fits(value) and not any(fits(v) for v in others if v != value)


def _codes(
    g: Gaia, asset: str, alias: str, keys: list[str], frm: str, values: list[str], skip: set[str]
) -> list[dict[str, Any]]:
    """The small code columns of the table: for each value, how many keys have such a row, and whether the values to
    pick are then the same in all of a key's rows."""
    sens = Sensitivity(g)
    says = source_meanings(g, asset)
    by, out = ", ".join(keys), []
    whole = "concat_ws('|', " + ", ".join(f"COALESCE(CAST({v} AS STRING), '<null>')" for v in values) + ")"
    for col, typ in (SchemaCache(g).columns(asset) or {}).items():
        if col.lower() in skip or not str(typ).lower().startswith(("string", "varchar", "char", "boolean")):
            continue
        if sens.verdict(asset, col).sensitive:  # its value would stand in the SQL (D-119)
            continue
        ref = colref(alias, col)
        rows = g.engine.sql(
            f"SELECT v, COUNT(*) AS k, MAX(d) AS d FROM (SELECT CAST({ref} AS STRING) AS v, "
            f"COUNT(DISTINCT {whole}) AS d {frm} GROUP BY {', '.join([ref, by])}) x "
            f"WHERE v IS NOT NULL GROUP BY v ORDER BY k DESC, v LIMIT {MAX_CODES + 1}"
        )
        if not 1 < len(rows) <= MAX_CODES:
            continue
        m = says.get(col.lower()) or {}
        out.append(
            {
                "column": col,
                "ref": ref if not str(typ).lower().startswith("boolean") else f"CAST({ref} AS STRING)",
                "says": f"{m.get('description') or ''}",
                "values": [(str(r["v"]), int(r["k"] or 0), int(r["d"] or 0) <= 1) for r in rows],
            }
        )
    return out


def _newest(g: Gaia, asset: str, alias: str, values: list[str]) -> tuple[str, str]:
    """(what the rows are put in order by, the date's name): the same row for every column taken from the table."""
    sens = Sensitivity(g)
    dates = [
        c
        for c, t in (SchemaCache(g).columns(asset) or {}).items()
        if str(t).lower().startswith(("date", "timestamp")) and not sens.verdict(asset, c).sensitive
    ]
    date = next(iter(sorted(dates, key=lambda c: not CHANGED_NAME.search(c))), "")
    last = [colref(alias, c) for c in unique_keys(g, asset)] or values
    return f"STRUCT({', '.join([*([colref(alias, date)] if date else []), *last])})", date


def _choose(codes: list[dict[str, Any]], p: Pick, order: str) -> Way | None:
    """The rows the target column's own words name: first its name, then its description."""
    own = {w for r in p.refs for w in _words(table_and_column(r)[1])}
    table = set(_words(AssetRef.parse(p.asset).table))
    for text in (p.target.name, p.target.description or ""):
        words = [w for w in _words(text) if w not in own and w not in table]
        for c in codes:
            every = [v for v, _, _ in c["values"]]
            for v, _, single in c["values"]:
                if words and names_it(words, v, c["says"], c["column"], every):
                    when = f"{c['ref']} = {text_literal(v)}"
                    return Way(f"the row where {c['column']} is {v}", when, order, single)
    return None


def _main_row(codes: list[dict[str, Any]], order: str) -> Way | None:
    for c in codes:
        for v, _, single in c["values"]:
            marked = MAIN_NAME.search(c["column"]) and v.lower() in YES
            if marked or MAIN_NAME.fullmatch(v):
                when = f"{c['ref']} = {text_literal(v)}"
                return Way(f"the row where {c['column']} is {v}", when, order, single, 0.65)
    return None


def _key_sql(keys: dict[str, str], by_alias: dict[str, set[str]]) -> list[str] | None:
    try:
        return [qualify_expr(x, by_alias)[0] for x in keys.values()]
    except ExprError:
        return None  # a code list or a rule, which only the generated code can look up


def settle(
    g: Gaia,
    project: Project,
    driving: str,
    joins: list[dict[str, Any]],
    attempts: dict[str, Attempt],
    decided: set[str],
    by_alias: dict[str, set[str]],
) -> int:
    """Change the open drafts that would take one of several values. Returns how many."""
    n = 0
    try:
        n = _settle(g, project, driving, joins, attempts, decided, by_alias)
    except ExprError as e:
        log.info("no look at repeated values for %s: %s", project.name, scrub_error(e, 200))
    return n + _not_added_up(g, project, joins, attempts, decided)


def key_of(
    project: Project, driving: str, joins: list[dict[str, Any]], attempts: dict[str, Attempt]
) -> tuple[dict[str, str], list[str]]:
    """({key column: its SQL}, the main table's columns that hold the same values)."""
    same = _driving_side(joins, driving)
    sql: dict[str, str] = {}
    on: list[str] = []
    for c in project.model.business_keys:
        a = attempts.get(c.name.lower())
        expr = str(a.val.get("expr") or "") if a and a.val.get("compiled") else ""
        if not expr:
            return {}, []
        sql[c.name] = expr
        for asset, col in map(table_and_column, a.decision.source_refs if a else []):
            here = col if asset.lower() == driving.lower() else same.get((asset.lower(), col.lower()))
            if here:
                on.append(here)
    return sql, list(dict.fromkeys(on))


def _settle(
    g: Gaia,
    project: Project,
    driving: str,
    joins: list[dict[str, Any]],
    attempts: dict[str, Attempt],
    decided: set[str],
    by_alias: dict[str, set[str]],
) -> int:
    from gaia.services.mapping import keygap

    key_sql, on = key_of(project, driving, joins, attempts)
    keys = _key_sql(key_sql, by_alias)
    if not keys or not on or project.model.one_row_per or not coarser(*key_repeats(g, driving, on)):
        return _other_kind(g, project, joins, attempts, decided)
    alias_asset = asset_by_alias(project)
    found: dict[str, list[Pick]] = {}
    for t in project.model.columns:
        name, a = t.name.lower(), attempts.get(t.name.lower())
        if a is None or name in decided or t.business_key or not a.val.get("compiled"):
            continue
        d, expr = a.decision, str(a.val.get("expr") or "")
        if d.transform_type == "unmapped" or not d.source_refs or refdata.refs(expr):
            continue
        value = _one_value(expr, t.name, t.type)
        if value is None:
            continue
        value, used = qualify_expr(value, by_alias)
        tables = {alias_asset[x] for x in used}
        src = table_and_column(d.source_refs[0])[1]
        if len(tables) != 1 or _says_which(t.name, t.type, src, value):
            continue
        asset = tables.pop()
        found.setdefault(asset, []).append(Pick(name, t, asset, value, list(d.source_refs)))
    if not found or keygap.find(g, driving, on):  # rows of different things: the key is the question
        return _other_kind(g, project, joins, attempts, decided)
    n = 0
    # without a key of the main table, rows that tie on all of these give the same values in every column
    reads = {
        colref(project.aliases()[driving], str(k[0]))
        for asset in found
        if asset.lower() != driving.lower()
        for j in join_path(joins, driving, {asset})
        if str(j["left_asset"]).lower() == driving.lower()
        for k in items.loads(j.get("keys_json"), []) or []
    }
    every = [
        *sorted(reads),
        *(p.sql for a, picks in found.items() if a.lower() == driving.lower() for p in picks),
    ]
    lead: Way | None = None  # how the row of the main table is chosen, which joined values follow
    for asset, picks in sorted(found.items(), key=lambda x: x[0].lower() != driving.lower()):
        path = join_path(joins, driving, {asset} - {driving})
        if any(j.get("fan_out") for j in path):
            continue  # that join is stopped already, and its fix decides this
        some, way = _of_table(g, project, driving, path, asset, picks, attempts, keys, every, lead)
        n += some
        if asset.lower() == driving.lower():
            lead = way
    return n + _other_kind(g, project, joins, attempts, decided)


def _of_table(
    g: Gaia,
    project: Project,
    driving: str,
    path: list[dict[str, Any]],
    asset: str,
    picks: list[Pick],
    attempts: dict[str, Attempt],
    keys: list[str],
    every: list[str],
    lead: Way | None,
) -> tuple[int, Way | None]:
    """(how many drafts changed, how the row was chosen for the columns whose own words don't say). A joined table has
    one row for each row of the main table, so which of its rows is used follows from the main table's row (``lead``)."""
    alias, table = project.aliases()[asset], AssetRef.parse(asset).table
    frm = from_clause(g, project, driving, path)
    where = " WHERE " + " AND ".join(f"({k}) IS NOT NULL" for k in keys)
    by = ", ".join(keys)
    got = g.engine.sql(
        "SELECT COUNT(*) AS n, "
        + ", ".join(f"SUM(CASE WHEN d{i} > 1 THEN 1 ELSE 0 END) AS d{i}" for i in range(len(picks)))
        + " FROM (SELECT "
        + ", ".join(f"COUNT(DISTINCT {p.sql}) AS d{i}" for i, p in enumerate(picks))
        + f" {frm}{where} GROUP BY {by}) x"
    )[0]
    total = int(got["n"] or 0)
    many = {p.name: int(got[f"d{i}"] or 0) for i, p in enumerate(picks)}
    if not any(many.values()):
        return 0, None
    values = [p.sql for p in picks]
    skip = {table_and_column(r)[1].lower() for p in picks for r in p.refs}
    codes = _codes(g, asset, alias, keys, frm + where, values, skip)
    order, date = _newest(g, driving, project.aliases()[driving], every)
    joined, main = asset.lower() != driving.lower(), AssetRef.parse(driving).table
    ways = {p.name: _choose(codes, p, order) for p in picks}
    # "postal_code" beside "billing_city": the same row, so the same address
    agreed = {w.when: w for w in ways.values() if w}
    if lead and joined:
        said = lead.said.replace("the row", f"the one of the {main} row", 1)
        other: Way | None = replace(lead, said=said, single=False, kinds="")
    else:
        other = None if joined else _main_row(codes, order)
    if other is None:
        kinds = [f"{c['column']} ({', '.join(v for v, _, _ in c['values'][:4])})" for c in codes[:2]]
        other = Way(
            (f"the row with the newest {date}" if date else "the last row by its key")
            if not joined
            else f"the one of the {main} row with the newest {date}"
            if date
            else f"the one of the last {main} row by its key",
            order=order,
            confidence=NEWEST_CONFIDENCE,
            kinds=""
            if joined
            else f" {table} also has {' and '.join(kinds)}, which can tell the rows apart."
            if kinds
            else "",
        )
    rest = next(iter(agreed.values())) if len(agreed) == 1 else other
    # the same column again under another name ("shipping_city" beside "billing_city") is another row's value
    taken = {p.sql for p in picks if ways[p.name]}
    n = 0
    for p in picks:
        way = ways[p.name] or (other if p.sql in taken else rest)
        if not many[p.name] and ways[p.name] is None:
            continue  # the value is the same in every row of a key
        sql = way.sql(p.sql)
        try:
            blank = int(
                g.engine.sql(
                    f"SELECT SUM(CASE WHEN v IS NULL THEN 1 ELSE 0 END) AS b FROM (SELECT {sql} AS v {frm}{where} "
                    f"GROUP BY {by}) x"
                )[0]["b"]
                or 0
            )
        except Exception as e:  # the pick doesn't run: the draft stays, but not as a sure one
            log.info("pick for %s: %s", p.name, scrub_error(str(e).splitlines()[0], 200))
            sql, blank = "", 0
        _put(attempts[p.name], p, way, sql, many[p.name], total, blank, table, project.entity)
        if joined and sql:
            a = attempts[p.name]
            why = (
                f"{main} has several rows for one row of {project.entity}, and each finds its own row of {table}. This "
                f"takes {way.said}, so it fits the other columns that Gaia takes from that {main} row."
            )
            a.decision = a.decision.model_copy(update={"rationale": why})
        n += 1
    return n, rest


def _not_added_up(
    g: Gaia,
    project: Project,
    joins: list[dict[str, Any]],
    attempts: dict[str, Attempt],
    decided: set[str],
) -> int:
    """A quantity read through a join that uses one row for each key: the other order lines are in no total. The join's
    card asks which row to use, and the column's own card has to say what that costs."""
    from gaia.services.mapping.joinfix import identical_repeats
    from gaia.services.mapping.joins import _edge_from_row

    n = 0
    for j in joins:
        if (items.loads(j.get("fix_json"), {}) or {}).get("applied") not in ("dedupe", "filter"):
            continue
        asset, alias = str(j["right_asset"]), project.aliases().get(str(j["right_asset"]))
        found = []
        for t in project.model.columns:
            a = attempts.get(t.name.lower())
            if a is None or t.name.lower() in decided or t.business_key or not a.val.get("compiled"):
                continue
            refs, expr = [table_and_column(r) for r in a.decision.source_refs], str(a.val.get("expr") or "")
            if not refs or any(x.lower() != asset.lower() for x, _ in refs) or refdata.refs(expr):
                continue
            value = _one_value(expr, t.name, t.type)
            adds = "SUM(" in expr.upper() if value is None else True
            total = _over_rows(t.name, refs[0][1], True, value or expr)[0].startswith("SUM(")
            if adds and total and t.type.lower().startswith(NUMERIC):
                found.append((t, a, refs[0][1]))
        if not found or alias is None:
            continue
        edge = _edge_from_row(j)
        try:
            if identical_repeats(g, edge, project.aliases()):
                continue  # the rows not used are copies
            every, used = _rows_used(g, j, alias)
        except Exception as e:
            log.info("rows of %s a join doesn't use: %s", asset, scrub_error(str(e).splitlines()[0], 200))
            continue
        if every <= used:
            continue
        table = AssetRef.parse(asset).table
        for t, a, col in found:
            a.val["one_of_many"] = (
                f"The join uses one {table} row for each {AssetRef.parse(str(j['left_asset'])).table} row, so "
                f"{every - used:,} of {every:,} {table} rows aren't counted in {t.name}. Gaia recommends adding {col} up "
                f"in a table made from {table} first, and using that table here. Or is the value of one row right for "
                f"{t.name}?"
            )
            a.val["add_up_first"] = {
                "table": asset,
                "column": col,
            }  # its button drafts that table (``summed``)
            a.decision = a.decision.model_copy(update={"confidence": min(a.decision.confidence, 0.4)})
            n += 1
    return n


def _rows_used(g: Gaia, j: dict[str, Any], alias: str) -> tuple[int, int]:
    """(rows of the joined table with a key, those of them the join can use)."""
    fix = items.loads(j.get("fix_json"), {}) or {}
    keys = [colref(alias, str(rc)) for _, rc in items.loads(j.get("keys_json"), []) or []]
    there = " AND ".join(f"{k} IS NOT NULL" for k in keys)
    own = str(fix.get("own_filter") or "")  # the rows a person left out on purpose aren't missing
    if own:
        there += f" AND ({checked(own, 'join filter')})"
    kept = f"({checked(str(j['join_filter_sql']), 'join filter')})" if j.get("join_filter_sql") else "TRUE"
    one = f"COUNT(DISTINCT CASE WHEN {kept} THEN STRUCT({', '.join(keys)}) END)"
    table = g.engine.table_name(AssetRef.parse(str(j["right_asset"])))
    r = g.engine.sql(f"SELECT COUNT(*) AS n, {one} AS used FROM {table} AS {alias} WHERE {there}")[0]
    return int(r["n"] or 0), int(r["used"] or 0)


def _put(
    a: Attempt, p: Pick, way: Way, sql: str, many: int, total: int, blank: int, table: str, entity: str
) -> None:
    says = (
        f"{many:,} of {total:,} rows of {entity} have several different values for {p.target.name} in {table}. "
        if many
        else ""
    )
    if sql:
        empty = f" {blank:,} rows have no such value and stay empty." if blank and way.when else ""
        a.val |= {
            "expr": sql,
            "sample_rows": total,
            "null_rate": round(blank / total, 4) if total else 0.0,
            "one_of_many": f"{says}Gaia recommends {way.said}.{empty}{way.kinds} Is that the right one?",
        }
        a.decision = a.decision.model_copy(
            update={
                "transform_expr": sql,
                "transform_type": "derive",
                "confidence": min(a.decision.confidence, way.confidence),
                "rationale": f"{table} has several rows for one row of {entity}. This takes {way.said}, and every "
                "column that Gaia takes from there comes from the same row.",
            }
        )
    else:
        a.val["one_of_many"] = f"{says}Which one belongs in the new table?"
        a.decision = a.decision.model_copy(update={"confidence": min(a.decision.confidence, 0.4)})


def _other_kind(
    g: Gaia,
    project: Project,
    joins: list[dict[str, Any]],
    attempts: dict[str, Attempt],
    decided: set[str],
) -> int:
    """A join that only uses billing addresses can't fill the shipping city: the column's words name another kind of
    row than the one the join keeps."""
    n = 0
    for j in joins:
        fix = items.loads(j.get("fix_json"), {}) or {}
        m = re.fullmatch(r"\w+\.`?(\w+)`? = '([^'\\]*)'", str(j.get("join_filter_sql") or "").strip())
        if m is None or fix.get("applied") != "filter":
            continue
        asset, column, kept = str(j["right_asset"]), m[1], m[2]
        got = g.engine.sql(
            f"SELECT DISTINCT CAST({_q(column)} AS STRING) AS v FROM "
            f"{g.engine.table_name(AssetRef.parse(asset))} WHERE {_q(column)} IS NOT NULL LIMIT {MAX_CODES + 1}"
        )
        values = [str(r["v"]) for r in got]
        says = str((source_meanings(g, asset).get(column.lower()) or {}).get("description") or "")
        for t in project.model.columns:
            a = attempts.get(t.name.lower())
            if a is None or t.name.lower() in decided or t.business_key or not a.val.get("compiled"):
                continue
            refs = [table_and_column(r) for r in a.decision.source_refs]
            if not refs or any(x.lower() != asset.lower() for x, _ in refs) or a.val.get("one_of_many"):
                continue
            own = {w for _, c in refs for w in _words(c)}
            words = [w for w in _words(t.name) if w not in own]
            other = next((v for v in values if v != kept and names_it(words, v, says, column, values)), None)
            if words and other:
                table = AssetRef.parse(asset).table
                a.val["one_of_many"] = (
                    f"The join only uses the {table} rows where {column} is {kept}, and {t.name} sounds like the ones "
                    f"where it is {other}. Gaia recommends {other}: use Change the join. Or is {kept} right for "
                    f"{t.name}?"
                )
                n += 1
    return n
