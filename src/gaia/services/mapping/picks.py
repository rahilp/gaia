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
from gaia.services.profiling import _q, profile_from_rows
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


@dataclass
class Settled:
    """An approved column that takes one of several values, and how it chooses its row."""

    pick: Pick
    way: Way
    reads: set[str]  # the tables that the choice of the row reads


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
    seen = profile_from_rows(AssetRef.parse(asset), g.store.select("gaia_profiles", {"asset_id": asset}))
    counted = {c.column_name.lower(): c.distinct_count for c in seen.columns} if seen else {}
    by, out = ", ".join(keys), []
    whole = "concat_ws('|', " + ", ".join(f"COALESCE(CAST({v} AS STRING), '<null>')" for v in values) + ")"
    for col, typ in (SchemaCache(g).columns(asset) or {}).items():
        if col.lower() in skip or not str(typ).lower().startswith(("string", "varchar", "char", "boolean")):
            continue
        if sens.verdict(asset, col).sensitive:  # its value would stand in the SQL (D-119)
            continue
        # one scan of the table for each column: not for names and numbers, nor for a column with one value. The
        # profile may be of a sample or a little old, so only what is far from a code column is left out.
        n = counted.get(col.lower())
        if n is not None and seen and (n > 2 * MAX_CODES or (n == 1 and not seen.sampled)):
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


def _approved(
    g: Gaia, project: Project, decided: set[str], by_alias: dict[str, set[str]], alias_asset: dict[str, str]
) -> list[Settled]:
    """How the approved columns choose their row, read from their SQL: the open columns beside them follow it."""
    from gaia.services.mapping.propose import mapping_id

    out = []
    for t in project.model.columns:
        cur = (
            items.get_current(g.store, "mapping", mapping_id(project.item_prefix, t.name))
            if t.name.lower() in decided and not t.business_key
            else None
        )
        if not cur or not cur.get("transform_expr"):
            continue
        try:
            tree = sqlsafe.parse_one(qualify_expr(str(cur["transform_expr"]), by_alias)[0])
            while isinstance(tree, exp.Cast | exp.TryCast | exp.Paren):
                tree = tree.this
            if not isinstance(tree, exp.Anonymous) or not tree.expressions:
                continue
            first, order, when = tree.expressions[0], "", ""
            by = tree.expressions[1] if len(tree.expressions) == 2 else None
            chosen = by if tree.name.lower() == "max_by" and by is not None else first
            if tree.name.lower() not in {"max", "max_by"} or (by is not None) != (
                tree.name.lower() == "max_by"
            ):
                continue
            if isinstance(chosen, exp.Case):
                ifs = chosen.args.get("ifs") or []
                if chosen.this or chosen.args.get("default") or len(ifs) != 1:
                    continue
                when, inner = sqlsafe.render(ifs[0].this), ifs[0].args["true"]
            else:
                inner = chosen
            if by is not None:
                order = sqlsafe.render(inner)
            elif not when:
                continue  # MAX(a column): no row is chosen
            value, used = qualify_expr(sqlsafe.render(first if by is not None else inner), by_alias)
            reads = {alias_asset[x] for x in qualify_expr(when or order, by_alias)[1]}
            tables = {alias_asset[x] for x in used}
        except (sqlsafe.UnsafeSQL, ExprError, KeyError) as e:  # SQL a person wrote another way
            log.info("no row choice read from %s: %s", t.name, scrub_error(e, 200))
            continue
        if len(tables) != 1 or _says_which(t.name, t.type, "", value):
            continue
        m = re.fullmatch(r"\w+\.`?(\w+)`? = '([^'\\]*)'", when)
        said = (
            f"the row where {m[1]} is {m[2]}, as for {t.name}" if m else f"the row that {t.name} comes from"
        )
        way = Way(f"{said}, which is approved", when, order, single=by is None)
        refs = items.loads(cur.get("source_refs_json"), []) or []
        out.append(Settled(Pick(t.name.lower(), t, tables.pop(), value, list(refs)), way, reads))
    return out


def _only(ways: Sequence[Way]) -> Way | None:
    """The one way that all of them choose their row by."""
    return ways[0] if len({w.when or w.order for w in ways}) == 1 else None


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
    for look in (_settle, _other_kind):
        try:
            args = (by_alias,) if look is _settle else ()
            n += look(g, project, driving, joins, attempts, decided, *args)
        except ExprError as e:
            log.info("no look at repeated values for %s: %s", project.name, scrub_error(e, 200))
        except Exception as e:  # the drafts stay, and none of them is a sure one
            _unread(attempts, [t.name for t in project.model.columns if not t.business_key], decided, e)
    return n + _not_added_up(g, project, joins, attempts, decided)


