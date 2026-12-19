"""Draft pipelines from approved mappings (spec 12.4 steps 1, 4, 5).

One pipeline per subject area (decision 3). Each target gets a staging view holding the approved
mapping SELECT and a published dataset on top of it with comments, expectations and properties."""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.pipelines import (
    RESET_ALLOWED,
    ColumnDef,
    Dataset,
    Expectation,
    Flow,
    PipelineSpec,
    code_hash,
)
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.codegen import Plan, artifact_id, build_plan, inputs_hash
from gaia.services.mapping.project import Project, load_project
from gaia.services.mapping.target import BATCH, write_mode
from gaia.services.ownership import domain_for
from gaia.services.pipelines import render
from gaia.services.profiling import _q

APPROVED = (Status.APPROVED.value, Status.PUBLISHED.value)
ACTOR = "gaia:pipe-draft"
# Same for every row of one refresh: current_timestamp() is fixed per query.
BATCH_SQL = "date_format(current_timestamp(), 'yyyyMMddHHmmss')"


@dataclass
class Target:
    project: Project
    plan: Plan
    mode: str
    artifact: dict[str, Any]
    area: str


@dataclass
class DraftStats:
    pipelines: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    waiting: dict[str, list[str]] = field(default_factory=dict)  # project -> reasons
    refused: dict[str, list[str]] = field(default_factory=dict)  # subject area -> reasons
    expectations: int = 0
    dataset_rules: int = 0


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "general"


def pipeline_id(area: str) -> str:
    return f"pl:{slug(area)}"


def canon(asset: str) -> str:
    ref = AssetRef.parse(asset)
    return ".".join(_q(p) for p in (ref.catalog, ref.schema_, ref.table))


def approved_target(g: Gaia, name: str) -> Target | list[str]:
    project = load_project(g, name)
    art = items.get_current(g.store, "map_artifact", artifact_id(project))
    if art is None or art["status"] not in APPROVED:
        return ["the mapping's code isn't approved yet"]
    plan = build_plan(g, project)
    if isinstance(plan, list):
        return plan
    mode = write_mode(g, project.model)
    if items.loads(art["validation_report_json"], {}).get("inputs_hash") != inputs_hash(plan, mode):
        return ["the mapping changed after its code was approved: approve the new code first"]
    dom = domain_for(g, plan.driving)
    return Target(project, plan, mode, art, dom.name if dom else "General")


def kind_for(t: Target) -> str | list[str]:
    if t.mode == "view":
        return "temp_view"
    if t.mode == "table":
        return "materialized_view"
    if t.mode == "append":
        return "streaming_table"
    return [
        f"{t.project.name} loads with merge (SCD type {t.project.model.load.scd_type}): AUTO CDC isn't drafted yet"
    ]


def body_sql(g: Gaia, t: Target, others: dict[str, str], *, stream: bool) -> str:
    """The approved SELECT, with the batch id, other targets as pipeline datasets, and STREAM() on the
    driving source for append targets."""
    plan = t.plan
    if stream and t.project.model.dedupe_business_key:
        # A stream can't rank all rows by key; duplicates are counted by the uniqueness check instead.
        plain = build_plan(
            g,
            dataclasses.replace(
                t.project, model=t.project.model.model_copy(update={"dedupe_business_key": False})
            ),
        )
        plan = plain if not isinstance(plain, list) else plan
    sql = plan.code_sql.replace(f"'{BATCH}'", BATCH_SQL)
    for obj, name in others.items():
        sql = sql.replace(f"{canon(obj)} AS ", "{{" + name + "}} AS ")
    if stream:
        drv = canon(plan.driving)
        sql = sql.replace(f"FROM {drv} AS ", f"FROM STREAM({drv}) AS ", 1)
    return sql


