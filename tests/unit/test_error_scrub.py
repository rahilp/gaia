"""Error text keeps no data values (D-121): stored in runs, AI calls and rule results, or shown."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any

import pytest
from pydantic import BaseModel
from slice2_fakes import gaia

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.config import LLMConfig
from gaia.domain.contracts import RuleSpec
from gaia.domain.scrub import scrub_error
from gaia.llm.backends.base import ChatResult
from gaia.llm.gateway import AIFailed, Gateway
from gaia.llm.templates import render


def test_spark_cast_error_loses_value() -> None:
    e = (
        '[CAST_INVALID_INPUT] The value \'John Smith\' of the type "STRING" cannot be cast to "INT" '
        "because it is malformed. Correct the value as per the syntax. SQLSTATE: 22018 in `FST_NM`"
    )
    out = scrub_error(e)
    assert "John Smith" not in out and '"STRING"' in out and "`FST_NM`" in out


def test_pydantic_input_value_removed() -> None:
    class M(BaseModel):
        n: int

    with pytest.raises(Exception) as ei:
        M.model_validate({"n": "M123456 Jane"})
    out = scrub_error(ei.value)
    assert "M123456" not in out and "Jane" not in out and "input_value=<value>" in out


def test_patterns_removed_identifiers_kept() -> None:
    e = 'File "/app/x.py", line 12, in f\nValueError: ann@x.com 123-45-6789 (555) 123-4567 id 98765432 in `C_EML`'
    out = scrub_error(e)
    for raw in ("ann@x.com", "123-45-6789", "555", "98765432"):
        assert raw not in out
    assert 'File "/app/x.py", line 12' in out and "`C_EML`" in out


class _EchoBackend:
    name = "echo"

    def chat(self, **_: Any) -> ChatResult:
        return ChatResult(
            text='{"columns": [{"column_name": "Jane Doe 987654321"}]}',
            input_tokens=1,
            output_tokens=1,
            model="m",
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def test_gateway_errors_scrubbed(store) -> None:
    from gaia.domain.meanings import ColumnMeaningsResponse

    gw = Gateway(_EchoBackend(), store, LLMConfig(backend="fake"))  # type: ignore[arg-type]
    with pytest.raises(AIFailed) as ei:
        gw.complete_json("column_meanings", render("column_meanings", {"table": "t"}), ColumnMeaningsResponse)
    assert "Jane Doe" not in str(ei.value) and "987654321" not in str(ei.value)
    errs = [c["error"] for c in store.select("gaia_llm_calls")]
    assert errs and all("Jane Doe" not in str(x) and "987654321" not in str(x) for x in errs)


def test_run_job_error_scrubbed(store) -> None:
    from gaia.jobs.core import job_setup, run_job

    g = gaia(store)
    job_setup(g, "core")

    def boom(run_id: str) -> None:
        raise ValueError("member 'M123456' has a bad date")

    with pytest.raises(ValueError):
        run_job(g, "core", "gaia-core-test", boom)
    (run,) = [r for r in store.select("gaia_runs") if r["job"] == "gaia-core-test"]
    assert "M123456" not in str(run["error"]) and "<value>" in str(run["error"])
    ev = [e for e in store.select("gaia_run_events") if e["status"] == "failed"]
    assert ev and all("M123456" not in str(e["detail_json"]) for e in ev)


class _BadEngine:
    def table_name(self, asset: AssetRef) -> str:
        return "t"

    def sql(self, q: str) -> list[dict[str, Any]]:
        from gaia.services.quality.executor import ROW_PASS_TAG

        if ROW_PASS_TAG in q:
            return [{"__n": 3}]
        raise RuntimeError("[CAST_INVALID_INPUT] The value 'Jane Doe' cannot be cast")


def test_executor_rule_error_scrubbed(store) -> None:
    from gaia.services.quality.executor import RuleToRun, evaluate_asset

    g = dataclasses.replace(gaia(store), engine=_BadEngine())
    schema = TableSchema(
        asset=AssetRef.parse("c.s.t"), columns=[ColumnSchema(name="FST_NM", data_type="string")]
    )
    rule = RuleToRun("r1", 1, RuleSpec(id="r1", type="unique", column="FST_NM"))
    ev = evaluate_asset(g, AssetRef.parse("c.s.t"), [rule], schema=schema, with_stats=False)
    err = ev.results[0].error if isinstance(ev.results, list) else next(iter(ev.results.values())).error
    assert err and "Jane Doe" not in err
    assert "Jane Doe" not in json.dumps({"error": err})


CAST = '[CAST_INVALID_INPUT] The value \'John Smith\' of the type "STRING" cannot be cast to "INT"'


def test_pipeline_deployment_error_scrubbed(store) -> None:
    from gaia.jobs.core import job_setup
    from gaia.services.pipelines.release import _record

    g = gaia(store)
    job_setup(g, "core")
    job_setup(g, "pipelines")
    art = {"pipeline_id": "pl:x", "artifact_id": "pl:x:code", "version": 1, "code_hash": "h"}
    _record(g, art, "dev", actor="gaia:pipe-deploy", result="failed", error=CAST)
    (row,) = store.select("gaia_pipeline_deployments")
    assert "John Smith" not in row["error"] and "CAST_INVALID_INPUT" in row["error"]
    audits = store.select("gaia_audit_log", {"entity_type": "pipeline_deployment"})
    assert audits and all("John Smith" not in str(a.get("after_json")) for a in audits)


def test_mapping_write_error_scrubbed() -> None:
    from types import SimpleNamespace

    from gaia.services.mapping import writer

    stored: list[dict[str, Any]] = []

    class _Engine:
        def table_exists(self, *a: Any) -> bool:
            return False

        def write_target(self, *a: Any, **k: Any) -> None:
            raise RuntimeError(CAST)

    audit: list[dict[str, Any]] = []
    row = {
        "artifact_id": "p1:member",
        "version": 1,
        "status": "approved",
        "validation_status": "passed",
        "validation_report_json": json.dumps(
            {
                "select_sql": "SELECT 1",
                "inputs_hash": hashlib.sha256(
                    json.dumps(["SELECT 1", "table", "c.s.member"]).encode()
                ).hexdigest(),
            }
        ),
        "target_object": "c.s.member",
        "write_mode": "table",
    }
    g = SimpleNamespace(
        engine=_Engine(),
        store=SimpleNamespace(
            update=lambda table, values, key: stored.append(values),
            insert=lambda table, rows: audit.extend(rows),
            # the code is still as the job read it, which it looks at again before it builds (D-283)
            select=lambda table, *a, **k: [row] if table == "gaia_map_artifacts" else [],
        ),
    )
    stats = SimpleNamespace(failed=0, errors=[])
    writer.publish_artifact(g, row, stats)  # type: ignore[arg-type]
    assert stored and "John Smith" not in stored[0]["publish_error"]
    assert stats.errors and "John Smith" not in stats.errors[0]
    assert "John Smith" not in json.dumps(audit, default=str)  # the failed platform-write row too


def test_a_refused_read_says_what_to_do():
    from gaia.domain.scrub import no_access

    refused = no_access(
        "[INSUFFICIENT_PERMISSIONS] User does not have USE SCHEMA on Schema 'a.b'. SQLSTATE: 42501"
    )
    assert refused and "Settings, Grants" in refused
    assert no_access(ValueError("Nothing changed.")) is None
