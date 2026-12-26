"""Business rules library end to end (spec 10.9; acceptance 10.11 #6 "one rule, many uses")."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.business_rules import BusinessRule, RuleInput
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import business_rules as br
from gaia.services import items
from gaia.services.mapping.codegen import build_plan
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import mapping_id
from gaia.services.review import PermissionDenied, ReviewService
from gaia.services.rule_drafting import draft_rules, repeated_logic

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
OWNER = Actor(name="priya@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
MSTR = "gaia_demo.crm.mbr_mstr"
ACTIVE = BusinessRule(
    name="Active member",
    statement="Members with status A or F count as active.",
    rule_type="classification",
    expression_sql="{status} IN ('A', 'F')",
    inputs=[RuleInput(name="status", term="Member status", column=f"{MSTR}.MBR_STS_CD")],
    owner="Priya Shah",
)


@pytest.fixture(scope="module")
def rg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("rules_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    for m in ("core",):
        job_setup(g, m)
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "semantics"):
        job_setup(g, m)
    create_project(
        g,
        "crunchy_customer",
        (ROOT / "demo/targets/customer.yaml").read_text(),
        [MSTR, "gaia_demo.crm.mbr_addr"],
        "eng",
    )
    return g


def _approve_both(rs: ReviewService, rule_id: str) -> dict:
    rs.approve("business_rule", rule_id, OWNER)
    return rs.approve("business_rule", rule_id, ENGINEER)


def _set_mapping(g, project, column: str, expr: str) -> dict:
    mid = mapping_id(project.project_id, column)
    row = {
        "mapping_id": mid,
        "project_id": project.project_id,
        "target_entity": project.entity,
        "target_column": column,
        "source_refs_json": items.dumps([f"{MSTR}.MBR_STS_CD"]),
        "transform_type": "conditional",
        "transform_expr": expr,
        "status": "proposed",
        "confidence": 0.8,
        "assigned_role": "engineer",
        "evidence_json": "[]",
        "proposed_by": "user:eng",
        "proposed_at": items.now(),
    }
    return items.add_version(
        g.store,
        "mapping",
        items.get_current(g.store, "mapping", mid),
        row,
        actor="eng",
        actor_type="user",
        action="t",
    )


def test_two_approvals_owner_then_engineer(rg) -> None:
    rs = ReviewService(rg.store)
    row = br.propose_rule(rg.store, ACTIVE, actor="eng")
    assert row["rule_id"] == "active-member" and row["asset_id"] == MSTR
    assert row["status"] == "needs_owner" and br.pending_half(row) == "statement"
    with pytest.raises(PermissionDenied, match="business owner"):
        rs.approve("business_rule", "active-member", ENGINEER)
    half = rs.approve("business_rule", "active-member", OWNER)
    assert half["status"] == "proposed" and half["statement_approved_by"] == OWNER.name
    assert br.pending_half(half) == "sql" and half["assigned_role"] == "engineer"
    with pytest.raises(PermissionDenied, match="an engineer"):
        rs.approve("business_rule", "active-member", OWNER)
    done = rs.approve("business_rule", "active-member", ENGINEER)
    assert done["status"] == "approved" and done["sql_approved_by"] == ENGINEER.name


def test_unapproved_rule_blocks_a_use(rg) -> None:
    br.propose_rule(
        rg.store,
        BusinessRule(
            name="Frozen member",
            statement="Status F means frozen.",
            rule_type="classification",
            expression_sql="{s} = 'F'",
            inputs=[RuleInput(name="s", column=f"{MSTR}.MBR_STS_CD")],
        ),
        actor="eng",
    )
    project = load_project(rg, "crunchy_customer")
    _set_mapping(rg, project, "member_status", "CASE WHEN RULE('frozen-member') THEN 'frozen' END")
    with pytest.raises(br.RuleNotUsable, match="no approved version"):
        ReviewService(rg.store).approve("mapping", mapping_id(project.project_id, "member_status"), ENGINEER)


def test_one_rule_many_uses_regenerate_only_after_reapproval(rg) -> None:
    """Acceptance 10.11 #6: mapping, KPI and quality check use the rule; changing it lists and re-reviews them."""
    rs = ReviewService(rg.store)
    project = load_project(rg, "crunchy_customer")
    # a mapping, a KPI and (from a validation rule) a quality check use "Active member"
    _set_mapping(
        rg, project, "member_status", "CASE WHEN RULE('active-member') THEN 'active' ELSE 'inactive' END"
    )
    rs.approve("mapping", mapping_id(project.project_id, "member_status"), ENGINEER)
    for col, expr in (("customer_id", "mbr_mstr.MBR_ID"), ("first_name", "FST_NM"), ("last_name", "LST_NM")):
        _set_mapping(rg, project, col, expr)
        rs.approve("mapping", mapping_id(project.project_id, col), ENGINEER)
    kpi = items.add_version(
        rg.store,
        "kpi",
        None,
        {
            "kpi_id": "active_members",
            "name": "Active members",
            "business_definition": "Members who count as active.",
            "expression_sql": "COUNT(DISTINCT CASE WHEN RULE('active-member') THEN MBR_ID END)",
            "source_asset": MSTR,
            "owner": "Priya Shah",
            "status": "proposed",
            "assigned_role": "engineer",
            "confidence": 0.9,
        },
        actor="eng",
        actor_type="user",
        action="t",
    )
    approved_kpi = rs.approve("kpi", kpi["kpi_id"], ENGINEER)
    stored = items.get_current(rg.store, "kpi", "active_members")
    assert "RULE(" not in stored["expression_sql"] and "IN ('A', 'F')" in stored["expression_sql"]
    assert approved_kpi["status"] == "approved"
    val = br.propose_rule(
        rg.store,
        BusinessRule(
            name="Active members have a join date",
            statement="An active member always has a join date.",
            rule_type="validation",
            expression_sql="NOT ({status} IN ('A', 'F')) OR {joined} IS NOT NULL",
            inputs=[
                RuleInput(name="status", column=f"{MSTR}.MBR_STS_CD"),
                RuleInput(name="joined", column=f"{MSTR}.JN_DT"),
            ],
        ),
        actor="eng",
    )
    _approve_both(rs, val["rule_id"])
    dq = items.get_current(rg.store, "dq_rule", f"br-{val['rule_id']}")
    assert dq["rule_type"] == "custom_sql" and dq["status"] == "proposed"
    assert "(JN_DT) IS NOT NULL" in items.loads(dq["params_json"])["row_condition"]
    plan = build_plan(rg, project)
    assert not isinstance(plan, list), plan
    assert "IN ('A', 'F')" in plan.select_sql and "Business rules: Active member." in plan.select_sql
    uses = br.impact(rg.store, "active-member")
    assert {u.label for u in uses} == {"Column mapping", "KPI"}

    # change the rule: both approvals again, then every use goes back to review
    rs.change(
        "business_rule", "active-member", ENGINEER, edits={"expression_sql": "{status} IN ('A', 'F', 'P')"}
    )
    v2 = items.get_current(rg.store, "business_rule", "active-member")
    assert v2["version"] == 2 and v2["status"] == "needs_owner" and br.pending_half(v2) == "statement"
    _approve_both(rs, "active-member")
    reopened = {u.label: u.status for u in br.impact(rg.store, "active-member")}
    assert reopened == {"Column mapping": "proposed", "KPI": "proposed"}
    kpi2 = items.get_current(rg.store, "kpi", "active_members")
    assert "'P'" in kpi2["expression_sql"] and "Active member" in kpi2["review_note"]
    # the mapping isn't approved again yet: no code can be generated from it
    waiting = build_plan(rg, project)
    assert isinstance(waiting, list) or "'P'" not in waiting.select_sql
    rs.approve("mapping", mapping_id(project.project_id, "member_status"), ENGINEER)
    plan2 = build_plan(rg, project)
    assert not isinstance(plan2, list) and "IN ('A', 'F', 'P')" in plan2.select_sql
    usage = rg.store.select("gaia_rule_usage", {"rule_id": "active-member", "used_by_type": "mapping"})[0]
    assert usage["rule_version"] == 2 and usage["state"] == "active"


