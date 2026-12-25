"""Start the demo over from the app (D-195): clear GAIA's work and what GAIA made in Databricks, load fresh demo
data, and leave a new install behind.

It only ever runs on the Crunchy Fit demo. ``problems`` is the check, made on the server twice: in the app before
the job is started, and again in the job before anything is deleted. The demo catalog must carry the loader's
marker and GAIA's schema must be marked dev (D-108); every table GAIA was pointed at, ever read or ever wrote to
must be in that catalog and be a demo table or one GAIA made; and no legal hold or separate audit evidence may be
in force. The job itself lives in the dev-only ``gaia-demo-reset`` bundle, which no install deploys, and refuses
unless an admin's request from the app is in the audit log.

The catalog, its schemas and GAIA's schema stay, so every grant on them stays. Only objects on a known list are
dropped: the loader's tables, tables and views GAIA's own records say it created, and GAIA's own tables. Anything
else is left where it is and named in the result.

GAIA's audit log is cleared with the rest. The new log opens with the request that asked for the reset, carried
over unchanged, and a row that says who reset it, how many rows the old log held and its last seal.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from gaia.adapters.base import Row
from gaia.adapters.databricks.sql import quote_name, string_literal
from gaia.demo.load import CONFIRM_LOAD, DemoRefused, SparkTarget, Target, load
from gaia.domain import audit_context
from gaia.domain.connect import IngestRef
from gaia.domain.enums import ActorType
from gaia.domain.evidence import ARCHIVE_INFIX, canonical_time
from gaia.domain.pipelines import DeployedRef, PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

CATALOG = "gaia_demo"
CONFIRM = "reset-demo"
PHRASE = "reset demo"  # what an admin types in the app
JOB = "gaia-demo-reset"
ENTITY, ENTITY_ID, OP = "demo", "reset", "demo_reset"
CLOSED = "demo_reset"  # the action of the row that closes a reset and opens the new audit log
REQUEST_VALID = timedelta(hours=2)
TIMEOUT = timedelta(hours=2)  # the job's timeout_seconds in its bundle
# On GAIA's schema while its tables are being replaced: "started <when> <modules> <old audit rows> <last seal>",
# then "done".
PROPERTY = "gaia.reset"
_PROPERTY_RE = re.compile(r"gaia\.reset,\s*started (\S+) ([a-z+]*) (\d+) (\w+)")
MODULES = ("core", "quality", "mapping", "semantics", "pipelines", "governance")  # setup order
VIEWS = ("gaia_v_review_queue", "gaia_v_glossary", "gaia_v_approval_exceptions")
# Every table the loader writes (a test keeps this in step with it).
DEMO_TABLES = frozenset(
    {
        "crm.mbr_mstr",
        "crm.mbr_addr",
        "pos.txn_hdr",
        "pos.txn_dtl",
        "erp.cust",
        "erp.loc",
        "erp2.cust_hdr",
        "erp2.cust_addr",
        "erp2.ord_line",
        "raw.crm_member_extract",
        "raw.erp_store_extract",
        "raw.query_history",
    }
)
GENIE_WORDS = "Written by Gaia from approved work"  # how every space GAIA writes describes itself
# Platform writes whose target is a table, a column or a view (the rest name a job, a pipeline or a space).
_ON_TABLES = frozenset(
    {
        "table",
        "table_comment",
        "column_comment",
        "column_tags",
        "constraint",
        "metric_view",
        "metric_view_staging",
        "quarantine_table",
        "mask",
        "row_filter",
        "grant",
        "owner",
        "policy_tag",
    }
)


@dataclass
class ResetResult:
    dropped: list[str] = field(default_factory=list)  # tables and views in the demo catalog
    pipelines: list[str] = field(default_factory=list)
    genie_spaces: list[str] = field(default_factory=list)
    left_alone: list[str] = field(default_factory=list)
    demo_tables: int = 0
    gaia_tables: int = 0
    modules: list[str] = field(default_factory=list)
    old_audit_rows: int = 0
    old_last_seal: str | None = None


# ---- what is being worked on -----------------------------------------------------------------------


def catalog_of(name: Any) -> str:
    return str(name or "").replace("`", "").split(".")[0].strip().lower()


def selected(cfg: Any, catalog: str = CATALOG) -> bool:
    """Whether every table GAIA is pointed at is in the demo catalog. Reads settings only; proves nothing."""
    chosen = list(cfg.scope.include)
    return bool(chosen) and all(catalog_of(p) == catalog for p in chosen)


def _sql(g: Gaia, statement: str) -> list[Row]:
    runner: Any = g.extras["runner"]
    return [dict(r) for r in runner.query(statement)]


def _objects(g: Gaia, catalog: str, schema: str | None = None) -> dict[str, str]:
    """Lower-case ``schema.name`` -> type, for every table and view in the catalog (or one schema)."""
    where = f"= {string_literal(schema)}" if schema else "<> 'information_schema'"
    rows = _sql(
        g,
        f"SELECT table_schema, table_name, table_type FROM {quote_name(catalog)}.information_schema.tables "
        f"WHERE table_schema {where}",
    )
    return {
        f"{r['table_schema']}.{r['table_name']}".lower(): str(r["table_type"] or "").upper() for r in rows
    }


def _all(g: Gaia, table: str, where: Row | None = None, **kw: Any) -> list[Row]:
    return g.store.select(table, where, **kw) if g.store.table_exists(table) else []


def _writes(g: Gaia) -> list[Row]:
    """Every write GAIA tried on the platform, oldest first: each has an attempt row (D-128)."""
    rows = _all(g, "gaia_audit_log", {"outcome": "attempt"}, order_by="event_at")
    return [r for r in rows if str(r.get("action") or "").startswith("platform:")]


def _target(row: Row) -> dict[str, Any]:
    after = items.loads(row.get("after_json"), {}) or {}
    target = after.get("target")
    return target if isinstance(target, dict) else {}


def made_by_gaia(g: Gaia, writes: list[Row] | None = None) -> set[str]:
    """Lower-case full names of the tables and views GAIA's records say it created. A table that was already
    there when GAIA first wrote to it isn't one of them."""
    made: dict[str, bool] = {}
    for r in _writes(g) if writes is None else writes:
        t = _target(r)
        before = items.loads(r.get("before_json"), {}) or {}
        op, name = str(r["action"]).removeprefix("platform:"), str(t.get("object") or "").lower()
        if op == "write_target":
            made.setdefault(name, before.get("exists") is False)
        elif op == "replace_metric_view":
            made.setdefault(name, "yaml_sha256" in before and before["yaml_sha256"] is None)
        elif t.get("kind") == "metric_view_staging":
            made.setdefault(name, True)
    return {n for n, ours in made.items() if ours} | (
        _pipeline_tables(g) - {n for n, ours in made.items() if not ours}
    )