def expectations(g: Gaia, t: Target) -> tuple[list[Expectation], int]:
    """Approved row rules on the target, then the target model's own rules (12.20: without Quality)."""
    from gaia.services.quality.compiler import RuleCompileError, compile_rule, is_row_rule
    from gaia.services.quality.rules import spec_from_row

    plan, model = t.plan, t.project.model
    schema = TableSchema(
        asset=AssetRef.parse(plan.target_object),
        columns=[ColumnSchema(name=n, data_type=ty) for n, ty, _ in plan.columns],
    )
    action_for = {"error": g.cfg.pipelines.error_action, "warn": "warn"}
    out: list[Expectation] = []
    covered: set[str] = set()
    dataset_rules = 0
    rows = (
        g.store.select(
            "gaia_dq_rules", {"asset_id": plan.target_object, "is_current": True}, order_by="rule_id"
        )
        if g.store.table_exists("gaia_dq_rules")
        else []
    )
    for r in rows:
        if r["status"] not in APPROVED:
            continue
        rule = spec_from_row(r)
        if not is_row_rule(rule):
            dataset_rules += 1
            continue
        try:
            c = compile_rule(rule, schema, model.target)
        except RuleCompileError:
            continue
        out.append(
            Expectation(
                name=slug(rule.id)[:60],
                expr=f"NOT COALESCE({c.fail_expr}, FALSE)",
                action=action_for.get(rule.severity, "warn"),
                rule_id=str(r["rule_id"]),
                rule_version=int(r["version"]),
                description=str(r.get("description") or ""),
            )
        )
        if rule.type == "not_null" and rule.column:
            covered.add(rule.column.lower())
    for col in model.columns:
        if (col.required or col.business_key) and col.name.lower() not in covered:
            out.append(
                Expectation(
                    name=f"{col.name}_present",
                    expr=f"{_q(col.name)} IS NOT NULL",
                    action=g.cfg.pipelines.error_action,
                    description=f"{col.name} is {'a business key' if col.business_key else 'required'} in the target model",
                )
            )
    return out, dataset_rules


def build_spec(g: Gaia, area: str, targets: list[Target]) -> tuple[PipelineSpec, dict[str, Any]]:
    first = AssetRef.parse(targets[0].plan.target_object)
    schema = g.cfg.pipelines.dev_schema or f"{first.catalog}.{first.schema_}"
    catalog, sch = schema.split(".", 1)
    others = {t.plan.target_object: t.project.model.target for t in targets}
    datasets: list[Dataset] = []
    extra: dict[str, Any] = {"expectations": 0, "dataset_rules": 0, "problems": []}
    for t in targets:
        kind = kind_for(t)
        if isinstance(kind, list):
            extra["problems"] += kind
            continue
        name = t.project.model.target
        mine = {k: v for k, v in others.items() if v != name}
        exps, n_ds = expectations(g, t)
        extra["expectations"] += len(exps)
        extra["dataset_rules"] += n_ds
        cols = [
            ColumnDef(name=n, type=ty, comment=" ".join((d or "").split())) for n, ty, d in t.plan.columns
        ]
        comment = " ".join(
            x
            for x in (
                t.project.model.description,
                f"Built by GAIA from mapping {t.project.name} v{t.artifact['version']}"
                + (f", approved by {t.artifact['reviewer']}." if t.artifact.get("reviewer") else "."),
            )
            if x
        )
        props = {
            "gaia.mapping_project": t.project.project_id,
            "gaia.mapping_version": str(t.artifact["version"]),
        }
        if t.project.model.load.scd_type == 2:
            props[RESET_ALLOWED] = "false"
        if kind == "temp_view":
            datasets.append(
                Dataset(
                    name=name,
                    layer="silver",
                    kind="temp_view",
                    sql=body_sql(g, t, mine, stream=False),
                    expectations=exps,
                    comment=comment,
                    target=t.plan.target_object,
                )
            )
            continue
        stream = kind == "streaming_table"
        stg = f"stg_{name}"
        datasets.append(
            Dataset(
                name=stg,
                layer="staging",
                kind="temp_view",
                sql=body_sql(g, t, mine, stream=stream),
                comment=f"Approved mapping SELECT for {name}",
            )
        )
        common = {
            "layer": "silver",
            "expectations": exps,
            "comment": comment,
            "columns": cols,
            "properties": props,
            "target": t.plan.target_object,
        }
        if stream:
            drv = AssetRef.parse(t.plan.driving).table
            datasets.append(
                Dataset(
                    name=name,
                    kind="streaming_table",
                    flows=[Flow(name=f"{name}_from_{drv}", sql="SELECT * FROM {{stream:" + stg + "}}")],
                    **common,
                )
            )
        else:
            datasets.append(
                Dataset(name=name, kind="materialized_view", sql="SELECT * FROM {{" + stg + "}}", **common)
            )
    p = g.cfg.pipelines
    spec = PipelineSpec(
        pipeline_id=pipeline_id(area),
        name=f"gaia_{slug(area)}",
        subject_area=area,
        catalog=catalog,
        schema_=sch,
        datasets=datasets,
        schedule=p.schedule,
        timezone=p.timezone,
        run_as=p.run_as_dev,
        project_ids=[t.project.project_id for t in targets],
        configuration={"gaia.pipeline_id": pipeline_id(area)},
    )
    return spec, extra


