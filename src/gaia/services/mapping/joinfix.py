"""Gaia tries to fix a join that multiplies rows before a person sees it (D-160).

The engine measures candidate fixes, the model picks one from what the columns and the target mean (or writes
its own filter), and the engine measures that too. A fix is only used when the left join then keeps exactly
the left table's rows. A person still approves the join; only a join nothing fixes reaches them blocked."""

from __future__ import annotations

import logging
from typing import Any

from gaia.domain.contracts import JoinFixResponse
from gaia.domain.enums import Status
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.joins import (
    KEEP,
    AppliedFix,
    JoinEdge,
    _edge_from_row,
    _over_r,
    _side_unique,
    _tables,
    both,
    join_id,
    measure_edge,
    write_joins,
)
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import ExprError, checked, qualify_expr
from gaia.services.masking import Sensitivity, mask_value
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import _q

log = logging.getLogger(__name__)
PURPOSE = "join_fix"
MAX_TRIES = 3
KEEPS_MATCHES = 0.99  # a fix that loses more matches than this is never chosen without the model
MAX_CONFIDENCE = 0.85  # which rows to keep is a business choice: never in "approve all confident"
RULE_CONFIDENCE = 0.6


def identical_repeats(g: Gaia, e: JoinEdge, aliases: dict[str, str] | None = None) -> bool:
    """The right table's repeated rows are exact copies, so keeping one per key loses nothing."""
    keys = [rc for _, rc in e.keys]
    cols = ", ".join(_q(c) for c in keys)
    where = " AND ".join(f"{_q(c)} IS NOT NULL" for c in keys)
    rt = _tables(g, e)[1]
    try:
        if own := _over_r(e, e.own_filter, aliases):
            where += f" AND ({checked(own, 'join filter')})"
        row = g.engine.sql(
            f"SELECT (SELECT COUNT(*) FROM (SELECT DISTINCT * FROM {rt} r WHERE {where})) AS d, "
            f"(SELECT COUNT(*) FROM (SELECT DISTINCT {cols} FROM {rt} r WHERE {where})) AS k"
        )[0]
    except Exception:  # a column type that can't be compared (map, variant)
        return False
    return int(row["d"] or 0) == int(row["k"] or 0)


def _measured(
    g: Gaia, e: JoinEdge, aliases: dict[str, str], *, sql: str | None, dedupe: bool, order_by: str | None
) -> JoinEdge:
    """A copy of the edge with the fix in place, measured. What a person let it join stays."""
    t = JoinEdge(
        e.left_asset,
        e.left_column,
        e.right_asset,
        e.right_column,
        e.query_count,
        list(e.evidence),
        extra_keys=list(e.extra_keys),
        join_filter=both(e.own_filter, sql),
        own_filter=e.own_filter,
        left_sql=e.left_sql,
    )
    measure_edge(g, t, aliases, composite=False, dedupe=dedupe, fixes=False)
    if not t.fan_out:  # each left row now meets at most one right row
        left_unique = _side_unique(g, t, t.keys, 0)
        t.cardinality = "one_to_one" if left_unique else "many_to_one"
    t.applied = "dedupe" if dedupe else "filter"
    t.order_by = order_by
    return t


def _context(
    g: Gaia,
    project: Project,
    e: JoinEdge,
    options: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
    tried: list[dict[str, str]],
) -> dict[str, Any]:
    aliases = project.aliases()
    meanings = source_meanings(g, e.right_asset)
    sens = Sensitivity(g)
    cols = []
    for c, typ in (SchemaCache(g).columns(e.right_asset) or {}).items():
        m = meanings.get(c.lower()) or {}
        cols.append(
            {
                "name": c,
                "data_type": str(typ),
                "business_name": m.get("business_name"),
                "description": m.get("description"),
                "can_filter": not sens.verdict(e.right_asset, c).sensitive,
            }
        )
    return {
        "target": {
            "name": project.entity,
            "description": project.model.description,
            "grain": project.model.grain,
            "columns": [{"name": c.name, "description": c.description} for c in project.model.columns],
        },
        "join": {
            "left_asset": e.left_asset,
            "right_asset": e.right_asset,
            "right_alias": aliases[e.right_asset],
            "condition": e.condition(aliases),
            "left_rows": e.left_rows,
            "rows_after_join": e.left_join_rows,
            "left_rows_matched": e.matched_rows,
        },
        "right_table": {"asset": e.right_asset, "columns": cols},
        "options": [
            {
                "id": o["id"],
                "what_it_does": o["summary"],
                "left_rows_matched": o["matched_rows"],
                "match_rate": o["match_rate"],
            }
            for o in options
        ],
        "rejected_before": rejected,
        "already_tried": tried,
    }