def _pipeline_tables(g: Gaia) -> set[str]:
    """What GAIA's deployed pipelines publish. A SQL job writes tables that were there before it, so they aren't
    counted here (the ones GAIA created have a write of their own)."""
    from gaia.services.pipelines.release import for_env

    out: set[str] = set()
    for r in _all(g, "gaia_pipelines"):
        envs = items.loads(r.get("deployed_json"), {}) or {}
        spec = PipelineSpec.model_validate(items.loads(r["spec_json"], {})) if envs else None
        if spec is None or spec.style == "sql_job":
            continue
        for env in envs:
            home = for_env(g, spec, env)
            for d in home.published():
                out |= {f"{home.catalog}.{home.schema_}.{n}".lower() for n in (d.name, d.quarantine_name())}
    return out


def _plain(message: str) -> str:
    """A message a person reads in the app, after the run record's scrubber: that takes the text between two
    straight apostrophes for a data value (D-121)."""
    return message.replace("'", "\u2019")


# ---- the check -------------------------------------------------------------------------------------


def _properties(g: Gaia) -> str:
    st = g.cfg.state
    rows = _sql(g, f"DESCRIBE SCHEMA EXTENDED {quote_name(st.catalog, st.schema_)}")
    return "\n".join(str(v) for r in rows for v in r.values())


@dataclass
class Unfinished:
    started: str  # 20261222T230117Z
    modules: list[str]
    old_audit_rows: int
    old_last_seal: str | None


