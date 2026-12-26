"""Row filters (spec 10.8 #4): which source rows are in scope. Profiling finds candidates, the model words
them, the engine measures each one, people approve."""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Mapping
from typing import Any

from sqlglot import exp

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import RowFilterDraftResponse, RowFiltersResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.nested import parts_of, written
from gaia.domain.review import route_proposal
from gaia.domain.scrub import readable_question, scrub_error
from gaia.llm.gateway import AIFailed, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import business_rules, items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping import affected, copies
from gaia.services.mapping.joins import colref, current_joins
from gaia.services.mapping.listrows import list_rows, source_columns
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import ExprError, count_alias, join_path, main_table, qualify_expr
from gaia.services.masking import HIDDEN_VALUES, Sensitivity, prompt_top_values, prompt_value
from gaia.services.profiling import _q, profile_from_rows

log = logging.getLogger(__name__)
PURPOSE = "row_filters"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
STATUS_NAME = re.compile(r"(^|_)(STATUS|STAT|STS|STATE_CD|ACTIVE)(_|$)", re.I)
FLAG_NAME = re.compile(r"(TEST|DEL(ETED)?|PURGED?|VOID(ED)?|DUMMY)", re.I)
# the same words as a condition Spark runs, without a backslash that has to survive two kinds of quoting
TEST_ROWS = "UPPER({col}) RLIKE '(^|[^A-Z0-9_])(TEST|DUMMY)([^A-Z0-9_]|$)'"
TEST_WORDS = "Leave out rows with the word TEST or DUMMY"
MAX_SHARE = 0.5  # a filter that drops more than half the rows is a scope question, not a cleanup


# On a filter that takes the rows of the new table themselves, whichever source it reads. Without it, a filter on a
# joined table only narrows that table before it is joined (D-198): the main rows stay, with blanks. It stands in the
# evidence, so what a filter approved before this does never changes by itself.
LEAVES_ROWS = "leaves the rows out of the new table, whichever table the condition reads"


def leaves_rows(row: Mapping[str, Any]) -> bool:
    return LEAVES_ROWS in (items.loads(row.get("evidence_json"), []) or [])


# What a filter that reads a joined table does with the main rows that have no row there. Its card says it, and a
# person can change it: "leave out test customers" says nothing about an order without a customer.
STAY, GO = "so they stay in the new table", "and this filter leaves them out too"
_ONLY = re.compile(
    r"\b(?:only|just|solely|nothing but|(?:all|everything|everyone|anything) (?:but|except))\b", re.I
)


def no_match(row: Mapping[str, Any]) -> tuple[str, bool] | None:
    """(how many main rows have no match, in words; whether they stay), as the filter was counted last."""
    for x in items.loads(row.get("evidence_json"), []) or []:
        if str(x).endswith((STAY, GO)):
            return str(x), str(x).endswith(STAY)
    return None


def takes_out(words: str) -> bool | None:
    """Whether the words name rows to leave out (True) or the only rows to use (False). None: they don't say."""
    from gaia.services.mapping.conditions import TAKES_OUT

    out, only = TAKES_OUT.search(words), _ONLY.search(words)
    if out and only:  # "leave out customers that only browse", "only customers that are not closed"
        return out.start() < only.start() and " " not in only[0]  # "leave out all but the active ones"
    return True if out else False if only else None


def _names_what_goes(filter_sql: str) -> bool | None:
    """True for a condition that only says which values to leave out (``KIND <> 'TEST'``), when no words came with it.
    None: it stays as it was typed."""
    tree = sqlsafe.parse_one(filter_sql)
    parts = [x.unnest() for x in (tree.flatten() if isinstance(tree, exp.And) else [tree.unnest()])]
    out = all(
        isinstance(x, exp.NEQ | exp.Not) or (isinstance(x, exp.Like) and x.args.get("negate")) for x in parts
    )
    return True if out else None


def asks_for_none(filter_sql: str) -> bool:
    """A condition that a row with nothing there meets: ``RETURN_AMT IS NULL OR RETURN_AMT = 0``. "Only receipts
    without a return" is asked for in this way, and a receipt that isn't in the returns at all is one of them."""

    def nothing(x: exp.Expr) -> tuple[bool, bool]:
        """(whether it says only that nothing is there; whether a blank meets it)."""
        if isinstance(x, exp.Is):
            return isinstance(x.expression, exp.Null) and not x.args.get("negate"), True
        if not isinstance(x, exp.EQ | exp.LTE) or x.expression.sql() not in ("0", "0.0"):
            return False, False
        f = x.this
        filled = isinstance(f, exp.Anonymous) and f.name.lower() in ("coalesce", "ifnull", "nvl")
        return True, filled and f.expressions[-1].sql() in ("0", "0.0")

    tree = sqlsafe.parse_one(filter_sql).unnest()
    parts = [nothing(x.unnest()) for x in (tree.flatten() if isinstance(tree, exp.Or) else [tree])]
    return all(says for says, _ in parts) and any(blank for _, blank in parts)


