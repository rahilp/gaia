"""The Governance module on the local demo (D-170..D-174): find, propose, approve, apply, watch, undo."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.jobs.core import job_discover, job_setup
from gaia.jobs.governance import job_apply, job_scan
from gaia.services import governance as gov
from gaia.services import items, roles
from gaia.ui.model import AppModel, unmasked

SEC = Actor(name="sam@crunchyfit.example", groups=["data-security"])
SEC2 = Actor(name="lee@crunchyfit.example", groups=["data-security"])
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
VIEWER = Actor(name="nobody@crunchyfit.example")
CUST = "gaia_demo.crm.mbr_mstr"

pytestmark = pytest.mark.spark


def _configure(cfg) -> None:
    cfg.governance.policy_schema = "gaia_demo.policies"
    cfg.governance.clear_groups = ["member-care"]


def _install(g):
    job_setup(g, "core")
    job_discover(g)
    job_setup(g, "governance")
    admin = Actor(name=g.admin_principal())
    roles.grant(
        g.store, "data-security", "security", "*", actor=admin, reason="approves access", source="app"
    )
    return g


@pytest.fixture()
def g(gaia_local):
    _configure(gaia_local.cfg)
    return _install(gaia_local)


def _row(g, kind: str, column: str | None = None, asset: str = CUST):
    return next(
        r
        for r in gov.controls(g)
        if r["kind"] == kind and r["asset_id"] == asset and (column is None or r["column_name"] == column)
    )


def _live(g, asset: str = CUST):
    return g.governance_ops.states([AssetRef.parse(asset)])[0][asset]


def test_scan_proposes_and_changes_nothing(g) -> None:
    job_scan(g)
    r = _row(g, "mask", "C_EML")
    assert r["status"] == "proposed" and r["assigned_role"] == "security"
    assert "is_account_group_member('member-care')" in r["statements_json"]
    assert g.runtime.current_principal() in r["statements_json"]  # GAIA's own jobs keep reading real values
    assert not _live(g).masks
    n = len(gov.controls(g))
    job_scan(g)
    assert len(gov.controls(g)) == n and _row(g, "mask", "C_EML")["version"] == 1


def test_only_security_or_an_admin_approves(g) -> None:
    job_scan(g)
    cid = _row(g, "mask", "C_EML")["control_id"]
    for who in (ENGINEER, VIEWER):
        with pytest.raises(PermissionError):
            AppModel(g, who).approve("gov_control", cid)
    m = AppModel(g, SEC)
    with pytest.raises(ValueError, match="can't be edited here"):
        m.approve("gov_control", cid, edits={"summary": "x"})
    with pytest.raises(ValueError):
        m.approve("gov_control", cid, on_behalf={"acting_for": "CISO", "evidence_ref": "mail"})
    with pytest.raises(ValueError):
        m.bulk_approve("gov_control", [cid])
    m.approve("gov_control", cid)
    r = _row(g, "mask", "C_EML")
    assert r["status"] == "published" and r["reviewer"] == SEC.name
    assert _live(g).masks["c_eml"].function == gov.control_of(r).function
    writes = g.store.select("gaia_audit_log", {"entity_type": "gov_control", "entity_id": cid})
    assert any(w["action"] == "platform:governance_mask" for w in writes)


def test_an_admin_approves_several_alone_and_the_log_says_so(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    own = m.propose_control("owner", CUST, {"group": "erp-stewards"}, "agreed with ERP")["control_id"]
    ids = [
        own,
        *(r["control_id"] for r in gov.controls(g) if r["kind"] == "mask" and r["status"] == "proposed"),
    ]
    assert {r["id"] for r in m.controls_to_approve()} >= set(ids) and len(ids) > 2
    m.approve_controls(ids)
    now = {r["control_id"]: r["status"] for r in gov.controls(g)}
    assert {i: now[i] for i in ids} == dict.fromkeys(ids, "published"), [
        (r["title"], r["publish_error"]) for r in gov.controls(g) if r["status"] == "approved"
    ]
    assert _live(g).owner == "erp-stewards" and "c_eml" in _live(g).masks
    (mine,) = [
        r
        for r in g.store.select("gaia_audit_log", {"entity_id": own})
        if "self_approval" in str(r.get("sod_exception"))
    ]
    assert mine["actor"] == g.admin_principal()


def test_nothing_is_approved_that_gaia_could_not_carry_out(g) -> None:
    """D-262: without a place for mask functions the approval came back turned down, as if the table had changed."""
    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    g.cfg.governance.policy_schema = ""
    with pytest.raises(ValueError, match="where mask functions are kept"):
        m.approve("gov_control", cid)
    done, left = m.approve_controls([cid])
    assert done == [] and "where mask functions are kept" in left[cid]
    # the page says it before the click, unless some of the changes can go ahead without it
    masks = [r for r in m._controls() if r["kind"] == "mask"]
    m._controls = lambda: masks
    assert "where mask functions are kept" in (m.access_changes_need() or "")
    m._controls = lambda: [*masks, {**masks[0], "kind": "owner", "params_json": "{}"}]
    assert m.access_changes_need() is None
    assert _row(g, "mask", "C_EML")["status"] == "proposed"
    g.cfg.governance.policy_schema = "gaia_demo.crm"  # chosen since, and a rejected one follows it
    m.reject("gov_control", cid, "Not there")
    again = gov.propose_again(g, cid, SEC2, reason="Now it can")
    assert json.loads(again["params_json"])["function"].startswith("gaia_demo.crm.gaia_mask_")


def test_the_first_step_comes_with_a_recommendation(g) -> None:
    """D-268: an admin changes or saves what Gaia suggests; nothing is set by itself."""
    m = AppModel(g, Actor(name=g.admin_principal()))
    g.store.insert("gaia_roles", [{"principal": "data-admins", "role": "admin", "scope_pattern": "*"}])
    g.cfg.governance.policy_schema, g.cfg.governance.clear_groups = "", []
    g.cfg.privacy.data_viewer_group = ""
    ours = m.suggest_protection()
    assert ours == {"schema": "gaia_demo.governance", "exists": False, "groups": ours["groups"], "unseen": []}
    assert ours["groups"] and all("@" not in x for x in ours["groups"])  # a group comes before people
    assert g.cfg.governance.policy_schema == "" and not g.cfg.governance.clear_groups
    g.cfg.governance.policy_schema, g.cfg.governance.clear_groups = "gaia_demo.crm", ["member-care"]
    assert m.suggest_protection() == {"schema": "", "exists": True, "groups": [], "unseen": []}


def test_a_group_no_mask_can_see_is_replaced_by_its_people(g, monkeypatch) -> None:
    """D-272: Databricks' own admins group exists only in the workspace, so a mask hid values from the admin too."""
    from types import SimpleNamespace as N

    kinds = {"admins": "WorkspaceGroup", "local-team": "WorkspaceGroup", "hr": "Group"}
    person = N(display="Ana Example", value="7", ref="Users/7")

    def groups(filter: str, attributes: str) -> list[N]:
        name = filter.split('"')[1]
        return (
            [N(display_name=name, meta=N(resource_type=kinds[name]), members=[person])]
            if name in kinds
            else []
        )

    monkeypatch.setitem(
        g.extras,
        "workspace",
        N(groups=N(list=groups), users=N(get=lambda i: N(user_name="Ana@X.example"))),
    )
    m = AppModel(g, Actor(name=g.admin_principal()))
    assert m.only_in_this_workspace(["local-team", "hr", "ana@x.example"]) == ["local-team"]
    for r in g.store.select("gaia_roles", {"role": ["security", "admin"]}):
        g.store.delete("gaia_roles", {"principal": r["principal"], "role": r["role"]})
    g.store.insert("gaia_roles", [{"principal": "local-team", "role": "admin", "scope_pattern": "*"}])
    g.cfg.governance.clear_groups = ["local-team"]
    ours = m.suggest_protection()
    assert ours["unseen"] == ["local-team"] and ours["groups"] == ["ana@x.example"]
    m2 = AppModel(g, Actor(name="ana@x.example", groups=["local-team"]))
    with pytest.raises(ValueError, match="only in this workspace"):
        g.cfg.governance.clear_groups = []
        m2.save_settings("governance", {"clear_groups": ["local-team"]}, "try")