def test_drafts_rules_from_query_history_and_notes(rg) -> None:
    snippets = repeated_logic(rg, [MSTR])
    assert any("MBR_STS_CD = 'A'" in s["sql"] and s["count"] >= 3 for s in snippets)
    stats = draft_rules(rg, origin="query_history", assets=[MSTR])
    assert stats.proposed, stats
    import yaml

    golden = yaml.safe_load((ROOT / "demo/golden/business_rules.yaml").read_text())["from_query_history"]
    # drafted now, or already in the library (drafting skips duplicates)
    drafted_rows = rg.store.select("gaia_business_rules", {"is_current": True})
    for want in golden:
        assert any(
            want["sql_contains"] in str(r["expression_sql"]) and want["column"] in str(r["inputs_json"])
            for r in drafted_rows
        ), (want, [r["expression_sql"] for r in drafted_rows])
    drafted = items.get_current(rg.store, "business_rule", stats.proposed[0])
    assert drafted["origin"] == "query_history" and drafted["status"] == "needs_owner"
    assert any("queries" in e for e in items.loads(drafted["evidence_json"]))
    notes = draft_rules(
        rg,
        origin="existing_code",
        text="SELECT * FROM erp.cust WHERE STATUS <> 'I'",
        assets=["gaia_demo.erp.cust"],
    )
    assert notes.proposed
    with pytest.raises(ValueError, match="paste the code"):
        draft_rules(rg, origin="workshop_notes", text="  ")


