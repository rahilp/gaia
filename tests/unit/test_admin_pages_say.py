"""What the admin pages say in words, from the live test of Dec 25: who, when, how long, what was hidden and why."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from gaia.domain.scrub import scrub_error
from gaia.services import items, job_state
from gaia.services.intent.catalog import Catalog, ObjRef
from gaia.services.intent.interpret import context
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import resolve
from gaia.services.job_state import QUEUED, RUNNING, JobState
from gaia.ui import audit_page, browse, intent, job_status, screens
from gaia.ui.model import AppModel


# --- the audit log ------------------------------------------------------------------------------------------
def _shown(*cols: tuple[str, bool, bool], masked: bool = False) -> dict[str, Any]:
    return {"masked": masked, "columns": [{"column": c, "masked": m, "sensitive": s} for c, m, s in cols]}


def test_the_audit_log_names_what_was_hidden_beside_what_was_shown() -> None:
    said = audit_page._values(_shown(("CUST_NO", True, True), ("REGION", False, False)))
    assert "Real values" in said and "Hidden: CUST_NO" in said and "REGION" not in said
    assert audit_page._values(_shown(("CUST_NO", True, True))) == "Hidden"
    assert audit_page._values(_shown(masked=True)) == "Hidden"
    said = audit_page._values(_shown(("CUST_NM", False, True), ("REGION", False, False)))
    assert "Personal data shown" in said and "CUST_NM" in said
    assert audit_page._some(["a", "b", "c", "d", "e"]) == "a, b, c, d and 1 more"


def test_exceptions_say_if_they_are_a_problem_here() -> None:
    def m(two: bool) -> Any:
        return SimpleNamespace(g=SimpleNamespace(cfg=SimpleNamespace(review=SimpleNamespace(two_people=two))))

    assert "allowed because two-person approval is off" in audit_page._why_listed(m(False))
    assert "Two-person approval is on" in audit_page._why_listed(m(True))


# --- errors in the app log -----------------------------------------------------------------------------------
def test_a_refusal_says_who_may_not_do_what_and_no_values() -> None:
    e = (
        "[INSUFFICIENT_PERMISSIONS] Insufficient privileges: User 'ann@x.example' does not have USE SCHEMA on "
        "Schema 'main.sales'. PERMISSION_DENIED for the value 'John Smith', id 98765432"
    )
    out = scrub_error(e)
    assert "ann@x.example" in out and "main.sales" in out
    assert "John Smith" not in out and "98765432" not in out
    assert scrub_error(out) == out
    # only a refusal names people: any other error may quote data
    other = scrub_error("Bad row: User 'ann@x.example' does not have a phone on Table 'main.sales'")
    assert "ann@x.example" not in other and "main.sales" not in other
    # nor does a refusal keep what can't be a name of a table
    assert "Jane Doe" not in scrub_error("PERMISSION_DENIED on Table 'Jane Doe'")
    assert "bob@x.example" in scrub_error("group lookup failed for bob@x.example: timed out")


# --- how long a job takes ------------------------------------------------------------------------------------
def test_how_long_a_job_usually_takes_comes_from_its_last_good_runs(store) -> None:
    g = SimpleNamespace(store=store, extras={}, runtime=None)
    began = items.now() - timedelta(days=1)
    for i, (status, minutes, params) in enumerate(
        [("succeeded", 4, {}), ("succeeded", 6, {}), ("succeeded", 90, {}), ("failed", 1, {}),
         ("succeeded", 1, {"asset": "a.b.c"})]
    ):  # fmt: skip
        store.insert(
            "gaia_runs",
            [{"run_id": f"r{i}", "job": "gaia-dq-run", "module": "quality", "status": status, "started_at": began,
              "ended_at": began + timedelta(minutes=minutes), "parameters_json": items.dumps(params)}],
        )  # fmt: skip
    jobs = ["gaia-dq-run", "gaia-dq-draft"]
    assert job_state.usual(g, "gaia-dq-run", jobs) == 360
    assert job_state.usual(g, "gaia-dq-run", jobs, {"asset": "x.y.z"}) == 60  # one table is quicker than all
    assert job_state.usual(g, "gaia-dq-draft", jobs) is None


def test_how_long_is_said_in_words() -> None:
    now = items.now()

    def said(state: str, took: float | None, ago: int = 0) -> str:
        m: Any = SimpleNamespace(usual_run=lambda job, params: took, active_jobs=lambda: [])
        s = JobState("gaia-dq-run", state, now - timedelta(minutes=ago))
        return job_status.how_long(m, s, now=now)

    assert "usually takes about 5 minutes, so it should be done around" in said(RUNNING, 300)
    assert "taking longer" in said(RUNNING, 300, ago=9)
    stuck = said(RUNNING, 300, ago=37)
    assert "going for about 37 minutes" in stuck and "cancel it" in stuck and "more to do" not in stuck
    assert said(QUEUED, 300) == "Once it starts, it usually takes about 5 minutes."
    assert "can't say how long" in said(RUNNING, None)
    assert [job_status.lasts(x) for x in (20, 60, 7200)] == [
        "less than a minute",
        "about 1 minute",
        "about 2 hours",
    ]


def test_a_table_says_that_it_is_being_checked(monkeypatch) -> None:
    runs = [{"job": "gaia-dq-run", "params": {"asset": "a.b.c"}}]
    m: Any = SimpleNamespace(active_jobs=lambda: runs)
    monkeypatch.setattr(job_status, "state", lambda m, job: JobState(job, RUNNING))
    assert browse._checking(m, "a.b.c") and not browse._checking(m, "a.b.d")
    runs[0]["params"] = {}
    assert browse._checking(m, "a.b.d")
    monkeypatch.setattr(job_status, "state", lambda m, job: JobState(job, job_state.DONE))
    assert not browse._checking(m, "a.b.c")


# --- names and settings in words -----------------------------------------------------------------------------
def test_who_suggested_it_is_said_without_gaias_own_codes() -> None:
    who = [
        "ai:databricks:column_meanings.v3",
        "gaia:links",
        "rule:grain",
        "user:ann@x.example",
        "ann@x.example",
        None,
    ]
    assert [screens._who_words(w) for w in who] == [
        "Gaia's AI",
        "Gaia",
        "Gaia",
        "ann@x.example",
        "ann@x.example",
        "",
    ]


def test_a_rules_settings_are_words() -> None:
    assert screens._part_words("op", ">=") == "is never less than"
    assert screens._part_words("allow_null", True) == "Yes"
    assert screens._part_words("columns", ["a", "b"]) == "a, b"
    assert "Warn" in screens.CHOICE_WORDS["severity"]["warn"]


def test_help_finds_the_part_about_each_page() -> None:
    import re

    _, *parts = re.split(r"^## ", screens._guide(), flags=re.M)
    for name in screens.GUIDE_PART:  # a heading that is renamed in the guide shows here
        assert screens._part_about(parts, screens.TITLES.get(name, name)), name
    assert screens._part_about(parts, "") is None


def test_the_menu_says_what_a_role_lets_you_do() -> None:
    said = screens._roles_told(["admin", "engineer", "owner"])
    assert said.count("gaia-pill") == 1 and "gaia-meta" in said
    assert screens._roles_told(["engineer", "owner"]).count("gaia-pill") == 2


# --- which tables there are -----------------------------------------------------------------------------------
def test_databricks_own_catalogs_are_left_out_unless_asked_for() -> None:
    a = lambda c, s: SimpleNamespace(catalog=c, schema_=s, table="t", asset_id=f"{c}.{s}.t")  # noqa: E731
    there = [
        a("main", "sales"),
        a("system", "billing"),
        a("samples", "nyctaxi"),
        a("main", "information_schema"),
    ]

    def tree(include: list[str]) -> dict[str, Any]:
        g = SimpleNamespace(
            collector=SimpleNamespace(list_assets=lambda scope: there),
            store=SimpleNamespace(table_exists=lambda t: False),
            cfg=SimpleNamespace(scope=SimpleNamespace(include=include, exclude=[])),
        )
        me: Any = SimpleNamespace(g=g, _admin=lambda action: None, audit_context=lambda c: None)
        return AppModel.scope_catalog(me)

    assert list(tree(["main.*"])["tree"]) == ["main"] and list(tree(["main.*"])["tree"]["main"]) == ["sales"]
    assert tree(["main.*"])["left_out"] == ["samples", "system"]
    assert list(tree(["samples.nyctaxi.*"])["tree"]) == ["main", "samples"]


# --- a goal --------------------------------------------------------------------------------------------------
def test_a_goal_counts_the_steps_that_may_be_skipped() -> None:
    plan: Any = SimpleNamespace(done=1, counted=4, steps=[SimpleNamespace(state="optional")])
    assert intent._progress(plan) == "1 of 4 steps done, and 1 more you can skip."
    plan.steps = []
    assert intent._progress(plan) == "1 of 4 steps done."


def test_the_table_that_records_it_is_offered_though_it_shares_no_word_with_the_question() -> None:
    objs = [ObjRef("table", f"m.o.{t}", t) for t in ("places", "stops")]
    names = {
        "m.o.places": ["place_id", "place_name"],
        "m.o.stops": [*(f"a_{i}" for i in range(30)), "minutes_waited", "place_id"],
    }
    cat = Catalog(objects=objs, column_names=names)
    text = "at which places do we wait the longest"
    got = {c["ref"]: c for c in context(cat, text, resolve(parse(text), cat))["candidates"]}
    assert set(got) == {"table:m.o.places", "table:m.o.stops"}
    assert got["table:m.o.stops"]["business_names"][0] == "place_id"  # what fits the question comes first
