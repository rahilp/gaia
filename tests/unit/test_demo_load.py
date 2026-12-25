"""The dev-only demo loader (D-054): it must be explicit, never touch a catalog it doesn't own, and never be
reachable from a GAIA install."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from gaia.demo.companies import COMPANIES
from gaia.demo.load import (
    CONFIRM_DROP,
    CONFIRM_LOAD,
    MARKER,
    DemoRefused,
    drop,
    load,
)

ROOT = Path(__file__).resolve().parents[2]
pytest.importorskip("pyarrow")


class FakeTarget:
    def __init__(self, catalogs: dict[str, str] | None = None) -> None:
        self.catalogs = dict(catalogs or {})  # name -> comment
        self.statements: list[str] = []
        self.tables: dict[str, Any] = {}
        self.files: dict[str, str] = {}

    def sql(self, statement: str) -> list[dict[str, Any]]:
        self.statements.append(statement)
        if statement.startswith("SHOW CATALOGS LIKE"):
            name = statement.split("'")[1]
            return [{"catalog": name}] if name in self.catalogs else []
        if statement.startswith("DESCRIBE CATALOG EXTENDED"):
            name = statement.split("`")[1]
            return [{"info_name": "Comment", "info_value": self.catalogs[name]}]
        if statement.startswith("CREATE CATALOG"):
            self.catalogs[statement.split("`")[1]] = ""
        if statement.startswith("COMMENT ON CATALOG"):
            self.catalogs[statement.split("`")[1]] = statement.split(" IS '", 1)[1].rstrip("'")
        return []

    def write_table(self, full_name: str, table: Any) -> None:
        self.tables[full_name] = table

    def write_file(self, path: str, text: str) -> None:
        self.files[path] = text


AS_OF = date(2026, 12, 17)


def test_load_refuses_without_confirmation() -> None:
    t = FakeTarget()
    with pytest.raises(DemoRefused):
        load(t, catalog="gaia_demo", confirm="", as_of=AS_OF)
    assert t.statements == [] and t.tables == {}


def test_load_never_writes_into_a_catalog_it_does_not_own() -> None:
    t = FakeTarget({"main": "the customer's catalog"})
    with pytest.raises(DemoRefused):
        load(t, catalog="main", confirm=CONFIRM_LOAD, as_of=AS_OF)
    assert t.tables == {}
    assert not any(s.startswith(("CREATE", "COMMENT", "ALTER")) for s in t.statements)


def test_load_builds_demo_with_lineage_metadata_and_replay() -> None:
    t = FakeTarget()
    replayed: list[str] = []
    s = load(t, catalog="dev_demo", confirm=CONFIRM_LOAD, as_of=AS_OF, replay=replayed.append)

    assert t.catalogs["dev_demo"] == MARKER
    assert set(s.lineage_tables) == {"crm.mbr_mstr", "erp.loc"}
    # lineage tables come from raw extracts with source column names, then CTAS renames them
    assert "dev_demo.raw.crm_member_extract" in t.tables
    assert "member_id" in t.tables["dev_demo.raw.crm_member_extract"].column_names
    assert "dev_demo.crm.mbr_mstr" not in t.tables
    ctas = next(x for x in t.statements if "`crm`.`mbr_mstr` AS SELECT" in x)
    assert "`member_id` AS `MBR_ID`" in ctas and "`raw`.`crm_member_extract`" in ctas
    # everything else is written directly, into the demo catalog only
    assert "dev_demo.pos.txn_hdr" in t.tables
    assert all(name.startswith("dev_demo.") for name in t.tables)
    # planted metadata and the query log
    assert any("SET TAGS ('pii' = 'email')" in x for x in t.statements)
    assert any("COMMENT 'Store name'" in x for x in t.statements)
    assert replayed and all("dev_demo." in q for q in replayed)
    assert s.queries_replayed == len(replayed) and s.queries_failed == 0
    # the stand-in query history (D-055) has the system table's columns and every planted query
    hist = t.tables["dev_demo.raw.query_history"]
    assert s.history_table == "dev_demo.raw.query_history" and s.history_rows == hist.num_rows == len(
        replayed
    )
    assert hist.column_names == [
        "statement_text",
        "executed_by",
        "start_time",
        "statement_type",
        "execution_status",
    ]
    assert str(hist.schema.field("start_time").type) == "timestamp[us, tz=UTC]"


def test_reload_into_existing_demo_catalog_is_allowed() -> None:
    t = FakeTarget({"gaia_demo": MARKER})
    load(t, catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=AS_OF)
    assert not any(x.startswith("CREATE CATALOG") for x in t.statements)


def test_drop_only_drops_marked_catalogs() -> None:
    with pytest.raises(DemoRefused):
        drop(FakeTarget({"gaia_demo": MARKER}), catalog="gaia_demo", confirm="")
    with pytest.raises(DemoRefused):
        drop(FakeTarget({"main": "theirs"}), catalog="main", confirm=CONFIRM_DROP)
    t = FakeTarget({"gaia_demo": MARKER})
    assert drop(t, catalog="gaia_demo", confirm=CONFIRM_DROP)
    assert t.statements[-1] == "DROP CATALOG `gaia_demo` CASCADE"


def test_practice_company_loads_into_its_own_catalog_only() -> None:
    insurer = COMPANIES["insurer"]
    t = FakeTarget()
    s = load(t, catalog=insurer.catalog, confirm=CONFIRM_LOAD, as_of=AS_OF, company=insurer)
    assert t.catalogs == {"gaia_insurer": insurer.marker}
    assert set(s.tables) == {"enr.pln_ref", "enr.mbr_elig", "prv.prov_dir", "clm.clm_hdr", "clm.clm_ln"}
    assert set(s.lineage_tables) == {"enr.mbr_elig", "prv.prov_dir"}
    assert all(name.startswith("gaia_insurer.") for name in t.tables)
    assert not any("`pos`" in x or "`crm`" in x for x in t.statements)
    # one company's loader never writes to, or drops, another's catalog
    crunchy = FakeTarget({"gaia_demo": MARKER})
    with pytest.raises(DemoRefused):
        load(crunchy, catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=AS_OF, company=insurer)
    with pytest.raises(DemoRefused):
        drop(crunchy, catalog="gaia_demo", confirm=CONFIRM_DROP, marker=insurer.marker)
    assert len({c.marker for c in COMPANIES.values()} | {MARKER}) == 4
    assert drop(t, catalog="gaia_insurer", confirm=CONFIRM_DROP, marker=insurer.marker)


def test_install_bundles_never_reference_demo_data() -> None:
    dbx = ROOT / "platforms" / "databricks"
    for bundle in ("core", "quality", "mapping", "semantics"):
        text = (dbx / bundle / "databricks.yml").read_text()
        assert "demo_load" not in text and "demo_prep" not in text and "gaia_demo" not in text, bundle


def test_demo_bundle_is_dev_only_and_unscheduled() -> None:
    doc = yaml.safe_load((ROOT / "platforms" / "databricks" / "demo" / "databricks.yml").read_text())
    assert set(doc["targets"]) == {"dev"}
    for job in doc["resources"]["jobs"].values():
        assert "schedule" not in job and "trigger" not in job
        assert {"name": "confirm", "default": ""} in job["parameters"]


class SchemaTarget(FakeTarget):
    """Also answers for GAIA's own schema (D-108)."""

    def __init__(self, *, schema_exists: bool = False, installed: bool = False, marked: bool = False) -> None:
        super().__init__()
        self.schema_exists, self.installed, self.marked = schema_exists, installed, marked

    def sql(self, statement: str) -> list[dict[str, Any]]:
        if statement.startswith("SHOW SCHEMAS IN"):
            self.statements.append(statement)
            return [{"databaseName": "gaia"}] if self.schema_exists else []
        if statement.startswith("DESCRIBE SCHEMA EXTENDED"):
            self.statements.append(statement)
            return [{"info_name": "Properties", "info_value": "((gaia.env,dev))" if self.marked else ""}]
        if statement.startswith("SHOW TABLES IN"):
            self.statements.append(statement)
            return [{"database": "gaia", "tableName": "gaia_install"}] if self.installed else []
        return super().sql(statement)


