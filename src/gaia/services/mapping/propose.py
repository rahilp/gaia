"""Mapping proposals (spec 10.3): candidates, join plan, model decision, sample validation, review rows."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, get_args

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import MappingDecisionV2 as MappingDecision
from gaia.domain.contracts import MappingsResponseV2 as MappingsResponse
from gaia.domain.contracts import TransformType
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.mapping import TargetColumn, sql_type
from gaia.domain.nested import parts_of, table_and_column
from gaia.domain.review import route_proposal
from gaia.domain.scrub import scrub_error
from gaia.domain.unfamiliar import words as name_words
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import REGISTRY, render
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping import affected, blanks, copies, picks
from gaia.services.mapping.candidates import (
    SAME_NAME_SAID,
    Candidate,
    SourceColumn,
    family,
    load_sources,
    retrieve,
    tokens,
    type_fit,
)
from gaia.services.mapping.grain import REPEAT_SHARE, adds_up
from gaia.services.mapping.joinfix import fix_edges
from gaia.services.mapping.joins import (
    JoinEdge,
    candidate_edges,
    colref,
    current_joins,
    drop_unplanned,
    plan,
    write_joins,
)
from gaia.services.mapping.listrows import list_rows, source_columns
from gaia.services.mapping.mapfix import Attempt, repair
from gaia.services.mapping.matched import branch_list
from gaia.services.mapping.project import (
    Project,
    drop_left_columns,
    ensure_meanings,
    list_projects,
    load_project,
)
from gaia.services.mapping.reads import COPIES, canonical, read_refs, settle
from gaia.services.mapping.sqlbuild import (
    FOUND,
    ExprError,
    asset_by_alias,
    count_alias,
    counted_assets,
    from_clause,
    join_path,
    qualify_expr,
    with_counts,
)
from gaia.services.masking import HIDDEN_VALUES, Sensitivity, prompt_top_values
from gaia.services.ownership import reviewer_for

log = logging.getLogger(__name__)
PURPOSE = "mappings"
KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}


@dataclass
class MapStats:
    projects: int = 0
    sources_inferred: list[str] = field(default_factory=list)
    joins_proposed: int = 0
    joins_kept: int = 0
    unjoined: list[str] = field(default_factory=list)
    mappings_proposed: int = 0
    mappings_kept: int = 0
    unmapped: int = 0
    blockers: list[str] = field(default_factory=list)
    invalid_expressions: int = 0
    repaired: int = 0  # expressions that failed and Gaia fixed (D-163)
    llm_calls: int = 0
    ai_failed: int = 0
    pending_ai: int = 0
    filters_proposed: int = 0
    precedence_proposed: int = 0
    grain_mismatches: list[str] = field(default_factory=list)
    schema_changed: list[str] = field(default_factory=list)  # projects whose sources changed (10.8 #17)
    reopened: int = 0
    errors: list[str] = field(default_factory=list)


def main_so_far(g: Gaia, project: Project) -> str | None:
    """The table this project's joins started from until now: every other one is joined to it."""
    live = [j for j in current_joins(g, project) if j["status"] in (*KEEP, *items.WAITING)]
    right = {str(j["right_asset"]).lower() for j in live}
    starts = {str(j["left_asset"]).lower() for j in live} - right
    return next((a for a in project.sources if a.lower() in starts), None) if len(starts) == 1 else None


def said_error(e: Exception) -> str:
    """The first line of an error, without values from the data."""
    return scrub_error(str(e).splitlines()[0] if str(e) else type(e).__name__, 300)


def not_done(stats: MapStats, project: Project, what: str, e: Exception) -> None:
    """One part of a proposal that failed. The run says so, and the other parts go on."""
    log.warning("%s of %s failed", what, project.name, exc_info=e)
    stats.errors.append(f"{project.name}: {what}: {said_error(e)}")


def mapping_id(project_id: str, column: str) -> str:
    return f"{project_id}:{column.lower()}"


def driving_source(
    project: Project, cands: dict[str, list[Candidate]], edges: Sequence[JoinEdge] = ()
) -> str:
    """The source the business key comes from. When the key is equally good in several sources (the same
    member ID in a master and an address table), the one that best supplies the other columns wins.

    A summary starts from the table it adds up (D-222): for sales by store and day that is the tickets, which
    have both the store and the day, and not the 30 stores, whose join to the tickets would repeat each store."""
    first = _first_choice(project, cands)
    if len(project.sources) < 2:
        return first
    same: dict[str, set[str]] = {}  # a join's two sides hold the same values
    for e in edges:
        for lc, rc in e.keys:
            a, b = f"{e.left_asset}.{lc}".lower(), f"{e.right_asset}.{rc}".lower()
            same.setdefault(a, set()).add(b)
            same.setdefault(b, set()).add(a)

    def supplies(asset: str) -> int:
        n = 0
        for c in project.model.business_keys:
            bk = cands.get(c.name) or []
            if bk:
                like = same.get(bk[0].source.ref.lower(), set())
                n += any(
                    x.source.asset_id == asset
                    and (x.score >= bk[0].score - 0.01 or x.source.ref.lower() in like)
                    for x in bk
                )
        return n

    def repeats(asset: str) -> bool:
        """The business key is one column, and the table has several rows for its values."""
        for c in project.model.business_keys[:1]:
            for x in cands.get(c.name) or []:
                p = x.source.profile
                if x.source.asset_id == asset and p is not None and p.row_count:
                    return p.distinct_count < (1 - REPEAT_SHARE) * (p.row_count - p.null_count)
        return False

    summed: dict[str, int] = {}
    for c in project.model.columns:
        lst = cands.get(c.name)
        if lst and not c.business_key and adds_up(c):
            summed[lst[0].source.asset_id] = summed.get(lst[0].source.asset_id, 0) + 1
    if len(project.model.business_keys) > 1 and summed:
        # One row for each place and day can't come from the list of places, although it has a date (the day a
        # place opened) that looks like the day: one of its keys alone already tells its rows apart (D-228).
        fits = [
            a
            for a in project.sources
            if not _one_key_is_enough(project, cands, a)
            and all(
                any(x.source.asset_id == a for x in cands.get(k.name) or [])
                or any(
                    r.startswith(f"{a.lower()}.")
                    for x in (cands.get(k.name) or [])[:1]
                    for r in same.get(x.source.ref.lower(), ())
                )
                for k in project.model.business_keys
            )
        ]
        if fits and first not in fits:
            return max(fits, key=lambda a: (summed.get(a, 0), supplies(a), -project.sources.index(a)))
    have = {a: supplies(a) for a in project.sources}
    most = max(have.values())
    if have[first] < most:
        return max((a for a in project.sources if have[a] == most), key=lambda a: -project.sources.index(a))
    if len(project.model.business_keys) != 1 or repeats(first):
        return first
    many = [a for a in summed if a != first and have[a] == most and repeats(a)]
    return max(many, key=lambda a: (summed[a], -project.sources.index(a))) if many else first


