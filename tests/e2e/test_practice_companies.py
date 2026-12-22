"""The practice companies: every answer in their golden files is true of their data, and GAIA runs on them."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

import practice
from gaia.demo.companies import COMPANIES, company
from gaia.domain import AssetRef
from gaia.domain.contracts import RuleSpec
from gaia.domain.mapping import load_target_model
from gaia.services.quality.executor import RuleToRun, evaluate_asset

pytestmark = pytest.mark.spark


class Practice:
    def __init__(self, key: str, data: Path) -> None:
        self.key, self.company, self.data = key, COMPANIES[key], data
        self.g = practice.build(key, data)
        self.queries = [q["statement_text"] for q in json.loads((data / "query_history.json").read_text())]

    def golden(self, name: str) -> Any:
        return yaml.safe_load((practice.folder(self.key) / "golden" / f"{name}.yaml").read_text())

    def sql(self, query: str) -> list[dict[str, Any]]:
        """``query`` with tables written as catalog.schema.table."""
        return self.g.engine.sql(re.sub(rf"\b{self.company.catalog}\.(\w+)\.(\w+)", r"`\1`.`\2`", query))

    def columns(self, asset: str) -> set[str]:
        return {c for c, _, _ in self.g.engine.columns(AssetRef.parse(asset))}


@pytest.fixture(scope="module", params=list(COMPANIES))
def co(request, tmp_path_factory):
    data = tmp_path_factory.mktemp(f"practice_{request.param}")
    COMPANIES[request.param].write(data, date.today())
    p = Practice(request.param, data)
    yield p
    for (
        schema
    ) in p.company.schemas:  # the Spark session is shared: leave nothing for the next test to discover
        p.g.engine.spark.sql(f"DROP DATABASE IF EXISTS `{schema}` CASCADE")


def test_same_day_and_seed_give_the_same_files(co, tmp_path) -> None:
    day = date(2026, 12, 22)
    co.company.write(tmp_path / "a", day)
    co.company.write(tmp_path / "b", day)
    files = sorted(p.relative_to(tmp_path / "a") for p in (tmp_path / "a").rglob("*") if p.is_file())
    assert len(files) == len(co.company.build(day).tables) + 5
    for f in files:
        assert (tmp_path / "a" / f).read_bytes() == (tmp_path / "b" / f).read_bytes(), f


def test_meanings_cover_every_column(co) -> None:
    golden = co.golden("meanings")
    assert {a: set(cols) for a, cols in golden.items()} == {
        a.asset_id: co.columns(a.asset_id) for a in co.g.engine.assets() if a.schema_ in co.company.schemas
    }
    assert any(m.get("ambiguous") for cols in golden.values() for m in cols.values())


def test_each_planted_issue_is_there_and_its_rule_finds_exactly_those_rows(co) -> None:
    issues = co.golden("issues")["issues"]
    assert len(issues) >= 10
    for i in issues:
        rule = i["rule"]
        assert rule["type"] in i["catch_with"], i
        table_rule = rule["type"] in ("column_comparison", "unique_combination", "freshness")
        spec = RuleSpec(
            id="x",
            type=rule["type"],
            column=None if table_rule else i["column"],
            params=rule.get("params") or {},
        )
        asset = AssetRef.parse(i["asset"])
        res = evaluate_asset(co.g, asset, [RuleToRun("x", 1, spec)], with_stats=False).results[0]
        assert not res.error and res.rows_failed == i["rows"], (
            i["id"],
            i["issue"],
            res.rows_failed,
            res.error,
        )


def test_mapping_answers_hold(co) -> None:
    golden = co.golden("mapping")
    for target, spec in golden["targets"].items():
        model = load_target_model((practice.folder(co.key) / "targets" / f"{target}.yaml").read_text())
        assert model.target == target and [c.name for c in model.columns] == list(spec["columns"])
        for name, want in spec["columns"].items():
            tables = {s.rsplit(".", 1)[0] for s in want["sources"]}
            assert tables <= set(spec["sources"]), name
            for s in want["sources"]:
                assert s.rsplit(".", 1)[1] in co.columns(s.rsplit(".", 1)[0]), s
            if want.get("ref_table"):
                col = want["sources"][0].rsplit(".", 1)[1]
                seen = {r["v"] for r in co.sql(f"SELECT DISTINCT {col} AS v FROM {next(iter(tables))}")}
                assert set(want["ref_table"]["values"]) <= seen, name
                assert set(want["ref_table"]["values"].values()) == set(model.column(name).listed_values())
            elif want.get("expr"):
                _answers_agree(co, next(iter(tables)), want["expr"], bool(want.get("may_leave_empty")))
        for f in spec.get("row_filters") or []:
            assert f["column"] in co.columns(f["asset"])
            assert co.sql(f"SELECT COUNT(*) AS n FROM {f['asset']} WHERE {f['drop_when']}")[0]["n"] > 0


def _answers_agree(co: Practice, table: str, exprs: str | list[str], may_leave_empty: bool) -> None:
    """Every listed answer that local Spark can run gives the same values (some use Databricks-only functions)."""
    ran: dict[str, list[Any]] = {}
    for e in [exprs] if isinstance(exprs, str) else exprs:
        try:
            values = [r["v"] for r in co.sql(f"SELECT {e} AS v FROM {table}")]
        except Exception:
            continue
        ran[e] = [round(float(v), 6) if not isinstance(v, str | date | type(None)) else v for v in values]
    assert ran, exprs
    first = next(iter(ran.values()))
    for e, values in ran.items():
        differ = [(a, b) for a, b in zip(first, values, strict=True) if a != b]
        assert not differ or (may_leave_empty and all(b is None for _, b in differ)), (e, differ[:3])


def _match(
    co: Practice, left: str, right: str, pairs: list[list[str]], extra: str = ""
) -> tuple[float, bool]:
    on = " AND ".join(f"l.{a} = r.{b}" for a, b in pairs)
    r = co.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT l.i) AS total, "
        f"COUNT(DISTINCT CASE WHEN r.{pairs[0][1]} IS NOT NULL THEN l.i END) AS hit "
        f"FROM (SELECT *, monotonically_increasing_id() AS i FROM {left}) l LEFT JOIN {right} r ON {on}{extra}"
    )[0]
    return r["hit"] / r["total"], r["n"] > r["total"]


def test_join_answers_hold(co) -> None:
    golden = co.golden("mapping")
    for spec in golden["targets"].values():
        for j in spec.get("joins") or []:
            (la, lc), (ra, rc) = j["left"].rsplit(".", 1), j["right"].rsplit(".", 1)
            pairs = [[lc, rc], *(j.get("also_on") or [])]
            rate, fans_out = _match(co, la, ra, pairs)
            assert fans_out == bool(j.get("fan_out")), j
            if j.get("also_on"):
                assert _match(co, la, ra, pairs[:1])[1], "one key alone should multiply rows"
            fix = j.get("fix") or {}
            if fix.get("kind") == "filter":  # the match rate is what's left after the fix
                cond = fix["sql"].replace(f"{ra.rsplit('.', 1)[1]}.", "r.")
                assert not _match(co, la, ra, pairs, f" AND {cond}")[1], j
            elif fix.get("kind") == "latest":
                keys = ", ".join(b for _, b in pairs)
                tied = co.sql(
                    f"SELECT COUNT(*) AS n FROM (SELECT {keys}, {fix['order_by']} FROM {ra} "
                    f"GROUP BY {keys}, {fix['order_by']} HAVING COUNT(*) > 1)"
                )
                assert tied[0]["n"] == 0, "the newest row must be one row"
            if fix.get("kind") == "filter":
                rate = _match(co, la, ra, pairs, f" AND {cond}")[0]
            assert abs(rate - j["expected_match_rate"]) < 0.01, (j, rate)
    for t in golden.get("traps") or []:
        (la, lc), (ra, rc) = t["left"].rsplit(".", 1), t["right"].rsplit(".", 1)
        assert _match(co, la, ra, [[lc, rc]])[0] == t["match_rate"]
        fixed = f"(SELECT *, {t['works_with']} AS fixed_key FROM {la})"
        assert _match(co, fixed, ra, [["fixed_key", rc]])[0] == 1.0


def test_every_logged_query_runs_and_rules_repeat(co) -> None:
    for q in {re.sub(r"'\d{4}-\d\d-\d\d'", "'2026-01-01'", q) for q in co.queries}:
        co.sql(q)
    for want in co.golden("business_rules")["from_query_history"]:
        asset, col = want["column"].rsplit(".", 1)
        assert col in co.columns(asset)
        table = asset.split(".", 1)[1]
        hits = [q for q in co.queries if table in q and f"{col} {want['sql_contains']}" in q]
        assert len(hits) >= want["min_queries"], want


def test_gaia_runs_end_to_end(co) -> None:
    """The fake model's scores are only a floor (it doesn't know these names), so this holds GAIA to what
    doesn't depend on the model: jobs finish, every column gets a draft, joins and KPI versions are found."""
    scores = practice.run(co.g, co.key)
    assert not [r for r in co.g.store.select("gaia_runs") if r["status"] != "succeeded"]
    assert scores["meanings"]["evidence_ok"] == scores["meanings"]["total"]
    assert not scores["mappings"]["required_unhandled"]
    assert not scores["joins"]["missed"] and not scores["kpis"]["missed"], scores
    found: Counter[str] = Counter()
    for c in co.g.store.select("gaia_kpi_candidates", {"is_current": True}):
        found[c["source_asset"]] += sum(v["usage_count"] for v in json.loads(c["variants_json"]))
    want: Counter[str] = Counter()
    for k in co.golden("kpis")["kpis"].values():
        want[k["asset"]] += sum(v["queries"] for v in k["variants"])
    assert found == want


def test_company_names_are_checked() -> None:
    assert company(" Insurer ").key == "insurer"
    with pytest.raises(SystemExit, match="insurer, retailer, manufacturer"):
        company("bank")
