"""Connect a new system (spec 12.5, D-208): Gaia drafts the setup of a Databricks ready-made connector, an engineer
approves it, the customer puts the login into a Unity Catalog connection, and then the load is created.

Gaia writes no connector and never sees a login: a request has no field for one, and the connection is only ever
looked up by name and type. A system without a ready-made connector goes to the team, with what they need to know."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import yaml
from pydantic import BaseModel, Field, ValidationError

from gaia.domain.assets import AssetRef
from gaia.domain.connect import NO_SECRETS, IngestRef, SourceTable, SystemRequest
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.pipelines import code_hash
from gaia.domain.review import SELF_PROMOTION, Actor, Approval
from gaia.services import access, items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.platform_writes import platform_write
from gaia.services.review import ReviewService

ITEM, TABLE = "source_system", "gaia_source_systems"
TEAM = "team"
MAX_TABLES = 250  # Databricks' limit for one ingestion pipeline
ENGINEERS = {Role.ENGINEER, Role.ADMIN}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONNECTION = re.compile(r"^[\w-]+$")


class Connector(BaseModel):
    id: str
    name: str
    kind: str  # app | report | database | mounted
    type: str
    state: str
    schema_: str = Field(default="", alias="schema")
    aliases: list[str]
    thing: str = "table"
    notes: list[str] = Field(default_factory=list)
    needs_jar: bool = False
    needs_database: bool = False
    change_log: bool = False


@dataclass
class Match:
    """What Gaia makes of a system's name. ``sure`` only when the name is the product's name and nothing else."""

    connector: Connector | None = None
    sure: bool = False
    by_hand: str = ""  # Databricks has a connector, but Gaia doesn't draft it
    say: str = ""


@dataclass
class Plan:
    connector: Connector | None  # None: the team lands it
    files: dict[str, str]
    steps: list[dict[str, str]]  # who, what, sql
    warnings: list[str] = field(default_factory=list)
    landing: list[str] = field(default_factory=list)  # every table named in the request


class ConnectError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(" ".join(problems))


# -- which connector -----------------------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _registry() -> dict[str, Any]:
    return dict(yaml.safe_load((Path(__file__).parent / "connectors.yaml").read_text()))


@lru_cache(maxsize=1)
def connectors() -> dict[str, Connector]:
    return {c["id"]: Connector.model_validate(c) for c in _registry()["connectors"]}


def checked_on() -> str:
    return str(_registry()["checked"])


def _words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


def match(system: str) -> Match:
    """The longest known name wins, so "Oracle NetSuite" isn't an Oracle database."""
    said = f" {_words(system)} "
    if not said.strip():
        return Match()
    found: list[tuple[int, Match]] = []
    for c in connectors().values():
        for a in map(_words, c.aliases):
            if f" {a} " in said:
                found.append((len(a), Match(c, sure=said.strip() == a)))
    for name in _registry()["by_hand"]:
        if f" {_words(name)} " in said:
            found.append((len(_words(name)), Match(by_hand=name)))
    for t in _registry()["team"]:
        for a in map(_words, t["match"]):
            if f" {a} " in said:
                found.append((len(a), Match(say=t["say"])))
    return max(found, key=lambda x: x[0])[1] if found else Match()


def resolve(req: SystemRequest) -> Connector | None:
    """The connector to draft, or None for the team. Raises when a person has to say which it is."""
    if req.connector == TEAM:
        return None
    if req.connector:
        if req.connector not in connectors():
            raise ConnectError([f"Gaia doesn't know the connector {req.connector}."])
        return connectors()[req.connector]
    m = match(req.system)
    if m.connector and not m.sure:
        raise ConnectError([f"Is this {m.connector.name}? Choose how to connect it."])
    return m.connector


# -- names ---------------------------------------------------------------------------------------------------
def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def system_id(name: str) -> str:
    return f"src:{slug(name)}"


def landing_name(t: SourceTable, kind: str) -> str:
    """A plain table name, whatever the source calls it. Empty when nothing usable is left of it."""
    raw = t.lands_as or t.table
    if kind == "report" and not t.lands_as:
        raw = t.table.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    name = slug(raw)
    return f"t_{name}" if name[:1].isdigit() else name