def _stay(filter_sql: str, *words: str) -> bool | None:
    """Whether the main rows without a match stay, as the words ask. None: as the condition itself has it."""
    if asks_for_none(filter_sql):
        return True
    said = next((x for x in map(takes_out, words) if x is not None), None)
    return _names_what_goes(filter_sql) if said is None else said


def _joined_key(g: Gaia, project: Project, asset_id: str) -> str | None:
    """The joined table's own key column, which is blank exactly for the main rows without a match. None for the main
    table, and where an inner join leaves those rows out before any filter."""
    sub, main = home(g, project, asset_id)
    if asset_id.lower() == main.lower():
        return None
    try:
        path = join_path(_live_joins(g, sub), main, {asset_id})
    except (ExprError, StopIteration):
        return None
    if any(str(j["join_type"]).lower() == "inner" for j in path):
        return None
    last = next(j for j in path if str(j["right_asset"]).lower() == asset_id.lower())
    keys = items.loads(last.get("keys_json"), []) or []
    return colref(sub.aliases()[asset_id], str(keys[0][1])) if keys else None


def bare(filter_sql: str, key: str | None) -> str:
    """The condition without the part that ``_for_no_match`` adds: two filters are one when these are."""
    for start in (f"{key} IS NULL OR (", f"{key} IS NOT NULL AND ("):
        if key and filter_sql.startswith(start) and filter_sql.endswith(")"):
            inner = filter_sql[len(start) : -1]
            with contextlib.suppress(
                sqlsafe.UnsafeSQL
            ):  # "k IS NOT NULL AND (a) AND (b)": two brackets, not one
                sqlsafe.parse_one(inner)
                return inner
    return filter_sql


def _for_no_match(
    g: Gaia, project: Project, asset_id: str, q: str, stay: bool | None
) -> tuple[str, list[str]]:
    """(the condition, with what becomes of the main rows that have no row in the joined table; what to say about
    those rows). ``stay`` None: as the condition itself has it."""
    key = _joined_key(g, project, asset_id)
    if key is None:
        return q, []

    def keeps(sql: str) -> bool:
        cond, t, alias = applied(g, project, asset_id, sql)
        got = g.engine.sql(
            f"SELECT COALESCE(({cond}), FALSE) AS k FROM (SELECT 1 AS one) x LEFT JOIN {t} AS {alias} ON FALSE"
        )
        return str(got[0]["k"]).lower() == "true"

    if stay is not None:
        q = bare(q, key)
        if keeps(q) != stay:
            q = f"{key} IS NULL OR ({q})" if stay else f"{key} IS NOT NULL AND ({q})"
    main, _, sql = main_rows_out(g, project, asset_id, f"{key} IS NOT NULL")
    n = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM (\n{sql}\n) x")[0]["n"] or 0)
    if not n:
        return q, []
    name, table = AssetRef.parse(main).table, AssetRef.parse(asset_id).table
    have = f"{n:,} {name} row{' has' if n == 1 else 's have'} no match in {table}"
    end = STAY if keeps(q) else GO
    return q, [f"{have}, {end}"]


def home(g: Gaia, project: Project, asset_id: str) -> tuple[Project, str]:
    """The project or the branch of it that reads this source, and the table that one takes its rows from."""
    from gaia.services.mapping.grain import branch_id
    from gaia.services.mapping.union import union_branches

    sub = project
    if not project.branch:
        for b in union_branches(g, project) or []:
            if asset_id.lower() in {a.lower() for a in b.sources}:
                sub = b
                break
    row = items.get_current(g.store, "map_branch", branch_id(sub))
    plan = None if row else affected.plan_now(g, sub)
    main = str(row["driving_asset"]) if row else plan.driving if plan else sub.sources[0]
    return sub, next((a for a in sub.sources if a.lower() == main.lower()), sub.sources[0])


def _live_joins(g: Gaia, project: Project) -> list[dict[str, Any]]:
    return [
        j for j in current_joins(g, project) if j["status"] != Status.REJECTED.value and not j.get("fan_out")
    ]


