"""What a rebuild of a pipeline's table can't bring back: the rows its source no longer gives, found before anyone
asks for the rebuild.

A full refresh empties a streaming table and reads its source again from the start (Databricks: "Full Refresh on a
table means that the states of the table will be reset before the refresh"), so what the source let go of is gone. The
rows its checks keep aside are in a table that is filled the same way, and go the same way."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from urllib.parse import unquote

import sqlglot
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import AUDIT_COLUMNS
from gaia.domain.pipelines import REF, Dataset, Expectation, PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.services.container import Gaia
from gaia.services.leftout import TAKES_OUT, Part
from gaia.services.pipelines.hidden import CantCompare, Hidden
from gaia.services.profiling import _q

KEPT = ("streaming_table", "auto_cdc", "files")  # these hold rows that no later load reads again
NOT_WITHOUT_A_COPY = "Gaia recommends that you don't rebuild it before you have a copy of it."
FILES = 5000  # more files than this aren't compared one by one


@dataclass
class Loss:
    """What a rebuild of one table loses: ``parts`` give those rows. ``why_not``: Gaia can't compare it, and why."""

    dataset: str
    parts: list[Part] = field(default_factory=list)
    compared: str = ""  # by what, in words
    why_not: str = ""
    again: bool = False  # every load makes the whole table again, so a rebuild is nothing special


def losses(g: Gaia, spec: PipelineSpec, names: Collection[str], env: str) -> list[Loss]:
    """For each of these tables of ``spec``, which is the version that runs there, already in its schema."""
    out = []
    for name in names:
        try:
            out.append(_loss(g, spec, spec.dataset(name), frozenset(names), env))
        except Exception as e:  # said on the page: nobody may take it for "nothing is lost"
            out.append(Loss(name, why_not=scrub_error(e, 200)))
    return out


def _loss(g: Gaia, spec: PipelineSpec, d: Dataset, chosen: frozenset[str], env: str) -> Loss:
    if d.scd_type == 2 and d.kind.startswith("auto_cdc"):
        return Loss(d.name, [_versions(g, spec, d, env)], "its earlier versions")
    if d.kind == "merge_task":
        raise ValueError("a SQL job adds rows to it and can't rebuild it")
    if d.kind not in KEPT:
        return Loss(d.name, again=True)
    table = AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=d.name)
    if d.kind == "files":
        return _files(g, d, table) if g.engine.table_exists(table) else Loss(d.name)
    keys, parts, masks = _keys(g, spec, d), [], Hidden(g, spec.catalog)
    if g.engine.table_exists(table):
        cols = _columns(g, spec, d, table)
        masks.coded(table, d)
        _comparable(g, masks, table, source(g, spec, d, chosen), keys, cols)
        parts.append(
            Part(
                f"Rows of {d.name} that a rebuild can't bring back. Its source no longer has them, or they fail a "
                "check now",
                _gone(g, table, source(g, spec, d, chosen), keys, cols),
                asset=d.target or table.asset_id,
                personal=personal(g, spec, d, env),
            )
        )
        if keys and d.kind == "streaming_table":
            parts.append(
                Part(
                    f"Rows of {d.name} whose {_and(keys)} is there more often than a rebuild would make it. Only "
                    "what the source holds now comes back",
                    _too_many(g, table, source(g, spec, d, chosen), keys, cols),
                    asset=d.target or table.asset_id,
                    personal=personal(g, spec, d, env),
                )
            )
    for x in spec.checked_for(d.name):
        aside = AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=x.quarantine_name())
        if not _streams(x) or not g.engine.table_exists(aside):
            continue  # one that doesn't stream is made anew by every load
        cols = _columns(g, spec, d, aside)
        masks.coded(aside, d)
        masks.coded(aside, x)
        _comparable(g, masks, aside, source(g, spec, x, chosen, checked=False), keys, cols)
        parts.append(
            Part(
                f"Rows of {d.name} that its checks keep aside in {aside.table}, and that its source no longer has",
                _gone(g, aside, source(g, spec, x, chosen, checked=False), keys, cols),
                personal=personal(g, spec, d, env) | personal(g, spec, x, env),
            )
        )
    return Loss(d.name, parts, _and(keys) if keys else "whole rows")


def _comparable(g: Gaia, masks: Hidden, table: AssetRef, src: str, keys: list[str], cols: list[str]) -> None:
    """Raises when a mask or a row filter hides from Gaia what the comparison goes by. Rows without a key are
    compared by all their columns, so where there are some, none of those may be hidden."""
    sql = _gone(g, table, src, keys, cols)
    masks.stops(sql, keys or cols)
    if not keys:
        return
    try:
        masks.stops(sql, cols)
    except CantCompare:
        blank = " OR ".join(f"{_q(k)} IS NULL" for k in keys)
        if g.engine.sql(f"SELECT 1 AS n FROM {g.engine.table_name(table)} WHERE {blank} LIMIT 1"):
            raise


