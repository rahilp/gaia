"""Draft pipelines from approved mappings (spec 12.4 steps 1, 4, 5).

One pipeline per subject area (decision 3). Each target gets a staging view holding the approved
mapping SELECT and a published dataset on top of it with comments, expectations and properties."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.evidence import canonical_time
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
from gaia.services.mapping import copies
from gaia.services.mapping.codegen import Plan, artifact_id, behind, build_plan, inputs_hash
from gaia.services.mapping.project import Project, load_project
from gaia.services.mapping.target import BATCH, write_mode
from gaia.services.ownership import domain_for
from gaia.services.pipelines import change, governance, ingest, masks, render
from gaia.services.profiling import _q
from gaia.services.quality import corrected_use

DELETE_HINT = re.compile(r"delet|purg|remov|active", re.I)  # a filter that leaves deleted rows out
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
    flagged: list[str] = field(default_factory=list)  # sources an engineer has to land (12.5)


def _from_mappings(tables: int, mappings: int) -> str:
    def n(x: int, one: str) -> str:
        return f"{x} {one}{'' if x == 1 else 's'}"

    return n(tables, "table") + (f" from {n(mappings, 'approved mapping')}" if mappings else "")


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


@dataclass
class Shape:
    kind: str
    layer: str = "silver"
    stream: bool = False  # the staging view reads the driving source as a stream
    note: str = ""


def _delete_filters(g: Gaia, t: Target) -> int:
    if not g.store.table_exists("gaia_map_filters"):
        return 0
    rows = g.store.select("gaia_map_filters", {"project_id": t.project.project_id, "is_current": True})
    return sum(1 for r in rows if r["status"] in APPROVED and DELETE_HINT.search(str(r["filter_sql"])))


def shape_for(g: Gaia, t: Target) -> Shape | list[str]:
    """Dataset kind from the write mode and the mapping's load pattern (spec 12.6)."""
    from gaia.services.mapping.grain import approved_aggregation

    model, load = t.project.model, t.project.model.load
    union = bool(t.plan.branch_plans)
    if approved_aggregation(g, t.project) is not None:
        kind = "temp_view" if t.mode == "view" else "materialized_view"
        return Shape(kind, "gold", note="aggregated: rebuilt as a materialized view")
    if t.mode == "view":
        return Shape("temp_view")
    if t.mode == "table":
        return Shape("materialized_view")
    if t.mode == "append":
        if corrected_use.used(g, corrected_use.PROJECT, t.project.project_id):
            return [f"{t.project.name}: {corrected_use.ONLY_NEW}"]
        if copies.left_out(g, t.project, t.plan.driving):
            table = AssetRef.parse(t.plan.driving).table
            return [
                f"{t.project.name}: it only adds new rows, so it can't tell which rows of {table} are copies of "
                "older ones. Let it load with merge, or take back the choice to leave exact copies out"
            ]
        if union:
            return [f"{t.project.name}: an append load into a union target isn't drafted; load it with merge"]
        names = {n.lower() for n, _, _ in t.plan.columns}
        wm = (load.watermark or "").lower()
        if model.dedupe_business_key and model.business_keys and wm in names:
            return Shape("auto_cdc", stream=True, note=f"one row per key, latest by {load.watermark}")
        return Shape("streaming_table", stream=True)
    if not t.plan.business_keys:
        return [f"{t.project.name} loads with merge but has no business key"]
    if load.deletes == "soft" and not _delete_filters(g, t):
        return [
            f"{t.project.name}: soft deletes need an approved row filter that leaves deleted rows out "
            "(for example IS_DELETED <> 'Y'); their absence from the snapshot closes the row"
        ]
    return Shape("auto_cdc_snapshot", note="changes found by comparing snapshots of the mapping")


def prep_sql(sql: str, others: dict[str, str], *, stream_from: str | None = None) -> str:
    """Batch id per refresh, other targets as pipeline datasets, STREAM() on the driving source."""
    sql = sql.replace(f"'{BATCH}'", BATCH_SQL)
    for obj, name in others.items():
        sql = sql.replace(f"{canon(obj)} AS ", "{{" + name + "}} AS ")
    if stream_from:
        drv = canon(stream_from)
        sql = sql.replace(f"FROM {drv} AS ", f"FROM STREAM({drv}) AS ", 1)
    return sql


def pipeline_plan(g: Gaia, t: Target, *, stream: bool, no_key: Sequence[tuple[str, str]] = ()) -> Plan:
    """The approved mapping, rebuilt for a pipeline: rows without a business key stay in, so the key
    expectation quarantines them (12.11), and a stream doesn't rank all rows by key (AUTO CDC keeps one
    row per key; otherwise the key check counts repeats). ``no_key`` (from ``expectations``) names the rows
    a check takes out for having no key: they pass the ranking and the merge by key one by one (D-199)."""
    model = t.project.model
    if stream and model.dedupe_business_key:
        model = model.model_copy(update={"dedupe_business_key": False})
    plan = build_plan(
        g, dataclasses.replace(t.project, model=model, keep_null_keys=True, no_key=tuple(no_key))
    )
    return t.plan if isinstance(plan, list) else plan


@dataclass
class Kept:
    """A table whose newer mapping code isn't approved yet, as the pipeline loads it today."""

    project: str
    project_id: str
    main: Dataset
    datasets: list[Dataset]
    outputs: list[ColumnDef]
    rules: list[str]