def test_app_model_rules_library(rg) -> None:
    from gaia.ui.model import AppModel

    eng = AppModel(rg, ENGINEER)
    with pytest.raises(ValueError, match="Say which column code is"):
        eng.propose_business_rule(
            "Paying member", "Members on a paid plan.", "classification", "{code} = 'P'", [], ""
        )
    row = eng.propose_business_rule(
        "Paying member",
        "Members on a paid plan.",
        "classification",
        "{code} = 'P'",
        [{"name": "code", "term": "Member status", "column": f"{MSTR}.MBR_STS_CD"}],
        "",
    )
    assert row["assigned_to"]  # routed to the domain's stewards or the table owner
    assert eng.rule_approvals(row)["can_approve"] is False  # the statement is the owner's call
    owner = AppModel(rg, OWNER)
    assert owner.rule_approvals(row)["can_approve"] is True
    owner.approve("business_rule", "paying-member")
    eng.approve("business_rule", "paying-member")
    lib = {r["rule_id"]: r for r in eng.business_rules()}
    assert lib["paying-member"]["status"] == "approved" and lib["paying-member"]["pending"] is None
    detail = eng.item("business_rule", "paying-member")
    assert detail["rule"]["pending"] is None and detail["uses"] == []
    assert AppModel(rg, OWNER).item(
        "mapping",
        next(
            r["mapping_id"]
            for r in rg.store.select("gaia_mappings", {"is_current": True})
            if r["target_column"] == "member_status"
        ),
    )["rules"] == ["Active member"]


def test_a_rule_typed_as_sql_needs_no_list_of_columns(rg) -> None:
    from gaia.ui.model import AppModel

    eng = AppModel(rg, ENGINEER)
    got = eng.rule_sql("crm.mbr_mstr.MBR_STS_CD IN ('A') AND JOIN_DT IS NOT NULL")
    assert [(x.column, x.sure) for x in got.inputs] == [
        (f"{MSTR}.MBR_STS_CD", True),
        (f"{MSTR}.JOIN_DT", True),
    ]
    row = eng.propose_business_rule(
        "Active and joined", "Active members with a join date.", "classification",
        "crm.mbr_mstr.MBR_STS_CD IN ('A') AND JOIN_DT IS NOT NULL", [],
    )  # fmt: skip
    assert row["expression_sql"] == "{mbr_sts_cd} IN ('A') AND {join_dt} IS NOT NULL"
    assert row["asset_id"] == MSTR and eng.rule_matches(row)["matching"] > 0
    # the same when the SQL of a waiting rule is changed: a column typed into it is found
    AppModel(rg, OWNER).approve("business_rule", str(row["rule_id"]))
    sql = "{mbr_sts_cd} IN ('A') AND mbr_mstr.MBR_ID IS NOT NULL"
    done = eng.approve("business_rule", str(row["rule_id"]), edits={"expression_sql": sql})
    assert done["expression_sql"] == "{mbr_sts_cd} IN ('A') AND {mbr_id} IS NOT NULL"
    assert [i["column"] for i in items.loads(done["inputs_json"])] == [f"{MSTR}.MBR_STS_CD", f"{MSTR}.MBR_ID"]


def test_who_approved_the_words_is_told_someone_else_checks_the_sql(rg) -> None:
    from gaia.ui import asks
    from gaia.ui.model import AppModel

    rid = br.propose_rule(rg.store, ACTIVE.model_copy(update={"name": "Current member"}), actor="eng")[
        "rule_id"
    ]
    first, other = AppModel(rg, OWNER), AppModel(rg, ENGINEER)
    row = first.review.get("business_rule", rid)
    assert not first.wrote("business_rule", row) and not other.wrote("business_rule", row)
    half = first.approve("business_rule", rid)
    assert first.wrote("business_rule", half) and not other.wrote("business_rule", half)
    assert first.wrote("business_rule", {"item_id": rid})  # as the queue lists it
    assert "You approved the words" in asks.yours(half)
    done = other.approve("business_rule", rid)
    assert not first.wrote("business_rule", done)


def test_a_rejected_change_leaves_the_approved_rule_in_use(rg) -> None:
    """The change was refused, and the rule everyone used was gone from the list of approved rules."""
    rs = ReviewService(rg.store)
    rule = ACTIVE.model_copy(update={"name": "Kept member"})
    rid = br.propose_rule(rg.store, rule, actor="eng")["rule_id"]
    _approve_both(rs, rid)
    for sql in ("{status} = 'A'", "{status} = 'F'"):  # refused twice in a row
        br.change_rule(rg.store, rid, {"expression_sql": sql}, "eng")
        rs.reject("business_rule", rid, OWNER, reason="No, both count.")
        now = items.get_current(rg.store, "business_rule", rid)
        assert now["status"] == "approved" and now["expression_sql"] == rule.expression_sql
        assert br.pending_half(now) is None and br.rule_at(rg.store, rid)["version"] == now["version"]