def test_two_people_when_the_company_asks_for_it(g) -> None:
    g.cfg.review.two_people = True
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    own = m.propose_control("owner", CUST, {"group": "erp-stewards"}, "agreed with ERP")["control_id"]
    with pytest.raises(PermissionError):
        m.approve("gov_control", own)
    assert own not in {r["id"] for r in m.controls_to_approve()} and m.approve_controls([own])[0] == []
    # Gaia's own suggestion was written by nobody, so the admin is the second person (D-262)
    m.approve("gov_control", _row(g, "mask", "C_EML")["control_id"])
    assert _row(g, "mask", "C_EML")["status"] == "published"


def test_security_never_approves_their_own(g) -> None:
    m = AppModel(g, SEC)
    r = m.propose_control("owner", CUST, {"group": "erp-stewards"}, "agreed with ERP")
    with pytest.raises(PermissionError):
        m.approve("gov_control", r["control_id"])
    AppModel(g, SEC2).approve("gov_control", r["control_id"])
    assert _live(g).owner == "erp-stewards"


def test_proposals_need_a_role_a_reason_and_a_group(g) -> None:
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).propose_control("owner", CUST, {"group": "x"}, "why")
    m = AppModel(g, ENGINEER)
    with pytest.raises(ValueError, match="Enter a reason"):
        m.propose_control("owner", CUST, {"group": "x"}, " ")
    with pytest.raises(ValueError, match="groups only"):
        m.propose_control("grant", CUST, {"group": "ana@x.example", "privilege": "SELECT"}, "why")
    r = m.propose_control("owner", CUST, {"group": "x"}, "why")
    m.reject("gov_control", r["control_id"], "changed my mind")  # the proposer may withdraw
    assert _row(g, "owner")["status"] == "rejected"


def test_changed_table_goes_back_to_review(g) -> None:
    r = AppModel(g, ENGINEER).propose_control("owner", CUST, {"group": "erp-stewards"}, "why")
    m = AppModel(g, SEC)
    m.review.on_approved = None  # approved, not applied yet
    m.approve("gov_control", r["control_id"])
    g.governance_ops.platform.set_governance(CUST, {"owner": "somebody-else"}, actor="x")
    job_apply(g)
    now = _row(g, "owner")
    assert now["status"] == "proposed" and "changed after" in now["evidence_json"]
    assert _live(g).owner == "somebody-else"