def kept(g: Gaia, pid: str, waiting: Sequence[str]) -> list[Kept]:
    """What the pipeline keeps loading while newer mapping code waits: the tables of these projects, from the
    pipeline's own code, else from the code a redraft is compared with. Only for a mapping whose code was
    approved before."""
    row = items.get_current(g.store, "pipeline", pid)
    if row is None:
        return []
    specs = [PipelineSpec.model_validate_json(row["spec_json"])]
    if (against := compared_with(g, pid)) and (old := spec_of(g, pid, against[0])):
        specs.append(old)
    out = []
    for name in waiting:
        project = load_project(g, name)
        past = items.history(g.store, "map_artifact", artifact_id(project))
        if not any(a["status"] in APPROVED for a in past) or past[-1]["status"] == Status.RETIRED.value:
            continue
        spec = next((s for s in specs if project.project_id in s.project_ids), None)
        if spec and (one := _part(g, spec, project)):
            out.append(one)
    return out


def _part(g: Gaia, spec: PipelineSpec, project: Project) -> Kept | None:
    """One mapping's table in a pipeline: the table, the steps that fill it and its repeated-key check."""
    target = project.model.target
    by = {d.name: d.model_copy(deep=True) for d in spec.datasets}
    main = next(
        (d for d in by.values() if d.properties.get("gaia.mapping_project") == project.project_id),
        by.get(target),
    )
    if main is None or main.name != target:  # the table has another name now, so the old code isn't for it
        return None
    names, todo = {main.name}, main.upstreams()
    while todo:
        d = by.get(todo.pop())
        if d is not None and d.layer == "staging" and d.name not in names:
            names.add(d.name)
            todo += d.upstreams()
    if f"{main.name}_key_check" in by:
        names.add(f"{main.name}_key_check")
    mine = [d for n, d in by.items() if n in names]
    for d in mine:  # the masks of today are written in again after this
        if d.masks:
            d.masks = {}
            if d is not main or d.kind.startswith("auto_cdc"):
                d.columns = []
    rules = [
        rid
        for rid in spec.post_update_rules
        if (r := items.get_current(g.store, "dq_rule", rid))
        and r["asset_id"] == main.target
        and r["status"] in APPROVED
    ]
    return Kept(project.name, project.project_id, main, mine, spec.outputs.get(target, []), rules)


def _with_kept(spec: PipelineSpec, extra: dict[str, Any], keep: Sequence[Kept]) -> None:
    """Add the kept tables to a new draft. One that reads a table the pipeline no longer has can't be kept."""
    keep = [k for k in keep if k.main.name not in {d.name for d in spec.datasets}]
    while True:
        there = {d.name for d in spec.datasets} | {d.name for k in keep for d in k.datasets}
        fits = [k for k in keep if all(set(d.upstreams()) <= there for d in k.datasets)]
        if len(fits) == len(keep):
            break
        keep = fits
    for k in keep:
        spec.datasets += k.datasets
        spec.project_ids.append(k.project_id)
        spec.outputs[k.main.name] = k.outputs
        spec.post_update_rules = sorted({*spec.post_update_rules, *k.rules})
        extra["notes"].append(
            f"{k.main.name}: keeps loading with the code that was approved before, until its newer code is approved"
        )


def branch_name(target: str, bp: Plan) -> str:
    return f"stg_{target}_{slug(str(bp.project.branch or AssetRef.parse(bp.driving).schema_))}"


def expectations(g: Gaia, t: Target) -> tuple[list[Expectation], list[str], list[tuple[str, str]]]:
    """Approved row rules on the target, then the target model's own rules (12.20: without Quality). Last,
    for each check that takes rows without a business key out of the load (quarantine, drop or fail): the key
    column and the condition that says a row has no such key (``Project.no_key``)."""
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
    dataset_rules: list[str] = []
    keys = {c.name.lower() for c in model.business_keys}
    no_key: list[tuple[str, str]] = []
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
            dataset_rules.append(str(r["rule_id"]))  # checked after each update (12.7)
            continue
        try:
            c = compile_rule(rule, schema, model.target)
        except RuleCompileError:
            continue
        action = action_for.get(rule.severity, "warn")
        out.append(
            Expectation(
                name=slug(rule.id)[:60],
                expr=f"NOT COALESCE({c.fail_expr}, FALSE)",
                action=action,
                rule_id=str(r["rule_id"]),
                rule_version=int(r["version"]),
                description=str(r.get("description") or ""),
            )
        )
        if rule.type == "not_null" and rule.column:
            covered.add(rule.column.lower())
            if rule.column.lower() in keys and action != "warn":  # blank counts too when the rule says so
                no_key.append((rule.column, f"COALESCE({c.fail_expr}, FALSE)"))
    for col in model.columns:
        if (col.required or col.business_key) and col.name.lower() not in covered:
            out.append(
                Expectation(
                    name=f"{col.name}_present",
                    expr=f"{_q(col.name)} IS NOT NULL",
                    action=g.cfg.pipelines.error_action,
                    description=f"{col.name} is never empty"
                    + (", because it identifies the row" if col.business_key else ""),
                )
            )
            if col.business_key and g.cfg.pipelines.error_action != "warn":
                no_key.append((col.name, f"{_q(col.name)} IS NULL"))
    return out, dataset_rules, no_key


def _landed_in(g: Gaia, catalog: str, schema: str) -> tuple[str, str]:
    """Where the landing pipeline puts files: mappings read them there, in every environment."""
    home = g.cfg.pipelines.dev_schema or g.cfg.mapping.target_schema
    cat, _, sch = home.partition(".")
    return (cat, sch) if sch else (catalog, schema)


