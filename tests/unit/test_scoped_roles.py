"""A role given for some tables stays on those tables: it opens no setting, role, masking switch or audit
tool, and no quality work on other tables."""

from __future__ import annotations

from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Role
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items, roles
from gaia.services.review import PermissionDenied, ReviewService

LEAD = Actor(name="lead@x")  # admin of the POS tables only
POS_ENG = Actor(name="pos-eng@x")  # engineer of the POS tables only
MSTR = "gaia_demo.crm.mbr_mstr"
POS = "gaia_demo.pos.pos_txn"


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    for who, role in ((LEAD, "admin"), (POS_ENG, "engineer")):
        roles.grant(gg.store, who.name, role, "gaia_demo.pos.*", actor="installer@x", reason="POS team")
    return gg


def _denied(store: Any, action: str) -> list[dict[str, Any]]:
    return store.select("gaia_audit_log", {"action": f"denied:{action}"})


@pytest.mark.parametrize(
    ("scope", "whole"),
    [
        ("*", True),
        ("", True),
        (None, True),
        ("*.*", True),
        ("*.*.*", True),
        ("**", True),
        (" * ", True),
        ("gaia_demo.*", False),
        ("*.pos.*", False),
        ("*.*.*.*", False),
        ("*.", False),
        (".", False),
        ("?", False),
        ("[a-z]*", False),
    ],
)
def test_everywhere(scope: Any, whole: bool) -> None:
    assert roles.everywhere(scope) is whole


def test_global_roles_leave_out_scoped_grants_and_stewards(g) -> None:
    rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
    assert rv.roles_for(LEAD, None) == {Role.ADMIN} and rv.global_roles(LEAD) == set()
    assert rv.roles_for(LEAD, POS) == {Role.ADMIN} and rv.roles_for(LEAD, MSTR) == set()
    full = Actor(name=g.admin_principal())
    assert Role.ADMIN in rv.global_roles(full)
    steward = Actor(name="priya@x", groups=["crm-stewards@crunchyfit.example"])
    assert Role.OWNER in rv.roles_for(steward, None) and Role.OWNER not in rv.global_roles(steward)


def test_auditor_still_overrides(g) -> None:
    roles.grant(g.store, "aud@x", "auditor", "*", actor="installer@x", reason="yearly audit")
    assert ReviewService(g.store).global_roles(Actor(name="aud@x")) == {Role.AUDITOR}


def test_scoped_admin_is_not_an_admin_of_gaia(g) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, LEAD, session_id="s")
    assert not m.is_admin() and not m.can_audit()
    assert "Settings" not in m.screens() and "Audit" not in m.screens()
    with pytest.raises(PermissionError, match="only admins"):
        m.settings()
    with pytest.raises(PermissionError, match="only admins change roles"):
        m.add_role("friend@x", "admin", "*", "because")
    with pytest.raises(PermissionError, match="only admins"):
        m.approval_exceptions()
    assert not g.store.select("gaia_roles", {"principal": "friend@x"})
    assert _denied(g.store, "settings") and _denied(g.store, "grant_role")
    assert _denied(g.store, "approval_exceptions")

    full = AppModel(g, Actor(name=g.admin_principal()), session_id="s")
    assert full.is_admin() and full.can_audit() and "Settings" in full.screens()


def test_scoped_admin_cannot_accept_audit_findings(g) -> None:
    assert LEAD.name not in audit_chain.admin_principals(g.store)
    assert g.admin_principal().lower() in audit_chain.admin_principals(g.store)


def test_scoped_admin_cannot_use_the_audit_cli(g) -> None:
    from gaia import cli

    with pytest.raises(PermissionError):
        cli._require_auditor(g, LEAD, action="audit_verify", entity_id="verify")
    cli._require_auditor(g, Actor(name=g.admin_principal()), action="audit_verify", entity_id="verify")


def test_quality_work_needs_the_role_on_that_table(g) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, POS_ENG, session_id="s")
    rule = "asset: {a}\nrules:\n  - {{id: zip_filled, type: not_null, column: ZIP, severity: warn}}\n"
    with pytest.raises(PermissionError, match="doesn't cover gaia_demo"):
        m.import_rules(rule.format(a=MSTR))
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.draft_rule(MSTR, "ZIP is never empty")
    (row, *_) = _denied(g.store, "import_rules")
    assert row["entity_type"] == "asset" and row["entity_id"] == MSTR
    assert _denied(g.store, "draft_rule")
    assert not g.store.select("gaia_dq_rules")

    g.store.insert(
        "gaia_dq_incidents",
        [
            items.existing(
                g.store, "gaia_dq_incidents", {"incident_id": "i1", "asset_id": MSTR, "status": "open"}
            )
        ],
    )
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.assign_incident("i1", "someone@x")
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.set_incident("i1", "resolved", "done")
    assert g.store.select("gaia_dq_incidents", {"incident_id": "i1"})[0]["status"] == "open"