def _and(names: list[str]) -> str:
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def _versions(g: Gaia, spec: PipelineSpec, d: Dataset, env: str) -> Part:
    here = AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=d.name)
    return Part(
        f"Earlier versions of rows in {d.name}, and rows that ended because their source no longer has them",
        f"SELECT * FROM {g.engine.table_name(here)} WHERE __END_AT IS NOT NULL",
        asset=d.target or here.asset_id,
        personal=personal(g, spec, d, env),
    )


def personal(g: Gaia, spec: PipelineSpec, d: Dataset, env: str) -> frozenset[str]:
    """The columns of this table that any approved mapping version ever filled from a personal one."""
    from gaia.services.pipelines.governance import quarantine_tables

    asked = d.model_copy(update={"expectations": [Expectation(name="x", expr="TRUE", action="quarantine")]})
    one = spec.model_copy(update={"datasets": [asked]})
    return frozenset(c.lower() for t in quarantine_tables(g, one, env, ever=True) for c in t.columns)


def _streams(d: Dataset) -> bool:
    src = d.sql or (d.flows[0].sql if d.flows else "")
    return "{{stream:" in src or "STREAM(" in src.upper()


def _keys(g: Gaia, spec: PipelineSpec, d: Dataset) -> list[str]:
    """What tells its rows apart: its own key, the one that its key check groups by, or without that check (a person
    can turn it off) the mapping's."""
    if d.keys:
        return list(d.keys)
    check = next((x for x in spec.datasets if x.name == f"{d.name}_key_check" and x.sql), None)
    if check is None:
        from gaia.services.mapping.project import load_project

        try:
            model = load_project(g, d.properties["gaia.mapping_project"]).model
        except KeyError:  # not from a mapping, or the project is gone
            return []
        made = {c.name for c in d.columns or spec.outputs.get(d.name, [])}
        keys = [c.name for c in model.columns if c.business_key]
        return keys if made >= set(keys) else []
    group = sqlglot.parse_one(REF.sub(r"\2", str(check.sql)), read="databricks").args.get("group")
    return [c.name for c in group.expressions if isinstance(c, exp.Column)] if group else []


def _columns(g: Gaia, spec: PipelineSpec, d: Dataset, table: AssetRef) -> list[str]:
    """The columns the code fills and the table has, without the ones that say when a row was loaded."""
    made = [c.name for c in d.columns or spec.outputs.get(d.name, [])]
    there = [c.name for c in g.collector.describe(table).columns]
    skip = {*AUDIT_COLUMNS, *(c.lower() for c in d.except_columns)}
    known = {c.lower() for c in made or there}
    cols = [c for c in there if c.lower() in known and c.lower() not in skip and not c.startswith("_gaia_")]
    if not cols:
        raise ValueError(f"Gaia doesn't know which columns of {table.table} its code fills")
    return cols


def source(g: Gaia, spec: PipelineSpec, d: Dataset, chosen: Collection[str], *, checked: bool = True) -> str:
    """The rows this dataset would get if it read everything its sources hold now, as one plain query. A table of the
    pipeline is read as it is, or worked out from its own sources when it is ``chosen`` to be rebuilt too."""

    def rows(name: str) -> str:
        x = spec.dataset(name)
        if x.kind == "temp_view" or (name in chosen and x.kind != "files" and x.scd_type != 2):
            return source(g, spec, x, chosen)
        table = AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=name)
        here = f"SELECT * FROM {g.engine.table_name(table)}"
        if name not in chosen:
            return here
        # rebuilt too: it keeps only what its own source still gives
        return f"{here} WHERE " + (
            f"NOT ({_lost_files(g, x, table)})" if x.kind == "files" else "__END_AT IS NULL"
        )

    def plain(sql: str) -> str:
        sql = re.sub(r"(?i)\bSTREAM\s*\(([^()]+)\)", r"\1", sql)
        sql = re.sub(r"(?i)\bFROM\s+STREAM\s+(?=[`\w])", "FROM ", sql)
        sql = (
            names(sql) if (names := getattr(g.pipeline_ops, "local_names", None)) else sql
        )  # no catalogs locally
        return REF.sub(lambda m: f"(\n{rows(m.group(2))}\n)", sql)

    flows = [f.sql for f in d.flows] or [d.sql or ""]
    if len(flows) > 1:
        if not (cols := ", ".join(_q(c.name) for c in d.columns or spec.outputs.get(d.name, []))):
            raise ValueError(
                f"{d.name} is filled from {len(flows)} sources, and their columns aren't declared"
            )
        flows = [f"SELECT {cols} FROM (\n{f}\n)" for f in flows]
    out = "\nUNION ALL\n".join(plain(f) for f in flows)
    tests = [e.expr for e in d.expectations if e.action in TAKES_OUT] if checked else []
    if tests:  # an empty result passes, as it does in the pipeline
        out = f"SELECT * FROM (\n{out}\n) WHERE " + " AND ".join(f"COALESCE(({t}), TRUE)" for t in tests)
    if d.kind == "auto_cdc" and d.delete_when:
        by = ", ".join(_q(k) for k in d.keys)
        out = (
            f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {by} ORDER BY {_q(d.sequence_by or '')} DESC) "
            f"AS _gaia_n FROM (\n{out}\n)) WHERE _gaia_n = 1 AND NOT COALESCE(({d.delete_when}), FALSE)"
        )
    return out


