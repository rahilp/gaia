"""Glossary (spec 11.5): approved column meanings and certified KPIs as one list of business terms, plus an
optional imported glossary (CSV) that inference uses as known facts."""

from __future__ import annotations

import csv
import io
import json

from gaia.adapters.base import Row, StateStore
from gaia.domain.enums import ActorType
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.candidates import tokens

GLOSSARY_VIEW = "gaia_v_glossary"


def glossary_view_sql(store: StateStore) -> str:
    q = store.qualified
    return (
        "SELECT business_name AS term, description AS definition, 'column' AS kind, "
        "asset_id || '.' || column_name AS used_in, COALESCE(reviewer, assigned_to) AS owner "
        f"FROM {q('gaia_column_meanings')} WHERE is_current = true AND status IN ('approved', 'published') "
        "UNION ALL "
        "SELECT name AS term, business_definition AS definition, 'kpi' AS kind, source_asset AS used_in, owner "
        f"FROM {q('gaia_kpis')} WHERE is_current = true AND status IN ('approved', 'published') "
        "UNION ALL "
        "SELECT term, definition, 'glossary' AS kind, source AS used_in, owner "
        f"FROM {q('gaia_glossary_terms')}"
    )


def refresh_glossary_view(store: StateStore) -> None:
    store.create_or_replace_view(GLOSSARY_VIEW, glossary_view_sql(store))


def import_glossary(g: Gaia, csv_text: str, *, actor: str, source: str = "import") -> int:
    """CSV with columns term, definition and optionally synonyms (separated by ``;``) and owner.
    Re-importing a term replaces it."""
    reader = csv.DictReader(io.StringIO(csv_text))
    fields = {f.lower().strip() for f in reader.fieldnames or []}
    if not {"term", "definition"} <= fields:
        raise ValueError("the glossary CSV needs 'term' and 'definition' columns")
    rows: list[Row] = []
    for raw in reader:
        r = {k.lower().strip(): (v or "").strip() for k, v in raw.items() if k}
        if not r.get("term") or not r.get("definition"):
            continue
        syns = [s.strip() for s in r.get("synonyms", "").split(";") if s.strip()]
        rows.append(
            {
                "term": r["term"],
                "definition": r["definition"],
                "synonyms_json": json.dumps(syns),
                "owner": r.get("owner") or None,
                "source": source,
                "imported_at": items.now(),
            }
        )
    terms = [r["term"] for r in rows]
    replaced = g.store.select("gaia_glossary_terms", {"term": terms}) if terms else []

    def apply() -> None:
        for t in terms:
            g.store.delete("gaia_glossary_terms", {"term": t})
        if rows:
            g.store.insert("gaia_glossary_terms", rows)

    keep = ("term", "definition", "synonyms_json", "owner", "source")
    one = len(rows) == 1  # a single term saved in the app is logged under the term itself
    items.logged_change(  # the replaced definitions are the before, the written ones the after (D-136)
        g.store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="glossary_term" if one else "glossary",
        entity_id=terms[0] if one else source,
        action="import",
        before={"replaced": [{k: r.get(k) for k in keep} for r in replaced]} if replaced else None,
        after={
            "terms": len(rows),
            "new": sorted(set(terms) - {str(r["term"]) for r in replaced}),
            "written": [{k: r.get(k) for k in keep} for r in rows],
        },
    )
    return len(rows)


def glossary_terms(g: Gaia) -> list[Row]:
    if not g.store.table_exists("gaia_glossary_terms"):
        return []
    return g.store.select("gaia_glossary_terms", order_by="term")


def matching_terms(terms: list[Row], *texts: str, limit: int = 3) -> list[dict[str, str]]:
    """Glossary terms whose words (or a synonym's) all appear in the given texts: known facts for inference."""
    have: set[str] = set()
    for t in texts:
        have |= tokens(t)
    out = []
    for term in terms:
        names = [str(term["term"]), *json.loads(term.get("synonyms_json") or "[]")]
        if any((tk := tokens(n)) and tk <= have for n in names):
            out.append({"term": str(term["term"]), "definition": str(term["definition"])})
    return out[:limit]