def _installed(g: Gaia) -> bool:
    """Whether GAIA's install record has rows, read now: the store remembers a table it once saw, and the app
    outlives the tables a reset drops. The table exists, empty, for a while before setup writes to it."""
    try:
        return bool(g.store.select("gaia_install"))
    except Exception as e:
        if re.search(r"TABLE_OR_VIEW_NOT_FOUND|no such table|cannot be found", str(e), re.IGNORECASE):
            return False
        raise


def unfinished(g: Gaia) -> Unfinished | None:
    """A reset that is replacing GAIA's own tables, or stopped while it was."""
    if "runner" not in g.extras:
        return None
    m = _PROPERTY_RE.search(_properties(g))
    if not m or _installed(g):
        return None
    return Unfinished(
        m.group(1),
        [x for x in m.group(2).split("+") if x in MODULES],
        int(m.group(3)),
        None if m.group(4) == "none" else m.group(4),
    )


def problems(g: Gaia, catalog: str = CATALOG, *, in_app: bool = False) -> list[str]:
    """Every reason not to reset, in plain words; empty means every check passed. Reads only. A check that can't
    be made is a reason too. ``in_app``: the app may have no right to see the demo catalog; the job, which has to
    be able to, makes that check."""
    from gaia.demo.load import catalog_state
    from gaia.demo.prep import DatabricksMarkers, _RunnerTarget
    from gaia.services import retention

    if g.cfg.adapter != "databricks" or "runner" not in g.extras:
        return ["The reset works on a Databricks workspace only."]
    st, c = g.cfg.state, g.cfg
    why: list[str] = []

    def check(what: str, fn: Callable[[], Iterable[str]]) -> None:
        try:
            why.extend(fn())
        except Exception as e:
            log.warning("demo reset check failed (%s): %s", what, scrub_error(e, 300))
            why.append(f"Gaia couldn't check {what}, so it won't reset.")

    def marks() -> Iterable[str]:
        state = catalog_state(_RunnerTarget(g.extras["runner"]), catalog)
        if state != "demo" and not (in_app and state == "missing"):
            yield f"{catalog} isn't the Gaia demo data."
        if not DatabricksMarkers(g).dev_marked():
            yield f"Gaia's own tables in {st.catalog}.{st.schema_} aren't marked as a demo install."

    def settings() -> Iterable[str]:
        for cfg in (c, g.extras.get("file_cfg") or c):
            if not selected(cfg, catalog):
                yield f"Gaia is set to read tables outside the demo ({catalog})."
                break
        if catalog_of(st.catalog) == catalog:
            yield "Gaia's own tables are kept inside the demo data."
        places = {
            "mapped tables": c.mapping.target_schema,
            "KPIs": c.semantics.metric_view_schema,
            "corrected tables": c.quality.corrected_schema,
            "test pipelines": c.pipelines.dev_schema,
            "live pipelines": c.pipelines.prod_schema,
            "masks": c.governance.policy_schema,
        }
        for what, where in places.items():
            if where and catalog_of(where) != catalog:
                yield f"Gaia writes {what} to {where}, outside the demo."

    def tables() -> Iterable[str]:
        writes = _writes(g)
        known = {f"{catalog}.{t}" for t in DEMO_TABLES} | made_by_gaia(g, writes)
        read = _all(g, "gaia_assets")
        ids = {str(r["asset_id"]).lower() for r in read}
        outside = {i for i in ids if catalog_of(i) != catalog}
        outside |= {
            str(t["object"]).lower()
            for t in map(_target, writes)
            if t.get("kind") in _ON_TABLES and catalog_of(t.get("object")) != catalog
        }
        if outside:
            yield f"Gaia has also worked on tables outside the demo: {_some(outside)}."
        strange = {str(r["asset_id"]).lower() for r in read if r.get("in_scope")} - known - outside
        if strange:
            yield (
                f"These selected tables didn't come with the demo: {_some(strange)}. Leave them out in "
                "Settings, Tables, and find tables again."
            )

    def evidence() -> Iterable[str]:
        # no settings table: a reset that stopped halfway, which checked the hold before it started
        saved = g.store.table_exists("gaia_settings")
        file_cfg: Any = g.extras.get("file_cfg") or c
        if file_cfg.audit.legal_hold or (saved and retention.legal_hold_on(g)):
            yield "A legal hold is on, so nothing may be deleted."
        a = c.audit
        if a.audit_schema or a.anchor_path or a.archive_path.strip():
            yield "The audit log is also kept outside Gaia's own tables, and a reset never touches that."

    check("that this is the demo", marks)
    check("Gaia's settings", settings)
    check("which tables Gaia has worked on", tables)
    check("the audit settings", evidence)
    return why


