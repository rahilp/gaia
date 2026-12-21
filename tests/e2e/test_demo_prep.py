"""Scripted demo prep (D-153): end to end on the local adapter with the fake model.

The prep runs once for the module; the tests read what it left, re-run it, check the refusals, and last act as
the presenter to show every live act still works.
"""

from __future__ import annotations

import json
import shutil
from typing import Any

import pytest

from gaia.demo import prep
from gaia.domain import Actor, audit_context, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_audit_verify, job_setup, run_job
from gaia.services import items
from gaia.services.pipelines import release

pytestmark = pytest.mark.spark

ADMIN = "gaia-admin@insightglobal.example"
PRESENTER = Actor(name=ADMIN)
HELPER = "helper-eng@crunchyfit.example"
AUDITOR = "auditor@crunchyfit.example"
DECISIONS = ("status:approved", "edit_and_approve", "grant", "start")


def _opts(**kw: Any) -> prep.PrepOptions:
    base: dict[str, Any] = dict(confirm=prep.CONFIRM, bootstrap=PRESENTER, engineer=HELPER, auditor=AUDITOR)
    return prep.PrepOptions(**{**base, **kw})


def _run(g: Any, opts: prep.PrepOptions) -> tuple[str, prep.PrepReport]:
    rid: list[str] = []

    def fn(r: str) -> prep.PrepReport:
        rid.append(r)
        return prep.run_prep(g, opts, markers=prep.LocalMarkers(g), runner=prep.InProcessJobs(g))

    with audit_context.bind(channel="cli", auth_method=audit_context.AUTH_LOCAL, principal=ADMIN):
        report = run_job(g, "demo", prep.JOB, fn)
    return rid[0], report


@pytest.fixture(scope="module")
def prepped(tmp_path_factory, demo_data):
    import conftest

    base = tmp_path_factory.mktemp("demo_prep")
    data = base / "data"
    shutil.copytree(demo_data, data)
    g = build_local(load_config(conftest.DEMO_CONFIG), data, base / "state.db")
    for m in ("core", "quality", "mapping", "semantics", "pipelines"):
        job_setup(g, m)
    g.extras["platform"].set_tag("local.gaia", "gaia.env", "dev", actor="test")
    rid, report = _run(g, _opts())
    yield g, rid, report, data
    # The Spark session is shared: drop the target tables demo prep wrote (gaia_demo.curated.order, ...), so
    # later tests that check nothing exists before approval start clean, and point the rest back at demo_data.
    from gaia.adapters.local.engine import LocalSparkEngine, get_spark

    spark = get_spark()
    for db in spark.catalog.listDatabases():
        for t in spark.catalog.listTables(db.name):
            if not t.isTemporary and not (demo_data / db.name / f"{t.name}.parquet").exists():
                kind = "VIEW" if t.tableType == "VIEW" else "TABLE"
                spark.sql(f"DROP {kind} IF EXISTS `{db.name}`.`{t.name}`")
    LocalSparkEngine(demo_data)


def _st(rows: list[dict[str, Any]]) -> dict[str, str]:
    return {r["step"]: r["status"] for r in rows}


def test_prep_runs_every_step_and_leaves_the_acts_open(prepped) -> None:
    g, _, report, _ = prepped
    st = {r.step: r.status for r in report.steps}
    assert st.pop("audit") == st.pop("release") == "skipped: opt-in"
    assert set(st.values()) == {"done"}, st
    bad = [c for c in report.checks if not (c.ok or c.notice)]
    assert not bad, bad
    assert report.checks_ok
    p = prep._Prep(g, _opts(), prep.LocalMarkers(g), prep.InProcessJobs(g))
    # Act 4: no source meaning or table description decided
    src = set(p.in_scope())
    assert len(src) == 9
    assert not [r for r in p.cur("gaia_column_meanings") if r["asset_id"] in src and r["status"] in prep.DONE]
    assert not [r for r in p.cur("gaia_table_descriptions") if r["status"] in prep.DONE]
    # Act 6: crunchy_order built; the three customer projects only proposed
    assert p.artifact("crunchy_order")["status"] == "published"
    for name in ("customer_account", "customer_master", "crunchy_customer"):
        pid = p.project(name)["project_id"]
        assert p.cur("gaia_mappings", {"project_id": pid})
        assert not [r for r in p.cur("gaia_mappings", {"project_id": pid}) if r["status"] in prep.DONE]
    # Act 7: only the three tables' drafted rules approved; four runs; the ZIP incident open
    approved = {r["asset_id"] for r in p.cur("gaia_dq_rules") if r["status"] in prep.DONE}
    assert approved == {f"gaia_demo.{t}" for t in prep.DQ_TABLES}
    assert p.dq_runs("gaia_demo.crm.mbr_addr") == 4 and p.zip_incident()
    # Act 8: Sales & Finance in dev, approved by the stand-in engineer; Landing waiting
    pid, art, dev = p.sales_state()
    assert art["reviewer"] == prep.PREP_ENGINEER and dev.code_hash == art["code_hash"]
    assert items.get_current(g.store, "pipeline_artifact", "pl:landing:code")["status"] in prep.WAITING
    # Act 9: Active Members v1 only
    assert [k["name"] for k in p.active_kpis()] == ["Active Members"]
    assert (
        items.get_current(g.store, "kpi_candidate", "gaia_demo.pos.txn_hdr:revenue")["status"] in prep.WAITING
    )
    # roles
    for who, role in ((prep.PREP_ADMIN, "admin"), (prep.PREP_ENGINEER, "engineer"), (HELPER, "engineer"),
                      (AUDITOR, "auditor")):  # fmt: skip
        assert p.holds(who, role)
    assert "gaia_demo.erp2.*" in g.cfg.scope.include


