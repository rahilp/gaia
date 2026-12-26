"""Row filters (spec 10.8 #4): which source rows are in scope. Profiling finds candidates, the model words
them, the engine measures each one, people approve."""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlglot import exp

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import RowFilterDraftResponse, RowFiltersResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.nested import parts_of, written
from gaia.domain.review import route_proposal
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import business_rules, items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping import affected, copies
from gaia.services.mapping.listrows import list_rows, source_columns
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.sqlbuild import ExprError, main_table, qualify_expr
from gaia.services.masking import HIDDEN_VALUES, Sensitivity, prompt_top_values, prompt_value
from gaia.services.profiling import _q, profile_from_rows

log = logging.getLogger(__name__)
PURPOSE = "row_filters"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
STATUS_NAME = re.compile(r"(^|_)(STATUS|STAT|STS|STATE_CD|ACTIVE)(_|$)", re.I)
FLAG_NAME = re.compile(r"(TEST|DEL(ETED)?|PURGED?|VOID(ED)?|DUMMY)", re.I)
# the same words as a condition Spark runs, without a backslash that has to survive two kinds of quoting
TEST_ROWS = "UPPER({col}) RLIKE '(^|[^A-Z0-9_])(TEST|DUMMY)([^A-Z0-9_]|$)'"
TEST_WORDS = "Leave out rows with the word TEST or DUMMY"
MAX_SHARE = 0.5  # a filter that drops more than half the rows is a scope question, not a cleanup


def filter_id(project: Project, asset_id: str, n: int) -> str:
    return f"{project.project_id}:{asset_id.lower()}:filter{n}"


def observations(g: Gaia, project: Project, purpose: str = "") -> list[dict[str, Any]]:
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
            status = STATUS_NAME.search(col) and ASKS_NO_DELETED.search(purpose)
            if FLAG_NAME.search(col) or status:
                v = sens.verdict(aid, col)
                if v.sensitive or v.secret:  # HIV_STATUS says something about a person, and not about the row
                    continue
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
                            "kind": "status" if status else "flag",
                            "rows_total": total,
                            "values": [{"value": x["v"], "rows": int(x["n"])} for x in vals],
                        }
                    )
                continue
            hit = g.engine.sql(
                f"SELECT COUNT(*) AS n, MIN({_q(col)}) AS example FROM {t} "
                f"WHERE {TEST_ROWS.format(col=_q(col))}"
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
                        "test_rows": TEST_ROWS.format(col=_q(col)),
                        "example": prompt_value(  # stored as evidence and sent to the model (D-119)
                            None
                            if hit["example"] is None or sens.verdict(aid, col).secret
                            else str(hit["example"]),
                            sensitive_column=sens.verdict(aid, col).sensitive,
                            privacy=g.cfg.privacy,
                        ),
                    }
                )
    return out


def applied(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, str, str]:
    """(the condition as it runs, the table it runs on, the table's alias)."""
    alias = project.aliases()[asset_id]
    cols = source_columns(g, project)[alias]
    rows = list_rows(g, project)
    # the rows the target starts from: one for each item, when it has a row for each
    t = (
        main_table(g, project, asset_id)
        if rows is not None and rows.asset_id == asset_id
        else g.engine.table_name(AssetRef.parse(asset_id))
    )
    expanded = business_rules.expand_refs(
        g.store,
        filter_sql,
        lambda ref: written(tuple(parts_of(ref)[3:])),
        {},
    )
    q, _ = qualify_expr(expanded, {alias: cols})
    return q, t, alias


def measure(g: Gaia, project: Project, asset_id: str, filter_sql: str) -> tuple[str, int, int]:
    """(filter qualified with the source alias, rows in the table, rows the filter removes)."""
    q, t, alias = applied(g, project, asset_id, filter_sql)
    cols = source_columns(g, project)[alias]
    row = g.engine.sql(
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN ({q}) THEN 1 ELSE 0 END) AS kept FROM {t} AS {alias}"
    )[0]
    total = int(row["n"] or 0)
    # RULE('id') stays a reference in the stored filter
    qualified, _ = qualify_expr(filter_sql, {alias: cols}, refs=sqlsafe.RULE_REFS)
    return qualified, total, total - int(row["kept"] or 0)