def only_blanks(g: Gaia, project: Project, row: Mapping[str, Any]) -> str | None:
    """The main table, when this filter leaves none of its rows out and only blanks what is joined to them."""
    if copies.is_copies(dict(row)) or leaves_rows(row):
        return None
    asset = str(row["asset_id"])
    sub, main = home(g, project, asset)
    if asset.lower() == main.lower():
        return None
    try:
        path = join_path(_live_joins(g, sub), main, {asset})
    except (ExprError, StopIteration):
        return main
    return None if any(str(j["join_type"]).lower() == "inner" for j in path) else main


def main_rows_out(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, int, str]:
    """(the main table, how many rows it has, the query for those a filter on a joined table leaves out). Raises
    ``ExprError`` while no join reaches that table."""
    from gaia.services.mapping.codegen import _kept_out

    sub, main = home(g, project, asset_id)
    try:
        path = join_path(_live_joins(g, sub), main, {asset_id})
    except StopIteration as e:
        raise ExprError(f"no join reaches {AssetRef.parse(asset_id).table}") from e
    on_path = {str(j["right_asset"]).lower() for j in path}
    narrowed: dict[str, list[str]] = {}
    for f in current(g, sub, approved_only=True):
        other = str(f["asset_id"])
        if other.lower() in on_path and not leaves_rows(f):
            narrowed.setdefault(other.lower(), []).append(
                f"({applied(g, sub, other, str(f['filter_sql']))[0]})"
            )
    q = applied(g, sub, asset_id, filter_sql)[0]
    left = [{**j, "join_type": "left"} for j in path]
    out = _kept_out(g, sub, main, left, narrowed, [f"({q})"], ["this filter"])
    n = g.engine.sql(f"SELECT COUNT(*) AS n FROM {main_table(g, sub, main)} AS {sub.aliases()[main]}")[0]["n"]
    return main, int(n or 0), str(out[0]["sql"])


def rows_counted(g: Gaia, project: Project, asset_id: str) -> bool:
    """Whether a column counts this table's rows for each main row: a filter on it then says which ones count."""
    word = count_alias(project.aliases()[asset_id]).lower() + "."
    return any(
        word in str(m.get("transform_expr") or "").replace("`", "").lower()
        for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True})
        if m["status"] in (*APPROVED, *items.WAITING)
    )


def _said_out(g: Gaia, project: Project, asset_id: str, q: str, rows: bool) -> tuple[int, int, list[str]]:
    """(rows, rows left out, what to say about it): of the main table when the filter takes its rows (``rows``)."""
    _, total, removed = measure(g, project, asset_id, q)
    table = AssetRef.parse(asset_id).table
    if rows and home(g, project, asset_id)[1].lower() != asset_id.lower():
        try:
            main, total, sql = main_rows_out(g, project, asset_id, q)
        except ExprError:
            return (
                0,
                0,
                [f"no join reaches {table} yet, so Gaia can't count the rows it leaves out", LEAVES_ROWS],
            )
        table = AssetRef.parse(main).table
        removed = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM (\n{sql}\n) x")[0]["n"] or 0)
    share = f" ({removed / total:.1%})" if total else ""
    said = [f"leaves out {removed:,} of {total:,} {table} rows{share}"]
    return total, removed, said + ([LEAVES_ROWS] if rows else [])


def take_rows(g: Gaia, project: Project, row: dict[str, Any]) -> bool:
    """A filter that answers which rows count, and so far only blanks joined values: a waiting one now leaves the rows
    out. One that is approved stays as it is, and a new one goes to review beside it."""
    asset, sql = str(row["asset_id"]), str(row["filter_sql"])
    words = str(row.get("description") or "")
    if only_blanks(g, project, row) is None or rows_counted(g, project, asset):
        return False
    if row["status"] in APPROVED:
        every = g.store.select("gaia_map_filters", {"project_id": project.project_id, "is_current": True})
        key = _joined_key(g, project, asset)
        if any(
            leaves_rows(r)
            and bare(str(r["filter_sql"]), key).lower() == bare(sql, key).lower()
            and r["status"] != Status.SUPERSEDED.value
            for r in every
        ):
            return False
        why = (
            f"The filter you approved only blanks what comes from {AssetRef.parse(asset).table}. "
            "This one leaves the rows out, as the purpose asks."
        )
        by = "rule:purpose-conditions"
        add_filter(g, project, asset, sql, words, by, ai=(by, why, MAX_CONFIDENCE), rows=True)
        return True
    if row["status"] not in items.WAITING:
        return False
    stay = True if asks_for_none(sql) else takes_out(words)
    _count_again(g, project, row, stay, "rule:purpose-conditions", ActorType.SERVICE)
    return True


