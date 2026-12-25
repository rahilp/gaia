"""What the pipeline event log says, in the shape Databricks really sends it (D-231, recorded on the test
workspace): full names, and the update's state one level down."""

from __future__ import annotations

from types import SimpleNamespace as N
from typing import Any

from gaia.adapters.databricks.pipelines import DatabricksPipelineOps
from gaia.domain.pipelines import DeployedRef
from gaia.services.pipelines.harvest import _from_events, _is_run, _validate_only

REF = DeployedRef(pipeline_id="pl:x", env="dev", platform_id="p1")


def _raw(kind: str, details: dict[str, Any], *, flow: str = "", at: str = "10:00") -> dict[str, Any]:
    return {
        "id": f"{kind}{at}",
        "timestamp": f"2026-12-25T{at}:00.000Z",
        "event_type": kind,
        "level": "INFO",
        "message": "",
        "origin": {"update_id": "u1", **({"flow_name": flow} if flow else {})},
        "details": {kind: details},
    }


RUN = [
    _raw("create_update", {"cause": "API_CALL", "validate_only": False}),
    _raw(
        "flow_progress",
        {
            "status": "COMPLETED",
            "metrics": {"num_output_rows": 3},
            "data_quality": {
                "dropped_records": 1,
                "expectations": [
                    {"name": "id_ok", "dataset": "acme.gold.orders", "passed_records": 3, "failed_records": 1}
                ],
            },
        },
        flow="acme.gold.orders",
        at="10:01",
    ),
    _raw("update_progress", {"state": "COMPLETED"}, at="10:02"),
]


def _ops(*pages: list[dict[str, Any]]) -> tuple[DatabricksPipelineOps, list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []

    def do(method: str, path: str, query: dict[str, Any]) -> dict[str, Any]:
        asked.append(query)
        n = len(asked)
        return {"events": pages[n - 1], **({"next_page_token": f"t{n}"} if n < len(pages) else {})}

    return DatabricksPipelineOps(N(api_client=N(do=do)), "/x"), asked


def test_counts_and_expectations_come_through() -> None:
    ops, asked = _ops(RUN[:1], RUN[1:])
    evs = ops.events(REF)
    assert asked[1] == {"max_results": 250, "page_token": "t1"}  # a token goes alone
    flow = next(e for e in evs if e.event_type == "flow_progress")
    assert flow.dataset == "orders"
    assert flow.details["flow_progress"]["metrics"]["num_output_rows"] == 3
    assert flow.details["flow_progress"]["data_quality"]["expectations"][0]["dataset"] == "orders"
    assert _is_run(evs) and not _validate_only(evs)


def test_an_update_databricks_forgot_is_read_from_its_events() -> None:
    evs = _ops(RUN)[0].events(REF)
    st = _from_events("u1", evs)
    assert st and st.state == "COMPLETED" and st.ended_at == evs[-1].timestamp
    assert _from_events("u1", evs[:2]) is None  # the log doesn't say how it ended


def test_a_failed_validation_is_not_a_run() -> None:
    evs = _ops(
        [
            _raw("create_update", {"validate_only": True}),
            _raw("update_progress", {"state": "FAILED"}, at="10:01"),
        ]
    )[0].events(REF)
    assert _validate_only(evs)


def test_a_runs_start_in_milliseconds_and_its_end_as_text_can_be_subtracted() -> None:
    """The jobs API counts milliseconds, the event log writes UTC as text: a run's length needs both (D-232)."""
    ops, _ = _ops(RUN)
    began = 1_798_192_740_000  # 2026-12-25T09:59:00Z
    got = N(update=N(state=N(value="COMPLETED"), creation_time=began, full_refresh_selection=None))
    ops.w.pipelines = N(get_update=lambda pid, uid: got)
    st = ops.update_status(REF, "u1")
    assert st.started_at and (ops.events(REF)[-1].timestamp - st.started_at).total_seconds() == 180