def _one_key_is_enough(project: Project, cands: dict[str, list[Candidate]], asset: str) -> bool:
    """The table's best column for one of the business keys is different in every row."""
    for k in project.model.business_keys:
        best = next((x for x in cands.get(k.name) or [] if x.source.asset_id == asset), None)
        p = best.source.profile if best else None
        if p is not None and p.row_count > 1 and p.distinct_count >= p.row_count - p.null_count > 0:
            return True
    return False


def _first_choice(project: Project, cands: dict[str, list[Candidate]]) -> str:
    tops: dict[str, int] = {}
    for lst in cands.values():
        if lst:
            tops[lst[0].source.asset_id] = tops.get(lst[0].source.asset_id, 0) + 1
    for c in project.model.business_keys:
        bk = cands.get(c.name)
        if bk:
            best = bk[0].score
            tied = [x.source.asset_id for x in bk if x.score >= best - 0.01]
            return max(tied, key=lambda a: (tops.get(a, 0), -project.sources.index(a)))
    return max(project.sources, key=lambda a: (tops.get(a, 0), -project.sources.index(a)))


def collapse_join_keys(cands: dict[str, list[Candidate]], edges: list[JoinEdge], driving: str) -> None:
    """Both sides of a join key hold the same values, so they aren't real alternatives: keep the side
    closer to the driving source and note the other in its evidence."""
    pairs = {}
    for e in edges:
        a, b = f"{e.left_asset}.{e.left_column}".lower(), f"{e.right_asset}.{e.right_column}".lower()
        pairs[b] = a
        pairs.setdefault(a, "")
    for t, lst in cands.items():
        refs = {c.source.ref.lower() for c in lst}
        keep = []
        for c in lst:
            partner = pairs.get(c.source.ref.lower())
            if partner and partner in refs:
                kept = next(x for x in lst if x.source.ref.lower() == partner)
                kept.evidence.append(f"same key as {c.source.ref} (join)")
                kept.score = max(kept.score, c.score)
                continue
            keep.append(c)
        keep.sort(key=lambda c: (-c.score, c.source.asset_id != driving, c.source.ref))
        cands[t] = keep


def sent_manifest(g: Gaia, project: Project, cands: dict[str, list[Candidate]]) -> dict[str, Any]:
    """The source tables and columns a mappings prompt carries, and which had their values masked (D-133)."""
    sens = Sensitivity(g)
    cols: list[str] = []
    masked: list[str] = []
    for lst in cands.values():
        for c in lst:
            full = c.source.ref
            if full in cols:
                continue
            cols.append(full)
            p = c.source.profile
            stored = p.sensitive if p else None
            pv = g.cfg.privacy
            if (
                pv.send_samples
                and pv.mask_pii
                and sens.verdict(c.source.asset_id, c.source.column, stored=stored).sensitive
            ):
                masked.append(full)
    return {"tables": list(project.sources), "columns": cols, "masked_columns": masked}


def model_context(
    g: Gaia, project: Project, cands: dict[str, list[Candidate]], driving: str, edges: list[JoinEdge]
) -> dict[str, Any]:
    aliases = project.aliases()
    privacy = g.cfg.privacy
    sens = Sensitivity(g)
    cols = []
    for t in project.model.columns:
        entries = []
        for c in cands.get(t.name, []):
            s, m = c.source, c.source.meaning or {}
            sensitive = sens.verdict(
                s.asset_id, s.column, stored=s.profile.sensitive if s.profile else None
            ).sensitive
            p = s.profile
            entries.append(
                {
                    "ref": s.ref,
                    "alias_ref": s.alias_ref,
                    "asset": s.asset_id,
                    "business_name": m.get("business_name"),
                    "description": m.get("description"),
                    "semantic_type": m.get("semantic_type"),
                    "data_type": s.data_type,
                    "null_pct": p.null_pct if p else None,
                    "distinct_count": p.distinct_count if p else None,
                    "top_values": prompt_top_values(
                        [v.model_dump() for v in p.top_values[:5]],
                        sensitive_column=sensitive,
                        privacy=privacy,
                    )
                    if p and privacy.send_samples
                    else [],
                    "score": c.score,
                    "evidence": c.evidence,
                }
            )
        cols.append(
            {
                "name": t.name,
                "data_type": t.type,
                "description": t.description,
                "required": t.required,
                "business_key": t.business_key,
                "candidates": entries,
            }
        )
    return {
        "target_entity": project.entity,
        "description": project.model.description,
        "driving_source": driving,
        "hidden_values": HIDDEN_VALUES,
        "sources": [{"asset": a, "alias": aliases[a]} for a in project.sources],
        "join_plan": [
            {
                "left": e.left_asset,
                "right": e.right_asset,
                "condition": e.condition(aliases),
                "only_right_rows_where": e.join_filter,
                "join_type": "left",
                "cardinality": e.cardinality,
                "expected_match_rate": e.match_rate,
            }
            for e in edges
        ],
        "min_candidate_score": g.cfg.mapping.min_candidate_score,
        "transform_types": list(get_args(TransformType)),
        "reference_tables": reference_tables(g),
        "columns": cols,
    }


def reference_tables(g: Gaia) -> list[dict[str, Any]]:
    """Reference tables that already exist, so the model reuses them instead of proposing duplicates."""
    try:
        rows = g.store.select("gaia_ref_tables", {"is_current": True})
    except Exception:  # Mapping tables not migrated yet
        return []
    return [
        {
            "name": r["ref_table_id"],
            "description": r["description"],
            "source_column": f"{r['source_asset']}.{r['source_column']}",
        }
        for r in rows
        if r["status"] != Status.REJECTED.value
    ]