def _label(t: SourceTable) -> str:
    if t.table:
        return ".".join(x for x in (t.database, t.schema_, t.table) if x)
    return " in ".join(x for x in ("every table", ".".join(y for y in (t.database, t.schema_) if y)) if x)


def _first(text: str) -> str:
    """At the start of a sentence. The source's own names keep their case."""
    return text[:1].upper() + text[1:] if text.startswith("every table") else text


def _schema_name(g: Gaia, lands_in: str) -> str:
    cat, sch = lands_in.split(".", 1)
    ref = AssetRef(catalog=cat, schema_=sch, table="t")
    sample = g.engine.table_name(ref)
    return sample[: -len(ref.table) - (2 if sample.endswith("`") else 0)].rstrip(".")


# what the last look at a schema said, so one draft asks for its tables once
_PLACES: WeakKeyDictionary[Any, dict[str, tuple[float, str]]] = WeakKeyDictionary()


def _tables_in(g: Gaia, lands_in: str) -> list[dict[str, Any]]:
    """What SHOW TABLES says. Empty when the schema isn't there, which ``_place_missing`` then knows."""
    rows, missing = [], ""
    try:
        rows = g.engine.sql(f"SHOW TABLES IN {_schema_name(g, lands_in)}")
    except Exception as e:
        said = str(e).upper().replace(" ", "_")
        if "NOT_FOUND" not in said and "NO_SUCH_" not in said:
            raise
        missing = "catalog" if re.search(r"NO_SUCH_CATALOG|CATALOG\S*_NOT_FOUND", said) else "schema"
    _PLACES.setdefault(g.engine, {})[lands_in] = (time.monotonic(), missing)
    return rows


def _place_missing(g: Gaia, lands_in: str) -> str:
    """What isn't there yet of where the tables land: "catalog", "schema", or nothing. Nothing too when Gaia can't
    tell, so the setup never asks for something it only guesses."""
    at, missing = _PLACES.setdefault(g.engine, {}).get(lands_in, (float("-inf"), ""))
    if time.monotonic() - at < 5:
        return missing
    try:
        _tables_in(g, lands_in)
    except Exception:
        return ""
    return _PLACES[g.engine][lands_in][1]


def existing(g: Gaia, lands_in: str, names: list[str]) -> set[str]:
    """Which of ``names`` are tables in ``lands_in`` now."""
    cat, sch = lands_in.split(".", 1)
    refs = [AssetRef(catalog=cat, schema_=sch, table=n) for n in names]
    if len(refs) <= 5:
        return {r.table for r in refs if g.engine.table_exists(r)}
    there = {str(r.get("tableName") or "").lower() for r in _tables_in(g, lands_in)}
    return {n for n in names if n.lower() in there}


WHOLE_KINDS = ("database", "mounted")
# the form's hint and what it answers to an empty table are the same words
WHOLE_SCHEMA = (
    "To copy every table in a schema, add one row for it: fill in where the schema is, and leave Table empty."
)


def parse(raw: dict[str, Any]) -> SystemRequest:
    """What a person typed. An error never repeats the text: it may hold the login that made it fail."""
    try:
        return SystemRequest.model_validate(raw)
    except ValidationError as e:
        said = []
        for x in e.errors(include_input=False, include_url=False):
            where = ".".join(str(p) for p in x["loc"])
            said.append(
                NO_SECRETS
                if NO_SECRETS in x["msg"]
                else "Give the system a name of at most 60 characters."
                if where == "name"
                else f"{where or 'The form'}: {x['msg']}"
            )
    raise ConnectError(said)


