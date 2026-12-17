"""Join planning (spec 10.3 step 3): how the project's sources join, with measured match rates."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import route_proposal
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, query_usage
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.profiling import _q, profile_from_rows

KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}
_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def colref(alias: str, column: str) -> str:
    return f"{alias}.{column if _PLAIN.match(column) else _q(column)}"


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

    def condition(self, aliases: dict[str, str]) -> str:
        return f"{colref(aliases[self.left_asset], self.left_column)} = {colref(aliases[self.right_asset], self.right_column)}"


def join_id(project_id: str, left: str, right: str) -> str:
    return f"{project_id}:{left.lower()}->{right.lower()}"


def _unique(g: Gaia, asset_id: str, column: str) -> bool | None:
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    c = prof.column(column) if prof else None
    if c is None:
        return None
    return c.distinct_count == c.row_count - c.null_count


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
                if m.get("semantic_type") not in ("identifier", "foreign_key"):
                    continue
                peer: dict[str, Any] | None = meanings[b].get(col)
                if peer and peer.get("semantic_type") == "identifier":
                    e = add(a, str(m["column_name"]), b, str(peer["column_name"]))
                    ev = f"{peer['column_name']} identifies rows of {b} and {a} carries the same key ({m['semantic_type']})"
                    if ev not in e.evidence:
                        e.evidence.append(ev)
    return list(found.values())


def measure(g: Gaia, e: JoinEdge) -> None:
    """Share of left rows whose key finds a match on the right (rows with a null key count as unmatched)."""
    lt, rt = (
        g.engine.table_name(AssetRef.parse(e.left_asset)),
        g.engine.table_name(AssetRef.parse(e.right_asset)),
    )
    lc, rc = _q(e.left_column), _q(e.right_column)
    row = g.engine.sql(
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN r.k IS NOT NULL THEN 1 ELSE 0 END) AS m FROM {lt} l "
        f"LEFT JOIN (SELECT DISTINCT {rc} AS k FROM {rt} WHERE {rc} IS NOT NULL) r ON l.{lc} = r.k"
    )[0]
    e.left_rows, e.matched_rows = int(row["n"] or 0), int(row["m"] or 0)
    e.match_rate = round(e.matched_rows / e.left_rows, 4) if e.left_rows else 0.0
    lu, ru = _unique(g, e.left_asset, e.left_column), _unique(g, e.right_asset, e.right_column)
    if ru:
        e.cardinality = "one_to_one" if lu else "many_to_one"
    elif ru is False:
        e.cardinality = "one_to_many" if lu else "many_to_many"


def _flip(e: JoinEdge) -> JoinEdge:
    return JoinEdge(
        e.right_asset, e.right_column, e.left_asset, e.left_column, e.query_count, list(e.evidence)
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
                measure(g, o)
        if not options:
            break
        best = max(
            options,
            key=lambda o: (
                (o.match_rate or 0)
                + 0.1 * (o.query_count > 0)
                + 0.05 * (o.cardinality in ("many_to_one", "one_to_one"))
            ),
        )
        out.append(best)
        joined.add(best.right_asset.lower())
        pending = [a for a in pending if a.lower() != best.right_asset.lower()]
        progress = True
    return out, pending


def write_joins(
    g: Gaia, project: Project, edges: list[JoinEdge], owner: str, stats: Any
) -> list[dict[str, Any]]:
    aliases = project.aliases()
    rv = g.cfg.review
    rows = []
    for e in edges:
        jid = join_id(project.project_id, e.left_asset, e.right_asset)
        cur = items.get_current(g.store, "map_join", jid)
        cond = e.condition(aliases)
        if cur is not None and (
            cur["status"] in KEEP or (cur["condition_sql"] == cond and cur["status"] != Status.REJECTED.value)
        ):
            stats.joins_kept += 1
            rows.append(cur)
            continue
        conf = 0.9 if e.query_count else 0.75
        if (e.match_rate or 0) < 0.5:
            conf = 0.45
        elif (e.match_rate or 0) < 0.9:
            conf -= 0.15
        routing = route_proposal(
            conf,
            [],
            None,
            high_confidence=rv.high_confidence,
            owner_threshold=rv.owner_threshold,
            close_alternative_gap=rv.close_alternative_gap,
            bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
        )
        ev = [
            *e.evidence[:3],
            f"{e.match_rate:.1%} of {AssetRef.parse(e.left_asset).table} rows find a match "
            f"({e.matched_rows:,} of {e.left_rows:,}); {e.cardinality.replace('_', ' ')}",
        ]
        if len(ev) < 2:
            ev.insert(0, "key column names and meanings line up")
        row = {
            "join_id": jid,
            "project_id": project.project_id,
            "target_entity": project.entity,
            "left_asset": e.left_asset,
            "right_asset": e.right_asset,
            "join_type": "left",
            "condition_sql": cond,
            "expected_match_rate": e.match_rate,
            "status": routing.status.value,
            "confidence": conf,
            "evidence_json": items.dumps(ev),
            "rationale": f"Keep every {AssetRef.parse(e.left_asset).table} row; bring in {AssetRef.parse(e.right_asset).table} "
            f"({e.cardinality.replace('_', ' ')}).",
            "proposed_by": "rule:join-plan",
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
        items.add_version(
            g.store,
            "map_join",
            cur,
            row,
            actor="rule:join-plan",
            actor_type=ActorType.SERVICE,
            action="propose:join",
        )
        stats.joins_proposed += 1
        rows.append(row)
    return rows


def current_joins(g: Gaia, project: Project) -> list[dict[str, Any]]:
    return g.store.select(
        "gaia_map_joins", {"project_id": project.project_id, "is_current": True}, order_by="join_id"
    )
