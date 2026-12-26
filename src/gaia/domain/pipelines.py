"""Pipeline spec: the one structured description both the SQL renderer and the local simulator read.

Dataset SQL refers to other datasets of the same pipeline as ``{{name}}`` (batch read) or
``{{stream:name}}`` (streaming read); anything else is a fully qualified Unity Catalog name."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

REF = re.compile(r"\{\{(?:(stream):)?([A-Za-z_][A-Za-z0-9_]*)\}\}")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

Layer = Literal["bronze", "staging", "silver", "gold", "quarantine", "validation"]
# temp_view: pipeline-private view; materialized_view: full recompute; streaming_table: append flows;
# auto_cdc: change feed with a sequence column; auto_cdc_snapshot: compare successive snapshots;
# files: Auto Loader bronze table; merge_task: a SQL job task that checks, then writes a table the pipeline
# can't own (``sql_job`` style, 12.6).
Kind = Literal[
    "temp_view",
    "materialized_view",
    "streaming_table",
    "auto_cdc",
    "auto_cdc_snapshot",
    "files",
    "merge_task",
]
Action = Literal["warn", "quarantine", "drop", "fail"]
RESET_ALLOWED = "pipelines.reset.allowed"


def refs(sql: str | None) -> list[str]:
    return [m.group(2) for m in REF.finditer(sql or "")]


class Expectation(BaseModel):
    name: str  # constraint name, unique per dataset
    expr: str  # passes when true: NOT (<failure expression>)
    action: Action = "warn"
    rule_id: str | None = None
    rule_version: int | None = None
    description: str = ""


class ColumnDef(BaseModel):
    name: str
    type: str
    comment: str = ""


class Flow(BaseModel):
    """One input of a streaming table or AUTO CDC target: an append flow, or one CDC source."""

    name: str
    sql: str


class Dataset(BaseModel):
    name: str
    layer: Layer
    kind: Kind
    sql: str | None = None  # SELECT body (views, materialized views, snapshot query)
    flows: list[Flow] = Field(default_factory=list)  # streaming_table and auto_cdc inputs
    keys: list[str] = Field(default_factory=list)
    sequence_by: str | None = None
    delete_when: str | None = None  # SQL condition on the source row
    scd_type: Literal[1, 2] = 1
    except_columns: list[str] = Field(default_factory=list)  # source columns not stored
    track_history_except: list[str] = Field(default_factory=list)  # SCD 2: changes here don't version
    expectations: list[Expectation] = Field(default_factory=list)
    comment: str = ""
    columns: list[ColumnDef] = Field(default_factory=list)  # the full output schema, when declared
    masks: dict[str, str] = Field(
        default_factory=dict
    )  # column -> mask function (catalog.schema.name), D-230
    properties: dict[str, str] = Field(default_factory=dict)
    path: str | None = None  # files: the volume folder
    format: str = "csv"
    target: str | None = None  # mapping target this dataset loads, if any
    quarantine: str | None = (
        None  # table for rows failing quarantine expectations (default <name>_quarantine)
    )

    def quarantine_name(self) -> str:
        return self.quarantine or f"{self.name}_quarantine"

    @field_validator("name")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not _IDENT.match(v):
            raise ValueError(f"dataset name {v!r} must be a plain identifier")
        return v

    def upstreams(self) -> list[str]:
        out: list[str] = []
        for sql in [self.sql, *(f.sql for f in self.flows)]:
            out += [r for r in refs(sql) if r not in out]
        return out

    def resettable(self) -> bool:
        return self.properties.get(RESET_ALLOWED, "true").lower() != "false"


class PipelineSpec(BaseModel):
    pipeline_id: str
    name: str
    subject_area: str
    catalog: str
    schema_: str = Field(alias="schema")
    datasets: list[Dataset] = Field(default_factory=list)
    style: Literal["sdp", "sql_job"] = "sdp"
    schedule: str = ""
    timezone: str = "UTC"
    run_as: str = ""
    serverless: bool = True
    project_ids: list[str] = Field(default_factory=list)
    configuration: dict[str, str] = Field(default_factory=dict)
    post_update_rules: list[str] = Field(
        default_factory=list
    )  # dataset rules gaia-dq-run checks after each update
    outputs: dict[str, list[ColumnDef]] = Field(default_factory=dict)  # target columns, for change classes

    model_config = {"populate_by_name": True}

    def dataset(self, name: str) -> Dataset:
        for d in self.datasets:
            if d.name == name:
                return d
        raise KeyError(name)

    def order(self) -> list[Dataset]:
        """Datasets in dependency order; unknown references and cycles are errors."""
        by = {d.name: d for d in self.datasets}
        if len(by) != len(self.datasets):
            raise ValueError("dataset names must be unique in a pipeline")
        out: list[Dataset] = []
        state: dict[str, int] = {}

        def visit(n: str, path: tuple[str, ...]) -> None:
            if state.get(n) == 2:
                return
            if state.get(n) == 1:
                raise ValueError(f"cycle: {' -> '.join((*path, n))}")
            if n not in by:
                raise ValueError(f"{path[-1] if path else '?'} reads {n!r}, which isn't in this pipeline")
            state[n] = 1
            for u in by[n].upstreams():
                visit(u, (*path, n))
            state[n] = 2
            out.append(by[n])

        for d in self.datasets:
            visit(d.name, ())
        return out

    def checked_for(self, name: str) -> list[Dataset]:
        """The datasets whose failing rows are kept aside for this table: itself, or the private views it is filled
        from, which carry the checks of a table filled by AUTO CDC."""
        by = {d.name: d for d in self.datasets}
        out, todo, seen = [], [name], set()
        while todo:
            n = todo.pop()
            d = by.get(n)
            if n in seen or d is None or (n != name and d.kind != "temp_view"):
                continue
            seen.add(n)
            todo += d.upstreams()
            if any(e.action == "quarantine" for e in d.expectations):
                out.append(d)
        return out

    def with_asides(self, names: list[str]) -> list[str]:
        """These tables, and the ones that keep their failing rows aside. A rebuild takes both: it reads every row
        again, so an old failing row would stay listed, or be there twice."""
        aside = [d.quarantine_name() for n in names for d in self.checked_for(n)]
        return list(dict.fromkeys([*names, *aside]))

    def published(self) -> list[Dataset]:
        return [d for d in self.datasets if d.kind != "temp_view"]

    def spec_hash(self) -> str:
        body = self.model_dump(mode="json", by_alias=True)
        for d in body["datasets"]:
            if not d["masks"]:  # a spec from before masks keeps its hash
                del d["masks"]
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def code_hash(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for k in sorted(files):
        h.update(k.encode() + b"\0" + files[k].encode() + b"\0")
    return h.hexdigest()[:16]


def written_for(spec: PipelineSpec, text: str) -> bool:
    """Whether Gaia wrote this code for this pipeline: its first line says so (``draft.header``)."""
    return f"Generated by GAIA · pipeline {spec.name} v" in text.split("\n", 1)[0]


class DeployedRef(BaseModel):
    pipeline_id: str  # GAIA's id
    env: str
    platform_id: str  # the workspace's pipeline id
    job_id: str | None = None
    code_hash: str = ""
    spec_hash: str = ""
    schedule: str = ""  # what its job was deployed with; empty for deployments from before it was recorded
    others: list[str] = Field(
        default_factory=list
    )  # files in its folder that Gaia didn't write and left alone


class ValidationResult(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)
    datasets: list[str] = Field(default_factory=list)
    update_id: str | None = None


UpdateState = Literal["QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELED"]


class UpdateStatus(BaseModel):
    update_id: str
    state: UpdateState
    started_at: datetime | None = None
    ended_at: datetime | None = None
    error: str | None = None
    full_refresh: list[str] = Field(default_factory=list)


class PipelineEvent(BaseModel):
    """The subset of the pipeline event log GAIA reads (event_type, origin, details)."""

    id: str
    timestamp: datetime
    event_type: str  # create_update, update_progress, flow_progress, ...
    update_id: str
    dataset: str | None = None
    level: str = "INFO"
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class FullRefreshRefused(RuntimeError):
    """A full refresh of a table marked non-resettable (``pipelines.reset.allowed = false``)."""


NO_AREA = "General"  # what a pipeline is filed under when its tables have no business domain


def area_name(row: dict[str, Any]) -> str:
    """What people see a pipeline called: its business domain, or the tables it fills when there is none. Only the
    words on the page: the pipeline keeps its own name and id."""
    area = str(row.get("subject_area") or row.get("name") or "")
    if area != NO_AREA:
        return area
    try:
        made = json.loads(row.get("spec_json") or "{}").get("datasets") or []
    except (ValueError, AttributeError):
        return area
    made = [d for d in made if d.get("kind") != "temp_view"]
    ends = [d for d in made if d.get("target")] or [
        d for d in made if d.get("layer") not in ("validation", "quarantine")
    ]
    names = list(
        dict.fromkeys(str(d.get("target") or d.get("name")).split(".")[-1].replace("_", " ") for d in ends)
    )
    if not names:
        return area
    said = names if len(names) <= 2 else [names[0], f"{len(names) - 1} more"]
    text = " and ".join(said)
    return text[:1].upper() + text[1:]
