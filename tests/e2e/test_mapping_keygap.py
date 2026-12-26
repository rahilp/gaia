"""A key that doesn't identify one row: Gaia counts it, names the missing column and offers it. A column that leaves the
target takes its waiting mapping with it. A count of a joined table is drafted."""

from __future__ import annotations

import dataclasses
import json

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.mapping import TargetDraftResponse, load_target_model
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
from gaia.services.mapping import keygap
from gaia.services.mapping.codegen import build_plan, validate
from gaia.services.mapping.filters import ASKS_NO_DELETED
from gaia.services.mapping.grain import aggregation_id, build_aggregation
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.mapping.target import import_target
from gaia.services.mapping.target_draft import draft_target_call
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
HDR, ADDR, LINE = "gaia_demo.erp2.cust_hdr", "gaia_demo.erp2.cust_addr", "gaia_demo.erp2.ord_line"
CUSTOMER = """target: customer_addresses
description: One row for each customer.
purpose: Customers with their billing address. No test or deleted customers.
columns:
  - {name: customer_number, type: string, required: true, business_key: true}
  - {name: customer_name, type: string}
  - {name: legacy_customer_number, type: string}
  - {name: email, type: string}
  - {name: number_of_addresses, type: int, description: How many addresses the customer has}
"""


@pytest.fixture(scope="module")
def kg(tmp_path_factory, demo_data):
    import shutil

    import conftest

    data = tmp_path_factory.mktemp("keygap_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")

    def answer(ctx):  # a model that sees no column for a number of things says so
        got = DEFAULT_RESPONDERS["mappings"](ctx)
        for x in got["mappings"]:
            if x["target_column"] == "number_of_addresses":
                x |= {
                    "source_refs": [],
                    "transform_type": "unmapped",
                    "transform_expr": None,
                    "confidence": 0.3,
                }
        return got

    def filters(ctx):
        """The flag and the text of a name find the same rows."""
        got = DEFAULT_RESPONDERS["row_filters"](ctx)["filters"]
        name = [
            {
                "asset_id": o["asset_id"],
                "filter_sql": f"NOT COALESCE({o['test_rows']}, FALSE)",
                "description": "Leave out test names",
                "kind": "test_records",
                "rationale": "They say test.",
                "confidence": 0.7,
            }
            for o in ctx["observations"]
            if o["kind"] == "test_values"
        ]
        return {"filters": [*got, *name]}

    g = build_local(cfg, data)
    g = dataclasses.replace(
        g,
        llm_backend=FakeBackend(
            responders={**DEFAULT_RESPONDERS, "mappings": answer, "row_filters": filters}
        ),
    )
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    return g


def _current(g, table: str, pid: str) -> list[dict]:
    return g.store.select(table, {"project_id": pid, "is_current": True})


def test_the_missing_part_of_a_key_is_found_by_counting(kg):
    gap = keygap.find(kg, HDR, ["CUST_NO"])
    assert gap and gap.missing == ["COMPANY_CODE"] and (gap.rows, gap.distinct) == (800, 500)
    assert "share 500 values" in gap.words()
    assert keygap.find(kg, HDR, ["COMPANY_CODE", "CUST_NO"]) is None
    # lines of an order and the kinds of address of a customer do make one thing together
    assert keygap.find(kg, LINE, ["COMPANY_CODE", "ORDER_NO"]) is None
    assert keygap.find(kg, ADDR, ["COMPANY_CODE", "CUST_NO"]) is None


def _draft(*, extra: list[dict] | None = None) -> TargetDraftResponse:
    return TargetDraftResponse.model_validate(
        {
            "target": "customers",
            "description": "Active ERP2 customers with their billing address and total number of addresses.",
            "grain": "one row per customer",
            "columns": [
                {
                    "name": "customer_id",
                    "business_key": True,
                    "type": "string",
                    "description": "The number",
                    "from_columns": ["erp2.cust_hdr.CUST_NO", "erp2.cust_addr.CUST_NO"],
                },
                {
                    "name": "name",
                    "type": "string",
                    "required": True,
                    "description": "Their name",
                    "from_columns": ["cust_hdr.CUST_NAME"],
                },
                {
                    "name": "legacy_number",
                    "type": "string",
                    "required": True,
                    "description": "The number before",
                    "from_columns": ["cust_hdr.LEGACY_CUST_NO"],
                },
                {
                    "name": "billing_city",
                    "type": "string",
                    "required": True,
                    "description": "Its city",
                    "from_columns": ["cust_addr.CITY"],
                },
                *(extra or []),
            ],
        }
    )


