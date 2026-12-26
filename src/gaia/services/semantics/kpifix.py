"""Gaia repairs a KPI that failed to publish before asking anyone to correct the formula (D-164).

The certified calculation, its error and the table's columns go to the model, up to three times. Each answer
must run on the table, build as a metric view on the staging name, and give the same number as the certified
calculation when that one runs at all. The fix is stored next to the failed KPI. A certified definition never
changes on its own: the owner approves the fix, which certifies and publishes a new version."""

from __future__ import annotations

import logging
import re
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.contracts import KPIFixResponse
from gaia.domain.enums import ActorType, Status
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.publish import text_hash
from gaia.services.review import ReviewService, same_formula
from gaia.services.semantics.decide import clean_dimensions, fix_kpi
from gaia.services.semantics.metricview import (
    MeasureMismatch,
    NotPublishable,
    _verify_on_staging,
    build_yaml,
    measure_name,
    view_ref,
)
from gaia.services.semantics.sql import (
    SQLCheckError,
    check_measure,
    embeddable,
    formula_error,
    measure_value,
    read_from,
)

log = logging.getLogger(__name__)
PURPOSE = "kpi_fix"
MAX_TRIES = 3
ALONE_OK = (
    "This calculation publishes on its own, so another KPI on the same metric view is stopping it. "
    "Fix that one first."
)
_REFUSED = re.compile(r"PERMISSION|PRIVILEGE", re.I)
_NOT_THE_FORMULA = re.compile(
    r"PERMISSION|PRIVILEGE|^waiting for the owner|^set semantics\.|Gaia didn't make it", re.I
)


def _error_key(error: str) -> str | None:
    """The same failure on another day has other numbers in it: it isn't worth another AI call."""
    return text_hash(re.sub(r"\d+", "#", error))


def stored_fix(kpi: Row) -> dict[str, Any] | None:
    """What Gaia found for this failed version, while its error is still the one it looked at."""
    fix = items.loads(kpi.get("publish_fix_json"), None)
    error = str(kpi.get("publish_error") or "")
    return fix if isinstance(fix, dict) and error and fix.get("for") == _error_key(error) else None


def repairable(kpi: Row) -> bool:
    error = str(kpi.get("publish_error") or "")
    return kpi["status"] == Status.APPROVED.value and bool(error) and not _NOT_THE_FORMULA.search(error)


def _columns(g: Gaia, asset: str) -> list[dict[str, Any]]:
    meanings = {
        str(m["column_name"]).lower(): m
        for m in g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
    }
    schema = SchemaCache(g).get(asset)
    return [
        {
            "name": c.name,
            "data_type": c.data_type,
            "business_name": meanings.get(c.name.lower(), {}).get("business_name"),
            "description": meanings.get(c.name.lower(), {}).get("description"),
        }
        for c in (schema.columns if schema else [])
    ]


class CantTry(RuntimeError):
    """The formula runs on the table, but whoever runs this may not make a view to try it in. Only the publishing
    job may, so it is the one that checks."""


def _check(g: Gaia, kpi: Row, sql: str, dims: list[Any]) -> str | None:
    """Why this calculation can't be published, or None. No values from the data are in the answer. Raises
    ``CantTry`` when only the view couldn't be made."""
    asset = str(kpi["source_asset"])
    try:
        sql = check_measure(g, asset, sql)
        trial = {
            **kpi,
            "expression_sql": sql,
            "dimensions_json": items.dumps(clean_dimensions(g, asset, dims)),
        }
        want = measure_value(g, asset, sql)
    except SQLCheckError as e:
        return scrub_error(str(e), 300)
    except Exception as e:
        return scrub_error(formula_error(e), 300)
    try:
        _verify_on_staging(
            g,
            kpi,
            view_ref(g, asset),
            build_yaml(read_from(g, asset).asset_id, [trial]),
            measure_name(str(kpi["name"])),
            want,
        )
    except MeasureMismatch:
        return "the metric view gives a different number than the same calculation on the table"
    except Exception as e:
        if _REFUSED.search(str(e)):
            raise CantTry(scrub_error(e, 300)) from e
        return scrub_error(e, 300)
    return None


def _certified_value(g: Gaia, kpi: Row) -> tuple[bool, Any]:
    try:
        return True, measure_value(g, str(kpi["source_asset"]), str(kpi["expression_sql"]))
    except Exception:  # the certified calculation doesn't run any more, so there is nothing to compare with
        return False, None


def _save(g: Gaia, kpi: Row, fix: dict[str, Any], actor: str) -> dict[str, Any]:
    fix = {"for": _error_key(str(kpi["publish_error"])), **fix}
    values = items.existing(g.store, "gaia_kpis", {"publish_fix_json": items.dumps(fix)})
    if values:  # a store that isn't migrated yet can't keep it
        items.set_fields(
            g.store, "kpi", kpi, values, actor=actor, actor_type=ActorType.AI, action="publish_fix"
        )
    return fix