def _gone(g: Gaia, table: AssetRef, src: str, keys: list[str], cols: list[str]) -> str:
    """The rows of ``table`` that ``src`` doesn't have: by key, and by the whole row where there is no key."""
    c, here = ", ".join(_q(x) for x in cols), g.engine.table_name(table)
    if not keys:
        return f"SELECT {c} FROM {here}\nEXCEPT ALL\nSELECT {c} FROM (\n{src}\n)"
    blank = " OR ".join(f"{_q(k)} IS NULL" for k in keys)
    k = ", ".join(_q(x) for x in keys)
    on = " AND ".join(f"t.{_q(x)} = s.{_q(x)}" for x in keys)
    return (
        f"(SELECT {c} FROM {here} WHERE {blank}\nEXCEPT ALL\nSELECT {c} FROM (\n{src}\n) WHERE {blank})\nUNION ALL\n"
        f"SELECT {', '.join('t.' + _q(x) for x in cols)} FROM (SELECT * FROM {here} WHERE NOT ({blank})) AS t\n"
        f"LEFT ANTI JOIN (SELECT {k} FROM (\n{src}\n)) AS s ON {on}"
    )


def _too_many(g: Gaia, table: AssetRef, src: str, keys: list[str], cols: list[str]) -> str:
    """The rows of the keys that ``table`` has more rows of than ``src`` does."""
    k = ", ".join(_q(x) for x in keys)
    on = " AND ".join(f"t.{_q(x)} = s.{_q(x)}" for x in keys)
    return (
        f"SELECT {', '.join('t.' + _q(x) for x in cols)} FROM (SELECT *, COUNT(*) OVER (PARTITION BY {k}) AS _gaia_n "
        f"FROM {g.engine.table_name(table)}) AS t\nJOIN (SELECT {k}, COUNT(*) AS _gaia_m FROM (\n{src}\n) GROUP BY {k}) "
        f"AS s ON t._gaia_n > s._gaia_m AND {on}"
    )


def _lost_files(g: Gaia, d: Dataset, table: AssetRef) -> str:
    """The condition for the rows of a table filled from files whose file is no longer in the folder."""
    here = g.engine.table_name(table)
    read = g.engine.sql(f"SELECT DISTINCT _source_file FROM {here} LIMIT {FILES + 1}")
    if len(read) > FILES:
        raise ValueError(f"it was filled from more than {FILES:,} files")
    ops = g.pipeline_ops
    assert ops is not None
    folder = "/" + "/".join((d.path or "").strip("/").split("/")[-2:]) + "/"
    there = set(ops.files(d.path or ""))

    def stays(path: str) -> bool:
        return unquote(path).partition(folder)[2] in there

    gone = [str(r["_source_file"]) for r in read if r["_source_file"] and not stays(str(r["_source_file"]))]
    names = ", ".join("'" + x.replace("\\", "\\\\").replace("'", "\\'") + "'" for x in gone)
    return " OR ".join(["_source_file IS NULL", *([f"_source_file IN ({names})"] if gone else [])])


def _files(g: Gaia, d: Dataset, table: AssetRef) -> Loss:
    here, test = g.engine.table_name(table), _lost_files(g, d, table)
    why = f"Rows of {d.name} from files that are no longer in {d.path}"
    part = Part(why, f"SELECT * FROM {here} WHERE {test}", asset=d.target or table.asset_id)
    return Loss(d.name, [part], "the file each row came from")