def _count_again(
    g: Gaia, project: Project, row: dict[str, Any], stay: bool | None, actor: str, actor_type: ActorType
) -> dict[str, Any]:
    """A new version of a waiting filter that leaves rows of the new table out, counted on today's data."""
    asset = str(row["asset_id"])
    sql, unmatched = _for_no_match(g, project, asset, str(row["filter_sql"]), stay)
    total, removed, said = _said_out(g, project, asset, sql, True)
    said += unmatched
    if changes := affected.by_filter(g, project, asset, sql, rows=True):
        said.append(changes)
    new = {
        **row,
        "filter_sql": sql,
        "rows_total": total,
        "rows_removed": removed,
        "evidence_json": items.dumps(said),
        "proposed_at": items.now(),
    }
    return items.add_version(
        g.store, "map_filter", row, new, actor=actor, actor_type=actor_type, action="propose:filter"
    )


def set_no_match(g: Gaia, project: Project, row: dict[str, Any], stay: bool, actor: str) -> dict[str, Any]:
    """A person says what becomes of the main rows that have no match in the table this waiting filter reads."""
    if row["status"] not in items.WAITING or not leaves_rows(row):
        raise ValueError(
            "Only a filter that is waiting for review can be changed here. Add a new one instead."
        )
    return _count_again(g, project, row, stay, f"user:{actor}", ActorType.USER)


def tell_no_match(g: Gaia, project: Project) -> None:
    """Waiting filters from before Gaia counted the rows without a match, or from before a join reached their table."""
    for row in current(g, project):
        asset = str(row["asset_id"])
        if row["status"] not in items.WAITING or not leaves_rows(row) or no_match(row):
            continue
        try:
            stay = _stay(str(row["filter_sql"]), str(row.get("description") or ""))
            sql, said = _for_no_match(g, project, asset, str(row["filter_sql"]), stay)
            uncounted = not int(row.get("rows_total") or 0) and _joined_key(g, project, asset) is not None
            if said or uncounted or sql != row["filter_sql"]:
                with items.decision_stands(f"row filter {row['filter_id']}"):
                    _count_again(g, project, row, stay, "rule:row-filters", ActorType.SERVICE)
        except Exception as e:  # one that doesn't run any more says so on its own card
            log.info("rows without a match for %s: %s", row["filter_id"], scrub_error(e, 200))


def filter_id(project: Project, asset_id: str, n: int) -> str:
    return f"{project.project_id}:{asset_id.lower()}:filter{n}"


def _next_id(g: Gaia, project: Project, asset_id: str) -> str:
    """An id that no filter of this table had yet. Numbered from 1 in each run, a new draft took the place of a filter
    that a person had written and was still waiting."""
    start = filter_id(project, asset_id, 0)[:-1]
    rows = g.store.select("gaia_map_filters", {"project_id": project.project_id})
    ids = [str(r["filter_id"]) for r in rows]
    taken = [int(x[len(start) :]) for x in ids if x.startswith(start) and x[len(start) :].isdigit()]
    return filter_id(project, asset_id, 1 + max(taken, default=0))


def observations(g: Gaia, project: Project, purpose: str = "") -> list[dict[str, Any]]:
    """Flag columns and test-looking values in each source, with how often each value appears."""
    schemas = SchemaCache(g)
    sens = Sensitivity(g)
    out: list[dict[str, Any]] = []
    for aid in project.sources:
        t = g.engine.table_name(AssetRef.parse(aid))
        cols = schemas.columns(aid) or {}
        names = {k: str(v.get("business_name") or "") for k, v in source_meanings(g, aid).items()}
        total = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] or 0)
        for col, typ in cols.items():
            if not str(typ).lower().startswith(("string", "varchar", "char", "boolean")):
                continue
            status = STATUS_NAME.search(col) and ASKS_NO_DELETED.search(purpose)
            if FLAG_NAME.search(col) or status:
                v = sens.verdict(aid, col)
                if v.sensitive or v.secret:  # HIV_STATUS says something about a person, and not about the row
                    continue
                vals = g.engine.sql(
                    f"SELECT CAST({_q(col)} AS STRING) AS v, COUNT(*) AS n FROM {t} GROUP BY {_q(col)} "
                    "ORDER BY n DESC LIMIT 6"
                )
                if len(vals) <= 5:
                    out.append(
                        {
                            "asset_id": aid,
                            "column": col,
                            "business_name": names.get(col.lower()),
                            "kind": "status" if status else "flag",
                            "rows_total": total,
                            "values": [{"value": x["v"], "rows": int(x["n"])} for x in vals],
                        }
                    )
                continue
            hit = g.engine.sql(
                f"SELECT COUNT(*) AS n, MIN({_q(col)}) AS example FROM {t} "
                f"WHERE {TEST_ROWS.format(col=_q(col))}"
            )[0]
            n = int(hit["n"] or 0)
            if 0 < n <= total * 0.2:
                out.append(
                    {
                        "asset_id": aid,
                        "column": col,
                        "business_name": names.get(col.lower()),
                        "kind": "test_values",
                        "rows_total": total,
                        "rows_matching": n,
                        "test_rows": TEST_ROWS.format(col=_q(col)),
                        "example": prompt_value(  # stored as evidence and sent to the model (D-119)
                            None
                            if hit["example"] is None or sens.verdict(aid, col).secret
                            else str(hit["example"]),
                            sensitive_column=sens.verdict(aid, col).sensitive,
                            privacy=g.cfg.privacy,
                        ),
                    }
                )
    return out