def _kept(g: Gaia, area: str, schema: str) -> str:
    """A pipeline that is there already keeps the schema of the setting: its tables don't move by themselves."""
    usual = g.cfg.pipelines.dev_schema
    if not usual or schema.lower() == usual.lower():
        return schema
    row = items.get_current(g.store, "pipeline", pipeline_id(area))
    if row is None or row["status"] in (Status.RETIRED.value, Status.REJECTED.value):
        return schema
    old = PipelineSpec.model_validate_json(row["spec_json"])
    return usual if f"{old.catalog}.{old.schema_}".lower() == usual.lower() else schema


def build_spec(
    g: Gaia, area: str, targets: list[Target], keep: Sequence[Kept] = ()
) -> tuple[PipelineSpec, dict[str, Any]]:
    first = AssetRef.parse(targets[0].plan.target_object)
    schema = _kept(g, area, g.cfg.pipeline_dev_schema(f"{first.catalog}.{first.schema_}"))
    catalog, sch = schema.split(".", 1)
    others = {t.plan.target_object: t.project.model.target for t in targets}
    others |= {
        k.main.target: k.main.name for k in keep if k.main.target and k.main.name not in others.values()
    }
    names = {n.lower() for n in others.values()}
    datasets: list[Dataset] = []
    extra: dict[str, Any] = {
        "expectations": 0,
        "dataset_rules": 0,
        "problems": [],
        "notes": [],
        "post_update_rules": [],
    }
    for t in targets:
        shape = shape_for(g, t)
        if isinstance(shape, list):
            extra["problems"] += shape
            continue
        name = t.project.model.target
        mine = {k: v for k, v in others.items() if v != name}
        exps, ds_rules, no_key = expectations(g, t)
        extra["expectations"] += len(exps)
        extra["dataset_rules"] += len(ds_rules)
        extra["post_update_rules"] += ds_rules
        q_name = f"{name}_quarantine"
        if shape.note:
            extra["notes"].append(f"{name}: {shape.note}")
        for obj in corrected_use.used(g, corrected_use.PROJECT, t.project.project_id):
            if made := next((n for o, n in others.items() if o.lower() == obj), None):
                extra["notes"].append(
                    f"{name}: reads the corrected copy of {made}, which this pipeline also builds, so it gets new "
                    f"rows of {made} one update later"
                )
        cols = [
            ColumnDef(name=n, type=ty, comment=" ".join((d or "").split())) for n, ty, d in t.plan.columns
        ]
        comment = " ".join(
            x
            for x in (
                _ended(t.project.model.description),
                f"Built by GAIA from mapping {t.project.name} v{t.artifact['version']}"
                + (f", approved by {t.artifact['reviewer']}." if t.artifact.get("reviewer") else "."),
            )
            if x
        )
        props = {
            "gaia.mapping_project": t.project.project_id,
            "gaia.mapping_version": str(t.artifact["version"]),
        }
        if t.project.model.load.scd_type == 2 and shape.kind == "auto_cdc_snapshot":
            props[RESET_ALLOWED] = "false"  # a full refresh would drop the history
        # One staging view per union branch; the union SELECT then reads them (12.6).
        plan = pipeline_plan(g, t, stream=shape.stream, no_key=no_key)
        sql = plan.code_sql
        for bp in plan.branch_plans:
            bname = branch_name(name, bp)
            datasets.append(
                Dataset(
                    name=bname,
                    layer="staging",
                    kind="temp_view",
                    sql=prep_sql(bp.code_sql, mine),
                    comment=f"{bp.project.branch} branch of {name}",
                )
            )
            sql = sql.replace(bp.code_sql, "SELECT * FROM {{" + bname + "}}")
        body = prep_sql(sql, mine, stream_from=plan.driving if shape.stream else None)
        if shape.kind == "temp_view":
            datasets.append(
                Dataset(
                    name=name,
                    layer=shape.layer,
                    kind="temp_view",
                    sql=body,
                    expectations=exps,
                    comment=comment,
                    target=t.plan.target_object,
                    quarantine=q_name,
                )
            )
            datasets += key_check(name, t, shape)
            continue
        cdc = shape.kind.startswith("auto_cdc")
        stg = f"stg_{name}"
        datasets.append(
            Dataset(
                name=stg,
                layer="staging",
                kind="temp_view",
                sql=body,
                # AUTO CDC targets can't carry expectations; they are checked on the source view.
                expectations=exps if cdc else [],
                comment=f"Approved mapping SELECT for {name}",
                quarantine=q_name if cdc else None,
            )
        )
        common: dict[str, Any] = {
            "layer": shape.layer,
            "expectations": [] if cdc else exps,
            "comment": comment,
            "columns": [] if cdc else cols,
            "properties": props,
            "target": t.plan.target_object,
            "quarantine": None if cdc else q_name,
        }
        drv = AssetRef.parse(t.plan.driving).table
        audit = [n for n, _, _ in t.plan.columns if n in ("_loaded_at", "_batch_id")]
        if shape.kind == "streaming_table":
            datasets.append(
                Dataset(
                    name=name,
                    kind="streaming_table",
                    flows=[Flow(name=f"{name}_from_{drv}", sql="SELECT * FROM {{stream:" + stg + "}}")],
                    **common,
                )
            )
        elif shape.kind == "auto_cdc":
            datasets.append(
                Dataset(
                    name=name,
                    kind="auto_cdc",
                    flows=[Flow(name=f"{name}_from_{drv}", sql="SELECT * FROM {{stream:" + stg + "}}")],
                    keys=t.plan.business_keys,
                    sequence_by=_column(t.plan, t.project.model.load.watermark or ""),
                    scd_type=1,
                    **common,
                )
            )
        elif shape.kind == "auto_cdc_snapshot":
            datasets.append(
                Dataset(
                    name=name,
                    kind="auto_cdc_snapshot",
                    sql="SELECT * FROM {{" + stg + "}}",
                    keys=t.plan.business_keys,
                    scd_type=t.project.model.load.scd_type,
                    track_history_except=audit,
                    **common,
                )
            )
        else:
            datasets.append(
                Dataset(name=name, kind="materialized_view", sql="SELECT * FROM {{" + stg + "}}", **common)
            )
        datasets += key_check(name, t, shape)
    sources = [a for t in targets for a in t.project.sources] + [
        a for t in targets for bp in t.plan.branch_plans for a in bp.project.sources
    ]
    sources = [a for a in sources if a.lower() not in {o.lower() for o in others}]  # it fills those itself
    extra["sources"] = ingest.advise(g, *_landed_in(g, catalog, sch), sources, names)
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
        post_update_rules=sorted(set(extra["post_update_rules"])),
        outputs={
            t.project.model.target: change.outputs(t.plan.columns)
            for t in targets
            if any(d.name == t.project.model.target for d in datasets)
        },
    )
    return spec, extra


