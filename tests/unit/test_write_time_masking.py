"""Stored copies are masked when written (D-119): profiles, baselines, ref tables, join fixes, filter evidence."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.config import PrivacyConfig
from gaia.domain.sensitivity import Verdict, classify
from gaia.services import discovery, items
from gaia.services.masking import mask_profile, remask_profile_column
from gaia.services.quality.baseline import baseline_rules

ASSET = "c.s.t"


def _col(name: str, values: list[str], dtype: str = "string", **kw: Any) -> ColumnProfile:
    return ColumnProfile(
        column_name=name,
        data_type=dtype,
        row_count=100,
        distinct_count=len(values),
        top_values=[ValueCount(value=v, count=10) for v in values],
        min_value=min(values),
        max_value=max(values),
        **kw,
    )


def _profile(*cols: ColumnProfile) -> TableProfile:
    return TableProfile(asset=AssetRef.parse(ASSET), row_count=100, columns=list(cols))


def _verdicts(*cols: ColumnProfile, privacy: PrivacyConfig) -> dict[str, Verdict]:
    return {c.column_name.lower(): classify(c.column_name, privacy=privacy) for c in cols}


def test_mask_profile_shapes_sensitive_and_keeps_codes() -> None:
    p = PrivacyConfig()
    fst = _col("FST_NM", ["Jane", "John"])
    dob = _col("DOB", ["1980-01-02", "1990-03-04"], "date", quantiles={"p50": 1.0})
    sts = _col("STATUS_CD", ["A", "ann@x.com"])
    out = {
        c.column_name: c
        for c in mask_profile(_profile(fst, dob, sts), _verdicts(fst, dob, sts, privacy=p), p).columns
    }
    assert [t.value for t in out["FST_NM"].top_values] == ["Aaaa"]  # shaped and merged
    assert out["FST_NM"].top_values[0].count == 20
    assert out["DOB"].min_value == "9999-99-99" and out["DOB"].quantiles == {}
    assert (
        out["FST_NM"].sensitive
        and out["FST_NM"].values_masked
        and "name:person_name" in out["FST_NM"].sensitivity
    )
    assert [t.value for t in out["STATUS_CD"].top_values] == ["A", "aaa@a.aaa"]  # code kept, email masked
    assert out["STATUS_CD"].sensitive is False


def test_mask_profile_off_keeps_values_and_says_so() -> None:
    p = PrivacyConfig(mask_pii=False)
    fst = _col("FST_NM", ["Jane"])
    (c,) = mask_profile(_profile(fst), _verdicts(fst, privacy=p), p).columns
    assert c.top_values[0].value == "Jane" and c.values_masked is False and c.sensitive is True


class _Collector:
    def describe(self, asset: AssetRef) -> TableSchema:
        return TableSchema(
            asset=asset,
            columns=[
                ColumnSchema(name="X1", data_type="string", tags={"pii": "email"}),
                ColumnSchema(name="LST_NM", data_type="string"),
                ColumnSchema(name="STATUS_CD", data_type="string"),
            ],
        )


def test_profile_assets_stores_masked_copy(store, monkeypatch: pytest.MonkeyPatch) -> None:
    g = dataclasses.replace(gaia(store), collector=_Collector())
    store.insert("gaia_assets", [{"asset_id": ASSET, "in_scope": True, "schema_hash": "h"}])
    prof = _profile(_col("X1", ["ann@x.com"]), _col("LST_NM", ["Smith"]), _col("STATUS_CD", ["A"]))
    monkeypatch.setattr(discovery, "profile_table", lambda *a, **k: prof)
    discovery.profile_assets(g, force=True)
    stored = {r["column_name"]: json.loads(r["profile_json"]) for r in store.select("gaia_profiles")}
    raw = json.dumps(stored)
    assert "Smith" not in raw and "ann@x.com" not in raw
    assert stored["X1"]["sensitive"] is True and "tag:pii" in stored["X1"]["sensitivity"]
    assert stored["STATUS_CD"]["top_values"][0]["value"] == "A"


def _schema(*names: str, tags: dict[str, dict[str, str]] | None = None) -> TableSchema:
    return TableSchema(
        asset=AssetRef.parse(ASSET),
        columns=[ColumnSchema(name=n, data_type="string", tags=(tags or {}).get(n, {})) for n in names],
    )


def _codes(name: str) -> ColumnProfile:
    return ColumnProfile(
        column_name=name,
        data_type="string",
        row_count=1000,
        distinct_count=3,
        top_values=[ValueCount(value=v, count=333) for v in ("A", "B", "C")],
    )


def test_baseline_no_accepted_values_for_sensitive_codes() -> None:
    p = PrivacyConfig()
    schema = _schema("STATUS_CD", "ZIP_CD", "GENDER_CD", tags={"GENDER_CD": {"phi": "gender"}})
    prof = TableProfile(
        asset=AssetRef.parse(ASSET),
        row_count=1000,
        columns=[_codes("STATUS_CD"), _codes("ZIP_CD"), _codes("GENDER_CD")],
    )
    verdicts = {c.name.lower(): classify(c.name, privacy=p, tags=c.tags) for c in schema.columns}
    drafts = baseline_rules(schema, prof, {}, verdicts=verdicts)
    accepted = {
        d.rule.column: d.rule.params.get("values") for d in drafts if d.rule.type == "accepted_values"
    }
    assert accepted == {"STATUS_CD": ["A", "B", "C"]}


def test_refdata_skips_sensitive_column(store) -> None:
    from gaia.services.mapping import refdata

    class _NoGateway:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("the model must not be called for a sensitive column")

    g = gaia(store)
    out = refdata.ensure_ref_table(g, _NoGateway(), "zip", ASSET, "ZIP_CD", {}, "owner@x")  # type: ignore[arg-type]
    assert out is None and store.select("gaia_ref_values") == []


class _Engine:
    """Two code columns on the right table; either filter fixes the fan-out."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def sql(self, q: str) -> list[dict[str, Any]]:
        self.queries.append(q)
        if "GROUP BY" in q:
            return [{"v": "PRI", "n": 5}, {"v": "SEC", "n": 4}]
        return [{"n": 1}]