def applied(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, str, str]:
    """(the condition as it runs, the table it runs on, the table's alias)."""
    alias = project.aliases()[asset_id]
    cols = source_columns(g, project)[alias]
    rows = list_rows(g, project)
    # the rows the target starts from: one for each item, when it has a row for each
    t = (
        main_table(g, project, asset_id)
        if rows is not None and rows.asset_id == asset_id
        else g.engine.table_name(AssetRef.parse(asset_id))
    )
    expanded = business_rules.expand_refs(
        g.store,
        filter_sql,
        lambda ref: written(tuple(parts_of(ref)[3:])),
        {},
    )
    q, _ = qualify_expr(expanded, {alias: cols})
    return q, t, alias


def measure(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, int, int]:
    """(filter qualified with the source alias, rows in the table, rows the filter removes)."""
    q, t, alias = applied(g, project, asset_id, filter_sql)
    cols = source_columns(g, project)[alias]
    row = g.engine.sql(
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN ({q}) THEN 1 ELSE 0 END) AS kept FROM {t} AS {alias}"
    )[0]
    total = int(row["n"] or 0)
    # RULE('id') stays a reference in the stored filter
    qualified, _ = qualify_expr(filter_sql, {alias: cols}, refs=sqlsafe.RULE_REFS)
    return qualified, total, total - int(row["kept"] or 0)


ASKS_NO_DELETED = re.compile(
    r"\b(?:no|not|without|leave out|leaving out|exclud\w+|except|never|skip\w*)\b[^.;]*\b(?:deleted|removed|purged)\b|"
    r"\b(?:active|current|live) \w+ only\b|\bonly (?:active|current|live)\b",
    re.I,
)  # the purpose says that deleted rows don't belong in the table
DELETED = re.compile(r"(^|[^A-Z])(IS_?)?(DEL(ETED?)?|PURGED?|REMOVED|VOID(ED)?)([^A-Z]|$)", re.I)


def beyond(g: Gaia, project: Project, asset_id: str, one: str, others: list[str]) -> int:
    """How many rows ``one`` leaves out that none of ``others`` does (conditions over the source's alias)."""
    key = _joined_key(g, project, asset_id)
    q, t, alias = applied(g, project, asset_id, bare(one, key))
    kept = [f"COALESCE(({applied(g, project, asset_id, bare(o, key))[0]}), FALSE)" for o in others]
    where = " AND ".join([f"NOT COALESCE(({q}), FALSE)", *kept])
    return int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {t} AS {alias} WHERE {where}")[0]["n"] or 0)


def drop_twins(g: Gaia, project: Project) -> int:
    """Take back a waiting draft that leaves out only rows another filter leaves out already: a person was asked about
    the same 25 rows twice. An approved filter stands before a waiting one, then the one that leaves out most."""
    rows = [
        r
        for r in current(g, project)
        if r.get("branch_id") == (project.item_prefix if project.branch else None)
    ]
    n = 0
    for asset in {str(r["asset_id"]) for r in rows}:
        stands: list[tuple[str, bool]] = []
        mine = [r for r in rows if r["asset_id"] == asset]
        for r in sorted(
            mine,
            key=lambda r: (
                r["status"] not in APPROVED,
                not str(r.get("proposed_by") or "").startswith("user:"),
                -int(r.get("rows_removed") or 0),
                -float(r.get("confidence") or 0),
            ),
        ):
            sql, takes = str(r["filter_sql"]), leaves_rows(r)
            # one that only blanks joined values doesn't do what one that leaves the rows out does
            others = [x for x, t in stands if t or not takes]
            drafted = r["status"] in items.WAITING and str(r.get("proposed_by") or "").startswith("ai:")
            try:
                # one that leaves out nothing yet was asked for in the purpose, for the rows still to come
                twin = (
                    bool(others)
                    and drafted
                    and int(r.get("rows_removed") or 0) > 0
                    and beyond(g, project, asset, sql, others) == 0
                )
            except Exception:  # one that doesn't run any more says so on its own card
                continue
            if not twin:
                stands.append((sql, takes))
                continue
            items.set_status(
                g.store,
                "map_filter",
                r,
                Status.SUPERSEDED,
                actor="rule:row-filters",
                actor_type=ActorType.SERVICE,
                extra={"review_note": "Another filter leaves out the same rows already."},
                check=False,
            )
            n += 1
    return n


