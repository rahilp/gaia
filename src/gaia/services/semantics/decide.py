"""The owner's decision on a KPI candidate (spec 11.4): pick a variant, edit it, or split it into named KPIs.

Approving the candidate goes through the review service (owner role for the source table). Each chosen
KPI is written to ``gaia_kpis`` as approved, with owner, certified date and version; publishing then
creates or updates the table's metric view.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import Actor, Approval, OnBehalf
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.review import ReviewService, kpi_owner
from gaia.services.semantics.discover import slug
from gaia.services.semantics.sql import check_expr, check_measure, measure_columns, variant_sql


@dataclass
class KPIChoice:
    """One KPI the owner certifies from a candidate. Give ``variant`` or ``expression_sql``."""

    name: str
    variant: str | None = None
    expression_sql: str | None = None
    definition: str | None = None
    dimensions: list[Any] | None = None


def kpi_id(source_asset: str, name: str) -> str:
    return f"{source_asset}:{slug(name)}"


def _dimension(g: Gaia, asset: str, d: Any) -> dict[str, str] | None:
    """A dimension Databricks can build: a column of the table (named from its meaning) or an expression over
    its columns that runs. Model output like "C_O_D (order date)" resolves to C_O_D; anything else is dropped,
    including text that is more than one expression over this table (``check_expr``): the text is typed by
    people or written by a model, and it is run here before anyone approves it."""
    if isinstance(d, dict):
        if not d.get("expr"):
            return None
        base = _dimension(g, asset, d["expr"])
        if base is None:
            return None
        named = {k: str(v) for k, v in d.items() if k in ("name", "comment") and v}
        return {**base, **named, "expr": base["expr"]}
    expr = str(d).strip()
    if not expr:
        return None
    rows = g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
    cols = {c.lower(): c for c in measure_columns(g, asset)}
    lead = re.match(r"\s*`?([A-Za-z_][\w]*)`?", expr)
    by_name = {str(r.get("business_name") or "").lower(): str(r["column_name"]) for r in rows}
    column = (
        cols.get(expr.lower().strip("`"))
        or (cols.get(lead.group(1).lower()) if lead and _is_note(expr[lead.end() :]) else None)
        or cols.get(by_name.get(expr.lower(), "").lower())
    )
    if column:
        m = next((r for r in rows if str(r["column_name"]).lower() == column.lower()), None)
        out = {"name": slug(str(m["business_name"])) if m else slug(column), "expr": column}
        if m and m.get("description"):
            out["comment"] = str(m["description"])
        return out
    try:  # an expression over the table's columns, e.g. DATE_TRUNC('month', order_date)
        checked = check_expr(g, asset, expr, set(cols.values()))
        g.engine.sql(f"SELECT {checked} AS d FROM {g.engine.table_name(AssetRef.parse(asset))} LIMIT 0")
    except Exception:
        return None
    return {"name": slug(re.sub(r"\W+", " ", expr)), "expr": checked}


def _is_note(rest: str) -> bool:
    """What follows a column name is a note ("(order date)", "– optional"), not more of an expression."""
    rest = rest.strip()
    return not rest or (rest[0] in "(–—-:,;" and not re.match(r"-\s*\d", rest))


def clean_dimensions(g: Gaia, asset: str, dims: list[Any]) -> list[dict[str, str]]:
    """Only dimensions Databricks can build, without duplicates."""
    out: dict[str, dict[str, str]] = {}
    for x in dims or []:
        d = _dimension(g, asset, x)
        if d and d["name"] not in out:
            out[d["name"]] = d
    return list(out.values())


def _default_definition(cand: Row, c: KPIChoice, variants: dict[str, Any]) -> str:
    """The model's definition describes its recommended variant; any other choice gets a plain one."""
    if c.variant in (None, cand.get("recommended_variant")) and cand.get("proposed_definition"):
        return str(cand["proposed_definition"]).strip()
    v = variants.get(c.variant or "")
    if v is None:
        return f"{c.name}: {c.expression_sql}"
    by = f", dated by {v['time_column']}" if v.get("time_column") else ""
    return f"{c.name}: {v['sql']}{by}."


def _drafting_call(g: Gaia, candidate_id: str) -> ai_lineage.AICall | None:
    """The AI call that drafted the candidate (its first version's creation row), looked up once."""
    from gaia.services.provenance import call_of

    try:
        return call_of(g.store, "kpi_candidate", candidate_id)
    except Exception:
        return None


