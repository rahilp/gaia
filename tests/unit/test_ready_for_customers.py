"""What a walk through the live app turned up (D-227): figures, times and errors that read wrong."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from gaia.adapters.databricks.catalog import DatabricksContextCollector
from gaia.domain import AssetRef
from gaia.domain.scrub import error_of_trace, plain_error, scrub_error
from gaia.ui import asks, job_status, screens, steps
from gaia.ui.audit_page import humanize
from gaia.ui.model import _n


def test_an_error_from_spark_keeps_what_is_wrong_and_loses_the_rest() -> None:
    said = plain_error(
        "[TABLE_OR_VIEW_NOT_FOUND] The table or view `a`.`b`.`company` cannot be found. Verify the spelling and "
        "correctness of the schema and catalog.\nSearch path: [x]. SQLSTATE: 42P01; line 1 pos 198;\n'P"
    )
    assert said == "The table or view `a`.`b`.`company` cannot be found."
    assert plain_error("Not allowed here.\n\nJVM stacktrace:\norg.apache.spark") == "Not allowed here."
    assert plain_error(None) == ""


def test_an_apostrophe_is_not_a_quote_and_quoted_values_stay_hidden() -> None:
    assert (
        scrub_error("Gaia's records don't match Databricks' own")
        == "Gaia's records don't match Databricks' own"
    )
    said = scrub_error("Gaia's value 'Ana Smith' isn't in 'Bob Jones'")
    assert "Ana" not in said and "Bob" not in said and "Gaia's" in said and "isn't" in said


def test_counts_of_things_with_their_own_plural() -> None:
    assert _n(1, "set of matching rules") == "1 set of matching rules"
    assert _n(3, "set of matching rules") == "3 sets of matching rules"


def test_times_are_in_the_readers_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(job_status, "zone", lambda: ZoneInfo("America/New_York"))
    assert screens._near("2020-12-24T15:26:00Z") == "Dec 24 2020, 10:26 EST"
    assert screens._near("") == ""
    at = datetime.now(UTC).astimezone(ZoneInfo("America/New_York"))
    said = job_status.said({"cron": "0 0 6 * * ?", "timezone": "UTC"})
    assert said.startswith("Every day, 0") and said.endswith(at.tzname() or "") and "06:00" not in said
    assert job_status.said({"every_minutes": 15}) == "Every 15 minutes"


def test_a_rule_that_could_not_run_is_told_apart_from_one_that_fails() -> None:
    assert steps._why_not({"samples_json": '{"error": "no such table"}'}) == "no such table"
    assert steps._why_not({"samples_json": '[{"a": 1}]'}) == steps._why_not({"samples_json": None}) == ""


def test_audit_words_spell_out_short_names() -> None:
    assert humanize("dq_rules") == "Quality rules" and humanize("kpi_differences") == "KPI differences"
    assert humanize("source_ai") == "Source AI"


def test_lineage_gaia_may_not_read_is_not_said_to_be_empty() -> None:
    def refuse(*_: object, **__: object) -> None:
        raise RuntimeError("[INSUFFICIENT_PERMISSIONS] Insufficient privileges")

    c = DatabricksContextCollector.__new__(DatabricksContextCollector)
    c.runner, c.lineage_days = SimpleNamespace(query=refuse), 90  # type: ignore[assignment]
    assert c.lineage(AssetRef.parse("a.b.c")).unread


def test_every_kind_that_waits_has_a_tab_on_to_review() -> None:
    from gaia.services.items import ITEM_TYPES

    assert {t for _, types in screens.QUEUE_GROUPS.values() for t in types} == set(ITEM_TYPES)


def test_a_long_error_is_hidden_before_it_is_cut() -> None:
    assert "Unit" not in plain_error("bad value 'Unit line 3 pos 4, Jane Doe' in the file")
    assert "Jane" not in plain_error("bad value 'Unit line 3 pos 4, Jane Doe' in the file")


def test_the_log_is_never_called_intact_when_nothing_is_sealed() -> None:
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    def page(last: dict, seals: dict) -> None:
        from gaia.ui import audit_page

        audit_page._verdict(last, [], [], seals)

    assert st
    ok = {"passed": True, "at": "2026-01-02T10:00:00+00:00"}
    none = AppTest.from_function(
        page, kwargs={"last": {**ok, "rows_checked": 9, "unsealed_rows": 9}, "seals": {}}
    )
    said = none.run().markdown[0].value
    assert "No entries are sealed yet" in said and "intact" not in said
    first = AppTest.from_function(
        page,
        kwargs={
            "last": {**ok, "rows_checked": 9, "unsealed_rows": 9},
            "seals": {"to_at": "2026-01-02T04:00:00+00:00"},
        },
    )
    said = first.run().markdown[0].value  # the check ran, then wrote the first seal
    assert "First entries sealed" in said and "No entries are sealed" not in said and "intact" not in said
    for count, empty, want, never in (
        (2, 1, "The seal before it held no entries", "intact"),  # the first seal was made on the first day
        (3, 0, "The log is sealed up to", "First entries sealed"),
    ):
        seals = {"to_at": "2026-01-02T04:00:00+00:00", "count": count, "empty": empty}
        at = AppTest.from_function(
            page, kwargs={"last": {**ok, "rows_checked": 9, "unsealed_rows": 9}, "seals": seals}
        )
        said = at.run().markdown[0].value
        assert want in said and never not in said
    some = AppTest.from_function(
        page, kwargs={"last": {**ok, "rows_checked": 14, "unsealed_rows": 9}, "seals": {}}
    )
    said = some.run().markdown[0].value
    assert "Every sealed entry matches its seal" in said and "9 newer entries" in said


def test_the_deployed_app_sends_no_usage_to_streamlit() -> None:
    import tomllib

    from gaia.ui.theme import config_toml

    assert tomllib.loads(config_toml())["browser"]["gatherUsageStats"] is False


def test_a_score_is_never_rounded_up_to_perfect() -> None:
    from gaia.ui.screens import _score

    assert [_score(x) for x in (1.0, 0.99999, 0.9995, 0.29, 0.0)] == [
        "100.0%",
        "99.9%",
        "99.9%",
        "29.0%",
        "0.0%",
    ]


def test_a_colleagues_question_is_shown_to_the_one_who_is_asked() -> None:
    from gaia.ui.asks import asked_by_someone

    r = {"status": "needs_owner", "review_note": "old\n[2026-01-02 10:00 eng@x] Is this\nthe home ZIP?"}
    assert "eng@x asks: Is this\nthe home ZIP?" in asked_by_someone(r, "owner@x")
    assert asked_by_someone(r, "ENG@x") == "" and asked_by_someone({**r, "status": "proposed"}) == ""
    assert "A colleague asks: Which one?" in asked_by_someone({**r, "review_note": "Which one?"}, "owner@x")


def test_the_app_brings_its_own_fonts() -> None:
    """No request to a font service: a customer's network may block it, and it would tell others who uses Gaia."""
    from gaia.ui import theme

    css = theme.font_css()
    assert css.count("@font-face") == 5 and "url(data:font/woff2;base64," in css
    said = css + theme.CSS + theme.config_toml() + "".join(theme.env().values())
    assert "googleapis" not in said and "gstatic" not in said


