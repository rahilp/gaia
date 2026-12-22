"""D-188: the Databricks side of the Genie space, against the shapes the test workspace returned."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.adapters.databricks.genie import DatabricksGenieOps

SPACE = {"version": 2, "data_sources": {"tables": [{"identifier": "c.s.t"}]}}


class Api:
    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers, self.calls = answers, []

    def do(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        got = self.answers.get((method, path), {})
        if isinstance(got, Exception):
            raise got
        return got


def _ops(answers: dict[tuple[str, str], Any], warehouse: str = "wh1") -> tuple[DatabricksGenieOps, Api]:
    api = Api(answers)
    w = SimpleNamespace(api_client=api, config=SimpleNamespace(host="https://example.cloud.databricks.com/"))
    return DatabricksGenieOps(w, warehouse), api


def test_create_sends_the_space_as_a_string_on_the_configured_warehouse() -> None:
    ops, api = _ops({("POST", "/api/2.0/genie/spaces"): {"space_id": "abc"}})
    assert ops.create(title="T", description="D", space=SPACE, parent_path="/Shared/gaia") == "abc"
    (_, _, body) = api.calls[0]
    assert body["warehouse_id"] == "wh1" and body["parent_path"] == "/Shared/gaia"
    assert json.loads(body["serialized_space"]) == SPACE
    assert ops.url("abc") == "https://example.cloud.databricks.com/genie/rooms/abc"
    with pytest.raises(RuntimeError, match="warehouse_id"):
        _ops({}, warehouse="")[0].create(title="T", description="D", space=SPACE)


def test_update_says_when_the_space_is_gone_and_raises_anything_else() -> None:
    path = ("PATCH", "/api/2.0/genie/spaces/abc")
    assert _ops({path: {}})[0].update("abc", title="T", description="D", space=SPACE) is True
    for gone in ("Space abc has been trashed. Remove from trash to access.", "Space with id abc not found"):
        assert (
            _ops({path: RuntimeError(gone)})[0].update("abc", title="T", description="D", space=SPACE)
            is False
        )
    for refused in ("Unknown field x", "Table c.s.t does not exist", "Catalog not found"):
        with pytest.raises(RuntimeError, match=refused):
            _ops({path: RuntimeError(refused)})[0].update("abc", title="T", description="D", space=SPACE)


def test_share_adds_can_run_for_groups() -> None:
    ops, api = _ops({})
    ops.share("abc", ["analysts"])
    assert api.calls == [
        (
            "PATCH",
            "/api/2.0/permissions/genie/abc",
            {"access_control_list": [{"group_name": "analysts", "permission_level": "CAN_RUN"}]},
        )
    ]
    ops.share("abc", [])
    assert len(api.calls) == 1
    ops.share("abc", ["finance"], ["ada@example.com"])  # a person is named by their sign-in address
    assert api.calls[-1][2] == {
        "access_control_list": [
            {"group_name": "finance", "permission_level": "CAN_RUN"},
            {"user_name": "ada@example.com", "permission_level": "CAN_RUN"},
        ]
    }


def test_a_check_keeps_the_verdict_and_the_sql_and_never_the_rows() -> None:
    base = "/api/2.0/genie/spaces/abc/eval-runs"
    running, _ = _ops({("GET", f"{base}/r1"): {"eval_run_status": "RUNNING", "num_questions": 2}})
    got = running.check("abc", "r1")
    assert got["done"] is False and got["questions"] == 2 and got["results"] == []
    ops, _ = _ops(
        {
            ("POST", base): {"eval_run_id": "r1"},
            ("GET", f"{base}/r1"): {
                "eval_run_status": "DONE",
                "num_questions": 1,
                "num_correct": 1,
                "num_needs_review": 0,
            },
            ("GET", f"{base}/r1/results"): {
                "eval_results": [{"result_id": "x1", "question": "What is our revenue?", "status": "DONE"}]
            },
            ("GET", f"{base}/r1/results/x1"): {
                "assessment": "GOOD",
                "actual_response": [
                    {
                        "response": "SELECT SUM(AMT) FROM t",
                        "response_type": "SQL",
                        "sql_execution_result": {"result": {"data_array": [["SENTINEL_ROW_VALUE"]]}},
                    }
                ],
            },
        }
    )
    assert ops.start_check("abc") == "r1"
    done = ops.check("abc", "r1")
    assert done["done"] and (done["correct"], done["questions"]) == (1, 1)
    assert done["results"] == [
        {"question": "What is our revenue?", "verdict": "GOOD", "sql": "SELECT SUM(AMT) FROM t"}
    ]
    assert "SENTINEL" not in json.dumps(done)


def test_a_job_gets_its_warehouse_from_the_bundle_when_the_config_names_none(tmp_path: Any) -> None:
    """A hand-written gaia.yaml can leave databricks.warehouse_id out; the publish job still needs one to
    write a Genie space, so the bundle passes its own."""
    import argparse
    from pathlib import Path

    import yaml

    import conftest
    from gaia.factory import build_from_args

    raw = yaml.safe_load(Path(conftest.DEMO_CONFIG).read_text())
    raw.setdefault("databricks", {})["warehouse_id"] = ""
    blank = tmp_path / "blank.yaml"
    blank.write_text(yaml.safe_dump(raw))
    args = argparse.Namespace(config=str(blank), data_dir=str(tmp_path), state=":memory:", warehouse_id="wh1")
    assert build_from_args(args).cfg.databricks.warehouse_id == "wh1"

    raw["databricks"]["warehouse_id"] = "named"
    named = tmp_path / "named.yaml"
    named.write_text(yaml.safe_dump(raw))
    args = argparse.Namespace(config=str(named), data_dir=str(tmp_path), state=":memory:", warehouse_id="wh1")
    assert build_from_args(args).cfg.databricks.warehouse_id == "named"
