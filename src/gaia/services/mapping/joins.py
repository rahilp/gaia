"""Join planning (spec 10.3 step 3): how the project's sources join, with measured match rates."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.keys import GROUPING_NAME, checks_of, columns_of, generic_key, key_name
from gaia.domain.keys import approval_problem as key_problem
from gaia.domain.review import route_proposal
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, query_usage
from gaia.services.mapping import origins
from gaia.services.mapping.matched import SOURCE_KEY, edge, matched
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import JOIN_TYPES, checked
from gaia.services.masking import Sensitivity
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import _q, profile_from_rows
from gaia.services.sqlsafe import text_literal

APPROVED = (Status.APPROVED.value, Status.PUBLISHED.value)
WROTE = "{who} said to join them this way"
VALUES_CONFIDENCE = 0.6  # for a link only the values show, like the relationship itself (D-213)
KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}
_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def colref(alias: str, column: str) -> str:
    return f"{alias}.{column if _PLAIN.match(column) else _q(column)}"


@dataclass
class AppliedFix:
    """A fix Gaia put in place itself (D-160): who chose it, why, and what it changed."""

    by: str
    rationale: str
    confidence: float
    call: Any = None  # the AI call that chose it (lineage)
    summary: str = ""
    rows_before: int = 0
    lost_matches: int = 0
    copies: bool = False  # the repeats are exact copies, so it makes no difference which row is kept


@dataclass
class JoinEdge:
    left_asset: str
    left_column: str
    right_asset: str
    right_column: str
    query_count: int = 0
    evidence: list[str] = field(default_factory=list)
    match_rate: float | None = None
    left_rows: int = 0
    matched_rows: int = 0
    cardinality: str = "unknown"
    extra_keys: list[tuple[str, str]] = field(default_factory=list)
    join_filter: str | None = None
    # the part of ``join_filter`` that is no fix: a person wrote it, or the match table needs it. A fix adds to it.
    own_filter: str | None = None
    left_join_rows: int = 0
    inner_join_rows: int = 0
    fixes: list[dict[str, Any]] = field(default_factory=list)
    join_type: str = "left"
    applied: str | None = None  # "filter" or "dedupe"
    order_by: str | None = None  # dedupe: keep the row with the newest value of this column
    by_value: bool = False  # only the values say these columns are linked (D-213)
    fix: AppliedFix | None = None
    unfixed: str = ""  # why Gaia couldn't fix it
    tried: list[dict[str, str]] = field(default_factory=list)
    by_person: bool = False  # somebody said to join them this way: it goes before anything Gaia finds
    left_sql: str | None = None  # to a match table: the left key as it is written there, over {t} (D-232)

    @property
    def keys(self) -> list[tuple[str, str]]:
        return [(self.left_column, self.right_column), *self.extra_keys]

    @property
    def fan_out(self) -> bool:
        return self.left_join_rows > self.left_rows

    def condition(self, aliases: dict[str, str]) -> str:
        la, ra = aliases[self.left_asset], aliases[self.right_asset]
        if self.left_sql:
            return f"{self.left_sql.replace('{t}', la)} = {colref(ra, self.right_column)}"
        return " AND ".join(f"{colref(la, lc)} = {colref(ra, rc)}" for lc, rc in self.keys)

    def row_impact(self) -> dict[str, Any]:
        return {
            "left_rows": self.left_rows,
            "matched_rows": self.matched_rows,
            "left_join_rows": self.left_join_rows,
            "inner_join_rows": self.inner_join_rows,
            "dropped_by_inner": self.left_rows - self.matched_rows,
            "fan_out_ratio": round(self.left_join_rows / self.left_rows, 3) if self.left_rows else 1.0,
        }


def join_id(project_id: str, left: str, right: str) -> str:
    return f"{project_id}:{left.lower()}->{right.lower()}"


RECOMMENDED = "left"  # what Gaia drafts: nothing of the main table is lost without a person deciding it


def other_table_first(left: str, right: str) -> str:
    """Why there is no right or full join to pick, and what to do instead."""
    return (
        f"Gaia keeps the main table on the left, because the target's key comes from it. To keep every row of "
        f"{right} instead, {right} has to be the main table, with {left} joined to it."
    )


def join_type_problem(row: dict[str, Any]) -> str | None:
    """Why this join's type can't be used, or None. A type Gaia doesn't build was written as an inner join
    until D-198, whatever its reviewer had picked."""
    jt = str(row.get("join_type") or "").strip().lower()
    if jt in JOIN_TYPES:
        return None
    lt, rt = (AssetRef.parse(str(row[k])).table for k in ("left_asset", "right_asset"))
    return (
        f"Gaia can't build a {jt or 'blank'} join. Choose left (keep every {lt} row) or inner (only {lt} rows "
        f"with a match in {rt}). {other_table_first(lt, rt)}"
    )


def chosen_reason(row: dict[str, Any], jt: str) -> str:
    """The stored reason for a join type a person picked, from the counts the join was last measured with."""
    lt, rt = (AssetRef.parse(str(row[k])).table for k in ("left_asset", "right_asset"))
    if jt == "left":
        return (
            f"Left join: keep every {lt} row and add {rt}. Rows without a match have blanks in the "
            f"columns from {rt}."
        )
    imp = items.loads(row.get("row_impact_json"), {}) or {}
    n = int(imp.get("left_rows") or 0)
    k = max(int(imp.get("dropped_by_inner") or 0), 0)
    tail = (
        f" {k:,} of {n:,} have none today and are left out."
        if k
        else " Every row has one today."
        if imp.get("left_rows") is not None
        else ""
    )
    return f"Inner join: keep only {lt} rows with a match in {rt}.{tail}"


def typed_edits(row: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    """A reviewer's edits to a join, with the type in lower case and, when it changed, the reason to match.
    Raises ``ValueError`` for a type Gaia doesn't build."""
    if "join_type" not in edits:
        return edits
    jt = str(edits["join_type"] or "").strip().lower()
    if problem := join_type_problem({**row, "join_type": jt}):
        raise ValueError(problem)
    out = {**edits, "join_type": jt}
    if jt != str(row.get("join_type") or "").strip().lower():
        out["rationale"] = chosen_reason(row, jt)
    return out