def test_reassign_needs_the_role_on_the_items_table(g) -> None:
    rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
    crm = proposed_meaning(g.store, asset=MSTR, col="ZIP")
    pos = proposed_meaning(g.store, asset=POS, col="AMT")
    with pytest.raises(PermissionDenied):
        rv.reassign("column_meaning", crm["meaning_id"], POS_ENG, assigned_to="pal@x", role=Role.OWNER)
    assert rv.get("column_meaning", crm["meaning_id"])["assigned_to"] != "pal@x"
    out = rv.reassign("column_meaning", pos["meaning_id"], POS_ENG, assigned_to="pal@x", role=Role.OWNER)
    assert out["assigned_to"] == "pal@x"


TARGET = "target: {t}\ntarget_schema: gaia_demo.gold\ncolumns:\n  - {{name: id, type: string, business_key: true}}\n"


def _project(store: Any, pid: str, sources: list[str]) -> None:
    from gaia.adapters.base import Row

    row: Row = {
        "project_id": pid,
        "name": pid,
        "target_model_yaml": TARGET.format(t=pid),
        "sources_json": items.dumps(sources),
        "created_by": "x@x",
        "created_at": items.now(),
        "status": "active",
        "version": 1,
    }
    store.insert("gaia_map_projects", [items.existing(store, "gaia_map_projects", row)])


@pytest.fixture()
def work(g) -> Any:
    """Mapping and pipelines on, with one mapping of the POS team and one that also reads CRM."""
    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    g.started = []
    g.runtime.trigger_job = lambda job, params=None: g.started.append((job, params)) or "run-1"
    _project(g.store, "ours", [POS])
    _project(g.store, "both", [POS, MSTR])
    for pid, of in (("pl:ours", ["ours"]), ("pl:both", ["ours", "both"])):
        row = {"pipeline_id": pid, "name": pid, "subject_area": pid, "project_ids_json": items.dumps(of)}
        row |= {"is_current": True, "version": 1, "status": "approved"}
        g.store.insert("gaia_pipelines", [items.existing(g.store, "gaia_pipelines", row)])
    for a in (POS, MSTR):
        row = {"asset_id": a, "in_scope": True}
        g.store.insert("gaia_assets", [items.existing(g.store, "gaia_assets", row)])
    return g


@pytest.mark.parametrize("who", [POS_ENG, LEAD])
def test_a_role_for_some_tables_stops_at_their_mappings_and_pipelines(work, who) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(work, who, session_id="s")
    assert m.role_tables() == ["gaia_demo.pos.*"]
    for no in (
        lambda: m.set_project_archived("both", True),
        lambda: m.add_row_filter("both", POS, "1 = 1", "all"),
        lambda: m.settle_condition("both", "x"),
        lambda: m.generate_code("both"),
        lambda: m.request_pipeline_action("pl:both", "unpause"),
        lambda: m.request_pipeline_action("pl:both", "full_refresh", {"datasets": ["x"]}),
        lambda: m.start_pipeline_job("gaia-pipe-deploy", pid="pl:both"),
        lambda: m.delete_set_aside(pid="pl:both", before="2026-01-01"),
        lambda: m.create_mapping_project("New", TARGET.format(t="t"), [POS, MSTR]),
    ):
        with pytest.raises(PermissionError, match=r"gaia_demo\.pos\.\* only.*also uses gaia_demo\.crm"):
            no()
    with pytest.raises(PermissionError, match=r"lands in main\.raw"):
        m.draft_system({"name": "Zed", "lands_in": "main.raw"})
    with pytest.raises(PermissionError, match="tables this pipeline uses are unknown"):
        m.request_pipeline_action("pl:gone", "unpause")
    assert (
        not work.started
        and work.store.select("gaia_map_projects", {"project_id": "both"})[0]["status"] == "active"
    )
    # their own go on as before
    m.set_project_archived("ours", True)
    m.generate_code("ours")
    m.request_pipeline_action("pl:ours", "unpause")
    assert [x[0] for x in work.started] == ["gaia-map-codegen", "gaia-pipe-act"]