def _some(names: Iterable[str], most: int = 5) -> str:
    n = sorted(names)
    return ", ".join(n[:most]) + (f" and {len(n) - most} more" if len(n) > most else "")


def request_rows(g: Gaia) -> list[Row]:
    """The app's audit rows for the request that started this run: an admin's, recent, and by the person the run
    names. The app writes the row only after checking the role (``AppModel.reset_demo``)."""
    ctx = audit_context.current()
    who, corr = str(ctx.requested_by or "").lower(), str(ctx.correlation_id or "")
    if not who or not corr:
        return []
    rows = _all(g, "gaia_audit_log", {"correlation_id": corr}, order_by="event_at")
    if any(r.get("action") == "demo_reset" for r in rows):
        return []  # already used: one request, one reset
    rows = [
        r
        for r in rows
        if r.get("channel") == "app"
        and str(r.get("actor") or "").lower() == who
        and r.get("entity_type") == ENTITY
        and r.get("action") == f"platform:{OP}"
    ]
    oldest = canonical_time(items.now() - REQUEST_VALID) or ""
    asked = any(
        r.get("outcome") == "attempt" and (canonical_time(r.get("event_at")) or "") >= oldest for r in rows
    )
    return rows if asked else []


# ---- the work --------------------------------------------------------------------------------------


def stop_jobs(g: Gaia, *, tries: int = 24, pause_s: float = 5.0) -> None:
    """Stop every other GAIA job, and wait until none is running: a job that outlived the reset would write old
    work into the new tables."""
    rt: Any = g.runtime
    names = sorted((set(rt.gaia_jobs().values()) | {"gaia-demo-load", "gaia-demo-prep"}) - {JOB})
    for _ in range(tries):
        stopped = {n: rt.cancel_job(n) for n in names}
        unsure = [n for n, k in stopped.items() if k is None and not n.startswith("gaia-demo-")]
        if unsure:  # more than one copy is deployed: stopping the wrong one would stop someone else's Gaia
            raise RuntimeError(
                _plain(f"Gaia can't tell which {unsure[0]} job is its own, so nothing more was deleted.")
            )
        if not any(stopped.values()):
            return
        time.sleep(pause_s)
    raise RuntimeError(
        _plain("Gaia's other jobs didn't stop, so nothing more was deleted. Try again in a few minutes.")
    )


def remove_genie(g: Gaia, res: ResetResult, catalog: str) -> None:
    """Every space GAIA made for the demo: the ones in its records, then any the records missed (a space that was
    made in a write that failed right after). Those must carry GAIA's words and read nothing but the demo."""
    rows = [r for r in _all(g, "gaia_genie_spaces") if r.get("space_id")]
    ops: Any = g.genie_ops
    if ops is None:
        raise RuntimeError("Gaia can't reach Genie, so its spaces can't be removed")

    def trash(sid: str, name: str) -> None:
        did = ops.trash(sid, written_by=GENIE_WORDS)
        if did == "trashed":
            res.genie_spaces.append(name)
        elif did == "not_ours":
            res.left_alone.append(f"Genie space {name}")

    for r in rows:
        trash(str(r["space_id"]), str(r.get("title") or r["space_id"]))
    for s in ops.find_written(GENIE_WORDS):
        if s["tables"] and all(catalog_of(t) == catalog for t in s["tables"]):
            trash(s["space_id"], s["title"] or s["space_id"])
        else:
            res.left_alone.append(f"Genie space {s['title'] or s['space_id']}")


