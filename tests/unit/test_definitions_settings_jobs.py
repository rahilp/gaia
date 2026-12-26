"""What the live test of Definitions, Settings, Jobs, Audit and search found: which tables are in, editing a rule that
waits, staying on it, finding a rejected one again, runs that ended, and lists that only pick what they show."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia
from streamlit.testing.v1 import AppTest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef, Scope
from gaia.domain.business_rules import BusinessRule, RuleInput
from gaia.domain.pipelines import Dataset, Expectation, PipelineSpec
from gaia.jobs.core import job_setup
from gaia.services import business_rules, items, job_state, search
from gaia.services.made_tables import made_tables
from gaia.ui import screens
from gaia.ui.model import AppModel, plain_scope

ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])
STATUS = "gaia_demo.crm.mbr_mstr.MBR_STS_CD"


class Collector:
    def __init__(self, *tables: str) -> None:
        self.tables = list(tables)

    def list_assets(self, scope: Scope) -> list[AssetRef]:
        return [AssetRef.parse(t) for t in self.tables if scope.matches(t)]


@pytest.fixture()
def g(store: Any) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    # a rule's formula is tried on the table before it is approved
    ran = [{"n": 10, "v": 4} | {f"{k}{i}": 0 for k in "pb" for i in range(4)}]
    gg.engine = SimpleNamespace(table_name=lambda ref: ref.asset_id, sql=lambda q: ran)
    return gg


# Which tables are in ----------------------------------------------------------------------------------------
OWN = [
    f"shop.{sch}.{t}"
    for sch in ("curated_dev", "curated_prod")
    for t in ("month_sales", "month_sales_key_check", "month_sales_quarantine")
]
BUILT = ["other.curated.month_sales", "other.curated.stores_matches"]
RAW = ["shop.raw.orders", "shop.raw.returns"]


@pytest.fixture()
def built(g: Any) -> Any:
    """Two tables Gaia built in a schema no pattern names, and a pipeline that writes copies of one."""
    now = items.now()
    g.store.insert(
        "gaia_map_artifacts",
        [
            {
                "artifact_id": "a",
                "target_object": BUILT[0],
                "status": "published",
                "version": 1,
                "is_current": True,
                "published_at": now,
            },
            {  # a draft that was never built
                "artifact_id": "b",
                "target_object": "other.curated.draft",
                "status": "proposed",
                "version": 1,
                "is_current": True,
            },
        ],
    )
    g.store.insert(
        "gaia_match_sets",
        [
            {
                "set_id": "s",
                "target_object": BUILT[1],
                "status": "approved",
                "version": 1,
                "is_current": True,
                "written_at": now,
            }
        ],
    )
    spec = PipelineSpec(
        pipeline_id="pl:shop",
        name="shop",
        subject_area="shop",
        catalog="shop",
        schema="curated_dev",
        datasets=[
            Dataset(name="stg", layer="staging", kind="temp_view", sql="SELECT 1"),
            Dataset(
                name="month_sales",
                layer="silver",
                kind="materialized_view",
                target=BUILT[0],
                expectations=[Expectation(name="x", expr="1=1", action="quarantine")],
            ),
            Dataset(name="month_sales_key_check", layer="validation", kind="materialized_view"),
            Dataset(name="landed", layer="bronze", kind="files"),
        ],
    )
    g.store.insert(
        "gaia_pipelines",
        [
            {
                "pipeline_id": "pl:shop",
                "spec_json": spec.model_dump_json(by_alias=True),
                "version": 1,
                "is_current": True,
                "status": "approved",
            }
        ],
    )
    g.cfg.pipelines.dev_schema = "shop.curated_dev"
    g.cfg.pipelines.prod_schema = "shop.curated_prod"
    g.cfg.scope.include, g.cfg.scope.exclude = ["shop.*.*"], []
    g.collector = Collector(*RAW, *OWN, *BUILT, "shop.curated_dev.landed", "other.curated.draft")
    return g


def test_built_tables_stay_in_and_what_pipelines_write_beside_them_stays_out(built: Any) -> None:
    got = {a.asset_id for a in made_tables(built).list(built, built.cfg.scope)}
    assert got == {*RAW, *BUILT, "shop.curated_dev.landed"}  # files loaded for people are data


def test_a_copy_comes_in_by_its_full_name_and_left_out_wins(built: Any) -> None:
    made = made_tables(built)
    named = Scope(include=["shop.*", OWN[0]])
    assert made.takes_in(named, OWN[0]) and not made.takes_in(named, OWN[1])
    assert not made.takes_in(Scope(include=["shop.*"], exclude=[BUILT[0]]), BUILT[0])


def _in_use(g: Any, *tables: str) -> None:
    g.store.insert("gaia_assets", [{"asset_id": t, "in_scope": True} for t in tables])


def test_the_preview_names_what_really_comes_in_and_drops_out(built: Any) -> None:
    m = AppModel(built, ADMIN)
    _in_use(built, *RAW, BUILT[0], OWN[0])
    built.collector.tables.append("extra.x.one")
    p = m.scope_preview(["shop.*", "extra.x.one"], [])
    assert p["added"] == ["extra.x.one", BUILT[1], "shop.curated_dev.landed"]
    assert p["anyway"] == [BUILT[1], "shop.curated_dev.landed"]
    assert p["dropped"] == [OWN[0]]  # a pipeline's copy that had come in: said by name, not "0"


def test_the_same_choice_saves_nothing_and_a_pattern_keeps_its_spelling(built: Any) -> None:
    m = AppModel(built, ADMIN)
    m.save_scope(["shop.*"], [])
    assert m.settings_history("scope") == [] and built.cfg.scope.include == ["shop.*.*"]
    m.save_scope(["shop.*", "extra.x.one"], [])
    assert built.cfg.scope.include == ["shop.*.*", "extra.x.one"]
    assert plain_scope(["A.*.*"]) == plain_scope(["a.*"])


def test_the_picker_offers_no_copies(built: Any) -> None:
    m = AppModel(built, ADMIN)
    tree = m.scope_catalog()["tree"]
    assert "curated_prod" not in tree["shop"] and tree["shop"]["curated_dev"] == ["landed"]
    assert m.built_tables() == sorted(BUILT)


def _show(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


def _page(g: Any, monkeypatch: Any, name: str, **state: Any) -> AppTest:
    monkeypatch.setattr(screens, "_gaia", lambda: g)
    at = AppTest.from_function(_show, args=(name,), default_timeout=60)
    at.session_state["act_as"] = ADMIN.name
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception, at.exception
    return at


def test_ticking_and_unticking_changes_nothing(built: Any, monkeypatch: Any) -> None:
    built.cfg.scope.include = ["shop.raw.orders"]
    at = _page(built, monkeypatch, "Settings", set_page="tables")
    built_row = f"sc_one_{BUILT[0]}"
    assert at.checkbox(key=built_row).value is True  # in without a pattern
    for key in ("sc_cat_shop", "sc_one_shop.raw.returns", built_row):
        at.checkbox(key=key).set_value(not at.checkbox(key=key).value).run()
        assert any("coming in" in x.label for x in at.metric), key
        at.checkbox(key=key).set_value(not at.checkbox(key=key).value).run()
        assert not at.exception, at.exception
        assert not at.metric, key  # nothing to save
        assert at.session_state["scope_sel"] == {"shop.raw.orders"}


# Business rules ---------------------------------------------------------------------------------------------
def _rule(g: Any, name: str = "Active member") -> str:
    rule = BusinessRule(
        name=name,
        statement="Members with status A count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A')",
        inputs=[RuleInput(name="status", term="Member status", column=STATUS)],
    )
    return str(business_rules.propose_rule(g.store, rule, actor="ana@x")["rule_id"])


def test_a_waiting_rule_is_edited_and_approved(g: Any) -> None:
    m, rid = AppModel(g, ADMIN), _rule(g)
    half = m.approve("business_rule", rid, edits={"statement": "Members with status A or F count."})
    assert half["statement"] == "Members with status A or F count." and half["version"] == 2
    assert half["statement_approved_by"] == ADMIN.name and half["status"] == "proposed"
    done = m.approve("business_rule", rid, edits={"expression_sql": "{status} IN ('A', 'F')"})
    assert done["status"] == "approved" and done["statement_approved_by"] == ADMIN.name
    assert done["expression_sql"] == "{status} IN ('A', 'F')"


def test_an_edit_that_cannot_work_saves_nothing(g: Any) -> None:
    m, rid = AppModel(g, ADMIN), _rule(g)
    with pytest.raises(ValueError, match=r"which column \{code\}"):
        m.approve("business_rule", rid, edits={"expression_sql": "{code} = 'A'"})
    row = m.review.get("business_rule", rid)
    assert row["version"] == 1 and not row["statement_approved_by"]


def test_an_engineer_who_changes_the_words_sends_them_to_the_owner_first(g: Any) -> None:
    rid = _rule(g)
    AppModel(g, ADMIN).approve("business_rule", rid)
    row = AppModel(g, ENGINEER).approve("business_rule", rid, edits={"statement": "Other words."})
    assert row["status"] == "needs_owner" and not row["statement_approved_by"]


def test_editing_the_sql_is_no_way_around_two_people(g: Any) -> None:
    g.cfg.review.two_people = True
    rid = _rule(g)
    m = AppModel(g, ADMIN)
    m.approve("business_rule", rid)
    with pytest.raises(PermissionError):
        m.approve("business_rule", rid, edits={"expression_sql": "{status} = 'A'"})
    assert m.review.get("business_rule", rid)["version"] == 1


def _button(at: AppTest, label: str) -> Any:
    return next(b for b in at.button if b.label == label)


def test_the_page_stays_on_the_rule_after_each_approval(g: Any, monkeypatch: Any) -> None:
    rid, other = _rule(g), _rule(g, "Other rule")
    at = _page(g, monkeypatch, "Review item", item=("business_rule", rid))
    _button(at, "Approve the words").click().run()
    assert not at.exception, at.exception
    assert at.session_state["item"] == ("business_rule", rid)
    assert "check the formula" in at.success[0].value
    _button(at, "Approve the formula").click().run()
    assert at.session_state["item"] == ("business_rule", rid)
    assert at.success[0].value.startswith("Approved.")
    assert items.get_current(g.store, "business_rule", other)["status"] == "needs_owner"


def test_rejected_rules_have_a_list_a_way_back_and_a_search_result(g: Any, monkeypatch: Any) -> None:
    rid = _rule(g)
    _rule(g, "Other rule")
    AppModel(g, ADMIN).reject("business_rule", rid, "not ours")
    hit = search.find(search.build(g.store), "active member")[0]
    assert hit.ref == f"rule:{rid}" and hit.sub.startswith("Rejected")
    at = _page(g, monkeypatch, "Business rules", br_show="Rejected or retired")
    assert any("1 of 2 business rules" in x.value for x in at.markdown)
    at.button(key=f"br_open_row_{rid}").click().run()
    at.button(key=f"br_back_{rid}").click().run()
    assert not at.exception, at.exception
    assert items.get_current(g.store, "business_rule", rid)["status"] == "needs_owner"


def test_a_search_result_opens_though_the_list_it_came_from_is_old(g: Any, monkeypatch: Any) -> None:
    from gaia.ui import shell

    rid, opened = _rule(g), []
    monkeypatch.setattr(shell, "_index", lambda _m: [])
    monkeypatch.setattr(
        screens, "_open_item", lambda *a: opened.append(a) or (_ for _ in ()).throw(KeyboardInterrupt)
    )
    with pytest.raises(KeyboardInterrupt):
        shell.open_hit(AppModel(g, ADMIN), f"rule:{rid}", {"Review item": None})
    assert opened == [("business_rule", rid)]


# Jobs -------------------------------------------------------------------------------------------------------
def test_a_run_gaia_saw_end_is_not_running(store: Any) -> None:
    now = items.now()

    def listed(job: str) -> dict[str, Any]:
        return {
            "job_id": None,
            "name": job,
            "run_id": "7",
            "state": "running",
            "params": {},
            "started_at": now,
        }

    going: list[dict[str, Any]] = []
    g = SimpleNamespace(
        runtime=SimpleNamespace(active_runs=lambda: going),
        store=store,
        extras={},
        cfg=SimpleNamespace(audit=SimpleNamespace(run_timeout_hours=24)),
    )
    for job, state in (("gaia-core-publish", "done"), ("gaia-core-discover", "running")):
        going[:] = [listed(job)]
        store.insert(
            "gaia_runs",
            [
                {
                    "run_id": job,
                    "job": job,
                    "status": "succeeded",
                    "started_at": now,
                    "ended_at": now + timedelta(seconds=45),
                    "platform_run_id": "7",
                }
            ],
        )
        # finding tables is the first of several steps of one run: that run does go on
        assert job_state.state(g, job, fresh=True).state == state  # type: ignore[arg-type]
        assert job_state.states(g, [job])[job].state == state  # type: ignore[arg-type]


def test_a_run_opens_with_what_it_did(g: Any, monkeypatch: Any) -> None:
    now = items.now()
    g.store.insert(
        "gaia_runs",
        [
            {
                "run_id": "r",
                "job": "gaia-core-discover",
                "module": "core",
                "status": "succeeded",
                "started_at": now,
                "ended_at": now + timedelta(seconds=30),
                "stats_json": '{"new": ["a.b.c"], "changed": [], "unchanged": 4, "errors": ["a.b.d: no access"]}',
            }
        ],
    )
    at = _page(g, monkeypatch, "Run")
    at.button(key="run_open_0").click().run()
    assert not at.exception, at.exception
    page = " ".join(x.value for x in at.markdown)
    assert "New tables" in page and "`a.b.c`" in page and "1 thing couldn't be done" in page


# Lists that pick only what they show ------------------------------------------------------------------------
def _pick_page() -> None:
    import streamlit as st

    from gaia.ui import screens

    st.write("picked:" + screens._pick("Who", "principals", "", "who", blank="Nobody yet"))


def test_a_new_name_is_typed_in_its_own_box(monkeypatch: Any) -> None:
    monkeypatch.setattr(screens, "_option_list", lambda *_: ["admins", "ops"])
    at = AppTest.from_function(_pick_page).run()
    assert at.markdown[0].value == "picked:"
    assert at.selectbox(key="who").options == ["Nobody yet", screens.OTHER_SAYS, "admins", "ops"]
    at.selectbox(key="who").select("admins").run()
    assert at.markdown[0].value == "picked:admins"
    at.selectbox(key="who").select(screens.OTHER_NAME).run()
    at.text_input(key="who_typed").input("new team").run()
    assert at.markdown[0].value == "picked:new team"


def test_the_audit_filter_finds_roles_and_still_takes_an_exact_name(g: Any, monkeypatch: Any) -> None:
    AppModel(g, ADMIN).set_roles("ana@x", [("engineer", "*")], "joins")
    at = _page(g, monkeypatch, "Audit")
    box = at.selectbox(key="audit_action_changes")
    assert not box.proto.accept_new_options
    box.select("Role given or taken away").run()
    assert any("Gave a role" in x.value for x in at.markdown)
    at.text_input(key="audit_exact_changes").input("setup").run()
    page = " ".join(x.value for x in at.markdown)
    assert not at.exception and "Set up a module" in page and "Gave a role" not in page


# Users and roles, and numbers ---------------------------------------------------------------------------------
def test_a_group_is_not_counted_as_an_admin_and_its_roles_are_said_once(g: Any, monkeypatch: Any) -> None:
    m = AppModel(g, ADMIN)
    m.set_roles("ops", [("admin", "*"), ("engineer", "*"), ("owner", "*")], "the data team")
    u = m.users()
    assert u["admins"] == [ADMIN.name] and u["admin_groups"] == ["ops"]
    actor = Actor(name="ria@x", groups=["ops"])
    assert "ria@x" in AppModel(g, actor).users()["admins"]
    monkeypatch.setattr(m.actor.__class__, "groups", ["ops"], raising=False)
    at = _page(g, monkeypatch, "Settings", set_page="roles")
    page = " ".join(x.value for x in at.markdown)
    assert "Everyone in ops is also an admin, and Gaia can&#x27;t see who that is" in page


def test_a_number_out_of_range_is_said_and_not_saved(g: Any, monkeypatch: Any) -> None:
    g.collector = Collector()
    at = _page(g, monkeypatch, "Settings", set_page="reading")
    at.number_input(key="pr_top").set_value(21).run()
    at.button(key="save_reading").click().run()
    assert not at.exception, at.exception
    assert any("between 0 and 20, not 21" in x.value for x in at.markdown)
    assert AppModel(g, ADMIN).settings_history("profile") == []


def test_a_rule_shows_its_sentence_and_folds_the_sql_away(g: Any, monkeypatch: Any) -> None:
    rid = _rule(g)
    at = _page(g, monkeypatch, "Business rules")
    row = next(x.value for x in at.markdown if "rowrule" in x.value)
    assert "Words to approve" in row and "Statement" not in row
    assert (
        row.index("<p>")
        < row.index('<details class="fold"><summary>Formula</summary>')
        < row.index(f"{STATUS.rpartition('.')[2]} IN")  # the column, not the name of the input (D-268)
    )
    at.button(key=f"br_open_row_{rid}").click().run()
    fold = next(x for x in at.expander if x.label == "The formula, in SQL")
    assert not fold.proto.expanded and fold.code