# -- checks --------------------------------------------------------------------------------------------------
def problems(g: Gaia, req: SystemRequest, c: Connector | None) -> list[str]:
    """What a person has to fix before this can be drafted, in their words."""
    out: list[str] = []
    if not slug(req.name):
        out.append("Give the system a name with letters or numbers in it.")
    if not (req.system or req.connector):
        out.append("Say what kind of system it is.")
    parts = req.lands_in.split(".")
    if len(parts) != 2 or not all(_CONNECTION.match(p) for p in parts):
        out.append("Say where the tables land, as catalog.schema.")
    elif req.lands_in.lower() == f"{g.cfg.state.catalog}.{g.cfg.state.schema_}".lower():
        out.append("That schema holds Gaia's own tables. Choose another one.")
    if not req.tables:
        whole = c is not None and c.kind in WHOLE_KINDS
        out.append("List at least one table." + (f" {WHOLE_SCHEMA}" if whole else ""))
    if c is None:
        return out + _name_problems(g, req, "database")
    if c.kind != "mounted" and not _CONNECTION.match(req.connection):
        out.append(
            "Name the connection in Databricks that holds, or will hold, the login. Letters, numbers, - and _."
        )
    if c.needs_jar and not re.match(r"^/Volumes/[^/]+/[^/]+/[^/]+/.+\.jar$", req.jar_path):
        out.append(f"{c.name} needs its driver file in a volume: /Volumes/catalog/schema/volume/NQjc.jar.")
    if req.method == "change_log" and not c.change_log:
        out.append(f"Gaia sets up the change log only for SQL Server. Read {c.name} on a schedule instead.")
    if not re.match(r"^\S+(\s+\S+){5,6}$", req.schedule):
        out.append("The schedule isn't one Databricks can read.")
    for t in req.tables:
        out += [f"{_first(_label(t))}: {p}" for p in _table_problems(req, c, t)]
    return out + _name_problems(g, req, c.kind)


def _table_problems(req: SystemRequest, c: Connector, t: SourceTable) -> list[str]:
    out = []
    if c.kind == "report":
        if not re.match(r"^https://\S+$", t.table):
            out.append("type the report's full address, starting with https://.")
        if not t.keys:
            out.append("say which column identifies a row. Workday reports can't load without it.")
    elif c.kind == "app":
        if not t.table:
            out.append(f"name the {c.thing}.")
    else:
        if not t.schema_:
            out.append("say which schema it's in.")
        if c.needs_database and not t.database:
            out.append(
                "say which foreign catalog it's in." if c.kind == "mounted" else "say which database it's in."
            )
        if c.kind == "mounted":
            if not t.changed_by:
                out.append(
                    "name a column that shows when a row changed. Without one Databricks can't load it this way."
                )
            if t.keep != "add" and not t.keys:
                out.append("say which columns identify a row, or only add new rows.")
        if t.keep == "add" and req.method == "schedule" and not t.changed_by:
            out.append("name a column that only grows, so new rows can be told from old ones.")
        if t.keep == "add" and req.method == "change_log":
            out.append("the change log can keep the latest rows or their history, not only add rows.")
    if t.deleted_when:
        if c.kind not in ("database", "mounted") or req.method == "change_log":
            out.append("leave out the deleted-row condition. This connector finds deleted rows its own way.")
        else:
            try:
                sqlsafe.checked_expression(t.deleted_when)
            except sqlsafe.UnsafeSQL as e:
                out.append(f"Gaia can't use the deleted-row condition: {str(e).rstrip('.')}.")
    if not t.table and t.lands_as:
        out.append("a whole schema keeps its own table names, so leave the new name empty.")
    return out


def _name_problems(g: Gaia, req: SystemRequest, kind: str) -> list[str]:
    out: list[str] = []
    place = [_CONNECTION.match(p) for p in req.lands_in.split(".")]
    seen: dict[str, SourceTable] = {}
    for t in req.tables:
        if not t.table:
            continue
        n = landing_name(t, kind)
        if not _NAME.match(n):
            out.append(f"{_label(t)}: type the name it should have in Databricks, in plain letters.")
        elif n in seen:
            out.append(
                f"{_label(seen[n])} and {_label(t)} would both land as {n}. Give one of them another name."
            )
        else:
            seen[n] = t
    sid = system_id(req.name)
    ours = landed_by(g)
    for n in seen:
        other = ours.get(f"{req.lands_in}.{n}".lower())
        if other and other["system_id"] != sid:
            out.append(f"{other['name']} already lands {n} in {req.lands_in}.")
    created = items.loads((items.get_current(g.store, ITEM, sid) or {}).get("created_json"), {}) or {}
    mine = {k for k, r in ours.items() if r["system_id"] == sid} if created else set()
    there = existing(g, req.lands_in, list(seen)) if seen and len(place) == 2 and all(place) else set()
    return out + [
        f"{n} is already a table in {req.lands_in}. Databricks won't load into it. Choose another name."
        for n in sorted(there)
        if f"{req.lands_in}.{n}".lower() not in mine
    ]