def _only_test_rows(
    g: Gaia, project: Project, obs: list[dict[str, Any]], asset_id: str, filter_sql: str
) -> str:
    """The filter, or Gaia's own condition for the same column when the filter also leaves out rows without a test
    word. The model may only see the shape of a name, and a pattern made from it takes real names too (D-244)."""
    alias = project.aliases()[asset_id]
    cols = {alias: source_columns(g, project)[alias]}
    said = {c.name.lower() for c in sqlsafe.parse_one(filter_sql).find_all(exp.Column)}
    found = [
        o
        for o in obs
        if o["asset_id"] == asset_id and o["kind"] == "test_values" and str(o["column"]).lower() in said
    ]
    if not found or len(said) != 1:
        return filter_sql
    mine = f"NOT COALESCE({found[0]['test_rows']}, FALSE)"
    q, _ = qualify_expr(f"COALESCE({filter_sql}, FALSE) OR NOT ({mine})", cols)
    t = g.engine.table_name(AssetRef.parse(asset_id))
    row = g.engine.sql(f"SELECT SUM(CASE WHEN ({q}) THEN 0 ELSE 1 END) AS real FROM {t} AS {alias}")[0]
    return mine if int(row["real"] or 0) else filter_sql


def current(g: Gaia, project: Project, *, approved_only: bool = False) -> list[dict[str, Any]]:
    """The filters that have a condition. Leaving exact copies out has none (``copies``)."""
    rows = g.store.select(
        "gaia_map_filters", {"project_id": project.project_id, "is_current": True}, order_by="filter_id"
    )
    keep = APPROVED if approved_only else APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
    return [r for r in rows if r["status"] in keep and not copies.is_copies(r)]


@ai_lineage.scoped
def propose_filters(
    g: Gaia, gateway: Gateway, project: Project, owner: str, stats: Any, driving: str | None = None
) -> list[dict[str, Any]]:
    obs = observations(g, project, project.model.purpose or "")
    if not obs:
        return _deleted_too(g, gateway, project, driving or project.sources[0], [], stats)
    ctx = {
        "target": {
            "name": project.entity,
            "description": project.model.description,
            "grain": project.model.grain,
            "purpose": project.model.purpose,
        },
        "sources": project.sources,
        "observations": obs,
        "hidden_values": HIDDEN_VALUES,
    }
    resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), RowFiltersResponse)
    stats.llm_calls += 1
    ai_lineage.adopt(getattr(gateway, "last_call", None))
    rv = g.cfg.review
    existing = {
        str(r["filter_sql"]).lower(): r
        for r in g.store.select("gaia_map_filters", {"project_id": project.project_id, "is_current": True})
    }
    out = []
    known = {a.lower(): a for a in project.sources}
    for f in resp.filters:
        aid = known.get(f.asset_id.lower())
        if aid is None:
            continue
        try:
            safe = _only_test_rows(g, project, obs, aid, f.filter_sql)
            q, total, removed = measure(g, project, aid, safe)
        except Exception as e:  # a proposal that doesn't run is dropped
            stats.errors.append(
                f"{project.name}: filter {f.filter_sql!r} dropped: {str(e).splitlines()[0][:120]}"
            )
            continue
        if removed == 0:
            continue
        prior = existing.get(q.lower())
        if prior is not None and prior["status"] != Status.REJECTED.value:
            out.append(prior)
            continue
        conf = f.confidence if removed <= total * MAX_SHARE else min(f.confidence, 0.4)
        routing = route_proposal(
            conf,
            [],
            None,
            high_confidence=rv.high_confidence,
            owner_threshold=rv.owner_threshold,
            close_alternative_gap=rv.close_alternative_gap,
            bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
        )
        table = AssetRef.parse(aid).table
        row = {
            # one that was turned down and is drafted again is the same filter
            "filter_id": str(prior["filter_id"]) if prior else _next_id(g, project, aid),
            "project_id": project.project_id,
            "target_entity": project.entity,
            "branch_id": project.item_prefix if project.branch else None,
            "asset_id": aid,
            "filter_sql": q,
            "rule_id": None,
            "description": f.description if safe == f.filter_sql else TEST_WORDS,
            "rows_total": total,
            "rows_removed": removed,
            "status": routing.status.value,
            "confidence": conf,
            "evidence_json": items.dumps(
                [
                    f"leaves out {removed:,} of {total:,} {table} rows ({removed / total:.1%})"
                    if total
                    else "",
                    f"kind: {f.kind.replace('_', ' ')}",
                    *([said] if (said := affected.by_filter(g, project, aid, q)) else []),
                ]
            ),
            "rationale": f.rationale
            if safe == f.filter_sql
            else "Gaia's draft would also have left out rows that don't say test, so it looks for the word itself.",
            "proposed_by": f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
            "proposed_at": items.now(),
            "assigned_role": routing.assigned_role.value,
            "assigned_to": owner if routing.assigned_role == Role.OWNER else None,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        }
        cur = items.get_current(g.store, "map_filter", str(row["filter_id"]))
        if cur is not None and cur["status"] in APPROVED:
            out.append(cur)
            continue
        with items.decision_stands(f"row filter {row['filter_id']}"):
            items.add_version(
                g.store,
                "map_filter",
                cur,
                row,
                actor=str(row["proposed_by"]),
                actor_type=ActorType.AI,
                action="propose:filter",
            )
        out.append(row)
        existing[q.lower()] = row
    out += _deleted_too(g, gateway, project, driving or project.sources[0], out, stats)
    if drop_twins(g, project):
        live = {str(r["filter_id"]) for r in current(g, project)}
        out = [r for r in out if str(r["filter_id"]) in live]
    return out


