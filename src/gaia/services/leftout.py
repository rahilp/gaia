"""The rows a decision takes out, so that a person sees them before approving it (D-254).

Every place where Gaia's work leaves rows out has one query here that returns exactly those rows: a row filter, a
join that keeps only matches or one row per key, the generated code (rows without a key, repeats of a key, a blank
required column), a pipeline check that keeps failing rows aside, a correction that drops copies, and the matching
rules, which skip rows without an ID. A person who only reads a count can't tell a test record from a customer."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.profiling import _q

Row = dict[str, Any]
SHOWN = 200  # rows on the page; the count is always of all of them
TAKES_OUT = ("quarantine", "drop")  # what a pipeline check can do with a failing row that isn't loading it
# A changed one of these leaves out other rows, so they have to be shown again.
DECIDES = {
    "map_filter": ("filter_sql",),
    "map_join": ("join_type", "condition_sql", "join_filter_sql", "fix_json"),
    "pipeline_expectation": ("action", "expectation_sql"),
    "map_artifact": ("version",),
    "match_set": ("version",),
    "dq_correction": ("correction_id", "fix_hash"),
    "business_rule": ("expression_sql", "inputs_json"),
}
LOOK_FIRST = "Look at the rows this leaves out before you approve it."


class CantShow(ValueError):
    """The rows can't be read, with the reason in words. Nobody can approve what nobody could look at."""


class CantTell(CantShow):
    """What is approved is words and SQL that Gaia can't try by itself, such as a rule over two tables. The person
    is told so and may go on."""


@dataclass
class Seen:
    """What one reason leaves out, as a person may see it: the count of all, and the first rows with personal data
    masked. ``rows`` None: they can't be shown, and ``why`` says why."""

    why: str
    total: int
    rows: list[Row] | None
    query: str = ""  # gives every one of them, to run with one's own access
    masked: bool = True  # False while masking is off
    blanks: str = ""  # as for ``Part``
    common: str = ""  # what the shown rows have in common, in words


def in_common(rows: list[Row], columns: list[str], total: int) -> str:
    """What these rows share in the columns that decide it: "All of them have PU in stop_type." Only columns with a
    few different values say anything; ``columns`` are ones whose values this person may read."""
    said = []
    for c in columns:
        values = list(dict.fromkeys(str(r.get(c) if r.get(c) is not None else "").strip() for r in rows))
        if len(values) > 3 or (len(values) > 1 and len(values) == len(rows)):
            continue
        words = [v if v else "no value" for v in values]
        said.append(f"{' or '.join([', '.join(words[:-1]), words[-1]] if len(words) > 1 else words)} in {c}")
    if not said:
        return ""
    who = (
        ("This row has" if total == 1 else "All of them have")
        if len(rows) >= total
        else f"The first {len(rows):,} of {total:,} all have"
    )
    return f"{who} {' and '.join(said[:2])}."


class LookFirst(ValueError):
    """Raised instead of doing it: ``parts`` are the rows it leaves out, for a person to look at. Only doing it
    again inside ``agreed()``, which the window's own button does, goes through. Having seen the window and closed it
    is not a yes, so the next Approve anywhere shows it again."""

    def __init__(
        self, parts: list[Seen], what: list[str], *, deletes: bool = False, fails: Sequence[Seen] = ()
    ) -> None:
        super().__init__(LOOK_FIRST)
        self.parts, self.what, self.deletes = parts, what, deletes
        self.fails = list(fails)  # rows that fail a check and are loaded all the same: most of the table

    @contextmanager
    def agreed(self) -> Iterator[None]:
        token = _agreed.set(_agreed.get() | set(self.what))
        try:
            yield
        finally:
            _agreed.reset(token)


_agreed: ContextVar[frozenset[str]] = ContextVar("gaia_rows_agreed", default=frozenset())


def is_agreed(what: str) -> bool:
    return what in _agreed.get()