def owned_elsewhere(g: Gaia, pid: str, objects: list[str]) -> list[str]:
    """Targets another current pipeline already writes (12.8 ownership rule)."""
    out = []
    for p in g.store.select("gaia_pipelines", {"is_current": True}):
        if p["pipeline_id"] == pid or p["status"] in (Status.RETIRED.value, Status.REJECTED.value):
            continue
        spec = PipelineSpec.model_validate_json(p["spec_json"])
        theirs = {d.target for d in spec.published() if d.target}
        out += [f"{o} is written by pipeline {p['name']}" for o in objects if o in theirs]
    return out


def draft(g: Gaia, projects: list[str], *, actor: str = ACTOR) -> DraftStats:
    stats = DraftStats()
    groups: dict[str, list[Target]] = {}
    for name in projects:
        t = approved_target(g, name)
        if isinstance(t, list):
            stats.waiting[name] = t
            continue
        groups.setdefault(t.area, []).append(t)
    for area, targets in groups.items():
        pid = pipeline_id(area)
        spec, extra = build_spec(g, area, targets)
        clash = owned_elsewhere(g, pid, [d.target for d in spec.published() if d.target])
        if clash or not spec.published():
            stats.refused[area] = clash + extra["problems"] or ["nothing to build"]
            continue
        stats.expectations += extra["expectations"]
        stats.dataset_rules += extra["dataset_rules"]
        if extra["problems"]:
            stats.waiting.update({area: extra["problems"]})
        if save(g, spec, actor=actor):
            stats.pipelines.append(spec.name)
        else:
            stats.unchanged.append(spec.name)
    return stats


def header(spec: PipelineSpec, version: int) -> str:
    return f"Generated by GAIA · pipeline {spec.name} v{version} · edit in GAIA, not here"


def save(g: Gaia, spec: PipelineSpec, *, actor: str) -> bool:
    """Store the draft as new versions of the pipeline, its code and its expectations. False if unchanged."""
    pid = spec.pipeline_id
    cur = items.get_current(g.store, "pipeline", pid)
    version = int(cur["version"]) + 1 if cur else 1
    carry_actions(g, spec)
    files = render.files(spec, header(spec, version))
    h = code_hash({k: v.split("\n", 1)[1] for k, v in files.items()})  # the version line doesn't count
    if cur is not None and cur["code_hash"] == h and cur["status"] not in (Status.REJECTED.value,):
        return False
    p = g.cfg.pipelines
    review = _review_fields(Role.ENGINEER)
    items.add_version(
        g.store,
        "pipeline",
        cur,
        {
            "pipeline_id": pid,
            "name": spec.name,
            "subject_area": spec.subject_area,
            "project_ids_json": items.dumps(spec.project_ids),
            "style": spec.style,
            "environments_json": items.dumps(["dev", "prod"]),
            "schedule": spec.schedule,
            "timezone": spec.timezone,
            "run_as_json": items.dumps({"dev": p.run_as_dev, "prod": p.run_as_prod}),
            "deploy_mode": p.deploy_mode(),
            "spec_json": spec.model_dump_json(by_alias=True),
            "spec_hash": spec.spec_hash(),
            "code_hash": h,
            "deployed_json": cur["deployed_json"] if cur else items.dumps({}),
            "monthly_cost_alert": cur["monthly_cost_alert"] if cur else p.monthly_cost_alert,
            "confidence": 0.8,
            "evidence_json": items.dumps(
                [f"{len(spec.published())} tables from {len(spec.project_ids)} approved mapping(s)"]
            ),
            "rationale": "Nothing is deployed until the code is approved.",
            **review,
        },
        actor=actor,
        actor_type=ActorType.SERVICE,
        action="propose:pipeline",
    )
    aid = f"{pid}:code"
    prev = items.get_current(g.store, "pipeline_artifact", aid)
    old_files = items.loads(prev["files_json"], {}) if prev else {}
    items.add_version(
        g.store,
        "pipeline_artifact",
        prev,
        {
            "artifact_id": aid,
            "pipeline_id": pid,
            "pipeline_version": version,
            "files_json": items.dumps(files),
            "code_hash": h,
            "diff_text": diff(old_files, files),
            "validation_report_json": items.dumps({}),
            "cost_estimate_json": items.dumps({}),
            "change_class": "new" if prev is None else "compatible",
            "change_reasons_json": items.dumps([]),
            "approvals_needed_json": items.dumps(["engineer"]),
            "confidence": 0.8,
            "evidence_json": items.dumps([f"{len(files)} SQL files"]),
            "rationale": "Approve to deploy to dev and validate.",
            **review,
        },
        actor=actor,
        actor_type=ActorType.SERVICE,
        action="propose:pipeline_code",
    )
    now = items.now()
    g.store.insert(
        "gaia_pipeline_datasets",
        [
            {
                "pipeline_id": pid,
                "pipeline_version": version,
                "dataset": d.name,
                "layer": d.layer,
                "kind": d.kind,
                "target_object": d.target,
                "keys_json": items.dumps(d.keys),
                "sequence_by": d.sequence_by,
                "scd_type": d.scd_type,
                "upstreams_json": items.dumps(d.upstreams()),
                "resettable": d.resettable(),
                "created_at": now,
            }
            for d in spec.datasets
        ],
    )
    save_expectations(g, spec, actor=actor)
    return True