def _asked(kg, monkeypatch, answer: TargetDraftResponse):
    class Gw:
        def complete_json(self, *a, **k):
            return answer

    monkeypatch.setattr(kg, "gateway", lambda **_: Gw())
    return draft_target_call(kg, [HDR, ADDR], "customers with their billing address")


def test_a_drafted_key_is_counted_and_completed(kg, monkeypatch):
    model, _, notes = _asked(kg, monkeypatch, _draft())
    assert [c.name for c in model.business_keys] == ["customer_id", "company_code"]
    assert model.description == "One row for each customer and company code."
    assert "800 rows of cust_hdr share 500 values" in notes[0] and "company_code" in notes[0]
    # blank in the source, and from a table that may have no row for a customer
    assert not model.column("legacy_number").required and not model.column("billing_city").required
    assert "legacy_number, billing_city are not marked as required" in notes[1]


def test_a_drafted_column_that_is_the_missing_part_joins_the_key(kg, monkeypatch):
    own = {
        "name": "company",
        "type": "string",
        "description": "The company",
        "from_columns": ["cust_hdr.COMPANY_CODE"],
    }
    model, _, _ = _asked(kg, monkeypatch, _draft(extra=[own]))
    assert [c.name for c in model.business_keys] == ["customer_id", "company"]


def test_a_wrong_key_gets_the_missing_column_and_not_a_grouping(kg):
    p = create_project(kg, "gap", CUSTOMER, [HDR, ADDR], "eng")
    # the number of addresses is asked about apart from this
    stats = propose(kg, ["gap"])
    assert not stats.errors, stats.errors
    assert _current(kg, "gaia_map_aggregations", p.project_id) == []
    branch = _current(kg, "gaia_map_branches", p.project_id)[0]
    assert json.loads(branch["grain_keys_json"]) == ["CUST_NO", "COMPANY_CODE"]
    assert "recommends adding COMPANY_CODE" in branch["rationale"]
    m = AppModel(kg, ADMIN)
    gap = m.key_gap(p.project_id)
    assert gap and gap.missing == ["COMPANY_CODE"]
    m.fix_target(p.project_id, key=True)
    now = load_project(kg, "gap")
    assert [c.name for c in now.model.business_keys] == ["customer_number", "company_code"]
    assert m.key_gap(p.project_id) is None  # counted again by the next proposal
    assert not propose(kg, ["gap"]).errors
    assert m.key_gap(p.project_id) is None
    assert _current(kg, "gaia_map_aggregations", p.project_id) == []
    # one question, one action: the card about the rows was answered with it, and doesn't come back
    assert _current(kg, "gaia_map_branches", p.project_id)[0]["status"] == "approved"


def test_approving_the_card_adds_the_missing_column(kg):
    p = create_project(kg, "gap card", CUSTOMER, [HDR, ADDR], "eng")
    propose(kg, ["gap card"])
    m = AppModel(kg, ADMIN)
    card = m.key_card(p.project_id)
    assert card
    m.approve("map_branch", card)
    assert [c.name for c in load_project(kg, "gap card").model.business_keys] == [
        "customer_number",
        "company_code",
    ]
    assert not m.key_card(p.project_id) and m.key_gap(p.project_id) is None
    propose(kg, ["gap card"])
    assert _current(kg, "gaia_map_branches", p.project_id)[0]["status"] == "approved"