def test_every_decision_names_a_prep_principal_and_reason(prepped) -> None:
    g, rid, _, _ = prepped
    rows = [
        r
        for r in g.store.select("gaia_audit_log", {"run_id": rid})
        if r["action"] in DECISIONS
        or str(r["action"]).startswith("certify")
        or r["entity_type"] == "settings"
    ]
    assert rows
    boot = [r for r in rows if r["actor"] == ADMIN]
    assert [(r["action"], r["entity_id"]) for r in boot] == [("grant", f"{prep.PREP_ADMIN}:admin:*")]
    stand = [r for r in rows if r["actor"] != ADMIN]
    assert {r["actor"] for r in stand} == {prep.PREP_ADMIN, prep.PREP_ENGINEER}
    assert {r["auth_method"] for r in stand} == {"demo_prep"}
    assert {r["channel"] for r in rows} == {"cli"}
    assert all(str(r["reason"] or "").startswith("Demo prep (DEMO_SCRIPT ") for r in rows), [
        (r["action"], r["reason"]) for r in rows if not str(r["reason"] or "").startswith("Demo prep")
    ]
    # job rows are the runtime identity's, never a stand-in's
    runs = [r["run_id"] for r in g.store.select("gaia_runs") if r["job"] != prep.JOB]
    job_rows = g.store.select("gaia_audit_log", {"run_id": runs})
    assert not {r["actor"] for r in job_rows} & {prep.PREP_ADMIN, prep.PREP_ENGINEER}


def test_no_same_person_two_person_violation(prepped) -> None:
    g, rid, _, _ = prepped
    rows = g.store.select("gaia_audit_log", {"run_id": rid})
    assert not [r for r in rows if str(r["action"]).startswith("denied:")]
    for r in rows:
        if r["action"] == "grant":
            assert str(r["entity_id"]).split(":")[0].lower() != str(r["actor"]).lower()
    p = prep._Prep(g, _opts(), prep.LocalMarkers(g), prep.InProcessJobs(g))
    pid, art, _ = p.sales_state()
    assert art["reviewer"] == prep.PREP_ENGINEER
    assert release.second_promoter(g, pid, art, PRESENTER) is False
    code = [r for r in rows if r["entity_type"] == "pipeline_artifact" and r["action"] == "status:approved"]
    assert code and "demo_prep_stand_in" in str(code[-1]["sod_exception"])
    # the prep never gave the presenter a role
    assert not [r for r in g.store.select("gaia_roles") if r["principal"] == ADMIN and r["created_by"] != "config"
                and r["created_by"] in (prep.PREP_ADMIN, prep.PREP_ENGINEER)]  # fmt: skip


def test_audit_verify_passes_after_prep(prepped) -> None:
    g, _, _, _ = prepped
    with audit_context.bind(channel="cli", auth_method=audit_context.AUTH_LOCAL, principal=ADMIN):
        out = job_audit_verify(g, seal=False)
    assert not out["acknowledged"], out["acknowledged"]  # it raises on a finding; none was accepted either
    assert all(v == "ok" or str(v).startswith("skipped") for v in out["checks"].values()), out["checks"]
    assert not [f for f in out["notices"] if f["kind"] == "run_requester_unconfirmed"]
    from gaia.services import audit_chain

    for r in g.store.select("gaia_runs", {"channel": "job"}):
        assert not r.get("requested_by"), r
    assert not audit_chain.confirm_run_requesters(
        g.store, now=items.now() + __import__("datetime").timedelta(days=1)
    )


