"""Data in any language and shape (D-210): hidden until something says it isn't personal, and never guessed at when it
couldn't be read. The names here stand for a kind of name, not for a list Gaia should know."""

from __future__ import annotations

import dataclasses
import json
from datetime import date
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.config import PrivacyConfig
from gaia.domain.unfamiliar import (
    field_category,
    nested_fields,
    reads_as_harmless,
    unchecked_name,
    unchecked_reason,
    unclear_name,
)
from gaia.services import discovery, items
from gaia.services.masking import Sensitivity, mask_value, remask_all_profiles, remask_profile_column
from gaia.services.profiling import pattern_shape, profile_table

ASSET = "c.s.t"


def _col(name: str, values: list[str], dtype: str = "string", **kw: Any) -> ColumnProfile:
    return ColumnProfile(
        column_name=name,
        data_type=dtype,
        row_count=100,
        distinct_count=len(values),
        top_values=[ValueCount(value=v, count=10) for v in values],
        min_value=min(values, default=None),
        max_value=max(values, default=None),
        min_length=min((len(v) for v in values), default=None),
        max_length=max((len(v) for v in values), default=None),
        **kw,
    )


@pytest.mark.parametrize(
    "value", ["山田太郎", "Åse Müller", "Иван Петров", "محمد", "हिन्दी", "Ελένη", "３４５"]
)
def test_a_masked_value_is_unreadable_in_any_script(value: str) -> None:
    masked = mask_value(value, sensitive_column=True, privacy=PrivacyConfig()) or ""
    assert set(masked) <= set("Aa9 ") and len(masked) == len(value)
    assert pattern_shape(masked) == masked  # masking again changes nothing


@pytest.mark.parametrize(
    "name",
    ["sobrenome", "Vorname", "imię", "фамилия", "성명", "zzkx1", "value", "field_3", "assigned_member", "created_by", "playerID", "employee_number", "notes", "_c0"],
)  # fmt: skip
def test_names_that_settle_nothing(name: str) -> None:
    assert not reads_as_harmless(name)
    assert unchecked_reason(_col(name, ["Ann Bell", "Bo Li"]))


@pytest.mark.parametrize("name", ["status", "MBR_STS_CD", "orderTotal", "Product Category", "customer_type"])
def test_plain_names_stay_visible(name: str) -> None:
    assert reads_as_harmless(name) and unchecked_reason(_col(name, ["Gold", "Silver"])) is None


def test_values_can_settle_what_a_name_does_not() -> None:
    assert unchecked_reason(_col("zzkx", ["A1", "B2"])) is None  # short codes
    assert unchecked_reason(_col("zzkx", ["李四", "王五"]))  # short, but not codes
    assert unchecked_reason(_col("zzkx", ["12.5", "7.25"])) is None  # a measure kept as text
    assert unchecked_reason(_col("zzkx", ["10115", "80331"]))  # one length: a postal code or an id
    assert unchecked_reason(_col("zzkx", ["1", "2500000"], "bigint")) is None
    assert unchecked_reason(_col("zzkx", ["19800102", "19991231"], "int"))  # dates or ids kept as numbers
    assert unchecked_reason(_col("zzkx", ["0.1", "3.2"], "double")) is None
    today = date(2026, 6, 1)
    assert unchecked_reason(_col("zzkx", ["1980-01-02", "2020-01-01"], "date"), today)  # maybe dates of birth
    assert unchecked_reason(_col("zzkx", ["2019-01-02 10:00:00"], "timestamp"), today) is None
    assert unchecked_reason(_col("zzkx", [])) is None  # nothing to hide
    assert unchecked_reason(
        _col("status", ['{"nome": "Ann Bell"}'])
    )  # a document, whatever the column is called
    assert unchecked_reason(_col("status", ["[none]"])) is None


