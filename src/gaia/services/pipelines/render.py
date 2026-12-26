"""PipelineSpec -> Lakeflow Spark Declarative Pipelines SQL, one file per dataset (spec 12.8). A table kept
from snapshots has its flow in a Python file beside it (D-231).

Syntax checked against the Databricks docs on 2026-12-19 (D-085, D-086)."""

from __future__ import annotations

import re

from gaia.domain.pipelines import REF, Dataset, Expectation, PipelineSpec
from gaia.services.sqlsafe import text_literal as _lit

ON_VIOLATION = {
    "warn": "",
    "drop": " ON VIOLATION DROP ROW",
    "quarantine": " ON VIOLATION DROP ROW",
    "fail": " ON VIOLATION FAIL UPDATE",
}


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def sql_refs(sql: str) -> str:
    """``{{name}}`` -> ``name``; ``{{stream:name}}`` -> ``STREAM(name)``: datasets of the same pipeline."""
    return REF.sub(lambda m: f"STREAM({m.group(2)})" if m.group(1) else m.group(2), sql)


def path(d: Dataset) -> str:
    return (
        f"tasks/{d.name}_write.sql" if d.kind == "merge_task" else f"transformations/{d.layer}/{d.name}.sql"
    )


def files(spec: PipelineSpec, header: str = "", quarantine_days: int = 30) -> dict[str, str]:
    out: dict[str, str] = {}
    for d in spec.order():
        if d.kind == "merge_task":
            out[f"tasks/{d.name}_check.sql"] = check_task(d, header)
            out[path(d)] = write_task(spec, d, header)
            continue
        out[path(d)] = render(spec, d, header)
        if d.kind == "auto_cdc_snapshot":
            out[path(d).removesuffix(".sql") + "_flow.py"] = snapshot_flow(d, header)
        q = quarantine(d, header, retention_days=quarantine_days)
        if q:
            out[f"transformations/{d.layer}/{d.quarantine_name()}.sql"] = q
    return out


def quarantine(d: Dataset, header: str = "", *, retention_days: int = 30) -> str:
    """Rows failing a quarantine expectation, kept aside with the rules they failed (spec 12.7).

    Reads what the dataset reads, before its expectations drop the rows; streams when that does. Whole rows
    can hold personal data: marked, and Delta history kept only ``retention_days`` (D-126)."""
    rules = [e for e in d.expectations if e.action == "quarantine"]
    if not rules:
        return ""
    src = d.sql or (d.flows[0].sql if d.flows else "")
    stream = "{{stream:" in src or "STREAM(" in src.upper()
    failed = ", ".join(f"IF(NOT ({e.expr}), {_lit(e.name)}, NULL)" for e in rules)
    where = " OR ".join(f"NOT ({e.expr})" for e in rules)
    kind = "STREAMING TABLE" if stream else "MATERIALIZED VIEW"
    top = f"-- {header}\n" if header else ""
    top += f"-- quarantine for {d.name} · rows are kept aside, never dropped silently\n"
    note = f"Rows of {d.target or d.name} that failed a quarantine rule, with the rules they failed. Built by GAIA."
    days = f"interval {int(retention_days)} days"
    # masked like the table itself: a mask is part of a declared schema, which lists every column
    extra = [("_gaia_failed_rules STRING", ""), ("_gaia_quarantined_at TIMESTAMP", "")]
    schema = f" {_elements([*_columns(d), *extra])}" if d.masks else ""
    props = (
        f"TBLPROPERTIES ('delta.logRetentionDuration' = {_lit(days)}, "
        f"'delta.deletedFileRetentionDuration' = {_lit(days)}, 'gaia.sensitive' = 'true', "
        f"'gaia.quarantine_of' = {_lit(d.target or d.name)})\n"
    )
    return (
        f"{top}CREATE OR REFRESH {kind} {d.quarantine_name()}{schema}\nCOMMENT {_lit(note)}\n{props}AS SELECT\n  q.*,\n"
        f"  array_join(filter(array({failed}), r -> r IS NOT NULL), ',') AS _gaia_failed_rules,\n"
        f"  current_timestamp() AS _gaia_quarantined_at\nFROM ({sql_refs(src)}) q\nWHERE {where};\n"
    )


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