def remove_pipelines(g: Gaia, res: ResetResult, catalog: str) -> None:
    seen: set[tuple[str, str]] = set()
    for r in _all(g, "gaia_pipelines"):
        for raw in (items.loads(r.get("deployed_json"), {}) or {}).values():
            ref = DeployedRef.model_validate(raw)
            if (ref.platform_id, ref.job_id or "") in seen:
                continue
            seen.add((ref.platform_id, ref.job_id or ""))
            ops: Any = g.pipeline_ops
            did = ops.remove(ref, catalog)
            name = f"{r.get('name') or ref.pipeline_id} ({ref.env})"
            if did == "removed":
                res.pipelines.append(name)
            elif did == "not_ours":
                res.left_alone.append(f"pipeline {name}")
    for r in _all(g, "gaia_source_systems"):
        raw = items.loads(r.get("created_json"), {}) or {}
        if not raw.get("pipelines") or (str(r["system_id"]), "") in seen:
            continue
        seen.add((str(r["system_id"]), ""))
        ops = g.pipeline_ops
        did = ops.remove_ingestion(IngestRef.model_validate(raw), catalog)
        if did == "removed":
            res.pipelines.append(f"load for {r['name']}")
        elif did == "not_ours":
            res.left_alone.append(f"load for {r['name']}")


def _drop_sql(catalog: str, name: str, kind: str) -> str:
    what = "VIEW" if kind in ("VIEW", "METRIC_VIEW") else "TABLE"
    if kind == "MATERIALIZED_VIEW":
        what = "MATERIALIZED VIEW"
    return f"DROP {what} IF EXISTS {quote_name(catalog, *name.split('.', 1))}"


def drop_tables(g: Gaia, res: ResetResult, catalog: str, ours: set[str]) -> None:
    """Drop the known objects. A table others point at (a foreign key) goes after them, so failures are tried
    again while anything still moves."""
    there = _objects(g, catalog)
    todo = {n: k for n, k in there.items() if n in DEMO_TABLES or f"{catalog}.{n}" in ours}
    res.left_alone += [f"{catalog}.{n}" for n in sorted(set(there) - set(todo))]
    runner: Any = g.extras["runner"]
    while todo:
        failed: dict[str, Exception] = {}
        for name, kind in sorted(todo.items(), key=lambda x: ("VIEW" not in x[1], x[0])):
            try:
                runner.execute(_drop_sql(catalog, name, kind))
                res.dropped.append(f"{catalog}.{name}")
            except Exception as e:
                failed[name] = e
        if len(failed) == len(todo):
            name, why = next(iter(failed.items()))
            raise RuntimeError(f"couldn't delete {catalog}.{name}: {scrub_error(why, 300)}") from why
        todo = {n: todo[n] for n in failed}


def drop_functions(g: Gaia, res: ResetResult, catalog: str) -> None:
    """The mask and row filter functions GAIA made for tables that are gone now, whichever try at a reset dropped
    them. One whose table stayed is kept:
    a table whose function is missing can't be read. A mask that was only drafted has no schema for its function
    yet, and Databricks refuses DROP FUNCTION IF EXISTS in a schema that isn't there."""
    stayed = {f"{catalog}.{t}" for t in _objects(g, catalog)}
    runner: Any = g.extras["runner"]
    schemas = {
        str(s["schema_name"]).lower()
        for s in _sql(g, f"SELECT schema_name FROM {quote_name(catalog)}.information_schema.schemata")
    }
    for r in _all(g, "gaia_gov_controls"):
        name = str((items.loads(r.get("params_json"), {}) or {}).get("function") or "").lower()
        parts = name.split(".")
        if len(parts) != 3 or parts[0] != catalog or not parts[2].startswith(("gaia_mask_", "gaia_filter_")):
            continue
        if parts[1] not in schemas:
            continue
        table = str(r["asset_id"]).lower()
        if catalog_of(table) == catalog and table not in stayed:
            runner.execute(f"DROP FUNCTION IF EXISTS {quote_name(*parts)}")
        elif (kept := f"function {name}") not in res.left_alone:
            res.left_alone.append(kept)


def _mark(g: Gaia, value: str) -> None:
    st = g.cfg.state
    runner: Any = g.extras["runner"]
    runner.execute(
        f"ALTER SCHEMA {quote_name(st.catalog, st.schema_)} SET DBPROPERTIES "
        f"({string_literal(PROPERTY)} = {string_literal(value)})"
    )