def test_a_column_that_leaves_the_target_takes_its_waiting_mapping_along(kg):
    text = CUSTOMER.replace("  - {name: email, type: string}\n", "  - {name: shoe_size, type: string}\n")
    p = create_project(kg, "leaves", text, [HDR, ADDR], "eng")
    propose(kg, ["leaves"])
    m = AppModel(kg, ADMIN)
    before = m._mapping_counts(p.project_id)[0]
    assert "shoe_size" in {x["target_column"] for x in m.mapping_workbench(p.project_id)["mappings"]}
    create_project(
        kg, "leaves", text.replace("  - {name: shoe_size, type: string}\n", ""), [HDR, ADDR], "eng"
    )
    row = items.get_current(kg.store, "mapping", f"{p.project_id}:shoe_size")
    assert row["status"] == "superseded" and "no longer a column" in row["review_note"]
    after = m._mapping_counts(p.project_id)[0]
    assert after["total"] == before["total"] - 1 == len(m.mapping_workbench(p.project_id)["targets"])
    assert "shoe_size" not in {x["target_column"] for x in m.mapping_workbench(p.project_id)["mappings"]}
    create_project(kg, "leaves", text, [HDR, ADDR], "eng")  # and it is drafted again when it comes back
    propose(kg, ["leaves"])
    assert items.get_current(kg.store, "mapping", f"{p.project_id}:shoe_size")["status"] in items.WAITING


def test_a_column_with_a_value_and_a_blank_isnt_grouped_by(kg):
    p = load_project(kg, "leaves")
    made = build_aggregation(kg, p, HDR, ["CUST_NO"])
    assert not any("LEGACY_CUST_NO" in x for x in made["group_by"])


def test_a_count_of_a_joined_table_is_drafted_and_right(kg):
    p = load_project(kg, "gap")
    row = items.get_current(kg.store, "mapping", f"{p.project_id}:number_of_addresses")
    assert row["transform_expr"] == "COALESCE(cust_addr_count.rows_found, 0)"
    assert row["status"] in items.WAITING and json.loads(row["validation_json"])["compiled"]
    rs = ReviewService(kg.store)
    for t, table in (("map_join", "gaia_map_joins"), ("mapping", "gaia_mappings")):
        for r in _current(kg, table, p.project_id):
            if r["status"] in items.WAITING and r.get("transform_type") != "unmapped":
                rs.approve(t, r[items.ITEM_TYPES[t].id_col], ADMIN)
    plan = build_plan(kg, p)
    assert not isinstance(plan, list), plan
    got = kg.engine.sql(f"SELECT COUNT(*) AS n, SUM(number_of_addresses) AS a FROM ({plan.select_sql}) t")[0]
    want = kg.engine.sql(
        "SELECT COUNT(*) AS n FROM `erp2`.`cust_addr` a JOIN `erp2`.`cust_hdr` h "
        "ON a.CUST_NO = h.CUST_NO AND a.COMPANY_CODE = h.COMPANY_CODE"
    )[0]
    assert int(got["n"]) == 800 and int(got["a"]) == int(want["n"])
    checks = validate(kg, plan)["checks"]
    assert checks["compiles"]["ok"] and checks["business_key_unique"]["ok"]
    assert aggregation_id(p)


def test_the_same_rows_are_asked_about_once(kg):
    p = load_project(kg, "gap")
    rows = kg.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
    left = [r for r in rows if r["status"] in items.WAITING and r["asset_id"] == HDR]
    assert len(left) == 1 and int(left[0]["rows_removed"]) == 25
    assert [r["status"] for r in rows if r["asset_id"] == HDR].count("superseded") == 1


def test_a_purpose_that_says_no_deleted_rows_is_recognized():
    says = "Customers with their address. No test or deleted customers."
    assert ASKS_NO_DELETED.search(says) and ASKS_NO_DELETED.search("Every customer, without purged ones.")
    assert not ASKS_NO_DELETED.search("How many customers were deleted each month.")


def test_a_table_that_is_there_comes_with_its_key_and_its_project(kg):
    p = load_project(kg, "gap")
    m = AppModel(kg, ADMIN)
    done = {
        **{k: None for k in ("validation_report_json", "published_hash")},
        "artifact_id": f"{p.project_id}:x",
        "project_id": p.project_id,
        "target_object": HDR,
        "status": "published",
        "published_at": items.now(),
        "version": 1,
        "is_current": True,
    }
    assert m.name_taken("gaia_demo.erp2.nothing_here") is None
    assert "was not built by Gaia" in str(m.name_taken(ADDR))
    kg.store.insert("gaia_map_artifacts", [done])
    try:
        assert HDR in m.existing_tables() and "project gap" in m.about_existing(HDR)[0]
        assert "project gap built it" in str(m.name_taken(HDR))
        assert m.name_taken(HDR, p.project_id) is None or "project gap" not in str(
            m.name_taken(HDR, p.project_id)
        )
    finally:
        kg.store.delete("gaia_map_artifacts", {"artifact_id": f"{p.project_id}:x"})
    text = import_target(kg, HDR, known_key=["cust_no", "company_code"])
    assert [c.name for c in load_target_model(text).business_keys] == ["COMPANY_CODE", "CUST_NO"]