def test_nested_types() -> None:
    deep = "struct<code:string,who:array<struct<first_name:string,n:decimal(10,2)>>>"
    assert nested_fields(deep) == [("code", "string"), ("who", ""), ("first_name", "string"), ("n", "decimal(10,2)")]  # fmt: skip
    assert field_category(deep) == "person_name"
    assert unchecked_name("status", "struct<code:string,total:int>") is None
    for t in (
        "struct<sobrenome:string>",
        "struct<code:string,x:array<struct<sobrenome:string>>>",
        "struct<sobrenome:array<string>>",
        "map<string,int>",  # its keys are data
        "variant",
        "struct<code:string,... 12 more fields>",  # cut short: the rest can be anything
    ):
        assert unchecked_name("status", t), t
    assert unchecked_name("zzkx", "array<int>") is None


class _Collector:
    def __init__(self, *cols: tuple[str, str]) -> None:
        self.cols = cols

    def describe(self, asset: AssetRef) -> TableSchema:
        return TableSchema(asset=asset, columns=[ColumnSchema(name=n, data_type=t) for n, t in self.cols])


def _meaning(store: Any, column: str, pii: str, status: str = "approved") -> None:
    store.insert(
        "gaia_column_meanings",
        [{"meaning_id": column, "asset_id": ASSET, "column_name": column, "data_type": "string", "pii": pii,
          "semantic_type": "category", "status": status, "version": 1, "is_current": True}],
    )  # fmt: skip


def _stored(store: Any, table: str = "gaia_profiles") -> dict[str, dict[str, Any]]:
    return {r["column_name"]: json.loads(r["profile_json"]) for r in store.select(table)}


def test_hidden_until_a_person_says_it_is_not_personal(store, monkeypatch: pytest.MonkeyPatch) -> None:
    g = dataclasses.replace(gaia(store), collector=_Collector(("colore", "string")))
    h = g.collector.describe(AssetRef.parse(ASSET)).schema_hash()
    store.insert("gaia_assets", [{"asset_id": ASSET, "in_scope": True, "schema_hash": h}])
    prof = TableProfile(
        asset=AssetRef.parse(ASSET),
        row_count=100,
        columns=[_col("colore", ["Rosso", "Verde"])],
        profiled_at=items.now(),
    )
    monkeypatch.setattr(discovery, "profile_table", lambda *a, **k: prof)

    discovery.profile_assets(g)
    assert "Rosso" not in json.dumps(_stored(store)) + json.dumps(_stored(store, "gaia_profile_history"))
    assert Sensitivity(g).verdict(ASSET, "colore").unchecked
    assert discovery.profile_assets(g).skipped == 1

    _meaning(store, "colore", "none")
    remask_profile_column(g, ASSET, "colore")  # what an approval calls
    assert Sensitivity(g).verdict(ASSET, "colore").sensitive  # what was kept is still masked
    assert discovery.profile_assets(g).profiled == [ASSET]
    assert _stored(store)["colore"]["top_values"][0]["value"] == "Rosso"
    assert not Sensitivity(g).verdict(ASSET, "colore").sensitive


def test_a_draft_or_a_likely_does_not_show_the_values(store, monkeypatch: pytest.MonkeyPatch) -> None:
    g = dataclasses.replace(gaia(store), collector=_Collector(("a", "string"), ("b", "string")))
    store.insert("gaia_assets", [{"asset_id": ASSET, "in_scope": True, "schema_hash": "h"}])
    prof = TableProfile(
        asset=AssetRef.parse(ASSET), row_count=100, columns=[_col("a", ["Rosso"]), _col("b", ["Verde"])]
    )
    monkeypatch.setattr(discovery, "profile_table", lambda *a, **k: prof)
    _meaning(store, "a", "none", "proposed")
    _meaning(store, "b", "likely")
    discovery.profile_assets(g)
    assert all(c["sensitive"] for c in _stored(store).values())


def test_not_read_yet_is_hidden_by_name(store) -> None:
    g = gaia(store)
    s = Sensitivity(g, describe=False)
    assert s.verdict(ASSET, ColumnSchema(name="sobrenome", data_type="string")).unchecked
    assert not s.verdict(ASSET, ColumnSchema(name="status", data_type="string")).sensitive


