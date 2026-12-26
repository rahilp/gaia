"""Where and how a target is written (spec 10.8 #1, #8, #9, #13): an existing Unity Catalog table, surrogate
keys, audit columns and the null policy. ``finish`` wraps the generated SELECT; nothing here writes data."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import yaml

from gaia.domain.assets import AssetRef
from gaia.domain.enums import Status
from gaia.domain.keys import columns_of
from gaia.domain.mapping import TargetModel, load_target_model, sql_type
from gaia.services.container import Gaia
from gaia.services.mapping.candidates import family
from gaia.services.mapping.project import Project
from gaia.services.platform_writes import earlier_writes
from gaia.services.profiling import _q
from gaia.services.sqlsafe import UnsafeSQL, standalone, text_literal

if TYPE_CHECKING:
    from gaia.services.mapping.codegen import Plan

BATCH = "__GAIA_BATCH__"  # replaced with the load's batch id when the approved code runs
_TYPE = re.compile(r"^(string|int|bigint|smallint|double|float|decimal|date|timestamp|boolean)(\(.*\))?$")
_SPARK = {"integer": "int", "long": "bigint", "short": "smallint", "tinyint": "smallint", "real": "float"}


def target_schema(g: Gaia, project: Project) -> str:
    """The project's own choice, else the setting (beside the sources, D-264). Code that was made before for the
    setting's schema keeps it: a table people use doesn't move by itself."""
    if project.model.target_schema:
        return project.model.target_schema
    usual = g.cfg.mapping.target_schema
    here = g.cfg.home(usual, project.sources)
    if here != usual and any(
        str(r.get("target_object") or "").lower().startswith(f"{usual.lower()}.")
        for r in g.store.select("gaia_map_artifacts", {"project_id": project.project_id, "is_current": True})
        if r["status"] not in (Status.REJECTED.value, Status.RETIRED.value)
    ):
        return usual
    return here


def target_object(g: Gaia, project: Project) -> str:
    return project.model.existing_table or f"{target_schema(g, project)}.{project.entity}"


def left_behind(g: Gaia, project_id: str, target: str) -> list[str]:
    """Tables this project built under another name or in another place. Gaia doesn't remove them."""
    return sorted(
        {
            str(r["target_object"])
            for r in g.store.select("gaia_map_artifacts", {"project_id": project_id})
            if r.get("published_at") and str(r.get("target_object") or "").lower() not in ("", target.lower())
        }
    )


def write_mode(g: Gaia, model: TargetModel) -> str:
    if model.write_mode:
        return model.write_mode
    if model.existing_table:
        return "merge" if model.business_keys else "append"
    return g.cfg.mapping.write_mode


def _target_type(t: str) -> str:
    t = t.lower().replace("varchar", "string").replace("char", "string")
    base = t.split("(")[0]
    t = _SPARK.get(base, base) + (t[len(base) :] if "(" in t else "")
    if t.startswith("timestamp"):
        return "timestamp"
    return t if _TYPE.match(t) else "string"


def import_target(
    g: Gaia, table: str, *, description: str | None = None, known_key: Sequence[str] = ()
) -> str:
    """Target model YAML for an existing table: its columns, types, comments, and primary key as the
    business key (spec 10.8 #1). The person can edit it before creating the project. Without a primary key in the
    catalog: ``known_key``, the key of the project that built it, or the key people approved for the table."""
    ref = AssetRef.parse(table)
    if not g.engine.table_exists(ref):
        raise ValueError(f"There's no table {table}, or Gaia can't read it.")
    schema = g.collector.describe(ref)
    pk = {c.lower() for c in g.collector.primary_key(ref)} or {c.lower() for c in known_key}
    if not pk and g.store.table_exists("gaia_table_keys"):
        pk = {
            c.lower()
            for r in g.store.select("gaia_table_keys", {"asset_id": ref.asset_id, "is_current": True})
            if r.get("kind") == "primary" and r["status"] in ("approved", "published")
            for c in columns_of(r)
        }
    cols = []
    for c in schema.columns:
        if c.name.startswith("_") and c.name in (
            "_source_system",
            "_source_tables",
            "_loaded_at",
            "_batch_id",
            "_record_hash",
        ):
            continue
        col: dict[str, Any] = {"name": c.name, "type": _target_type(c.data_type)}
        if c.name.lower() in pk:
            col |= {"required": True, "business_key": True}
        if c.comment:
            col["description"] = c.comment
        cols.append(col)
    audit = [
        c.name
        for c in schema.columns
        if c.name in ("_source_system", "_source_tables", "_loaded_at", "_batch_id", "_record_hash")
    ]
    data: dict[str, Any] = {
        "target": ref.table,
        "description": description or schema.comment or f"Loads the existing table {table}.",
        "existing_table": ref.asset_id,
        "columns": cols,
    }
    if audit:
        data["audit_columns"] = audit
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    load_target_model(text)  # raises with a plain message if it can't be a target
    return text


