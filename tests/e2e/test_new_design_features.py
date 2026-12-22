"""The features the new design added (D-176 to D-180): search, plain words to rules and KPIs, what each side sees,
asking for a release, running now, and who gets into the app."""

from __future__ import annotations

import json
import shutil

import pytest

from gaia.adapters.databricks.governance import masked_value
from gaia.domain import Actor
from gaia.domain import governance as gov
from gaia.domain.config import GovernanceConfig, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items, roles, schedules, search
from gaia.services.audit_view import _action_ok
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
OWNER = Actor(name="crm-stewards@crunchyfit.example")
NOBODY = Actor(name="new.person@crunchyfit.example")
CUST, ADDR, HDR = "gaia_demo.erp.cust", "gaia_demo.crm.mbr_addr", "gaia_demo.pos.txn_hdr"


@pytest.fixture(scope="module")
def made(tmp_path_factory, demo_data):
    """One set-up GAIA on a state file, for the model and for the app itself."""
    import conftest
    from gaia.adapters.local.engine import LocalSparkEngine

    data = tmp_path_factory.mktemp("new_design")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    state = data / "state.db"
    g = build_local(load_config(conftest.DEMO_CONFIG), data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for module in ("quality", "semantics"):
        job_setup(g, module)
    yield g, data, state
    LocalSparkEngine(demo_data)


@pytest.fixture()
def g(made):
    return made[0]


@pytest.fixture()
def eng(g):
    return AppModel(g, ENGINEER)


# -- Search ------------------------------------------------------------------------------------------------
def test_search_finds_by_name_then_by_description(eng) -> None:
    index = eng.search_index()
    assert {h.kind for h in index} >= {"table", "column"}
    first = search.find(index, "mbr_addr")[0]
    assert (first.kind, first.id) == ("table", ADDR)
    assert first.ref == f"table:{ADDR}"
    assert search.find(index, "  ") == [] and search.find(index, "zzz nothing") == []
    assert len(search.find(index, "a")) <= search.LIMIT


def test_search_ranks_a_whole_name_over_a_part_and_text_last() -> None:
    hits = [
        search._hit("column", "1", "Order Date", "", ["ORD_DT"]),
        search._hit("table", "2", "crm.order", "", ["order"]),
        search._hit("kpi", "3", "Revenue", "", [], "Total of every order"),
    ]
    assert [h.id for h in search.find(hits, "order")] == ["2", "1", "3"]


# -- What each side of an access change sees -----------------------------------------------------------------
@pytest.mark.parametrize("strategy", ["redact", "last4", "email_domain", "hash", "null"])
@pytest.mark.parametrize("value", ["ana@mail.example", "555-010-0142", "short", "12 Sample Street"])
def test_the_example_matches_the_real_mask(g, strategy, value) -> None:
    sql = masked_value(strategy, "string")
    real = g.engine.sql(f"SELECT {sql} AS x FROM (SELECT '{value}' AS v)")[0]["x"]
    assert gov.masked_sample(strategy, value, "string") == (real or "")


def test_the_year_example_matches_the_real_mask(g) -> None:
    real = g.engine.sql(f"SELECT {masked_value('year', 'date')} AS x FROM (SELECT DATE'1988-04-12' AS v)")
    assert gov.masked_sample("year", "1988-04-12", "date") == str(real[0]["x"])[:10]


def test_mask_styles_are_checked_and_used() -> None:
    assert gov.default_strategy("email", "string", {"email": "hash"}) == "hash"
    assert gov.default_strategy("email", "string") != "hash"
    with pytest.raises(ValueError):
        GovernanceConfig(mask_styles={"email": "sideways"})


# -- A rule and a KPI from plain words -----------------------------------------------------------------------
def test_a_rule_from_words_is_tested_and_waits_for_review(g, eng) -> None:
    row = eng.draft_rule(CUST, "OPEN_DT is never in the future")
    cur = items.get_current(g.store, "dq_rule", row["rule_id"])
    assert cur["status"] in ("proposed", "needs_owner") and cur["asset_id"] == CUST
    assert float(cur["confidence"]) <= 0.85  # never part of "Approve all"
    with pytest.raises(ValueError, match="already has that rule"):
        eng.draft_rule(CUST, "OPEN_DT is never in the future")
    with pytest.raises(ValueError, match="couldn't turn that into a rule"):
        eng.draft_rule(CUST, "make it nice")
    with pytest.raises(ValueError, match="Say what must be true"):
        eng.draft_rule(CUST, "  ")
    with pytest.raises(PermissionError):
        AppModel(g, NOBODY).draft_rule(CUST, "OPEN_DT is never blank")


def test_a_kpi_from_words_runs_and_saves_nothing(g, eng) -> None:
    before = len(g.store.select("gaia_kpis"))
    out = eng.draft_kpi("Sales", HDR, "total amt")
    assert out["expression_sql"].upper().replace(" ", "") == "SUM(AMT)" and out["definition"]
    assert len(g.store.select("gaia_kpis")) == before
    with pytest.raises(ValueError, match="couldn't turn that into a KPI"):
        eng.draft_kpi("Sales", HDR, "how happy people are")
    with pytest.raises(PermissionError):
        AppModel(g, NOBODY).draft_kpi("Sales", HDR, "total amt")


# -- What waits for whom ---------------------------------------------------------------------------------------
def test_counts_show_owners_only_what_is_theirs(g, eng) -> None:
    everything = eng.waiting_counts()["Review queue"]
    owner = AppModel(g, OWNER)
    mine = owner.waiting_counts()["Review queue"]
    assert owner.decides() and not eng.decides()
    assert mine < everything
    assert mine == len(owner.queue(mine=True))
    tables = owner.my_tables()
    assert tables and all(t["asset_id"].startswith("gaia_demo.crm.") for t in tables)
    assert AppModel(g, NOBODY).my_tables() == []


# -- Settings and the audit log ------------------------------------------------------------------------------
def test_a_test_message_never_records_the_address(g) -> None:
    admin, sent = AppModel(g, Actor(name=g.admin_principal())), []
    g.extras["sender"] = lambda url, body: sent.append((url, body))
    try:
        assert admin.send_test_message("https://hooks.example/SENTINEL_HOOK_7")
        assert sent[0][0].endswith("SENTINEL_HOOK_7") and "this is a test" in sent[0][1]["text"]
        with pytest.raises(ValueError, match="starts with https"):
            admin.send_test_message("http://hooks.example/x")

        def broken(url, body):
            raise OSError(f"can't reach {url}")

        g.extras["sender"] = broken
        with pytest.raises(ValueError) as err:
            admin.send_test_message("https://hooks.example/SENTINEL_HOOK_7")
        assert "SENTINEL" not in str(err.value)
        assert "SENTINEL" not in json.dumps(g.store.select("gaia_audit_log"), default=str)
        with pytest.raises(PermissionError):
            AppModel(g, ENGINEER).send_test_message("https://hooks.example/x")
    finally:
        g.extras.pop("sender", None)


def test_audit_names_items_but_never_quotes_a_rule(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    m = g.store.select("gaia_column_meanings", {"asset_id": ADDR, "is_current": True}, limit=1)[0]
    rows = [{"entity_type": "column_meaning", "entity_id": m["meaning_id"]}]
    named = admin.audit_item_names(rows)
    assert named[("column_meaning", str(m["meaning_id"]))] == f"crm.mbr_addr.{m['column_name']}"
    rule = {
        "asset_id": CUST,
        "column_name": "STATUS",
        "description": "STATUS is SENTINEL_VALUE",
        "params_json": '["SENTINEL_VALUE"]',
    }
    from gaia.ui.model import _audit_name

    assert _audit_name("dq_rule", rule) == "erp.cust.STATUS"
    assert AppModel(g, ENGINEER).audit_item_names(rows) == {}


def test_audit_actions_take_several_patterns() -> None:
    assert _action_ok("approve:promotion", "reject, approve*")
    assert _action_ok("reject", "reject, approve*") and not _action_ok("edit", "reject, approve*")


def test_schedules_in_words() -> None:
    assert schedules.words({"cron": schedules.daily(2, 30)}) == "Every day, 02:30 UTC"
    assert schedules.words({"cron": schedules.weekly("MON", 6, 0), "timezone": "America/New_York"}) == (
        "Every Monday, 06:00 America/New_York"
    )
    assert schedules.words({"cron": schedules.hourly(1)}) == "Every hour"
    assert schedules.describe(schedules.hourly(4, 15))["every"] == 4
    assert schedules.words({"cron": schedules.hourly(4)}) == "Every 4 hours"
    assert schedules.words({"every_minutes": 15}) == "Every 15 minutes"
    assert schedules.words({"cron": "x", "paused": True}) == "Paused"
    assert schedules.words({}) == "By hand"


# -- In the app ------------------------------------------------------------------------------------------------
def _main() -> None:
    from gaia.ui.screens import main

    main()


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture()
def app(made, monkeypatch):
    from streamlit.testing.v1 import AppTest

    import conftest
    from gaia.ui import screens

    _, data, state = made
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")
    screens._gaia.clear()

    def run(who: str, page: str = "", **state_):
        at = AppTest.from_function(*((_screen,) if page else (_main,)), default_timeout=180)
        if page:
            at = AppTest.from_function(_screen, args=(page,), default_timeout=180)
        at.session_state["act_as"] = who
        for k, v in state_.items():
            at.session_state[k] = v
        at.run()
        assert not at.exception, at.exception
        return at

    yield run
    screens._gaia.clear()


def _text(at) -> str:
    return " ".join(str(x.value) for x in at.markdown) + " ".join(str(x.proto) for x in at.get("html"))


def test_no_role_sees_only_the_request_page_and_a_viewer_gets_in(g, app) -> None:
    at = app("(other)")
    page = _text(at)
    assert "have access yet" in page and "need" not in page.split("have access yet")[0][-200:]
    assert [b.label for b in at.button if b.label == "Try again"]
    at.run()
    denied = g.store.select("gaia_audit_log", {"action": "denied:open_app"})
    assert len(denied) == 1  # once a session, not on every rerun
    roles.grant(g.store, NOBODY.name, "viewer", "*", actor=g.admin_principal(), reason="look around")
    assert AppModel(g, NOBODY).roles()


def test_a_goal_opens_on_its_own_page_and_goes_back(app) -> None:
    at = app("data-engineers@crunchyfit.example", "Home")
    at.text_input(key="intent_text").input("Document what the tables in @crm mean")
    next(b for b in at.button if b.label == "Plan it").click().run()
    assert not at.exception, at.exception
    page = _text(at)
    assert "The plan" in page and "Where things stand" not in page
    at.button(key="intent_back").click().run()
    assert not at.exception, at.exception
    assert "Where things stand" in _text(at)


def test_only_a_narrow_page_moves_the_panel_under_the_list() -> None:
    """The layout goes by the page's width, so an open menu on a tablet counts (D-176)."""
    from gaia.ui import theme

    css = theme.CSS + theme.review_css()
    assert "container: page / inline-size" in css
    assert "@container page (max-width: 900px)" in css and "@container page (min-width: 901px)" in css
    # Streamlit's header lies over the top bar: nothing in it but its buttons may take a tap
    assert '[data-testid="stHeader"], [data-testid="stHeader"] div { pointer-events: none; }' in css
