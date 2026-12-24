"""What a person reads when Gaia asks something, and what it must not claim (D-222)."""

import pytest
from pydantic import ValidationError

from gaia.domain.assets import ColumnProfile
from gaia.domain.config import GovernanceConfig, is_group
from gaia.domain.contracts import MappingDecision
from gaia.domain.intent import ObjRef
from gaia.domain.mapping import TargetModel
from gaia.domain.sensitivity import NAME_PATTERNS, Verdict
from gaia.services.governance import _reason, said_kind
from gaia.services.intent.catalog import Catalog
from gaia.services.items import ITEM_TYPES
from gaia.services.mapping import checkwords
from gaia.services.mapping.candidates import Candidate, SourceColumn
from gaia.services.mapping.project import Project
from gaia.services.mapping.propose import by_alias, driving_source, fill_direct_expr
from gaia.services.mapping.reads import only_counts
from gaia.services.masking import Sensitivity
from gaia.services.quality.correct import by_hand
from gaia.services.semantics.words import formula_words
from gaia.services.settings import plain_errors
from gaia.ui import asks
from gaia.ui.intent import _examples
from gaia.ui.model import unmasked


@pytest.mark.parametrize("item_type", list(ITEM_TYPES))
def test_every_decision_says_what_is_asked_and_what_each_answer_does(item_type) -> None:
    a = asks.ask_for(item_type, {"asset_id": "c.s.orders", "name": "Sales", "column_name": "amt"})
    assert a is not None and a.question.endswith("?")
    assert a.why and a.approve and a.reject and a.approve != a.reject


# personal data ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("sql", "counts"),
    [
        ("COUNT(DISTINCT t.LYLTY_NO)", True),
        ("count(t.a) + 1", True),
        ("COUNT_IF(t.a = 1)", True),
        ("APPROX_COUNT_DISTINCT(t.a)", True),
        ("MAX(t.a)", False),
        ("SUM(t.a) / COUNT(t.a)", False),
        ("t.a", False),
        ("1", False),
        ("", False),
    ],
)
def test_a_count_shows_nobodys_values(sql, counts) -> None:
    assert only_counts(sql) is counts


def _sens(meaning):
    s = Sensitivity.__new__(Sensitivity)
    s._meanings = {"c.s.t": {"str_nm": meaning}}
    return s


@pytest.mark.parametrize(
    ("reasons", "meaning", "alone"),
    [
        (("name:person_name", "stored"), {"pii": "none", "status": "proposed"}, True),
        (("name:person_name", "meaning:type=name"), {"pii": "none", "status": "published"}, True),
        (("name:person_name",), {"pii": "possible", "status": "proposed"}, False),
        (("name:person_name",), {"pii": "none", "status": "rejected"}, False),
        (("name:person_name", "tag:pii"), {"pii": "none", "status": "approved"}, False),
        (("name:email",), {"pii": "none", "status": "approved"}, False),
        (("stored",), {"pii": "none", "status": "approved"}, False),
        (("name:person_name",), None, False),
    ],
)
def test_a_stores_name_is_not_a_persons_name(reasons, meaning, alone) -> None:
    assert _sens(meaning).name_alone("c.s.t", "STR_NM", Verdict(True, reasons)) is alone


def test_why_a_mask_is_suggested_reads_as_words() -> None:
    for kind in NAME_PATTERNS:
        said = said_kind(kind)
        assert "_" not in said and not said.endswith("numbers numbers")
    assert said_kind(None) == "personal values" and said_kind("account_number") == "account numbers"
    assert _reason("meaning:pii=possible") == "Its meaning says it may be personal"
    assert _reason("meaning:pii=likely") == "Its meaning says it is personal"
    assert _reason("name:email") == "Its name is one used for email addresses"


def test_columns_left_without_a_mask_are_counted_only_when_a_choice_is_missing() -> None:
    skipped = {"Choose who sees values first (Settings → Modules → Governance).": 3, "Already masked": 2}
    assert unmasked({"skipped": skipped}) == 3 and unmasked(None) == 0 and unmasked({}) == 0


def test_a_person_is_no_group_and_the_error_says_so_without_the_field_name() -> None:
    assert is_group("retail-analysts") and not is_group("ana@x.example") and not is_group("")
    with pytest.raises(ValidationError) as x:
        GovernanceConfig(clear_groups=["ana@x.example"])
    (said,) = plain_errors(x.value, "governance").values()
    assert said == "Choose groups only. Gaia doesn't give access to one person or a service principal."


