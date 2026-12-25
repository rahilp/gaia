"""Search over what Gaia knows (D-176): tables, columns, KPIs, business rules and business terms, by name.

Names, meanings and descriptions only; never a data value. Built from GAIA's own tables."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from gaia.services.intent.catalog import norm

LIMIT = 8
KINDS = ("table", "column", "kpi", "candidate", "rule", "filter", "term")
LIVE = ("proposed", "needs_owner", "approved", "published", "drifted")
SET_ASIDE = {"rejected": "Rejected", "retired": "Retired"}  # a business rule can be brought back


@dataclass(frozen=True)
class Hit:
    kind: str
    id: str  # what opens: a table, a meaning, a KPI, a rule or a term
    label: str
    sub: str  # where it is, in technical names
    names: tuple[str, ...] = ()  # normalized names a search can match
    text: str = ""  # normalized description, a weaker match

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.id}"


def _hit(kind: str, id_: Any, label: Any, sub: str, names: list[Any], text: Any = "") -> Hit:
    known = tuple(dict.fromkeys(n for x in [label, *names] if x and (n := norm(str(x)))))
    return Hit(kind, str(id_), str(label), sub, known, norm(str(text or "")))


def build(store: Any) -> list[Hit]:
    """Everything that can be found, read once; ``find`` ranks it."""

    def rows(table: str, where: dict[str, Any]) -> list[dict[str, Any]]:
        return list(store.select(table, where)) if store.table_exists(table) else []

    out: list[Hit] = []
    tables = {
        str(r["asset_id"]): r
        for r in rows("gaia_table_meanings", {"is_current": True})
        if r.get("status") in LIVE
    }
    in_scope = sorted(str(r["asset_id"]) for r in rows("gaia_assets", {"in_scope": True}))
    for a in in_scope:
        short = a.split(".", 1)[-1]
        t = tables.get(a) or {}
        name = str(t.get("business_name") or "")
        out.append(_hit("table", a, short, name, [a, a.rsplit(".", 1)[-1], name], t.get("description")))
    known = set(in_scope)
    for r in rows("gaia_column_meanings", {"is_current": True}):
        a = str(r.get("asset_id") or "")
        if a not in known:
            continue
        col, short = str(r["column_name"]), a.split(".", 1)[-1]
        out.append(
            _hit(
                "column",
                r["meaning_id"],
                r.get("business_name") or col,
                f"{col} · {short}",
                [col, f"{short}.{col}"],
                r.get("description"),
            )
        )
    for r in rows("gaia_kpis", {"is_current": True}):
        if r.get("status") in LIVE and r.get("name"):
            src = str(r.get("source_asset") or "").split(".", 1)[-1]
            out.append(_hit("kpi", r["kpi_id"], r["name"], src, [], r.get("business_definition")))
    for r in rows("gaia_kpi_candidates", {"is_current": True, "status": ["proposed", "needs_owner"]}):
        src = str(r.get("asset_id") or "").split(".", 1)[-1]
        out.append(_hit("candidate", r["candidate_id"], r["kpi_name"], src, [], r.get("diff_summary")))
    for r in rows("gaia_business_rules", {"is_current": True}):
        aside = SET_ASIDE.get(str(r.get("status")), "")
        if (aside or r.get("status") in LIVE) and r.get("name"):
            sub = " · ".join(x for x in (aside, str(r.get("asset_id") or "")) if x)
            out.append(_hit("rule", r["rule_id"], r["name"], sub, [], r.get("statement")))
    projects = {str(p["project_id"]): str(p.get("name") or "") for p in rows("gaia_map_projects", {})}
    for r in rows("gaia_map_filters", {"is_current": True}):
        if r.get("status") in LIVE:
            src = str(r.get("asset_id") or "").split(".", 1)[-1]
            if where := projects.get(str(r.get("project_id"))):  # two projects can have the same filter
                src = f"{src} · {where}"
            label = r.get("description") or f"Row filter on {src}"
            out.append(_hit("filter", r["filter_id"], label, src, ["row filter"], r.get("filter_sql")))
    for r in rows("gaia_glossary_terms", {}):
        syn = json.loads(r.get("synonyms_json") or "[]")
        out.append(_hit("term", r["term"], r["term"], "", syn, r.get("definition")))
    return out


def find(index: list[Hit], query: str, limit: int = LIMIT) -> list[Hit]:
    """The best matches first: the whole name, its start, the start of a word in it, anywhere in it, then the
    description. Every word of the query has to match."""
    q = norm(query)
    if not q:
        return []
    words = q.split()
    solid = "".join(words)

    def score(h: Hit) -> int | None:
        best: int | None = None
        for n in h.names:
            if n == q:
                return 0
            s = 1 if n.startswith(q) else 2 if f" {q}" in n else 3 if q in n else None
            if s is None and all(f" {w}" in f" {n}" for w in words):
                s = 4
            if s is None and len(solid) > 3 and solid in n.replace(" ", ""):  # "zipcode" is "ZIP Code"
                s = 4
            if s is not None and (best is None or s < best):
                best = s
        if best is not None:
            return best
        everything = " ".join((*h.names, h.text))
        return 5 if all(f" {w}" in f" {everything}" for w in words) else None

    scored = [
        (s, KINDS.index(h.kind), len(h.label), h.label.lower(), h)
        for h in index
        if (s := score(h)) is not None
    ]
    scored.sort(key=lambda x: x[:4])
    return [x[4] for x in scored[:limit]]
