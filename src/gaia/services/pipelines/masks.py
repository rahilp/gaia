"""Masks on the tables Gaia's own pipelines build (D-230).

A pipeline's code defines its tables again on every update, and an update can undo what an ``ALTER`` did. So a
mask that the security role approved is put on the tables straight away and also written into the pipeline's code,
which can't be released without it. Dev and prod run the same code, so a column has one function and one approval
for both, and for the copies the pipeline keeps of it: rows set aside by a check, and the repeated-key check."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from gaia.domain.enums import Status
from gaia.domain.pipelines import ColumnDef, Dataset, PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.domain.sensitivity import Verdict
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.project import load_project
from gaia.services.mapping.reads import only_counts, row_refs
from gaia.services.pipelines import governance

log = logging.getLogger(__name__)

CONTROLS = "gaia_gov_controls"
FUNCTION = "gaia_mask_"
_GONE = (Status.RETIRED.value, Status.REJECTED.value)


@dataclass
class Table:
    """A table a pipeline publishes, in every environment it lands in."""

    pipeline_id: str
    pipeline: str
    name: str  # the dataset
    spec: PipelineSpec
    assets: list[str] = field(default_factory=list)  # catalog.schema.name, dev first
    copies: dict[str, list[str]] = field(default_factory=dict)  # asset -> only these columns ([] = all)

    @property
    def dataset(self) -> Dataset:
        return self.spec.dataset(self.name)

    def is_copy(self, asset_id: str) -> bool:
        return asset_id.lower() in {a.lower() for a in self.copies}


def specs(g: Gaia) -> Iterator[PipelineSpec]:
    if not g.store.table_exists("gaia_pipelines"):
        return
    for r in g.store.select("gaia_pipelines", {"is_current": True}, order_by="pipeline_id"):
        if r["status"] in _GONE:
            continue
        try:
            spec = PipelineSpec.model_validate_json(r["spec_json"])
        except Exception as e:  # one unreadable spec never hides the others
            log.warning("tables of %s: %s", r.get("pipeline_id"), scrub_error(e))
            continue
        if spec.style == "sdp":  # a SQL job writes into ordinary tables, which are masked like any other
            yield spec


_KEPT = "pipeline_tables"


@contextmanager
def remembered(g: Gaia) -> Iterator[list[Table]]:
    """The scan asks for every column: read the pipelines once."""
    g.extras.pop(_KEPT, None)
    g.extras[_KEPT] = tables(g)
    try:
        yield tables(g)
    finally:
        g.extras.pop(_KEPT, None)


def tables(g: Gaia) -> list[Table]:
    kept = g.extras.get(_KEPT)
    if isinstance(kept, list):
        return list(kept)
    from gaia.services.pipelines.release import for_env

    out = []
    for spec in specs(g):
        homes = []
        for env in governance.envs(g, spec.pipeline_id):
            e = for_env(g, spec, env)
            if (home := f"{e.catalog}.{e.schema_}") not in homes:
                homes.append(home)
        for d in spec.published():
            if d.layer in ("validation", "quarantine"):
                continue
            t = Table(spec.pipeline_id, spec.name, d.name, spec, [f"{h}.{d.name}" for h in homes])
            for other in spec.datasets:
                if other.name == f"{d.name}_key_check":
                    t.copies |= {f"{h}.{other.name}": list(d.keys or _key_columns(other)) for h in homes}
                elif _sets_aside(other, d.name):
                    t.copies |= {f"{h}.{other.quarantine_name()}": [] for h in homes}
            out.append(t)
    return out


def _key_columns(d: Dataset) -> list[str]:
    """The keys a repeated-key check lists: ``SELECT `a`, `b`, COUNT(*) ...``."""
    head = (d.sql or "").removeprefix("SELECT ").split(", COUNT(*)", 1)[0]
    return [c.strip().strip("`").replace("``", "`") for c in head.split(", ") if c.strip()]


def _sets_aside(d: Dataset, table: str) -> bool:
    return d.quarantine_name() == f"{table}_quarantine" and any(
        e.action == "quarantine" for e in d.expectations
    )


def find(g: Gaia, asset_id: str) -> Table | None:
    a = asset_id.lower()
    return next(
        (t for t in tables(g) if a in {x.lower() for x in t.assets} or a in {x.lower() for x in t.copies}),
        None,
    )


def get(g: Gaia, pipeline_id: str, name: str) -> Table | None:
    return next(
        (t for t in tables(g) if t.pipeline_id == pipeline_id and t.name.lower() == name.lower()),
        None,
    )


def problem(g: Gaia, t: Table) -> str | None:
    """Why this table's code can't carry a mask, in words for the person."""
    d, p = t.dataset, g.cfg.pipelines
    if d.kind == "files":
        return (
            "This table takes files as they arrive, so its columns aren't fixed and can't be masked. Limit who can "
            "read it, and mask the tables built from it."
        )
    if d.kind.startswith("auto_cdc") and d.scd_type == 2:
        return (
            "This table keeps every version of a row, and Gaia can't write a mask into its code yet. Limit who can "
            "read it."
        )
    if not _columns(t.spec, t.name):
        return "Gaia doesn't know this table's columns yet. Draft its pipeline again first."
    if not g.cfg.governance.exempt_gaia_jobs:
        return 'The pipeline would store masked values. Turn on "Gaia\'s jobs see real values" in Settings first.'
    if p.prod_schema and p.deploy_mode() == "git" and not p.run_as_prod:
        return (
            "Gaia doesn't know who runs this pipeline in production, and that identity has to see real values. Set "
            "it in Settings, Modules, Pipelines first."
        )
    return None


def _columns(spec: PipelineSpec, table: str) -> list[ColumnDef]:
    return spec.dataset(table).columns or next(
        (cols for name, cols in spec.outputs.items() if name.lower() == table.lower()), []
    )


# -- the masks a pipeline's code has to have ---------------------------------------------------------------
def wanted(g: Gaia, pid: str) -> dict[str, dict[str, str]]:
    """{table: {lower-case column: function}}: masks that are in place and that nobody agreed to take off."""
    out: dict[str, dict[str, str]] = {}
    if not g.store.table_exists(CONTROLS):
        return out
    for row in g.store.select(CONTROLS, {"is_current": True, "kind": "mask"}, order_by="control_id"):
        params = items.loads(row.get("params_json"), {})
        home = params.get("pipeline") or {}
        if home.get("id") == pid and _stands(g, row):
            out.setdefault(str(home["table"]), {})[str(row["column_name"]).lower()] = str(params["function"])
    return out


def _stands(g: Gaia, row: dict) -> bool:
    if row["status"] == Status.REJECTED.value:  # someone accepted that it was taken off
        return False
    if row["status"] == Status.APPROVED.value and row["operation"] == "remove":
        return False
    live = (Status.PUBLISHED.value, Status.DRIFTED.value)
    if row["status"] in live:
        return bool(row["operation"] == "apply")
    # a change is waiting: what was in place before it still is
    past = [
        h
        for h in items.history(g.store, "gov_control", str(row["control_id"]))
        if h["status"] in live and int(h["version"]) <= int(row["version"])
    ]
    return bool(past) and max(past, key=lambda h: int(h["version"]))["operation"] == "apply"


def write_into(g: Gaia, spec: PipelineSpec) -> None:
    """The masks in the drafted code: on the table, the rows set aside from it and its repeated-key check."""
    for table, by_column in wanted(g, spec.pipeline_id).items():
        if spec.style != "sdp" or not any(d.name == table for d in spec.datasets):
            continue
        main = spec.dataset(table)
        cols = _columns(spec, table)
        types = {c.name.lower(): c for c in cols}
        fns = {types[c].name: fn for c, fn in by_column.items() if c in types}
        if not fns:
            continue
        for d in spec.datasets:
            if d.name == f"{table}_key_check":
                keys = [k for k in (main.keys or _key_columns(d)) if k.lower() in types]
                hit = {k: fns[types[k.lower()].name] for k in keys if types[k.lower()].name in fns}
                if hit:
                    d.masks = hit
                    d.columns = [ColumnDef(name=k, type=types[k.lower()].type) for k in keys]
                    d.columns.append(ColumnDef(name="rows_per_key", type="bigint"))
            elif d is main or _sets_aside(d, table):
                d.masks, d.columns = dict(fns), [c.model_copy() for c in cols]


def out_of_step(g: Gaia, pid: str, files: dict[str, str]) -> bool:
    """Whether this code lacks a mask that is in place, or still has one that was approved to go."""
    want = wanted(g, pid)
    code = {k: v.lower() for k, v in files.items() if k.startswith("transformations/")}
    allowed = {fn.rsplit(".", 1)[-1] for by in want.values() for fn in by.values()}
    names = {w for v in code.values() for w in v.replace("`", " ").split() if w.startswith(FUNCTION)}
    if names - allowed:
        return True
    for t in tables(g) if want else []:
        if t.pipeline_id != pid or t.name not in want:
            continue
        known = {c.name.lower() for c in _columns(t.spec, t.name)}
        for col, fn in want[t.name].items():
            fn = fn.rsplit(".", 1)[-1]
            places = {t.name} | {
                a.rsplit(".", 1)[-1]
                for a, only in t.copies.items()
                if not only or col in {c.lower() for c in only}
            }
            if col in known and any(fn not in _file(code, p) for p in places):
                return True
    return False


def _file(code: dict[str, str], table: str) -> str:
    return next((v for k, v in code.items() if k.endswith(f"/{table}.sql")), "")


def still_deployed(g: Gaia, pid: str, function: str) -> list[str]:
    """Environments whose deployed code still names ``function``. Dropping it there would break the next update."""
    from gaia.services.pipelines.release import deployed

    out = []
    for env, ref in deployed(g, pid).items():
        if g.pipeline_ops is None:
            raise RuntimeError(
                "Gaia can't read the deployed pipeline, so it leaves the mask function in place."
            )
        _, files = g.pipeline_ops.current_spec(ref)
        if any(function.rsplit(".", 1)[-1].lower() in v.lower() for v in files.values()):
            out.append(env)
    return out


# -- what a column holds, from where it comes ---------------------------------------------------------------
def from_sources(g: Gaia, t: Table) -> dict[str, Verdict]:
    """{lower-case column: verdict}: a column made from a personal one is personal, whatever it is called."""
    from gaia.services.masking import Sensitivity

    sens = Sensitivity(g, describe=False)
    out: dict[str, Verdict] = {}
    for pid in t.spec.project_ids:
        try:
            project = load_project(g, pid)
        except KeyError:  # deleted since
            continue
        if project.model.target.lower() != t.name.lower():
            continue
        for m in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True}):
            if m.get("status") not in governance.APPROVED or only_counts(m.get("transform_expr")):
                continue
            for ref in row_refs(m, project):
                v = sens.for_ref(ref)
                if v.sensitive and not v.unchecked:
                    out.setdefault(str(m["target_column"]).lower(), v)
                    break
    return out