def agreeing(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """For the demo's own script, which decides as made-up people on made-up data and has nobody to show rows to."""
    try:
        return fn(*args, **kwargs)
    except LookFirst as x:
        with x.agreed():
            return fn(*args, **kwargs)


@dataclass(frozen=True)
class Part:
    """One reason rows are left out. ``asset``: the table whose columns they have, or None for the columns of the
    new table that ``project_id`` builds."""

    why: str
    sql: str
    asset: str | None = None
    project_id: str | None = None
    blanks: str = ""  # the main table, when its rows stay and only what is joined to them is left blank
    personal: frozenset[str] = frozenset()  # columns known to be personal besides what the two above say
    # columns of joined tables that decided it: (the name shown, its table, its column)
    beside: tuple[tuple[str, str, str], ...] = ()
    among: str = ""  # the query for all the rows these are picked from, where a share says something


def _fix(row: Row) -> str:
    return str((items.loads(row.get("fix_json"), {}) or {}).get("applied") or "")


def _report(row: Row) -> Row:
    return items.loads(row.get("validation_report_json"), {}) or {}


def takes_out(item_type: str, row: Row) -> bool:
    """Whether approving this row can leave rows out. Reads only the item, so a list can ask for each of its rows."""
    if item_type == "map_filter":
        return True
    if item_type == "map_join":
        inner = str(row.get("join_type") or "").strip().lower() == "inner"
        return inner or bool(row.get("join_filter_sql")) or _fix(row) == "dedupe"
    if item_type == "pipeline_expectation":
        return row.get("action") in TAKES_OUT
    if item_type == "dq_correction":
        return row.get("kind") == "drop_copies"
    if item_type == "map_artifact":
        parts = _report(row).get("left_out")
        # code from before Gaia counted them, and a count that failed: nobody knows, so someone looks
        return parts is None or any(p.get("rows") != 0 for p in parts)
    if item_type == "business_rule":
        return row.get("rule_type") == "filter" and bool(str(row.get("expression_sql") or "").strip())
    if item_type == "match_set":
        checks = items.loads(row.get("checks_json"), {}) or {}
        return any(int(s.get("blank") or 0) for s in checks.get("sources") or [])
    return False


def signature(item_type: str, item_id: str, row: Row) -> str:
    """What was shown: the item and the fields that decide which rows it leaves out."""
    said = [str(row.get(f) or "").strip() for f in DECIDES.get(item_type, ())]
    if item_type == "map_join":
        said[0] = said[0].lower()
    if item_type == "map_filter":
        from gaia.services.mapping.filters import leaves_rows

        if leaves_rows(row):  # the main table's rows, and not only those of the table it reads
            said.append("rows")
    return hashlib.sha256(json.dumps([item_type, item_id, *said]).encode()).hexdigest()


def counts_only(item_type: str, row: Row) -> bool:
    """A check whose failing rows are loaded and counted: no row is lost, but most rows failing says that the check or
    the code is wrong."""
    return item_type == "pipeline_expectation" and row.get("action") == "warn"


def most_fail(g: Gaia, row: Row) -> tuple[Part, int, int] | None:
    """The rows that fail this check today, how many, and of how many, when it is half of them or more."""
    (part,) = _check(g, row)
    got = g.engine.sql(
        f"SELECT (SELECT COUNT(*) FROM (\n{part.sql}\n) f) AS failed, (SELECT COUNT(*) FROM (\n{part.among}\n) a) AS n"
    )[0]
    failed, n = int(got["failed"] or 0), int(got["n"] or 0)
    return (part, failed, n) if failed and failed * 2 >= n else None


def parts(g: Gaia, item_type: str, row: Row) -> list[Part]:
    """The queries for this item as it stands in ``row``, which may hold a reviewer's unsaved changes."""
    if item_type != "map_artifact" and not takes_out(item_type, row):  # code says it with today's rows, below
        return []
    from gaia.services.mapping.sqlbuild import ExprError

    try:
        return _PARTS[item_type](g, row)
    except CantShow:
        raise
    except ExprError as e:
        if item_type != "map_filter":
            raise
        raise ValueError(f"That filter doesn't work: {str(e).rstrip('.')}.") from e
    except KeyError as e:
        raise CantShow(f"Gaia can't find what this was made from: {e.args[0] if e.args else e}.") from e


def look(g: Gaia, part: Part, limit: int = SHOWN) -> tuple[int, list[Row]]:
    """(how many rows, the first of them)."""
    got = g.engine.sql(
        f"SELECT *, COUNT(*) OVER () AS _gaia_total FROM (\n{part.sql}\n) _gaia_out LIMIT {int(limit)}"
    )
    total = int(got[0]["_gaia_total"]) if got else 0
    return total, [{k: v for k, v in r.items() if k != "_gaia_total"} for r in got]


# One function per kind of item -------------------------------------------------------------------------------
def _project_of(g: Gaia, row: Row) -> Any:
    """The project, narrowed to the branch the item belongs to."""
    from gaia.services.mapping.project import load_project
    from gaia.services.mapping.union import union_branches

    project = load_project(g, str(row["project_id"]))
    asset = str(row.get("asset_id") or row.get("left_asset") or "").lower()
    if not row.get("branch_id"):
        return project
    for b in union_branches(g, project) or []:
        if b.item_prefix == row["branch_id"] and asset in {a.lower() for a in b.sources}:
            return b
    return project


def _filter(g: Gaia, row: Row) -> list[Part]:
    from gaia.services.mapping import copies
    from gaia.services.mapping.codegen import beside
    from gaia.services.mapping.filters import applied, home, leaves_rows, main_rows_out, only_blanks
    from gaia.services.mapping.sqlbuild import ExprError, read_from

    asset = str(row["asset_id"])
    if copies.is_copies(row):
        table = g.engine.table_name(read_from(g, _project_of(g, row), asset))
        why = f"Extra copies of rows in {AssetRef.parse(asset).table}. One of each stays"
        return [Part(why, copies.extra_sql(g, asset, table), asset)]
    project, name = _project_of(g, row), AssetRef.parse(asset).table
    if leaves_rows(row) and home(g, project, asset)[1].lower() != asset.lower():
        try:
            main, _, sql = main_rows_out(g, project, asset, str(row["filter_sql"]))
            cond = applied(g, project, asset, str(row["filter_sql"]))[0]
        except ExprError as e:
            raise CantShow(
                f"Gaia can't work out which rows this leaves out until a join reaches {name}. Settle that join first."
            ) from e
        return [
            Part(
                f"Rows of {AssetRef.parse(main).table} this filter leaves out",
                sql,
                main,
                beside=_shown_beside(beside(project, main, [cond])),
            )
        ]
    cond, table, alias = applied(g, project, asset, str(row["filter_sql"]))
    stay = only_blanks(g, project, row)
    return [
        Part(
            f"Rows of {name} " + ("this filter doesn't use" if stay else "this filter leaves out"),
            f"SELECT {alias}.* FROM {table} AS {alias} WHERE NOT COALESCE(({cond}), FALSE)",
            asset,
            blanks=AssetRef.parse(stay).table if stay else "",
        )
    ]


def _join(g: Gaia, row: Row) -> list[Part]:
    from gaia.services.mapping.sqlbuild import _fix as stored_fix
    from gaia.services.mapping.sqlbuild import checked, filters_first, one_row_per_key, read_from

    project = _project_of(g, row)
    aliases = {k.lower(): v for k, v in project.aliases().items()}
    left, right = str(row["left_asset"]), str(row["right_asset"])
    la, ra = aliases[left.lower()], aliases[right.lower()]
    lt, rt = AssetRef.parse(left).table, AssetRef.parse(right).table
    lname = g.engine.table_name(read_from(g, project, left))
    rname = g.engine.table_name(read_from(g, project, right))
    keep = checked(str(row["join_filter_sql"]), "join filter") if row.get("join_filter_sql") else ""
    out = []
    if str(row.get("join_type") or "").strip().lower() == "inner":
        on = checked(str(row["condition_sql"]), "join condition") + (f" AND ({keep})" if keep else "")
        out.append(
            Part(
                f"Rows of {lt} without a match in {rt}",
                f"SELECT {la}.* FROM {lname} AS {la} LEFT ANTI JOIN {rname} AS {ra} ON {on}",
                left,
            )
        )
    if keep:
        out.append(
            Part(
                f"Rows of {rt} this join doesn't look at",
                f"SELECT {ra}.* FROM {rname} AS {ra} WHERE NOT COALESCE(({keep}), FALSE)",
                right,
            )
        )
    if _fix(row) == "dedupe":
        keys = [str(rc) for _, rc in items.loads(row.get("keys_json"), []) or []]
        by = stored_fix(row).get("order_by")
        columns = g.collector.describe(AssetRef.parse(right)).columns
        if keep and filters_first(row):  # among the rows it does look at
            rname = f"(SELECT * FROM {rname} AS {ra} WHERE {keep})"
        rest = one_row_per_key(rname, keys, str(by) if by else None, columns, others=True)
        cols = ", ".join(_q(c.name) for c in columns)
        there = " AND ".join(f"{_q(k)} IS NOT NULL" for k in keys) or "TRUE"
        out.append(
            Part(
                f"Rows of {rt} not used, because another row has the same key",
                f"SELECT {cols} FROM {rest} WHERE {there}",
                right,
            )
        )
    return out


def counted_again(g: Gaia, row: Row) -> Row:
    """What a row filter with a changed condition leaves out, in place of the numbers of the condition before."""
    from gaia.services.mapping.affected import CHANGES
    from gaia.services.mapping.filters import GO, STAY, _for_no_match, _said_out, leaves_rows, measure
    from gaia.services.mapping.sqlbuild import ExprError

    project, asset = _project_of(g, row), str(row["asset_id"])
    try:
        q = measure(g, project, asset, str(row["filter_sql"]))[0]
        total, removed, said = _said_out(g, project, asset, q, leaves_rows(row))
        if leaves_rows(
            row
        ):  # what becomes of the rows without a match follows from the condition as it is now
            said += _for_no_match(g, project, asset, q, None)[1]
    except (ExprError, ValueError) as e:
        raise ValueError(f"That filter doesn't work: {str(e).rstrip('.')}.") from e
    except Exception as e:
        raise ValueError(f"That filter doesn't run: {scrub_error(str(e).splitlines()[0], 200)}") from e
    old = [str(x) for x in items.loads(row.get("evidence_json"), []) or []]
    stays = [
        x
        for x in old
        if x not in said and not x.startswith((*_COUNTED, CHANGES)) and not x.endswith((STAY, GO))
    ]
    return {
        "filter_sql": q,
        "rows_total": total,
        "rows_removed": removed,
        "evidence_json": items.dumps([*said, *stays]),
    }


# how a filter's evidence starts to say what the condition as it was leaves out
_COUNTED = ("leaves out ", "no join reaches ")


def of_plan(plan: Any) -> list[Part]:
    return [_stored(p, plan.project.project_id) for p in plan.left_out]


def _stored(p: Row, pid: str) -> Part:
    return Part(
        str(p["why"]), str(p["sql"]), p.get("asset"), pid, beside=_shown_beside(p.get("beside") or [])
    )


def _shown_beside(cols: list[Any]) -> tuple[tuple[str, str, str], ...]:
    return tuple((str(x), str(a), str(c)) for x, a, c in cols)


def _code(g: Gaia, row: Row) -> list[Part]:
    """The stored queries of the code's own check, or a new plan for code from before there were any. Every reason,
    also one that left nothing out when the code was written: today can be different."""
    pid = str(row["project_id"])
    stored = _report(row).get("left_out")
    if stored is not None:
        return [_stored(p, pid) for p in stored if p.get("sql")]
    from gaia.services.mapping.codegen import build_plan
    from gaia.services.mapping.project import load_project

    plan = build_plan(g, load_project(g, pid))
    if isinstance(plan, list):
        raise CantShow(f"Gaia can't work out the rows this code leaves out: {plan[0]}.")
    return of_plan(plan)


BY_CODE = ("rows not used, because", "which is required")  # a repeat of a key, a blank the table refuses


def by_code(g: Gaia, art: Row, *, keys_too: bool = False) -> list[Part]:
    """What a mapping's code leaves out besides its filters and joins: repeats of a key and blanks that are refused.
    ``keys_too``: also rows without a key, which in a pipeline are up to its checks, and in a SQL job are not."""
    words = (*BY_CODE, NO_KEY) if keys_too else BY_CODE
    return [p for p in _code(g, art) if any(w in p.why.lower() for w in words)]


NO_KEY = "which identifies a row of"


def _before_checks(g: Gaia, art: Row) -> str:
    """The query for the rows a pipeline's checks see: those the mapping's code makes from today's data, and the ones
    without a key, which that code leaves out itself while in a pipeline the check does."""
    from gaia.services.mapping.project import load_project

    report = _report(art)
    names = [str(c) for c in report.get("columns") or []]
    cols = ", ".join(_q(c) for c in names)
    if not cols or not report.get("select_sql"):
        raise CantShow("Generate the mapping code again first. Then Gaia can try this check on its rows.")
    rows = [f"SELECT {cols} FROM (\n{report['select_sql']}\n) a"]
    if parts := [p for p in _code(g, art) if NO_KEY in p.why]:
        made = {c.name for c in load_project(g, str(art["project_id"])).model.columns}
        known = ", ".join(_q(c) if c in made else f"NULL AS {_q(c)}" for c in names)
        rows += [f"SELECT {known} FROM (\n{p.sql}\n) k" for p in parts]
    return " UNION ALL ".join(rows)


COMPARE = (
    "Ask someone who sees the real values to compare production with dev in Databricks before the release."
)


def rows_gone(g: Gaia, running: Any, new: Any, prod: Any) -> list[Part | Seen]:
    """The rows that are in production's tables now and that the version ``new`` of a pipeline doesn't make from today's
    data: another filter, join or check leaves them out, or their source no longer has them. Only for a table each load
    makes again as a whole; the others keep the rows they have. ``prod``: ``running`` with production's names. A ``Seen``
    without rows stands for a table that Gaia can't compare."""
    from gaia.services.pipelines.hidden import CantCompare, Hidden

    after = {d.name: d for d in new.datasets}
    out: list[Part | Seen] = []
    masks = Hidden(g, prod.catalog)
    for d in running.datasets:
        n = after.get(d.name)
        if n is None or not n.target or n.kind not in ("materialized_view", "auto_cdc_snapshot"):
            continue
        table = AssetRef(catalog=prod.catalog, schema_=prod.schema_, table=d.name)
        if not g.engine.table_exists(table):
            continue
        made = str(n.properties.get("gaia.mapping_version") or "")
        art = next(
            (
                a
                for a in g.store.select("gaia_map_artifacts")
                if str(a["target_object"]).lower() == str(n.target).lower()
                and (str(a["version"]) == made if made else a["is_current"])
            ),
            None,
        )
        if art is None:
            continue
        there = {c.name.lower() for c in g.collector.describe(table).columns}
        same = [c for c in _keys(g, art) if c.lower() in there]
        if not same:
            continue
        # its checks stand on the table, or on the step before it when rows are kept by their key
        tests = [
            f"COALESCE(({sqlsafe.render(sqlsafe.parse_one(e.expr))}), FALSE)"
            for x in (n, after.get(f"stg_{d.name}"))
            if x is not None
            for e in x.expectations
            if e.action in TAKES_OUT
        ]
        on = " AND ".join(f"p.{_q(c)} <=> n.{_q(c)}" for c in same)
        now = " WHERE p.`__END_AT` IS NULL" if n.scd_type == 2 and "__end_at" in there else ""
        sql = (
            f"SELECT p.* FROM {g.engine.table_name(table)} AS p LEFT ANTI JOIN (\nSELECT * FROM (\n"
            f"{_before_checks(g, art)}\n) m{' WHERE ' + ' AND '.join(tests) if tests else ''}\n) n ON {on}{now}"
        )
        masks.coded(table, d)
        try:
            masks.stops(sql, same)
        except CantCompare as e:
            out.append(
                Seen(f"Gaia can't say which rows of {d.name} leave production: {e}. {COMPARE}", 0, None)
            )
            continue
        out.append(
            Part(
                f"Rows of {d.name} that are in production now and won't be after this release",
                sql,
                None,
                str(art["project_id"]),
            )
        )
    return out


def _keys(g: Gaia, art: Row) -> list[str]:
    from gaia.services.mapping.project import load_project

    return [c.name for c in load_project(g, str(art["project_id"])).model.business_keys]


def _check(g: Gaia, row: Row) -> list[Part]:
    """The rows of today's data that fail a pipeline check, read through the approved mapping."""
    from gaia.services.pipelines.draft import load_spec

    spec = load_spec(g, str(row["pipeline_id"]))
    name = str(row["dataset"])
    by_name = {d.name: d for d in spec.datasets}
    target = next(
        (by_name[n].target for n in (name, name.removeprefix("stg_")) if n in by_name and by_name[n].target),
        None,
    )
    art = next(
        (
            r
            for r in g.store.select("gaia_map_artifacts", {"is_current": True})
            if target and str(r["target_object"]).lower() == str(target).lower()
        ),
        None,
    )
    if art is None:
        raise CantShow(
            f"Gaia can't find the mapping that fills {name}, so it can't try this check on its rows."
        )
    test = sqlsafe.render(sqlsafe.parse_one(str(row["expectation_sql"])))
    said = str(row.get("description") or row.get("expectation_name") or "this check").rstrip(". ")
    return [
        Part(
            f"Rows that fail today: {said}",
            f"SELECT * FROM (\n{_before_checks(g, art)}\n) t WHERE NOT COALESCE(({test}), FALSE)",
            None,
            str(art["project_id"]),
            among=_before_checks(g, art),
        )
    ]


def _copies(g: Gaia, row: Row) -> list[Part]:
    from gaia.services.quality.correct import copies_dropped

    asset = str(row["asset_id"])
    return [Part("Copies that are dropped. One of each stays", copies_dropped(g, row), asset)]


def _rule(g: Gaia, row: Row) -> list[Part]:
    """A business rule that says which rows count: the ones that don't."""
    from gaia.services import rule_counts

    try:
        got = rule_counts.left_out(g, row)
    except rule_counts.CantCount as e:
        raise CantTell(f"This rule leaves rows out, and Gaia can't show which. {e}") from e
    if got is None:
        return []
    asset, sql = got
    return [Part(f"Rows of {AssetRef.parse(asset).table} this rule leaves out", sql, asset)]


def _unmatched(g: Gaia, row: Row) -> list[Part]:
    from gaia.services.matching.check import matcher
    from gaia.services.matching.sets import plan_of

    m = matcher(g, str(row["set_id"]), plan_of(row))
    out = []
    for s in m.plan.sources:
        blank = " OR ".join(f"{k} IS NULL" for k in m.key_sql(s))
        out.append(
            Part(
                f"Rows of {AssetRef.parse(s.asset).table} without a value in {', '.join(s.key)}",
                f"SELECT t.* FROM {m.rows_from(s)} WHERE {blank}",
                s.asset,
            )
        )
    return out


_PARTS = {
    "map_filter": _filter,
    "map_join": _join,
    "map_artifact": _code,
    "pipeline_expectation": _check,
    "dq_correction": _copies,
    "match_set": _unmatched,
    "business_rule": _rule,
}

__all__ = [
    "LOOK_FIRST",
    "CantShow",
    "CantTell",
    "LookFirst",
    "Part",
    "Seen",
    "is_agreed",
    "look",
    "parts",
    "signature",
    "takes_out",
]