def certify(
    g: Gaia,
    rv: ReviewService,
    candidate_id: str,
    actor: Actor,
    choices: list[KPIChoice],
    *,
    note: str | None = None,
    on_behalf: OnBehalf | None = None,
) -> list[Row]:
    if not choices:
        raise ValueError("choose at least one KPI to certify")
    cand = items.get_current(g.store, "kpi_candidate", candidate_id)
    if cand is None:
        raise KeyError(f"no KPI candidate {candidate_id}")
    asset = str(cand["source_asset"])
    variants = {v["variant_id"]: v for v in items.loads(cand["variants_json"], [])}
    names = [c.name.strip() for c in choices]
    if len({slug(n) for n in names}) != len(names):
        raise ValueError("each KPI needs its own name")
    # Check everything before anything changes.
    resolved: list[tuple[KPIChoice, str, list[dict[str, str]]]] = []
    for c in choices:
        if c.expression_sql:
            sql = c.expression_sql
        elif c.variant:
            v = variants.get(c.variant)
            if v is None:
                raise ValueError(f"{candidate_id} has no variant {c.variant} (it has {', '.join(variants)})")
            sql = variant_sql(v["expression"], list(v["filters"]))
        elif cand.get("proposed_sql"):
            sql = str(cand["proposed_sql"])
        else:
            raise ValueError(f"{c.name}: give a variant or the SQL")
        sql = check_measure(g, asset, sql)
        dims_in = (
            c.dimensions
            if c.dimensions is not None
            else items.loads(cand.get("proposed_dimensions_json"), [])
        )
        if not dims_in and c.variant and variants.get(c.variant, {}).get("time_column"):
            dims_in = [variants[c.variant]["time_column"]]
        dims = clean_dimensions(g, asset, list(dims_in or []))
        resolved.append((c, sql, dims))

    chosen = ", ".join(f"{c.name} = {c.variant or 'custom SQL'}" for c in choices)
    approval: Approval | None = None
    roles = rv.roles_for(actor, asset)
    if cand["status"] == Status.APPROVED.value:
        # Approved earlier without a version being chosen (D-065): finish it, with the same permission check.
        rv._require(actor, cand, "kpi_candidate", action="approve")
        approval = rv._approval(actor, cand, "kpi_candidate", "certify", on_behalf)
    else:
        rv.approve(
            "kpi_candidate",
            candidate_id,
            actor,
            note=note or f"certified: {chosen}",
            edits={"recommended_variant": choices[0].variant or cand["recommended_variant"]},
            on_behalf=on_behalf,
        )
    out: list[Row] = []
    cand_now = items.get_current(g.store, "kpi_candidate", candidate_id) or cand
    lineage = ai_lineage.Lineage(
        _drafting_call(g, candidate_id), ai_lineage.ref("kpi_candidate", candidate_id, cand_now["version"])
    )
    owner = kpi_owner(actor, cand, roles, on_behalf)  # D-134: the business owner, not an overriding admin
    for c, sql, dims in resolved:
        kid = kpi_id(asset, c.name)
        current = items.get_current(g.store, "kpi", kid)
        definition = c.definition or _default_definition(cand, c, variants)
        row: Row = {
            "kpi_id": kid,
            "name": c.name.strip(),
            "business_definition": definition,
            "expression_sql": sql,
            "expression_dax": None,
            "source_asset": asset,
            "dimensions_json": items.dumps(dims),
            "owner": owner,
            "certified_at": items.now(),
            "status": Status.APPROVED.value,
            "confidence": 1.0,
            "evidence_json": items.dumps(
                [
                    f"certified by {actor.name} from candidate {cand['kpi_name']}",
                    f"chosen: {c.variant or 'custom SQL'}"
                    + (
                        f" (used {variants[c.variant]['usage_count']} times)" if c.variant in variants else ""
                    ),
                    *([str(cand["diff_summary"])] if cand.get("diff_summary") else []),
                ]
            ),
            "rationale": note,
            "proposed_by": f"candidate:{candidate_id}",
            "proposed_at": items.now(),
            "assigned_role": Role.OWNER.value,
            "assigned_to": owner,
            "reviewer": actor.name,
            "reviewed_at": items.now(),
            "review_note": note,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
            **items.existing(g.store, "gaia_kpis", {"certified_by": actor.name}),
        }
        new = items.add_version(
            g.store,
            "kpi",
            current,
            row,
            actor=actor.name,
            actor_type=ActorType.USER,
            action="certify",
            approval=approval,
            lineage=lineage,
        )
        if rv.on_approved:
            rv.on_approved("kpi", new)
        out.append(items.get_current(g.store, "kpi", kid) or new)
    return out


