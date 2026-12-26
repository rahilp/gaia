"""Quarantine tables are PHI copies (D-126): retention, tags from their sources, restricted reads."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from slice2_fakes import gaia

from gaia.adapters.databricks.grants import grant_script
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.pipelines import ColumnDef, Dataset, Expectation, Flow, PipelineSpec
from gaia.services.pipelines import governance, render

SRC = "gaia_demo.crm.mbr_mstr"


def _dataset(stream: bool = False) -> Dataset:
    body = "SELECT * FROM {{ref:stg_member}}" if not stream else "SELECT * FROM STREAM({{ref:stg_member}})"
    return Dataset(
        name="member",
        layer="silver",
        kind="materialized_view" if not stream else "streaming_table",
        sql=None if stream else body,
        flows=[Flow(name="f", sql=body)] if stream else [],
        target="member",
        expectations=[Expectation(name="has_email", expr="EMAIL_ADDR IS NOT NULL", action="quarantine")],
        columns=[ColumnDef(name="EMAIL_ADDR", type="string"), ColumnDef(name="MBR_STATUS", type="string")],
    )


def test_quarantine_table_has_retention_and_phi_marker() -> None:
    sql = render.quarantine(_dataset(), retention_days=14)
    assert "'delta.logRetentionDuration' = 'interval 14 days'" in sql
    assert "'delta.deletedFileRetentionDuration' = 'interval 14 days'" in sql
    assert "'gaia.sensitive' = 'true'" in sql and "'gaia.quarantine_of' = 'member'" in sql
    assert sql.index("TBLPROPERTIES") < sql.index("AS SELECT")


class _Collector:
    def describe(self, asset: AssetRef) -> TableSchema:
        return TableSchema(
            asset=asset,
            columns=[
                ColumnSchema(name="C_EMAIL", data_type="string", tags={"pii": "email", "owner": "crm"}),
                ColumnSchema(name="STS", data_type="string"),
            ],
        )


def _spec(stream: bool = False) -> PipelineSpec:
    return PipelineSpec(
        pipeline_id="pipe:general",
        name="general",
        subject_area="General",
        catalog="gaia_demo",
        schema="curated",
        datasets=[_dataset(stream)],
        project_ids=["p1"],
    )


def _g(store: Any) -> Any:
    g = dataclasses.replace(gaia(store), collector=_Collector())
    store.insert(
        "gaia_mappings",
        [
            {
                "mapping_id": f"m{i}",
                "project_id": "p1",
                "target_column": tc,
                "source_refs_json": json.dumps([f"{SRC}.{sc}"]),
                "status": "approved",
                "is_current": True,
                "version": 1,
            }
            for i, (tc, sc) in enumerate((("EMAIL_ADDR", "C_EMAIL"), ("MBR_STATUS", "STS")))
        ],
    )
    return g


def test_governance_sql_copies_source_pii_tags(store) -> None:
    sql = governance.governance_sql(_g(store), _spec())
    fq = "`gaia_demo`.`curated`.`member_quarantine`"
    assert f"ALTER TABLE {fq} SET TAGS ('gaia_sensitive' = 'true', 'gaia_quarantine_of' = 'member');" in sql
    assert (
        f"ALTER TABLE {fq} ALTER COLUMN `EMAIL_ADDR` SET TAGS ('gaia_pii' = 'likely', 'pii' = 'email');"
        in sql
    )
    assert "owner" not in sql and "MBR_STATUS" not in sql


def test_prod_quarantine_tables_are_governed_too(store) -> None:
    g = _g(store)
    g.cfg.pipelines.prod_schema = "gaia_prod.curated"
    sql = governance.governance_sql(g, _spec())
    assert "-- dev" in sql and "-- prod" in sql
    assert "`gaia_prod`.`curated`.`member_quarantine`" in sql and "`gaia_demo`.`curated`" in sql
    ran: list[str] = []

    class _Eng:
        def sql(self, q: str) -> list[dict[str, Any]]:
            ran.append(q)
            return []

    g = dataclasses.replace(g, engine=_Eng())
    g.cfg.adapter = "databricks"
    governance.apply(g, _spec(stream=True), "u1")  # whichever env updated, every env is tagged
    assert any("`gaia_prod`" in q for q in ran) and any("`gaia_demo`" in q for q in ran)
    names = {t.fq_name for t in governance.quarantine_tables(g, _spec())}
    assert names == {"gaia_demo.curated.member_quarantine", "gaia_prod.curated.member_quarantine"}


def test_a_source_table_is_described_once_for_dev_and_production(store) -> None:
    """Settings, Grants took 15 seconds live: every table was described again for each environment, one by one."""
    from gaia.services.snapshot import SnapshotStore

    g = _g(store)
    g.cfg.pipelines.prod_schema = "gaia_prod.curated"
    asked: list[str] = []
    describe = g.collector.describe
    g.collector.describe = lambda a: asked.append(a.asset_id) or describe(a)  # type: ignore[method-assign]
    one_by_one = governance.quarantine_tables(g, _spec())
    assert len(one_by_one) == 2 and len(asked) == 1
    asked.clear()
    beside = dataclasses.replace(g, store=SnapshotStore(store, workers=4))
    assert governance.quarantine_tables(beside, _spec()) == one_by_one and len(asked) == 1


def test_no_governance_without_quarantine_rules(store) -> None:
    spec = _spec()
    spec.datasets[0].expectations[0].action = "warn"
    assert governance.governance_sql(_g(store), spec) == ""


def test_old_failing_rows_stay_until_a_person_deletes_them(store) -> None:
    ran: list[str] = []

    class _Eng:
        def sql(self, q: str) -> list[dict[str, Any]]:
            ran.append(q)
            return []

    g = dataclasses.replace(_g(store), engine=_Eng())
    assert governance.apply(g, _spec(stream=True), "u1") == []  # local adapter: nothing to run
    g.cfg.adapter = "databricks"
    out = governance.apply(g, _spec(stream=True), "u1")
    assert all(o.startswith("ok:") for o in out)
    assert not any(q.startswith("DELETE") for q in ran)  # D-254: nobody has seen those rows yet
    assert store.select("gaia_audit_log", {"action": "quarantine_governance"})


def _cfg(**privacy: Any) -> Any:
    import conftest
    from gaia.domain import load_config

    cfg = load_config(conftest.DEMO_CONFIG)
    for k, v in privacy.items():
        setattr(cfg.privacy, k, v)
    return cfg


def test_grant_script_section_8_restricts_quarantine_reads() -> None:
    t = governance.QuarantineTable(
        fq_name="gaia_demo.curated.member_quarantine", of="member", retention_days=30
    )
    text = grant_script(_cfg(data_viewer_group="dv-group"), "gaia-sp", quarantine=[t])
    assert "-- 8. Quarantine tables" in text
    assert "GRANT SELECT ON TABLE `gaia_demo`.`curated`.`member_quarantine` TO `dv-group`;" in text
    assert "Readers of gaia_demo.curated also read it." in text and "grants only add access" in text
    assert (
        "ALTER TABLE `gaia_demo`.`curated`.`member_quarantine` SET TAGS ('gaia_sensitive' = 'true');" in text
    )
    placeholder = grant_script(_cfg(), "gaia-sp", quarantine=[t])
    assert (
        "`<data viewer group>`" in placeholder
        and "WARNING: privacy.data_viewer_group is not set" in placeholder
    )


def test_grant_script_section_1c_revokes_other_readers() -> None:
    cfg = _cfg(data_viewer_group="dv-group")
    cfg.audit.admin_group = "auditors"
    state = f"`{cfg.state.catalog}`.`{cfg.state.schema_}`"
    text = grant_script(
        cfg,
        "gaia-sp",
        app_principal="gaia-app",
        state_grants=[
            ("gaia-sp", "ALL PRIVILEGES"),
            ("gaia-app", "SELECT"),
            ("auditors", "SELECT"),
            ("dv-group", "SELECT"),
            ("analysts", "SELECT"),
            ("bi", "USE SCHEMA"),
        ],
    )
    assert "-- 1c. GAIA's schema can hold sensitive data" in text
    assert f"REVOKE SELECT ON SCHEMA {state} FROM `analysts`;" in text
    for keep in ("gaia-sp", "gaia-app", "auditors", "dv-group", "bi"):
        assert f"ON SCHEMA {state} FROM `{keep}`;" not in text
    assert f"GRANT USE SCHEMA, SELECT ON SCHEMA {state} TO `dv-group`;" in text
    assert "revoke SELECT from any other principal" in grant_script(_cfg(), "gaia-sp")  # without --inspect


def test_grant_script_revokes_auditor_group_schema_read() -> None:
    from gaia.adapters.databricks.grants import auditor_section, phi_store_section

    cfg = _cfg(data_viewer_group="dv-group")
    cfg.audit.auditor_group = "auditor-grp"
    state = f"`{cfg.state.catalog}`.`{cfg.state.schema_}`"
    lines = phi_store_section(cfg, "gaia-sp", "gaia-app", [("auditor-grp", "SELECT"), ("random", "SELECT")])
    assert f"REVOKE SELECT ON SCHEMA {state} FROM `auditor-grp`;" in lines
    assert f"REVOKE SELECT ON SCHEMA {state} FROM `random`;" in lines
    section = "\n".join(auditor_section(cfg))
    assert "GRANT SELECT" not in section  # raw evidence rows hold values: auditors read through the app
    assert f"REVOKE SELECT ON SCHEMA {state} FROM `auditor-grp`;" in section
