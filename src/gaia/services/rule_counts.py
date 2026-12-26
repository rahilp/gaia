"""A business rule tried on the tables before anyone approves it: does its SQL run, how many rows match, and what
do some of the matching and the other rows look like.

SQL that reads well can still fail (``datediff('day', a, b)``), need rows of two tables that nothing ties together, or
match nothing: ``refund = 0`` is never true in a column that is blank wherever nothing was refunded, because a blank
isn't 0. The rows this returns are as they are in the table: whoever shows them or sends them to a model masks them
first (``shown``)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.business_rules import expand
from gaia.domain.nested import parts_of
from gaia.domain.scrub import plain_error, scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

SAYS_WHICH_ROWS = ("classification", "filter", "validation")
_IS_ZERO = re.compile(r"(?<![(\w])\{(\w+)\}\s*=\s*0(?:\.0+)?(?![\w.])")
BLANK_AS_ZERO = (
    "{column} is blank in {blank:,} of {rows:,} rows and never 0, so the SQL counts a blank as 0. "
    "Without that the rule would match no row"
)
ONE_VALUE = "It works out one value for all rows together, so it can't say which rows count."
NO_COLUMN = "An input of the formula has no column yet, so it can't run."
EXAMPLES = 5  # rows of each side
MORE_COLUMNS = 4  # columns the formula doesn't read, shown with the examples
MOST_GROUPS = 100  # more different values than this are no groups
GIVES = "The formula gives"
GROUPS = 8  # values shown of a formula that isn't a yes or no


@dataclass
class Counted:
    rows: int = 0
    matching: int = 0
    never: list[str] = field(default_factory=list)  # why no row matches, a sentence each
    blank_not_zero: dict[str, tuple[str, int]] = field(
        default_factory=dict
    )  # input -> (its column, blank rows)
    table: str = ""
    problem: str = ""  # why Gaia couldn't count
    error: str = ""  # why the formula can't be used as it is: it isn't approved then
    groups: list[tuple[str, int]] = field(default_factory=list)  # value -> rows, when it isn't a yes or no
    kinds: int = 0  # how many different values there are in all
    yes: list[Row] = field(default_factory=list)  # some rows that match, and some that don't
    no: list[Row] = field(default_factory=list)
    columns: dict[str, str] = field(default_factory=dict)  # name in yes and no -> catalog.schema.table.column
    reads: list[str] = field(default_factory=list)  # the columns the formula itself reads
    hidden: dict[str, str] = field(default_factory=dict)  # which of them are masked, and why


class CantUse(ValueError):
    """Why a formula can't be used, in words that hold no data."""


CantCount = CantUse  # for whoever only wants its rows


@dataclass
class Source:
    """The rows a formula is worked out on."""

    base: str  # the table each row is one row of
    sql: str  # what FROM reads
    alias: dict[str, str]  # table in lower case -> its name in the query
    tables: list[str]  # the engine's names of every table that may be read