def fix_kpi(
    g: Gaia,
    rv: ReviewService,
    kpi: str,
    actor: Actor,
    *,
    expression_sql: str,
    dimensions: list[Any],
    definition: str,
    note: str = "",
) -> Row:
    """Correct a certified KPI (often one that couldn't publish) as a new version; it publishes again."""
    current = items.get_current(g.store, "kpi", kpi)
    if current is None:
        raise ValueError(f"no KPI {kpi}")
    rv._require(actor, current, "kpi", action="approve")
    approval = rv._approval(actor, current, "kpi", "fix")
    asset = str(current["source_asset"])
    sql = check_measure(g, asset, expression_sql)
    dims = clean_dimensions(g, asset, dimensions)
    row: Row = {
        **current,
        "expression_sql": sql,
        "dimensions_json": items.dumps(dims),
        "business_definition": definition.strip() or current["business_definition"],
        "status": Status.APPROVED.value,
        "reviewer": actor.name,
        "reviewed_at": items.now(),
        "review_note": note or "fixed after a failed publish",
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
        **items.existing(g.store, "gaia_kpis", {"publish_fix_json": None}),
    }
    new = items.add_version(
        g.store,
        "kpi",
        current,
        row,
        actor=actor.name,
        actor_type=ActorType.USER,
        action="fix",
        approval=approval,
    )
    if rv.on_approved:
        rv.on_approved("kpi", new)
    return items.get_current(g.store, "kpi", kpi) or new


def withdraw_kpi(g: Gaia, rv: ReviewService, kpi: str, actor: Actor, reason: str) -> Row:
    """Take a certified KPI that hasn't published out of the library, so it stops blocking anything."""
    current = items.get_current(g.store, "kpi", kpi)
    if current is None:
        raise ValueError(f"no KPI {kpi}")
    if current["status"] == Status.PUBLISHED.value:
        raise ValueError("this KPI is published; change it with Fix instead")
    rv._require(actor, current, "kpi", action="approve")
    return items.set_status(
        g.store,
        "kpi",
        current,
        Status.REJECTED,
        actor=actor.name,
        actor_type=ActorType.USER,
        extra={"review_note": reason or "withdrawn", "reviewer": actor.name, "reviewed_at": items.now()},
        check=False,
        approval=rv._approval(actor, current, "kpi", "withdraw"),
    )


def define_kpi(
    g: Gaia,
    rv: ReviewService,
    actor: Actor,
    *,
    name: str,
    source_asset: str,
    expression_sql: str,
    definition: str,
    dimensions: list[Any] | None = None,
) -> Row:
    """A KPI written by hand, not found by Gaia. It waits for the table's business owner; its author can't
    certify it (D-135)."""
    name = name.strip()
    if not name:
        raise ValueError("give the KPI a name")
    if not definition.strip():
        raise ValueError("say what the KPI means in plain words")
    if not g.store.select("gaia_assets", {"asset_id": source_asset}):
        raise ValueError(f"{source_asset} isn't a table Gaia knows; pick one from the list")
    kid = kpi_id(source_asset, name)
    current = items.get_current(g.store, "kpi", kid)
    replaceable = (Status.REJECTED.value, Status.RETIRED.value)
    own_draft = (
        current is not None
        and current.get("status") == Status.PROPOSED.value
        and str(current.get("proposed_by")) == f"user:{actor.name}"
    )  # the author fixing their own proposal before the owner sees it
    if current is not None and current.get("status") not in replaceable and not own_draft:
        raise ValueError(f"{name} already exists on this table; change it in the library instead")
    sql = check_measure(g, source_asset, expression_sql)
    dims = clean_dimensions(g, source_asset, list(dimensions or []))
    row: Row = {
        "kpi_id": kid,
        "name": name,
        "business_definition": definition.strip(),
        "expression_sql": sql,
        "expression_dax": None,
        "source_asset": source_asset,
        "dimensions_json": items.dumps(dims),
        "owner": None,
        "certified_at": None,
        "status": Status.PROPOSED.value,
        "confidence": 1.0,
        "evidence_json": items.dumps([f"written by hand by {actor.name}"]),
        "rationale": None,
        "proposed_by": f"user:{actor.name}",
        "proposed_at": items.now(),
        "assigned_role": Role.OWNER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    new = items.add_version(
        g.store, "kpi", current, row, actor=actor.name, actor_type=ActorType.USER, action="define"
    )
    return new  # waits in the review queue for someone other than its author
