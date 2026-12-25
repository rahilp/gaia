"""A guess isn't passed off as a fact, and a hidden value isn't passed off as a value (D-212). The names stand for a
kind of name, not for a list Gaia should know."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain.assets import (
    AssetRef,
    ColumnProfile,
    ColumnSchema,
    ColumnUsage,
    ContextPacket,
    KnownMeaning,
    QueryUsage,
    TableProfile,
    TableSchema,
    ValueCount,
)
from gaia.domain.config import PrivacyConfig
from gaia.domain.meanings import ColumnMeaningProposal
from gaia.domain.unfamiliar import unclear_name
from gaia.services.context import prompt_context
from gaia.services.masking import describe_shape, prompt_top_values, prompt_value
from gaia.services.meanings import (
    GUESS_CONFIDENCE,
    UNCLEAR_NOTE,
    UNUSED_NOTE,
    _proposal_row,
    backed,
    unit_shown,
)

ASSET = AssetRef.parse("c.s.t")


@pytest.mark.parametrize(
    "name",
    ["_c0", "value_2", "zkmdx", "KUNNR", "G", "tot_hlthg", "col", "x1", "HLTHPLN1", "QLACTLM2", "custacctno"],
)
def test_names_that_say_nothing(name: str) -> None:
    assert unclear_name(name)


@pytest.mark.parametrize(
    "name",
    ["order_total", "MBR_STS_CD", "birthYear", "N_ORDERS", "city", "nuovi_positivi", "fecha", "Straße", "氏名", "id",
     "customer_no", "width", "gas_kwh", "aangiftenummer", "kundennummer",
     "szczegoly", "ip_address", "tip_amount", "tolls_amount", "bmi", "gifts", "births", "widths"],
)  # fmt: skip
def test_names_that_say_something_in_any_language(name: str) -> None:
    assert not unclear_name(name)


def _packet(
    name: str,
    dtype: str = "bigint",
    *,
    values: tuple[str, ...] = ("1", "2"),
    sensitive: bool = False,
    **kw: Any,
) -> ContextPacket:
    prof = ColumnProfile(
        column_name=name, data_type=dtype, row_count=10, distinct_count=2, sensitive=sensitive,
        top_values=[ValueCount(value=v, count=5) for v in values], values_masked=True,
    )  # fmt: skip
    schema = TableSchema(
        asset=ASSET,
        comment=kw.get("table_comment"),
        columns=[ColumnSchema(name=name, data_type=dtype, comment=kw.get("comment"))],
    )
    return ContextPacket(
        schema=schema,
        profile=TableProfile(asset=ASSET, row_count=10, columns=[prof]),
        usage=QueryUsage(columns={name: ColumnUsage(aliases=kw.get("aliases", {}))}),
        known_meanings=kw.get("known", {}),
    )


def _row(store: Any, packet: ContextPacket, **kw: Any) -> dict[str, Any]:
    p = ColumnMeaningProposal(
        column_name=packet.schema_.columns[0].name, business_name=kw.pop("business_name", "Deductible"), description=kw.pop("description", "d"),
        semantic_type="amount", confidence=kw.pop("confidence", 0.95), pii="none", evidence=["e", "f"], **kw,
    )  # fmt: skip
    g = dataclasses.replace(gaia(store), llm_backend=type("B", (), {"name": "fake"})())
    return _proposal_row(g, packet, p.column_name, "bigint", p, "column_meanings.v4", "o@x", {})


def test_an_unclear_name_with_nothing_behind_it_is_a_question(store: Any) -> None:
    row = _row(store, _packet("mdxkf"))
    assert (row["status"], row["assigned_role"], row["confidence"]) == (
        "needs_owner",
        "owner",
        GUESS_CONFIDENCE,
    )
    assert "mdxkf" in row["question_for_owner"] and UNCLEAR_NOTE in json.loads(row["evidence_json"])
    asked = _row(store, _packet("mdxkf"), question_for_owner="Is this the deductible?")
    assert asked["question_for_owner"] == "Is this the deductible?"


def test_what_can_stand_behind_a_name() -> None:
    known = KnownMeaning(
        source="glossary",
        relation="glossary",
        business_name="Deductible",
        description="",
        semantic_type="other",
    )
    for good in (
        {"comment": "Medical deductible"},
        {"aliases": {"medical_deductible": 3}},
        {"known": {"mdxkf": [known]}},
        {"table_comment": "Claims by person. mdxkf: medical deductible"},
    ):
        assert backed(_packet("mdxkf", **good), "mdxkf"), good
    for comment in (
        "Number of times the patient was seen by a doctor",
        "Fecha de alta",
        "Kundennummer aus dem ERP",
    ):
        assert backed(_packet("mdxkf", comment=comment), "mdxkf"), comment
    many = _packet("mdxkf", "string", values=("Berlin", "Lisbon"))
    assert many.profile is not None
    many.profile.columns[0].distinct_count = 300
    assert backed(many, "mdxkf")
    assert not backed(_packet("mdxkf", "string", values=("Excellent", "Poor")), "mdxkf")  # answers to what?
    same = known.model_copy(update={"relation": "same_column_name"})
    assert backed(_packet("mdxkf", known={"mdxkf": [same]}), "mdxkf")
    assert not backed(_packet("_c0", known={"_c0": [same]}), "_c0")  # every table without a header has one
    for bad in (
        {"comment": "MDXKF"},
        {"aliases": {"mdxkf": 9}},
        {"aliases": {"mdxkf2": 1}},
        {"table_comment": "Holds mdxkf and others"},
    ):
        assert not backed(_packet("mdxkf", **bad), "mdxkf"), bad
    assert not backed(_packet("mdxkf", "string", values=("A", "B")), "mdxkf")  # codes explain nothing
    assert not backed(_packet("mdxkf", "string", values=("Aaaa", "Aaaaaa"), sensitive=True), "mdxkf")


def test_a_comment_has_to_say_something_and_the_draft_has_to_use_it(store: Any) -> None:
    for comment in (
        "deprecated",
        "do not use",
        "added by etl job",
        "varchar(20)",
        "imported from csv",
        "see spec",
    ):
        row = _row(store, _packet("mdxkf", comment=comment))
        assert row["question_for_owner"] and UNCLEAR_NOTE in json.loads(row["evidence_json"]), comment
    packet = _packet("mdxkf", comment="Yearly deductible for the family")
    used = _row(store, packet, description="Deductible of the family.")
    assert used["confidence"] == 0.95 and not used["question_for_owner"]
    ignored = _row(
        store, packet, business_name="Survey weight", description="Weight of the person in the sample."
    )
    assert ignored["confidence"] <= GUESS_CONFIDENCE and UNUSED_NOTE in json.loads(ignored["evidence_json"])
    assert not ignored["question_for_owner"]  # the comment is there to compare with: a reviewer can settle it


def test_a_clear_name_keeps_its_confidence(store: Any) -> None:
    row = _row(store, _packet("order_total"))
    assert (row["status"], row["confidence"], row["question_for_owner"]) == ("proposed", 0.95, None)


def test_a_unit_nobody_gave_is_a_guess(store: Any) -> None:
    row = _row(store, _packet("electricity_per_capita"), unit="TWh per person")
    assert row["confidence"] == GUESS_CONFIDENCE and "TWh per person" in row["evidence_json"]
    alt = {"business_name": "Other", "confidence": 0.5}
    row = _row(store, _packet("electricity_per_capita"), unit="TWh", alternatives=[alt])
    said = _row(store, _packet("price"), description="Price in US dollars.")
    assert said["confidence"] == GUESS_CONFIDENCE and "dollars" in said["evidence_json"]
    assert row["status"] == "proposed"  # still an engineer's to check: only the unit is in doubt
    for name, unit, kw in (
        ("electricity_kwh", "kWh", {}),
        ("electricity", "kWh", {"comment": "Use in kWh"}),
        ("trip_time_min", "minutes", {}),
        ("weight_g", "grams", {}),
        ("duration_ms", "milliseconds", {}),
        ("temp_c", "degrees Celsius", {}),
        ("price_eur", "euros", {}),
        ("speed_kmh", "km/h", {}),
        ("price", "currency", {}),
        ("visits", "count", {}),
        ("price", None, {}),
    ):
        assert unit_shown(_packet(name, **kw), name, unit), name


def test_a_hidden_value_never_looks_like_a_value() -> None:
    assert describe_shape("9999") == "[4 digits]"
    assert describe_shape("AB-9") == "[2 capitals]-[1 digit]"
    assert describe_shape("Aaaa a") == "[4 letters, capitalized] [1 letter]"
    assert describe_shape("1987") == "[4 digits]"  # even a value nobody masked yet
    assert describe_shape(",".join("9" * 8)) == "[1 digit]," * 6 + "[...]"
    assert describe_shape("2024-01-02 03:04:05").endswith(":[2 digits]")
    on, off = PrivacyConfig(), PrivacyConfig(mask_pii=False)
    assert prompt_value("1987", sensitive_column=True, privacy=on) == "[4 digits]"
    assert prompt_value("9999", sensitive_column=False, privacy=on) == "9999"  # a real 9999 stays one
    assert "[" in str(prompt_value("ann@x.io", sensitive_column=False, privacy=on))
    assert prompt_value("1987", sensitive_column=True, privacy=off) == "1987"
    got = prompt_top_values(
        [{"value": "1987", "count": 2}, {"value": "1990", "count": 1}, {"value": None, "count": 4}],
        sensitive_column=True,
        privacy=on,
    )
    assert got == [{"value": "[4 digits]", "count": 3}, {"value": None, "count": 4}]
    kept = prompt_top_values(
        [{"value": "9999", "count": 2}], sensitive_column=True, privacy=off, stored_masked=True
    )
    assert kept[0]["value"] == "[4 digits]"  # masking is off now, but this was kept masked


def test_the_prompt_says_hidden() -> None:
    p = _packet("birth_year", values=("9999",), sensitive=True)
    assert p.profile is not None
    p.profile.columns[0].pattern_shapes = [ValueCount(value="9999", count=10)]
    ctx = prompt_context(p, PrivacyConfig(), verdicts=None, approved_types={"birth_year": "email"})
    col = ctx["columns"][0]
    assert col["pattern_shapes"] == [{"value": "[4 digits]", "count": 10}]
    assert "9999" not in json.dumps(ctx) and "hidden_values" in ctx


def test_approve_all_leaves_out_what_the_second_model_was_not_sure_of() -> None:
    from gaia.ui.screens import _doubted

    said = lambda v: _doubted({"second_opinion": {"verdict": v}})  # noqa: E731
    assert said("unsure") and said("disagree") and not said("agree") and not _doubted({})


def test_codes_come_with_a_guess_to_correct_and_never_in_the_description(store: Any) -> None:
    from gaia.domain.questions import CODES, code_guesses, code_note

    kw = {"question_for_owner": "What do R and W mean?", "description": "The kind of customer."}
    guesses = [{"value": "R", "meaning": "Retail; shop"}, {"value": "W", "meaning": "Wholesale"}]
    row = _row(
        store, _packet("customer_kind"), code_guesses=[*guesses, {"value": "7", "meaning": "Gold"}], **kw
    )
    assert code_guesses(row) == {"R": "Retail, shop", "W": "Wholesale"}  # numbers are never guessed
    assert row["description"] == "The kind of customer." and row["status"] == "needs_owner"
    assert code_guesses(_row(store, _packet("customer_kind"), **kw)) == {} and code_note([]) == ""
    hidden = ColumnMeaningProposal(
        column_name="customer_kind", business_name="Kind", description="d", semantic_type="code",
        confidence=0.6, pii="likely", evidence=["e", "f"], code_guesses=guesses,
    )  # fmt: skip
    g = dataclasses.replace(gaia(store), llm_backend=type("B", (), {"name": "fake"})())
    kept = _proposal_row(g, _packet("customer_kind"), "customer_kind", "string", hidden, "t", "o@x", {})
    assert CODES not in str(kept["evidence_json"])
