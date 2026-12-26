"""A KPI from a person's words (D-178): the model writes the calculation, Gaia checks that it runs on the table, and
the person reads it before it is added. Nothing is saved here."""

from __future__ import annotations

import logging
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import KPIDraftResponse
from gaia.domain.scrub import readable_question, scrub_error
from gaia.llm.gateway import Gateway
from gaia.llm.templates import render
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, build_packet, prompt_context
from gaia.services.masking import Sensitivity
from gaia.services.semantics import units
from gaia.services.semantics.sql import check_measure, measure_columns

log = logging.getLogger(__name__)
PURPOSE = "kpi_draft"
MAX_TRIES = 3


class NotOnThisTable(ValueError):
    """The table can't answer what the person asks for; the text says what Gaia needs to know."""


@ai_lineage.scoped
def kpi_from_words(
    g: Gaia, gateway: Gateway, asset_id: str, name: str, words: str, *, show_value: bool = False
) -> dict[str, Any]:
    """``expression_sql``, ``definition`` and ``dimensions`` for the form, and the AI call that wrote them.
    ``show_value``: also what it comes to today, which is how a person checks a formula."""
    if not g.store.select("gaia_assets", {"asset_id": asset_id, "in_scope": True}):
        raise ValueError(f"{asset_id} isn't a table Gaia has found.")
    packet = build_packet(g, AssetRef.parse(asset_id), SchemaCache(g))
    ctx = prompt_context(packet, g.cfg.privacy, None, {}, Sensitivity(g).for_schema(packet.schema_))
    meanings = {
        str(r["column_name"]).lower(): r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
    }
    for c in ctx["columns"]:
        m = meanings.get(str(c["name"]).lower()) or {}
        c.update({k: m.get(k) for k in ("business_name", "description", "semantic_type", "unit") if m.get(k)})
    known = {c.lower(): c for c in measure_columns(g, asset_id)}
    tried: list[dict[str, str]] = []
    for _ in range(MAX_TRIES):
        prompt = render(PURPOSE, {**ctx, "name": name, "request": words, "already_tried": tried})
        resp = gateway.complete_json(PURPOSE, prompt, KPIDraftResponse)
        if not (resp.expression_sql or "").strip():
            asks = readable_question(resp.question or "", name, words, *known)
            raise NotOnThisTable(
                f"Gaia couldn't turn that into a KPI. {asks or 'Say which columns it comes from.'}"
            )
        try:
            sql = check_measure(g, asset_id, str(resp.expression_sql))
        except Exception as e:
            tried.append(
                {
                    "expression_sql": str(resp.expression_sql),
                    "result": scrub_error(str(e).splitlines()[0], 200),
                }
            )
            continue
        call = getattr(gateway, "last_call", None)
        return {
            "expression_sql": sql,
            "definition": resp.definition.strip() or words,
            "unit": units.clean(resp.unit) or units.guess_for(g, asset_id, sql),
            "dimensions": [known[d.lower()] for d in resp.dimensions if d.lower() in known][:3],
            "ai_call_id": getattr(call, "call_id", None),
            "value": value_today(g, asset_id, sql) if show_value else None,
        }
    log.info("no calculation for a KPI on %s could run: %s", asset_id, tried[-1])
    raise ValueError(
        "Gaia couldn't write a formula that runs on this table. Say which columns to use and what counts, for example "
        "which value of a status, or choose another table."
    )


def value_today(g: Gaia, asset_id: str, sql: str) -> float | None:
    """The calculation over the whole table as it is now. Only a number: a name or a date is a value of the data."""
    try:
        got = g.engine.sql(f"SELECT {sql} AS v FROM {g.engine.table_name(AssetRef.parse(asset_id))}")[0]["v"]
        return None if got is None or isinstance(got, bool) else float(got)
    except Exception as e:
        log.info("no value for a drafted KPI on %s: %s", asset_id, scrub_error(e, 200))
        return None