def _choices(lt: str, rt: str, n: int, k: int, measured: bool) -> tuple[str, str, str]:
    """(left, inner, why Gaia recommends left) in plain words. ``n``: main rows; ``k``: those with no match."""
    if not measured:
        return (
            f"Left: keep every {lt} row. Rows without a match in {rt} have blanks in its columns.",
            (f"Inner: keep only {lt} rows with a match in {rt}. The others are left out of the new table."),
            f"Gaia recommends left, so no {lt} row is dropped by default.",
        )
    if k:
        return (
            (
                f"Left: keep all {n:,} {lt} rows. The {k:,} without a match in {rt} have blanks in its "
                "columns."
            ),
            (
                f"Inner: keep only the {n - k:,} {lt} rows with a match in {rt}. The other {k:,} are left "
                "out of the new table."
            ),
            (
                f"Gaia recommends left, so no {lt} row is dropped by default. Choose inner if a {lt} row "
                f"without a match in {rt} doesn't belong in the new table."
            ),
        )
    return (
        f"Left: keep all {n:,} {lt} rows. All have a match in {rt} today.",
        (
            f"Inner: keep only {lt} rows with a match in {rt}. Today that is all {n:,}, but later "
            "rows without a match would be left out."
        ),
        (
            "Gaia recommends left. Both keep the same rows today, and left also keeps later rows "
            "without a match."
        ),
    )


def advice(row: dict[str, Any], *, narrowed_by: list[str] | None = None) -> dict[str, Any]:
    """The join's choices in plain words, with the rows each keeps as measured, and the one Gaia recommends
    with its reason. The reviewer picks; the generated code follows the approved type.

    ``narrowed_by``: what the row filters on the joined table say they do. Those rows are taken out of the
    joined table before the join and were not part of the join's own count, so the note says so."""
    lt, rt = (AssetRef.parse(str(row[k])).table for k in ("left_asset", "right_asset"))
    imp = items.loads(row.get("row_impact_json"), {}) or {}
    n = int(imp.get("left_rows") or 0)
    k = max(int(imp.get("dropped_by_inner") or 0), 0)
    left, inner, why = _choices(lt, rt, n, k, imp.get("left_rows") is not None)
    note = ""
    if narrowed_by:
        what = "; ".join(x.rstrip(". ") for x in narrowed_by if x)
        note = (
            f"A row filter also narrows {rt} before this join"
            + (f" ({what})" if what else "")
            + (
                f". These counts exclude that filter, so more {lt} rows can be without a match. The check "
                "on the generated code counts them exactly."
            )
        )
    return {
        "recommended": RECOMMENDED,
        "why": why,
        "choices": {"left": left, "inner": inner},
        "other_table": other_table_first(lt, rt),
        "note": note,
    }


def _unique(g: Gaia, asset_id: str, column: str) -> bool | None:
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    c = prof.column(column) if prof else None
    if c is None:
        return None
    return c.distinct_count == c.row_count - c.null_count


def _linked(found: dict[tuple[str, str, str, str], JoinEdge], a: str, b: str) -> set[tuple[str, str]]:
    """(column of a, column of b) for the edges already found between the two."""
    out = set()
    for la, lc, ra, rc in found:
        if (la, ra) == (a.lower(), b.lower()):
            out.add((lc, rc))
        elif (la, ra) == (b.lower(), a.lower()):
            out.add((rc, lc))
    return out