def test_a_failed_reset_says_what_went_wrong_not_sparks_advice() -> None:
    said = error_of_trace(
        "Traceback (most recent call last):\n  File reset.py, line 1, in run\nValueError: first\n\n"
        "The above exception was the direct cause of the following exception:\n\n"
        "Traceback (most recent call last):\n  File reset.py, line 2, in run\n"
        "pyspark.errors.exceptions.connect.AnalysisException: [SCHEMA_NOT_FOUND] The schema `a`.`b` cannot be "
        "found. Verify the spelling and correctness of the schema and catalog.\n"
        "To tolerate the error on drop use DROP SCHEMA IF EXISTS. SQLSTATE: 42704"
    )
    assert (
        said.startswith("The schema `a`.`b` cannot be found. If Gaia")
        and "Verify" not in said
        and "DROP" not in said
    )
    assert error_of_trace("compute went away") == "compute went away"


def test_a_column_nothing_fills_is_asked_about_in_those_words():
    """D-240: "Is this where it should come from?" makes no sense where Gaia found nothing."""
    from gaia.ui.workbench import _how

    row = {"target_entity": "t", "target_column": "email", "transform_type": "unmapped", "status": "proposed"}
    said = asks.ask_for("mapping", row)
    assert said is not None and "Should it stay empty?" in said.question
    assert _how(row, "") == "No source found yet" and _how({**row, "status": "approved"}, "") == "Stays empty"


def test_a_missing_schema_says_who_makes_it() -> None:
    said = plain_error(
        "[SCHEMA_NOT_FOUND] The schema `acme`.`governance` cannot be found. Verify the spelling and correctness "
        "of the schema and catalog. SQLSTATE: 42704"
    )
    assert said.startswith("The schema `acme`.`governance` cannot be found. If Gaia should write there")
    assert "Settings, Grants" in said and "42704" not in said and plain_error(said) == said


def test_a_column_the_grouping_fills_says_so() -> None:
    """D-269: a count has no source column, and "nothing found" beside a count that works is wrong."""
    from gaia.ui.screens import _no_alias
    from gaia.ui.workbench import _grouped, _how

    w = {
        "grouping": [
            {
                "aggregates_json": '[{"target_column": "order_count", "expr": "COUNT(*)"}, '
                '{"target_column": "revenue", "expr": "SUM(o.amount)"}]'
            }
        ]
    }
    does = _grouped(w)
    assert _how({"transform_type": "unmapped"}, "", does["order_count"]) == "Counted when rows are grouped"
    assert _how({"transform_type": "direct"}, "", does["revenue"]) == "Added up when rows are grouped"
    assert _no_alias("DATE_TRUNC('MONTH', loads.load_date)") == "DATE_TRUNC('MONTH', load_date)"
    assert _no_alias("`o`.`id`") == "`id`" and _no_alias("0.5 * o.x") == "0.5 * x"


def test_the_words_a_person_typed_stay_readable_in_the_answer() -> None:
    from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
    from gaia.domain.scrub import scrub_error
    from gaia.services.quality.drafting import _own_words

    schema = TableSchema(asset=AssetRef.parse("a.b.c"), columns=[ColumnSchema(name="total", data_type="int")])
    said = _own_words(
        "No column 'mileage' here, only 'total'. 'Jane Roe' is a value.", "mileage is positive", schema
    )
    assert scrub_error(said) == "No column “mileage” here, only “total”. '<value>' is a value."