def test_a_role_on_the_new_table_covers_its_mapping(work) -> None:
    from gaia.ui.model import AppModel

    gold = Actor(name="gold@x")
    roles.grant(work.store, gold.name, "engineer", "gaia_demo.gold.*", actor="installer@x", reason="gold")
    AppModel(work, gold, session_id="s").generate_code("both")
    assert work.started == [("gaia-map-codegen", {"project": "both"})]


def test_a_job_started_with_a_role_for_some_tables_works_on_those(work) -> None:
    from gaia.ui.model import PUBLISH_JOB, AppModel

    m = AppModel(work, POS_ENG, session_id="s")
    m.start_job("gaia-core-infer-meanings")
    assert work.started.pop() == ("gaia-core-infer-meanings", {"asset": POS})
    with pytest.raises(PermissionError, match=r"also uses gaia_demo\.crm\.mbr_mstr"):
        m.run_for_table("gaia-core-infer-meanings", MSTR)
    for job in ("gaia-core-discover", "gaia-core-drift", "gaia-map-propose", "gaia-pipe-draft"):
        assert not m.may_start(job)
        with pytest.raises(PermissionError, match="looks at every table"):
            m.start_job(job)
    assert m.start_due_drafts() == [] and not work.started
    assert m.may_start(PUBLISH_JOB) and m.start_job(PUBLISH_JOB)  # writes what people approved, nothing else
    with pytest.raises(PermissionError, match="runs you started yourself"):
        m.cancel_job("gaia-core-discover")
    full = AppModel(work, Actor(name=work.admin_principal()), session_id="s")
    assert full.role_tables() == [] and full.may_start("gaia-core-discover")
    full.start_job("gaia-core-discover")
    assert work.started[-1] == ("gaia-core-discover", None)


def test_only_an_owner_of_its_tables_accepts_losing_a_pipelines_history(work) -> None:
    from gaia.ui.model import AppModel

    for who, scope in (("crm@x", "gaia_demo.crm.*"), ("erp@x", "gaia_demo.erp.*")):
        roles.grant(work.store, who, "owner", scope, actor="installer@x", reason="owns it")
    with pytest.raises(PermissionError, match="own none of the tables"):
        AppModel(work, Actor(name="erp@x"), session_id="s").approve_refresh_history("pl:both", ["x"])
    AppModel(work, Actor(name="crm@x"), session_id="s").approve_refresh_history("pl:both", ["x"])


def test_a_viewer_writes_nothing(work) -> None:
    """The writes no screen offers a Viewer, asked for directly: words, KPIs, rules, mappings, pipelines, jobs."""
    from gaia.ui.model import AppModel

    job_setup(work, "semantics")
    for name, role in (("vera@x", "viewer"), ("sam@x", "security"), ("dan@x", "data_viewer")):
        roles.grant(work.store, name, role, "*", actor="installer@x", reason="reads")
    for name in ("vera@x", "sam@x", "dan@x", "nobody@x"):
        m = AppModel(work, Actor(name=name), session_id="s")
        for no in (
            lambda m=m: m.save_term("member", "somebody who pays"),
            lambda m=m: m.import_glossary("term,definition\na,b\n"),
            lambda m=m: m.delete_term("member"),
            lambda m=m: m.define_kpi("Rows", POS, "COUNT(1)", "How many", []),
            lambda m=m: m.draft_kpi("Rows", POS, "how many"),
            lambda m=m: m.write_rule(POS, "not_null", "ID", {}, "warn", "x"),
            lambda m=m: m.draft_rule(POS, "never empty"),
            lambda m=m: m.write_description(POS, "Tickets"),
            lambda m=m: m.set_project_archived("ours", True),
            lambda m=m: m.request_pipeline_action("pl:ours", "unpause"),
            lambda m=m: m.start_job("gaia-core-discover"),
        ):
            with pytest.raises(PermissionError):
                no()
    assert not work.started and not work.store.select("gaia_glossary_terms")


def test_who_can_answer_a_question(work) -> None:
    from gaia.ui.model import AppModel

    for name, role in (("vera@x", "viewer"), ("aud@x", "auditor")):
        roles.grant(work.store, name, role, "*", actor="installer@x", reason="reads")
    m = AppModel(work, Actor(name=work.admin_principal()), session_id="s")
    who = m.answerers()
    assert "vera@x" in who and POS_ENG.name in who
    assert "aud@x" not in who and m.actor.name not in who
    assert not m.can_answer("aud@x") and not m.shut_out("aud@x") and not m.can_answer("nobody@x")


