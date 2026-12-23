"""D-215: a model that is wrong and sure of it. Each answer below says confidence 1.0, and none may pass as a fact:
the sample and the SQL are checked by Gaia, whatever model wrote them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gaia.domain.assets import AssetRef
from gaia.jobs.core import job_discover, job_setup
from gaia.jobs.mapping import job_codegen, job_propose
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services.discovery import profile_assets
from gaia.services.mapping import filters
from gaia.services.mapping.project import create_project, load_project
from gaia.services.masking import Sensitivity

T = "uv.wrong.orders"
ANSWERS: dict[str, list[dict[str, Any]]] = {}
KEY = "{ name: order_no, type: bigint, required: true, business_key: true, description: order }"
LINE = "{ name: line_no, type: int, required: true, business_key: true, description: line }"


def _row(column: str, refs: str | list[str], expr: str | None, kind: str = "direct") -> dict[str, Any]:
    refs = [refs] if isinstance(refs, str) else refs
    return {"target_column": column, "source_refs": [f"{T}.{r}" for r in refs], "transform_type": kind,
            "transform_expr": expr, "rationale": "r", "confidence": 1.0}  # fmt: skip


ORDER, PLACE = _row("order_no", "id", "orders.id"), _row("line_no", "lines.position", "orders.lines_position")


@pytest.fixture(scope="module")
def g(tmp_path_factory: pytest.TempPathFactory) -> Any:
    from gaia.adapters.local.engine import get_spark
    from gaia.domain import load_config
    from gaia.factory import build_local
    from gaia.llm.backends.fake import FakeBackend

    root = tmp_path_factory.mktemp("wrong")
    (root / "manifest.json").write_text(json.dumps({"catalog": "uv"}))
    get_spark().sql(
        """SELECT id, named_struct('city', concat('City ', id % 5), 'zip', concat('Z', id)) AS place,
           named_struct('mail', concat('u', id, '@x.org')) AS buyer, concat('memo ', id) AS memo,
           concat('A', id) AS `acct.ref`, CAST(NULL AS STRING) AS nothing,
           transform(sequence(1, IF(id % 40 = 1, 2, 1)),
                     n -> named_struct('sku', concat('S', id, '-', n), 'qty', n, 'who', concat('P', id))) AS lines
           FROM range(400)"""
    ).coalesce(1).write.parquet(str(root / "wrong" / "orders.parquet"))
    cfg = load_config(Path(__file__).parents[2] / "demo" / "unfamiliar" / "gaia.local.yaml")
    cfg.scope.include = ["uv.wrong.*"]
    answer = {
        **DEFAULT_RESPONDERS,
        "mappings": lambda ctx: {
            "target_entity": ctx["target_entity"],
            "mappings": ANSWERS[ctx["target_entity"]],
        },
    }
    got = build_local(cfg, root, backend=FakeBackend(responders=answer))
    for m in ("core", "mapping"):
        job_setup(got, m)
    job_discover(got)
    assert not profile_assets(got).errors
    yield got
    got.engine.spark.sql("DROP DATABASE wrong CASCADE")


def _propose(
    g: Any, name: str, columns: list[str], answers: list[dict[str, Any]], *, rows: bool = True
) -> Any:
    ANSWERS[name] = answers
    head = [f"target: {name}", "description: d", *([f"one_row_per: {T}.lines"] if rows else []), "columns:"]
    p = create_project(g, name, "\n".join([*head, *(f"  - {c}" for c in columns)]), [T], "u")
    job_propose(g, projects=[name])
    got = g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True})
    return p, {r["target_column"]: r for r in got}


def _text(name: str, kind: str = "string") -> str:
    return f"{{ name: {name}, type: {kind}, description: d }}"


def test_an_answer_that_contradicts_itself_or_the_data_is_a_question(g: Any) -> None:
    names = ["city", "sku", "both", "whole", "listed", "empty", "memo", "twice", "quoted", "cut"]
    p, got = _propose(
        g, "contradicts", [KEY, LINE, *map(_text, names)],
        [
            ORDER, PLACE,
            _row("city", "place.city", "orders.place.zip"),  # another field
            _row("sku", "id", "orders.lines_item.who"),  # another column
            _row("both", "id", "concat(orders.buyer.mail, orders.lines_item.who)", "concat"),
            _row("whole", "place", "orders.place"),
            _row("listed", "lines", "orders.lines.sku"),
            _row("empty", "nothing", "orders.nothing"),
            _row("memo", [], None, "unmapped"),
            _row("twice", "memo", "orders.memo"), _row("twice", "id", "orders.id"),
            _row("quoted", "memo", '"orders.memo"'),  # a text in quotes, the same in every row
            _row("cut", "place.city", "trim(orders.memo)", "derive"),  # another column, changed on the way
        ],
    )  # fmt: skip
    line = g.cfg.review.bulk_approve_min_confidence
    for name in names:
        assert got[name]["question_for_owner"], name
        assert got[name]["confidence"] < line and got[name]["status"] == "needs_owner", name
    assert (
        "place.city" in got["city"]["question_for_owner"] and "place.zip" in got["city"]["question_for_owner"]
    )
    assert "every row would get the same value" in got["quoted"]["question_for_owner"]
    assert not got["order_no"]["question_for_owner"] and not got["line_no"]["question_for_owner"]
    # what the SQL reads is stored, so everything that goes by the sources sees it
    assert {f"{T}.buyer.mail", f"{T}.lines.item.who"} <= set(json.loads(got["both"]["source_refs_json"]))
    sens = Sensitivity(g)
    assert sens.target(p, "both").sensitive and not sens.target(p, "line_no").sensitive


def test_a_persons_edit_counts_too(g: Any) -> None:
    p, got = _propose(
        g, "edited", [KEY, LINE, _text("label")], [ORDER, PLACE, _row("label", "id", "orders.id")]
    )
    mid = {"mapping_id": got["label"]["mapping_id"], "is_current": True}
    g.store.update("gaia_mappings", {"transform_expr": "orders.buyer.mail"}, mid)
    assert Sensitivity(g).target(p, "label").sensitive


def test_items_are_not_lost_to_a_key_that_repeats(g: Any) -> None:
    """10 of 410 items share their order's number: too few for the 5% that calls a target coarser."""
    p, _ = _propose(
        g, "collapses", [KEY, _text("sku")], [ORDER, _row("sku", "lines.item.sku", "orders.lines_item.sku")]
    )
    g.store.update("gaia_mappings", {"status": "approved"}, {"project_id": p.project_id, "is_current": True})
    stats = job_codegen(g, projects=["collapses"])
    assert "10 items of lines have the same collapses key" in json.dumps(stats.waiting)