def _by_rule(e: JoinEdge, options: list[dict[str, Any]], rejected: set[str]) -> dict[str, Any] | None:
    """Without the model: exact copies, then a filter that loses no matches, then the newest row."""
    ok = [
        o
        for o in options
        if o["matched_rows"] >= e.matched_rows * KEEPS_MATCHES and o["summary"] not in rejected
    ]
    for kind in ("dedupe", "filter", "latest"):
        found = next((o for o in ok if o["kind"] == kind), None)
        if found:
            return found
    return None


def try_fix(
    g: Gaia,
    gateway: Gateway,
    project: Project,
    e: JoinEdge,
    stats: Any = None,
    rejected: list[dict[str, Any]] | None = None,
) -> JoinEdge:
    """The edge with a fix that stops it multiplying rows, or the same edge with what was tried on it."""
    aliases = project.aliases()
    rejected = rejected or []
    safe = identical_repeats(g, e, aliases)
    # keeping an arbitrary row per key is only a fix when the rows are copies; people can still pick it
    options = [o for o in e.fixes if o["kind"] in ("filter", "latest") or (o["kind"] == "dedupe" and safe)]
    tried: list[dict[str, str]] = []
    why = ""

    def use(o: dict[str, Any], fix: AppliedFix) -> JoinEdge | None:
        t = _measured(
            g,
            e,
            aliases,
            sql=o.get("sql"),
            dedupe=o["kind"] in ("dedupe", "latest"),
            order_by=o.get("order_by"),
        )
        if t.fan_out:
            tried.append(
                {
                    "fix": str(o["summary"]),
                    "result": f"still multiplies rows: {t.left_rows:,} become {t.left_join_rows:,}",
                }
            )
            return None
        t.fixes = e.fixes
        lost = e.matched_rows - t.matched_rows
        fix.summary = str(o["summary"])
        fix.rows_before = e.left_join_rows
        fix.copies = safe and o["kind"] == "dedupe"
        if lost > 0:
            fix.lost_matches = lost
            if t.matched_rows < e.matched_rows * KEEPS_MATCHES:
                fix.confidence = min(fix.confidence, RULE_CONFIDENCE)
        t.fix = fix
        return t

    pv = g.cfg.privacy
    shown = [
        o for o in options if mask_value(o.get("value"), sensitive_column=False, privacy=pv) == o.get("value")
    ]
    if pv.send_samples:  # the options carry column values, so without samples only the rule below chooses
        alias = aliases[e.right_asset]
        columns = set((SchemaCache(g).columns(e.right_asset) or {}).keys())
        sens = Sensitivity(g)
        for _ in range(MAX_TRIES):
            try:
                resp = gateway.complete_json(
                    PURPOSE, render(PURPOSE, _context(g, project, e, shown, rejected, tried)), JoinFixResponse
                )
            except (AIFailed, BudgetExceeded) as ex:
                log.info("join fix: model unavailable, using the measured fixes: %s", scrub_error(str(ex)))
                break
            if stats is not None:
                stats.llm_calls += 1
            if resp.choice == "none":
                why = resp.rationale
                break
            if resp.choice == "option":
                o = next((x for x in shown if x["id"] == resp.option_id), None)
                if o is None:
                    tried.append({"fix": str(resp.option_id), "result": "not one of the options"})
                    continue
            else:
                sql = (resp.filter_sql or "").strip()
                try:
                    q, _used = qualify_expr(sql, {alias: columns})
                    raw = [c for c in columns if sens.verdict(e.right_asset, c).sensitive and _mentions(q, c)]
                    if raw:
                        raise ExprError(f"{', '.join(sorted(raw))} is sensitive and can't be filtered on")
                except ExprError as ex:
                    tried.append({"fix": sql, "result": scrub_error(str(ex), 200)})
                    continue
                o = {"kind": "filter", "sql": q, "summary": f"Only join {alias} rows where {q}"}
            fix = AppliedFix(
                by=f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
                rationale=resp.rationale,
                confidence=min(resp.confidence, MAX_CONFIDENCE),
                call=getattr(gateway, "last_call", None),
            )
            try:
                done = use(o, fix)
            except Exception as ex:  # the filter doesn't run on the data
                tried.append({"fix": str(o["summary"]), "result": scrub_error(str(ex).splitlines()[0], 200)})
                continue
            if done is not None:
                return done
    if not why:  # the model had no answer; when it said no option is right, its reason stands
        o = _by_rule(e, options, {str(r["fix"]) for r in rejected})
        if o is not None:
            fix = AppliedFix(
                by="rule:join-fix",
                rationale="This fix loses no matches. Gaia chose it from the row counts alone, so check it "
                "keeps the rows you want.",
                confidence=RULE_CONFIDENCE,
            )
            if (done := use(o, fix)) is not None:
                return done
    e.unfixed = why or "No filter or newest-row rule makes each key match once."
    e.tried = tried
    return e