def existing_schema(g: Gaia, plan: Plan) -> dict[str, Any]:
    """An existing table must hold every column the code writes, with a compatible type."""
    model = plan.project.model
    if not model.existing_table:
        return {}
    ref = AssetRef.parse(model.existing_table)
    if not g.engine.table_exists(ref):
        return {"ok": False, "error": f"{model.existing_table} doesn't exist any more"}
    have = {c.name.lower(): c.data_type for c in g.collector.describe(ref).columns}
    missing = [n for n, _, _ in plan.columns if n.lower() not in have]
    clash = {
        n: {"table": have[n.lower()], "code": t}
        for n, t, _ in plan.columns
        if n.lower() in have and family(_target_type(have[n.lower()])) != family(t)
    }
    sk = model.surrogate_key
    extra = sorted(set(have) - {n.lower() for n, _, _ in plan.columns} - ({sk.name.lower()} if sk else set()))
    return {
        "ok": not missing and not clash,
        "missing_columns": missing,
        "type_clashes": clash,
        "left_alone": extra,
    }


def not_ours(g: Gaia, target: str, mode: str = "table", project_id: str = "") -> str | None:
    """Why a table or view can't be built under this name: one that Gaia didn't build is there, and building would
    replace it (D-254) or change its rows. One that another project built can't be replaced either."""
    if g.engine is None or not g.engine.table_exists(AssetRef.parse(target)):
        return None
    replaces = mode in ("table", "view")
    built = [
        r
        for r in g.store.select("gaia_map_artifacts")
        if r.get("published_at") and str(r.get("target_object") or "").lower() == target.lower()
    ]
    if _gaia_made(g, target, built):
        others = {
            str(r["project_id"]) for r in built if r.get("is_current") and r.get("status") == "published"
        }
        if replaces and project_id and others and not any(str(r["project_id"]) == project_id for r in built):
            return (
                f"{target} was already built by another mapping project. Building it here would replace it, and its rows "
                "would be gone. Give this table another name"
            )
        return None
    harm = (
        "Building the new table would replace it, and its rows would be gone"
        if replaces
        else "Loading the new rows would change it"
    )
    return (
        f"{target} already exists and Gaia didn't build it. {harm}. Give the new table another name, or set it up to "
        "load into the one that is there"
    )


def _gaia_made(g: Gaia, target: str, built: list[dict[str, Any]]) -> bool:
    """Loading rows into a customer's table doesn't make it Gaia's. A write that stopped before Gaia could record it
    does count, when there was no table before it."""
    if any(r.get("write_mode") in ("table", "view") for r in built):
        return True  # only ever published for a name that was free or Gaia's
    writes = earlier_writes(g.store, "write_target", "map_artifact", target)
    if any(w["outcome"] != "failed" and w["before"].get("exists") is False for w in writes):
        return True
    return bool(built) and not writes  # its audit rows were cleared away