def code_map_table(
    g: Gaia,
    gateway: Gateway,
    project: Project,
    sources: list[SourceColumn],
    t: TargetColumn,
    d: MappingDecision,
    owner: str,
    stats: MapStats,
) -> MappingDecision:
    """A code_map decision needs its reference table: propose it (or new codes for it) from the data."""
    from gaia.services.mapping import refdata

    name = d.ref_table or next(iter(refdata.refs(d.transform_expr)), None)
    src = next((s for s in sources if d.source_refs and s.ref.lower() == d.source_refs[0].lower()), None)
    if not name or src is None:
        return d.model_copy(update={"question_for_owner": "Which column holds the codes to translate?"})
    if src.path:  # its codes aren't counted, so Gaia can't list them
        return d.model_copy(update={"question_for_owner": f"What do the codes in {src.alias_ref} mean?"})
    try:
        row = refdata.ensure_ref_table(
            g,
            gateway,
            name,
            src.asset_id,
            src.column,
            {"name": t.name, "type": t.type, "description": t.description},
            owner,
            project.branch,
        )
    except (BudgetExceeded, AIFailed) as e:
        stats.errors.append(f"{project.name}: reference table {name} not proposed: {e}")
        return d
    if row is None:
        stats.errors.append(
            f"{project.name}: reference table {name} not proposed: {src.ref} is sensitive; add it by hand"
        )
        return d.model_copy(
            update={"question_for_owner": f"{src.column} is sensitive: add its reference table by hand."}
        )
    stats.llm_calls += 1
    rid = refdata.ref_id(name)
    expr = refdata.CODE_MAP.sub(f"CODE_MAP('{rid}',", d.transform_expr or "", count=1)
    return d.model_copy(update={"ref_table": rid if row else None, "transform_expr": expr})


def by_alias(expr: str, sources: list[SourceColumn]) -> str:
    """The expression with each table's full name written as its alias. Models copy ``catalog.schema.table.column``
    from ``source_refs`` into the SQL, which then failed, cost a repair and lost confidence (D-222)."""
    names: dict[tuple[str, ...], str] = {}
    aliases = {s.alias.lower() for s in sources}
    for s in sources:
        c, sch, t = s.asset_id.lower().split(".")
        names[(c, sch, t)] = s.alias
        if sch not in aliases:  # else ``sales.orders.x`` is a field of a column of another source
            names.setdefault((sch, t), s.alias)
    if not names:
        return expr
    word = "|".join(
        r"\.".join(f"`?{re.escape(p)}`?" for p in n) for n in sorted(names, key=len, reverse=True)
    )
    full = re.compile(rf"(?<![\w.`])({word})\.(?=[\w`])", re.I)
    out = []
    # text in quotes stays as it is
    for i, part in enumerate(re.split(r"""('(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*")""", expr)):
        out.append(
            full.sub(lambda m: names[tuple(m[1].replace("`", "").lower().split("."))] + ".", part)
            if i % 2 == 0
            else part
        )
    return "".join(out)


def fill_direct_expr(d: MappingDecision, sources: list[SourceColumn], as_type: str) -> MappingDecision:
    """A copy of one named column needs no expression from the model: write alias.column, cast when it said so."""
    if d.transform_expr:
        d = d.model_copy(update={"transform_expr": by_alias(d.transform_expr, sources)})
    if d.transform_type not in COPIES or d.transform_expr or len(d.source_refs) != 1:
        return d
    src = next((s for s in sources if s.ref.lower() == d.source_refs[0].lower()), None)
    if src is None:
        return d
    copy = f"CAST({src.alias_ref} AS {as_type})" if d.transform_type == "cast" else src.alias_ref
    return d.model_copy(update={"transform_expr": copy})


def validate_sample(
    g: Gaia,
    project: Project,
    driving: str,
    joins: list[dict[str, Any]],
    sources: list[SourceColumn],
    target: TargetColumn,
    expr: str | None,
) -> dict[str, Any]:
    """Does it compile, null rate and result type on a sample of the driving source (spec 10.3 step 5)."""
    if not expr:
        return {"compiled": False, "error": "no expression"}
    alias_asset = asset_by_alias(project)
    try:
        by_alias = source_columns(g, project)
        from gaia.services.business_rules import RuleNotUsable
        from gaia.services.mapping import refdata
        from gaia.services.mapping.codegen import expand_rules

        raw = expr
        try:
            expr = expand_rules(g, project, expr, "mapping", None)
            expr = refdata.expand(g.store, expr, live=True, system=project.branch)
        except (RuleNotUsable, refdata.RefNotUsable) as e:
            raise ExprError(str(e)) from e
        qexpr, used = qualify_expr(expr, by_alias)
        # store CODE_MAP, not its CASE: the stored text keeps its references, in the form that is replaced
        kept = qualify_expr(raw, by_alias, refs=sqlsafe.MAPPING_REFS)[0] if refdata.refs(raw) else qexpr
        needed = {alias_asset[a] for a in used} - {driving}
        path = with_counts(join_path(joins, driving, needed), counted_assets(project, used))
        frm = from_clause(g, project, driving, path, sample_rows=g.cfg.mapping.sample_rows)
    except ExprError as e:
        return {"compiled": False, "error": str(e)}
    sql = (
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN v IS NULL THEN 1 ELSE 0 END) AS nulls, MAX(typeof(v)) AS t "
        f"FROM (SELECT {qexpr} AS v {frm}) x"
    )
    try:
        row = g.engine.sql(sql)[0]
    except Exception as e:
        return {"compiled": False, "error": scrub_error(str(e).splitlines()[0], 300), "expr": qexpr}
    read = read_refs(qexpr, project)
    rows, nulls = int(row["n"] or 0), int(row["nulls"] or 0)
    rtype = str(row["t"] or "void")
    type_ok = rtype == "void" or type_fit(target.type, rtype) == 1.0 or family(target.type) == family(rtype)
    return {
        "compiled": True,
        "expr": kept,
        "reads": read,
        **({"counts_rows": True} if counted_assets(project, used) else {}),
        "sample_rows": rows,
        "null_rate": round(nulls / rows, 4) if rows else 0.0,
        "result_type": rtype,
        "type_ok": type_ok,
        **({} if type_ok else {"cast_fails": _not_converted(g, qexpr, frm, target.type, rows - nulls)}),
        "joins_used": [str(j["right_asset"]) for j in path],
    }