def test_join_fix_skips_sensitive_filter_columns(store, monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.services.mapping import joins

    eng = _Engine()
    g = dataclasses.replace(gaia(store), engine=eng)
    monkeypatch.setattr(joins, "_tables", lambda g, e: ("l", "r"))

    class _Cache:
        def __init__(self, g: Any) -> None: ...

        def columns(self, aid: str) -> dict[str, str]:
            return {"ID": "string", "ADDR_TYPE": "string", "MBR_ID": "string"}

    monkeypatch.setattr(joins, "SchemaCache", _Cache)

    def counts(g: Any, e: Any, keys: Any, flt: str | None, dedupe: bool = False) -> dict[str, int]:
        return {"lj": 10, "n": 10, "m": 9 if flt and "ADDR_TYPE" in flt else 8}

    monkeypatch.setattr(joins, "_counts", counts)
    e = joins.JoinEdge("a.b.l", "ID", "a.b.r", "ID")
    joins._propose_fixes(g, e, None)
    assert e.fixes[0]["kind"] == "filter" and "ADDR_TYPE = 'PRI'" in e.fixes[0]["sql"]
    assert not any("MBR_ID" in q and "GROUP BY" in q for q in eng.queries)


def test_filter_example_masked(store, monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.services.mapping import filters

    class _Eng:
        def table_name(self, a: AssetRef) -> str:
            return "t"

        def sql(self, q: str) -> list[dict[str, Any]]:
            if q.startswith("SELECT COUNT(*) AS n FROM"):
                return [{"n": 100}]
            if "GROUP BY" in q:
                return [{"v": "Positive", "n": 3}, {"v": "Negative", "n": 7}]
            return [{"n": 2, "example": "TEST Jane Smith"}]

    class _Cache:
        def __init__(self, g: Any) -> None: ...

        def columns(self, aid: str) -> dict[str, str]:
            return {"FST_NM": "string", "STATUS_CD": "string", "HIV_STATUS": "string"}

    monkeypatch.setattr(filters, "SchemaCache", _Cache)
    monkeypatch.setattr(filters, "source_meanings", lambda g, aid: {})
    g = dataclasses.replace(gaia(store), engine=_Eng())

    @dataclasses.dataclass
    class _P:
        sources: list[str]

    obs = {o["column"]: o for o in filters.observations(g, _P([ASSET]))}  # type: ignore[arg-type]
    assert obs["FST_NM"]["example"] == "[4 capitals] [4 letters, capitalized] [5 letters, capitalized]"
    assert obs["STATUS_CD"]["example"] == "TEST Jane Smith"  # not sensitive, no identifying pattern
    asked = {o["column"] for o in filters.observations(g, _P([ASSET]), "active customers only")}  # type: ignore[arg-type]
    assert "STATUS_CD" in asked and "HIV_STATUS" not in asked


def test_executor_samples_honor_meaning_and_gaia_pii_tag(store) -> None:
    from slice2_fakes import proposed_meaning

    from gaia.services.quality.executor import _mask_samples

    g = gaia(store)
    m = proposed_meaning(store, asset=ASSET, col="C1")
    items.add_version(
        store,
        "column_meaning",
        m,
        {**m, "meaning_id": None, "status": "approved", "semantic_type": "name"},
        actor="o@x",
        actor_type="user",
        action="approve",
    )
    schema = _schema("C1", "C2", "C3", tags={"C2": {"gaia_pii": "likely"}})
    (row,) = _mask_samples(g, schema, [{"C1": "Jane", "C2": "Bob", "C3": "A"}])
    assert row == {"C1": "Aaaa", "C2": "Aaa", "C3": "A"}


def test_remask_on_approval(store) -> None:
    from slice2_fakes import proposed_meaning

    from gaia.ui.model import remask_on_approval

    g = gaia(store)
    raw = _col("C9", ["Jane", "John"]).model_dump(mode="json")
    store.insert(
        "gaia_profiles",
        [{"asset_id": ASSET, "column_name": "C9", "data_type": "string", "profile_json": json.dumps(raw)}],
    )
    assert remask_profile_column(g, ASSET, "C9") is False  # not sensitive yet
    m = proposed_meaning(store, asset=ASSET, col="C9")
    row = {**m, "status": "approved", "pii": "likely", "business_name": "Note"}
    items.add_version(store, "column_meaning", m, row, actor="o@x", actor_type="user", action="approve")
    remask_on_approval(g, "column_meaning", row)
    (p,) = store.select("gaia_profiles")
    data = json.loads(p["profile_json"])
    assert "Jane" not in p["profile_json"] and data["sensitive"] is True and data["values_masked"] is True


def test_incident_prompt_masks_accepted_values_of_sensitive_column(store) -> None:
    from gaia.services.quality.monitor import Candidate, explain_context

    class _Collector:
        def lineage(self, asset: AssetRef, hops: int = 1) -> Any:
            raise RuntimeError("no lineage")

    g = dataclasses.replace(gaia(store), collector=_Collector())
    rule = {
        "rule_type": "accepted_values",
        "description": "",
        "column_name": "MBR_ZIP",
        "params_json": json.dumps({"values": ["02139", "30301"]}),
        "severity": "warn",
    }
    c = Candidate("c.s.t", "MBR_ZIP", "r1", "fail_rate", "rule_flip", 1.0, 0.0, None, rule=rule)
    params = explain_context(g, c)["rule"]["params"]
    assert "02139" not in json.dumps(params) and len(params["values"]) == 2
    plain = {**rule, "column_name": "STS_CD", "params_json": json.dumps({"values": ["A", "I"]})}
    c2 = Candidate("c.s.t", "STS_CD", "r2", "fail_rate", "rule_flip", 1.0, 0.0, None, rule=plain)
    assert explain_context(g, c2)["rule"]["params"]["values"] == ["A", "I"]


class _Unreadable:
    """A store whose ``table`` exists and can't be read just now (the warehouse timed out)."""

    def __init__(self, inner: Any, table: str) -> None:
        self._inner, self._table = inner, table

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def select(self, table: str, *a: Any, **k: Any) -> Any:
        if table == self._table:
            raise TimeoutError(f"couldn't read {table}")
        return self._inner.select(table, *a, **k)


class _Project:
    project_id = "p1"
    branch = None


def _marked_by_a_person(store: Any) -> Any:
    """C1 has a harmless name, no tag and no stored flag: only its approved meaning says it is personal."""
    from slice2_fakes import proposed_meaning

    m = proposed_meaning(store, asset=ASSET, col="C1")
    row = {**m, "meaning_id": None, "status": "approved", "pii": "direct"}
    items.add_version(store, "column_meaning", m, row, actor="o@x", actor_type="user", action="approve")
    return _schema("C1", "C2")


def test_a_meaning_that_cannot_be_read_stops_the_work(store) -> None:
    """It was read as "no meaning", so the column a person marked as personal went out unmasked."""
    from gaia.services.masking import Sensitivity
    from gaia.services.quality.executor import _mask_samples

    schema = _marked_by_a_person(store)
    (row,) = _mask_samples(gaia(store), schema, [{"C1": "Jane", "C2": "A"}])
    assert row == {"C1": "Aaaa", "C2": "A"}

    g = gaia(_Unreadable(store, "gaia_column_meanings"))
    with pytest.raises(TimeoutError):
        _mask_samples(g, schema, [{"C1": "Jane", "C2": "A"}])
    with pytest.raises(TimeoutError):
        Sensitivity(g).for_ref(f"{ASSET}.C1")


@pytest.mark.parametrize("table", ["gaia_profiles", "gaia_mappings"])
def test_a_stored_flag_or_a_mapping_that_cannot_be_read_stops_the_work(store, table: str) -> None:
    from gaia.services.masking import Sensitivity

    sens = Sensitivity(gaia(_Unreadable(store, table)), describe=False)
    with pytest.raises(TimeoutError):
        if table == "gaia_profiles":
            sens.verdict(ASSET, "C1")
        else:
            sens.target(_Project(), "C1")


def test_a_table_that_is_not_there_yet_says_nothing() -> None:
    """Before setup has run, or before a module is installed, its tables don't exist. That isn't a failure."""
    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.services.masking import Sensitivity

    bare = SQLiteStateStore()
    assert not any(bare.table_exists(t) for t in ("gaia_column_meanings", "gaia_profiles", "gaia_mappings"))
    sens = Sensitivity(gaia(bare), describe=False)
    assert not sens.verdict(ASSET, "C1").sensitive
    assert sens.verdict(ASSET, "SSN").sensitive  # its name still says so
    assert not sens.target(_Project(), "C1").sensitive