ASKS_NO_DELETED = re.compile(
    r"\b(?:no|not|without|leave out|leaving out|exclud\w+|except|never|skip\w*)\b[^.;]*\b(?:deleted|removed|purged)\b|"
    r"\b(?:active|current|live) \w+ only\b|\bonly (?:active|current|live)\b",
    re.I,
)  # the purpose says that deleted rows don't belong in the table
DELETED = re.compile(r"(^|[^A-Z])(IS_?)?(DEL(ETED?)?|PURGED?|REMOVED|VOID(ED)?)([^A-Z]|$)", re.I)


def beyond(g: Gaia, project: Project, asset_id: str, one: str, others: list[str]) -> int:
    """How many rows ``one`` leaves out that none of ``others`` does (conditions over the source's alias)."""
    q, t, alias = applied(g, project, asset_id, one)
    kept = [f"COALESCE(({applied(g, project, asset_id, o)[0]}), FALSE)" for o in others]
    where = " AND ".join([f"NOT COALESCE(({q}), FALSE)", *kept])
    return int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {t} AS {alias} WHERE {where}")[0]["n"] or 0)


def drop_twins(g: Gaia, project: Project) -> int:
    """Take back a waiting draft that leaves out only rows another filter leaves out already: a person was asked about
    the same 25 rows twice. An approved filter stands before a waiting one, then the one that leaves out most."""
    rows = [
        r
        for r in current(g, project)
        if r.get("branch_id") == (project.item_prefix if project.branch else None)
    ]
    n = 0
    for asset in {str(r["asset_id"]) for r in rows}:
        stands: list[str] = []
        mine = [r for r in rows if r["asset_id"] == asset]
        for r in sorted(
            mine,
            key=lambda r: (
                r["status"] not in APPROVED,
                not str(r.get("proposed_by") or "").startswith("user:"),
                -int(r.get("rows_removed") or 0),
                -float(r.get("confidence") or 0),
            ),
        ):
            sql = str(r["filter_sql"])
            drafted = r["status"] in items.WAITING and str(r.get("proposed_by") or "").startswith("ai:")
            try:
                # one that leaves out nothing yet was asked for in the purpose, for the rows still to come
                twin = (
                    bool(stands)
                    and drafted
                    and int(r.get("rows_removed") or 0) > 0
                    and beyond(g, project, asset, sql, stands) == 0
                )
            except Exception:  # one that doesn't run any more says so on its own card
                continue
            if not twin:
                stands.append(sql)
                continue
            items.set_status(
                g.store,
                "map_filter",
                r,
                Status.SUPERSEDED,
                actor="rule:row-filters",
                actor_type=ActorType.SERVICE,
                extra={"review_note": "Another filter leaves out the same rows already."},
                check=False,
            )
            n += 1
    return n


def _only_test_rows(
    g: Gaia, project: Project, obs: list[dict[str, Any]], asset_id: str, filter_sql: str
) -> str:
    """The filter, or Gaia's own condition for the same column when the filter also leaves out rows without a test
    word. The model may only see the shape of a name, and a pattern made from it takes real names too (D-244)."""
    alias = project.aliases()[asset_id]
    cols = {alias: source_columns(g, project)[alias]}
    said = {c.name.lower() for c in sqlsafe.parse_one(filter_sql).find_all(exp.Column)}
    found = [
        o
        for o in obs
        if o["asset_id"] == asset_id and o["kind"] == "test_values" and str(o["column"]).lower() in said
    ]
    if not found or len(said) != 1:
        return filter_sql
    mine = f"NOT COALESCE({found[0]['test_rows']}, FALSE)"
    q, _ = qualify_expr(f"COALESCE({filter_sql}, FALSE) OR NOT ({mine})", cols)
    t = g.engine.table_name(AssetRef.parse(asset_id))
    row = g.engine.sql(f"SELECT SUM(CASE WHEN ({q}) THEN 0 ELSE 1 END) AS real FROM {t} AS {alias}")[0]
    return mine if int(row["real"] or 0) else filter_sql


