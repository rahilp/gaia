"""Change classes (spec 12.9)."""

from __future__ import annotations

from gaia.domain.pipelines import ColumnDef, Dataset, Expectation, PipelineSpec
from gaia.services.pipelines.change import classify, narrows


def spec(
    *, keys=("id",), kind="auto_cdc_snapshot", scd=2, cols=(("id", "int"), ("amt", "decimal(12,2)")), **kw
):
    d = Dataset(
        name="customer",
        layer="silver",
        kind=kind,
        sql="SELECT 1",
        keys=list(keys),
        scd_type=scd,
        target="c.s.t",
    )
    return PipelineSpec(
        pipeline_id="pl:x",
        name="gaia_x",
        subject_area="X",
        catalog="c",
        schema="s",
        datasets=[d],
        outputs={"customer": [ColumnDef(name=n, type=t) for n, t in cols]},
        **kw,
    )


def test_first_version_is_new() -> None:
    assert classify(None, spec()).change_class == "new"


def test_new_column_and_schedule_are_compatible() -> None:
    old = spec(schedule="0 0 5 * * ?")
    new = spec(cols=(("id", "int"), ("amt", "decimal(12,2)"), ("email", "string")), schedule="0 0 6 * * ?")
    ch = classify(old, new)
    assert ch.change_class == "compatible" and ch.approvals() == ["engineer"]
    assert any("new column email" in r for r in ch.reasons) and any("schedule" in r for r in ch.reasons)


def test_business_key_change_is_breaking_with_a_migration_plan() -> None:
    old = spec()
    old.datasets[0].properties["pipelines.reset.allowed"] = "false"
    ch = classify(old, spec(keys=("id", "company")))
    assert ch.change_class == "breaking" and ch.approvals() == ["owner", "engineer"]
    assert "identify a row change from id to id, company" in ch.breaking[0]
    assert "lose older versions" in ch.migration[0] and "two approvals" in ch.migration[0]


def test_grain_scd_removed_and_narrowed_columns_are_breaking() -> None:
    base = spec()
    assert classify(base, spec(kind="materialized_view")).change_class == "breaking"
    assert classify(base, spec(scd=1)).change_class == "breaking"
    ch = classify(base, spec(cols=(("id", "int"),)))
    assert ch.change_class == "breaking" and "amt removed" in ch.breaking[0]
    ch = classify(base, spec(cols=(("id", "smallint"), ("amt", "decimal(12,2)"))))
    assert ch.change_class == "breaking" and "narrows" in ch.breaking[0]
    assert (
        classify(base, spec(cols=(("id", "bigint"), ("amt", "decimal(14,2)")))).change_class == "compatible"
    )


def test_narrows() -> None:
    assert narrows("bigint", "int") and not narrows("int", "bigint")
    assert narrows("decimal(12,2)", "decimal(10,2)") and narrows("decimal(12,4)", "decimal(14,2)")
    assert not narrows("decimal(12,2)", "decimal(14,2)") and not narrows("date", "string")
    assert narrows("timestamp", "date") and narrows("string", "int")


def test_reasons_are_words_and_an_edited_check_is_one_change() -> None:
    old, new = spec(), spec(scd=1)
    old.datasets[0].expectations = [Expectation(name="a", expr="x > 1"), Expectation(name="b", expr="y > 1")]
    new.datasets[0].expectations = [Expectation(name="a", expr="x > 2"), Expectation(name="c", expr="z > 1")]
    ch = classify(old, new)
    assert "customer: 1 check added, 1 check changed, 1 check removed" in ch.reasons
    assert ch.breaking == [
        "customer: until now every version of a row is kept, from now on only the latest version of a row is kept"
    ]
    assert classify(old, old).reasons == ["the same tables and columns, loaded with changed code"]