def _not_converted(g: Gaia, sql: str, frm: str, typ: str, filled: int) -> int:
    """How many of the sampled values the code's own cast to the new column's type can't turn into it."""
    try:
        r = g.engine.sql(
            f"SELECT SUM(CASE WHEN v IS NOT NULL AND try_cast(v AS {sql_type(typ)}) IS NULL THEN 1 ELSE 0 END) AS n "
            f"FROM (SELECT {sql} AS v {frm}) x"
        )[0]
    except Exception:  # one type never becomes the other
        return filled
    return int(r["n"] or 0)


def counts_rows(name: str, table: str, keys: list[str]) -> bool:
    """Whether a count's name says nothing but what one row of the table is. late_order_count also says which orders,
    and customer_count on customer_orders names the customers and not the orders: both are asked about."""

    def words(text: str, *off: str) -> list[str]:
        return [w.rstrip("s") for w in re.split(r"[_\W]+", text.lower()) if w and w not in off]

    # the last word is the thing itself. A key of several columns has none that stands for the row
    named = [words(table), *([words(keys[0], "id", "key", "no")] if len(keys) == 1 else [])]
    said = set(words(name, "count", "cnt", "num"))
    return said <= {w for ws in named for w in ws} and any(ws and ws[-1] in said for ws in named)


HOW_MANY = re.compile(
    r"^(?:the_)?(?:total_)?(?:number|num|nbr|nr|no|count|cnt|qty)_(?:of_)?(?P<a>.+)$|^(?P<b>.+)_(?:count|cnt|num|total)$",
    re.I,
)


def _means(word: str, name: str) -> bool:
    """``addresses`` and ``addr``: the same word, or its first letters."""
    a, b = word.lower(), name.lower().rstrip("s")
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def counted_beside(
    g: Gaia, project: Project, driving: str, t: TargetColumn, d: MappingDecision, joins: list[dict[str, Any]]
) -> MappingDecision:
    """``number_of_addresses`` next to a table of addresses: no column holds it, and Gaia can count it. It counts the
    rows the joined table has for the key, also the ones its join leaves out."""
    from gaia.services.mapping.grain import NUMERIC

    m = HOW_MANY.match(t.name)
    if (
        d.transform_type != "unmapped"
        or t.business_key
        or m is None
        or not t.type.lower().startswith(NUMERIC)
    ):
        return d
    thing = re.split(r"[_\W]+", (m.group("a") or m.group("b")).lower())[-1].rstrip("s")
    said = f"{d.question_for_owner or ''} {d.rationale}".lower()
    fits = []
    for j in joins:
        right = str(j["right_asset"])
        table = AssetRef.parse(right).table
        keys = items.loads(j.get("keys_json"), []) or []
        named = any(_means(thing.removesuffix("e"), w) for w in re.split(r"[_\W]+", table) if w)
        if keys and (named or re.search(rf"\bcount\w*\b[^.?]*\b{re.escape(table.lower())}\b", said)):
            fits.append((not named, right, str(keys[0][1])))
    if not fits or len({f[0] for f in fits}) != len(fits):
        return d  # nothing to count, or two tables it could be
    _, asset, key = min(fits)
    alias, table = project.aliases()[asset], AssetRef.parse(asset).table
    return d.model_copy(
        update={
            "source_refs": [f"{asset}.{key}"],
            "transform_type": "derive",
            "transform_expr": f"COALESCE({count_alias(alias)}.{FOUND}, 0)",
            "confidence": 0.8,
            "rationale": f"No column holds this number, so Gaia counts the rows of {table} that belong to each row of "
            f"{project.entity}. Rows the join doesn't use for other columns count too.",
            "question_for_owner": None,
        }
    )


def counted(
    g: Gaia, project: Project, driving: str, t: TargetColumn, d: MappingDecision, keyed: set[str]
) -> MappingDecision:
    """A count has no source column of its own, so a model may answer "nothing fills it" and leave a person with
    an empty form. Gaia drafts the count of the main table's rows instead (D-269): sure when the column is named
    after that table, and with a question when it could be counting something else. ``keyed``: the columns the
    target's business key comes from. A target with one row per row of the main table has nothing to count."""
    from gaia.services.mapping.grain import COUNT_NAME, NUMERIC, coarser, key_repeats, unique_keys

    if (
        d.transform_type != "unmapped"
        or t.business_key
        or not t.type.lower().startswith(NUMERIC)
        or not COUNT_NAME.search(t.name)
    ):
        return d
    on = sorted(table_and_column(r)[1] for r in keyed if table_and_column(r)[0].lower() == driving.lower())
    keys = unique_keys(g, driving)
    if not on or not keys or not coarser(*key_repeats(g, driving, on)):
        return d
    alias, table = project.aliases()[driving], AssetRef.parse(driving).table
    one = colref(alias, keys[0])

    same = counts_rows(t.name, table, keys)
    return d.model_copy(
        update={
            "source_refs": [f"{driving}.{keys[0]}"],
            "transform_type": "derive",
            "transform_expr": f"COUNT(DISTINCT {one})" if len(keys) == 1 else f"COUNT({one})",
            "confidence": 0.85 if same else 0.5,
            "rationale": f"No column holds this count, so Gaia counts the rows of {table} for each row of "
            f"{project.entity}.",
            "question_for_owner": None
            if same
            else f"Gaia would fill {t.name} by counting the rows of {table}. Is that what it counts?",
        }
    )


def named_alike(t: TargetColumn, d: MappingDecision, cands: list[Candidate], driving: str) -> MappingDecision:
    """A column the model found nothing for, while a source has one with its very name: that column is Gaia's
    recommendation, for a person to look at. The main table's own comes first."""
    if d.transform_type != "unmapped":
        return d
    alike = [c.source for c in cands if SAME_NAME_SAID in c.evidence]
    alike = [s for s in alike if s.asset_id == driving] or alike
    if len(alike) != 1:
        return d
    s = alike[0]
    return MappingDecision(
        target_column=t.name,
        source_refs=[s.ref],
        transform_type="direct",
        transform_expr=s.alias_ref,
        rationale=f"{AssetRef.parse(s.asset_id).table} has a column with the same name.",
        confidence=0.7,
        question_for_owner=f"{s.alias_ref} has the same name as {t.name}. Is it the right source?",
    )