def current(g: Gaia, project: Project, *, approved_only: bool = False) -> list[dict[str, Any]]:
    """The filters that have a condition. Leaving exact copies out has none (``copies``)."""
    rows = g.store.select(
        "gaia_map_filters", {"project_id": project.project_id, "is_current": True}, order_by="filter_id"
    )
    keep = APPROVED if approved_only else APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
    return [r for r in rows if r["status"] in keep and not copies.is_copies(r)]


@ai_lineage.scoped
def propose_filters(
    g: Gaia, gateway: Gateway, project: Project, owner: str, stats: Any, driving: str | None = None
) -> list[dict[str, Any]]:
    obs = observations(g, project, project.model.purpose or "")
    if not obs:
        return _deleted_too(g, gateway, project, driving or project.sources[0], [], stats)
    ctx = {
        "target": {
            "name": project.entity,
            "description": project.model.description,
            "grain": project.model.grain,
            "purpose": project.model.purpose,
        },
        "sources": project.sources,
        "observations": obs,
        "hidden_values": HIDDEN_VALUES,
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
            safe = _only_test_rows(g, project, obs, aid, f.filter_sql)
            q, total, removed = measure(g, project, aid, safe)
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
            "description": f.description if safe == f.filter_sql else TEST_WORDS,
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
                    *([said] if (said := affected.by_filter(g, project, aid, q)) else []),
                ]
            ),
            "rationale": f.rationale
            if safe == f.filter_sql
            else "Gaia's draft would also have left out rows that don't say test, so it looks for the word itself.",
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
        with items.decision_stands(f"row filter {row['filter_id']}"):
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
    out += _deleted_too(g, gateway, project, driving or project.sources[0], out, stats)
    if drop_twins(g, project):
        live = {str(r["filter_id"]) for r in current(g, project)}
        out = [r for r in out if str(r["filter_id"]) in live]
    return out


def _deleted_too(
    g: Gaia, gateway: Gateway, project: Project, driving: str, found: list[dict[str, Any]], stats: Any
) -> list[dict[str, Any]]:
    """The purpose says no deleted rows, and no draft leaves them out: Gaia writes that filter from the words, for the
    main table. Its codes may hold it ("X: purged") where no column is named after it."""
    said = ASKS_NO_DELETED.search(" ".join([project.model.purpose or "", project.model.description or ""]))
    every = [*found, *current(g, project)]
    if said is None or any(
        DELETED.search(str(f.get("filter_sql") or ""))
        or re.search(r"delet|purg|remov", str(f.get("description")), re.I)
        for f in every
    ):
        return []
    try:
        row = filter_from_words(
            g, gateway, project, driving, "Leave out deleted rows", f"ai:{g.llm_backend.name}"
        )
    except (ValueError, KeyError, AIFailed) as e:  # nothing in the data says which rows are deleted
        log.info("no filter for deleted rows: %s", scrub_error(e, 200))
        return []
    finally:
        stats.llm_calls += 1
    return [row]


