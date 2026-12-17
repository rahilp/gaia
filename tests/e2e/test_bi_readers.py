"""BI readers (spec 11.3): AI/BI dashboards, Power BI and Tableau measures become KPI observations."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest

from gaia.readers.aibi import dataset_statements, fetch_dashboards
from gaia.readers.bi import measure_records, resolve_asset
from gaia.readers.formulas import Unsupported, translate_dax, translate_tableau
from gaia.readers.powerbi import fetch_scan, parse_scan
from gaia.readers.tableau import parse_metadata

ASSETS = ["gaia_demo.pos.txn_hdr", "gaia_demo.crm.mbr_mstr"]

POWERBI_SCAN = {
    "workspaces": [
        {
            "name": "Finance",
            "datasets": [
                {
                    "name": "Sales",
                    "configuredBy": "analyst@crunchyfit.example",
                    "tables": [
                        {
                            "name": "Transactions",
                            "measures": [
                                {"name": "Revenue", "expression": "SUM(Transactions[AMT])"},
                                {
                                    "name": "Net Revenue",
                                    "expression": "SUMX(Transactions, Transactions[AMT] - Transactions[RFND_AMT])",
                                },
                                {"name": "Safe Revenue", "expression": "IFERROR(SUM(Transactions[AMT]), 0)"},
                            ],
                        }
                    ],
                }
            ],
        }
    ]
}

TABLEAU_META = {
    "data": {
        "calculatedFields": [
            {
                "name": "Active Members",
                "formula": "COUNTD(IF [MBR_STS_CD] = 'A' THEN [MBR_ID] END)",
                "datasource": {
                    "name": "Members",
                    "owner": {"username": "crm@crunchyfit.example"},
                    "upstreamTables": [
                        {"name": "mbr_mstr", "schema": "crm", "database": {"name": "gaia_demo"}}
                    ],
                },
            },
            {
                "name": "Rank",
                "formula": "RANK(SUM([AMT]))",
                "datasource": {"name": "x", "upstreamTables": []},
            },
        ]
    }
}


def test_dax_translation() -> None:
    t = translate_dax('CALCULATE(SUM(Sales[AMT]) - SUM(Sales[TAX_AMT]), Sales[STS] IN {"C", "S"})')
    assert t.expression == "SUM(`AMT`) - SUM(`TAX_AMT`)" and t.filters == ["`STS` IN ('C', 'S')"]
    assert translate_dax("DISTINCTCOUNT('Members'[MBR_ID])").expression == "COUNT(DISTINCT `MBR_ID`)"
    assert translate_dax("DIVIDE(SUM(S[a]), COUNTROWS(S))").expression == "(SUM(`a`)) / NULLIF(COUNT(*), 0)"
    for bad in ("SUMX(S, S[a])", "[Total] * 2", "TOTALYTD(SUM(S[a]), S[d])"):
        with pytest.raises(Unsupported):
            translate_dax(bad)


def test_tableau_translation() -> None:
    assert translate_tableau("SUM(IF [S] = 'A' THEN [AMT] ELSE 0 END)").expression == (
        "SUM(CASE WHEN `S` = 'A' THEN `AMT` ELSE 0 END)"
    )
    assert (
        translate_tableau("ZN(SUM([AMT])) - SUM([TAX])").expression == "COALESCE(SUM(`AMT`), 0) - SUM(`TAX`)"
    )
    with pytest.raises(Unsupported):
        translate_tableau("{FIXED [Region]: SUM([AMT])}")


def test_parsers_and_asset_resolution() -> None:
    pbi = parse_scan(POWERBI_SCAN)
    assert [m.name for m in pbi] == ["Revenue", "Net Revenue", "Safe Revenue"] and pbi[0].owner
    tb = parse_metadata(TABLEAU_META)
    assert tb[0].tables == ["gaia_demo.crm.mbr_mstr"] and tb[0].owner == "crm@crunchyfit.example"
    assert (
        resolve_asset("Transactions", ASSETS, {"Transactions": "gaia_demo.pos.txn_hdr"})
        == "gaia_demo.pos.txn_hdr"
    )
    assert resolve_asset("mbr_mstr", ASSETS, {}) == "gaia_demo.crm.mbr_mstr"
    assert resolve_asset("unknown", ASSETS, {}) is None
    recs, notes = measure_records(pbi + tb, ASSETS, {"Transactions": "gaia_demo.pos.txn_hdr"})
    assert [r.statement_text for r in recs] == [
        "SELECT SUM(`AMT`) AS revenue FROM gaia_demo.pos.txn_hdr",
        "SELECT COUNT(DISTINCT CASE WHEN `MBR_STS_CD` = 'A' THEN `MBR_ID` END) AS active_members FROM gaia_demo.crm.mbr_mstr",
    ]
    assert len(notes) == 3  # SUMX, IFERROR (no fallback given) and RANK are reported, not dropped silently


def test_aibi_dashboard_datasets() -> None:
    doc = {
        "datasets": [
            {
                "name": "d1",
                "displayName": "Revenue",
                "queryLines": ["SELECT SUM(AMT) AS revenue ", "FROM gaia_demo.pos.txn_hdr"],
            }
        ]
    }
    recs = dataset_statements(json.dumps(doc), "Exec")
    assert recs[0].statement_text == "SELECT SUM(AMT) AS revenue FROM gaia_demo.pos.txn_hdr"
    assert recs[0].executed_by == "dashboard:Exec/Revenue"
    w = SimpleNamespace(
        lakeview=SimpleNamespace(
            list=lambda: [SimpleNamespace(dashboard_id="1", display_name="Exec")],
            get=lambda _id: SimpleNamespace(serialized_dashboard=json.dumps(doc)),
        )
    )
    assert len(fetch_dashboards(w)) == 1


def test_powerbi_scan_api_flow() -> None:
    calls: list[str] = []

    class Resp:
        def __init__(self, body: dict) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self.body

    class Http:
        def post(self, url: str, **kw: object) -> Resp:
            calls.append(url)
            return Resp({"id": "scan-1"})

        def get(self, url: str, **kw: object) -> Resp:
            calls.append(url)
            return Resp({"status": "Succeeded"} if "scanStatus" in url else POWERBI_SCAN)

    assert fetch_scan(lambda: "tok", ["ws1"], http=Http(), poll_s=0) == POWERBI_SCAN
    assert "datasetExpressions=true" in calls[0] and calls[-1].endswith("scanResult/scan-1")


@pytest.mark.spark
def test_discovery_reads_bi_files(tmp_path, demo_data, cfg) -> None:
    """Power BI and Tableau exports become observations next to the query log; the model translates the
    IFERROR measure the rules leave out, and SUMX is reported."""
    from gaia.factory import build_local
    from gaia.jobs.core import job_discover as core_discover
    from gaia.jobs.core import job_infer, job_profile, job_setup
    from gaia.jobs.semantics import job_discover

    (tmp_path / "scan.json").write_text(json.dumps(POWERBI_SCAN))
    (tmp_path / "meta.json").write_text(json.dumps(TABLEAU_META))
    cfg.semantics.powerbi.enabled = True
    cfg.semantics.powerbi.scan_file = str(tmp_path / "scan.json")
    cfg.semantics.tableau.enabled = True
    cfg.semantics.tableau.metadata_file = str(tmp_path / "meta.json")
    cfg.semantics.bi_table_map = {"Transactions": "gaia_demo.pos.txn_hdr"}
    data = tmp_path / "data"
    shutil.copytree(demo_data, data)
    g = build_local(cfg, data)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    stats = job_discover(g)
    assert stats.bi_observations == {"powerbi": 2, "tableau": 1}, stats.bi_notes
    assert any("SUMX" in n or "not translated" in n for n in stats.bi_notes)
    rev = g.store.select(
        "gaia_kpi_candidates", {"candidate_id": "gaia_demo.pos.txn_hdr:revenue", "is_current": True}
    )[0]
    # a measure has no date of its own, so Power BI's SUM(AMT) is a variant without a time column
    pbi = next(v for v in json.loads(rev["variants_json"]) if v["sources"].get("powerbi"))
    assert pbi["expression"] == "SUM(AMT)" and not pbi.get("time_column") and pbi["sources"] == {"powerbi": 2}
    obs = g.store.select("gaia_kpi_observations", {"source_type": "tableau"})
    assert obs and obs[0]["raw_name"] == "active_members"