def landed_by(g: Gaia) -> dict[str, dict[str, Any]]:
    """Landing table (lower case) -> the current system row that loads it."""
    if not g.store.table_exists(TABLE):
        return {}
    gone = (Status.REJECTED.value, Status.RETIRED.value)
    return {
        str(a).lower(): r
        for r in g.store.select(TABLE, {"is_current": True})
        if r["status"] not in gone
        for a in items.loads(r["landing_json"], []) or []
    }


# -- the draft -----------------------------------------------------------------------------------------------
def _object(req: SystemRequest, c: Connector, t: SourceTable) -> dict[str, Any]:
    cat, sch = req.lands_in.split(".", 1)
    to = {"destination_catalog": cat, "destination_schema": sch}
    conf: dict[str, Any] = {}
    if c.kind in ("database", "mounted") and req.method == "schedule":
        # Databricks reads the key from the source's change log itself and ignores this there.
        if t.keys:
            conf["primary_keys"] = t.keys
        query: dict[str, Any] = {}
        if t.changed_by:
            query["cursor_columns"] = [t.changed_by]
        if t.deleted_when:
            query["deletion_condition"] = t.deleted_when
        if query:
            conf["query_based_connector_config"] = query
    if c.kind == "report":
        conf["primary_keys"] = t.keys
    if t.keep != "latest":
        conf["scd_type"] = {"history": "SCD_TYPE_2", "add": "APPEND_ONLY"}[t.keep]
    extra = {"table_configuration": conf} if conf else {}
    if c.kind == "report":
        return {
            "report": {"source_url": t.table, **to, "destination_table": landing_name(t, c.kind), **extra}
        }
    src: dict[str, Any] = {"source_catalog": t.database} if t.database else {}
    src["source_schema"] = t.schema_ or c.schema_
    if not t.table:
        return {"schema": {**src, **to, **extra}}
    return {
        "table": {**src, "source_table": t.table, **to, "destination_table": landing_name(t, c.kind), **extra}
    }


def resources(req: SystemRequest, c: Connector) -> dict[str, Any]:
    """Pipelines and the job that runs them, as a Databricks bundle describes them. The same definition is
    sent when Gaia creates them, so what was approved is what runs."""
    key, sid = slug(req.name), system_id(req.name)
    cat, sch = req.lands_in.split(".", 1)
    base = {"catalog": cat, "schema": sch, "tags": {"gaia_system": sid}}
    pipelines: dict[str, Any] = {}
    common: dict[str, Any] = {}
    gateway = f"gaia_{key}_gateway"
    if c.kind == "mounted":
        common["ingest_from_uc_foreign_catalog"] = True
    elif req.method == "change_log":
        pipelines[gateway] = {
            "name": gateway,
            **base,
            "continuous": True,
            "gateway_definition": {
                "connection_name": req.connection,
                "gateway_storage_catalog": cat,
                "gateway_storage_schema": sch,
            },
        }
        common["ingestion_gateway_id"] = f"${{resources.pipelines.{gateway}.id}}"
    else:
        common["connection_name"] = req.connection
        if c.kind == "database":
            common["connector_type"] = "QUERY_BASED"
    if c.needs_jar:
        common["netsuite_jar_path"] = req.jar_path
    objects = [_object(req, c, t) for t in req.tables]
    tasks = []
    chunks = [objects[i : i + MAX_TABLES] for i in range(0, len(objects), MAX_TABLES)]
    for i, chunk in enumerate(chunks, start=1):
        name = f"gaia_{key}_load" + (f"_{i}" if len(chunks) > 1 else "")
        pipelines[name] = {
            "name": name,
            **base,
            "serverless": True,
            "continuous": False,
            "ingestion_definition": {**common, "objects": chunk},
        }
        tasks.append(
            {
                "task_key": f"load_{i}",
                "pipeline_task": {"pipeline_id": f"${{resources.pipelines.{name}.id}}"},
            }
        )
    job = {
        "name": f"gaia_{key}_load",
        "tags": {"gaia_system": sid},
        "schedule": {"quartz_cron_expression": req.schedule, "timezone_id": req.timezone},
        "tasks": tasks,
    }
    return {"pipelines": pipelines, "jobs": {f"gaia_{key}_job": job}}