def _rows(monkeypatch: Any, row: dict[str, Any]) -> None:
    from gaia.services import leftout

    monkeypatch.setattr(leftout, "look", lambda g, part: (1, [dict(row)]))


def test_rows_of_a_new_table_need_the_role_on_everything_it_is_made_of(work, monkeypatch) -> None:
    from gaia.services.leftout import CantShow, Part
    from gaia.ui.model import AppModel

    for who, role, scope in (
        ("sees@x", "data_viewer", "*"),
        ("gold@x", "data_viewer", "gaia_demo.gold.*"),
        ("erp@x", "data_viewer", "gaia_demo.erp.*"),
    ):
        roles.grant(work.store, who, role, scope, actor="installer@x", reason="reads")
    _rows(monkeypatch, {"id": "1", "_gaia_failed_rules": "x"})
    of_both = Part("Rows gone", "SELECT 1", None, "both")
    aside = Part("Rows set aside", "SELECT 1")
    beside = Part("Rows of pos_txn", "SELECT 1", POS, beside=(("tier", MSTR, "TIER"),))
    asks = [
        (of_both, "pipeline", "pl:both"),
        (of_both, "map_artifact", "a1"),
        (of_both, "pipeline_expectation", "c1"),
        (aside, "pipeline", "pl:both"),
        (aside, "pipeline", "pl:gone"),
        (beside, "map_filter", "f1"),
    ]

    def seen(who: str) -> list[bool]:
        m, out = AppModel(work, Actor(name=who), session_id="s"), []
        for ask in asks:
            try:
                out.append(bool(m._left_out(*ask).rows))
            except CantShow as e:
                assert "you may not see them" in str(e)
                out.append(False)
        return out

    assert seen(work.admin_principal()) == seen("sees@x") == [True] * 6
    assert seen(POS_ENG.name) == seen("erp@x") == [False] * 6
    # a role on the tables filled covers the rows in them, as it does for the work on them
    assert seen("gold@x") == [True, True, True, True, False, False]
    m = AppModel(work, POS_ENG, session_id="s")
    assert m._left_out(Part("Rows set aside", "SELECT 1"), "pipeline", "pl:ours").rows
    # a mapping the pipeline no longer loads can still have rows in its tables
    row = work.store.select("gaia_pipelines", {"pipeline_id": "pl:both"})[0]
    work.store.update("gaia_pipelines", {"is_current": False}, {"pipeline_id": "pl:both"})
    new = {**row, "version": 2, "is_current": True, "project_ids_json": items.dumps(["ours"])}
    work.store.insert("gaia_pipelines", [new])
    with pytest.raises(CantShow):
        m._left_out(aside, "pipeline", "pl:both")


def test_rows_of_a_new_table_stay_masked_when_its_mapping_changed(work, monkeypatch) -> None:
    from gaia.services.leftout import Part
    from gaia.ui.model import AppModel

    def meaning(n: int, asset: str, col: str, pii: str) -> dict[str, Any]:
        row = {"meaning_id": f"m{n}", "version": 1, "is_current": True, "asset_id": asset, "column_name": col}
        row |= {"business_name": col, "pii": pii, "status": "approved", "semantic_type": "other"}
        return items.existing(work.store, "gaia_column_meanings", row)

    def mapping(v: int, now: bool, col: str, ref: str, status: str = "approved") -> dict[str, Any]:
        row = {"mapping_id": f"both:{col}", "version": v, "is_current": now, "project_id": "both"}
        row |= {"target_column": col, "transform_type": "direct", "source_refs_json": items.dumps([ref])}
        row |= {"transform_expr": ref.rsplit(".", 1)[1], "status": status}
        row |= {"reviewed_at": items.now() if status != "proposed" else None}
        return items.existing(work.store, "gaia_mappings", row)

    work.store.insert(
        "gaia_column_meanings", [meaning(1, MSTR, "REF_TXT", "likely"), meaning(2, POS, "KIND", "none")]
    )
    work.store.insert(
        "gaia_mappings",
        [
            mapping(1, False, "remark", f"{MSTR}.REF_TXT"),
            mapping(2, True, "remark", f"{POS}.KIND"),
            mapping(1, False, "kind", f"{MSTR}.REF_TXT", "rejected"),
            mapping(2, True, "kind", f"{POS}.KIND"),
        ],
    )
    _rows(monkeypatch, {"remark": "Anna Berg called", "kind": "SALE", "old_col": "Anna", "_gaia_x": "seen"})
    m = AppModel(work, Actor(name=work.admin_principal()), session_id="s")
    for part, kind, iid in (
        (Part("Rows gone", "SELECT 1", None, "both"), "pipeline", "pl:both"),
        (Part("Rows that fail", "SELECT 1", None, "both"), "pipeline_expectation", "c1"),
        (Part("Rows set aside", "SELECT 1"), "pipeline", "pl:both"),
    ):
        (row,) = m._left_out(part, kind, iid).rows
        assert "Anna" not in str(row)  # the version before read a personal column; nobody knows old_col
        assert row["kind"] == "SALE" and row["_gaia_x"] == "seen"