def _columns(d: Dataset) -> list[tuple[str, str]]:
    def one(name: str, dtype: str, comment: str) -> str:
        fn = d.masks.get(name)
        return (
            f"{_q(name)} {dtype.upper()}"
            + (f" MASK {'.'.join(_q(p) for p in fn.split('.'))}" if fn else "")
            + (f" COMMENT {_lit(comment)}" if comment else "")
        )

    return [(one(c.name, c.type, c.comment), "") for c in d.columns]


def _table_spec(d: Dataset) -> str:
    """The declared schema (all output columns, so it matches the query) and the expectations."""
    return _elements(_columns(d) + [_expect(e) for e in d.expectations])


def _masked_schema(d: Dataset) -> str:
    """AUTO CDC targets take their schema from the source, unless a column is masked (D-230). SCD 1 only: with
    history the two version columns would have to be typed too."""
    if not d.masks:
        return ""
    if d.scd_type == 2:
        raise ValueError(f"{d.name}: a table that keeps history can't carry a mask yet")
    skip = {c.lower() for c in d.except_columns}
    kept = d.model_copy(update={"columns": [c for c in d.columns if c.name.lower() not in skip]})
    return " " + _elements(_columns(kept))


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
        view = "PRIVATE MATERIALIZED VIEW" if expect and _snapshot_source(spec, d) else "TEMPORARY VIEW"
        return f"{top}CREATE {view} {d.name}{(' ' + expect) if expect else ''}{comment}\nAS\n{sql_refs(d.sql or '')};\n"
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
            + ("  header => true,\n" if d.format == "csv" else "")
            + "  inferColumnTypes => true,\n  schemaEvolutionMode => 'rescue',\n"
            "  rescuedDataColumn => '_rescued_data'\n);\n"
        )
    if d.kind == "auto_cdc_snapshot":
        # The table only: its flow is in Python (snapshot_flow). No declared schema unless a
        # column is masked (D-230); expectations sit on the source view (D-087).
        out = f"{top}CREATE OR REFRESH STREAMING TABLE {d.name}{_masked_schema(d)}{comment}{_props(d)};\n"
        if _view_of(d) is None:
            out += f"\nCREATE TEMPORARY VIEW {d.name}_src\nAS\n{sql_refs(d.sql or '')};\n"
        return out
    if d.kind == "auto_cdc":
        out = f"{top}CREATE OR REFRESH STREAMING TABLE {d.name}{_masked_schema(d)}{comment}{_props(d)};\n"
        for f in d.flows:
            src = _stream_source(f.sql)
            if src is None:
                src = f"STREAM({f.name}_src)"
                out += f"\nCREATE TEMPORARY VIEW {f.name}_src\nAS\n{sql_refs(f.sql)};\n"
            out += f"\nCREATE FLOW {f.name}\nAS AUTO CDC INTO {d.name}\nFROM {src}\n{_cdc_tail(d)};\n"
        return out
    raise ValueError(f"{d.name}: {d.kind} can't be rendered")


def _snapshot_source(spec: PipelineSpec, d: Dataset) -> bool:
    """A snapshot flow reads straight through a temporary view: its expectations drop nothing, stop nothing and
    report nothing. A private materialized view is checked first and stays inside the pipeline (D-231)."""
    return any(x.kind == "auto_cdc_snapshot" and _view_of(x) == d.name for x in spec.datasets)


def _view_of(d: Dataset) -> str | None:
    """``SELECT * FROM {{x}}`` -> ``x``: the view a snapshot is read from."""
    m = re.fullmatch(r"\s*SELECT \* FROM \{\{([A-Za-z_][A-Za-z0-9_]*)\}\}\s*", d.sql or "")
    return m.group(1) if m else None