def _warnings(g: Gaia, req: SystemRequest, c: Connector) -> list[str]:
    out = []
    if c.state in ("preview", "beta"):
        word = {"preview": "in preview", "beta": "in Beta"}[c.state]
        out.append(
            f"Databricks lists this connector as {word}. A workspace admin may have to turn it on first."
        )
    if c.state == "unknown":
        out.append(
            "Gaia couldn't tell whether this connector is still in preview. Check its page before you rely on it."
        )
    if c.kind in ("database", "mounted") and req.method == "schedule":
        full = [t for t in req.tables if not t.changed_by]
        if full:
            out.append(
                f"No changed-at column was given for {_some(full)}, so every load reads the whole table again. "
                "That's fine for small tables."
            )
        no_key = [t for t in req.tables if t.table and not t.keys and t.keep != "add"]
        if no_key:
            out.append(
                f"No key columns were given for {_some(no_key)}. Databricks uses the source's own key if there is "
                "one. Without one, rows that are exactly the same become a single row."
            )
        stay = [t for t in req.tables if not t.deleted_when]
        if stay:
            out.append(
                f"Rows deleted in the source stay in Databricks for {_some(stay)}. A condition that marks deleted "
                f"rows{', or following the change log,' if c.change_log else ''} catches them."
            )
        if any(t.changed_by for t in req.tables):
            out.append("Rows whose changed-at column is empty aren't loaded.")
    if req.method == "change_log":
        out.append(
            "The change log needs a second pipeline that runs all day on classic compute, so it costs money "
            "between loads too."
        )
    whole = [t for t in req.tables if not t.table]
    if whole:
        out.append(
            f"{_first(_some(whole))} is copied, and so is any table added there later, including ones with "
            "personal data."
        )
    return out + list(c.notes)


def _some(ts: list[SourceTable]) -> str:
    names = [_label(t) for t in ts]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _what(req: SystemRequest, thing: str) -> str:
    """What is copied: "3 tables and every table in sales.public"."""
    n = sum(bool(t.table) for t in req.tables)
    named = [f"{n} {thing}{'' if n == 1 else 's'}"] if n else []
    parts = [*named, *(_label(t) for t in req.tables if not t.table)]
    return " and ".join(x for x in (", ".join(parts[:-1]), parts[-1]) if x)


def _jobs_run_as(g: Gaia) -> str:
    """Who Gaia's jobs run as, for the GRANT lines, or a placeholder when Gaia can't tell."""
    from gaia.services.governance import _job_principal

    who = os.environ.get("GAIA_JOB_PRINCIPAL") or _job_principal(g)
    return _q(who) if who and "`" not in who else "`<service principal that runs Gaia's jobs>`"


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _in_scope(g: Gaia, lands_in: str) -> bool:
    import fnmatch

    probe = f"{lands_in}.x".lower()
    return any(fnmatch.fnmatch(probe, p.lower()) for p in g.cfg.scope.include)