def _unread(attempts: dict[str, Attempt], names: Sequence[str], decided: set[str], e: Exception) -> None:
    """Gaia couldn't look whether these columns take one of several values: each says so and asks, and the other
    columns go on."""
    why = scrub_error(str(e).splitlines()[0] if str(e) else type(e).__name__, 200)
    log.warning("no look at repeated values of %s: %s", ", ".join(names), why)
    for name in names:
        a = attempts.get(name.lower())
        if (
            a is None
            or name.lower() in decided
            or not a.val.get("compiled")
            or not a.decision.source_refs
            or a.val.get("one_of_many")
        ):
            continue
        a.val["one_of_many"] = (
            f"Gaia couldn't check whether {name} has several values for one row of the new table, because reading the "
            f"data failed ({why}). Is this the right source for it?"
        )
        a.decision = a.decision.model_copy(update={"confidence": min(a.decision.confidence, 0.4)})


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
        return 0
    alias_asset = asset_by_alias(project)
    keyed = {alias_asset[x] for k in key_sql.values() for x in qualify_expr(k, by_alias)[1]}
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
        return 0
    n = 0
    settled = _approved(g, project, decided, by_alias, alias_asset)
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
    # how the row of the main table is chosen, which joined values follow
    order = _newest(g, driving, project.aliases()[driving], every)[0]
    of_main = [x.way for x in settled if {r.lower() for r in x.reads} == {driving.lower()}]
    lead = _only([_as_here(w, [], every, order, g, driving) for w in of_main])
    for asset, picks in sorted(found.items(), key=lambda x: x[0].lower() != driving.lower()):
        # the key can come from a joined table, and the rows are grouped by it: that table is read here too
        path = join_path(joins, driving, ({asset} | keyed) - {driving})
        if any(j.get("fan_out") for j in path):
            continue  # that join is stopped already, and its fix decides this
        there = [x for x in settled if {r.lower() for r in x.reads} == {asset.lower()}]
        try:
            some, way = _of_table(g, project, driving, path, asset, picks, attempts, keys, every, lead, there)
        except ExprError:
            raise
        except Exception as e:
            _unread(attempts, [p.target.name for p in picks], decided, e)
            continue
        n += some
        if asset.lower() == driving.lower():
            lead = way or lead
    return n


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
    settled: Sequence[Settled] = (),
) -> tuple[int, Way | None]:
    """(how many drafts changed, how the row was chosen for the columns whose own words don't say). A joined table has
    one row for each row of the main table, so which of its rows is used follows from the main table's row (``lead``).
    ``settled``: the approved columns that choose their row by this table. A blank is a value too: the newest row of a
    driver has no end date, and an older row's date beside it would be wrong."""
    alias, table = project.aliases()[asset], AssetRef.parse(asset).table
    frm = from_clause(g, project, driving, path)
    where = " WHERE " + " AND ".join(f"({k}) IS NOT NULL" for k in keys)
    by = ", ".join(keys)
    got = g.engine.sql(
        "SELECT COUNT(*) AS n, "
        + ", ".join(
            f"SUM(CASE WHEN d{i} + b{i} > 1 THEN 1 ELSE 0 END) AS d{i}, "
            f"SUM(CASE WHEN d{i} = 1 AND b{i} = 1 THEN 1 ELSE 0 END) AS b{i}"
            for i in range(len(picks))
        )
        + " FROM (SELECT "
        + ", ".join(
            f"COUNT(DISTINCT {p.sql}) AS d{i}, MAX(CASE WHEN ({p.sql}) IS NULL THEN 1 ELSE 0 END) AS b{i}"
            for i, p in enumerate(picks)
        )
        + f" {frm}{where} GROUP BY {by}) x"
    )[0]
    total = int(got["n"] or 0)
    many = {p.name: int(got[f"d{i}"] or 0) for i, p in enumerate(picks)}
    blanks = {p.name: int(got[f"b{i}"] or 0) for i, p in enumerate(picks)}  # of these: one value, or none
    if not any(many.values()):
        return 0, None
    values = [p.sql for p in picks]
    skip = {table_and_column(r)[1].lower() for p in picks for r in p.refs}
    codes = _codes(g, asset, alias, keys, frm + where, values, skip)
    order, date = _newest(g, driving, project.aliases()[driving], every)
    joined, main = asset.lower() != driving.lower(), AssetRef.parse(driving).table
    ways = {p.name: _choose(codes, p, order) for p in picks}
    # "postal_code" beside "billing_city": the same row, so the same address
    agreed = [_as_here(x.way, codes, every, order, g, driving) for x in settled] + [
        w for w in ways.values() if w
    ]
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
    rest = _only(agreed) or other
    # the same column again under another name ("shipping_city" beside "billing_city") is another row's value
    taken = {p.sql for p in picks if ways[p.name]} | {
        x.pick.sql for x in settled if _choose(codes, x.pick, order)
    }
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
        _put(attempts[p.name], p, way, sql, many[p.name], total, blank, table, project.entity, blanks[p.name])
        if joined and sql:
            a = attempts[p.name]
            why = (
                f"{main} has several rows for one row of {project.entity}, and each finds its own row of {table}. This "
                f"takes {way.said}, so it fits the other columns that Gaia takes from that {main} row."
            )
            a.decision = a.decision.model_copy(update={"rationale": why})
        n += 1
    return n, rest


def _as_here(
    way: Way, codes: list[dict[str, Any]], every: list[str], order: str, g: Gaia, driving: str
) -> Way:
    """An approved choice of a row, for the columns that are still open: a kind that has one set of values for the
    approved columns can have several for these, and rows that tie for those need not be the same for these."""
    if way.when:
        single = any(
            one and way.when == f"{c['ref']} = {text_literal(v)}" for c in codes for v, _, one in c["values"]
        )
        return replace(way, single=single, order=way.order or order)
    if unique_keys(g, driving):
        return way
    return replace(way, order=f"STRUCT({', '.join([way.order, *every])})")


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
    a: Attempt,
    p: Pick,
    way: Way,
    sql: str,
    many: int,
    total: int,
    blank: int,
    table: str,
    entity: str,
    or_blank: int = 0,
) -> None:
    """``or_blank``: how many of ``many`` have one value in some rows and a blank in others."""
    alike = "" if not or_blank else ", or a value in one row and a blank in another"
    says = (
        f"{many:,} of {total:,} rows of {entity} have several different values for {p.target.name} in {table}{alike}. "
        if many
        else ""
    )
    if sql:
        empty = f" {blank:,} rows have no such value and stay empty." if blank and way.when else ""
        if blank and or_blank and not way.when:
            empty = f" That leaves {blank:,} rows empty, because their row has no value for it."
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
    driving: str,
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