def candidate_edges(g: Gaia, project: Project) -> list[JoinEdge]:
    """Edges from query-history joins and from key meanings (identifier in one table, same column in another)."""
    schemas = SchemaCache(g)
    srcs = {a.lower(): a for a in project.sources}
    found: dict[tuple[str, str, str, str], JoinEdge] = {}

    def add(la: str, lc: str, ra: str, rc: str) -> JoinEdge:
        key = (la.lower(), lc.lower(), ra.lower(), rc.lower())
        rkey = (ra.lower(), rc.lower(), la.lower(), lc.lower())
        if rkey in found:
            return found[rkey]
        return found.setdefault(key, JoinEdge(la, lc, ra, rc))

    for aid in project.sources:
        usage = query_usage(g, AssetRef.parse(aid), schemas)
        for j in usage.joins:
            other = srcs.get(j.other_asset.lower())
            if other and other.lower() != aid.lower():
                e = add(aid, j.column, other, j.other_column)
                e.query_count = max(e.query_count, j.count)
                ev = f"joined on {j.column} = {j.other_column} in {j.count} queries"
                if ev not in e.evidence:
                    e.evidence.append(ev)
    meanings = {a: source_meanings(g, a) for a in project.sources}
    for a in project.sources:
        for b in project.sources:
            if a == b:
                continue
            for col, m in meanings[a].items():
                if m.get("semantic_type") not in ("identifier", "foreign_key") or generic_key(col):
                    continue  # an id of its own in both tables: equal by coincidence (D-213)
                peer: dict[str, Any] | None = meanings[b].get(col)
                if peer and peer.get("semantic_type") == "identifier":
                    e = add(a, str(m["column_name"]), b, str(peer["column_name"]))
                    ev = f"{peer['column_name']} identifies rows of {b} and {a} carries the same key ({m['semantic_type']})"
                    if ev not in e.evidence:
                        e.evidence.append(ev)
    # relationships worked out from the data, a person's or Gaia's own (D-166, D-213)
    if g.store.table_exists("gaia_table_keys"):
        for r in g.store.select("gaia_table_keys", {"kind": "foreign", "is_current": True}):
            left, right = srcs.get(str(r["asset_id"]).lower()), srcs.get(str(r["ref_asset"]).lower())
            if not left or not right or r["status"] in ("rejected", "retired", "superseded"):
                continue
            if key_problem(r) and not checks_of(r).get("joinable"):
                continue
            pairs = list(zip(columns_of(r), items.loads(r.get("ref_columns_json"), []) or [], strict=False))
            if not pairs or any((a.lower(), str(b).lower()) in _linked(found, left, right) for a, b in pairs):
                continue
            e = add(left, pairs[0][0], right, str(pairs[0][1]))
            e.extra_keys += [(a, str(b)) for a, b in pairs[1:]]
            e.by_value = bool(checks_of(r).get("by_value")) and r["status"] not in APPROVED
            e.evidence += [str(x) for x in (items.loads(r.get("evidence_json"), []) or [])[:2]]
    # a table Gaia built holds the keys its columns were made from, whatever it calls them
    for link in origins.links(g, project.sources):
        if any((a.lower(), b.lower()) in _linked(found, link.left, link.right) for a, b in link.pairs):
            continue
        e = add(link.left, link.pairs[0][0], link.right, link.pairs[0][1])
        e.extra_keys += link.pairs[1:]
        e.evidence.append(link.said)
    # same key-like column name on both sides, when nothing else links the pair
    linked = {frozenset((k[0], k[2])) for k in found}
    for i, a in enumerate(project.sources):
        for b in project.sources[i + 1 :]:
            if frozenset((a.lower(), b.lower())) in linked:
                continue
            ca, cb = schemas.columns(a) or {}, schemas.columns(b) or {}
            cb_lower = {c.lower(): c for c in cb}
            for col in ca:
                twin = cb_lower.get(col.lower())
                if twin and key_name(col) and not generic_key(col) and not GROUPING_NAME.search(col):
                    e = add(a, col, b, twin)
                    e.evidence.append(f"both tables have a {col} key column")
    for r in current_joins(g, project):  # one a person added or changed is how these two join
        by, live = str(r.get("proposed_by") or ""), r["status"] in (*APPROVED, *items.WAITING)
        left, right = srcs.get(str(r["left_asset"]).lower()), srcs.get(str(r["right_asset"]).lower())
        keys = [(str(x), str(y)) for x, y in items.loads(r.get("keys_json"), []) or []]
        if not (by.startswith("user:") and live and left and right and keys):
            continue
        if _left_sql(str(r["condition_sql"])):
            continue
        ends = {left.lower(), right.lower()}
        found = {k: e for k, e in found.items() if {k[0], k[2]} != ends}
        e = add(left, keys[0][0], right, keys[0][1])
        e.extra_keys, e.by_person = keys[1:], True
        e.evidence.append(WROTE.format(who=by.removeprefix("user:")))
    if (match := matched(g, project)) is not None:
        # the match table holds rows of every table it matched: only its own rows and key join a list to it
        found = {k: e for k, e in found.items() if match.table.lower() not in (k[0], k[2])}
        for a in match.lists:
            e = edge(g, project, match, a)
            found[(a.lower(), e.left_column.lower(), match.table.lower(), e.right_column)] = e
    return list(found.values())


def _tables(g: Gaia, e: JoinEdge) -> tuple[str, str]:
    return (
        g.engine.table_name(AssetRef.parse(e.left_asset)),
        g.engine.table_name(AssetRef.parse(e.right_asset)),
    )