def _steps(g: Gaia, req: SystemRequest, c: Connector | None) -> list[dict[str, str]]:
    cat, sch = req.lands_in.split(".", 1)
    out: list[dict[str, str]] = []

    def step(who: str, what: str, sql: str = "") -> None:
        out.append({"who": who, "what": what, "sql": sql})

    if missing := _place_missing(g, req.lands_in):
        make = [f"CREATE SCHEMA IF NOT EXISTS {_q(cat)}.{_q(sch)};"]
        if missing == "catalog":
            make.insert(0, f"CREATE CATALOG IF NOT EXISTS {_q(cat)};")
        step(
            "Your Databricks admin",
            f"Create the {'catalog and the schema' if missing == 'catalog' else 'schema'} the tables land in, "
            f"{req.lands_in}. Gaia can't find it in Databricks yet.",
            "\n".join(make),
        )
    who = _jobs_run_as(g)
    if c is None:
        step(
            "Your data team",
            f"Bring the tables into {req.lands_in} with the tool of their choice, under the names listed here.",
        )
    else:
        if c.kind == "report":
            step("The Workday admin", "Create an account that can run these reports, and nothing else.")
        elif c.kind != "mounted":
            step(
                f"The {c.name} admin",
                f"Create an account that can only read, and only these {c.thing}s."
                + (
                    " Turn on change tracking or change data capture for them."
                    if req.method == "change_log"
                    else ""
                ),
            )
        grants = [f"GRANT USE CATALOG ON CATALOG {_q(cat)} TO {who};"]
        more = ", CREATE VOLUME" if req.method == "change_log" else ""
        grants.append(f"GRANT USE SCHEMA, CREATE TABLE{more} ON SCHEMA {_q(cat)}.{_q(sch)} TO {who};")
        if c.kind == "mounted":
            for db in sorted({t.database for t in req.tables}):
                grants.append(f"GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG {_q(db)} TO {who};")
        else:
            step(
                "Your Databricks admin",
                f"In Catalog, add a connection of type {c.name} named {req.connection} and sign in there. The login "
                "stays in Databricks. Gaia never sees it.",
            )
            grants.insert(0, f"GRANT USE CONNECTION ON CONNECTION {_q(req.connection)} TO {who};")
        step("Your Databricks admin", "Let Gaia's jobs use it.", "\n".join(grants))
        if c.kind in ("database", "mounted"):
            step("Your network team", "Make sure Databricks can reach the database over the network.")
    if not _in_scope(g, req.lands_in):
        step(
            "A Gaia admin",
            f"Add {req.lands_in} to the tables Gaia reads, in Settings, once the first load is in.",
        )
    return out


def plan(g: Gaia, req: SystemRequest) -> Plan:
    """The whole draft. Raises ConnectError with every problem at once."""
    try:
        c = resolve(req)
    except ConnectError as e:
        raise ConnectError([*e.problems, *problems(g, req, None)]) from None
    if bad := problems(g, req, c):
        raise ConnectError(bad)
    kind = c.kind if c else "database"
    landing = [f"{req.lands_in}.{landing_name(t, kind)}" for t in req.tables if t.table]
    steps = _steps(g, req, c)
    if c is None:
        m = match(req.system)
        said = [
            f"Databricks has a ready-made connector for {m.by_hand}, but Gaia doesn't draft it. An engineer sets it "
            "up in Databricks, under Data ingestion."
            if m.by_hand
            else m.say
            or "Gaia knows no ready-made connector for this system, so your data team has to bring it in."
        ]
        return Plan(None, {"HANDOFF.md": _handoff(req, steps, said, kind)}, steps, said, landing)
    warnings = _warnings(g, req, c)
    doc = {
        "bundle": {"name": f"gaia-connect-{slug(req.name).replace('_', '-')}"},
        "resources": resources(req, c),
        "targets": {"prod": {"default": True}},
    }
    if c.kind == "mounted":
        doc["bundle"]["engine"] = "direct"  # needed to deploy ingest_from_uc_foreign_catalog
    text = "# Drafted by Gaia. It names the connection; the login is only in Databricks.\n" + yaml.safe_dump(
        doc, sort_keys=False, width=120, allow_unicode=True
    )
    return Plan(
        c, {"databricks.yml": text, "README.md": _readme(req, c, steps, warnings)}, steps, warnings, landing
    )


def _step_lines(steps: list[dict[str, str]]) -> list[str]:
    out = []
    for i, s in enumerate(steps, start=1):
        out.append(f"{i}. **{s['who']}:** {s['what']}")
        if s["sql"]:
            out += ["", "   ```sql", *(f"   {x}" for x in s["sql"].splitlines()), "   ```", ""]
    return out


def _readme(req: SystemRequest, c: Connector, steps: list[dict[str, str]], warnings: list[str]) -> str:
    return "\n".join(
        [
            f"# {req.name}",
            "",
            f"Copies {_what(req, c.thing)} from {c.name} into {req.lands_in}.",
            "",
            "## Before it can load",
            "",
            *_step_lines(steps),
            "",
            "## Good to know",
            "",
            *[f"- {w}" for w in warnings or ["Nothing special."]],
            "",
            "Deploy: `databricks bundle deploy -t prod`.",
            "",
        ]
    )