def test_outside_change_is_found_and_put_back(g) -> None:
    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    g.governance_ops.platform.set_governance(CUST, {"masks": {}}, actor="someone")
    job_scan(g)
    r = _row(g, "mask", "C_EML")
    assert r["status"] == "proposed" and r["proposed_by"].startswith("drift:")
    m.approve("gov_control", cid)
    assert "c_eml" in _live(g).masks and _row(g, "mask", "C_EML")["status"] == "published"
    assert not g.store.select("gaia_drift_events", {"status": "open"})
    job_scan(g)
    assert _row(g, "mask", "C_EML")["status"] == "published"


def test_removal_is_approved_too_and_not_proposed_again(g) -> None:
    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    for undo in (m.retire_item, m.reopen_item):
        with pytest.raises(ValueError):
            undo("gov_control", cid, "x")
    assert m.governance()["masked_since"] == 1  # the check that found it ran before
    AppModel(g, ENGINEER).propose_control_removal(cid, "column is empty")
    assert "c_eml" in _live(g).masks  # still masked while it waits
    (kept,) = m.governance()["in_place"]  # and listed as in place, with what waits (D-259)
    assert (kept["control_id"], kept["change_waiting"]) == (cid, "remove")
    assert "c_eml" in m.masked_by_gaia(CUST)
    assert "1 in place" in str(m.steps("governance")[3])
    m.approve("gov_control", cid)
    assert "c_eml" not in _live(g).masks
    assert m.governance()["in_place"] == [] and not m.masked_by_gaia(CUST)
    job_scan(g)
    r = _row(g, "mask", "C_EML")
    assert (r["status"], r["operation"]) == ("published", "remove")


def test_rejected_change_keeps_what_is_in_place(g) -> None:
    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    AppModel(g, ENGINEER).propose_control_removal(cid, "please")
    m.reject("gov_control", cid, "no")
    r = _row(g, "mask", "C_EML")
    assert (r["status"], r["operation"]) == ("published", "apply") and "c_eml" in _live(g).masks


def test_rejected_draft_is_not_drafted_again(g) -> None:
    job_scan(g)
    cid = _row(g, "mask", "C_EML")["control_id"]
    AppModel(g, SEC).reject("gov_control", cid, "test data")
    job_scan(g)
    assert items.get_current(g.store, "gov_control", cid)["status"] == "rejected"


def test_broad_group_loses_direct_access_only(g) -> None:
    g.governance_ops.platform.set_governance(
        CUST,
        {
            "grants": [
                {"principal": "account users", "privilege": "SELECT"},
                {"principal": "account users", "privilege": "SELECT", "level": "SCHEMA"},
            ]
        },
        actor="x",
    )
    stats = gov.scan(g)
    assert stats.inherited_access and _row(g, "grant")["operation"] == "remove"
    AppModel(g, SEC).approve("gov_control", _row(g, "grant")["control_id"])
    left = g.governance_ops.grants(AssetRef.parse(CUST))
    assert [x.level for x in left] == ["SCHEMA"]


def test_app_on_databricks_never_reads_the_table(g) -> None:
    """The app has no rights on customer tables: the apply job checks the request and adds the SQL."""
    m = AppModel(g, ENGINEER)
    g.cfg.adapter = "databricks"
    m = AppModel(g, ENGINEER)
    ops, g.governance_ops = g.governance_ops, None  # any read from the app would fail
    g.governance_ops = type("NoReads", (), {})()
    r = m.propose_control("mask", CUST, {"column": "C_EML", "strategy": "redact"}, "why")
    assert gov.unchecked(r) and g.runtime.triggered[-1][0] == "gaia-gov-apply"
    with pytest.raises(ValueError, match="still checking"):
        AppModel(g, SEC).approve("gov_control", r["control_id"])
    g.governance_ops = ops
    job_apply(g)
    r = _row(g, "mask", "C_EML")
    assert r["status"] == "proposed" and "SET MASK" in r["statements_json"]
    assert g.runtime.current_principal() in r["statements_json"]
    before = len(g.runtime.triggered)
    AppModel(g, SEC).approve("gov_control", r["control_id"])
    assert [t[0] for t in g.runtime.triggered[before:]] == ["gaia-gov-apply"]
    job_apply(g)
    assert "c_eml" in _live(g).masks


def test_request_that_cannot_be_done_says_why(g) -> None:
    g.cfg.adapter = "databricks"
    bad = AppModel(g, ENGINEER).propose_control("mask", CUST, {"column": "nope", "strategy": "redact"}, "why")
    job_apply(g)
    r = items.get_current(g.store, "gov_control", bad["control_id"])
    assert r["status"] == "rejected" and "no column nope" in r["review_note"]


def _ran(g, at: str, stats: dict) -> None:
    row = g.store.select("gaia_runs", {"job": "gaia-gov-scan"}, limit=1)[0]
    g.store.insert(
        "gaia_runs",
        [{**row, "run_id": at, "started_at": at, "ended_at": at, "stats_json": json.dumps(stats)}],
    )


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


