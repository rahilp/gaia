"""The owner's decision on a KPI candidate (spec 11.4): pick a variant, edit it, or split it into named KPIs.

Approving the candidate goes through the review service (owner role for the source table). Each chosen
KPI is written to ``gaia_kpis`` as approved, with owner, certified date and version; publishing then
creates or updates the table's metric view.

A formula a person writes is never certified by that person (D-135, D-198): written here instead of a version
Gaia found, or changed on a certified KPI, it is saved as their proposal and waits for someone else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import Actor, Approval, OnBehalf
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.review import AlreadyDecided, ReviewService, kpi_owner, same_formula
from gaia.services.semantics import units
from gaia.services.semantics.discover import slug
from gaia.services.semantics.sql import (
    check_expr,
    check_measure,
    checked_formula,
    measure_columns,
    variant_sql,
)


@dataclass
class KPIChoice:
    """One KPI the owner certifies from a candidate. Give ``variant`` or ``expression_sql``."""

    name: str
    variant: str | None = None
    expression_sql: str | None = None
    definition: str | None = None
    dimensions: list[Any] | None = None
    unit: str | None = None  # None: as the formula and its columns say


def _unit(g: Gaia, asset: str, sql: str, said: str | None) -> Row:
    """What the number is counted in: as a person or the model said it, else as its formula and columns do."""
    return items.existing(
        g.store,
        "gaia_kpis",
        {"unit": units.clean(said) if said is not None else units.guess_for(g, asset, sql) or None},
    )


def unit_after(g: Gaia, row: Row, sql: str, said: str | None = None) -> Row:
    """The unit of a KPI whose formula changes to ``sql``. One a person gives counts; the one it had only stays when
    the new formula is counted in the same as the old one, so a count never says USD."""
    asset = str(row["source_asset"])
    before = units.guess_for(g, asset, str(row["expression_sql"]))
    had = str(row["unit"]) if row.get("unit") is not None else before
    if said is not None and units.clean(said) != units.clean(had):
        return _unit(g, asset, sql, said)
    now = units.guess_for(g, asset, sql)
    return _unit(g, asset, sql, had if now == before else now)


def kpi_id(source_asset: str, name: str) -> str:
    return f"{source_asset}:{slug(name)}"


def name_is_free(
    store: StateStore, source_asset: str, kpi: str, name: str, *, official: bool = False
) -> None:
    """A KPI's name is its measure's name in the metric view of its table, so two KPIs there can't have the same.
    A KPI whose change waits still has its official name there. ``official``: only names in use there count."""
    from gaia.services.semantics.metricview import measure_name

    if not measure_name(name):
        raise ValueError("give the KPI a name")
    for k in store.select("gaia_kpis", {"source_asset": source_asset, "is_current": True}):
        if k["kpi_id"] == kpi or k["status"] in (Status.REJECTED.value, Status.RETIRED.value):
            continue
        used = [k] if not official or k["status"] not in items.WAITING else []
        if (standing := items.standing_version(store, "kpi", k)) is not None:
            used.append(standing)
        for u in used:
            if measure_name(str(u["name"])) == measure_name(name):
                raise ValueError(f"{u['name']} already exists on this table. Give this KPI another name.")


def _new_name(g: Gaia, source_asset: str, name: str) -> None:
    """The same for a name that a KPI gets when it is made. One that was renamed keeps the ID of its first name."""
    kid = kpi_id(source_asset, name)
    name_is_free(g.store, source_asset, kid, name)
    had = items.get_current(g.store, "kpi", kid)
    over = had is None or had["status"] in (Status.REJECTED.value, Status.RETIRED.value)
    if had is not None and not over and slug(str(had["name"])) != slug(name):
        raise ValueError(f"{had['name']} was called {name} before. Give this KPI another name.")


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


PROPOSED_FORMULA = "proposed"  # the candidate's own formula, where no version is named


def _version_words(found: str) -> str:
    return "the formula Gaia proposed" if found == PROPOSED_FORMULA else found


def _found(cand: Row, variants: dict[str, Any], sql: str) -> str | None:
    """The version of the candidate a typed formula is, if it is one: typing out a formula Gaia found isn't
    writing your own."""
    for vid, v in variants.items():
        if same_formula(variant_sql(v["expression"], list(v["filters"])), sql):
            return str(vid)
    if cand.get("proposed_sql") and same_formula(cand["proposed_sql"], sql):
        return PROPOSED_FORMULA
    return None


def _own_formula_ok(current: Row | None, actor: Actor, name: str) -> None:
    """Whether ``actor`` can save their own formula under this name: not over someone else's waiting one."""
    if current is None or current["status"] not in items.WAITING:
        return
    if str(current.get("proposed_by")) != f"user:{actor.name}":
        raise ValueError(f"{name} already has a change waiting for review; decide that first")


