"""D-064: a status code gets "one of these values", never a one-letter pattern."""

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.services.quality.baseline import baseline_rules

A = AssetRef(catalog="c", schema="crm", table="mbr_mstr")


def _rules(semantic_type: str | None) -> dict[str, str]:
    schema = TableSchema(asset=A, columns=[ColumnSchema(name="MBR_STS_CD", data_type="string")])
    col = ColumnProfile(
        column_name="MBR_STS_CD",
        data_type="string",
        row_count=1000,
        distinct_count=3,
        top_values=[ValueCount(value=v, count=n) for v, n in [("A", 800), ("I", 150), ("F", 50)]],
        pattern_shapes=[ValueCount(value="A", count=1000)],
        max_length=1,
    )
    prof = TableProfile(asset=A, row_count=1000, columns=[col])
    meanings: dict[str, dict[str, str]] = {}
    if semantic_type:
        meanings["mbr_sts_cd"] = {"business_name": "Member Status", "semantic_type": semantic_type}
    return {d.rule.type: d.rule.description or "" for d in baseline_rules(schema, prof, meanings)}


def test_code_meaning_gets_accepted_values_not_pattern() -> None:
    r = _rules("code")
    assert "accepted_values" in r and "pattern" not in r


def test_status_named_column_is_a_code_even_when_meaning_says_other() -> None:
    r = _rules("other")
    assert "accepted_values" in r and "pattern" not in r


def test_no_meaning_yet_still_treated_as_code() -> None:
    r = _rules(None)
    assert "pattern" not in r