def meant_alike(t: TargetColumn, d: MappingDecision, sources: list[SourceColumn]) -> MappingDecision:
    """An amount or a quantity the model found nothing for, while the approved meaning of one source column says it:
    ``total_units`` beside "Number of units of the product on this line". It is a question; when several lines make
    one row, the grouping adds them up."""
    from gaia.services.mapping.grain import NUMERIC

    if d.transform_type != "unmapped" or t.business_key or not t.type.lower().startswith(NUMERIC):
        return d
    wanted = tokens(
        re.sub(r"(?<![a-z])(total|sum|tot|overall)(?![a-z])", " ", t.name.lower().replace("_", " "))
    )
    fits = [
        s
        for s in sources
        if wanted
        and (s.meaning or {}).get("status") in KEEP
        and (s.meaning or {}).get("semantic_type") in ("quantity", "amount")
        and s.data_type.lower().startswith(NUMERIC)
        and wanted <= tokens(s.text.replace("_", " "))
    ]
    if len(fits) != 1:
        return d
    s = fits[0]
    said = str((s.meaning or {}).get("description") or s.label).strip().rstrip(".")
    return MappingDecision(
        target_column=t.name,
        source_refs=[s.ref],
        transform_type="direct",
        transform_expr=s.alias_ref,
        rationale=f"The approved meaning of {s.alias_ref} is “{said}”.",
        confidence=0.6,
        question_for_owner=f"{s.alias_ref} means “{said}”. Is it the right source for {t.name}?",
    )


def settled(d: MappingDecision, val: dict[str, Any], sources: list[SourceColumn]) -> MappingDecision:
    """The decision with the sources its SQL really reads (``reads``). Naming one column and copying another is
    left for a person: nothing says which of the two the model meant."""
    read = val.pop("reads", None)
    counts = val.pop("counts_rows", False)
    if not val.get("compiled") or read is None or counts:
        return d
    if not read:  # 'orders.memo' in quotes is a text, the same in every row
        if d.source_refs and d.transform_type != "constant":
            val["not_read"] = {"named": d.source_refs, "read": []}
        return d
    refs, unread = settle(d.source_refs, read, {s.ref for s in sources})
    if unread and (d.transform_type in COPIES or len(unread) == len(d.source_refs)):
        val["not_read"] = {"named": unread, "read": [r for r in refs if r not in unread]}
    return d.model_copy(update={"source_refs": refs})


def _short(refs: list[str]) -> str:
    return ", ".join(".".join(parts_of(r)[2:]) for r in refs)


_DATE_WORDS = {"date", "day", "dt", "time", "timestamp", "ts", "datetime", "at", "on"}
_CHANGED = {
    "load",
    "loaded",
    "ingest",
    "ingested",
    "updated",
    "modified",
    "changed",
    "created",
    "etl",
    "sync",
}


def _other_dates(t: TargetColumn, d: MappingDecision, cands: list[Candidate]) -> str | None:
    """A date taken from one of several dates of a table, when neither its name nor what it means says it is the one
    asked for: "sale_date" from an invoice date, beside the date the order was closed."""
    asked = set(name_words(t.name)) - _DATE_WORDS
    if t.type not in ("date", "timestamp") or not asked or len(d.source_refs) != 1:
        return None
    took = next((c.source for c in cands if c.source.ref == d.source_refs[0]), None)
    if took is None or took.path or not took.data_type.lower().startswith(("date", "timestamp")):
        return None
    if asked & {*name_words(took.column), *name_words(took.label)}:
        return None
    others = [
        c.source
        for c in cands
        if c.source.asset_id == took.asset_id
        and c.source.ref != took.ref
        and not c.source.path
        and c.source.data_type.lower().startswith(("date", "timestamp"))
        and not _CHANGED & {*name_words(c.source.column), *name_words(c.source.label)}
    ]
    if not others:
        return None

    def said(s: Any) -> str:
        return s.column if s.label == s.column else f"{s.column} ({s.label})"

    table = AssetRef.parse(took.asset_id).table
    return (
        f"{table} has more than one date: {', '.join(said(s) for s in (took, *others[:3]))}. "
        f"The draft uses {took.column}. Is that the right one for {t.name}?"
    )


def doubt(t: TargetColumn, d: MappingDecision, val: dict[str, Any], cands: list[Candidate]) -> str | None:
    """What the model's answer leaves open, however sure it says it is. The sample and the SQL say so, not the
    model, so this holds for any model (D-215)."""
    if d.transform_type == "unmapped" or not d.source_refs:
        same = [c.source for c in cands if name_words(c.source.label) == name_words(t.name)]
        return (
            f"The source has {_short([same[0].ref])}, and nothing is mapped to {t.name}. Leave it empty?"
            if same and not t.required
            else None
        )
    if not val.get("compiled"):
        return None
    off = val.get("not_read")
    if off and not off["read"]:
        return (
            f"The draft names {_short(off['named'])} as the source of {t.name}, but its SQL reads no column, so "
            "every row would get the same value. Is that right?"
        )
    if off:
        return (
            f"The draft names {_short(off['named'])} as the source of {t.name}, but its SQL reads "
            f"{_short(off['read'])}. Which one is right?"
        )
    kind = str(val.get("result_type") or "")
    if kind.startswith(("struct", "array", "map")) and not t.type.lower().startswith(kind.split("<")[0]):
        return (
            f"This would put a whole {'list' if kind.startswith('array') else 'group of fields'} into {t.name}, "
            f"which is {t.type}. Which part of it belongs there?"
        )
    if val.get("sample_rows") and val.get("null_rate") == 1.0:
        return f"{t.name} would be empty in all {val['sample_rows']:,} rows Gaia tried. Is this the right source?"
    if val.get("one_of_many"):
        return str(val["one_of_many"])
    if val.get("blank_amounts"):
        return str(val["blank_amounts"])
    if dates := _other_dates(t, d, cands):
        return dates
    if t.required and val.get("sample_rows") and float(val.get("null_rate") or 0) >= 0.2:
        return (
            f"{t.name} is required, and it would be empty in {val['null_rate']:.0%} of the rows Gaia tried. "
            "What should those rows get?"
        )
    return None


