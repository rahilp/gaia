"""Mapping v1.1 foundations: target-model extensions, transform types, business rule model, migrations."""

from __future__ import annotations

from typing import get_args

import pytest

from gaia.domain.business_rules import BusinessRule, RuleInput, expand
from gaia.domain.contracts import MappingDecision, TransformType, TransformTypeV1
from gaia.domain.mapping import load_target_model
from gaia.services import items

V11 = """
target: customer
grain: one row per customer per source system
existing_table: gaia_demo.mdm.customer
surrogate_key: { name: customer_sk, method: hash }
audit_columns: [_source_system, _loaded_at, _record_hash]
key_collision: prefix
load: { mode: incremental, watermark: LOAD_TS, scd_type: 2, deletes: soft }
columns:
  - { name: customer_id, type: string, required: true, business_key: true }
  - { name: name, type: "string(40)", required: true, null_policy: reject }
  - { name: status, type: string, null_policy: default, default: "'unknown'" }
"""


def test_v11_target_model_round_trips() -> None:
    m = load_target_model(V11)
    assert m.grain_text == "one row per customer per source system"
    assert m.surrogate_key and m.surrogate_key.method == "hash"
    assert m.load.scd_type == 2 and m.load.watermark == "LOAD_TS"
    assert m.column("name").max_length == 40
    assert m.column("customer_id").effective_null_policy() == "reject"
    assert m.problems() == []


def test_v1_yaml_still_loads_unchanged() -> None:
    m = load_target_model("target: t\ncolumns:\n  - { name: id, type: string, business_key: true }\n")
    assert m.load.mode == "full" and m.audit_columns == [] and m.grain_text == "one row per id"


@pytest.mark.parametrize(
    ("extra", "problem"),
    [
        ("  - { name: x, type: string, null_policy: default }", "has no default set"),
        ("  - { name: x, type: string, required: true }", "choose what happens when required column x"),
    ],
)
def test_problems_in_plain_english(extra: str, problem: str) -> None:
    m = load_target_model(
        "target: t\ncolumns:\n  - { name: id, type: string, business_key: true }\n" + extra + "\n"
    )
    assert any(problem in p for p in m.problems())


def test_incremental_needs_watermark_and_reserved_names() -> None:
    m = load_target_model(
        "target: t\nload: { mode: incremental }\ncolumns:\n  - { name: id, type: string }\n"
    )
    assert "an incremental load needs a watermark column" in m.problems()
    with pytest.raises(ValueError, match="reserved audit names"):
        load_target_model("target: t\ncolumns:\n  - { name: _loaded_at, type: timestamp }\n")
    with pytest.raises(ValueError, match="audit columns must be among"):
        load_target_model("target: t\naudit_columns: [_x]\ncolumns:\n  - { name: id }\n")


def test_transform_types_v1_contract_unchanged() -> None:
    new = {"conditional", "standardize", "convert", "parse", "code_map"}
    assert new <= set(get_args(TransformType))
    assert not new & set(get_args(TransformTypeV1))
    with pytest.raises(ValueError):
        MappingDecision(target_column="x", transform_type="code_map", rationale="r", confidence=0.5)  # type: ignore[arg-type]


def test_business_rule_inputs_and_expansion() -> None:
    r = BusinessRule(
        name="Active member",
        statement="Members with status A or F count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A', 'F')",
        inputs=[RuleInput(name="status", term="Member status", column="gaia_demo.crm.mbr_mstr.MBR_STS_CD")],
    )
    assert r.problems() == []
    assert expand(r.expression_sql or "", {"status": "m.MBR_STS_CD"}) == "(m.MBR_STS_CD) IN ('A', 'F')"
    bad = r.model_copy(update={"inputs": []})
    assert "which column {status} in the SQL" in bad.problems()[0]
    with pytest.raises(ValueError, match="no column bound"):
        expand("{x} > 1", {})


def test_v11_tables_exist_and_queue_view_covers_new_items(store) -> None:
    for t in (
        "gaia_business_rules",
        "gaia_rule_usage",
        "gaia_map_branches",
        "gaia_map_filters",
        "gaia_map_precedence",
        "gaia_map_aggregations",
        "gaia_ref_tables",
        "gaia_ref_values",
    ):
        assert store.table_exists(t), t
    store.insert(
        "gaia_business_rules",
        [
            {
                "rule_id": "r1",
                "name": "Active member",
                "statement": "Status A or F",
                "rule_type": "classification",
                "status": "proposed",
                "confidence": 0.8,
                "assigned_role": "owner",
                "version": 1,
                "is_current": True,
                "proposed_at": items.now(),
            }
        ],
    )
    rows = store.select(items.QUEUE_VIEW, {"item_type": "business_rule"})
    assert [r["title"] for r in rows] == ["Active member"]
    # v1 columns kept, v1.1 columns added
    store.insert("gaia_mappings", [{"mapping_id": "m", "branch_id": "b", "null_policy": "keep"}])
    assert store.select("gaia_mappings", {"mapping_id": "m"})[0]["branch_id"] == "b"