def test_joins_and_filters_of_a_mapping_need_the_role_on_its_tables(work, monkeypatch) -> None:
    from gaia.services.mapping import filters, joins
    from gaia.ui.model import AppModel

    did: list[str] = []
    monkeypatch.setattr(joins, "add_join", lambda g, p, *a: did.append(p.project_id) or {})
    monkeypatch.setattr(filters, "set_no_match", lambda g, p, *a: did.append(p.project_id) or {})
    for pid in ("ours", "both"):
        row = {"filter_id": f"f:{pid}", "project_id": pid, "asset_id": POS, "filter_sql": "1 = 1"}
        row |= {"version": 1, "is_current": True, "status": "proposed"}
        work.store.insert("gaia_map_filters", [items.existing(work.store, "gaia_map_filters", row)])
    m = AppModel(work, POS_ENG, session_id="s")
    for no in (
        lambda: m.add_join("both", POS, MSTR, [("ID", "ID")]),
        lambda: m.set_no_match("f:both", True),
    ):
        with pytest.raises(PermissionError, match=r"gaia_demo\.pos\.\* only.*also uses gaia_demo\.crm"):
            no()
    assert did == []
    m.add_join("ours", POS, POS, [("ID", "ID")])
    m.set_no_match("f:ours", True)
    assert did == ["ours", "ours"]


def test_another_role_for_some_tables_takes_nothing_from_security(work) -> None:
    from gaia.ui.model import AppModel

    job_setup(work, "governance")
    sam = Actor(name="sam@x")
    roles.grant(work.store, sam.name, "security", "*", actor="installer@x", reason="security")
    roles.grant(work.store, sam.name, "engineer", "gaia_demo.pos.*", actor="installer@x", reason="POS")
    m = AppModel(work, sam, session_id="s")
    assert m.may_start("gaia-gov-scan") and m.start_job("gaia-gov-scan")
    assert work.started == [("gaia-gov-scan", None)]
    assert not m.may_start("gaia-core-discover")
    assert not AppModel(work, POS_ENG, session_id="s").may_start("gaia-gov-scan")


def test_undo_puts_back_a_kpi_without_a_unit_or_a_meaning(work, monkeypatch) -> None:
    import gaia.services.semantics.decide as decide
    from gaia.ui.model import AppModel

    job_setup(work, "semantics")
    monkeypatch.setattr(decide, "check_measure", lambda g, a, sql: sql)
    monkeypatch.setattr(decide, "checked_formula", lambda g, a, sql: sql)
    monkeypatch.setattr(decide, "clean_dimensions", lambda g, a, dims: [])
    monkeypatch.setattr(decide, "_as_published", lambda g, rv, new: new)
    admin = Actor(name=work.admin_principal())
    row = {"kpi_id": "k1", "name": "Total", "source_asset": POS, "expression_sql": "SUM(AMT)", "unit": None}
    row |= {"dimensions_json": "[]", "business_definition": "", "status": "approved", "reviewer": admin.name}
    row |= {"proposed_by": "user:x", "proposed_at": items.now(), "reviewed_at": items.now()}
    row |= {"confidence": 1.0, "evidence_json": "[]"}
    row = items.existing(work.store, "gaia_kpis", row)
    items.add_version(work.store, "kpi", None, row, actor="x", actor_type="user", action="add")
    m = AppModel(work, admin, session_id="s")
    for edits in (
        {"unit": "EUR", "business_definition": "wrong"},
        {"expression_sql": "COUNT(*)", "unit": "x"},
    ):
        saved = m.change_item("kpi", "k1", edits)
        back = m.undo_kpi_change("k1", int(saved["version"]))
        assert back["expression_sql"] == "SUM(AMT)" and back["status"] == "approved"
        assert back["unit"] is None and not back["business_definition"]