def own_tables() -> set[str]:
    from gaia.migrations import module_tables

    return {t for m in MODULES for t in module_tables(m)}


def wipe_state(g: Gaia) -> list[str]:
    """Drop GAIA's own tables and views and empty its archive volume; names of anything else in its schema. The
    install record goes first (the app then waits, and module jobs do nothing), the audit log last."""
    st = g.cfg.state
    known = own_tables()
    there = {n.split(".", 1)[1]: k for n, k in _objects(g, st.catalog, st.schema_).items()}
    mine = {n for n in there if n in known or n in VIEWS or n.split(ARCHIVE_INFIX, 1)[0] in known}
    rank = {"gaia_install": 0, "gaia_audit_log": 3}
    for n in sorted(mine, key=lambda n: (rank.get(n, 1 if there[n] == "VIEW" else 2), n)):
        what = "VIEW" if there[n] == "VIEW" else "TABLE"
        g.store.execute_script(f"DROP {what} IF EXISTS {quote_name(st.catalog, st.schema_, n)}")
    _empty_archive(g)
    return sorted(f"{st.catalog}.{st.schema_}.{n}" for n in set(there) - mine)


def _empty_archive(g: Gaia) -> None:
    from gaia.services.archive import VOLUME

    st = g.cfg.state
    if not _sql(
        g,
        f"SELECT volume_name FROM {quote_name(st.catalog)}.information_schema.volumes "
        f"WHERE volume_schema = {string_literal(st.schema_)} AND volume_name = {string_literal(VOLUME)}",
    ):
        return
    workspace: Any = g.extras["workspace"]
    files = workspace.files

    def clear(path: str) -> None:
        for entry in list(files.list_directory_contents(path)):
            if entry.is_directory:
                clear(entry.path)
                files.delete_directory(entry.path)
            else:
                files.delete(entry.path)

    clear(f"/Volumes/{st.catalog}/{st.schema_}/{VOLUME}")


def clear_workspace(g: Gaia, res: ResetResult, catalog: str) -> None:
    """Everything outside GAIA's own tables. GAIA's records are still there, so a run that stops here can simply
    be started again."""
    ours = {n for n in made_by_gaia(g) if catalog_of(n) == catalog}
    remove_genie(g, res, catalog)
    remove_pipelines(g, res, catalog)
    drop_tables(g, res, catalog, ours)
    drop_functions(g, res, catalog)


def finish(g: Gaia, res: ResetResult, modules: list[str], who: str) -> ResetResult:
    """Turn the modules that were on back on, put schedules in line, and write the new log's opening row."""
    from gaia.jobs.core import _apply_schedules, _principal
    from gaia.services.discovery import setup_module

    me = _principal(g)
    for m in MODULES[1:]:
        if m in modules:
            setup_module(g, m, actor=me)
            res.modules.append(m)
    _apply_schedules(g, None)
    items.audit(
        g.store,
        actor=me,
        actor_type=ActorType.SERVICE,
        entity_type=ENTITY,
        entity_id=ENTITY_ID,
        action=CLOSED,
        outcome="done",
        after={**asdict(res), "requested_by": who},
    )
    _mark(g, "done")
    return res


def _started(modules: list[str], res: ResetResult) -> str:
    on = "+".join(m for m in MODULES if m in modules)
    return f"started {items.now():%Y%m%dT%H%M%SZ} {on} {res.old_audit_rows} {res.old_last_seal or 'none'}"