def test_rerun_is_a_no_op(prepped) -> None:
    g, _, _, _ = prepped
    audit = len(g.store.select("gaia_audit_log"))
    runs = len(g.store.select("gaia_runs"))
    triggered = list(g.runtime.triggered)
    _, report = _run(g, _opts())
    st = {r.step: r.status for r in report.steps}
    assert st.pop("check") == "done"
    assert st.pop("audit") == st.pop("release") == "skipped: opt-in"
    assert set(st.values()) == {"skipped: already done"}, st
    assert len(g.store.select("gaia_audit_log")) == audit
    new = g.store.select("gaia_runs")
    assert len(new) == runs + 1 and sorted(new, key=lambda r: str(r["started_at"]))[-1]["job"] == prep.JOB
    assert g.runtime.triggered == triggered


@pytest.mark.parametrize("case", ["confirm", "dev", "marker", "hold", "outside", "not_admin", "self_grant"])
def test_refuses(prepped, monkeypatch, case) -> None:
    g, _, _, data = prepped
    opts = _opts()
    manifest = data / "manifest.json"
    text = manifest.read_text()
    if case == "confirm":
        opts.confirm = ""
    elif case == "dev":
        monkeypatch.setattr(prep.LocalMarkers, "dev_marked", lambda self: False)
    elif case == "marker":
        m = json.loads(text)
        m.pop("marker")
        manifest.write_text(json.dumps(m))
    elif case == "hold":
        from gaia.services import retention

        monkeypatch.setattr(retention, "_app_hold", lambda g: True)
    elif case == "outside":
        monkeypatch.setattr(g.cfg.mapping, "target_schema", "main.curated")
    elif case == "not_admin":
        opts.bootstrap = Actor(name="nobody@crunchyfit.example")
    elif case == "self_grant":
        opts.engineer = ADMIN
    audit, runs = len(g.store.select("gaia_audit_log")), len(g.store.select("gaia_runs"))
    try:
        with audit_context.bind(channel="cli", auth_method=audit_context.AUTH_LOCAL, principal=ADMIN):
            code = prep.execute(g, opts, prep.LocalMarkers(g), prep.InProcessJobs(g))
    finally:
        manifest.write_text(text)
    assert code == 2
    assert len(g.store.select("gaia_audit_log")) == audit
    assert len(g.store.select("gaia_runs")) == runs


def test_presenter_can_do_the_live_acts(prepped) -> None:
    """Last: it changes the state. Every act's live decision is still the presenter's to make."""
    from gaia.jobs.pipelines import job_act
    from gaia.services.semantics.decide import KPIChoice
    from gaia.ui.model import AppModel

    g, _, _, _ = prepped
    m = AppModel(g, PRESENTER)
    p = prep._Prep(g, _opts(), prep.LocalMarkers(g), prep.InProcessJobs(g))
    pid, _, _ = p.sales_state()
    # Act 8: the presenter promotes code the stand-in engineer approved
    m.request_pipeline_action(pid, "promote")
    job_act(g, pipeline=pid)
    assert release.deployed(g, pid).get("prod") is not None
    # Act 9: Revenue v1 and v2
    m.certify(
        "gaia_demo.pos.txn_hdr:revenue",
        [
            KPIChoice("Gross revenue", "v1"),
            KPIChoice("Net revenue", "v2", definition="Amount minus refunds."),
        ],
    )
    assert {k["name"] for k in p.cur("gaia_kpis") if k["source_asset"] == "gaia_demo.pos.txn_hdr"} == {
        "Gross revenue",
        "Net revenue",
    }
    # Act 4: STATUS agreed outside Gaia
    st = next(
        r
        for r in p.cur("gaia_column_meanings")
        if r["asset_id"] == "gaia_demo.erp.cust" and r["column_name"] == "STATUS"
    )
    m.approve(
        "column_meaning",
        st["meaning_id"],
        on_behalf={"acting_for": "Elena Ruiz, COO", "method": "email", "evidence_ref": "Email, Dec 18"},
    )
    # Act 6: the presenter gives the statement; the SQL needs the helper engineer
    rule = m.propose_business_rule(
        "Active member",
        "Members with status A or F count as active.",
        "classification",
        "{status} IN ('A', 'F')",
        [{"name": "status", "column": "gaia_demo.crm.mbr_mstr.MBR_STS_CD"}],
    )
    m.approve("business_rule", rule["rule_id"])
    with pytest.raises(PermissionError):
        m.approve("business_rule", rule["rule_id"])
    AppModel(g, Actor(name=HELPER)).approve("business_rule", rule["rule_id"])
    assert items.get_current(g.store, "business_rule", rule["rule_id"])["status"] in prep.DONE
