"""What Gaia says about a rule: percentages that aren't rounded to nothing, a recommendation with its reason, ranges
that follow the values, and evidence in words."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gaia.domain.assets import AssetRef, ColumnProfile, TableProfile
from gaia.domain.contracts import DraftedRule
from gaia.domain.rule_words import offer, reworded, share
from gaia.services.quality.advice import recommend
from gaia.services.quality.baseline import whole_of
from gaia.services.quality.drafting import follow_scale
from gaia.ui import evidence_words, screens
from gaia.ui.rule_rows import caption, lines, why_hidden


@pytest.mark.parametrize(
    ("n", "of", "says"),
    [
        (2, 7200, "less than 0.1%"),
        (7198, 7200, "more than 99.9%"),
        (0, 7200, "0.0%"),
        (28, 8040, "0.3%"),
        (5, 5, "100.0%"),
        (0, 0, "0.0%"),
    ],
)
def test_a_share_never_says_none_when_there_are_some(n: int, of: int, says: str) -> None:
    assert share(n, of) == says


def _row(bad: int, seen: int, **more: object) -> dict[str, object]:
    return {"rule_type": "range", "dryrun_rows_failed": bad, "dryrun_rows_checked": seen, **more}


def test_the_recommendation_follows_how_many_rows_break_it() -> None:
    assert recommend(_row(0, 100)) is None and recommend(_row(0, 0)) is None
    few = recommend(_row(6, 1985))
    assert few and few.verdict == "approve" and few.reason.startswith("99.7% of the rows follow it")
    third = recommend(_row(56993, 170820))  # an early arrival is how the data is, not 57,000 mistakes
    assert third and third.verdict == "reject" and "33.4%" in third.reason
    fix = SimpleNamespace(summary="Allow up to 2,375.", edits={"params_json": "{}"})
    wider = recommend(_row(1, 900), fix)
    assert wider and wider.verdict == "change" and wider.edits == {"params_json": "{}"}
    assert recommend(_row(5, 9, evidence_json=json.dumps(["dry run: could not run (x)"]))) is None


def _profile(lo: float, hi: float, name: str = "on_time_rate") -> TableProfile:
    col = ColumnProfile(
        column_name=name, data_type="double", min_value=str(lo), max_value=str(hi), distinct_count=50
    )
    return TableProfile(asset=AssetRef.parse("c.s.t"), row_count=100, columns=[col])


def _range(top: float, column: str = "on_time_rate") -> DraftedRule:
    return DraftedRule(
        id="r",
        type="range",
        column=column,
        params={"min": 0, "max": top},
        severity="warn",
        description="d",
        rationale="r",
        confidence=0.9,
    )


def test_a_share_is_checked_on_the_scale_its_values_have() -> None:
    of_one, of_hundred = _profile(0.2, 0.98), _profile(20, 98)
    assert whole_of(of_one.columns[0]) == 1 and whole_of(of_hundred.columns[0]) == 100
    r = _range(100)
    assert follow_scale(r, of_one, {}) and r.params["max"] == 1
    r = _range(1)
    assert follow_scale(r, of_hundred, {}) and r.params["max"] == 100
    assert follow_scale(_range(1), of_one, {}) is None  # it fits already
    other = _range(100, "weight")
    assert follow_scale(other, _profile(0.2, 0.9, "weight"), {}) is None  # nothing says it is a share


def test_a_persons_sentence_follows_the_number_they_changed() -> None:
    def sql(cond: str) -> dict[str, str]:
        return {"rule_type": "custom_sql", "params_json": json.dumps({"row_condition": cond})}

    old = {**sql("PAY <> 'CARD' OR AMT >= 15"), "origin": "words", "description": "A card pays at least 15."}
    assert reworded(old, sql("PAY <> 'CARD' OR AMT >= 12")) == "A card pays at least 12."
    assert reworded(old, sql("PAY <> 'CASH' OR AMT >= 12")) is None  # more than a number
    assert offer(old, sql("AMT > 3")) == "A card pays at least 15."  # theirs to correct
    drafted = {**old, "origin": "ai"}
    assert offer(drafted, sql("AMT > 3")) == "Every row meets this condition: AMT > 3"


def test_hidden_values_are_called_hidden_and_the_same_line_comes_once() -> None:
    got = {"samples": [{"ID": "A9999", "V": "X"}] * 5, "rows_failed": 6, "hidden": {"ID": "personal"}}
    rule = {"rule_type": "accepted_values", "column_name": "V"}
    assert lines(got, rule) == [{"ID": "Hidden", "V": "X", "Rows like this": 5}]
    says = caption(got, rule)
    assert says.startswith("5 of the 6 rows") and "ID is hidden because it looks like personal data." in says
    shape = {"samples": [{"V": "999-99"}], "rows_failed": 1, "hidden": {"V": "unchecked"}}
    assert lines(shape, {**rule, "rule_type": "pattern"}) == [{"V": "Hidden, written like 999-99"}]
    assert why_hidden({"V": "unchecked"}) == "Gaia can't tell whether V is personal, so it is hidden."
    twice = {"samples": [{"V": None, "n": 4}], "rows_failed": 3}
    assert lines(twice, {"rule_type": "unique", "column_name": "V"}) == [
        {"V": "(blank)", "Rows with this value": "4"}
    ]


def test_what_a_person_wrote_has_no_percentage_whatever_kind_it_is() -> None:
    mine = {"proposed_by": "user:a@x.example", "confidence": 1.0, "origin": "manual"}
    assert (
        screens.by_a_person("dq_rule", mine) and screens.why_title("dq_rule", mine) == "Who wrote it and why"
    )
    assert screens.by_a_person("map_filter", {"proposed_by": "user:a@x.example", "confidence": None})
    put_back = {"proposed_by": "user:a@x.example", "confidence": 0.8, "origin": "ai"}
    assert not screens.by_a_person("dq_rule", put_back)  # Gaia's draft, to decide on again
    assert screens.by_a_person("gov_control", mine)  # an access change someone asked for is theirs
    assert screens.why_title("dq_rule", put_back) == "Why Gaia thinks so"


def test_evidence_has_no_statistics_in_it() -> None:
    said = " ".join(
        evidence_words.lines(
            ["Observed p0.1 to p99.9, widened by a margin.", "profile: p0.1 5929.38, p99.9 88000.5"]
        )
    )
    assert said and "p0.1" not in said and "p99" not in said and "margin" not in said


def test_one_yardstick_for_a_draft_and_for_an_approved_rule() -> None:
    from gaia.services.quality.advice import too_many

    for bad in (1, 50, 199, 200, 201, 900):
        got = recommend(_row(bad, 1000))
        assert got is not None and (got.verdict == "reject") == too_many(bad, 1000)
    assert not too_many(0, 0)