def _ended(said: str | None) -> str:
    """The words with a full stop, so the next sentence starts as one."""
    said = " ".join((said or "").split())
    return said if not said or said[-1] in ".!?" else f"{said}."


def build_job_spec(g: Gaia, area: str, targets: list[Target]) -> tuple[PipelineSpec, dict[str, Any]]:
    """``sql_job`` style (12.6): tables a pipeline can't own (existing tables) or a jobs-first customer. Each
    target is a check task (blocking rules stop the job before anything is written) and a write task running
    the mapping's SELECT as a MERGE or INSERT."""
    area_jobs = f"{area} jobs"
    first = AssetRef.parse(targets[0].plan.target_object)
    schema = _kept(g, area_jobs, g.cfg.home(g.cfg.pipelines.dev_schema, [first.asset_id])) or (
        f"{first.catalog}.{first.schema_}"
    )
    catalog, sch = schema.split(".", 1)
    extra: dict[str, Any] = {
        "expectations": 0,
        "dataset_rules": 0,
        "problems": [],
        "notes": [],
        "post_update_rules": [],
    }
    datasets: list[Dataset] = []
    for t in targets:
        if t.mode not in ("merge", "append"):
            extra["problems"].append(f"{t.project.name}: write mode {t.mode} isn't supported by SQL jobs")
            continue
        if not t.plan.business_keys:  # every run reads the sources whole, so it would add every row again
            extra["problems"].append(
                f"{t.project.name}: {t.plan.target_object} has no business key, so a run can't tell which rows "
                "are there already and would add all of them again. Choose the columns that tell its rows apart "
                "in the mapping, then draft the pipeline again"
            )
            continue
        exps, ds_rules, _ = expectations(g, t)
        blocking = [e.model_copy(update={"action": "fail"}) for e in exps if e.action != "warn"]
        extra["expectations"] += len(blocking)
        extra["dataset_rules"] += len(ds_rules)
        extra["post_update_rules"] += ds_rules
        datasets.append(
            Dataset(
                name=t.project.model.target,
                layer="silver",
                kind="merge_task",
                sql=t.plan.code_sql.replace(f"'{BATCH}'", BATCH_SQL),
                keys=t.plan.business_keys,
                expectations=blocking,
                target=t.plan.target_object,
                comment=t.project.model.description or "",
                properties={"gaia.write_mode": t.mode},
            )
        )
    extra["notes"].append(
        "SQL job: blocking rules stop the job before the write; warnings are reported only."
    )
    mine = {str(d.target).lower() for d in datasets}
    sources = [
        a for t in targets for a in t.project.sources if a.lower() not in mine
    ]  # it fills those itself
    extra["sources"] = ingest.advise(
        g, *_landed_in(g, catalog, sch), sources, {d.name.lower() for d in datasets}
    )
    p = g.cfg.pipelines
    spec = PipelineSpec(
        pipeline_id=pipeline_id(area_jobs),
        name=f"gaia_{slug(area_jobs)}",
        subject_area=area,
        catalog=catalog,
        schema_=sch,
        datasets=datasets,
        style="sql_job",
        schedule=p.schedule,
        timezone=p.timezone,
        run_as=p.run_as_dev,
        project_ids=[t.project.project_id for t in targets],
        configuration={"gaia.pipeline_id": pipeline_id(area_jobs)},
        post_update_rules=sorted(set(extra["post_update_rules"])),
        outputs={t.project.model.target: change.outputs(t.plan.columns) for t in targets},
    )
    return spec, extra


def key_check(name: str, t: Target, shape: Shape) -> list[Dataset]:
    """A validation dataset: one row per business key that appears more than once (12.7). For SCD 2
    only current versions count."""
    keys = t.plan.business_keys
    if not keys:
        return []
    cols = ", ".join(_q(k) for k in keys)
    current = (
        " WHERE __END_AT IS NULL"
        if shape.kind == "auto_cdc_snapshot" and t.project.model.load.scd_type == 2
        else ""
    )
    return [
        Dataset(
            name=f"{name}_key_check",
            layer="validation",
            kind="materialized_view",
            sql=f"SELECT {cols}, COUNT(*) AS rows_per_key FROM {{{{{name}}}}}{current} GROUP BY {cols} HAVING COUNT(*) > 1",
            expectations=[
                Expectation(
                    name="business_key_unique",
                    expr="rows_per_key = 1",
                    action="warn",
                    description=f"Each {' and '.join(keys)} appears once in {name}",
                )
            ],
            comment=f"Business keys that appear more than once in {name}. Empty when the target is healthy.",
        )
    ]


