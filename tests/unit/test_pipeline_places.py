"""Where a pipeline's tables go, and what Gaia says when Databricks can't make them (D-229)."""

from __future__ import annotations

from types import SimpleNamespace as N
from typing import Any

import pytest

from gaia.adapters.databricks.pipelines import DatabricksPipelineOps, _said_once
from gaia.domain.config import GaiaConfig
from gaia.domain.pipelines import DeployedRef
from gaia.services.pipelines.release import dev_failed, no_place


@pytest.mark.parametrize(
    ("dev", "home"),
    [("", "acme.gold_dev"), ("acme.GOLD", "acme.gold_dev"), ("acme.sandbox", "acme.sandbox")],
)
def test_dev_never_shares_the_schema_mapping_builds_in(dev: str, home: str) -> None:
    cfg = GaiaConfig()
    cfg.mapping.target_schema, cfg.pipelines.dev_schema = "acme.gold", dev
    assert cfg.pipeline_dev_schema() == home


def _spec(style: str = "sdp") -> Any:
    spec = N(
        style=style, catalog="acme", schema_="gold_dev", run_as=None, published=lambda: [N(name="orders")]
    )
    spec.model_copy = lambda update: N(**{**vars(spec), **update})
    return spec


@pytest.mark.parametrize(
    ("prod", "style", "says"),
    [
        ("acme.gold", "sdp", "Mapping already built orders in acme.gold"),
        ("", "sdp", "where this pipeline's dev tables are"),
        ("acme.live", "sdp", ""),
        ("acme.gold", "sql_job", ""),  # it writes into the table that is there
    ],
)
def test_production_needs_a_place_of_its_own(prod: str, style: str, says: str) -> None:
    cfg = GaiaConfig()
    cfg.pipelines.prod_schema = prod
    built = [{"target_object": "acme.gold.orders", "published_at": "2026-01-01"}]
    got = no_place(N(cfg=cfg, store=N(select=lambda t: built)), "pl:x", _spec(style))  # type: ignore[arg-type]
    assert says in got if says else not got


def test_a_failed_run_in_dev_is_not_ready_for_production() -> None:
    assert dev_failed({"validation_report_json": '{"first_run": {"state": "FAILED"}}'})
    assert not dev_failed({"validation_report_json": '{"first_run": {"state": "COMPLETED"}}'})
    assert not dev_failed({"validation_report_json": None})


def _event(message: str, why: str = "", flow: str = "") -> Any:
    return N(
        id="1",
        timestamp=None,
        event_type="flow_progress",
        origin=N(update_id="u1", flow_name=flow or None, dataset_name=None),
        level=N(value="ERROR"),
        message=message,
        error=N(exceptions=[N(message=why)]) if why else None,
        as_dict=dict,
    )


def test_a_failed_run_says_why_once_and_in_words() -> None:
    gone = (
        "[SCHEMA_NOT_FOUND] The schema `acme.landing` cannot be found. Verify the spelling and correctness of "
        "the schema and catalog.\nIf you did not qualify the name... SQLSTATE: 42704"
    )
    taken = (
        "Could not materialize `acme`.`gold`.`orders` because a MANAGED table already exists with that name."
    )
    events = [
        _event("Failed to resolve flow: 'acme.gold.visits'.", gone, "acme.gold.visits"),
        _event("Update u1 has failed. Failed to analyze flow 'acme.gold.visits'.", gone),
        _event("Update u1 has failed while trying to update table 'acme.gold.orders'.", taken),
    ]
    w = N(
        pipelines=N(
            list_pipeline_events=lambda *a, **k: events,
            get_update=lambda *a: N(update=N(state=N(value="FAILED"), creation_time=None)),
        )
    )
    ref = DeployedRef(pipeline_id="pl:x", env="dev", platform_id="p1")
    said = DatabricksPipelineOps(w, "/x").update_status(ref, "u1").error or ""
    assert said.count("cannot be found") == 1 and "SQLSTATE" not in said and "[SCHEMA" not in said
    assert said.startswith("visits: The schema `acme.landing` cannot be found.")
    assert "acme.gold.orders is already a table that this pipeline didn't make" in said


def test_said_once_keeps_the_fuller_sentence() -> None:
    assert _said_once(["b", "a: b", "c", "b"]) == ["a: b", "c"]