def test_a_filter_reads_the_item(g: Any) -> None:
    p, _ = _propose(g, "filtered", [KEY, LINE], [ORDER, PLACE])
    sql, total, removed = filters.measure(g, load_project(g, p.project_id), T, "lines_item.qty > 1")
    assert (total, removed) == (410, 400) and "lines_item.qty" in sql


def test_a_dot_in_a_name_and_an_item_by_its_place(g: Any) -> None:
    p, got = _propose(
        g, "dotted", [KEY, _text("acct"), _text("first_sku")],
        [ORDER, _row("acct", "acct.ref", "orders.`acct.ref`"), _row("first_sku", "lines", "orders.lines[0].sku")],
        rows=False,
    )  # fmt: skip
    assert json.loads(got["acct"]["source_refs_json"]) == [f"{T}.`acct.ref`"]
    assert not got["acct"]["question_for_owner"] and not got["first_sku"]["question_for_owner"]
    g.store.update("gaia_mappings", {"status": "approved"}, {"project_id": p.project_id, "is_current": True})
    assert not job_codegen(g, projects=["dotted"]).waiting
    art = g.store.select("gaia_map_artifacts", {"project_id": p.project_id, "is_current": True})[0]
    assert art["validation_status"] == "passed", art["validation_report_json"]
    mark = {"asset_id": T, "column_name": "acct.ref", "is_current": True}
    g.store.update("gaia_column_meanings", {"status": "approved", "pii": "likely"}, mark)
    assert Sensitivity(g).target(p, "acct").sensitive


def test_the_target_is_not_marked_harmless_while_the_source_is_hidden(g: Any) -> None:
    from gaia.services.mapping.writer import flow_back_meanings

    p, _ = _propose(
        g, "flows", [KEY, LINE, _text("mail"), _text("who")],
        [ORDER, PLACE, _row("mail", "buyer.mail", "orders.buyer.mail"),
         _row("who", "lines.item.who", "orders.lines_item.who")],
    )  # fmt: skip
    target = AssetRef.parse("uv.wrong.flows")
    flow_back_meanings(g, p.project_id, target, "a@x")
    rows = g.store.select("gaia_column_meanings", {"asset_id": target.asset_id, "is_current": True})
    pii = {r["column_name"]: r["pii"] for r in rows}
    assert pii["mail"] == pii["who"] == "possible"  # nobody has said yet whether they are personal
    assert pii["line_no"] == "none"  # Gaia's own count