def add_filter(
    g: Gaia,
    project: Project,
    asset_id: str,
    filter_sql: str,
    description: str,
    actor: str,
    *,
    ai: tuple[str, str, float] | None = None,
) -> dict[str, Any]:
    """A filter typed by a person, or written by the model from their words (``ai``: who, rationale, confidence):
    measured, then proposed for review."""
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
        "confidence": ai[2] if ai else 1.0,
        "evidence_json": items.dumps(
            [
                f"leaves out {removed:,} of {total:,} {AssetRef.parse(aid).table} rows"
                + (f" ({removed / total:.1%})" if total else ""),
                *([said] if (said := affected.by_filter(g, project, aid, q)) else []),
            ]
        ),
        "rationale": ai[1] if ai else "Added by a person.",
        "proposed_by": ai[0] if ai else f"user:{actor}",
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
        g.store,
        "map_filter",
        None,
        row,
        actor=actor,
        actor_type=ActorType.AI if actor.startswith("ai:") else ActorType.USER,
        action="add:filter",
    )
    return row


DRAFT = "row_filter_draft"
MAX_TRIES = 3
MAX_CONFIDENCE = 0.85  # the person checks what the model wrote: never in "approve all confident"


def _draft_context(g: Gaia, project: Project, asset_id: str, words: str) -> dict[str, Any]:
    sens = Sensitivity(g)
    privacy = g.cfg.privacy
    meanings = source_meanings(g, asset_id)
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    cols = []
    for c, typ in (SchemaCache(g).columns(asset_id) or {}).items():
        m = meanings.get(c.lower()) or {}
        p = prof.column(c) if prof else None
        cols.append(
            {
                "name": c,
                "data_type": str(typ),
                "business_name": m.get("business_name"),
                "description": m.get("description"),
                "top_values": prompt_top_values(
                    [v.model_dump() for v in p.top_values[:10]],
                    sensitive_column=sens.verdict(asset_id, c, stored=p.sensitive).sensitive,
                    privacy=privacy,
                )
                if p and privacy.send_samples
                else [],
            }
        )
    return {
        "request": words[:500],
        "target": {"name": project.entity, "description": project.model.description},
        "asset_id": asset_id,
        "hidden_values": HIDDEN_VALUES,
        "columns": cols,
        "business_rules": [
            {"rule_id": r["rule_id"], "name": r["name"], "statement": r["statement"]}
            for r in g.store.select("gaia_business_rules", {"is_current": True})
            if r["status"] in APPROVED
        ][:30],
    }


@ai_lineage.scoped
def filter_from_words(
    g: Gaia, gateway: Gateway, project: Project, asset_id: str, words: str, actor: str
) -> dict[str, Any]:
    """A person says which rows to leave out; the model writes the condition and the engine measures it. A
    condition that fails, or leaves out no rows or every row, goes back to the model (D-161)."""
    known = {a.lower(): a for a in project.sources}
    aid = known.get(asset_id.lower())
    if aid is None:
        raise ValueError(f"{asset_id} is not a source of this project.")
    ctx = _draft_context(g, project, aid, words)
    tried: list[dict[str, str]] = []
    for _ in range(MAX_TRIES):
        resp = gateway.complete_json(
            DRAFT, render(DRAFT, {**ctx, "already_tried": tried}), RowFilterDraftResponse
        )
        sql = (resp.filter_sql or "").strip()
        if not sql:
            raise ValueError(
                f"Gaia couldn't turn that into a filter. {resp.question or 'Say which rows to leave out.'}"
            )
        try:
            _, total, removed = measure(g, project, aid, sql)
        except Exception as e:
            tried.append({"filter_sql": sql, "result": scrub_error(str(e).splitlines()[0], 200)})
            continue
        if removed == 0 or removed == total:
            tried.append({"filter_sql": sql, "result": f"leaves out {removed:,} of {total:,} rows"})
            continue
        ai_lineage.adopt(getattr(gateway, "last_call", None))
        conf = min(resp.confidence, MAX_CONFIDENCE)
        by = f"ai:{g.llm_backend.name}:{versioned(DRAFT)}"
        return add_filter(
            g, project, aid, sql, resp.description or words, actor, ai=(by, resp.rationale or words, conf)
        )
    last = tried[-1]
    raise ValueError(
        f"Gaia tried {len(tried)} conditions and none worked. The last one, {last['filter_sql']}: {last['result']}."
    )
