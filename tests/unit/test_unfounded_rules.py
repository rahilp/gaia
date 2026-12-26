"""What a model drafts with no better reason than today's rows: every row follows it, and the next one breaks it."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.domain.contracts import DraftedRule
from gaia.services.quality.drafting import Keys, _no_reason, no_longer_asked
from gaia.services.quality.unfounded import Said, total_in, unfounded

MEAN = {
    "net": {"semantic_type": "amount", "business_name": "Net Amount"},
    "tax": {"semantic_type": "amount", "business_name": "Tax"},
    "fees": {"semantic_type": "amount", "business_name": "Fees"},
    "pay_days": {"semantic_type": "quantity", "business_name": "Payment Days"},
    "born_month": {"semantic_type": "quantity", "business_name": "Birth Month"},
    "acct_no": {"semantic_type": "identifier", "business_name": "Account Number"},
    "last_day": {"semantic_type": "date", "business_name": "Contract End"},
    "sold_on": {"semantic_type": "date", "business_name": "Sale Date"},
}


def _rule(kind: str, column: str | None = None, **params: Any) -> DraftedRule:
    return DraftedRule(id="r", type=kind, column=column, params=params, rationale="", confidence=0.9)  # type: ignore[arg-type]


def _sql(condition: str) -> DraftedRule:
    return _rule("custom_sql", row_condition=condition)


@pytest.mark.parametrize(
    ("rule", "wrong"),
    [
        (_sql("pay_days % 15 = 0"), True),
        (_sql("MOD(pay_days, 15) = 0"), True),
        (_sql("net >= 100"), True),
        (_sql("net BETWEEN 20 AND 900"), True),
        (_sql("net >= 0"), False),
        (_sql("net >= tax"), False),
        (_rule("range", "net", min=100), True),
        (_rule("range", "net", min=0), False),
        (_rule("range", "off_pct", min=0, max=100), False),
        (_rule("range", "born_month", min=1, max=12), False),
        (_rule("not_future", "last_day"), True),
        (_rule("not_future", "sold_on"), False),
        (_rule("unique_combination", columns=["sold_on", "net"]), True),
        (_rule("unique_combination", columns=["acct_no", "sold_on"]), False),
        (_sql("net >= tax + fees"), True),
        (_sql("tax + fees <= net"), True),
        (_sql("net = tax + fees"), False),
    ],
)
def test_a_rule_needs_another_reason_than_todays_rows(rule: DraftedRule, wrong: bool) -> None:
    assert bool(unfounded(rule, MEAN, Said(), ["id"])) == wrong


def test_a_limit_someone_stated_stays_and_a_guessed_one_goes() -> None:
    assert unfounded(_sql("pay_days % 15 = 0"), MEAN, Said(numbers={15.0})) is None
    assert unfounded(_rule("range", "net", min=100), MEAN, Said(numbers={100.0})) is None
    days = _rule("range", "pay_days", min=1, max=7)
    assert unfounded(days, MEAN, Said()) is None and days.params == {"min": 1}
    # the one that waits with the guessed limit is taken back
    assert _no_reason(_rule("range", "pay_days", min=1, max=7), MEAN, Said(), Keys([], {}, {}))
    assert unfounded(_sql("net >= tax + fees"), MEAN, Said(together=[{"net", "tax", "fees"}])) is None
    assert unfounded(_rule("unique_combination", columns=["sold_on"]), MEAN, Said()) is None  # no key known


@pytest.mark.parametrize(
    "sql", ["net = tax + fees", "ABS(net - (tax + fees)) <= 0.01", "ROUND(tax + fees, 2) = net"]
)
def test_what_follows_from_a_total_is_not_asked_again(sql: str) -> None:
    total = total_in(_sql(sql))
    assert total == ("net", {"tax", "fees"})
    said = Said(sums=[total])
    assert unfounded(_rule("column_comparison", "net", left="net", op=">=", right="tax"), MEAN, said)
    assert unfounded(_rule("column_comparison", "fees", left="fees", op="<=", right="net"), MEAN, said)
    assert (
        unfounded(_rule("column_comparison", "fees", left="fees", op="<=", right="tax"), MEAN, said) is None
    )


def test_a_waiting_check_of_the_wrong_table_goes_once_the_link_is_known() -> None:
    keys = Keys(["claim_id"], {"agent_id": ("c.s.agents", "agent_id")}, {"c.s.agents": ["agent_id"]})
    wrong = _rule("referential", "agent_id", ref_asset="c.s.calls", ref_column="agent_id")
    assert "points to c.s.agents" in str(no_longer_asked(wrong, "claims", None, keys, []))
    right = _rule("referential", "agent_id", ref_asset="c.s.agents", ref_column="agent_id")
    assert no_longer_asked(right, "claims", None, keys, []) is None


def test_a_limit_in_an_approved_meaning_is_a_reason() -> None:
    def mean(
        status: str, says: str = "Speed in km/h. The device never reports more than 120."
    ) -> dict[str, Any]:
        speed = {"semantic_type": "quantity", "business_name": "Speed", "description": says, "status": status}
        return {**MEAN, "speed": speed}

    keys = Keys([], {}, {})
    for rule in (_rule("range", "speed", min=0, max=120), _sql("speed <= 120"), _sql("speed % 120 = 0")):
        assert _no_reason(rule, mean("approved"), Said(), keys) is None
        assert _no_reason(rule, mean("proposed"), Said(), keys)  # Gaia's own draft can repeat today's values
    assert _no_reason(
        _rule("range", "net", min=0, max=120), mean("approved"), Said(), keys
    )  # another column's
    cold = mean("published", "Between -40 and 60 degrees.")
    assert _no_reason(_rule("range", "speed", min=-40, max=60), cold, Said(), keys) is None