def test_an_upgrade_hides_what_older_versions_kept(store) -> None:
    g = gaia(store)
    old = [
        _col("sobrenome", ["Silva"], sensitive=False, values_masked=True),
        _col("full_name", ["Aåaa"], sensitive=True, sensitivity=["name:person_name"], values_masked=True),
        _col("status", ["Gold"], sensitive=False, values_masked=True),
    ]
    row = lambda c: {"asset_id": ASSET, "column_name": c.column_name, "profile_json": c.model_dump_json()}  # noqa: E731
    store.insert("gaia_profiles", [row(c) for c in old])
    store.insert("gaia_profile_history", [{**row(c), "snapshot_id": "s1"} for c in old])
    assert remask_all_profiles(g) == 2
    for table in ("gaia_profiles", "gaia_profile_history"):
        got = _stored(store, table)
        assert got["sobrenome"]["top_values"][0]["value"] == "Aaaaa"
        assert got["full_name"]["top_values"][0]["value"] == "Aaaa"
        assert got["full_name"]["sensitivity"] == ["name:person_name"]
        assert got["status"]["top_values"][0]["value"] == "Gold"
    assert remask_all_profiles(g) == 0  # nothing left to change


class _Engine:
    """Fails on any query that touches a column whose name starts with ``bad``."""

    def __init__(self) -> None:
        self.queries = 0

    def table_name(self, a: AssetRef) -> str:
        return "t"

    def sql(self, q: str) -> list[dict[str, Any]]:
        self.queries += 1
        if "`bad" in q:
            raise RuntimeError("can't compare this type")
        return [{"n": 3}] if q.startswith("SELECT COUNT(*) AS n FROM") else ([{"__rows": 3}] if "__rows" in q else [])  # fmt: skip


def _table(*names: str) -> TableSchema:
    return TableSchema(
        asset=AssetRef.parse(ASSET), columns=[ColumnSchema(name=n, data_type="int") for n in names]
    )


def test_one_bad_column_does_not_cost_the_others() -> None:
    names = [f"c{i}" for i in range(20)]
    prof = profile_table(_Engine(), _table(*names, "bad", "z"))  # type: ignore[arg-type]
    assert [c.column_name for c in prof.columns] == [*names, "bad", "z"]
    assert [c.column_name for c in prof.columns if c.read_error] == ["bad"]


def test_a_table_where_nothing_reads_fails_without_trying_every_column() -> None:
    eng = _Engine()
    with pytest.raises(RuntimeError, match="compare"):
        profile_table(eng, _table(*(f"bad{i}" for i in range(500))))  # type: ignore[arg-type]
    assert eng.queries <= 41


def test_a_slow_failure_is_not_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.services import profiling

    monkeypatch.setattr(profiling, "SLOW_FAILURE", -1.0)
    eng = _Engine()
    with pytest.raises(RuntimeError):
        profile_table(eng, _table("a", "bad"))  # type: ignore[arg-type]
    assert eng.queries == 2


# -- drafting ----------------------------------------------------------------------------------------------
def _by_col(g: Any, asset: str) -> dict[str, dict[str, Any]]:
    rows = g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
    return {r["column_name"]: r for r in rows}


@pytest.mark.spark
def test_no_meanings_for_a_table_that_was_not_read(gaia_local) -> None:
    from gaia.jobs.core import job_discover, job_setup
    from gaia.services.meanings import NOT_READ, infer_meanings

    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    asset = g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")[0]["asset_id"]
    calls = len(g.llm_backend.calls)
    stats = infer_meanings(g, [asset])
    assert len(g.llm_backend.calls) == calls  # the model isn't asked to guess
    assert any("couldn't read this table" in e for e in stats.errors) and stats.ai_failed == 0
    rows = _by_col(g, asset)
    assert rows and all(r["status"] == "ai_failed" and r["rationale"] == NOT_READ for r in rows.values())
    assert g.store.select("gaia_table_meanings", {"asset_id": asset}) == []
    assert g.store.select("gaia_table_descriptions", {"asset_id": asset}) == []
    versions = {c: r["version"] for c, r in rows.items()}
    infer_meanings(g, [asset])
    assert {c: r["version"] for c, r in _by_col(g, asset).items()} == versions  # said once

    discovery.profile_assets(g, [asset])
    infer_meanings(g, [asset])
    assert not any(r["rationale"] == NOT_READ for r in _by_col(g, asset).values())  # read now: drafted


