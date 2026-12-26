"""D-189: after a check, Gaia works out a tested suggestion for each failing rule: the corrected rule when the
rule is behind the data. Wrong data gets a correction instead (test_corrections.py)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.quality import job_run
from gaia.services.quality import correct, fix, origin
from gaia.ui.model import AppModel

DEMO_CONFIG = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
VIEWER = Actor(name="viewer@crunchyfit.example")
MBR, TXN = "gaia_demo.crm.mbr_mstr", "gaia_demo.pos.txn_hdr"


@pytest.fixture(scope="module")
def described(demo_data: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    state = tmp_path_factory.mktemp("dqfix") / "state.db"
    g = build_local(load_config(DEMO_CONFIG), demo_data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    return state


@pytest.fixture()
def g(cfg: Any, demo_data: Path, described: Path, tmp_path: Path) -> Any:
    for f in described.parent.iterdir():
        shutil.copy(f, tmp_path / f.name)
    return build_local(cfg, demo_data, tmp_path / "state.db")


@pytest.fixture()
def admin(g: Any) -> AppModel:
    return AppModel(g, Actor(name=g.admin_principal()))


def _rule(admin: AppModel, asset: str, kind: str, column: str, params: dict[str, Any]) -> str:
    """An approved rule, the way a person makes one."""
    out = admin.write_rule(asset, kind, column, params, "warn", f"{column} check")
    assert out["proposed"] == 1, out
    row = next(
        r
        for r in admin.g.store.select("gaia_dq_rules", {"asset_id": asset, "is_current": True})
        if r["rule_type"] == kind and r["column_name"] == column
    )
    admin.approve("dq_rule", row["rule_id"])
    return str(row["rule_id"])


def _fixes(g: Any, rule_id: str) -> list[dict[str, Any]]:
    return fix.open_for(g, [rule_id]).get(rule_id, [])


def test_a_new_code_many_rows_use_gets_a_corrected_rule_that_was_run_on_the_data(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    stats = job_run(g, assets=[MBR])
    assert stats.failed == 1 and stats.suggested == 1
    (f,) = _fixes(g, rid)
    assert f["kind"] == "correct_rule" and f["before_failed"] == 102 and f["after_failed"] == 0
    assert f["summary"] == (
        "Also accept 'P'. 102 rows use it, too many to be typing mistakes, so it looks like a new code. "
        "With this the rule passes."
    )
    assert json.loads(json.loads(f["edits_json"])["params_json"])["values"] == ["A", "I", "F", "P"]
    assert json.loads(f["detail_json"]) == [{"value": "P", "rows": 102}]
    assert not g.store.select("gaia_llm_calls", {"run_id": f["run_id"]})  # worked out without a model


def test_applying_it_is_a_new_approved_version_and_the_table_is_checked_again(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    job_run(g, assets=[MBR])
    (f,) = _fixes(g, rid)
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).apply_dq_fix(f["fix_id"])
    before = admin.review.get("dq_rule", rid)
    did = admin.apply_dq_fix(f["fix_id"])
    after = admin.review.get("dq_rule", rid)
    assert after["version"] == before["version"] + 1 and after["status"] == "approved"
    assert json.loads(after["params_json"])["values"] == ["A", "I", "F", "P"]
    assert after["review_note"].startswith("Gaia's suggestion: Also accept 'P'")
    assert did["run_id"] and g.runtime.triggered[-1] == ("gaia-dq-run", {"asset": MBR, "force": "false"})
    assert _fixes(g, rid) == [] and fix.get(g, f["fix_id"])["status"] == "applied"
    with pytest.raises(ValueError, match="changed after"):
        admin.apply_dq_fix(f["fix_id"])
    stats = job_run(g, assets=[MBR])
    assert stats.failed == 0 and stats.suggested == 0


def test_a_value_written_differently_is_corrected_in_the_data_not_by_a_looser_rule(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["a", "I", "F", "P"]})
    stats = job_run(g, assets=[MBR])
    assert _fixes(g, rid) == [] and stats.corrections == 1
    (c,) = g.store.select(correct.TABLE, {"rule_id": rid, "is_current": True})
    assert json.loads(c["params_json"]) == {"map": [["A", "a"]]} and c["after_failed"] == 0


def test_both_at_once_and_the_numbers_say_what_is_left(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["a", "I", "F"]})
    job_run(g, assets=[MBR])
    (rule,) = _fixes(g, rid)
    assert rule["kind"] == "correct_rule"
    assert rule["after_failed"] == 1300 and "1,300 rows would still fail" in rule["summary"]
    (c,) = g.store.select(correct.TABLE, {"rule_id": rid, "is_current": True})
    assert c["after_failed"] == 102
    assert "may be new codes" in origin.latest(g, [rid])[rid]["no_draft_reason"]


def test_a_rule_that_passes_or_a_sensitive_column_gets_no_suggestion(g, admin) -> None:
    ok = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F", "P"]})
    email = _rule(admin, MBR, "accepted_values", "C_EML", {"values": ["nobody@example.com"]})
    stats = job_run(g, assets=[MBR])
    assert stats.failed == 1 and stats.suggested == 0
    assert _fixes(g, ok) == [] and _fixes(g, email) == []
    assert "example.com" not in json.dumps(g.store.select(fix.TABLE), default=str)


def test_too_long_and_out_of_range_only_when_it_is_too_many_rows_to_be_mistakes(g, admin) -> None:
    few = _rule(admin, TXN, "range", "AMT", {"min": 0})  # 40 of 8,040 rows are negative: the data's problem
    job_run(g, assets=[TXN])
    assert _fixes(g, few) == []
    admin.retire_item("dq_rule", few, "replaced")
    many = _rule(admin, TXN, "range", "TAX_AMT", {"min": 0, "max": 5})
    long = _rule(admin, TXN, "max_length", "TXN_ID", {"max": 5})
    stats = job_run(g, assets=[TXN])
    assert stats.suggested == 2
    (r,) = _fixes(g, many)
    assert (
        r["kind"] == "correct_rule"
        and r["after_failed"] == 0
        and "Apply this only if those values are real" in r["summary"]
    )
    new = json.loads(json.loads(r["edits_json"])["params_json"])
    assert new["min"] == 0 and new["max"] > 5
    (m,) = _fixes(g, long)
    assert m["summary"].startswith(
        "Allow up to 8 characters. 8,040 rows are longer than the 5 the rule allows"
    )
    assert json.loads(json.loads(m["edits_json"])["params_json"])["max"] == 8


def test_not_this_is_remembered_and_a_viewer_cannot_say_it(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    job_run(g, assets=[MBR])
    (f,) = _fixes(g, rid)
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).dismiss_dq_fix(f["fix_id"])
    assert admin.dismiss_dq_fix(f["fix_id"]) is True
    assert g.store.select("gaia_audit_log", {"action": "dismiss_fix", "entity_id": rid})
    assert job_run(g, assets=[MBR]).suggested == 0 and _fixes(g, rid) == []


def test_a_role_for_other_tables_can_neither_dismiss_nor_apply_it(g, admin) -> None:
    """Quality work on a table needs the role on that table (D-194)."""
    from gaia.services import roles

    pos = Actor(name="pos-eng@crunchyfit.example")
    roles.grant(g.store, pos.name, "engineer", "gaia_demo.pos.*", actor=admin.actor.name, reason="POS team")
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    job_run(g, assets=[MBR])
    (f,) = _fixes(g, rid)
    with pytest.raises(PermissionError, match=f"doesn't cover {MBR}"):
        AppModel(g, pos).dismiss_dq_fix(f["fix_id"])
    with pytest.raises(PermissionError):
        AppModel(g, pos).apply_dq_fix(f["fix_id"])
    assert fix.get(g, f["fix_id"])["status"] == "suggested"
    assert not g.store.select("gaia_audit_log", {"action": "dismiss_fix", "entity_id": rid})


def test_switched_off_nothing_is_suggested(g, admin) -> None:
    g.cfg.quality.suggest_fixes = False
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    assert job_run(g, assets=[MBR]).suggested == 0 and _fixes(g, rid) == []


# -- In the app ---------------------------------------------------------------------------------------------
def _fix_screen() -> None:
    from gaia.ui import screens, steps

    steps.quality_fix(screens._model())


def _app(g: Any, monkeypatch: Any) -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get() -> Any:
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_fix_screen, default_timeout=180)
    at.session_state["act_as"] = g.admin_principal()
    at.run()
    assert not at.exception, at.exception
    return at


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in at.markdown)


def test_the_fix_step_says_the_suggestion_under_the_failing_rule_with_one_button(
    g, admin, monkeypatch
) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I", "F"]})
    job_run(g, assets=[MBR])
    (f,) = _fixes(g, rid)
    at = _app(g, monkeypatch)
    assert "<b>If the rule is out of date:</b> Also accept &#x27;P&#x27;. 102 rows use it" in _words(at)
    next(b for b in at.button if b.key == f"fix_apply_{f['fix_id']}").click().run()
    assert not at.exception, at.exception
    assert json.loads(admin.review.get("dq_rule", rid)["params_json"])["values"] == ["A", "I", "F", "P"]
    assert "If the rule is out of date" not in _words(_app(g, monkeypatch))


def test_a_usual_range_a_few_rows_just_miss_is_widened_and_a_wild_value_is_not(g, admin) -> None:
    """D-269: a range Gaia drew from the data can be too tight, and a person should only have to agree."""
    t = g.engine.table_name(AssetRef.parse(TXN))
    r = g.engine.sql(f"SELECT MIN(TAX_AMT) AS lo, MAX(TAX_AMT) AS hi FROM {t}")[0]
    lo, hi = float(r["lo"]), float(r["hi"])
    near = _rule(admin, TXN, "range", "TAX_AMT", {"min": lo, "max": round(hi - 0.01, 2)})
    job_run(g, assets=[TXN])
    (f,) = _fixes(g, near)
    assert "range looks too tight" in f["summary"] and f["after_failed"] == 0
    assert not fix._just_outside({"min": 0, "max": 10}, 0, 1000)  # a wild value
    assert not fix._just_outside({"min": 0, "max": 10}, -1, 10)  # the first negative one
    assert not fix._just_outside({"min": 0}, -1, 10)  # a limit a person set


def test_kpis_to_start_from_come_from_what_the_columns_mean(g, admin) -> None:
    ideas = admin.suggest_kpis()
    assert 0 < len(ideas) <= 6 and len({x["name"] for x in ideas}) == len(ideas)
    assert all(x["asset"] in admin.kpi_tables() and x["words"] for x in ideas)
    assert any(x["name"].startswith("Total ") for x in ideas)


def test_no_empty_box_and_no_blank_where_a_value_is_needed(g, admin) -> None:
    rid = _rule(admin, MBR, "accepted_values", "MBR_STS_CD", {"values": ["A", "I"]})
    assert "blank" in correct.options_for(g, rid)["kinds"]
    _rule(admin, MBR, "not_null", "MBR_STS_CD", {})
    o = correct.options_for(g, rid)
    assert "blank" not in o["kinds"] and o["kinds"] and o["needed"]


def _compared(g, admin, op: str) -> tuple[str, str]:
    out = admin.write_rule(TXN, "column_comparison", None, {"left": "SHP_DT", "op": op, "right": "C_O_D"}, "warn", "Compare")  # fmt: skip
    assert out["proposed"] == 1, out
    row = next(
        r
        for r in g.store.select("gaia_dq_rules", {"asset_id": TXN, "is_current": True})
        if r["rule_type"] == "column_comparison"
    )
    admin.approve("dq_rule", row["rule_id"])
    job_run(g, assets=[TXN])
    c = admin.dq_corrections([row["rule_id"]])[row["rule_id"]]
    assert c["guess"]
    return str(row["rule_id"]), c["why_not"]


def test_two_columns_that_contradict_each_other_say_which_to_look_at_and_why(g, admin) -> None:
    rid, why = _compared(g, admin, ">=")
    assert "The rule holds in 99." in why and "doesn't show" not in why
    assert "SHP_DT" in why
    assert not _fixes(g, rid)  # few rows: the rule stays


def test_a_comparison_written_the_wrong_way_round_is_offered_the_other_way(g, admin) -> None:
    rid, why = _compared(g, admin, "<=")
    assert "the rule itself is probably wrong" in why
    (f,) = _fixes(g, rid)
    assert "Turn the comparison around" in f["summary"]
    assert json.loads(json.loads(f["edits_json"])["params_json"])["op"] == ">="