def _counts(
    g: Gaia, e: JoinEdge, keys: list[tuple[str, str]], join_filter: str | None, dedupe: bool = False
) -> dict[str, int]:
    """Row counts of the left table, its left join and its inner join to the right table."""
    lt, rt = _tables(g, e)
    on = " AND ".join(f"l.{_q(lc)} = r.{_q(rc)}" for lc, rc in keys)
    if e.left_sql:
        on = f"{e.left_sql.replace('{t}', 'l')} = r.{_q(e.right_column)}"
    # typed by a person or written by the model: one checked expression, never raw text
    only = checked(join_filter, "join filter") if join_filter else ""
    right = rt
    if dedupe:  # one row for each key among the rows the filter keeps, as ``from_clause`` joins it
        part = ", ".join(_q(rc) for _, rc in keys)
        right = (
            f"(SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {part} ORDER BY {part}) AS _gaia_rn "
            f"FROM {rt} r{f' WHERE {only}' if only else ''}) WHERE _gaia_rn = 1)"
        )
    elif only:
        on += f" AND ({only})"
    row = g.engine.sql(
        f"SELECT (SELECT COUNT(*) FROM {lt}) AS n, COUNT(*) AS lj, "
        f"SUM(CASE WHEN r.{_q(keys[0][1])} IS NOT NULL THEN 1 ELSE 0 END) AS ij, "
        f"COUNT(DISTINCT CASE WHEN r.{_q(keys[0][1])} IS NOT NULL THEN l._gaia_row END) AS m "
        f"FROM (SELECT *, monotonically_increasing_id() AS _gaia_row FROM {lt}) l LEFT JOIN {right} r ON {on}"
    )[0]
    return {k: int(row[k] or 0) for k in ("n", "lj", "ij", "m")}


def _side_unique(g: Gaia, e: JoinEdge, keys: list[tuple[str, str]], side: int) -> bool:
    t = _tables(g, e)[side]
    names = [k[side] for k in keys]
    cols = ", ".join(_q(c) for c in names)
    row = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT {cols}) AS d FROM {t} "
        f"WHERE {' AND '.join(f'{_q(c)} IS NOT NULL' for c in names)}"
    )[0]
    return int(row["n"] or 0) == int(row["d"] or 0)


def _apply(e: JoinEdge, c: dict[str, int]) -> None:
    e.left_rows, e.left_join_rows, e.inner_join_rows, e.matched_rows = c["n"], c["lj"], c["ij"], c["m"]
    e.match_rate = round(e.matched_rows / e.left_rows, 4) if e.left_rows else 0.0


def _add_composite_keys(g: Gaia, e: JoinEdge, schemas: SchemaCache) -> None:
    """Add shared key columns (e.g. COMPANY_CODE) that stop a key matching rows of another company."""
    lcols = schemas.columns(e.left_asset) or {}
    rcols = {c.lower(): c for c in schemas.columns(e.right_asset) or {}}
    used = {lc.lower() for lc, _ in e.keys}
    for col in lcols:
        peer = rcols.get(col.lower())
        if not peer or col.lower() in used or not key_name(col):
            continue
        trial = [*e.keys, (col, peer)]
        c = _counts(g, e, trial, e.join_filter)
        if c["lj"] < e.left_join_rows and c["m"] >= e.matched_rows * 0.99:
            e.extra_keys.append((col, peer))
            used.add(col.lower())
            _apply(e, c)


MAX_FILTER_OPTIONS = 4
CHANGED_NAME = re.compile(r"(UPD|MOD|CHG|CHANGE|LAST|EFF|AS_?OF)", re.I)


def _propose_fixes(g: Gaia, e: JoinEdge, aliases: dict[str, str] | None) -> None:
    """For a join that multiplies rows, the measured ways to make each key match once: a filter on a small
    code column of the right table (the ones that keep the most matches first), the newest right row per key,
    or any one right row per key. Each works on the rows ``e.own_filter`` keeps."""
    own = _over_r(e, e.own_filter, aliases)
    rt = _tables(g, e)[1]
    table = AssetRef.parse(e.right_asset).table
    keys = e.keys
    types = SchemaCache(g).columns(e.right_asset) or {}
    names = [c for c, t in types.items() if str(t).lower().startswith(("string", "varchar", "char"))]
    ra = (aliases or {}).get(e.right_asset, "r")
    key_cols = {rc.lower() for _, rc in keys}
    sens = Sensitivity(g)
    filters: list[dict[str, Any]] = []
    for col in names:
        if col.lower() in key_cols:
            continue
        if sens.verdict(e.right_asset, col).sensitive:  # the filter would have to keep a raw value (D-119)
            continue
        top = g.engine.sql(
            f"SELECT {_q(col)} AS v, COUNT(*) AS n FROM {rt} WHERE {_q(col)} IS NOT NULL "
            f"GROUP BY {_q(col)} ORDER BY n DESC LIMIT 11"
        )
        if not top or len(top) > 10:
            continue
        for t in top:
            lit = text_literal(t["v"])  # a value with a quote or a backslash stays one string
            c = _counts(g, e, keys, both(own, f"r.{_q(col)} = {lit}"))
            if c["lj"] != c["n"] or not c["m"]:
                continue
            filters.append(
                {
                    "kind": "filter",
                    "sql": f"{colref(ra, col)} = {lit}",
                    "value": str(t["v"]),
                    "matched_rows": c["m"],
                    "match_rate": round(c["m"] / c["n"], 4) if c["n"] else 0.0,
                    "summary": f"Only join {table} rows where {col} = {lit}",
                }
            )
    filters.sort(key=lambda f: -f["matched_rows"])
    c = _counts(g, e, keys, own, dedupe=True)
    # one that leaves most rows without their match isn't a fix (D-222)
    e.fixes = [f for f in filters if 2 * f["matched_rows"] >= c["m"]][:MAX_FILTER_OPTIONS]
    one = {"matched_rows": c["m"], "match_rate": round(c["m"] / c["n"], 4) if c["n"] else 0.0}
    dates = [
        col
        for col, t in types.items()
        if str(t).lower().startswith(("date", "timestamp")) and not sens.verdict(e.right_asset, col).sensitive
    ]
    for col in sorted(dates, key=lambda n: not CHANGED_NAME.search(n))[:2]:
        e.fixes.append(
            {
                "kind": "latest",
                "order_by": col,
                **one,
                "summary": f"Keep the {table} row with the newest {col} per key",
            }
        )
    e.fixes.append({"kind": "dedupe", **one, "summary": f"Keep one {table} row per key"})
    e.fixes.append(
        {"kind": "aggregate", "summary": "Change the target's grain, or aggregate the right table first"}
    )
    seen: dict[str, int] = {}
    for f in e.fixes:  # "filter", "filter2", ...: a person or the model picks one by id
        n = seen[f["kind"]] = seen.get(f["kind"], 0) + 1
        f["id"] = f["kind"] if n == 1 else f"{f['kind']}{n}"


