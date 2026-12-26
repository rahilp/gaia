"""Small things a first review of the app found unclear: what a page says after a decision, and in its lists."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from streamlit.testing.v1 import AppTest

from gaia.adapters.databricks.grant_scope import by_pattern_only, scope_plan
from gaia.domain.config import GaiaConfig
from gaia.services.business_rules import SQL_BEHIND
from gaia.services.quality import origin
from gaia.ui import audit_page, questions, screens
from gaia.ui.workbench import describe


def test_a_retired_key_no_longer_says_it_will_be_shown() -> None:
    assert "will show" in screens.key_effect("proposed") and "will show" in screens.key_effect("approved")
    assert screens.key_effect("published").startswith("Unity Catalog shows this as the table's key. A load")
    assert screens.key_effect("retired") == screens.key_effect("rejected") == ""


def _evidence(approved: str | None) -> None:
    from types import SimpleNamespace

    from gaia.services.business_rules import SQL_BEHIND
    from gaia.ui import screens

    d = {"evidence": ["ann wrote this", SQL_BEHIND], "row": {"sql_approved_by": approved}}
    screens._evidence(SimpleNamespace(can_audit=lambda: False), "business_rule", "r", d)  # type: ignore[arg-type]


def test_an_approved_rule_does_not_ask_to_compare_its_words() -> None:
    def said(approved: str | None) -> str:
        at = AppTest.from_function(_evidence, args=(approved,), default_timeout=60).run()
        assert not at.exception
        return " ".join(x.value for x in at.markdown)

    asks = SQL_BEHIND.split(". ")[1]
    assert asks in said(None) and asks not in said("ann")


def _rule(may: bool, half: str) -> None:
    from collections import defaultdict
    from types import SimpleNamespace

    from gaia.ui import screens

    ap = {"pending": half, "can_approve": may, "own_first": False}
    r = defaultdict(
        lambda: None,
        rule_id="r",
        name="Open orders",
        status="needs_owner",
        statement="Open.",
        uses=0,
        rule_type="filter",
        version=1,
    )
    m: Any = SimpleNamespace(
        rule_approvals=lambda r: ap,
        alone=lambda: True,
        rule_uses=lambda i: [],
        rules_written_out=lambda rs: {},
    )
    screens._rule_today = lambda m, r, reopen=False: None  # type: ignore[assignment]
    screens._rule_card(m, r)


def test_the_head_of_a_rule_names_who_its_lines_name(monkeypatch: Any) -> None:
    monkeypatch.setattr(screens, "_rule_today", screens._rule_today)  # put back afterwards

    def head(*args: Any) -> str:
        at = AppTest.from_function(_rule, args=args, default_timeout=60).run()
        assert not at.exception, at.exception
        return str(at.markdown[0].value)

    assert "Waiting for you" in head(True, "statement")
    assert "Waiting for the business owner" in head(False, "statement")
    assert "Waiting for an engineer" in head(False, "sql")


def test_names_left_out_are_not_part_of_what_was_chosen() -> None:
    def plan(include: list[str], exclude: list[str]) -> tuple[list[str], list[str]]:
        cfg = GaiaConfig.model_validate(
            {"state": {"catalog": "own", "schema": "gaia"}, "scope": {"include": include, "exclude": exclude}}
        )
        p = scope_plan(cfg)
        return p.partly, by_pattern_only(cfg, p)

    assert plan(["c.crm.*"], ["*.tmp_*"]) == (["c.crm"], ["c.crm"])
    assert plan(["c.*"], ["*.tmp_*"]) == (["c"], ["c"])
    assert plan(["c.crm.orders"], ["*.tmp_*"]) == (["c.crm"], [])


def test_the_owner_gets_the_way_to_the_rows_when_columns_are_hidden() -> None:
    note = origin.with_rows("Hi", [{"state": "XX"}], 9, hidden=["id"], query="SELECT * FROM t WHERE bad")
    assert "- state: XX" in note and "id is left out here" in note and "SELECT * FROM t WHERE bad" in note
    assert "id: hidden" not in note
    assert "open this rule in Gaia" in origin.with_rows("Hi", [], 9, hidden=["id"])
    assert origin.with_rows("Hi", [], 9) == "Hi"


def test_the_lists_say_schedules_names_and_ways_in_words() -> None:
    p = describe(
        {"item_type": "pipeline", "name": "p", "style": "sdp", "schedule": "0 0 5 * * ?", "timezone": "UTC"}
    )
    assert p["body"] == "Schedule: Every day, 05:00 UTC" and "sdp" not in p["mono"]
    code = describe({"item_type": "pipeline_artifact", "pipeline_id": "pl:sales", "pipeline_version": 2})
    assert code["name"] == "Code v2 for the sales pipeline"
    src = {"item_type": "pipeline_source", "asset_id": "c.s.t", "ingestion_path": "auto_loader"}
    assert describe({**src, "gaps_json": "[]"})["body"]
    assert describe({**src, "gaps_json": '["No key"]'})["body"] == "No key"
    none = {"item_type": "mapping", "target_entity": "t", "target_column": "c", "transform_type": "unmapped"}
    assert describe(none)["body"] == "No source found yet"


def test_two_filters_on_one_table_name_the_table_each_is_for() -> None:
    f = {"item_type": "map_filter", "asset_id": "c.s.hdr", "description": "Leave out test records"}
    a, b = (describe({**f, "target_entity": x})["mono"] for x in ("account", "master"))
    assert a != b and "account" in a and "master" in b


def test_a_code_left_blank_is_named_unless_the_text_says_it() -> None:
    means = [("A", "Active"), ("F", ""), ("P", "")]
    assert questions._not_said(means, "The status") == ["F", "P"]
    assert questions._not_said(means, "The status, P = pending") == ["F"]


def test_the_audit_log_says_its_time_zone_and_what_changed(monkeypatch: Any) -> None:
    assert audit_page._head("When") == "When (UTC)" and audit_page._head("Who") == "Who"
    row = {"action": "change_rules", "entity_type": "match_set"}
    assert audit_page.said(row) == "Changed rules to match records"


def _pair_page(shown: bool) -> None:
    from types import SimpleNamespace

    from gaia.ui import matches

    s = {
        "row": {"set_id": "s", "name": "Members"},
        "plan": SimpleNamespace(rules=[1], fields=[]),
        "checks": {},
        "may": True,
        "in_use": 1,
        "unclear": 1,
    }
    pair = {"pair_id": "p1", "reason": "x", "kind": "ask"}
    m = SimpleNamespace(match_pairs=lambda *a: [pair])
    for name, fn in {
        "_guessed": lambda s, every, key: every,
        "_save_the_click": lambda *a: False,
        "_find": lambda *a, **k: None,
        "_pick_pair": lambda *a: matches.st.container(),
        "_one": lambda s: "member",
        "_answered": lambda *a: [],
        "_pair": lambda *a, **k: [] if shown else None,
        "_all_at_once": lambda *a: matches.st.markdown("ALL AT ONCE"),
        "_other_pairs": lambda *a: None,
    }.items():
        setattr(matches, name, fn)
    matches._step_pairs(m, s, False)  # type: ignore[arg-type]


def test_a_pair_that_cannot_be_shown_cannot_be_answered(monkeypatch: Any) -> None:
    from gaia.ui import matches

    for name in ("_guessed", "_save_the_click", "_find", "_pick_pair", "_one", "_answered", "_pair"):
        monkeypatch.setattr(matches, name, getattr(matches, name))
    for name in ("_all_at_once", "_other_pairs"):
        monkeypatch.setattr(matches, name, getattr(matches, name))
    for shown in (True, False):
        at = AppTest.from_function(_pair_page, args=(shown,), default_timeout=60).run()
        assert not at.exception, at.exception
        words = " ".join(x.value for x in at.markdown)
        assert [at.button(key=k).disabled for k in ("msame_p1", "mdiff_p1")] == [not shown] * 2
        assert ("can't answer this pair now" in words) is not shown and ("ALL AT ONCE" in words) is shown


def test_retiring_says_so(monkeypatch: Any) -> None:
    told: list[str] = []
    monkeypatch.setattr(screens, "_done", told.append)
    monkeypatch.setattr(screens, "_run", dict)
    monkeypatch.setattr(screens.st, "caption", lambda *a: None)
    monkeypatch.setattr(screens.st, "text_input", lambda *a, **k: "why")
    monkeypatch.setattr(screens.need, "button", lambda *a, **k: True)
    screens._retire(SimpleNamespace(retire_item=lambda *a: {"ok": 1}), "table_key", "k")
    assert told and told[0].startswith("Retired")