def _column(plan: Plan, name: str) -> str:
    """The plan's spelling of a column name."""
    return next((n for n, _, _ in plan.columns if n.lower() == name.lower()), name)


LANDING = "Landing"


def landing_spec(g: Gaia) -> PipelineSpec | None:
    """Every file drop lands in one bronze pipeline, ahead of the mappings that read it (D-089)."""
    p = g.cfg.pipelines
    if not p.file_drops:
        return None
    schema = (
        p.dev_schema or g.cfg.mapping.target_schema
    )  # mappings read these tables here in every environment
    if not schema or "." not in schema:
        return None
    catalog, sch = schema.split(".", 1)
    datasets = [ds for _, ds in ingest.bronze(g, catalog, sch)]
    for d in datasets:
        d.target = f"{catalog}.{sch}.{d.name}"
    return PipelineSpec(
        pipeline_id=pipeline_id(LANDING),
        name=f"gaia_{slug(LANDING)}",
        subject_area=LANDING,
        catalog=catalog,
        schema_=sch,
        datasets=datasets,
        schedule=p.schedule,
        timezone=p.timezone,
        run_as=p.run_as_dev,
        configuration={"gaia.pipeline_id": pipeline_id(LANDING)},
    )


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
    waiting: list[str] = []
    groups: dict[str, list[Target]] = {}
    for name in projects:
        t = approved_target(g, name)
        if isinstance(t, list):
            stats.waiting[name] = t
            waiting.append(name)
            continue
        groups.setdefault(t.area, []).append(t)
    land = landing_spec(g)
    if land is not None:
        advice = ingest.advise(g, land.catalog, land.schema_, [], set(), landing=True)
        stats.flagged += [f"{a.asset_id}: {a.gaps[0]}" for a in advice if a.gaps]
        (stats.pipelines if save(g, land, actor=actor, sources=advice) else stats.unchanged).append(land.name)
    for area, all_targets in groups.items():
        jobs = [
            t for t in all_targets if t.project.model.existing_table or g.cfg.pipelines.style == "sql_job"
        ]
        sdp = [t for t in all_targets if t not in jobs]
        for style, targets in (("sdp", sdp), ("sql_job", jobs)):
            if targets:
                _draft_area(g, area, targets, style, stats, actor, waiting)
    return stats


def _draft_area(
    g: Gaia,
    area: str,
    targets: list[Target],
    style: str,
    stats: DraftStats,
    actor: str,
    waiting: Sequence[str] = (),
) -> None:
    pid = pipeline_id(area if style == "sdp" else f"{area} jobs")
    row = items.get_current(g.store, "pipeline", pid)
    if row is not None and row["status"] == Status.RETIRED.value:
        stats.waiting[area] = ["its pipeline was retired. Reopen it to have it drafted again"]
        return
    keep = kept(g, pid, waiting)
    spec, extra = build_spec(g, area, targets, keep) if style == "sdp" else build_job_spec(g, area, targets)
    _with_kept(spec, extra, keep)
    clash = owned_elsewhere(g, pid, [d.target for d in spec.published() if d.target])
    if clash or not spec.published():
        stats.refused[spec.subject_area] = clash + extra["problems"] or ["nothing to build"]
        return
    stats.expectations += extra["expectations"]
    stats.dataset_rules += extra["dataset_rules"]
    if extra["problems"]:
        stats.waiting.update({area: extra["problems"]})
    stats.flagged += [f"{a.asset_id}: {a.gaps[0]}" for a in extra["sources"] if a.gaps]
    if save(g, spec, actor=actor, notes=extra["notes"], sources=extra["sources"]):
        stats.pipelines.append(spec.name)
    else:
        stats.unchanged.append(spec.name)


def header(spec: PipelineSpec, version: int) -> str:
    return f"Generated by GAIA · pipeline {spec.name} v{version} · edit in GAIA, not here"


def save(
    g: Gaia,
    spec: PipelineSpec,
    *,
    actor: str,
    notes: list[str] | None = None,
    sources: list[ingest.SourceAdvice] | None = None,
) -> bool:
    """Store the draft as new versions of the pipeline, its code and its expectations. False if unchanged."""
    pid = spec.pipeline_id
    cur = items.get_current(g.store, "pipeline", pid)
    version = int(cur["version"]) + 1 if cur else 1
    carry_actions(g, spec)
    masks.write_into(g, spec)
    if cur is not None and cur["status"] in APPROVED:  # the schedule a person agreed to, not the default
        spec.schedule, spec.timezone = cur["schedule"] or spec.schedule, cur["timezone"] or spec.timezone
    files = render.files(spec, header(spec, version), g.cfg.pipelines.quarantine_retention_days)
    gov = governance.governance_sql(g, spec)
    if gov:  # reviewed and shipped with the code; not built by the pipeline (D-126)
        files[governance.FILE] = f"-- {header(spec, version)}\n{gov}"
    h = code_hash({k: v.split("\n", 1)[1] for k, v in files.items()})  # the version line doesn't count
    if cur is not None and cur["code_hash"] == h and cur["status"] not in (Status.REJECTED.value,):
        save_expectations(
            g, spec, actor=actor
        )  # a check that is in the code can still be missing from the list
        return False
    if cur is not None and cur["status"] != Status.REJECTED.value and _same_but_labels(g, cur, spec, files):
        save_expectations(g, spec, actor=actor)
        return False
    p = g.cfg.pipelines
    against = compared_with(g, pid)
    base = spec_of(g, pid, against[0]) if against else None
    ch = change.classify(base, spec, why_gone=_why_gone(g, base, spec))
    review = _review_fields(Role.ENGINEER)
    art_review = (
        review
        if ch.change_class != "breaking"
        else {
            **review,
            "status": Status.NEEDS_OWNER.value,
            "assigned_role": Role.OWNER.value,
        }
    )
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
                [_from_mappings(len(spec.published()), len(spec.project_ids))] + (notes or [])
            ),
            "rationale": "Nothing is deployed until the code is approved.",
            **review,
            # new code doesn't undo what was agreed about the schedule
            **(
                {k: cur[k] for k in review if k in cur}
                if cur is not None and cur["status"] in APPROVED
                else {}
            ),
        },
        actor=actor,
        actor_type=ActorType.SERVICE,
        action="propose:pipeline",
    )
    aid = f"{pid}:code"
    prev = items.get_current(g.store, "pipeline_artifact", aid)
    old_files = items.loads(against[0]["files_json"], {}) if against and base else {}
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
            "change_class": ch.change_class,
            "change_reasons_json": items.dumps(ch.breaking + ch.reasons),
            "approvals_needed_json": items.dumps(ch.approvals()),
            "confidence": 0.8,
            "evidence_json": items.dumps(
                [
                    *(
                        [f"{COMPARED} {against[0]['pipeline_version']}, {against[1]}"]
                        if against and base
                        else []
                    ),
                    f"{len(files)} file{'' if len(files) == 1 else 's'} of pipeline code",
                    *ch.breaking,
                    *ch.migration,
                ][:12]
            ),
            "rationale": (
                "Breaking change: the business owner approves the impact, then an engineer the code and "
                "migration plan."
                if ch.change_class == "breaking"
                else "Approve to deploy to dev and validate."
            ),
            **art_review,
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
    save_sources(g, spec.pipeline_id, sources or [], actor=actor)
    return True


