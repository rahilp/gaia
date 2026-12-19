"""PipelineSpec -> Lakeflow Spark Declarative Pipelines SQL, one file per dataset (spec 12.8).

Syntax checked against the Databricks docs on 2026-12-19 (D-085, D-086)."""

from __future__ import annotations

from gaia.domain.pipelines import REF, Dataset, Expectation, PipelineSpec

ON_VIOLATION = {
    "warn": "",
    "drop": " ON VIOLATION DROP ROW",
    "quarantine": " ON VIOLATION DROP ROW",
    "fail": " ON VIOLATION FAIL UPDATE",
}


def _lit(s: str) -> str:
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def sql_refs(sql: str) -> str:
    """``{{name}}`` -> ``name``; ``{{stream:name}}`` -> ``STREAM(name)``: datasets of the same pipeline."""
    return REF.sub(lambda m: f"STREAM({m.group(2)})" if m.group(1) else m.group(2), sql)


def path(d: Dataset) -> str:
    return f"transformations/{d.layer}/{d.name}.sql"


def files(spec: PipelineSpec, header: str = "") -> dict[str, str]:
    return {path(d): render(spec, d, header) for d in spec.order()}


def _expect(e: Expectation) -> tuple[str, str]:
    note = e.action + (f", rule {e.rule_id}" if e.rule_id else "")
    return f"CONSTRAINT {_q(e.name)} EXPECT ({e.expr}){ON_VIOLATION[e.action]}", note


def _elements(items: list[tuple[str, str]]) -> str:
    """``(a, -- note`` lines with commas before the trailing comments."""
    if not items:
        return ""
    lines = [
        sql + ("," if i < len(items) - 1 else "") + (f"  -- {note}" if note else "")
        for i, (sql, note) in enumerate(items)
    ]
    return "(\n  " + "\n  ".join(lines) + "\n)"


def _table_spec(d: Dataset) -> str:
    """The declared schema (all output columns, so it matches the query) and the expectations."""
    cols = [
        (f"{_q(c.name)} {c.type.upper()}" + (f" COMMENT {_lit(c.comment)}" if c.comment else ""), "")
        for c in d.columns
    ]
    return _elements(cols + [_expect(e) for e in d.expectations])


def _props(d: Dataset) -> str:
    if not d.properties:
        return ""
    body = ", ".join(f"{_lit(k)} = {_lit(v)}" for k, v in sorted(d.properties.items()))
    return f"\nTBLPROPERTIES ({body})"


def render(spec: PipelineSpec, d: Dataset, header: str = "") -> str:
    top = f"-- {header}\n" if header else ""
    top += f"-- {d.layer} · {d.kind.replace('_', ' ')}" + (f" · loads {d.target}" if d.target else "") + "\n"
    comment = f"\nCOMMENT {_lit(d.comment)}" if d.comment else ""
    ts = _table_spec(d)
    if d.kind == "temp_view":
        expect = _elements([_expect(e) for e in d.expectations])
        return f"{top}CREATE TEMPORARY VIEW {d.name}{(' ' + expect) if expect else ''}{comment}\nAS\n{sql_refs(d.sql or '')};\n"
    if d.kind == "materialized_view":
        return (
            f"{top}CREATE OR REFRESH MATERIALIZED VIEW {d.name}{(' ' + ts) if ts else ''}{comment}{_props(d)}\n"
            f"AS\n{sql_refs(d.sql or '')};\n"
        )
    head = f"{top}CREATE OR REFRESH STREAMING TABLE {d.name}{(' ' + ts) if ts else ''}{comment}{_props(d)};\n"
    if d.kind == "streaming_table":
        flows = d.flows or []
        body = "".join(
            f"\nCREATE FLOW {f.name}\nAS INSERT INTO {d.name} BY NAME\n{sql_refs(f.sql)};\n" for f in flows
        )
        if not flows and d.sql:
            head = head.rstrip(";\n") + f"\nAS\n{sql_refs(d.sql)};\n"
        return head + body
    if d.kind == "files":
        return (
            head.rstrip(";\n")
            + f"\nAS SELECT *, _metadata.file_path AS _source_file, current_timestamp() AS _ingested_at\n"
            f"FROM STREAM read_files(\n  {_lit(d.path or '')},\n  format => {_lit(d.format)},\n"
            f"  header => true,\n  inferColumnTypes => true\n);\n"
        )
    raise ValueError(f"{d.name}: {d.kind} can't be rendered yet")
