"""The columns of a typed rule come from its SQL: nobody lists them by hand."""

from __future__ import annotations

import pytest

from gaia.services.rule_inputs import work_out

HDR, DTL = "shop.pos.txn_hdr", "shop.pos.txn_dtl"
COLUMNS = {
    f"{HDR}.TXN_ID": "Transaction ID",
    f"{HDR}.AMT": "Transaction Amount",
    f"{HDR}.STS_CD": "Transaction Status",
    f"{DTL}.TXN_ID": "Transaction ID",
    f"{DTL}.LN_AMT": "Line Amount",
    f"{DTL}.Net Price": "Net Price",
}


@pytest.mark.parametrize(
    "said", ["pos.txn_hdr.AMT", "txn_hdr.amt", "AMT", f"{HDR}.AMT", "{AMT}", "{transaction_amount}"]
)
def test_a_column_is_found_however_it_is_written(said: str) -> None:
    got = work_out(f"{said} >= 300", COLUMNS)
    (x,) = got.inputs
    assert (x.column, x.sure, x.term) == (f"{HDR}.AMT", True, "Transaction Amount")
    assert got.sql == f"{{{x.name}}} >= 300" and not got.problem


def test_the_rest_of_the_sql_stays_as_it_was_typed() -> None:
    got = work_out(
        "coalesce( pos.txn_hdr.AMT, 0 )>=300  and STS_CD rlike '^{a}\\\\d{5}$' or AMT is null", COLUMNS
    )
    assert got.sql == "coalesce( {amt}, 0 )>=300  and {sts_cd} rlike '^{a}\\\\d{5}$' or {amt} is null"
    assert [x.column for x in got.inputs] == [f"{HDR}.AMT", f"{HDR}.STS_CD"]


def test_two_tables_with_the_column_are_told_apart_by_the_others() -> None:
    got = work_out("TXN_ID is not null and AMT > 0", COLUMNS)
    assert [x.column for x in got.inputs] == [f"{HDR}.TXN_ID", f"{HDR}.AMT"]


def test_gaia_says_when_it_guesses_and_what_else_it_may_be() -> None:
    (x,) = work_out("TXN_ID is not null", COLUMNS).inputs
    assert not x.sure and x.options[:2] == [f"{HDR}.TXN_ID", f"{DTL}.TXN_ID"]
    (x,) = work_out("TXN_ID is not null", COLUMNS, table=DTL).inputs
    assert x.sure and x.column == f"{DTL}.TXN_ID"
    (x,) = work_out("{amount} > 300", COLUMNS).inputs  # no column has that name: the nearest ones
    assert not x.sure and x.column == f"{HDR}.AMT" and f"{DTL}.LN_AMT" in x.options
    (x,) = work_out("{colour} = 'red'", COLUMNS).inputs
    assert x.column is None and set(x.options) == set(COLUMNS)  # a person picks one of all


def test_what_is_known_already_stays() -> None:
    (x,) = work_out("{status} = 'A'", COLUMNS, known={"status": f"{HDR}.STS_CD"}).inputs
    assert x.sure and x.column == f"{HDR}.STS_CD" and x.name == "status"


def test_a_column_picked_by_a_person_is_used_for_the_name_they_typed() -> None:
    (x,) = work_out("TXN_ID is not null", COLUMNS, known={"txn_id": f"{DTL}.TXN_ID"}).inputs
    assert x.sure and x.column == f"{DTL}.TXN_ID"


def test_sql_that_cannot_be_read_says_so() -> None:
    assert "can't read this SQL" in work_out("AMT >", COLUMNS).problem