def _evidence(d: MappingDecision, cands: list[Candidate], val: dict[str, Any]) -> list[str]:
    ev: list[str] = []
    top = next((c for c in cands if c.source.ref in d.source_refs), None)
    if top:
        ev += top.evidence[:2]
        ev.append(f"candidate score {top.score:.2f} (rank {cands.index(top) + 1} of {len(cands)})")
    if val.get("compiled"):
        ev.append(
            f"sample of {val['sample_rows']:,} rows: {val['null_rate']:.1%} null, type {val['result_type']}"
            + ("" if val["type_ok"] else " (needs a cast)")
        )
    elif d.transform_type != "unmapped":
        ev.append(f"expression does not run: {val.get('error')}")
    if first := val.get("repaired_from"):
        ev.append(f"repaired: the first expression, {first['transform_expr']}, failed ({first['error']})")
    if len(ev) < 2:
        ev.append(f"model: {d.rationale}")
    return ev[:5]


def write_mapping(
    g: Gaia,
    project: Project,
    t: TargetColumn,
    d: MappingDecision,
    val: dict[str, Any],
    cands: list[Candidate],
    owner: str,
    proposed_by: str,
    stats: MapStats,
) -> None:
    mid = mapping_id(project.item_prefix, t.name)
    cur = items.get_current(g.store, "mapping", mid)
    if cur is not None and cur["status"] in KEEP:
        stats.mappings_kept += 1
        return
    rv = g.cfg.review
    conf = d.confidence
    question = d.question_for_owner
    unmapped = d.transform_type == "unmapped" or not d.source_refs
    if not unmapped and not val.get("compiled"):
        stats.invalid_expressions += 1
        conf = min(conf, 0.4)
        question = (
            question
            or f"The proposed expression doesn't run ({val.get('error')}). How should {t.name} be filled?"
        )
    if unmapped:
        stats.unmapped += 1
        if t.required:
            stats.blockers.append(f"{project.entity}.{t.name}")
            question = question or f"No source column fits required column {t.name}. Where does it come from?"
            conf = min(conf, 0.3)
    ask = doubt(t, d, val, cands)
    if ask or unmapped or val.get("type_ok") is False:
        # below "approve all" wherever an admin has set it: a person looks at it
        conf = min(conf, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    if ask:
        question = f"{question} {ask}" if question else ask
    alts: list[float] = []  # the model's question covers close calls; candidate scores aren't confidences
    routing = route_proposal(
        conf,
        alts if not unmapped else [],
        question,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )
    status = routing.status
    role = routing.assigned_role
    if unmapped and t.required:  # a blocker always goes to a person who knows the data
        status, role = Status.NEEDS_OWNER, Role.OWNER
    row = {
        "mapping_id": mid,
        "branch_id": project.item_prefix if project.branch else None,
        "project_id": project.project_id,
        "target_entity": project.entity,
        "target_column": t.name,
        "source_refs_json": items.dumps(d.source_refs),
        "transform_type": d.transform_type,
        "transform_expr": val.get("expr") or d.transform_expr,
        "ref_table_id": d.ref_table if d.transform_type == "code_map" else None,
        "question_for_owner": question,
        "sample_null_rate": val.get("null_rate"),
        "sample_type_ok": val.get("type_ok"),
        "validation_json": items.dumps({**val, "blocker": bool(unmapped and t.required)}),
        "status": status.value,
        "confidence": round(conf, 3),
        "evidence_json": items.dumps(_evidence(d, cands, val)),
        "rationale": d.rationale,
        "proposed_by": proposed_by,
        "proposed_at": items.now(),
        "assigned_role": role.value,
        "assigned_to": owner if role == Role.OWNER else None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    with items.decision_stands(f"mapping {mid}"):
        items.add_version(
            g.store, "mapping", cur, row, actor=proposed_by, actor_type=ActorType.AI, action="propose:ai"
        )
    stats.mappings_proposed += 1


@ai_lineage.scoped
def write_attempt(
    g: Gaia,
    project: Project,
    t: TargetColumn,
    a: Attempt,
    cands: list[Candidate],
    owner: str,
    stats: MapStats,
) -> None:
    """Write a column's mapping under the AI call that produced it. One Gaia couldn't repair asks the owner."""
    ai_lineage.adopt(a.call)
    d = a.decision
    if a.broken and len(a.tried) > 1:
        a.val["tried"] = a.tried
    if a.broken and not d.question_for_owner:
        d = d.model_copy(
            update={
                "question_for_owner": a.gave_up
                or f"Gaia tried {len(a.tried)} ways to fill {t.name} and none ran "
                f"(last error: {a.tried[-1]['error'] if a.tried else a.val.get('error')}). "
                "How should it be filled?"
            }
        )
    write_mapping(g, project, t, d, a.val, cands, owner, a.proposed_by, stats)


def _mark_all(g: Gaia, project: Project, status: Status, reason: str, stats: MapStats) -> None:
    for t in project.model.columns:
        mid = mapping_id(project.item_prefix, t.name)
        cur = items.get_current(g.store, "mapping", mid)
        if cur is not None and (cur["status"] in KEEP or cur["status"] == status.value):
            continue
        row = {
            "mapping_id": mid,
            "branch_id": project.item_prefix if project.branch else None,
            "project_id": project.project_id,
            "target_entity": project.entity,
            "target_column": t.name,
            "source_refs_json": "[]",
            "transform_type": None,
            "transform_expr": None,
            "question_for_owner": None,
            "sample_null_rate": None,
            "sample_type_ok": None,
            "validation_json": None,
            "status": status.value,
            "confidence": 0.0,
            "evidence_json": "[]",
            "rationale": reason,
            "proposed_by": "gaia:map-propose",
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
        with items.decision_stands(f"mapping {mid}"):
            items.add_version(
                g.store,
                "mapping",
                cur,
                row,
                actor="gaia:map-propose",
                actor_type=ActorType.SERVICE,
                action=f"mark:{status.value}",
            )
        if status == Status.PENDING_AI:
            stats.pending_ai += 1
        else:
            stats.ai_failed += 1


def propose_project(
    g: Gaia, gateway: Gateway, project: Project, stats: MapStats, run_id: str | None = None
) -> None:
    from gaia.services.mapping import conditions, impact

    stats.projects += 1
    drop_left_columns(g, project, "gaia:map-propose")
    if (found := impact.detect(g, project)) is not None:
        stats.reopened += impact.apply(g, project, found)
        stats.schema_changed.append(project.name)
    stats.sources_inferred += ensure_meanings(g, project, run_id)
    sources = load_sources(g, project)
    cands = retrieve(g, gateway, project, sources)
    from gaia.services.mapping.union import propose_union, union_systems

    systems = union_systems(g, project, cands)
    if systems and project.model.one_row_per:
        raise ExprError(
            f"{' and '.join(sorted(systems))} each hold {project.entity}, and a list can be made into rows for one "
            "system at a time. Make a target for each system, then combine them"
        )
    if len(systems) > 1:
        propose_union(g, gateway, project, systems, stats, run_id)
    else:
        propose_branch(g, gateway, project, stats, cands, sources)
    try:
        conditions.follow_up(g, gateway, project, stats)
    except Exception as e:
        not_done(stats, project, "the conditions in the purpose were not checked", e)
    try:
        impact.record(g, project)
    except Exception as e:
        not_done(stats, project, "the sources' columns were not noted, so a change in them isn't seen", e)


@ai_lineage.scoped
def propose_branch(
    g: Gaia,
    gateway: Gateway,
    project: Project,
    stats: MapStats,
    cands: dict[str, list[Candidate]] | None = None,
    sources: list[SourceColumn] | None = None,
    *,
    shape: bool = True,
) -> str | None:
    """Joins, mappings, filters and grain for one branch. Returns its driving source, or None if the model
    failed."""
    if sources is None or cands is None:
        sources = load_sources(g, project)
        cands = retrieve(g, gateway, project, sources)
    rows = list_rows(g, project)
    driving = (
        rows.asset_id
        if rows
        else branch_list(g, project) or driving_source(project, cands, candidate_edges(g, project))
    )
    owner = reviewer_for(g, driving)
    before = None
    try:
        before = affected.plan_now(g, project) if affected.approved_over_rows(g, project) else None
    except Exception as e:
        not_done(stats, project, "what is approved already was not compared with the new joins", e)
    edges: list[JoinEdge] = []
    try:
        edges, unjoined = plan(g, project, driving)
        was = main_so_far(g, project)
        if unjoined and was and was != driving and not rows and not branch_list(g, project):
            # a table that joins to nothing is a worse start than the one whose joins reach the others
            kept, still = plan(g, project, was)
            if len(still) < len(unjoined):
                driving, edges, unjoined = was, kept, still
                owner = reviewer_for(g, driving)
        collapse_join_keys(cands, edges, driving)
        edges = fix_edges(g, gateway, project, edges, stats)
        stats.unjoined += unjoined
        drop_unplanned(g, project, write_joins(g, project, edges, owner, stats), unjoined)
    except Exception as e:  # the columns of a table that isn't joined say so
        not_done(stats, project, "not every join was worked out", e)
    joins = current_joins(g, project)
    try:
        resp = gateway.complete_json(
            PURPOSE,
            render(
                PURPOSE,
                model_context(g, project, cands, driving, edges),
                manifest_extra=sent_manifest(g, project, cands),
            ),
            MappingsResponse,
        )
        stats.llm_calls += 1
        ai_lineage.adopt(getattr(gateway, "last_call", None))
    except BudgetExceeded as e:
        _mark_all(g, project, Status.PENDING_AI, str(e), stats)
        stats.errors.append(f"{project.name}: {e}")
        return None
    except AIFailed as e:
        _mark_all(g, project, Status.AI_FAILED, str(e), stats)
        stats.errors.append(f"{project.name}: {e}")
        return None
    decisions: dict[str, MappingDecision] = {}
    for d in resp.mappings:
        first = decisions.setdefault(d.target_column.lower(), d)
        if (first.source_refs, first.transform_expr) != (d.source_refs, d.transform_expr):
            decisions[d.target_column.lower()] = first.model_copy(
                update={
                    "confidence": min(first.confidence, d.confidence, 0.5),
                    "question_for_owner": f"There were two different drafts for {first.target_column}: "
                    f"{first.transform_expr or 'nothing'} and {d.transform_expr or 'nothing'}. Which is right?",
                }
            )
    proposed_by = f"ai:{g.llm_backend.name}:{PURPOSE}.v{REGISTRY[PURPOSE][0]}"
    known_refs = {s.ref for s in sources}
    call = getattr(gateway, "last_call", None)

    def run(name: str, d: MappingDecision) -> tuple[MappingDecision, dict[str, Any]]:
        t = targets[name]
        d = fill_direct_expr(d, sources, t.type)
        if d.transform_type == "unmapped":
            return d, {}
        try:
            val = validate_sample(g, project, driving, joins, sources, t, d.transform_expr)
            if val.get("compiled") and (got := blanks.fill(d.transform_expr or "", sources)):
                val["blank_amounts"] = blanks.asks(t.name, *got)
            return settled(d, val, sources), val
        except Exception as e:
            log.warning("trying %s failed", t.name, exc_info=e)
            return d, {"compiled": False, "error": said_error(e)}

    targets = {t.name.lower(): t for t in project.model.columns}
    keyed = {
        r
        for t in project.model.business_keys
        if t.name.lower() in decisions
        for r in decisions[t.name.lower()].source_refs
    }
    attempts: dict[str, Attempt] = {}
    for t in project.model.columns:
        d = decisions.get(t.name.lower()) or MappingDecision(
            target_column=t.name,
            transform_type="unmapped",
            rationale="The model skipped this column.",
            confidence=0.0,
        )
        refs, bad = canonical(d.source_refs, known_refs)
        d = d.model_copy(update={"source_refs": refs}) if not bad else d
        if bad:  # never accept invented columns
            d = MappingDecision(
                target_column=t.name,
                transform_type="unmapped",
                confidence=0.0,
                rationale=f"Model referred to unknown columns {bad}.",
            )
        try:
            d = counted(g, project, driving, t, counted_beside(g, project, driving, t, d, joins), keyed)
            d = named_alike(t, d, cands.get(t.name, []), driving)
            d = meant_alike(t, d, sources)
            d = fill_direct_expr(d, sources, t.type)
            if d.transform_type == "code_map":
                d = code_map_table(g, gateway, project, sources, t, d, owner, stats)
        except Exception as e:
            log.warning("the source of %s was not worked out", t.name, exc_info=e)
            asks = (
                f"Gaia couldn't finish its look for the source of {t.name}, because reading the data failed "
                f"({said_error(e)}). Where does it come from?"
            )
            d = d.model_copy(update={"question_for_owner": asks, "confidence": min(d.confidence, 0.4)})
        d, val = run(t.name.lower(), d)
        attempts[t.name.lower()] = Attempt(d, val, proposed_by, call)

    def fix_context(names: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
        some = {t.name: cands.get(t.name, []) for t in project.model.columns if t.name.lower() in names}
        ctx = model_context(g, project, some, driving, edges)
        ctx["columns"] = [c for c in ctx["columns"] if c["name"] in some]
        return ctx, sent_manifest(g, project, some)

    decided = {
        k
        for k, t in targets.items()
        if (cur := items.get_current(g.store, "mapping", mapping_id(project.item_prefix, t.name)))
        and cur["status"] in KEEP
    }
    open_ = {k: a for k, a in attempts.items() if k not in decided}
    repair(gateway, g.llm_backend.name, open_, fix_context, known_refs, run, stats)
    picks.settle(g, project, driving, joins, attempts, decided, source_columns(g, project))
    if before is not None:

        def count_again(name: str, d: MappingDecision) -> Attempt:
            return Attempt(*run(name, d), "rule:join-plan")

        try:
            _counts_other_rows(g, project, driving, joins, before, attempts, targets, count_again)
        except Exception as e:
            not_done(stats, project, "what is approved already was not compared with the new joins", e)
    for k, a in attempts.items():
        t = targets[k]
        write_attempt(g, project, t, a, cands.get(t.name, []), owner, stats)
    if shape:
        shape_rows(g, gateway, project, driving, owner, stats)
    return driving


def _counts_other_rows(
    g: Gaia,
    project: Project,
    driving: str,
    joins: list[dict[str, Any]],
    before: affected.Plan,
    attempts: dict[str, Attempt],
    targets: dict[str, TargetColumn],
    count_again: Callable[[str, MappingDecision], Attempt],
) -> None:
    """Approved counts and totals that the new joins give another meaning. Each is asked about again, with SQL that
    keeps its approved numbers when there is one, and each new join says it before anyone approves it."""
    key_sql, _ = picks.key_of(project, driving, joins, attempts)
    after = affected.Plan(driving, joins, list(key_sql.values()), before.filters) if key_sql else None
    found = affected.changed(g, project, before, after)
    if not found or after is None:
        return
    for name, (c, row, sql) in found.items():
        t, first = targets[name], attempts[name].decision
        nothing = MappingDecision(
            target_column=t.name, transform_type="unmapped", rationale="", confidence=0.0
        )
        tries = [first, counted_beside(g, project, driving, t, nothing, joins)]
        keeps = None
        for d in tries:
            if d.transform_type == "unmapped" or not d.transform_expr:
                continue
            a = count_again(name, d)
            new = str(a.val.get("expr") or "")
            if a.val.get("compiled") and affected.compare(g, project, before, after, sql, new)[0] == 0:
                keeps = a
                break
        a = keeps or count_again(
            name,
            first.model_copy(
                update={
                    "source_refs": items.loads(row.get("source_refs_json"), []) or first.source_refs,
                    "transform_type": "derive",
                    "transform_expr": sql,
                }
            ),
        )
        what = (
            f"the approved SQL would give another value in {c.differ:,} of {c.total:,} rows of {project.entity}"
            if c.differ is not None
            else "the approved SQL can't be worked out any more"
        )
        a.decision = a.decision.model_copy(
            update={
                "confidence": 0.8 if keeps else 0.4,
                "rationale": "Gaia now starts from other rows or joins them another way, so what was approved here "
                "would mean something else.",
                "question_for_owner": f"You approved {t.name}, and the new joins change its rows: {what}. "
                + (
                    "Gaia recommends this SQL instead, which keeps the numbers you approved. Is that what you want?"
                    if keeps
                    else f"What should {t.name} hold now?"
                ),
            }
        )
        attempts[name] = a
        affected.reopen(g, row)
    for j in joins:
        if j["status"] in items.WAITING:
            affected.put_on_join(g, project, j, [c for c, _, _ in found.values()], asked=True)


def shape_rows(
    g: Gaia, gateway: Gateway, project: Project, driving: str, owner: str, stats: MapStats
) -> None:
    """Row filters, then grain and aggregation (spec 10.8 #2, #4, #7). A model failure here leaves the
    mappings in place and is reported."""
    from gaia.services.mapping.filters import propose_filters
    from gaia.services.mapping.grain import LIVE, aggregation_id, propose_grain

    try:
        stats.filters_proposed += len(propose_filters(g, gateway, project, owner, stats, driving))
    except Exception as e:
        not_done(stats, project, "filters were not proposed", e)
    try:
        if propose_grain(g, gateway, project, driving, owner, stats) is not None:
            stats.grain_mismatches.append(project.name)
    except Exception as e:
        not_done(stats, project, "how the rows are grouped was not proposed", e)
    try:
        grouped = items.get_current(g.store, "map_aggregation", aggregation_id(project))
        if copies.counts_twice(project, grouped is not None and grouped["status"] in LIVE):
            stats.filters_proposed += copies.ask(g, project, driving) is not None
    except Exception as e:
        not_done(stats, project, "repeated rows were not looked for", e)


def propose(g: Gaia, projects: list[str] | None = None, *, run_id: str | None = None) -> MapStats:
    gateway = g.gateway(run_id=run_id, module="mapping")
    stats = MapStats()
    todo = [load_project(g, p) for p in projects] if projects else list_projects(g)
    for p in todo:
        try:
            propose_project(g, gateway, p, stats, run_id)
        except Exception as e:
            log.exception("mapping proposal failed for %s", p.name)
            stats.errors.append(f"{p.name}: {e if isinstance(e, ValueError) else said_error(e)}")
    return stats


def mapped_asset(ref: str) -> str:
    return ".".join(ref.split(".")[:3])