def _same(cur: dict[str, Any] | None, e: Expectation) -> bool:
    return bool(cur and cur["rule_version"] == e.rule_version and cur["expectation_sql"] == e.expr)


def carry_actions(g: Gaia, spec: PipelineSpec) -> None:
    """A person's approved action wins over the default while the rule is unchanged."""
    for d in spec.datasets:
        for e in d.expectations:
            cur = items.get_current(g.store, "pipeline_expectation", f"{spec.pipeline_id}:{d.name}:{e.name}")
            if cur and _same(cur, e) and cur["status"] in APPROVED:
                e.action = cur["action"]


def save_expectations(g: Gaia, spec: PipelineSpec, *, actor: str) -> None:
    """One reviewable row per expectation; unchanged ones keep their version and status."""
    seen = set()
    for d in spec.datasets:
        for e in d.expectations:
            eid = f"{spec.pipeline_id}:{d.name}:{e.name}"
            seen.add(eid)
            cur = items.get_current(g.store, "pipeline_expectation", eid)
            if _same(cur, e) and cur and cur["action"] == e.action:
                continue
            items.add_version(
                g.store,
                "pipeline_expectation",
                cur,
                {
                    "expectation_id": eid,
                    "pipeline_id": spec.pipeline_id,
                    "dataset": d.name,
                    "rule_id": e.rule_id,
                    "rule_version": e.rule_version,
                    "expectation_name": e.name,
                    "expectation_sql": e.expr,
                    "action": e.action,
                    "description": e.description,
                    "confidence": 0.9,
                    "evidence_json": items.dumps([e.description] if e.description else []),
                    "rationale": _why(e.action),
                    **_review_fields(Role.ENGINEER),
                },
                actor=actor,
                actor_type=ActorType.SERVICE,
                action="propose:expectation",
            )
    for r in g.store.select(
        "gaia_pipeline_expectations", {"pipeline_id": spec.pipeline_id, "is_current": True}
    ):
        if r["expectation_id"] not in seen and r["status"] not in (Status.RETIRED.value,):
            items.set_status(
                g.store,
                "pipeline_expectation",
                r,
                Status.RETIRED,
                actor=actor,
                actor_type=ActorType.SERVICE,
                check=False,
            )


def _why(action: str) -> str:
    return {
        "quarantine": "Error-severity rule: failing rows are kept aside with the reason; good rows keep loading.",
        "warn": "Warning rule: rows are kept and counted.",
        "drop": "Failing rows are dropped and counted.",
        "fail": "The update stops if any row fails.",
    }[action]


def _review_fields(role: Role) -> dict[str, Any]:
    return {
        "status": Status.PROPOSED.value,
        "proposed_by": ACTOR,
        "proposed_at": items.now(),
        "assigned_role": role.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }


def diff(old: dict[str, str], new: dict[str, str]) -> str:
    import difflib

    out: list[str] = []
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name, ""), new.get(name, "")
        if a != b:
            out += difflib.unified_diff(
                a.splitlines(keepends=True)[1:], b.splitlines(keepends=True)[1:], f"a/{name}", f"b/{name}"
            )
    return "".join(out)


def load_spec(g: Gaia, pid: str) -> PipelineSpec:
    cur = items.get_current(g.store, "pipeline", pid)
    if cur is None:
        raise KeyError(f"no pipeline {pid}")
    return PipelineSpec.model_validate(json.loads(cur["spec_json"]))