def _mentions(sql: str, column: str) -> bool:
    import sqlglot
    from sqlglot import exp

    return any(
        c.name.lower() == column.lower() for c in sqlglot.parse_one(sql, read="spark").find_all(exp.Column)
    )


def _rejections(g: Gaia, jid: str) -> list[dict[str, Any]]:
    """Fixes a person already rejected for this join, with why."""
    out = []
    for r in items.history(g.store, "map_join", jid):
        fix = items.loads(r.get("fix_json"), {}) or {}
        if r["status"] == Status.REJECTED.value and fix.get("summary"):
            out.append({"fix": str(fix["summary"]), "reason": str(r.get("review_note") or "")})
    return out


def fix_edges(
    g: Gaia, gateway: Gateway, project: Project, edges: list[JoinEdge], stats: Any
) -> list[JoinEdge]:
    """Every planned join that multiplies rows, fixed where Gaia can. Joins a person decided or changed, and
    joins Gaia already fixed, are left as they are."""
    out = []
    for e in edges:
        jid = join_id(project.project_id, e.left_asset, e.right_asset)
        cur = items.get_current(g.store, "map_join", jid) if e.fan_out else None
        settled = cur is not None and (
            cur["status"] in KEEP
            or (
                cur["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
                and cur["condition_sql"] == e.condition(project.aliases())
                and (not cur.get("fan_out") or str(cur["proposed_by"]).startswith("user:"))
            )
        )
        if e.fan_out and not settled:
            e = try_fix(g, gateway, project, e, stats, _rejections(g, jid))
        out.append(e)
    return out


def fix_join(g: Gaia, project: Project, jid: str) -> dict[str, Any]:
    """Try to fix one waiting join now (the button on a blocked join). Raises with what was tried."""
    cur = items.get_current(g.store, "map_join", jid)
    if cur is None:
        raise ValueError(f"No join {jid}.")
    if cur["status"] not in (Status.PROPOSED.value, Status.NEEDS_OWNER.value) or not cur.get("fan_out"):
        raise ValueError("This join doesn't need a fix.")
    e = _edge_from_row(cur)
    e.join_filter = e.own_filter  # an earlier fix goes, the filter a person wrote stays
    measure_edge(g, e, project.aliases(), composite=False)
    if e.fan_out:
        e = try_fix(g, g.gateway(run_id=None, module="mapping"), project, e, rejected=_rejections(g, jid))
    if e.fan_out:
        raise ValueError(f"Gaia couldn't fix this join. {e.unfixed}")
    e.join_type = str(cur["join_type"])
    owner = reviewer_for(g, e.left_asset)
    return write_joins(g, project, [e], owner, None, replace=True)[0]