def snapshot_flow(d: Dataset, header: str = "") -> str:
    """The flow that compares the view with the table on every run (D-231). In SQL, ``FROM SNAPSHOT`` without a
    version is read on the first run only and fails after that; Python takes a new snapshot by itself."""
    args = [
        f"target={d.name!r}",
        f"source={_view_of(d) or d.name + '_src'!r}",
        f"keys={d.keys!r}",
        f"stored_as_scd_type={d.scd_type}",
    ]
    if d.scd_type == 2 and d.track_history_except:
        args.append(f"track_history_except_column_list={d.track_history_except!r}")
    top = f"# {header}\n" if header else ""
    body = "".join(f"    {a},\n" for a in args)
    return (
        f"{top}# {d.layer} · compares the snapshot with {d.target or d.name} and writes what changed\n"
        f"from pyspark import pipelines as dp\n\ndp.create_auto_cdc_from_snapshot_flow(\n{body})\n"
    )


def _stream_source(sql: str) -> str | None:
    """``SELECT * FROM {{stream:x}}`` -> ``STREAM(x)``; anything else needs a source view."""
    m = re.fullmatch(r"\s*SELECT \* FROM \{\{stream:([A-Za-z_][A-Za-z0-9_]*)\}\}\s*", sql)
    return f"STREAM({m.group(1)})" if m else None


def _cols(cols: list[str]) -> str:
    return ", ".join(_q(c) for c in cols)


def _cdc_tail(d: Dataset) -> str:
    out = [f"KEYS ({_cols(d.keys)})"]
    if d.delete_when:
        out.append(f"APPLY AS DELETE WHEN {d.delete_when}")
    out.append(f"SEQUENCE BY {_q(d.sequence_by or '')}")
    if d.except_columns:
        out.append(f"COLUMNS * EXCEPT ({_cols(d.except_columns)})")
    out.append(f"STORED AS SCD TYPE {d.scd_type}")
    if d.scd_type == 2 and d.track_history_except:
        out.append(f"TRACK HISTORY ON * EXCEPT ({_cols(d.track_history_except)})")
    return "\n".join(out)


# -- sql_job style -------------------------------------------------------------------------------------------
def check_task(d: Dataset, header: str = "") -> str:
    """Runs before the write; ``raise_error`` fails the task (and the job) when a blocking rule fails."""
    top = (
        f"-- {header}\n" if header else ""
    ) + f"-- check before writing {d.target} · stops the job on failure\n"
    rules = [e for e in d.expectations if e.action != "warn"]
    if not rules:
        return top + "SELECT 'no blocking rules' AS gaia_check;\n"
    counts = ",\n    ".join(f"count_if(NOT ({e.expr})) AS {_q(e.name)}" for e in rules)
    failed = " + ".join(f"c.{_q(e.name)}" for e in rules)
    names = ", ".join(f"IF(c.{_q(e.name)} > 0, {_lit(e.name)}, NULL)" for e in rules)
    msg = _lit(f"GAIA check failed before writing {d.target}: ")
    return (
        f"{top}SELECT CASE WHEN {failed} > 0\n"
        f"  THEN raise_error(concat({msg}, concat_ws(', ', {names})))\n  ELSE 'passed' END AS gaia_check\n"
        f"FROM (\n  SELECT\n    {counts}\n  FROM (\n{d.sql}\n  ) s\n) c;\n"
    )


def write_task(spec: PipelineSpec, d: Dataset, header: str = "") -> str:
    """Each run reads the sources whole, so append adds only the keys the table doesn't have yet: a plain INSERT
    would add every row again on every run (D-279)."""
    top = (
        f"-- {header}\n" if header else ""
    ) + f"-- write {d.target} ({d.properties.get('gaia.write_mode', 'merge')})\n"
    cols = [c.name for c in spec.outputs.get(d.name, [])]
    names = ", ".join(_q(c) for c in cols)
    if not d.keys:
        raise ValueError(f"{d.target} has no business key, so a job can't tell which rows are there already")
    on = " AND ".join(f"t.{_q(k)} <=> s.{_q(k)}" for k in d.keys)
    adds = d.properties.get("gaia.write_mode") == "append"
    upd = "" if adds else ", ".join(f"t.{_q(c)} = s.{_q(c)}" for c in cols if c not in d.keys)
    return (
        f"{top}MERGE INTO {d.target} AS t USING (\n{d.sql}\n) AS s ON {on}\n"
        + (f"WHEN MATCHED THEN UPDATE SET {upd}\n" if upd else "")
        + f"WHEN NOT MATCHED THEN INSERT ({names}) VALUES ({', '.join('s.' + _q(c) for c in cols)});\n"
    )