def test_names_are_drafted_from_the_picked_tables(kg):
    m = AppModel(kg, ADMIN)
    got = m.name_from_sources([HDR, ADDR])
    assert got["np_name"] and got["np_target"] and got["np_desc"].startswith("One row for each ")
    assert got["np_goal"].startswith("Every ") and " and " in got["np_goal"]
    assert not any(m.name_from_sources([]).values())


def test_an_approved_grouping_goes_when_the_key_changes(kg):
    """Its columns were picked for the old key, so it would put rows together that are apart now."""
    one = CUSTOMER.replace("customer_number", "customer_id")
    p = create_project(kg, "regrouped", one, [HDR, ADDR], "eng")
    made = build_aggregation(kg, p, HDR, ["CUST_NO"])
    row = {
        "aggregation_id": aggregation_id(p),
        "project_id": p.project_id,
        "target_entity": p.entity,
        "group_by_json": json.dumps(made["group_by"]),
        "status": "approved",
        "version": 1,
        "is_current": True,
    }
    kg.store.insert("gaia_map_aggregations", [row])
    create_project(kg, "regrouped", one + "# the same key\n", [HDR, ADDR], "eng")
    assert _current(kg, "gaia_map_aggregations", p.project_id)[0]["status"] == "approved"
    both = one.replace(
        "  - {name: email, type: string}\n",
        "  - {name: email, type: string}\n  - {name: company_code, type: string, business_key: true}\n",
    )
    assert both != one
    create_project(kg, "regrouped", both, [HDR, ADDR], "eng")
    assert _current(kg, "gaia_map_aggregations", p.project_id)[0]["status"] in ("superseded", "retired")


def test_columns_that_are_blank_in_the_source_can_be_made_optional(kg, monkeypatch):
    m, ran = AppModel(kg, ADMIN), []
    monkeypatch.setattr(m, "start_job", lambda job, *a, **k: ran.append(job) or "r1")
    p = load_project(kg, "gap")
    col = "email"
    create_project(
        kg,
        "gap",
        CUSTOMER.replace("{name: email, type: string}", "{name: email, type: string, required: true}"),
        [HDR, ADDR],
        "eng",
    )
    p = load_project(kg, "gap")
    assert next(c for c in p.model.columns if c.name == col).required
    assert m.fix_target(p.project_id, optional=[col]) == "r1" and ran == ["gaia-map-codegen"]
    now = load_project(kg, "gap").model
    assert next(c for c in now.columns if c.name == col).required is False
    assert [c.name for c in now.business_keys] == [c.name for c in p.model.business_keys]
    with pytest.raises(ValueError, match="already changed"):
        m.fix_target(p.project_id, key=True)


def test_a_message_says_what_was_approved():
    from gaia.ui.screens import _approved_what

    said = _approved_what(
        {"item_type": "map_branch", "driving_asset": HDR, "target_entity": "t", "title": "t"}
    )
    assert said == "what one row of erp2.cust_hdr means"


def test_a_purpose_without_deleted_rows_gets_its_filter(kg):
    """The draft of all filters left it out, so Gaia writes it from the purpose; it is asked, never applied."""
    asked = []

    def words(ctx):
        asked.append(ctx)
        return {
            "filter_sql": "cust_hdr.CUST_NO NOT LIKE '%1'",
            "description": "Leave out deleted customers",
            "rationale": "The purpose says no deleted customers.",
            "confidence": 0.8,
            "question": None,
        }

    g = dataclasses.replace(
        kg,
        llm_backend=FakeBackend(responders={**kg.llm_backend.responders, "row_filter_draft": words}),
    )
    p = create_project(g, "nodeleted", CUSTOMER, [HDR, ADDR], "eng")
    assert not propose(g, ["nodeleted"]).errors
    rows = [r for r in _current(g, "gaia_map_filters", p.project_id) if "deleted" in r["description"]]
    assert len(asked) == 1 and [r["status"] for r in rows] == ["proposed"] and rows[0]["rows_removed"] > 0