def _deleted_too(
    g: Gaia, gateway: Gateway, project: Project, driving: str, found: list[dict[str, Any]], stats: Any
) -> list[dict[str, Any]]:
    """The purpose says no deleted rows, and no draft leaves them out: Gaia writes that filter from the words, for the
    main table. Its codes may hold it ("X: purged") where no column is named after it."""
    said = ASKS_NO_DELETED.search(" ".join([project.model.purpose or "", project.model.description or ""]))
    every = [*found, *current(g, project)]
    if said is None or any(
        DELETED.search(str(f.get("filter_sql") or ""))
        or re.search(r"delet|purg|remov", str(f.get("description")), re.I)
        for f in every
    ):
        return []
    try:
        row = filter_from_words(
            g, gateway, project, driving, "Leave out deleted rows", f"ai:{g.llm_backend.name}"
        )
    except (ValueError, KeyError, AIFailed) as e:  # nothing in the data says which rows are deleted
        log.info("no filter for deleted rows: %s", scrub_error(e, 200))
        return []
    finally:
        stats.llm_calls += 1
    return [row]


def add_filter(
    g: Gaia,
    project: Project,
    asset_id: str,
    filter_sql: str,
    description: str,
    actor: str,
    *,
    ai: tuple[str, str, float] | None = None,
    rows: bool = False,
    words: str = "",
) -> dict[str, Any]:
    """A filter typed by a person, or written by the model from their words (``ai``: who, rationale, confidence):
    measured, then proposed for review. ``rows``: it leaves rows out of the new table also when it reads a joined
    table, unless a column counts that table's rows. ``words``: what was asked for, when ``description`` doesn't say it;
    they decide what becomes of the main rows without a match."""
    known = {a.lower(): a for a in project.sources}
    aid = known.get(asset_id.lower())
    if aid is None:
        raise ValueError(f"{asset_id} is not a source of this project.")
    try:
        q = measure(g, project, aid, filter_sql)[0]
        rows = rows and not rows_counted(g, project, aid)
        q, unmatched = (
            _for_no_match(g, project, aid, q, _stay(q, words, description or "")) if rows else (q, [])
        )
        total, removed, said = _said_out(g, project, aid, q, rows)
        said += unmatched
    except (ExprError, business_rules.RuleNotUsable) as e:
        raise ValueError(f"That filter doesn't work: {e}.") from e
    except Exception as e:
        raise ValueError(f"That filter doesn't run: {str(e).splitlines()[0][:200]}") from e
    row = {
        "filter_id": _next_id(g, project, aid),
        "project_id": project.project_id,
        "target_entity": project.entity,
        "branch_id": project.item_prefix if project.branch else None,
        "asset_id": aid,
        "filter_sql": q,
        "rule_id": next(iter(business_rules.refs(filter_sql)), None),
        "description": description or None,
        "rows_total": total,
        "rows_removed": removed,
        "status": Status.PROPOSED.value,
        "confidence": ai[2] if ai else 1.0,
        "evidence_json": items.dumps(
            [*said, *([x] if (x := affected.by_filter(g, project, aid, q, rows=rows)) else [])]
        ),
        "rationale": ai[1] if ai else "Added by a person.",
        "proposed_by": ai[0] if ai else f"user:{actor}",
        "proposed_at": items.now(),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    items.add_version(
        g.store,
        "map_filter",
        None,
        row,
        actor=actor,
        actor_type=ActorType.AI if actor.startswith("ai:") else ActorType.USER,
        action="add:filter",
    )
    return row


DRAFT = "row_filter_draft"
MAX_TRIES = 3
MAX_CONFIDENCE = 0.85  # the person checks what the model wrote: never in "approve all confident"


def _draft_context(g: Gaia, project: Project, asset_id: str, words: str) -> dict[str, Any]:
    sens = Sensitivity(g)
    privacy = g.cfg.privacy
    meanings = source_meanings(g, asset_id)
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    cols = []
    for c, typ in (SchemaCache(g).columns(asset_id) or {}).items():
        m = meanings.get(c.lower()) or {}
        p = prof.column(c) if prof else None
        cols.append(
            {
                "name": c,
                "data_type": str(typ),
                "business_name": m.get("business_name"),
                "description": m.get("description"),
                "empty_share": round(p.null_pct, 3) if p else None,
                "top_values": prompt_top_values(
                    [v.model_dump() for v in p.top_values[:10]],
                    sensitive_column=sens.verdict(asset_id, c, stored=p.sensitive).sensitive,
                    privacy=privacy,
                )
                if p and privacy.send_samples
                else [],
            }
        )
    return {
        "request": words[:500],
        "target": {"name": project.entity, "description": project.model.description},
        "asset_id": asset_id,
        "hidden_values": HIDDEN_VALUES,
        "columns": cols,
        "business_rules": [
            {"rule_id": r["rule_id"], "name": r["name"], "statement": r["statement"]}
            for r in g.store.select("gaia_business_rules", {"is_current": True})
            if r["status"] in APPROVED
        ][:30],
    }


@ai_lineage.scoped
def filter_from_words(
    g: Gaia,
    gateway: Gateway,
    project: Project,
    asset_id: str,
    words: str,
    actor: str,
    *,
    rows: bool = False,
) -> dict[str, Any]:
    """A person says which rows to leave out; the model writes the condition and the engine measures it. A
    condition that fails, or leaves out no rows or every row, goes back to the model (D-161)."""
    known = {a.lower(): a for a in project.sources}
    aid = known.get(asset_id.lower())
    if aid is None:
        raise ValueError(f"{asset_id} is not a source of this project.")
    ctx = _draft_context(g, project, aid, words)
    tried: list[dict[str, str]] = []
    for _ in range(MAX_TRIES):
        resp = gateway.complete_json(
            DRAFT, render(DRAFT, {**ctx, "already_tried": tried}), RowFilterDraftResponse
        )
        sql = (resp.filter_sql or "").strip()
        if not sql:
            asks = readable_question(resp.question or "", words, *(str(c["name"]) for c in ctx["columns"]))
            raise ValueError(
                f"Gaia couldn't turn that into a filter. {asks or 'Say which rows to leave out.'}"
            )
        try:
            _, total, removed = measure(g, project, aid, sql)
        except Exception as e:
            tried.append({"filter_sql": sql, "result": scrub_error(str(e).splitlines()[0], 200)})
            continue
        if removed == 0 or removed == total:
            tried.append({"filter_sql": sql, "result": f"leaves out {removed:,} of {total:,} rows"})
            continue
        ai_lineage.adopt(getattr(gateway, "last_call", None))
        conf = min(resp.confidence, MAX_CONFIDENCE)
        by = f"ai:{g.llm_backend.name}:{versioned(DRAFT)}"
        ai = (by, resp.rationale or words, conf)
        return add_filter(
            g, project, aid, sql, resp.description or words, actor, ai=ai, rows=rows, words=words
        )
    last = tried[-1]
    raise ValueError(
        f"Gaia tried {len(tried)} conditions and none worked. The last one, {last['filter_sql']}: {last['result']}."
    )