def _handoff(req: SystemRequest, steps: list[dict[str, str]], said: list[str], kind: str) -> str:
    cell = lambda x: str(x).replace("|", "\\|") or "-"  # noqa: E731
    return "\n".join(
        [
            f"# {req.name}: for the data team",
            "",
            f"System: {req.system or req.name}. {' '.join(said)}",
            "",
            *([req.note, ""] if req.note else []),
            "| In the source | Lands in | Key columns | Changed-at column |",
            "|---|---|---|---|",
            *[
                f"| {cell(_label(t))} | {req.lands_in}.{landing_name(t, kind) if t.table else '(same names)'} "
                f"| {cell(', '.join(t.keys))} | {cell(t.changed_by)} |"
                for t in req.tables
            ],
            "",
            *_step_lines(steps),
            "",
        ]
    )


# -- saving, approving -----------------------------------------------------------------------------------------
def _engineer(g: Gaia, actor: Actor, action: str, sid: str) -> None:
    if not ReviewService(g.store).roles_for(actor, None) & ENGINEERS:
        raise access.deny(
            g.store,
            actor,
            action=action,
            required="engineer or admin",
            message="Only an engineer or admin can connect a system.",
            entity_type=ITEM,
            entity_id=sid,
        )


def draft(g: Gaia, req: SystemRequest, actor: Actor) -> dict[str, Any]:
    """Save the draft for review. The same request twice changes nothing; a changed one is a new version."""
    sid = system_id(req.name)
    _engineer(g, actor, "draft_source_system", sid)
    p = plan(g, req)
    cur = items.get_current(g.store, ITEM, sid)
    created = (cur or {}).get("created_json")
    if cur and created:
        old = SystemRequest.model_validate_json(cur["request_json"])
        if (old.connection, old.method, cur["connector"]) != (
            req.connection,
            req.method,
            p.connector and p.connector.id,
        ):
            raise ConnectError(
                [
                    "This system already loads. Its connection and the way it reads can't be changed. Add it under a new name."
                ]
            )
    h = code_hash(p.files)
    if cur and cur["code_hash"] == h and cur["status"] not in (Status.REJECTED.value, Status.RETIRED.value):
        return cur
    return items.add_version(
        g.store,
        ITEM,
        cur,
        {
            "system_id": sid,
            "name": req.name,
            "system": req.system,
            "connector": p.connector.id if p.connector else TEAM,
            "connection_name": req.connection if p.connector and p.connector.kind != "mounted" else None,
            "lands_in": req.lands_in,
            "request_json": req.model_dump_json(by_alias=True),
            "landing_json": items.dumps(p.landing),
            "files_json": items.dumps(p.files),
            "code_hash": h,
            "steps_json": items.dumps(p.steps),
            "warnings_json": items.dumps(p.warnings),
            "created_json": created,
            "confidence": None,
            "evidence_json": "[]",
            "rationale": f"Databricks has a ready-made connector for {p.connector.name}."
            if p.connector and p.connector.kind != "mounted"
            else "Databricks can already read this database, so it can copy the tables on a schedule."
            if p.connector
            else p.warnings[0],
            "status": Status.PROPOSED.value,
            "proposed_by": f"user:{actor.name}",
            "proposed_at": items.now(),
            "assigned_role": Role.ENGINEER.value,
            "assigned_to": None,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        },
        actor=actor.name,
        actor_type=ActorType.USER,
        action="propose:source_system",
    )


def systems(g: Gaia) -> list[dict[str, Any]]:
    if not g.store.table_exists(TABLE):
        return []
    return g.store.select(TABLE, {"is_current": True}, order_by="name")


# -- creating it in Databricks -----------------------------------------------------------------------------------
def approved(g: Gaia, sid: str) -> dict[str, Any]:
    from gaia.services.pipelines.release import ReleaseError

    row = items.get_current(g.store, ITEM, sid)
    if row is None:
        raise KeyError(f"no system {sid}")
    if row["connector"] == TEAM:
        raise ReleaseError("Your data team brings this system in, so there's nothing for Gaia to create.")
    if row["status"] not in (Status.APPROVED.value, Status.PUBLISHED.value):
        raise ReleaseError("An engineer approves the setup before it's created.")
    if code_hash(items.loads(row["files_json"], {})) != row["code_hash"]:
        raise ReleaseError("The stored setup isn't the one that was approved. Draft and approve it again.")
    return row