def both(a: str | None, b: str | None) -> str | None:
    """Two conditions as one."""
    return f"({a}) AND ({b})" if a and b else a or b


def _over_r(e: JoinEdge, condition: str | None, aliases: dict[str, str] | None) -> str | None:
    """A condition on the right table as ``_counts`` reads it, where that table is called ``r``."""
    if not condition or not aliases:
        return None
    return re.sub(rf"\b{re.escape(aliases[e.right_asset])}\.", "r.", condition)


def find_option(options: list[dict[str, Any]], fix: str) -> dict[str, Any] | None:
    return next((o for o in options if o.get("id", o["kind"]) == fix), None)


def measure_edge(
    g: Gaia,
    e: JoinEdge,
    aliases: dict[str, str] | None = None,
    *,
    composite: bool = True,
    dedupe: bool = False,
    fixes: bool = True,
) -> None:
    """Row impact of a join (left vs inner, fan-out), composite keys, and fixes when it multiplies rows."""
    _apply(e, _counts(g, e, e.keys, _over_r(e, e.join_filter, aliases), dedupe))
    if composite and not e.join_filter and e.left_join_rows > e.left_rows:
        _add_composite_keys(g, e, SchemaCache(g))
    # a match table holds every table's keys: this list's own are unique when no row is multiplied
    ru = not e.fan_out if e.left_sql else _side_unique(g, e, e.keys, 1)
    lu = _side_unique(g, e, e.keys, 0) if e.extra_keys else _unique(g, e.left_asset, e.left_column)
    if ru or dedupe:
        e.cardinality = "one_to_one" if lu else "many_to_one"
    else:
        e.cardinality = "one_to_many" if lu else "many_to_many"
    e.fixes = []
    if fixes and e.fan_out:
        _propose_fixes(g, e, aliases)


def measure(g: Gaia, e: JoinEdge, aliases: dict[str, str] | None = None) -> None:
    measure_edge(g, e, aliases, fixes=False)


def _flip(e: JoinEdge) -> JoinEdge:
    return JoinEdge(
        e.right_asset,
        e.right_column,
        e.left_asset,
        e.left_column,
        e.query_count,
        list(e.evidence),
        extra_keys=[(b, a) for a, b in e.extra_keys],
        by_person=e.by_person,
    )


def plan(g: Gaia, project: Project, driving: str) -> tuple[list[JoinEdge], list[str]]:
    """Spanning tree from the driving source: each other source joins through its best edge.
    Returns (edges oriented driving-side left, sources that could not be joined)."""
    edges = candidate_edges(g, project)
    joined = {driving.lower()}
    out: list[JoinEdge] = []
    pending = [a for a in project.sources if a.lower() != driving.lower()]
    progress = True
    while pending and progress:
        progress = False
        options = []
        for e in edges:
            for o in (e, _flip(e)):
                if o.left_asset.lower() in joined and o.right_asset.lower() not in joined:
                    options.append(o)
        for o in options:
            if o.match_rate is None:
                measure(g, o, project.aliases())
        if not options:
            break
        best = max(
            options,
            key=lambda o: (
                2 * o.by_person
                + (o.match_rate or 0)
                + 0.1 * (o.query_count > 0)
                + 0.05 * (o.cardinality in ("many_to_one", "one_to_one"))
                - 0.3 * o.fan_out
                - 0.5 * (o.left_join_rows > 2 * max(o.left_rows, 1))
            ),
        )
        if best.fan_out:
            _propose_fixes(g, best, project.aliases())
        out.append(best)
        joined.add(best.right_asset.lower())
        pending = [a for a in pending if a.lower() != best.right_asset.lower()]
        progress = True
    return out, pending