def test_governance_screens(cfg, demo_data, tmp_path, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.services import settings as svc
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = _install(build_local(cfg, demo_data, state))
    admin = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(svc.SettingsError):
        admin.save_settings("governance", {"clear_groups": ["member-care"]})  # needs a note
    # a check before anyone chose where masks live suggests none, and the page can't call that done (D-222)
    job_scan(g)
    assert unmasked(admin.governance()["scan"]) and not any(r["kind"] == "mask" for r in gov.controls(g))
    admin.save_settings(
        "governance", {"policy_schema": "gaia_demo.policies", "clear_groups": ["member-care"]}, "set up"
    )
    find = admin.steps("governance")[1]
    assert not find.done and "Check again" in str(find)
    job_scan(g)
    assert admin.steps("governance")[1].done and not unmasked(admin.governance()["scan"])
    # the nightly run while the module was off checked nothing: the page keeps to the last real check (D-228)
    before = admin.governance()["scan"]
    _ran(g, "2099-01-01T00:00:00.000Z", {"skipped": "governance isn't installed"})
    assert admin.governance()["scan"] == before and admin.steps("governance")[1].done
    r = _row(g, "mask", "C_EML")
    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    try:
        for step in range(4):
            at = AppTest.from_function(_screen, args=("Governance",), default_timeout=180)
            at.session_state["wizard_governance"] = step
            at.run()
            assert not at.exception, (step, at.exception)
            assert not at.error, (step, [e.value for e in at.error])
        for name in ("Review item", "Settings", "Review queue"):
            at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
            at.session_state["item"] = ("gov_control", r["control_id"])
            at.run()
            assert not at.exception, (name, at.exception)
            assert not at.error, (name, [e.value for e in at.error])
            if name == "Review item":
                assert any("SET MASK" in c.value for c in at.code)
        # a check that couldn't read a table says so on top, without a stack trace
        why = "[UNRESOLVED_COLUMN] A column with name `x` cannot be resolved. SQLSTATE: 42703; JVM stacktrace: org"
        _ran(g, "2099-01-02T00:00:00.000Z", {"tables": 0, "errors": [f"{CUST}: {why}"]})
        at = AppTest.from_function(_screen, args=("Governance",), default_timeout=180)
        at.session_state["wizard_governance"] = 1
        at.run()
        said = " ".join(m.value for m in at.markdown)
        assert (
            not at.exception
            and "couldn't check 1 table, so what is exposed isn't known yet" in said.replace("&#x27;", "'")
        )
        assert "cannot be resolved" in said and "stacktrace" not in said
    finally:
        screens._gaia.clear()


# --- a decision while the job works, and what is worth a mask (Dec 25) -------------------------------------
def _asked(g):
    """A request made in the app, which the job still has to check."""
    g.cfg.adapter = "databricks"
    return AppModel(g, ENGINEER).propose_control(
        "mask", CUST, {"column": "C_EML", "strategy": "redact"}, "why"
    )


def test_a_mask_turned_down_while_the_job_checks_it_stays_turned_down(g, monkeypatch) -> None:
    cid = _asked(g)["control_id"]
    placed = gov.placed

    def slow(*a, **k):
        out = placed(*a, **k)
        AppModel(g, SEC).reject("gov_control", cid, "not needed")  # while the job reads the table
        return out

    monkeypatch.setattr(gov, "placed", slow)
    job_apply(g)
    r = items.get_current(g.store, "gov_control", cid)
    assert (r["status"], r["reviewer"], r["review_note"]) == ("rejected", SEC.name, "not needed")
    log = g.store.select("gaia_audit_log", {"entity_id": cid}, order_by="event_at")
    assert "status:rejected" in [x["action"] for x in log]


def test_a_click_that_reached_nothing_says_so_and_the_next_change_waits(g) -> None:
    from streamlit.testing.v1 import AppTest

    def page() -> None:
        import streamlit as st

        from gaia.ui import screens as ui
        from gaia.ui.workbench import access_review

        ui._run().clear()
        access_review(st.session_state["the_model"], "k")

    job_scan(g)
    from gaia.ui import screens

    m = AppModel(g, SEC)
    at = AppTest.from_function(page, default_timeout=180)
    at.session_state["the_model"] = m
    at.session_state["k_pressed"] = ("gone", "Mask STATE")
    old, screens._model = screens._model, lambda: m
    try:
        at.run()
        assert not at.exception, at.exception
        assert "Nothing was saved for Mask STATE" in at.warning[0].value
        ok = next(b for b in at.button if b.label == "Approve and apply")
        ok.click().run()
        assert not at.exception, at.exception
        # the next one isn't under the pointer
        assert not any(b.label == "Approve and apply" for b in at.button)
        next(b for b in at.button if b.label == "Go to the next one").click().run()
        assert any(b.label == "Approve and apply" for b in at.button)
        assert any(
            "gaia_demo.policies" in x.value and "Don't delete that schema" in x.value for x in at.markdown
        )
    finally:
        screens._model = old


def test_ids_that_join_tables_get_a_code_and_names_say_when_gaia_is_unsure(g) -> None:
    job_scan(g)
    how = {
        c: json.loads(_row(g, "mask", c)["params_json"])["strategy"] for c in ("MBR_ID", "CUST_NO", "FST_NM")
    }
    assert how == {"MBR_ID": "hash", "CUST_NO": "hash", "FST_NM": "redact"}
    unsure = _row(g, "mask", "CUST_NM", "gaia_demo.erp.cust")
    assert unsure["confidence"] == gov.UNSURE and "isn't sure" in unsure["evidence_json"]
    assert "isn't sure" not in _row(g, "mask", "FST_NM")["evidence_json"]


def _look(g, columns: dict[str, str], current=None):
    st = gov.TableState(asset_id="shop.ops.things", columns=columns)
    stats = gov.ScanStats()
    current = {} if current is None else current
    gov._scan_table(g, st, gov.Sensitivity(g, describe=False), current, {}, stats, {})
    drafted = {
        r["column_name"]: r
        for r in g.store.select(
            gov.TABLE, {"asset_id": st.asset_id, "is_current": True, "status": "proposed"}
        )
    }
    return drafted, stats, current


def test_a_place_or_a_vehicle_is_masked_only_when_it_may_be_somebodys(g) -> None:
    place = {"site_id": "string", "city": "string", "latitude": "double", "vin": "string"}
    drafted, stats, _ = _look(g, place)
    assert not drafted and sum(stats.skipped.values()) == 3
    # beside a person's own details it is somebody's
    drafted, _, current = _look(g, {**place, "first_name": "string", "birth_date": "date"})
    assert {"city", "latitude", "vin", "first_name", "birth_date"} <= set(drafted)
    assert "isn't sure" not in drafted["city"]["evidence_json"]
    # beside an email address it might be: suggested, and Gaia says why it is unsure
    drafted, _, current = _look(g, {**place, "email": "string"}, current)
    assert (
        drafted["city"]["confidence"] == gov.UNSURE
        and "This table also has email" in drafted["city"]["evidence_json"]
    )
    # and what nothing speaks for any more is taken back
    drafted, _, _ = _look(g, place, current)
    assert not drafted


# --- live test round 2 (Dec 26) ---------------------------------------------------------------------------
def _page(g, m, step: int, **state):
    """The Governance page at one step, as this person sees it."""
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def page() -> None:
        import streamlit as st

        from gaia.ui import screens as ui

        ui._run().clear()
        ui.governance_screen()
        st.session_state["ran"] = True

    at = AppTest.from_function(page, default_timeout=180)
    at.session_state["wizard_governance"] = step
    for k, v in state.items():
        at.session_state[k] = v
    old, screens._model = screens._model, lambda: m
    try:
        at.run()
    finally:
        screens._model = old
    assert not at.exception, at.exception
    return at


def _words(at) -> str:
    return " ".join(str(x.value) for x in (*at.markdown, *at.caption)).replace("&#x27;", "'")


def _knows(monkeypatch, g, people: set[str], groups: dict[str, str]) -> None:
    """A workspace with these people, and these groups with their kind."""
    from types import SimpleNamespace as N

    def named(filter: str = "", attributes: str = "", count: int = 0) -> list[N]:
        want = filter.split('"')[1] if filter else None
        return [
            N(display_name=n, meta=N(resource_type=k), members=[])
            for n, k in groups.items()
            if want in (None, n)
        ]

    def users(filter: str, attributes: str) -> list[N]:
        return [N(user_name=x) for x in people if x == filter.split('"')[1]]

    monkeypatch.setitem(g.extras, "workspace", N(groups=N(list=named), users=N(list=users)))
    for k in ("known_principals", "workspace_groups", "account_groups", "group_members"):
        g.extras.pop(k, None)


def test_step_four_shows_a_removal_that_waits_to_be_applied(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    m.propose_control_removal(cid, "not needed")
    m.review.on_approved = None  # the job hasn't run yet
    m.review.approve("gov_control", cid, m.actor)
    gov_ = m.governance()
    assert len(gov_["applying"]) == len(gov_["in_place"]) == 1
    at = _page(g, m, 3)
    assert "Being removed" in _words(at) and [b.key for b in at.button].count(f"kept_{cid}") == 1


def test_a_mask_taken_off_is_listed_and_can_be_put_back(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    m.propose_control_removal(cid, "not needed")
    assert m.governance()["masked_since"] == 1  # a removal that waits takes nothing away
    m.approve("gov_control", cid)
    assert m.governance()["masked_since"] == 0  # the check never counted it
    at = _page(g, m, 3)
    assert any(b.key == f"off_{cid}" for b in at.button)
    assert "Taken off (1)" in [x.label for x in at.expander]
    back = m.propose_control_again(cid, "needed after all")
    assert (back["operation"], back["status"]) == ("apply", "proposed")
    m.approve("gov_control", cid)
    assert "c_eml" in _live(g).masks and m.governance()["masked_since"] == 1
    job_scan(g)  # counts it itself
    assert m.governance()["masked_since"] == 0
    m.propose_control_removal(cid, "again")
    m.approve("gov_control", cid)
    assert m.governance()["masked_since"] == -1


def test_the_first_step_never_suggests_a_name_databricks_does_not_know(g, monkeypatch) -> None:
    admin = g.admin_principal()
    m = AppModel(g, Actor(name=admin))
    g.store.insert("gaia_roles", [{"principal": "gone@x.example", "role": "security", "scope_pattern": "*"}])
    g.store.delete("gaia_roles", {"principal": "data-security", "role": "security"})
    _knows(monkeypatch, g, {admin}, {"local-team": "WorkspaceGroup", "hr": "Group"})
    g.cfg.governance.clear_groups = ["local-team"]
    ours = m.suggest_protection()
    assert "gone@x.example" not in ours["groups"] and ours["groups"] == [admin]
    who = m.steps("governance")[0]
    assert not who.done and who.status == "Check who sees real values"
    at = _page(g, m, 0)
    assert "gone@x.example" in _words(at) and "was not found as a person or group" in _words(at)
    approve = next(x for x in at.multiselect if x.key == "gw_approvers")
    assert approve.value == [admin] and "gone@x.example" not in approve.options
    assert "approves access changes instead, and filled that in" in _words(at)
    note = next(x for x in at.text_input if x.key == "gw_note")
    assert note.value == ""  # it was set up before
    clear = next(x for x in at.multiselect if x.key == "gw_clear")
    assert clear.value == [admin]
    assert m.access_groups() == ["hr"]
    # put right: ready again
    g.cfg.governance.clear_groups = ["hr"]
    g.store.delete("gaia_roles", {"principal": "gone@x.example", "role": "security"})
    assert m.steps("governance")[0].status == "Ready"


def test_every_step_says_the_same_about_who_sees_real_values(g, monkeypatch) -> None:
    admin = g.admin_principal()
    _knows(monkeypatch, g, {admin}, {"local-team": "WorkspaceGroup", "hr": "Group"})
    g.cfg.governance.clear_groups = ["local-team"]
    job_scan(g)
    m = AppModel(g, Actor(name=admin))
    truth = "People in local-team see"
    row = next(r for r in m.controls_to_approve() if r["title"] == "Mask C_EML")
    assert truth in row["summary"] and "local-team see real values" not in row["summary"]
    assert "local-team" not in row["sees"][0]["who"] and truth in row["sees"][1]["text"]
    c = m.item("gov_control", row["id"])["control"]
    assert c["summary"] == row["summary"] and c["sees"] == row["sees"] and c["evidence"]
    assert truth in m.who_really_sees(["local-team"])  # step 1 and the form
    form = _words(_page(g, m, 2))
    assert m.who_really_sees(["local-team"]) in form
    m.approve("gov_control", row["id"])
    kept = next(r for r in m.governance()["in_place"] if r["control_id"] == row["id"])
    assert kept["summary"] == row["summary"]
    with pytest.raises(ValueError, match="only in this workspace"):
        m.propose_control(
            "mask", CUST, {"column": "FST_NM", "strategy": "redact", "groups": ["local-team"]}, "why"
        )


def test_new_people_reach_the_waiting_masks_and_a_no_stays_a_no(g) -> None:
    job_scan(g)
    m = AppModel(g, SEC)
    m.reject("gov_control", _row(g, "mask", "FST_NM")["control_id"], "test data")
    g.cfg.governance.clear_groups = ["hr"]
    job_scan(g)
    assert json.loads(_row(g, "mask", "C_EML")["params_json"])["clear_groups"] == ["hr"]
    assert _row(g, "mask", "FST_NM")["status"] == "rejected"


def test_waiting_masks_follow_step_one_the_moment_it_is_saved(g) -> None:
    """No check has to run in between: what waits says and does what was chosen last, and is approved like that."""
    job_scan(g)
    admin = AppModel(g, Actor(name=g.admin_principal()))
    own = admin.propose_control(
        "mask", CUST, {"column": "LST_NM", "strategy": "redact", "groups": ["it"]}, "only these people"
    )
    admin.approve("gov_control", _row(g, "mask", "FST_NM")["control_id"])
    there = json.loads(_row(g, "mask", "FST_NM")["params_json"])
    ops, g.governance_ops = g.governance_ops, _OnlyWrites(g.governance_ops)  # the app can't read tables
    new = {"clear_groups": ["hr"], "policy_schema": "gaia_demo.elsewhere", "mask_styles": {"email": "redact"}}
    admin.save_settings("governance", new, "another team")
    g.governance_ops = ops
    row = _row(g, "mask", "C_EML")
    p = json.loads(row["params_json"])
    assert p["clear_groups"] == ["hr"] and p["function"].startswith("gaia_demo.elsewhere.")
    assert p["strategy"] == "redact" and row["proposed_by"] == gov.SCANNER
    sql = row["statements_json"]
    assert "is_account_group_member('hr')" in sql and "elsewhere" in sql and "member-care" not in sql
    assert "People in hr see real values" in admin._summary(row, [])
    kept = json.loads(items.get_current(g.store, "gov_control", own["control_id"])["params_json"])
    assert kept["clear_groups"] == ["it"] and kept["function"].startswith("gaia_demo.elsewhere.")
    # a mask that is on a table isn't touched: Gaia proposes that change at its next check
    assert json.loads(_row(g, "mask", "FST_NM")["params_json"]) == there
    admin.approve("gov_control", row["control_id"])
    assert _row(g, "mask", "C_EML")["status"] == "published"  # not back to review: the table is as it was
    assert "elsewhere" in _live(g).masks["c_eml"].function


def test_a_mask_that_says_something_old_is_never_approved(g) -> None:
    """Settings that changed another way, such as with a new install file, count as well."""
    job_scan(g)
    admin = AppModel(g, Actor(name=g.admin_principal()))
    cid = _row(g, "mask", "C_EML")["control_id"]
    g.cfg.governance.clear_groups = ["hr"]
    with pytest.raises(ValueError, match="Review it again"):
        admin.approve("gov_control", cid)
    assert "hr" in _row(g, "mask", "C_EML")["summary"] and "c_eml" not in _live(g).masks
    admin.approve("gov_control", cid)
    assert _row(g, "mask", "C_EML")["status"] == "published"


def test_a_request_not_checked_yet_follows_step_one_too(g) -> None:
    g.cfg.adapter = "databricks"
    asked = AppModel(g, ENGINEER).propose_control(
        "mask", CUST, {"column": "C_EML", "strategy": "redact"}, "x"
    )
    admin = AppModel(g, Actor(name=g.admin_principal()))
    where = {"clear_groups": ["hr"], "policy_schema": "gaia_demo.policies"}
    admin.save_settings("governance", where, "another team")
    row = items.get_current(g.store, "gov_control", asked["control_id"])
    assert json.loads(row["params_json"])["clear_groups"] == ["hr"] and gov.unchecked(row)
    job_apply(g)
    assert "is_account_group_member('hr')" in _row(g, "mask", "C_EML")["statements_json"]


class _OnlyWrites:
    """The platform as the app has it: it can word the SQL and nothing else."""

    def __init__(self, ops) -> None:
        self.statements = ops.statements


def test_a_change_a_person_asked_for_has_no_percentage(g) -> None:
    from gaia.ui import screens

    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    asked = m.propose_control("mask", CUST, {"column": "C_EML", "strategy": "redact"}, "why")
    chip = screens._sure_chip({**asked, "item_type": "gov_control"})
    assert "Asked for by a person" in chip and "confident" not in chip
    rows = {r["title"]: r for r in m.controls_to_approve()}
    assert rows["Mask C_EML"]["sure"] is None and rows["Mask FST_NM"]["sure"] > 0


def test_old_words_about_a_decision_do_not_hide_the_changes(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    assert "wiz_gov_said" in _page(g, m, 2, wiz_gov_said="Rejected: Mask LST_NM.").session_state
    assert "wiz_gov_said" not in _page(g, m, 3, wiz_gov_said="Rejected: Mask LST_NM.").session_state


def test_only_a_birth_date_warns_about_birth_years(g) -> None:
    drafted, _, _ = _look(g, {"first_name": "string", "birth_date": "date"})
    assert "birth year" in drafted["birth_date"]["impact_json"]
    st = gov.TableState(asset_id="shop.ops.things", columns={"JN_DT": "date"})
    joined = gov.impact(g, gov.mask(g, st.asset_id, "JN_DT", "year"), st)
    assert joined["warnings"] and not any("birth year" in w for w in joined["warnings"])


def test_a_customer_number_has_no_part_after_the_at(g) -> None:
    m = AppModel(g, SEC)
    assert "email_domain" in m.mask_ways(CUST, "C_EML")
    ways = m.mask_ways(CUST, "CUST_NO")
    assert "email_domain" not in ways and "redact" in ways


def test_what_is_left_alone_is_named(g) -> None:
    _, stats, _ = _look(g, {"site_id": "string", "city": "string"})
    ((why, names),) = stats.left.items()
    assert names == ["shop.ops.things.city"] and stats.skipped[why] == 1


def test_a_new_proposal_says_who_will_see_it_before_the_check_is_done(g, monkeypatch) -> None:
    g.cfg.adapter = "databricks"
    g.cfg.governance.clear_groups = ["admins"]  # a mask can't tell who is in it
    m = AppModel(g, Actor(name=g.admin_principal()))
    monkeypatch.setitem(g.extras, "gov_job_principal", "ana@x.example")
    r = m.propose_control("mask", CUST, {"column": "C_EML", "strategy": "redact"}, "why")
    assert gov.unchecked(r)
    c = m.item("gov_control", r["control_id"])["control"]
    assert c["summary"].startswith("ana@x.example sees real values. Everyone else sees")
    assert c["sees"][0]["who"] == "ana@x.example sees"
    assert m.governance()["waiting"][0]["summary"] == c["summary"]
    # nobody can say yet who runs the jobs
    monkeypatch.setattr(gov, "_job_principal", lambda g: "")
    c = m.item("gov_control", r["control_id"])["control"]
    assert "still checking who sees real values" in c["summary"]
    assert "Nobody" not in c["summary"] + str(c["sees"]) and c["sees"][1]["who"] == "Everyone else sees"


def test_proposals_go_to_someone_who_can_decide(g, monkeypatch) -> None:
    admin = g.admin_principal()
    m = AppModel(g, Actor(name=admin))
    g.store.delete("gaia_roles", {"role": "security"})
    g.store.insert("gaia_roles", [{"principal": "gone@x.example", "role": "security", "scope_pattern": "*"}])
    _knows(monkeypatch, g, {admin}, {"hr": "Group"})
    g.cfg.governance.clear_groups = ["hr"]
    find = _words(_page(g, m, 1))
    assert "wait for you under Review changes" in find and "gone@x.example" not in find
    assert "the changes wait for an admin" in _words(_page(g, m, 0))
    assert "gone@x.example" not in m.who_else_approves_access()


def test_the_numbers_of_the_last_check_add_up(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    m.reject("gov_control", _row(g, "mask", "FST_NM")["control_id"], "test data")
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)
    m.propose_control_removal(cid, "not needed")
    m.approve("gov_control", cid)
    stats = gov.scan(g)
    assert stats.unmasked_as["turned_down"] == 1 and stats.unmasked_as["taken_off"] == 1
    assert sum(stats.unmasked_as.values()) + stats.protected_columns == stats.sensitive_columns
    job_scan(g)
    said = _words(_page(g, m, 1))
    assert "1 removed again by people, 1 turned down" in said


def test_after_a_no_the_page_says_where_the_change_is(g) -> None:
    job_scan(g)
    m = AppModel(g, Actor(name=g.admin_principal()))
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.reject("gov_control", _row(g, "mask", "FST_NM")["control_id"], "no")
    assert "Turned down" in m.where_rejected(_row(g, "mask", "FST_NM")["control_id"], "Mask FST_NM")
    m.approve("gov_control", cid)
    m.propose_control_removal(cid, "not needed")
    m.reject("gov_control", cid, "keep it")
    assert "under Kept in place in step 4" in m.where_rejected(cid, "Mask C_EML")
    m.propose_control_removal(cid, "not needed")
    m.approve("gov_control", cid)
    m.propose_control_again(cid, "again")
    m.reject("gov_control", cid, "no")
    assert "Taken off in step 4" in m.where_rejected(cid, "Mask C_EML")


def test_old_warnings_are_shown_in_plain_words(g) -> None:
    job_scan(g)
    row = _row(g, "mask", "C_EML")
    old = {"warnings": ["Time travel, clones and Delta Sharing stop working on the table.", "Another."]}
    assert gov.warnings_of({**row, "impact_json": json.dumps(old)}) == [gov.STOPS, "Another."]
    m = AppModel(g, SEC)
    assert gov.STOPS in m.item("gov_control", row["control_id"])["control"]["impact"]["warnings"]


def test_what_every_change_says_is_said_once() -> None:
    from gaia.ui.workbench import _same_ending

    a, b, tail = (
        "Everyone else sees [hidden].",
        "Everyone else sees an empty value.",
        "People in admins do too.",
    )
    assert _same_ending([f"{a} {tail}", f"{b} {tail}"]) == ([a, b], tail)
    assert _same_ending([a, a]) == ([a, a], "") and _same_ending([f"{a} {tail}"]) == ([f"{a} {tail}"], "")


def test_a_person_taken_out_of_who_sees_real_values_is_followed_at_once(g) -> None:
    """The masks in place still name them until each change is approved, and the page says so."""
    admin = AppModel(g, Actor(name=g.admin_principal()))
    both = {"clear_groups": ["member-care", "pat@crunchyfit.example"], "policy_schema": "gaia_demo.policies"}
    admin.save_settings("governance", both, "start")
    job_scan(g)
    cid = _row(g, "mask", "C_EML")["control_id"]
    admin.approve("gov_control", cid)
    chosen = admin.propose_control(
        "mask",
        CUST,
        {"column": "LST_NM", "strategy": "redact", "groups": ["pat@crunchyfit.example"]},
        "asked",
    )["control_id"]
    admin.approve("gov_control", chosen)
    assert admin.still_sees()["old"] == [] and admin.named_in_masks("pat@crunchyfit.example") == 2
    before = _live(g).masks["c_eml"].body
    assert "pat@crunchyfit.example" in str(before)

    admin.save_settings("governance", {"clear_groups": ["member-care"]}, "pat moved on")
    row = _row(g, "mask", "C_EML")
    assert row["status"] == "proposed" and "pat@crunchyfit.example" not in row["statements_json"]
    assert any(
        "pat@crunchyfit.example still sees real values here" in x for x in json.loads(row["evidence_json"])
    )
    assert _live(g).masks["c_eml"].body == before  # nothing applies without approval
    said = admin.still_sees()
    assert said["old"] == [
        {"who": ["pat@crunchyfit.example"], "asset": CUST, "column": "C_EML", "waits": True}
    ]
    assert [x["column"] for x in said["chosen"]] == ["LST_NM"]  # chosen for that column: it stays

    n = _row(g, "mask", "C_EML")["version"]
    admin.save_settings("governance", {"broad_groups": ["everybody"]}, "something else")
    assert _row(g, "mask", "C_EML")["version"] == n
    admin.approve("gov_control", cid)
    assert "pat@crunchyfit.example" not in str(_live(g).masks["c_eml"].body)
    assert admin.still_sees()["old"] == []


def test_a_change_made_outside_gaia_is_said_in_words(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    job_scan(g)
    cid = _row(g, "mask", "C_EML")["control_id"]
    admin.approve("gov_control", cid)
    g.governance_ops.platform.set_governance(CUST, {"masks": {}}, actor="someone")
    job_scan(g)
    said = json.loads(_row(g, "mask", "C_EML")["evidence_json"])
    assert "Now: C_EML has no mask, so everyone who can read the table sees its values." in said
    assert not any("{" in x for x in said)
    assert any("undone outside Gaia" in t["title"] for t in admin.needs_you(admin.command()))


def test_taking_a_mask_off_shows_what_gaia_knows_beside_the_reason(g) -> None:
    from gaia.ui import asks

    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    assert "People may see less" in asks.ask_for("gov_control", _row(g, "mask", "C_EML")).approve
    m.approve("gov_control", cid)
    assert m.item("gov_control", cid)["control"]["impact"]["warnings"] == [
        w for w in m.item("gov_control", cid)["control"]["impact"]["warnings"] if "recommends" not in w
    ]
    AppModel(g, ENGINEER).propose_control_removal(cid, "a test")
    row = _row(g, "mask", "C_EML")
    said = m.item("gov_control", cid)["control"]["impact"]
    assert said["warnings"][0].startswith(
        "This column holds email addresses. Gaia recommends keeping the mask"
    )
    assert "days" in said
    ask = asks.ask_for("gov_control", row)
    assert "see the real values again" in ask.question and "stays in place" in ask.reject
    assert "see less" not in ask.approve
    assert "recommends keeping the mask" in _words(_page(g, m, 2))


def test_a_mask_in_place_says_so_where_its_removal_is_asked_for(g) -> None:
    from streamlit.testing.v1 import AppTest

    job_scan(g)
    m = AppModel(g, SEC)
    cid = _row(g, "mask", "C_EML")["control_id"]
    m.approve("gov_control", cid)

    def page() -> None:
        import streamlit as st

        from gaia.ui import screens as ui

        ss = st.session_state
        d = ss["m"].item("gov_control", ss["cid"])
        ui._decided_control(ss["m"], ss["cid"], d["row"], d["control"])

    at = AppTest.from_function(page, default_timeout=60)
    at.session_state["m"], at.session_state["cid"] = m, cid
    at.run()
    assert not at.exception, at.exception
    assert "The mask is in place now. It stays until somebody approves taking it off" in _words(at)
    assert "Nothing changes yet" not in _words(at)