def try_fix(g: Gaia, gateway: Gateway, kpi: Row) -> dict[str, Any]:
    """Look for a calculation that publishes and means the same. Returns what is stored on the KPI:
    ``expression_sql`` when there is a fix, else ``question`` for the owner."""
    from gaia.services.semantics.metricview import _close

    asset = str(kpi["source_asset"])
    dims = items.loads(kpi.get("dimensions_json"), []) or []
    by = f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}"
    try:
        first = _check(g, kpi, str(kpi["expression_sql"]), dims)
    except CantTry:  # it runs on the table, so what stops it is what the publishing job said
        first = scrub_error(str(kpi["publish_error"]), 300)
    if first is None:
        return _save(g, kpi, {"tried": [], "question": ALONE_OK}, by)
    runs, certified = _certified_value(g, kpi)
    columns = _columns(g, asset)
    names = [d["expr"] for d in dims if isinstance(d, dict) and d.get("expr")]
    tried = [{"expression_sql": str(kpi["expression_sql"]), "dimensions": names, "error": first}]
    question: str | None = None
    for _ in range(MAX_TRIES):
        ctx = {
            "name": kpi["name"],
            "definition": kpi["business_definition"],
            "table": asset,
            "columns": columns,
            "certified_runs_on_the_table": runs,
            "tried": tried,
        }
        sent = {"tables": [asset], "columns": [f"{asset}.{c['name']}" for c in columns]}
        resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx, manifest_extra=sent), KPIFixResponse)
        if not resp.fixable or not resp.expression_sql:
            question = resp.question_for_owner or resp.rationale
            break
        sql = embeddable(resp.expression_sql.strip())
        built = True
        try:
            error = _check(g, kpi, sql, list(resp.dimensions))
        except CantTry:
            error, built = None, False
            again = [t for t in tried if same_formula(t["expression_sql"], sql)]
            if again and list(resp.dimensions) == again[0]["dimensions"]:
                error = str(again[0]["error"])
        if error is None and runs and not _close(measure_value(g, asset, sql), certified):
            error = "it gives a different number than the certified calculation"
        if error is not None:
            tried.append({"expression_sql": sql, "dimensions": list(resp.dimensions), "error": error})
            continue
        call = getattr(gateway, "last_call", None)
        fix = {
            "expression_sql": sql,
            "dimensions": [d["expr"] for d in clean_dimensions(g, asset, list(resp.dimensions))],
            "rationale": resp.rationale,
            "confidence": resp.confidence,
            "same_number": runs,  # False: the certified calculation doesn't run, so nothing to compare with
            "built": built,  # False: Gaia couldn't try it as a view here, so the publishing job does
            "tried": tried,
            "by": by,
            "call_id": getattr(call, "call_id", None),
        }
        return _save(g, kpi, fix, by)
    last = str(tried[-1]["error"])
    question = (
        question or f"None of them works. What went wrong with the last one: {last[:1].lower()}{last[1:]}"
    )
    return _save(g, kpi, {"tried": tried, "question": question}, by)


def fix_failed(g: Gaia, stats: Any, run_id: str | None = None) -> None:
    """After a publish sweep: look once at each KPI that failed, while its version and error stay the same."""
    if not g.store.table_exists("gaia_kpis") or not items.existing(
        g.store, "gaia_kpis", {"publish_fix_json": None}
    ):
        return
    rows = g.store.select("gaia_kpis", {"is_current": True, "status": Status.APPROVED.value})
    todo = [r for r in rows if repairable(r) and stored_fix(r) is None]
    if not todo:
        return
    gateway = g.gateway(run_id=run_id, module="semantics")
    for r in todo:
        try:
            if try_fix(g, gateway, r).get("expression_sql"):
                stats.fixes_found += 1
        except (AIFailed, BudgetExceeded, NotPublishable) as e:
            log.info("KPI repair stopped: %s", scrub_error(str(e)))
            return
        except Exception as e:  # a repair that breaks never fails the publish run
            log.warning("couldn't look for a fix for %s: %s", r["kpi_id"], scrub_error(e))


def accept_fix(g: Gaia, rv: ReviewService, kpi_id: str, actor: Actor, note: str = "") -> Row:
    """The owner approves Gaia's fix: a new certified version, linked to the AI call that wrote it."""
    from gaia.services.provenance import call_by_id

    kpi = items.get_current(g.store, "kpi", kpi_id)
    fix = stored_fix(kpi) if kpi else None
    if kpi is None or not fix or not fix.get("expression_sql"):
        raise ValueError("this fix is out of date; refresh the page")
    with ai_lineage.drafted_by(call_by_id(g.store, fix.get("call_id"))):
        return fix_kpi(
            g,
            rv,
            kpi_id,
            actor,
            expression_sql=str(fix["expression_sql"]),
            dimensions=list(fix.get("dimensions") or []),
            definition=str(kpi["business_definition"]),
            note=note.strip() or f"Gaia's fix after a failed publish: {fix.get('rationale') or ''}".strip(),
        )