def check_create(g: Gaia, sid: str, actor: Actor) -> dict[str, Any]:
    from gaia.services.pipelines.release import second_promoter

    _engineer(g, actor, "create_source_system", sid)
    row = approved(g, sid)
    second_promoter(g, sid, row, actor)
    return row


def create(g: Gaia, sid: str, actor: Actor) -> str:
    """Create the load, or open a pull request where the customer's CI/CD releases. Runs in gaia-pipe-act."""
    from gaia.services.pipelines import release

    row = check_create(g, sid, actor)
    c = connectors()[row["connector"]]
    files = items.loads(row["files_json"], {})
    same = str(row.get("reviewer") or "").lower() == actor.name.lower()
    pull_request = g.cfg.pipelines.deploy_mode() != "gaia"
    if pull_request:
        key = sid.removeprefix("src:")
        branch, base = f"gaia/connect_{key}/v{row['version']}", g.cfg.pipelines.release_branch
        with platform_write(
            g.store,
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type=ITEM,
            entity_id=sid,
            op="open_pull_request",
            target={"object": f"{g.cfg.pipelines.git_remote or 'git'}:{branch}", "kind": "pull_request"},
            intended={"branch": branch, "base": base, "code_hash": row["code_hash"]},
        ) as w:
            url = release.git_ops(g).open_pull_request(
                branch,
                base,
                {f"connect/{key}/{k}": v for k, v in files.items()},
                f"GAIA: connect {row['name']}",
                f"Loads {row['name']} into {row['lands_in']}.\n\nApproved by {row['reviewer']}. Sent by {actor.name}.\n",
            )
            w.note(pr_url=url)
        done, said = {"pr_url": url, "code_hash": row["code_hash"]}, url
    else:
        ops = release._ops(g)
        if c.kind != "mounted":
            got = ops.connection_type(row["connection_name"])
            if got is None:
                raise release.ReleaseError(
                    f"Databricks has no connection {row['connection_name']} that Gaia can use, so nothing was created. "
                    "Open the setup and do its first steps: add the connection in Databricks, sign in there and "
                    "run the grants. An admin in Databricks can do this. Then try again."
                )
            if c.type and got.upper() != c.type:
                raise release.ReleaseError(
                    f"The connection {row['connection_name']} is for {got}, not {c.name}. Nothing was created."
                )
        old = items.loads(row.get("created_json"), {}) or {}
        with platform_write(
            g.store,
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type=ITEM,
            entity_id=sid,
            op="create_ingestion",
            target={"object": f"load for {row['name']}", "kind": "pipeline"},
            before={"created": old or None},
            intended={"code_hash": row["code_hash"]},
        ) as w:
            ref: IngestRef = ops.deploy_ingestion(sid, yaml.safe_load(files["databricks.yml"])["resources"])
            ref.code_hash = row["code_hash"]
            done, said = ref.model_dump(), "The load is set up. It runs on its schedule."
            w.note(**done)
    items.logged_change(
        g.store,
        lambda: g.store.update(
            TABLE, {"created_json": items.dumps(done)}, {"system_id": sid, "is_current": True}
        ),
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type=ITEM,
        entity_id=sid,
        action="created",
        before={"created": items.loads(row.get("created_json"), None)},
        after={"created": done},
        approval=Approval(kind="promotion", exceptions=(SELF_PROMOTION,) if same else ()),
    )
    return said


def arrived(g: Gaia, row: dict[str, Any]) -> tuple[int, int]:
    """How many of the named tables are in Databricks now, and how many there should be."""
    names = [str(a).rsplit(".", 1)[-1] for a in items.loads(row["landing_json"], []) or []]
    return len(existing(g, row["lands_in"], names)) if names else 0, len(names)


LOOK_AGAIN_S = 300.0
_LOOKED: WeakKeyDictionary[Any, dict[str, tuple[float, int]]] = WeakKeyDictionary()


def arrived_lately(g: Gaia, row: dict[str, Any]) -> int:
    """``arrived`` for a page drawn on every click: asks the platform at most once in a few minutes."""
    seen = _LOOKED.setdefault(g.engine, {})
    key = f"{row['lands_in']}|{row['landing_json']}"
    at, n = seen.get(key, (float("-inf"), 0))
    if time.monotonic() - at > LOOK_AGAIN_S:
        n = arrived(g, row)[0]
        seen[key] = (time.monotonic(), n)
    return n