def finish(g: Gaia, plan: Plan) -> Plan | list[str]:
    """Surrogate key, null policy and audit columns around the generated SELECT."""
    model = plan.project.model
    blockers = [p for p in model.problems() if not p.startswith("choose what happens")]
    for tc in model.columns:  # a default goes into the code as it is, so it may not read anything
        if tc.null_policy == "default" and tc.default is not None:
            try:
                standalone(tc.default)
            except UnsafeSQL as e:
                blockers.append(f"{tc.name}: the default {tc.default} {e}")
    if blockers:
        return blockers
    warnings = [p for p in model.problems() if p.startswith("choose what happens")]
    warnings += [
        f"{old} was built by this project before. It stays with its rows, and Gaia doesn't update it any more"
        for old in left_behind(g, plan.project.project_id, plan.target_object)
        if g.engine is not None and g.engine.table_exists(AssetRef.parse(old))
    ]
    mode = write_mode(g, model)
    if model.existing_table and mode in ("table", "view"):
        return [f"{model.existing_table} already exists: load it with merge or append, not {mode}"]
    if not model.existing_table and (taken := not_ours(g, plan.target_object, mode, plan.project.project_id)):
        return [taken]
    sk = model.surrogate_key
    if sk and sk.method == "identity" and mode == "view":
        return ["an identity surrogate key needs a table, not a view"]
    have = {n for n, _, _ in plan.columns}
    union = "_source_system" in have
    if not (sk or model.audit_columns or any(c.null_policy in ("default", "reject") for c in model.columns)):
        return replace(plan, warnings=plan.warnings + warnings, create_columns=_defs(plan, model))
    system = _system(plan)
    sel: list[str] = []
    cols: list[tuple[str, str, str | None]] = []
    if sk and sk.method == "hash":
        parts = [_q(k) for k in plan.business_keys] or [_q(n) for n, _, _ in plan.columns]
        sys_expr = "_source_system" if union else text_literal(system)
        sel.append(f"xxhash64({sys_expr}, {', '.join(parts)}) AS {_q(sk.name)}")
        cols.append((sk.name, "bigint", "Surrogate key: a hash of the source system and business key"))
    where: list[str] = []
    for n, t, d in plan.columns:
        c = model.column(n)
        if c and c.null_policy == "default" and c.default is not None:
            sel.append(f"COALESCE({_q(n)}, CAST({standalone(c.default)} AS {sql_type(t)})) AS {_q(n)}")
        else:
            sel.append(_q(n))
        if c and c.effective_null_policy() == "reject" and not c.business_key:
            where.append(f"{_q(n)} IS NOT NULL")
        cols.append((n, t, d))
    fields = ", ".join(f"'{n}', {_q(n)}" for n, _, _ in plan.columns if n != "_source_system")
    audit = {
        "_source_system": (
            "_source_system" if union else text_literal(system),
            "string",
            "Source system of the row",
        ),
        "_source_tables": (
            text_literal(",".join(sorted(a.lower() for a in plan.project.sources))),
            "string",
            "Source tables the target is built from",
        ),
        "_loaded_at": ("current_timestamp()", "timestamp", "When the row was loaded"),
        "_batch_id": (f"'{BATCH}'", "string", "The load that wrote the row"),
        "_record_hash": (
            f"sha2(to_json(named_struct({fields})), 256)",
            "string",
            "Hash of the row's values, for change detection",
        ),
    }
    for a in model.audit_columns:
        if a == "_source_system" and union:
            continue  # already a column
        expr, t, d = audit[a]
        sel.append(f"{expr} AS {a}")
        cols.append((a, t, d))
    sql = (
        "SELECT\n  "
        + ",\n  ".join(sel)
        + "\nFROM (\n{inner}\n) gaia_t"
        + (("\nWHERE " + " AND ".join(where)) if where else "")
    )
    given = ", ".join(_q(n) for n, _, _ in plan.columns)
    blank = " or ".join(
        c.name for c in model.columns if c.effective_null_policy() == "reject" and not c.business_key
    )
    out = replace(
        plan,
        left_out=[
            *plan.left_out,
            *(
                [
                    {
                        "why": f"Rows without a value in {blank}, which is required",
                        "sql": f"SELECT {given} FROM ({plan.select_sql}) gaia_t WHERE NOT ({' AND '.join(where)})",
                    }
                ]
                if where
                else []
            ),
        ],
        select_sql=sql.replace("{inner}", plan.select_sql),
        portable_sql=sql.replace("{inner}", plan.code_sql),
        columns=cols,
        warnings=plan.warnings + warnings,
        rejected_sql=(
            f"SELECT COUNT(*) AS n FROM ({plan.select_sql}) gaia_t WHERE NOT ({' AND '.join(where)})"
            if where
            else ""
        ),
    )
    return replace(out, create_columns=_defs(out, model))


def _system(plan: Plan) -> str:
    return AssetRef.parse(plan.driving).schema_.upper()


def _defs(plan: Plan, model: TargetModel) -> list[str]:
    """Column definitions for a table created before it's loaded: only needed for an identity key."""
    sk = model.surrogate_key
    if not sk or sk.method != "identity" or model.existing_table:
        return []
    return [f"{_q(sk.name)} BIGINT GENERATED ALWAYS AS IDENTITY"] + [
        f"{_q(n)} {sql_type(t)}" for n, t, _ in plan.columns
    ]