# data quality ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("rule_type", "column", "can"),
    [
        ("accepted_values", "STS", True),
        ("not_null", "STS", True),
        ("referential", "STS", True),
        ("freshness", None, False),
        ("column_comparison", None, False),
        ("freshness", "LOAD_TS", False),
    ],
)
def test_a_correction_is_offered_only_where_one_can_be_made(rule_type, column, can) -> None:
    assert by_hand({"rule_type": rule_type, "column_name": column}) is can


# mapping ---------------------------------------------------------------------------------------------------
def _col(asset: str, column: str, distinct: int, rows: int) -> SourceColumn:
    p = ColumnProfile(
        column_name=column,
        data_type="int",
        row_count=rows,
        null_count=0,
        null_rate=0.0,
        distinct_count=distinct,
        unique_ratio=distinct / rows,
    )
    return SourceColumn(f"c.s.{asset}", asset, column, "int", None, p)


def _project(columns: list[dict]) -> Project:
    model = TargetModel.model_validate({"target": "store_sales", "columns": columns})
    return Project("p", "p", model, ["c.s.stores", "c.s.tickets"], "a@x")


KEY = {"name": "store_no", "type": "int", "business_key": True}


def test_a_summary_starts_from_the_table_it_adds_up() -> None:
    stores, tickets = _col("stores", "no", 30, 30), _col("tickets", "store", 30, 6000)
    cands = {
        "store_no": [Candidate(stores, 0.9, {}), Candidate(tickets, 0.9, {})],
        "total_sales": [Candidate(_col("tickets", "amt", 5000, 6000), 0.8, {})],
        "sales": [Candidate(_col("tickets", "amt", 5000, 6000), 0.8, {})],
        "store_name": [Candidate(_col("stores", "nm", 30, 30), 0.9, {})],
    }
    summary = _project([KEY, {"name": "total_sales", "type": "decimal(12,2)"}])
    assert driving_source(summary, cands) == "c.s.tickets"
    plain = _project([KEY, {"name": "store_name", "type": "string"}])
    assert driving_source(plain, cands) == "c.s.stores"


def test_a_full_table_name_in_the_sql_becomes_its_alias_but_not_in_text() -> None:
    src = [_col("tickets", "store", 3, 9)]
    assert by_alias("SUM(c.s.tickets.amt)", src) == "SUM(tickets.amt)"
    assert by_alias("SUM(`c`.`s`.`tickets`.amt)", src) == "SUM(tickets.amt)"
    assert by_alias("CONCAT('c.s.tickets.x', tickets.amt)", src) == "CONCAT('c.s.tickets.x', tickets.amt)"
    assert by_alias("other.c.s.tickets.amt", src) == "other.c.s.tickets.amt"
    d = MappingDecision(
        target_column="x",
        transform_type="cast",
        source_refs=["c.s.tickets.store"],
        transform_expr=None,
        confidence=0.9,
        rationale="r",
    )
    assert fill_direct_expr(d, src, "bigint").transform_expr == "CAST(tickets.store AS bigint)"


def test_a_failed_check_says_what_it_found() -> None:
    assert checkwords.why("row_count", {"ok": True}) == ""
    said = checkwords.why(
        "row_count",
        {"ok": False, "target_rows": 30, "driving_rows": 6000, "driving_source": "c.s.tickets"},
    )
    assert said == "The new table has 30 rows, and 6,000 were expected from s.tickets."


# KPIs ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("sql", "words"),
    [
        ("SUM(a - b) / 100", "a less b, divided by 100"),
        ("SUM(a - b - c)", "a less b and c"),
        ("SUM(a) - SUM(b) - SUM(c)", "Total a less total b less total c"),
        ("(SUM(a) - SUM(b)) / SUM(c)", "(SUM(a) - SUM(b)) / SUM(c)"),  # words would read two ways
    ],
)
def test_a_formula_in_words_reads_one_way(sql, words) -> None:
    assert formula_words(sql, {}) == words


# Home ------------------------------------------------------------------------------------------------------
def test_goal_examples_are_about_this_persons_own_tables() -> None:
    def table(schema: str, name: str) -> ObjRef:
        return ObjRef(kind="table", id=f"c.{schema}.{name}", label=name, group=f"c.{schema}")

    cat = Catalog(
        objects=[
            ObjRef(kind="schema", id="c.erp", label="erp"),
            ObjRef(kind="schema", id="c.web", label="web"),
            table("erp", "cust"),
            table("web", "orders"),
            table("web", "customers"),
        ]
    )
    mine = _examples(cat, False, {"c.web.orders": 2, "c.web.customers": 9})
    assert mine == [
        "Document what the tables in @web mean",
        "Check data quality on @customers",
    ]
    assert "Connect a system" in _examples(cat, True, None) and "Connect a system" not in mine