def test_load_leaves_a_file_for_the_landing_pipeline() -> None:
    t = FakeTarget()
    load(t, catalog="dev_demo", confirm=CONFIRM_LOAD, as_of=AS_OF)
    assert "CREATE VOLUME IF NOT EXISTS `dev_demo`.`landing`.`partner_feed`" in t.statements
    ((path, text),) = t.files.items()
    assert path == "/Volumes/dev_demo/landing/partner_feed/partner_visits_2026-12-17.csv"
    assert text.startswith("PARTNER_CODE,MBR_ID,") and len(text.splitlines()) == 201


def test_load_marks_gaia_schema_dev() -> None:
    t = SchemaTarget()
    load(t, catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=AS_OF, gaia_schema="workspace.gaia")
    assert "CREATE SCHEMA IF NOT EXISTS `workspace`.`gaia`" in t.statements
    assert "ALTER SCHEMA `workspace`.`gaia` SET DBPROPERTIES ('gaia.env' = 'dev')" in t.statements
    marked = SchemaTarget(schema_exists=True, installed=True, marked=True)  # a reload: marked again
    load(marked, catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=AS_OF, gaia_schema="workspace.gaia")
    assert any(s.startswith("ALTER SCHEMA `workspace`.`gaia`") for s in marked.statements)


def test_loader_wont_mark_existing_unmarked_install() -> None:
    t = SchemaTarget(schema_exists=True, installed=True)
    with pytest.raises(DemoRefused, match="isn't marked as dev"):
        load(t, catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=AS_OF, gaia_schema="workspace.gaia")
    assert not any(s.startswith("ALTER SCHEMA") for s in t.statements) and t.tables == {}
