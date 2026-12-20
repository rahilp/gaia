"""Row filters (spec 10.8 #4): which source rows are in scope. Profiling finds candidates, the model words
them, the engine measures each one, people approve."""

from __future__ import annotations

import re
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import RowFiltersResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import route_proposal
from gaia.llm.gateway import Gateway
from gaia.llm.templates import render, versioned
from gaia.services import business_rules, items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.masking import Sensitivity, mask_value
from gaia.services.profiling import _q

PURPOSE = "row_filters"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
FLAG_NAME = re.compile(r"(TEST|DEL(ETED)?|PURGED?|VOID(ED)?|DUMMY)", re.I)
TEST_VALUE = re.compile(r"\bTEST\b|\bDUMMY\b|\bDO NOT USE\b", re.I)
MAX_SHARE = 0.5  # a filter that drops more than half the rows is a scope question, not a cleanup


def filter_id(project: Project, asset_id: str, n: int) -> str:
    return f"{project.project_id}:{asset_id.lower()}:filter{n}"


def observations(g: Gaia, project: Project) -> list[dict[str, Any]]:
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
            if FLAG_NAME.search(col):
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
                            "kind": "flag",
                            "rows_total": total,
                            "values": [{"value": v["v"], "rows": int(v["n"])} for v in vals],
                        }
                    )
                continue
            hit = g.engine.sql(
                f"SELECT COUNT(*) AS n, MIN({_q(col)}) AS example FROM {t} "
                f"WHERE UPPER({_q(col)}) RLIKE '\\\\bTEST\\\\b|\\\\bDUMMY\\\\b'"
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
                        "example": mask_value(  # stored as evidence and sent to the model (D-119)
                            None if hit["example"] is None else str(hit["example"]),
                            sensitive_column=sens.verdict(aid, col).sensitive,
                            privacy=g.cfg.privacy,
                        ),
                    }
                )
    return out


def measure(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, int, int]:
    """(filter qualified with the source alias, rows in the table, rows the filter removes)."""
    alias = project.aliases()[asset_id]
    cols = set((SchemaCache(g).columns(asset_id) or {}).keys())
    expanded = business_rules.expand_refs(
        g.store,
        filter_sql,
        lambda ref: ref.split(".")[-1],
        {},
    )
    q, _ = qualify_expr(expanded, {alias: cols})
    t = g.engine.table_name(AssetRef.parse(asset_id))
    row = g.engine.sql(
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN ({q}) THEN 1 ELSE 0 END) AS kept FROM {t} AS {alias}"
    )[0]
    total = int(row["n"] or 0)
    qualified, _ = qualify_expr(filter_sql, {alias: cols})  # RULE('id') stays a reference
    return qualified, total, total - int(row["kept"] or 0)


def current(g: Gaia, project: Project, *, approved_only: bool = False) -> list[dict[str, Any]]:
    rows = g.store.select(
        "gaia_map_filters", {"project_id": project.project_id, "is_current": True}, order_by="filter_id"
    )
    keep = APPROVED if approved_only else APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
    return [r for r in rows if r["status"] in keep]


@ai_lineage.scoped
def propose_filters(
    g: Gaia, gateway: Gateway, project: Project, owner: str, stats: Any, run_id: str | None = None
) -> list[dict[str, Any]]:
    obs = observations(g, project)
    if not obs:
        return []
    ctx = {
        "target": {
            "name": project.entity,
            "description": project.model.description,
            "grain": project.model.grain,
        },
        "sources": project.sources,
        "observations": obs,
    }
    resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), RowFiltersResponse)
    stats.llm_calls += 1
    ai_lineage.adopt(getattr(gateway, "last_call", None))
    rv = g.cfg.review
    by_asset: dict[str, int] = {}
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
            q, total, removed = measure(g, project, aid, f.filter_sql)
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
        by_asset[aid] = by_asset.get(aid, 0) + 1
        table = AssetRef.parse(aid).table
        row = {
            "filter_id": filter_id(project, aid, by_asset[aid]),
            "project_id": project.project_id,
            "target_entity": project.entity,
            "branch_id": project.item_prefix if project.branch else None,
            "asset_id": aid,
            "filter_sql": q,
            "rule_id": None,
            "description": f.description,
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
                ]
            ),
            "rationale": f.rationale,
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
    return out


def add_filter(
    g: Gaia, project: Project, asset_id: str, filter_sql: str, description: str, actor: str
) -> dict[str, Any]:
    """A filter typed by a person: measured, then proposed for review."""
    known = {a.lower(): a for a in project.sources}
    aid = known.get(asset_id.lower())
    if aid is None:
        raise ValueError(f"{asset_id} is not a source of this project.")
    try:
        q, total, removed = measure(g, project, aid, filter_sql)
    except (ExprError, business_rules.RuleNotUsable) as e:
        raise ValueError(f"That filter doesn't work: {e}.") from e
    except Exception as e:
        raise ValueError(f"That filter doesn't run: {str(e).splitlines()[0][:200]}") from e
    n = 1 + len(
        g.store.select("gaia_map_filters", {"project_id": project.project_id, "asset_id": aid, "version": 1})
    )
    row = {
        "filter_id": filter_id(project, aid, n),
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
        "confidence": 1.0,
        "evidence_json": items.dumps(
            [
                f"leaves out {removed:,} of {total:,} {AssetRef.parse(aid).table} rows"
                + (f" ({removed / total:.1%})" if total else "")
            ]
        ),
        "rationale": "Added by a person.",
        "proposed_by": f"user:{actor}",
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
        g.store, "map_filter", None, row, actor=actor, actor_type=ActorType.USER, action="add:filter"
    )
    return row