def run(
    g: Gaia,
    run_id: str,
    *,
    target: Target,
    rebuild: Callable[[], Gaia],
    catalog: str = CATALOG,
    replay: Callable[[str], None] | None = None,
    as_of: date | None = None,
) -> ResetResult:
    """The whole reset, inside a run record. Checks first; nothing is deleted unless every one passes."""
    from gaia.jobs.core import _principal
    from gaia.services.discovery import setup_module

    asked = request_rows(g)
    why = problems(g, catalog)
    if not asked:
        why.insert(0, "No admin asked for this reset in the app. Start it from Settings, Demo.")
    if why:
        raise DemoRefused(_plain("The demo wasn't reset, and nothing was deleted:\n- " + "\n- ".join(why)))
    res = ResetResult()
    modules = items.installed_modules(g.store)
    log.info("demo reset: stopping other jobs")
    stop_jobs(g)
    log.info("demo reset: clearing what Gaia and the demo made in %s", catalog)
    clear_workspace(g, res, catalog)
    log.info("demo reset: loading fresh demo data")
    loaded = load(target, catalog=catalog, confirm=CONFIRM_LOAD, as_of=as_of or date.today(), replay=replay)
    res.demo_tables = len(loaded.tables)

    stop_jobs(g)  # anything started since
    kept_run = g.store.select("gaia_runs", {"run_id": run_id})
    asked = request_rows(g) or asked  # with the app's outcome row, which names this run
    seals = _all(g, "gaia_audit_seals", order_by="seq DESC", limit=1)
    res.old_last_seal = str(seals[0]["seal_hash"]) if seals else None
    res.old_audit_rows = len(g.store.select("gaia_audit_log"))
    log.info("demo reset: replacing Gaia's own tables")
    _mark(g, _started(modules, res))
    res.left_alone += wipe_state(g)
    res.gaia_tables = len(own_tables())
    new = rebuild()  # the install file's settings: what was saved in the app is gone
    setup_module(new, "core", actor=_principal(new))
    new.store.insert("gaia_audit_log", asked)
    new.store.insert("gaia_runs", kept_run)
    return finish(new, res, modules, str(audit_context.current().requested_by or ""))


def resume(g: Gaia, state: Unfinished, *, rebuild: Callable[[], Gaia], who: str) -> ResetResult:
    """Finish a reset that stopped while GAIA's own tables were being replaced. The demo data is already new."""
    from gaia.jobs.core import _principal, run_job
    from gaia.services.discovery import setup_module

    why = problems(g)
    if why:
        raise DemoRefused(_plain("The reset can't be finished:\n- " + "\n- ".join(why)))
    res = ResetResult(
        old_audit_rows=state.old_audit_rows,
        old_last_seal=state.old_last_seal,
        gaia_tables=len(own_tables()),
        left_alone=wipe_state(g),
    )
    new = rebuild()
    setup_module(new, "core", actor=_principal(new))
    return run_job(new, "demo", JOB, lambda _rid: finish(new, res, state.modules, who))


# ---- the job ---------------------------------------------------------------------------------------


def _main(argv: list[str] | None = None) -> None:
    from gaia.jobs.core import _build, entry, run_job

    ap = argparse.ArgumentParser(description="DEV ONLY: start the Gaia demo over (started from the app)")
    ap.add_argument("--confirm", default="")
    ap.add_argument("--demo-catalog", default=CATALOG)
    ap.add_argument("--warehouse-id", default="")
    a, rest = ap.parse_known_args(argv)

    def body() -> None:
        from gaia.demo.load import _spark, warehouse_replayer

        g, _ = _build(rest)
        if a.confirm != CONFIRM:
            raise SystemExit("DEV ONLY. Start this from Gaia: Settings, Demo.")
        who = str(audit_context.current().requested_by or "")

        def rebuild() -> Gaia:
            ctx = audit_context.current()
            new, _ = _build(rest)
            audit_context.update(run_id=ctx.run_id, correlation_id=ctx.correlation_id)
            return new

        state = unfinished(g)
        if state is not None:
            # The app couldn't record who continued it (its audit table may be gone), so the run claims nobody.
            audit_context.update(requested_by=None, correlation_id=None)
            print(resume(g, state, rebuild=rebuild, who=who))
            return
        replay = warehouse_replayer(a.warehouse_id) if a.warehouse_id else None
        res = run_job(
            g,
            "demo",
            JOB,
            lambda rid: run(
                g,
                rid,
                target=SparkTarget(_spark()),
                rebuild=rebuild,
                catalog=a.demo_catalog,
                replay=replay,
            ),
        )
        print(res)

    entry(body)()


def reset_main(argv: list[str] | None = None) -> None:
    """Wheel entry point ``demo_reset`` (job ``gaia-demo-reset``)."""
    import sys

    _main(sys.argv[1:] if argv is None else argv)