def _own_formula(
    g: Gaia,
    rv: ReviewService,
    actor: Actor,
    current: Row | None,
    *,
    kid: str,
    name: str,
    asset: str,
    sql: str,
    dims: list[dict[str, str]],
    definition: str,
    note: str | None,
    why: str,
    unit: str | None = None,
) -> Row:
    """Save a formula its author can't certify (D-198): as a change to the certified KPI of that name, which
    stays in use meanwhile, or as a KPI written by hand."""
    if current is not None and (
        current["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)
        or items.standing_version(g.store, "kpi", current) is not None  # their own change, already waiting
    ):
        return rv.propose_formula(
            current,
            actor,
            {
                "name": name,
                "expression_sql": sql,
                "dimensions_json": items.dumps(dims),
                "business_definition": definition,
                **_unit(g, asset, sql, unit),
            },
            note=note,
        )
    return _by_hand(
        g,
        actor,
        current,
        kid=kid,
        name=name,
        asset=asset,
        sql=sql,
        dims=dims,
        definition=definition,
        why=why,
        unit=unit,
    )


def _by_hand(
    g: Gaia,
    actor: Actor,
    current: Row | None,
    *,
    kid: str,
    name: str,
    asset: str,
    sql: str,
    dims: list[dict[str, str]],
    definition: str,
    why: str | None = None,
    by_gaia: bool = False,
    unit: str | None = None,
) -> Row:
    """A KPI row written by hand: it waits in the review queue for someone other than its author (D-135)."""
    wrote = (
        f"Gaia wrote the formula from what {actor.name} said it should be"
        if by_gaia
        else f"written by hand by {actor.name}"
    )
    row: Row = {
        "kpi_id": kid,
        "name": name,
        "business_definition": definition.strip(),
        "expression_sql": sql,
        "expression_dax": None,
        "source_asset": asset,
        "dimensions_json": items.dumps(dims),
        "owner": None,
        "certified_at": None,
        "status": Status.PROPOSED.value,
        "confidence": 1.0,
        "evidence_json": items.dumps([wrote, *([why] if why else [])]),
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
        **_unit(g, asset, sql, unit),
    }
    return items.add_version(
        g.store, "kpi", current, row, actor=actor.name, actor_type=ActorType.USER, action="define"
    )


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
    resolved: list[tuple[KPIChoice, str, list[dict[str, str]], str | None]] = []
    for c in choices:
        _new_name(g, asset, c.name)
        found: str | None = c.variant
        if c.expression_sql:
            sql = c.expression_sql
        elif c.variant:
            v = variants.get(c.variant)
            if v is None:
                raise ValueError(f"{candidate_id} has no variant {c.variant} (it has {', '.join(variants)})")
            sql = variant_sql(v["expression"], list(v["filters"]))
        elif cand.get("proposed_sql"):
            sql, found = str(cand["proposed_sql"]), PROPOSED_FORMULA
        else:
            raise ValueError(f"{c.name}: give a variant or the SQL")
        sql = (checked_formula if c.expression_sql else check_measure)(g, asset, sql)
        if c.expression_sql:
            found = _found(cand, variants, sql)
            if found is None:
                _own_formula_ok(items.get_current(g.store, "kpi", kpi_id(asset, c.name)), actor, c.name)
        dims_in = (
            c.dimensions
            if c.dimensions is not None
            else items.loads(cand.get("proposed_dimensions_json"), [])
        )
        if not dims_in and c.variant and variants.get(c.variant, {}).get("time_column"):
            dims_in = [variants[c.variant]["time_column"]]
        dims = clean_dimensions(g, asset, list(dims_in or []))
        resolved.append((c, sql, dims, found))

    certified = [(c, found) for c, _, _, found in resolved if found]
    chosen = ", ".join(
        f"{c.name} = {_version_words(found)}" if found else f"{c.name} = {actor.name}'s own formula"
        for c, _, _, found in resolved
    )
    approval: Approval | None = None
    roles = rv.roles_for(actor, asset)
    if cand["status"] == Status.APPROVED.value or not certified:
        # Approved earlier without a version being chosen (D-065): finish it, with the same permission check.
        # The same check when nothing Gaia found is chosen: the candidate then stays as it is.
        if cand["status"] not in (*items.WAITING, Status.APPROVED.value):
            raise AlreadyDecided(cand)
        rv._require(actor, cand, "kpi_candidate", action="approve")
        approval = rv._approval(actor, cand, "kpi_candidate", "certify", on_behalf)
    else:
        first = next((f for _, f in certified if f in variants), None)
        rv.approve(
            "kpi_candidate",
            candidate_id,
            actor,
            note=note or f"certified: {chosen}",
            edits={"recommended_variant": first or cand["recommended_variant"]},
            on_behalf=on_behalf,
        )
    out: list[Row] = []
    cand_now = items.get_current(g.store, "kpi_candidate", candidate_id) or cand
    lineage = ai_lineage.Lineage(
        _drafting_call(g, candidate_id), ai_lineage.ref("kpi_candidate", candidate_id, cand_now["version"])
    )
    owner = kpi_owner(actor, cand, roles, on_behalf)  # D-134: the business owner, not an overriding admin
    for c, sql, dims, found in resolved:
        kid = kpi_id(asset, c.name)
        current = items.get_current(g.store, "kpi", kid)
        definition = c.definition or _default_definition(cand, c, variants)
        if not found:
            # Their own formula, not a version Gaia found: saved as theirs, and someone else approves it.
            out.append(
                _own_formula(
                    g,
                    rv,
                    actor,
                    current,
                    kid=kid,
                    name=c.name.strip(),
                    asset=asset,
                    sql=sql,
                    dims=dims,
                    definition=definition,
                    note=note,
                    why=f"written while deciding the candidate {cand['kpi_name']}",
                    unit=c.unit,
                )
            )
            continue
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
                    f"chosen: {_version_words(found)}"
                    + (f" (used {variants[found]['usage_count']} times)" if found in variants else ""),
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
            **_unit(g, asset, sql, c.unit),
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
        out.append(_as_published(g, rv, new))
    return out


def _suggested(g: Gaia, cand: Row) -> Row:
    """The version Gaia suggested, which the definition and the reason belong to. Approving wrote the version the
    person picked over it (D-261)."""
    drafts = [
        h
        for h in items.history(g.store, "kpi_candidate", str(cand["candidate_id"]))
        if str(h.get("proposed_by") or "").startswith("ai:") and h.get("recommended_variant")
    ]
    same = [h for h in drafts if h.get("proposed_definition") == cand.get("proposed_definition")]
    return {"recommended_variant": same[-1]["recommended_variant"]} if same else {}


def choose_again(g: Gaia, rv: ReviewService, candidate_id: str, actor: Actor) -> tuple[Row, list[Row]]:
    """(the candidate, waiting again with all its versions; the KPIs made from it, now retired). For someone who may
    decide it (D-258)."""
    cand = items.get_current(g.store, "kpi_candidate", candidate_id)
    if cand is None:
        raise KeyError(f"no KPI candidate {candidate_id}")
    if cand["status"] != Status.APPROVED.value:
        raise ValueError("No version of this KPI is official, so there is nothing to take back.")
    rv._require(actor, cand, "kpi_candidate", action="approve")
    made = g.store.select("gaia_kpis", {"is_current": True, "proposed_by": f"candidate:{candidate_id}"})
    live = (Status.APPROVED.value, Status.PUBLISHED.value, Status.DRIFTED.value)
    gone = [
        rv.retire("kpi", str(k["kpi_id"]), actor, reason="Its official version is being chosen again.")
        for k in made
        if k["status"] in live
    ]
    back = Status.NEEDS_OWNER if cand.get("assigned_role") == Role.OWNER.value else Status.PROPOSED
    row = items.add_version(
        g.store,
        "kpi_candidate",
        cand,
        {
            **cand,
            **_suggested(g, cand),
            "status": back.value,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
        },
        actor=actor.name,
        actor_type=ActorType.USER,
        action="undo",
    )
    return row, gone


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
    unit: str | None = None,
    name: str | None = None,
    back: Row | None = None,
) -> Row:
    """Correct a certified KPI (often one that couldn't publish) as a new version; it publishes again. ``back``: the
    earlier version this puts back, whose meaning and unit count as they are, also when it has none.

    A formula the person changed isn't approved here: it is saved as their proposal and someone else approves
    it (D-198). The meaning and the breakdowns alone, and the fix Gaia found for a failed publish (which the
    person approves and didn't write), stay one step."""
    current = items.get_current(g.store, "kpi", kpi)
    if current is None:
        raise ValueError(f"no KPI {kpi}")
    if current["status"] in items.WAITING:
        raise ValueError("This KPI is waiting for review. Approve or reject it there first.")
    if current["status"] in (Status.REJECTED.value, Status.RETIRED.value):
        raise ValueError("This KPI was removed. Reopen it first.")
    rv._require(actor, current, "kpi", action="approve")
    asset = str(current["source_asset"])
    name = str(current["name"]) if name is None else name.strip()
    if name != current["name"]:
        name_is_free(g.store, asset, kpi, name)
    # words and breakdowns alone don't have to wait for a table that gives nothing today
    same = same_formula(expression_sql, current["expression_sql"])
    sql = (check_measure if same else checked_formula)(g, asset, expression_sql)
    dims = clean_dimensions(g, asset, dimensions)
    meaning = definition.strip() or current["business_definition"]
    counted = unit_after(g, current, sql, unit) if not same else {}
    if same and unit is not None:
        counted = _unit(g, asset, sql, unit)
    if back is not None:
        meaning = back.get("business_definition")
        counted = items.existing(g.store, "gaia_kpis", {"unit": back.get("unit")})
    if not same_formula(sql, current["expression_sql"]) and not _gaias_fix(current, sql):
        return rv.propose_formula(
            current,
            actor,
            {
                "name": name,
                "expression_sql": sql,
                "dimensions_json": items.dumps(dims),
                "business_definition": meaning,
                **counted,
            },
            note=note or None,
        )
    approval = rv._approval(actor, current, "kpi", "fix")
    row: Row = {
        **current,
        "name": name,
        "expression_sql": sql,
        "dimensions_json": items.dumps(dims),
        "business_definition": meaning,
        "status": Status.APPROVED.value,
        "reviewer": actor.name,
        "reviewed_at": items.now(),
        "review_note": note or ("fixed after a failed publish" if current.get("publish_error") else None),
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
        **items.existing(g.store, "gaia_kpis", {"publish_fix_json": None}),
        **counted,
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
    return _as_published(g, rv, new)


def _as_published(g: Gaia, rv: ReviewService, new: Row) -> Row:
    """The KPI after its approval, with how publishing went where that is done on the spot. In the app on
    Databricks a job publishes it later, so there is nothing newer to read."""
    if getattr(rv.on_approved, "aside", False):
        return new
    return items.get_current(g.store, "kpi", str(new["kpi_id"])) or new


def read_corrected(g: Gaia, rv: ReviewService, asset: str, on: bool, actor: Actor) -> list[Row]:
    """Calculate a table's KPIs on its corrected copy, or on the loaded table again (D-218). They share one metric
    view, so they change together, and each is certified again by the person who decides: their numbers change
    though no formula does. Only someone who may approve every one of them can."""
    from gaia.services.quality import corrected_use

    rows = [
        r
        for r in g.store.select("gaia_kpis", {"source_asset": asset, "is_current": True}, order_by="name")
        if r["status"] not in (Status.REJECTED.value, Status.RETIRED.value, Status.SUPERSEDED.value)
    ]
    if open_ := [str(r["name"]) for r in rows if r["status"] in items.WAITING]:
        raise ValueError(f"Decide {', '.join(open_[:3])} first: a change to it is waiting for review.")
    if not rows:
        raise ValueError(f"{asset} has no KPIs.")
    for r in rows:
        rv._require(actor, r, "kpi", action="approve")
    with items.atomic(g.store):  # the choice and the new versions together, where the store can
        if not corrected_use.set_use(g, corrected_use.KPIS, asset, asset, on, actor.name):
            return []
        out = [_recertified(g, rv, r, on, actor) for r in rows]
    for new in out:
        if rv.on_approved:
            rv.on_approved("kpi", new)
    return out


def _recertified(g: Gaia, rv: ReviewService, r: Row, on: bool, actor: Actor) -> Row:
    return items.add_version(
        g.store,
        "kpi",
        r,
        {
            **r,
            "status": Status.APPROVED.value,
            "reviewer": actor.name,
            "reviewed_at": items.now(),
            "review_note": f"calculated on the {'corrected' if on else 'loaded'} data",
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        },
        actor=actor.name,
        actor_type=ActorType.USER,
        action="use_corrected" if on else "use_loaded",
        approval=rv._approval(actor, r, "kpi", "fix"),
    )


def _gaias_fix(current: Row, sql: str) -> bool:
    """The formula is the one Gaia found for this version's failed publish (D-164)."""
    from gaia.services.semantics.kpifix import stored_fix

    fix = stored_fix(current)
    return bool(fix and fix.get("expression_sql")) and same_formula((fix or {}).get("expression_sql"), sql)


def withdraw_kpi(g: Gaia, rv: ReviewService, kpi: str, actor: Actor, reason: str) -> Row:
    """Take a certified KPI that hasn't published out of the library, so it stops blocking anything."""
    current = items.get_current(g.store, "kpi", kpi)
    if current is None:
        raise ValueError(f"no KPI {kpi}")
    if current["status"] == Status.PUBLISHED.value:
        raise ValueError("this KPI is published; change it with Fix instead")
    if current["status"] in items.WAITING:  # rejecting it there puts a certified formula back (D-198)
        raise ValueError("this KPI is waiting for review; approve or reject it there")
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
    by_gaia: bool = False,
    unit: str | None = None,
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
    _new_name(g, source_asset, name)
    current = items.get_current(g.store, "kpi", kid)
    replaceable = (Status.REJECTED.value, Status.RETIRED.value)
    own_draft = (
        current is not None
        and current.get("status") == Status.PROPOSED.value
        and str(current.get("proposed_by")) == f"user:{actor.name}"
    )  # the author fixing their own proposal before the owner sees it
    if current is not None and current.get("status") not in replaceable and not own_draft:
        raise ValueError(f"{name} already exists on this table; change it in the library instead")
    sql = checked_formula(g, source_asset, expression_sql)
    dims = clean_dimensions(g, source_asset, list(dimensions or []))
    return _by_hand(
        g,
        actor,
        current,
        kid=kid,
        name=name,
        asset=source_asset,
        sql=sql,
        dims=dims,
        definition=definition,
        by_gaia=by_gaia,
        unit=unit,
    )