def write_joins(
    g: Gaia,
    project: Project,
    edges: list[JoinEdge],
    owner: str,
    stats: Any,
    *,
    replace: bool = False,
    by_whom: str = "",
) -> list[dict[str, Any]]:
    """Propose the planned joins. A live proposal with the same condition is kept, unless Gaia now has a fix
    for a join that was waiting blocked, or ``replace``. ``by_whom``: the person who asked for it."""
    aliases = project.aliases()
    rv = g.cfg.review
    rows = []
    for e in edges:
        jid = join_id(project.project_id, e.left_asset, e.right_asset)
        cur = items.get_current(g.store, "map_join", jid)
        cond = e.condition(aliases)
        if cur is not None and (
            cur["status"] in KEEP
            or (
                cur["condition_sql"] == cond
                and cur["status"] not in (Status.REJECTED.value, Status.SUPERSEDED.value)
                and not (e.fix and cur.get("fan_out"))
                and not replace
            )
        ):
            stats.joins_kept += 1
            rows.append(cur)
            continue
        conf = 0.9 if e.query_count else 0.75
        if (e.match_rate or 0) < 0.5:
            conf = 0.45
        elif (e.match_rate or 0) < 0.9:
            conf -= 0.15
        if e.fan_out:
            conf = min(conf, 0.5)
        if e.by_value and not e.query_count:
            conf = min(conf, VALUES_CONFIDENCE)
        if e.fix:
            conf = min(conf, e.fix.confidence)
        routing = route_proposal(
            conf,
            [],
            None,
            high_confidence=rv.high_confidence,
            owner_threshold=rv.owner_threshold,
            close_alternative_gap=rv.close_alternative_gap,
            bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
        )
        by = e.fix.by if e.fix else by_whom or "rule:join-plan"
        lt, rt = AssetRef.parse(e.left_asset).table, AssetRef.parse(e.right_asset).table
        ev = [
            *e.evidence[:3],
            f"{e.match_rate:.1%} of {AssetRef.parse(e.left_asset).table} rows find a match "
            f"({e.matched_rows:,} of {e.left_rows:,}); {e.cardinality.replace('_', ' ')}",
        ]
        if e.fix and e.own_filter:
            ev.append(f"only {rt} rows where {e.own_filter}, as before the fix")
        if e.extra_keys:
            ev.append(
                "joined on "
                + " + ".join(lc for lc, _ in e.keys)
                + f": {e.left_column} alone repeats across {', '.join(lc for lc, _ in e.extra_keys)}"
            )
        if e.fan_out:
            ev.append(
                f"multiplies rows: {e.left_rows:,} {lt} rows become {e.left_join_rows:,} after the join"
            )
        elif e.fix:
            ev.append(
                f"without the fix, {e.left_rows:,} {lt} rows become {e.fix.rows_before:,}; "
                f"with it they stay {e.left_join_rows:,}"
            )
            if e.fix.copies:
                ev.append(
                    f"the repeated {rt} rows are exact copies, so it makes no difference which one is kept"
                )
            if e.fix.lost_matches:
                ev.append(f"{e.fix.lost_matches:,} {lt} rows no longer find a match")
        elif e.matched_rows < e.left_rows:
            ev.append(f"an inner join would drop {e.left_rows - e.matched_rows:,} {lt} rows with no match")
        if len(ev) < 2:
            ev.insert(0, "key column names and meanings line up")
        row = {
            "join_id": jid,
            "project_id": project.project_id,
            "target_entity": project.entity,
            "left_asset": e.left_asset,
            "right_asset": e.right_asset,
            "join_type": e.join_type,
            "condition_sql": cond,
            "expected_match_rate": e.match_rate,
            "status": routing.status.value,
            "confidence": conf,
            "evidence_json": items.dumps(ev),
            "rationale": (
                f"Blocked: each {lt} row matches several {rt} rows. {e.unfixed or 'Pick a fix before approving.'}"
                if e.fan_out
                else e.fix.rationale + _still(rt, e.own_filter)
                if e.fix
                else f"Left join: keep every {lt} row and bring in {rt} ({e.cardinality.replace('_', ' ')}). "
                + _choices(lt, rt, e.left_rows, max(e.left_rows - e.matched_rows, 0), True)[2]
            ),
            "branch_id": project.item_prefix if project.branch else None,
            "keys_json": items.dumps([list(k) for k in e.keys]),
            "join_filter_sql": e.join_filter,
            "row_impact_json": items.dumps(e.row_impact()),
            "fan_out": e.fan_out,
            "fix_json": items.dumps(
                {
                    "options": e.fixes,
                    "applied": e.applied,
                    "order_by": e.order_by,
                    "own_filter": e.own_filter,
                    "summary": e.fix.summary if e.fix else None,
                    "by": e.fix.by if e.fix else None,
                    "rows_before": e.fix.rows_before if e.fix else None,
                    "copies": bool(e.fix and e.fix.copies),
                    "unfixed": e.unfixed or None,
                    "tried": e.tried,
                }
            ),
            "proposed_by": by,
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
        _write(g, cur, row, by, e.fix.call if e.fix else None)
        if stats is not None:
            stats.joins_proposed += 1
        rows.append(row)
    return rows


@ai_lineage.scoped
def _write(g: Gaia, cur: dict[str, Any] | None, row: dict[str, Any], by: str, call: Any) -> None:
    ai_lineage.adopt(call)
    with items.decision_stands(f"join {row['join_id']}"):
        items.add_version(
            g.store,
            "map_join",
            cur,
            row,
            actor=by.removeprefix("user:"),
            actor_type=ActorType.AI
            if by.startswith("ai:")
            else ActorType.USER
            if by.startswith("user:")
            else ActorType.SERVICE,
            action="propose:join",
        )


def current_joins(g: Gaia, project: Project) -> list[dict[str, Any]]:
    """The project's joins; for a branch only those between its own sources, because two branches can both read
    a table, each through its own join."""
    mine = {a.lower() for a in project.sources} if project.branch else None
    rows = g.store.select(
        "gaia_map_joins", {"project_id": project.project_id, "is_current": True}, order_by="join_id"
    )
    return [
        r
        for r in rows
        if r["status"] != Status.SUPERSEDED.value
        and (mine is None or {str(r["left_asset"]).lower(), str(r["right_asset"]).lower()} <= mine)
    ]


def add_join(
    g: Gaia, project: Project, left: str, right: str, keys: list[tuple[str, str]], actor: str
) -> dict[str, Any]:
    """A join a person asks for, measured and put up for approval. ``left``: the table whose rows are kept."""
    known = {a.lower(): a for a in project.sources}
    if left.lower() not in known or right.lower() not in known or left.lower() == right.lower():
        raise ValueError("Choose two different source tables of this project.")
    left, right = known[left.lower()], known[right.lower()]
    schemas = SchemaCache(g)
    for asset, side in ((left, 0), (right, 1)):
        there = {c.lower() for c in schemas.columns(asset) or {}}
        if gone := [k[side] for k in keys if k[side].lower() not in there]:
            raise ValueError(f"{AssetRef.parse(asset).table} has no column {gone[0]}.")
    if not keys:
        raise ValueError("Choose the column of each table that holds the same key.")
    ends = {left.lower(), right.lower()}
    for r in current_joins(g, project):
        if ends == {str(r["left_asset"]).lower(), str(r["right_asset"]).lower()} and r["status"] in (
            *APPROVED,
            *items.WAITING,
        ):
            raise ValueError(
                f"{AssetRef.parse(left).table} and {AssetRef.parse(right).table} are joined already. Change that join instead."
            )
    e = JoinEdge(left, keys[0][0], right, keys[0][1], extra_keys=list(keys[1:]))
    e.evidence.append(WROTE.format(who=actor))
    aliases = project.aliases()
    try:
        measure_edge(g, e, aliases, composite=False)
    except Exception as ex:
        raise ValueError(f"That join doesn't run: {scrub_error(str(ex).splitlines()[0], 200)}") from ex
    if not e.matched_rows:
        raise ValueError(
            f"No row of {AssetRef.parse(left).table} finds a match that way, so the join would bring nothing in. "
            "Choose other columns."
        )
    (row,) = write_joins(g, project, [e], reviewer_for(g, left), None, replace=True, by_whom=f"user:{actor}")
    return row


def out_of_reach(sources: list[str], joins: list[dict[str, Any]], main: str) -> list[str]:
    """The source tables no live join leads to from the main one: nothing can be read from them (rejected joins and
    those Gaia took back don't count)."""
    live = [j for j in joins if j["status"] in (*APPROVED, *items.WAITING)]
    seen = {main.lower()}
    while (
        more := {str(j["right_asset"]).lower() for j in live if str(j["left_asset"]).lower() in seen} - seen
    ):
        seen |= more
    return [a for a in sources if a.lower() not in seen]


def drop_unplanned(
    g: Gaia, project: Project, planned: list[dict[str, Any]], unjoined: list[str] | None = None
) -> None:
    """Take back the drafted joins the new plan no longer has, such as the same two tables the other way round:
    a person would be asked about a join that nothing uses (D-222). What a person decided or wrote stays, and so does a join of a table the new plan can't reach
    (``unjoined``): it is the only one there is, and taking it back would lose that table without a word."""
    alone = {a.lower() for a in unjoined or []}
    branch = project.item_prefix if project.branch else None
    keep = {str(r["join_id"]) for r in planned}
    for r in current_joins(g, project):
        by = str(r.get("proposed_by") or "")
        if (
            r["join_id"] not in keep
            and r.get("branch_id") == branch
            and r["status"] in items.WAITING
            and by.startswith(("rule:", "ai:"))
            and not alone & {str(r["left_asset"]).lower(), str(r["right_asset"]).lower()}
        ):
            items.set_status(
                g.store,
                "map_join",
                r,
                Status.SUPERSEDED,
                actor="rule:join-plan",
                actor_type=ActorType.SERVICE,
                extra={"review_note": "Gaia took this draft back: the target no longer uses this join."},
                check=False,
            )


def _edge_from_row(row: dict[str, Any]) -> JoinEdge:
    keys = [tuple(k) for k in json.loads(row.get("keys_json") or "[]")]
    if not keys:  # v1 rows: a single equality in condition_sql
        m = re.match(r"^\s*\w+\.(\S+)\s*=\s*\w+\.(\S+)\s*$", str(row["condition_sql"]))
        keys = [(m.group(1).strip("`"), m.group(2).strip("`"))] if m else []
    if not keys:
        raise ValueError("This join's condition can't be measured; edit it as key columns first.")
    (lc, rc), *extra = keys
    fix = items.loads(row.get("fix_json"), {}) or {}
    whole = row.get("join_filter_sql") or None
    return JoinEdge(
        str(row["left_asset"]),
        str(lc),
        str(row["right_asset"]),
        str(rc),
        extra_keys=[(str(a), str(b)) for a, b in extra],
        join_filter=whole,
        own_filter=fix.get("own_filter") if fix.get("applied") == "filter" else whole,
        left_sql=_left_sql(str(row["condition_sql"])),
    )


def _left_sql(condition: str) -> str | None:
    """``JoinEdge.left_sql`` of a stored join to a match table."""
    m = re.match(rf"^(.*) = \w+\.{SOURCE_KEY}$", condition, re.S)
    alias = re.search(r"CAST\((\w+)\.", m.group(1)) if m else None
    return re.sub(rf"\b{alias.group(1)}\.", "{t}.", m.group(1)) if m and alias else None


def _still(right: str, own: str | None) -> str:
    return f" It still joins only the rows of {right} where {own}." if own else ""


def _joins_only(right: str, keeps: str | None, one: bool, order_by: str | None) -> str:
    """What a person's filter and a one-row-per-key fix do together, in words."""
    which = f"the row with the newest {order_by}" if order_by else "one row"
    if keeps and one:
        return f" It joins only the rows of {right} where {keeps}, and of those {which} for each key."
    if keeps:
        return f" It joins only the rows of {right} where {keeps}."
    return f" Of {right} it uses {which} for each key." if one else ""


def revise_join(
    g: Gaia,
    project: Project,
    join_id: str,
    actor: str,
    *,
    join_type: str | None = None,
    join_filter_sql: str | None = None,
    fix: str | None = None,
    keys: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """A new proposed version of a join with its row impact measured again (filters, fixes, keys)."""
    cur = items.get_current(g.store, "map_join", join_id)
    if cur is None:
        raise ValueError(f"No join {join_id}.")
    e = _edge_from_row(cur)
    aliases = project.aliases()
    if keys:
        (e.left_column, e.right_column), *rest = keys
        e.extra_keys, e.left_sql = list(rest), None
    was = json.loads(cur.get("fix_json") or "{}")
    new_filter = join_filter_sql is not None and join_filter_sql.strip() != (e.join_filter or "")
    # one row per key works on the rows the filter keeps, so a new filter goes with it; new keys replace it
    keep = not fix and not keys and (not new_filter or was.get("applied") == "dedupe")
    applied = was.get("applied") if keep else None
    order_by = was.get("order_by") if keep else None
    if fix:
        opt = find_option(was.get("options", []), fix)
        if opt is None or opt["kind"] == "aggregate":
            raise ValueError(f"No '{fix}' fix is offered for this join.")
        if opt["kind"] == "filter":
            e.join_filter, applied = both(e.own_filter, opt["sql"]), "filter"
        else:
            e.join_filter, applied, order_by = e.own_filter, "dedupe", opt.get("order_by")
    elif new_filter:
        e.join_filter = e.own_filter = str(join_filter_sql).strip() or None
    jt = (join_type or str(cur["join_type"])).strip().lower()
    if problem := join_type_problem({**cur, "join_type": jt}):
        raise ValueError(problem)
    try:
        measure_edge(g, e, aliases, composite=False, dedupe=applied == "dedupe")
        if new_filter and not e.fixes and was.get("options"):
            _propose_fixes(g, e, aliases)  # what each one matches changes with the filter
    except Exception as ex:
        raise ValueError(f"That join doesn't run: {str(ex).splitlines()[0][:200]}") from ex
    fixes = e.fixes or was.get("options", [])
    lt, rt = AssetRef.parse(e.left_asset).table, AssetRef.parse(e.right_asset).table
    impact = e.row_impact()
    ev = [
        f"{e.match_rate:.1%} of {lt} rows find a match ({e.matched_rows:,} of {e.left_rows:,})",
        f"left join keeps {e.left_join_rows:,} rows; inner join keeps {e.inner_join_rows:,}",
    ]
    if e.join_filter:
        ev.append(f"only {rt} rows where {e.join_filter}")
    if applied == "dedupe":
        ev.append(f"the newest {rt} row per key (by {order_by})" if order_by else f"one {rt} row per key")
    if e.fan_out:
        ev.append(f"still multiplies rows: {e.left_rows:,} become {e.left_join_rows:,}")
    new = {
        **cur,
        "join_type": jt,
        "condition_sql": e.condition(aliases),
        "keys_json": items.dumps([list(k) for k in e.keys]),
        "join_filter_sql": e.join_filter,
        "row_impact_json": items.dumps(impact),
        "fan_out": e.fan_out,
        "fix_json": items.dumps(
            {
                "options": fixes,
                "applied": applied,
                "order_by": order_by if applied == "dedupe" else None,
                "own_filter": e.own_filter,
            }
        ),
        "expected_match_rate": e.match_rate,
        "evidence_json": items.dumps(ev),
        "rationale": (
            f"Blocked: each {lt} row still matches several {rt} rows."
            if e.fan_out
            else chosen_reason({**cur, "row_impact_json": items.dumps(impact)}, jt)
            + _joins_only(rt, e.join_filter, applied == "dedupe", order_by)
        ),
        "status": Status.PROPOSED.value,
        "proposed_by": f"user:{actor}",
        "proposed_at": items.now(),
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
    }
    return items.add_version(
        g.store, "map_join", cur, new, actor=actor, actor_type=ActorType.USER, action="revise:join"
    )


def approval_problem(row: dict[str, Any]) -> str | None:
    """Why a join can't be approved yet: a type Gaia doesn't build, or fan-out without a fix."""
    if problem := join_type_problem(row):
        return problem
    if not row.get("fan_out"):
        return None
    imp = json.loads(row.get("row_impact_json") or "{}")
    return (
        f"This join multiplies rows ({imp.get('left_rows', 0):,} become {imp.get('left_join_rows', 0):,}). "
        "Press Fix it for me, or open Details to pick a fix or change the join."
    )