_TEXT = r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`)"
_COMMENT = {".sql": re.compile(_TEXT + r"|--[^\n]*"), ".py": re.compile(_TEXT + r"|#[^\n]*")}
_LABELS = re.compile(r"(?:'gaia[._][\w.]+'\s*=\s*'(?:[^'\\]|\\.)*'\s*,?\s*)+")


def substance(files: dict[str, str]) -> dict[str, str]:
    """The code without what changes nothing about a table or its rows: comments, and what the labels say that Gaia
    puts on its own tables and columns to find them again. That a table or a column has them counts, and so does
    everything else: descriptions, tags with other names, settings."""
    out = {}
    for path, text in files.items():
        comment = _COMMENT.get(path[path.rfind(".") :])
        text = comment.sub(lambda m: m.group(1) or "", text) if comment else text
        out[path] = " ".join(_LABELS.sub("label ", text).split())
    return out


def _same_but_labels(g: Gaia, cur: dict[str, Any], spec: PipelineSpec, files: dict[str, str]) -> bool:
    """Whether only labels and comments differ from the newest version. Nobody has to review, test and release
    those again: they go along with the next change."""
    art = items.get_current(g.store, "pipeline_artifact", f"{spec.pipeline_id}:code")
    if art is None or art["status"] == Status.REJECTED.value:
        return False
    if (items.loads(cur.get("project_ids_json"), []) or []) != list(spec.project_ids):
        return False
    was = PipelineSpec.model_validate_json(cur["spec_json"])
    if was.configuration != spec.configuration or _made_from(was) != _made_from(spec):
        return False
    return substance(items.loads(art["files_json"], {})) == substance(files)


def _made_from(spec: PipelineSpec) -> dict[str, tuple[str, ...]]:
    """Which mapping, and which version of its code, fills each table: people see it and Gaia works with it."""
    keys = ("gaia.mapping_project", "gaia.mapping_version")
    return {d.name: tuple(d.properties.get(k, "") for k in keys) for d in spec.datasets}


COMPARED = "Compared with version"


def compared_with(g: Gaia, pid: str) -> tuple[dict[str, Any], str] | None:
    """The code a redraft is compared with, and where it stands: what runs in production, else the newest approved
    code. Never a draft nobody approved: what it changed would go unseen when the next draft takes its place."""
    arts = sorted(
        items.history(g.store, "pipeline_artifact", f"{pid}:code"),
        key=lambda a: int(a["version"]),
        reverse=True,
    )
    cur = items.get_current(g.store, "pipeline", pid)
    prod = (items.loads(cur["deployed_json"], {}) if cur else {}).get("prod") or {}
    for a in arts:
        if prod.get("code_hash") and a["code_hash"] == prod["code_hash"]:
            return a, "which runs in production"
    for a in arts:
        if a["status"] in (Status.APPROVED.value, Status.PUBLISHED.value):
            return a, "the last one that was approved"
    return None


def running_art(g: Gaia, pid: str, env: str) -> dict[str, Any] | None:
    """The code that runs there. None: nothing does, or what runs isn't code Gaia keeps."""
    cur = items.get_current(g.store, "pipeline", pid)
    ref = (items.loads(cur["deployed_json"], {}) if cur else {}).get(env) or {}
    if not ref.get("code_hash"):
        return None
    arts = items.history(g.store, "pipeline_artifact", f"{pid}:code")
    same = [a for a in arts if a["code_hash"] == ref["code_hash"]]
    return max(same, key=lambda a: int(a["version"]), default=None)


def running_spec(g: Gaia, pid: str, env: str) -> PipelineSpec:
    """The pipeline as it runs there, which a newer version that waits doesn't change. The newest version when
    nothing runs there yet."""
    art = running_art(g, pid, env)
    spec = spec_of(g, pid, art) if art else None
    if spec is None:
        return load_spec(g, pid)
    cur = items.get_current(g.store, "pipeline", pid) or {}
    when, _, zone = str(items.loads(cur["deployed_json"], {})[env].get("schedule") or "").rpartition(" ")
    if when:  # the schedule can be released on its own, with the same code
        spec.schedule, spec.timezone = when, zone
    return spec


def _why_gone(g: Gaia, old: PipelineSpec | None, new: PipelineSpec) -> dict[str, str]:
    """Table -> why this version doesn't build it any more, where Gaia knows: its mapping project was archived."""
    out: dict[str, str] = {}
    there = {d.name for d in new.datasets}
    for d in old.published() if old else []:
        project = d.properties.get("gaia.mapping_project")
        if d.name in there or not project:
            continue
        for p in g.store.select("gaia_map_projects", {"project_id": project}):
            if p.get("status") == "archived":
                by = f" by {p['updated_by']}" if p.get("updated_by") else ""
                out[d.name] = (
                    f"Its mapping project {p['name']} was archived{by}. To keep the table loading, restore the "
                    "project under Mapping and draft the pipelines again"
                )
    return out


def spec_of(g: Gaia, pid: str, art: dict[str, Any]) -> PipelineSpec | None:
    row = next(
        (
            r
            for r in items.history(g.store, "pipeline", pid)
            if int(r["version"]) == int(art["pipeline_version"])
        ),
        None,
    )
    return PipelineSpec.model_validate_json(row["spec_json"]) if row and row.get("spec_json") else None


def save_sources(g: Gaia, pid: str, advice: list[ingest.SourceAdvice], *, actor: str) -> None:
    """One reviewable row per source; an unchanged path keeps its version and review. A source that no table of the
    pipeline reads any more leaves the list, and comes back with the answer it had."""
    named = {f"{pid}:{a.asset_id.lower()}" for a in advice}
    code = "\n".join(x for d in load_spec(g, pid).datasets for x in (d.sql, *(f.sql for f in d.flows)) if x)
    code = code.replace("`", "").lower()
    for r in g.store.select("gaia_pipeline_sources", {"pipeline_id": pid, "is_current": True}):
        read = [str(x).lower() in code for x in (r["asset_id"], r["landing_table"]) if x]
        if r["source_id"] not in named and not any(read) and r["status"] != Status.RETIRED.value:
            items.set_status(
                g.store,
                "pipeline_source",
                r,
                Status.RETIRED,
                actor=actor,
                actor_type=ActorType.SERVICE,
                extra={"review_note": NOT_READ},
                check=False,
            )
    for a in advice:
        sid = f"{pid}:{a.asset_id.lower()}"
        cur = items.get_current(g.store, "pipeline_source", sid)
        if cur and cur["status"] == Status.RETIRED.value and cur["review_note"] == NOT_READ:
            cur = _back(g, "pipeline_source", cur, actor=actor)
        if (
            cur
            and cur["ingestion_path"] == a.path
            and cur["landing_table"] == a.landing_table
            and items.loads(cur["gaps_json"], []) == a.gaps
        ):
            continue
        items.add_version(
            g.store,
            "pipeline_source",
            cur,
            {
                "source_id": sid,
                "pipeline_id": pid,
                "asset_id": a.asset_id,
                "ingestion_path": a.path,
                "connector_type": a.connector_type,
                "landing_table": a.landing_table,
                "reasons_json": items.dumps(a.reasons),
                "gaps_json": items.dumps(a.gaps),
                "confidence": 0.9 if a.path == ingest.UC else 0.7,
                "evidence_json": items.dumps(a.reasons),
                "rationale": a.reasons[0] if a.reasons else "",
                **_review_fields(Role.ENGINEER),
            },
            actor=actor,
            actor_type=ActorType.SERVICE,
            action="propose:pipeline_source",
        )