@pytest.mark.spark
def test_an_untouched_guess_is_replaced_and_a_person_s_words_stay(gaia_local) -> None:
    from gaia.jobs.core import job_discover, job_setup
    from gaia.services.meanings import NOT_READ, infer_meanings

    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    asset = g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")[0]["asset_id"]
    discovery.profile_assets(g, [asset])
    infer_meanings(g, [asset])
    first, second, *_ = sorted(_by_col(g, asset))
    g.store.update(
        "gaia_column_meanings",
        {"proposed_by": "user:ana", "status": "proposed"},
        {"asset_id": asset, "column_name": first, "is_current": True},
    )
    g.store.delete("gaia_profiles", {"asset_id": asset})  # as an older version left a table it couldn't read
    infer_meanings(g, [asset])
    rows = _by_col(g, asset)
    assert rows[first]["proposed_by"] == "user:ana" and rows[second]["rationale"] == NOT_READ


@pytest.mark.spark
def test_a_hidden_column_asks_a_person(gaia_local) -> None:
    from gaia.jobs.core import job_discover, job_setup
    from gaia.services.meanings import HIDDEN_QUESTION, infer_meanings

    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    asset = g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")[0]["asset_id"]
    discovery.profile_assets(g, [asset])
    col = _pick_plain(g, asset)
    row = g.store.select("gaia_profiles", {"asset_id": asset, "column_name": col})[0]
    data = {**json.loads(row["profile_json"]), "sensitive": True, "sensitivity": ["unchecked:name"]}
    g.store.update(
        "gaia_profiles", {"profile_json": json.dumps(data)}, {"asset_id": asset, "column_name": col}
    )
    infer_meanings(g, [asset])
    got = _by_col(g, asset)[col]
    assert HIDDEN_QUESTION in got["question_for_owner"] and got["status"] == "needs_owner"
    assert any("hid this column" in x for x in items.loads(got["evidence_json"]))


def _pick_plain(g: Any, asset: str) -> str:
    sens = Sensitivity(g)
    schema = g.collector.describe(AssetRef.parse(asset))
    return next(c.name for c in schema.columns if not sens.verdict(asset, c).sensitive)


def test_cannot_tell_is_not_the_same_as_personal() -> None:
    from gaia.domain.sensitivity import Verdict

    assert Verdict(True, ("unchecked:name",)).unchecked
    assert not Verdict(True, ("unchecked:name", "tag:pii")).unchecked
    assert not Verdict(False).unchecked


# --- names people do read (D-247) --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    ["dispatch_date", "downtime_hours", "average_mpg", "psi_max", "o_orderdate", "c_address", "totalprice", "acctbal",
     "BRANCH_LUNCH", "wrench_size", "minutes_of_ice"],
)  # fmt: skip
def test_a_name_people_can_read_is_not_asked_about(name: str) -> None:
    assert not unclear_name(name)


@pytest.mark.parametrize(
    "name", ["mdeoff", "hlthg", "c_x", "lnum", "custacctno", "qlactlm", "x", "v_zqx", "lwe_rate"]
)
def test_an_abbreviation_still_is(name: str) -> None:
    assert unclear_name(name)


@pytest.mark.parametrize(
    "name", ["trailer_id", "weight_lbs", "pump_type", "crop_season", "continent", "tank_gallons"]
)
def test_a_thing_and_its_unit_are_not_personal(name: str) -> None:
    assert reads_as_harmless(name)


@pytest.mark.parametrize(
    "name", ["trailer_driver", "custname", "cell", "ownerdob", "huesped_id", "apellidos"]
)
def test_who_and_unknown_words_are_still_asked_about(name: str) -> None:
    assert not reads_as_harmless(name)