def _tick(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _short(asset: str) -> str:
    return asset.split(".")[-1]


def links(g: Gaia) -> tuple[list[Row], list[Row]]:
    """(approved, waiting) links between tables: ``table``, ``other`` and ``on``, pairs of columns."""
    if not g.store.table_exists("gaia_table_keys"):
        return [], []
    ok: list[Row] = []
    waiting: list[Row] = []
    for r in g.store.select("gaia_table_keys", {"kind": "foreign", "is_current": True}):
        mine = [str(c) for c in items.loads(r.get("columns_json"), []) or []]
        theirs = [str(c) for c in items.loads(r.get("ref_columns_json"), []) or []]
        if not mine or len(mine) != len(theirs) or not r.get("ref_asset"):
            continue
        link = {
            "table": str(r["asset_id"]),
            "other": str(r["ref_asset"]),
            "on": list(zip(mine, theirs, strict=True)),
        }
        if r.get("status") in ("approved", "published"):
            ok.append(link)
        elif r.get("status") in items.WAITING:
            waiting.append(link)
    return ok, waiting


def _no_link(a: str, b: str, waiting: list[Row]) -> str:
    said = f"It reads {_short(a)} and {_short(b)}, and Gaia knows no approved link between their rows."
    for x in waiting:
        if {x["table"].lower(), x["other"].lower()} == {a.lower(), b.lower()}:
            on = " and ".join(m if m == t else f"{m} = {t}" for m, t in x["on"])
            return (
                f"{said} A link on {on} waits for a decision. Approve it on the page of {_short(x['table'])} "
                "first, or use columns of one table."
            )
    return f"{said} Use columns of one table, or add the link on the page of {_short(a)} first."


def source(g: Gaia, tables: list[str], about: str = "") -> Source:
    """FROM for a formula over these tables. Several are only joined over an approved link, from the table with the
    many rows to the one it points at, so no row is counted twice. ``about``: the table the rule is about, whose rows
    are counted even when the formula only reads a table it points at. Raises ``CantUse``."""
    if about and about.lower() not in {t.lower() for t in tables}:
        try:
            got = source(g, [about, *tables])
        except CantUse:
            return source(g, tables)
        return got if got.base.lower() == about.lower() else source(g, tables)
    ids = {t.lower(): t for t in tables}
    if len(ids) == 1:
        ok: list[Row] = []
        waiting: list[Row] = []
    else:
        ok, waiting = links(g)
    best: tuple[int, str, dict[str, str], list[str]] | None = None
    for start in sorted(ids, key=lambda k: k != about.lower()):
        alias, joins = {start: "gaia_r0"}, []
        grew = True
        while grew:
            grew = False
            for x in ok:
                mine, other = x["table"].lower(), x["other"].lower()
                if mine in alias and other in ids and other not in alias:
                    alias[other] = f"gaia_r{len(alias)}"
                    on = " AND ".join(
                        f"{alias[mine]}.{_tick(a)} = {alias[other]}.{_tick(b)}" for a, b in x["on"]
                    )
                    joins.append(f"LEFT JOIN {_name(g, ids[other])} AS {alias[other]} ON {on}")
                    grew = True
        if best is None or len(alias) > best[0]:
            best = (len(alias), start, alias, joins)
    assert best is not None
    _, start, alias, joins = best
    if left := [t for k, t in ids.items() if k not in alias]:
        raise CantUse(_no_link(ids[start], left[0], waiting))
    return Source(
        ids[start],
        " ".join([f"{_name(g, ids[start])} AS gaia_r0", *joins]),
        alias,
        [_name(g, t) for t in ids.values()],
    )


def _name(g: Gaia, asset: str) -> str:
    return g.engine.table_name(AssetRef.parse(asset))


def _condition(tree: exp.Expr) -> bool:
    node = tree.unnest()
    return isinstance(node, exp.Connector | exp.Predicate | exp.Not | exp.Boolean | exp.Exists)


def _over_all_rows(tree: exp.Expr) -> bool:
    """Whether the formula adds up all rows into one value, as SUM(a) does and SUM(a) OVER (...) and a query in
    brackets don't."""
    return any(
        call.name.lower() in sqlsafe.AGGREGATES and call.find_ancestor(exp.Window, exp.Select) is None
        for call in tree.find_all(exp.Anonymous)
    )


def _inner_tables(g: Gaia, tree: exp.Expr, refs: Mapping[str, list[str]]) -> list[str]:
    """The tables a query in brackets inside the formula reads, each put in as the engine knows it. Each must be one
    Gaia knows, and its rows must belong to the rule's own rows by an approved link, directly or over another table
    in the same query. Raises ``CantUse``."""
    inside = list(tree.find_all(exp.Table))
    if not inside:
        return []
    known = {
        str(r["asset_id"]).lower(): str(r["asset_id"])
        for r in g.store.select("gaia_assets", {"in_scope": True})
    }
    # the columns that can be compared with: the inputs, and those of a tied table in the same query
    tied: dict[str, set[str]] = {}
    for p in refs.values():
        tied.setdefault(".".join(p[:3]).lower(), set()).add(p[3].lower())
    ok, waiting = links(g)
    out: list[str] = []
    left: list[tuple[str, set[str]]] = []
    for t in inside:
        name = ".".join(p for p in (t.catalog, t.db, t.name) if p).lower()
        hit = [a for k, a in known.items() if k == name or k.endswith("." + name)]
        if len(hit) != 1:
            raise CantUse(f"It reads {name}, which isn't one of the tables Gaia knows.")
        out.append(_name(g, hit[0]))
        real = exp.to_table(out[-1], dialect="databricks")
        for part in ("this", "db", "catalog"):
            t.set(part, real.args.get(part))
        around = t.find_ancestor(exp.Select)
        used = {c.name.lower() for c in around.find_all(exp.Column)} if around else set()
        if hit[0].lower() not in tied:
            left.append((hit[0], used))
    why = ""
    while left:
        for asset, used in left:
            need: list[tuple[str, list[tuple[str, str]]]] = []  # a tied table, (column here, column there)
            for x in ok:
                if x["table"].lower() == asset.lower() and x["other"].lower() in tied:
                    need.append((x["other"].lower(), x["on"]))
                elif x["other"].lower() == asset.lower() and x["table"].lower() in tied:
                    need.append((x["table"].lower(), [(b, a) for a, b in x["on"]]))
            if any(all(a.lower() in used and b.lower() in tied[o] for a, b in on) for o, on in need):
                tied[asset.lower()] = used
                left.remove((asset, used))
                break
            if need:
                on = " and ".join(a if a == b else f"{a} = {b}" for a, b in need[0][1])
                why = (
                    f"The rows of {_short(asset)} belong to those of {_short(need[0][0])} by {on}. "
                    "The SQL has to compare all of these, each with its own input."
                )
        else:
            raise CantUse(why or _no_link(".".join(next(iter(refs.values()))[:3]), left[0][0], waiting))
    return out


class _Tried:
    """One formula bound to its rows: the pieces the queries below are put together from."""

    def __init__(self, g: Gaia, sql: str, refs: dict[str, list[str]], about: str = "") -> None:
        self.refs = refs
        self.src = source(g, list(dict.fromkeys(".".join(p[:3]) for p in refs.values())), about)
        self.cols = {
            n: ".".join([self.src.alias[".".join(p[:3]).lower()], *(_tick(x) for x in p[3:])])
            for n, p in refs.items()
        }
        # one name per input, so the parts of the condition can be told apart; the columns go in at the end
        self.tree = sqlsafe.parse_one(expand(sql, {n: f"gaia_in_{n}" for n in refs}))
        self.nested = self.tree.find(exp.Select) is not None
        self.tables = [*self.src.tables, *_inner_tables(g, self.tree, refs)]
        both = self.tree.unnest()
        self.condition = _condition(self.tree)
        self.parts = list(both.flatten()) if isinstance(both, exp.And) else [both]
        self.value = self.bound(self.tree)

    def bound(self, node: exp.Expr) -> str:
        text = sqlsafe.render(node)
        for n in sorted(self.cols, key=len, reverse=True):
            text = re.sub(rf"\bgaia_in_{re.escape(n)}\b", self.cols[n].replace("\\", r"\\"), text)
        return text if self.nested else sqlsafe.checked_expression(text)

    def ask(self, g: Gaia, query: str) -> list[Row]:
        tree = sqlsafe.parse_one(query)
        sqlsafe.check_query(tree, self.tables)
        return g.engine.sql(sqlsafe.render(tree))


def _refs(row: Mapping[str, Any]) -> dict[str, list[str]]:
    sql = str(row.get("expression_sql") or "")
    inputs = {
        str(i["name"]): str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []
    }
    return {n: parts_of(c) for n, c in inputs.items() if "{" + n + "}" in sql}


def _said(why: str) -> str:
    why = re.sub(r"(?:\s*\.?\s*\()+\.?$", "", why.strip())  # a bracket left open where data was cut out
    return why[:1].upper() + why[1:] + ("" if why.endswith((".", "?", "!")) else ".")


def count(g: Gaia, row: Row, *, examples: bool = False) -> Counted | None:
    """Try the formula of a rule on its tables. None when there is nothing to try (no SQL, or no column in it).
    ``examples``: also read a few rows that match and a few that don't."""
    sql = str(row.get("expression_sql") or "").strip()
    refs = _refs(row)
    if not sql or row.get("rule_type") == "precedence":
        return None
    if any(len(p) < 4 for p in refs.values()):
        return Counted(problem=NO_COLUMN, error=NO_COLUMN)
    if not refs:
        return None
    says_which = row.get("rule_type") in SAYS_WHICH_ROWS
    table = ".".join(next(iter(refs.values()))[:3])
    try:
        got = _Tried(g, sql, refs, str(row.get("asset_id") or ""))
        table = got.src.base
        if _over_all_rows(got.tree):
            if says_which:
                raise CantUse(ONE_VALUE)
            got.ask(g, f"SELECT {got.value} AS v FROM {got.src.sql}")
            return Counted(table=table)
        if any(c.name.lower() in sqlsafe.MANY_ROWS for c in got.tree.find_all(exp.Anonymous)):
            raise CantUse("It makes several rows out of one, so the rows can't be counted.")
        out = _condition_counts(g, got) if got.condition else _groups(g, got)
        out.table = table
        out.reads = [".".join(p) for p in refs.values()]
        if row.get("rule_type") in ("filter", "validation") and out.groups:
            raise CantUse("It gives other values than true and false, so it can't say which rows count.")
        if row.get("rule_type") == "classification" and out.kinds > MOST_GROUPS:
            raise CantUse(f"It gives {out.kinds:,} different values, so it doesn't say which rows count.")
    except CantUse as e:
        return Counted(table=table, error=str(e), problem=str(e))
    except Exception as e:
        log.info("rule %s can't run: %s", row.get("rule_id"), scrub_error(e))
        return Counted(table=table, error=_said(plain_error(e)), problem=_said(plain_error(e)))
    if examples and out.rows:
        try:
            _examples(g, got, out)
        except Exception as e:  # the count is what decides; the rows only help to read it
            log.info("no rows shown for rule %s: %s", row.get("rule_id"), scrub_error(e))
    return out


def left_out(g: Gaia, row: Row) -> tuple[str, str] | None:
    """(the table, the query for its rows that the rule doesn't count). A condition that is blank for a row doesn't
    count it either. None for a rule that doesn't say which rows count. Raises ``CantCount``."""
    refs = _refs(row)
    if not row.get("expression_sql") or not refs or row.get("rule_type") not in SAYS_WHICH_ROWS:
        return None
    if any(len(p) < 4 for p in refs.values()):
        raise CantUse(NO_COLUMN)
    try:
        got = _Tried(g, str(row["expression_sql"]), refs, str(row.get("asset_id") or ""))
        if row["rule_type"] == "classification" and not got.condition:
            return None  # a CASE that names groups
        if _over_all_rows(got.tree):
            raise CantUse(ONE_VALUE)
    except CantUse:
        raise
    except Exception as e:
        raise CantUse(_said(plain_error(e))) from e
    if got.tree.find(exp.Window) is None:
        return got.src.base, (f"SELECT gaia_r0.* FROM {got.src.sql} WHERE NOT COALESCE(({got.value}), FALSE)")
    # a WHERE takes no window function, so it is worked out beside the row first
    return got.src.base, (
        f"SELECT gaia_q.gaia_row.* FROM (SELECT struct(gaia_r0.*) AS gaia_row, {got.value} AS gaia_v "
        f"FROM {got.src.sql}) AS gaia_q WHERE NOT COALESCE(gaia_q.gaia_v, FALSE)"
    )


def _condition_counts(g: Gaia, got: _Tried) -> Counted:
    inner = [
        f"{got.value} AS v",
        *(f"{got.bound(p)} AS p{i}" for i, p in enumerate(got.parts)),
        *(f"{c} IS NULL AS b{i}" for i, c in enumerate(got.cols.values())),
    ]
    names = ["v", *(f"p{i}" for i in range(len(got.parts))), *(f"b{i}" for i in range(len(got.cols)))]
    sums = ", ".join(f"SUM(CASE WHEN {n} THEN 1 ELSE 0 END) AS {n}" for n in names)
    r = got.ask(
        g, f"SELECT COUNT(*) AS n, {sums} FROM (SELECT {', '.join(inner)} FROM {got.src.sql}) AS gaia_q"
    )[0]
    out = Counted(rows=int(r["n"] or 0), matching=int(r["v"] or 0))
    if not out.rows or out.matching:
        return out
    blank = {n: int(r[f"b{i}"] or 0) for i, n in enumerate(got.cols)}
    for i, part in enumerate(got.parts):
        if int(r[f"p{i}"] or 0):
            continue
        said = re.sub(r"\((gaia_in_\w+)\)", r"\1", sqlsafe.render(part))
        names = [n for n in got.cols if re.search(rf"\bgaia_in_{re.escape(n)}\b", said)]
        for n in names:
            said = re.sub(rf"\bgaia_in_{re.escape(n)}\b", ".".join(got.refs[n][3:]), said)
        node = part.unnest()
        zero = isinstance(node, exp.EQ) and any(
            isinstance(x.unnest(), exp.Literal) and not x.unnest().is_string and float(x.unnest().this) == 0
            for x in (node.left, node.right)
        )
        if zero and len(names) == 1 and blank[names[0]]:
            col = ".".join(got.refs[names[0]][3:])
            out.blank_not_zero[names[0]] = (col, blank[names[0]])
            out.never.append(
                f"{col} is never 0. It is blank in {blank[names[0]]:,} of {out.rows:,} rows, and a blank isn't 0."
            )
        else:
            out.never.append(f"{said} is true for none of the {out.rows:,} rows.")
    if not out.never:
        out.never.append("Each part of it is true for some rows, but never for the same row.")
    return out


def _groups(g: Gaia, got: _Tried) -> Counted:
    """The values of a formula that isn't a plain condition, such as a CASE. One that is true or false after all is
    counted like a condition."""
    rows = got.ask(
        g,
        "SELECT v, n, SUM(n) OVER () AS total, COUNT(*) OVER () AS kinds FROM (SELECT v, COUNT(*) AS n FROM "
        f"(SELECT {got.value} AS v FROM {got.src.sql}) AS gaia_q GROUP BY v) AS gaia_g ORDER BY n DESC LIMIT {GROUPS}",
    )
    if not rows:
        return Counted()
    out = Counted(rows=int(rows[0]["total"] or 0))
    if all(r["v"] is None or isinstance(r["v"], bool) for r in rows):
        got.condition = True
        out.matching = sum(int(r["n"]) for r in rows if r["v"])
        if not out.matching:
            out.never.append(f"It is true for none of the {out.rows:,} rows.")
        return out
    out.kinds = int(rows[0]["kinds"] or 0)
    out.groups = [("no value" if r["v"] is None else str(r["v"]), int(r["n"])) for r in rows]
    return out


def _more_columns(g: Gaia, got: _Tried) -> list[str]:
    """Columns the formula doesn't read that say what a row is: its key, and the columns with a few values each,
    such as a kind of event, where a condition the words ask for is easily left out."""
    base = got.src.base
    read = {".".join(p).lower() for p in got.refs.values()}
    key: list[str] = []
    if g.store.table_exists("gaia_table_keys"):
        for k in g.store.select("gaia_table_keys", {"asset_id": base, "kind": "primary", "is_current": True}):
            if k.get("status") in ("approved", "published", *items.WAITING):
                key = [str(c) for c in items.loads(k.get("columns_json"), []) or []][:2]
    few: list[tuple[int, str]] = []
    for r in g.store.select("gaia_profiles", {"asset_id": base}):
        p = items.loads(r.get("profile_json"), {}) or {}
        kinds = int(p.get("distinct_count") or p.get("approx_distinct") or 0)
        if 2 <= kinds <= 20 and "." not in str(r["column_name"]):
            few.append((kinds, str(r["column_name"])))
    names = [*key, *(c for _, c in sorted(few))]
    out = [f"{base}.{c}" for c in dict.fromkeys(names) if f"{base}.{c}".lower() not in read]
    return out[:MORE_COLUMNS]


def _examples(g: Gaia, got: _Tried, out: Counted) -> None:
    """A few rows of each side. Of the others, those that miss the condition by the least come first: they show best
    where the line is drawn."""
    cols: dict[str, str] = {}  # full name -> its SQL
    for n, p in got.refs.items():
        cols.setdefault(".".join(p), got.cols[n])
    for c in _more_columns(g, got):
        cols[c] = f"gaia_r0.{_tick(c.split('.')[-1])}"
    short = [c.split(".", 3)[-1] for c in cols]
    names = [
        s if [x.lower() for x in short].count(s.lower()) == 1 else ".".join(c.split(".")[2:])
        for c, s in zip(cols, short, strict=True)
    ]
    near = " + ".join(f"CASE WHEN {got.bound(p)} THEN 1 ELSE 0 END" for p in got.parts)
    inner = ", ".join(
        [f"{got.value} AS v", f"{near} AS near", *(f"{c} AS c{i}" for i, c in enumerate(cols.values()))]
        if got.condition
        else [f"{got.value} AS v", "0 AS near", *(f"{c} AS c{i}" for i, c in enumerate(cols.values()))]
    )
    picked = ", ".join(["v", *(f"c{i}" for i in range(len(cols)))])
    source = f"FROM (SELECT {inner} FROM {got.src.sql}) AS gaia_q"
    out.columns = dict(zip(names, cols, strict=True))

    def rows(where: str, order: str = "") -> list[Row]:
        found = got.ask(g, f"SELECT {picked} {source} {where} {order} LIMIT {EXAMPLES}")
        return [
            {
                **({} if got.condition else {GIVES: r["v"]}),
                **{n: r[f"c{i}"] for i, n in enumerate(names)},
            }
            for r in found
        ]

    if not got.condition:
        out.yes = rows("WHERE v IS NOT NULL")
        return
    if out.matching:
        out.yes = rows("WHERE v")
    if out.matching < out.rows:
        out.no = rows("WHERE NOT COALESCE(v, FALSE)", "ORDER BY near DESC" if len(got.parts) > 1 else "")


def shown(
    g: Gaia,
    got: Counted,
    mask: Callable[[Any, str, Any], Any],
    *,
    verdict: Callable[[Any, str, str], Any] | None = None,
) -> Counted:
    """``got`` with its rows and values masked. ``mask``: what makes a value fit to be seen, given the value, its
    column's name and what is known about the column. ``verdict``: how that is known, for a page that reads no tags."""
    from gaia.services.masking import Sensitivity

    sens = Sensitivity(g, describe=verdict is None)

    def known(ref: str) -> Any:
        if verdict is None:
            return sens.for_ref(ref)
        p = parts_of(ref)
        return verdict(sens, ".".join(p[:3]), p[3])

    verdicts = {n: known(c) for n, c in got.columns.items()}

    def clean(rows: list[Row]) -> list[Row]:
        return [
            {
                k: mask(None if v is None else str(v), got.columns[k], verdicts[k]) if k in verdicts else v
                for k, v in r.items()
            }
            for r in rows
        ]

    on = g.cfg.privacy.mask_pii
    out = replace(got, yes=clean(got.yes), no=clean(got.no))
    out.hidden = {
        n: "unsure" if getattr(v, "unchecked", None) else "personal"
        for n, v in verdicts.items()
        if v.sensitive and on
    }
    if any(known(c).sensitive for c in got.reads):  # a value worked out from a personal column can hold it
        out.groups = []
        for r in (*out.yes, *out.no):
            r.pop(GIVES, None)
    return out


def check(g: Gaia, row: Row) -> None:
    """Raise when the formula of this rule can't be used, before anyone's approval counts."""
    from gaia.services.quality.can_run import RuleCantRun

    if row.get("rule_type") == "precedence":
        return
    got = count(g, row)
    if got is not None and got.error:
        raise RuleCantRun(f"The rule's formula can't run, so the rule wasn't approved. {got.error}")


def blanks_as_zero(g: Gaia, row: Row) -> tuple[str, list[str]] | None:
    """(the SQL with blanks counted as 0, why) for a condition that can never be true because a column is blank
    where the words say 0. None when that isn't what is wrong, or doesn't help."""
    got = count(g, row)
    if got is None or not got.blank_not_zero:
        return None
    sql = _IS_ZERO.sub(
        lambda m: f"COALESCE({{{m[1]}}}, 0) = 0" if m[1] in got.blank_not_zero else m[0],
        str(row["expression_sql"]),
    )
    if sql == row["expression_sql"]:
        return None
    again = count(g, {**row, "expression_sql": sql})
    if again is None or not again.matching:
        return None
    return sql, [
        BLANK_AS_ZERO.format(column=c, blank=n, rows=got.rows) for c, n in got.blank_not_zero.values()
    ]