NOT_READ = "This pipeline no longer reads it."


def _before_it_left(g: Gaia, item_type: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """What a retired part of a pipeline was when Gaia took it off the list, because its table left the code. None:
    a person retired it, so it stays out."""
    log = g.store.select(
        "gaia_audit_log",
        {"entity_type": item_type, "entity_id": str(row[items.ITEM_TYPES[item_type].id_col])},
        order_by="event_at",
    )
    for a in reversed(log):
        if a["action"] == "retire":
            return None
        was = items.loads(a.get("before_json"), {}) or {}
        if a["action"] == f"status:{Status.RETIRED.value}" and was.get("status") != Status.RETIRED.value:
            return dict(was)
    return {"status": Status.PROPOSED.value}


def _back(g: Gaia, item_type: str, row: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Put a part that left with its table on the list again, with the decision it had."""
    was = _before_it_left(g, item_type, row) or {"status": Status.PROPOSED.value}
    return items.set_status(
        g.store,
        item_type,
        row,
        Status(was["status"]),
        actor=actor,
        actor_type=ActorType.SERVICE,
        extra={"review_note": was["review_note"]} if "review_note" in was else None,
        check=False,
        action="back_with_its_table",
    )


def _same(cur: dict[str, Any] | None, e: Expectation) -> bool:
    return bool(cur and cur["rule_version"] == e.rule_version and cur["expectation_sql"] == e.expr)


def carry_actions(g: Gaia, spec: PipelineSpec) -> None:
    """What a person decided wins over the default while the rule is unchanged: the action they approved, and a
    check they rejected stays out (D-222). A check that left with its table comes back with the decision it had.
    When the rule itself changed the check waits again, with the action the person chose for it as it is."""
    for d in spec.datasets:
        keep = []
        for e in d.expectations:
            cur = items.get_current(g.store, "pipeline_expectation", f"{spec.pipeline_id}:{d.name}:{e.name}")
            status = cur["status"] if cur else ""
            if cur and status == Status.RETIRED.value:
                was = _before_it_left(g, "pipeline_expectation", cur)
                status = was["status"] if was else Status.REJECTED.value
            if cur and _same(cur, e):
                if status == Status.REJECTED.value:
                    continue
                if status in APPROVED:
                    e.action = cur["action"]
            elif cur and status in APPROVED and spec.style == "sdp" and _usual(g, cur) == e.action:
                e.action = cur["action"]
            keep.append(e)
        d.expectations = keep
    # the key check is a table made only for its one check
    spec.datasets = [d for d in spec.datasets if d.expectations or not d.name.endswith("_key_check")]


def _usual(g: Gaia, check: dict[str, Any]) -> str:
    """What Gaia suggested for the rows that fail a check, from how serious its rule was then."""
    usual = str(g.cfg.pipelines.error_action)
    if not check.get("rule_id"):
        return usual
    past = items.history(g.store, "dq_rule", str(check["rule_id"]))
    rule = next((r for r in past if int(r["version"]) == int(check["rule_version"] or 0)), None)
    return usual if rule and rule["severity"] == "error" else "warn"


def mapping_moved(g: Gaia, pid: str) -> bool:
    """Whether a mapping this pipeline loads was changed after the pipeline's code was written (D-263)."""
    row = items.get_current(g.store, "pipeline", pid)
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    if not row or not art:
        return False
    at = canonical_time(art.get("proposed_at")) or ""
    for project in items.loads(row.get("project_ids_json"), []) or []:
        if behind(g, str(project)):
            return True
        for now in g.store.select("gaia_map_artifacts", {"project_id": str(project), "is_current": True}):
            past = items.history(g.store, "map_artifact", str(now["artifact_id"]))
            then = [v for v in past if (canonical_time(v.get("proposed_at")) or "") <= at]
            if then and _made(then[-1]) != _made(now):
                return True
            # code that waited while the pipeline kept the one before it, and is approved now
            before = [v for v in past if v["status"] in APPROVED and int(v["version"]) < int(now["version"])]
            if (
                now["status"] in APPROVED
                and before
                and (canonical_time(now.get("reviewed_at")) or "") > at
                and _made(before[-1]) != _made(now)
            ):
                return True
    return False


def _made(art: dict[str, Any]) -> Any:
    return items.loads(art.get("validation_report_json"), {}).get("inputs_hash")


def out_of_step(g: Gaia, pid: str) -> bool:
    """Whether a check, a mask or a mapping was decided differently from what the code does, so it has to be written
    again."""
    if mapping_moved(g, pid):
        return True
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    if art and masks.out_of_step(g, pid, items.loads(art["files_json"], {})):
        return True
    in_code = {
        f"{pid}:{d.name}:{e.name}": e.action for d in load_spec(g, pid).datasets for e in d.expectations
    }
    for r in g.store.select("gaia_pipeline_expectations", {"pipeline_id": pid, "is_current": True}):
        does, status = in_code.get(str(r["expectation_id"])), r["status"]
        if status == Status.RETIRED.value:
            continue
        if status == Status.REJECTED.value:
            if does is not None:
                return True
        elif does is None or (status in APPROVED and does != r["action"]):
            return True
    return False


def save_expectations(g: Gaia, spec: PipelineSpec, *, actor: str) -> None:
    """One reviewable row per expectation; unchanged ones keep their version and status."""
    seen = set()
    for d in spec.datasets:
        for e in d.expectations:
            eid = f"{spec.pipeline_id}:{d.name}:{e.name}"
            seen.add(eid)
            cur = items.get_current(g.store, "pipeline_expectation", eid)
            if cur and _same(cur, e) and cur["action"] == e.action:
                if cur["status"] == Status.RETIRED.value:
                    _back(g, "pipeline_expectation", cur, actor=actor)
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
                    "evidence_json": items.dumps(
                        [
                            *([e.description] if e.description else []),
                            *([RULE_CHANGED] if cur and cur["rule_version"] != e.rule_version else []),
                        ]
                    ),
                    "rationale": WHY[e.action],
                    **_review_fields(Role.ENGINEER),
                },
                actor=actor,
                actor_type=ActorType.SERVICE,
                action="propose:expectation",
            )
    for r in g.store.select(
        "gaia_pipeline_expectations", {"pipeline_id": spec.pipeline_id, "is_current": True}
    ):
        # a rejected check isn't in the code because someone said no: that answer is kept for the next draft
        if r["expectation_id"] not in seen and r["status"] not in (
            Status.RETIRED.value,
            Status.REJECTED.value,
        ):
            items.set_status(
                g.store,
                "pipeline_expectation",
                r,
                Status.RETIRED,
                actor=actor,
                actor_type=ActorType.SERVICE,
                check=False,
            )


RULE_CHANGED = "The rule changed after this check was decided, so other rows can fail it now"
WHY = {
    "quarantine": "Rows that fail are kept aside with the reason, in a table of their own. The other rows keep loading.",
    "warn": "Rows that fail are loaded like the others, and counted.",
    "drop": "Rows that fail are left out and counted.",
    "fail": "The run stops if any row fails.",
}  # what happens to a row that fails, by the action chosen for it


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
    # what fills the tables comes first: it is what the reviewer is asked about
    for name in sorted(set(old) | set(new), key=lambda n: (not n.startswith("transformations/"), n)):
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
    spec = PipelineSpec.model_validate(json.loads(cur["spec_json"]))
    # the schedule is decided on its own, after the code was drafted
    spec.schedule, spec.timezone = cur.get("schedule") or spec.schedule, cur.get("timezone") or spec.timezone
    return spec
