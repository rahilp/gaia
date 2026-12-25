"""The SQL of a masked pipeline table (D-230)."""

from __future__ import annotations

import pytest

from gaia.adapters.databricks.governance import statements
from gaia.adapters.databricks.grants import governance_section
from gaia.domain import governance as gov
from gaia.domain.config import GaiaConfig
from gaia.domain.pipelines import ColumnDef, Dataset, Expectation, Flow, PipelineSpec
from gaia.services.pipelines import masks, render

FN = "ops.policies.gaia_mask_member_email_1"
COLS = [ColumnDef(name="id", type="string"), ColumnDef(name="email", type="string", comment="it's theirs")]


def _spec(kind: str, **kw) -> PipelineSpec:
    main = Dataset(
        name="member", layer="silver", kind=kind, keys=["id"], sql="SELECT * FROM {{stg_member}}", **kw
    )
    if kind == "auto_cdc":
        main.flows, main.sequence_by = [Flow(name="f", sql="SELECT * FROM {{stream:stg_member}}")], "id"
    stg = Dataset(
        name="stg_member",
        layer="staging",
        kind="temp_view",
        sql="SELECT id, email FROM c.s.t",
        quarantine="member_quarantine",
        expectations=[Expectation(name="id_present", expr="id IS NOT NULL", action="quarantine")],
    )
    check = Dataset(
        name="member_key_check",
        layer="validation",
        kind="materialized_view",
        sql="SELECT `id`, COUNT(*) AS rows_per_key FROM {{member}} GROUP BY `id` HAVING COUNT(*) > 1",
        expectations=[Expectation(name="business_key_unique", expr="rows_per_key = 1")],
    )
    return PipelineSpec(
        pipeline_id="pl:x",
        name="gaia_x",
        subject_area="X",
        catalog="c",
        schema="dev",
        datasets=[stg, main, check],
        outputs={"member": COLS},
    )


def _write(monkeypatch, spec: PipelineSpec, wanted: dict[str, str]) -> dict[str, str]:
    monkeypatch.setattr(masks, "wanted", lambda _g, _pid: {"member": wanted} if wanted else {})
    masks.write_into(None, spec)  # type: ignore[arg-type]
    return {k.rsplit("/", 1)[-1]: v for k, v in render.files(spec).items()}


@pytest.mark.parametrize("kind", ["materialized_view", "auto_cdc", "auto_cdc_snapshot"])
def test_the_mask_is_in_the_schema_of_the_table_and_its_copies(monkeypatch, kind) -> None:
    out = _write(monkeypatch, _spec(kind), {"email": FN, "id": FN.replace("email", "id")})
    line = "`email` STRING MASK `ops`.`policies`.`gaia_mask_member_email_1` COMMENT 'it"
    assert line in out["member.sql"] and line in out["member_quarantine.sql"]
    assert "`id` STRING MASK" in out["member_key_check.sql"]
    assert "`rows_per_key` BIGINT" in out["member_key_check.sql"]
    assert "MASK" not in out["stg_member.sql"]


def test_code_without_masks_is_what_it_was(monkeypatch) -> None:
    """An upgrade alone changes no code and no hash, so nothing has to be approved or deployed again."""
    spec = _spec("auto_cdc_snapshot")
    before, h = render.files(spec), spec.spec_hash()
    assert set(_write(monkeypatch, spec, {}).values()) == set(before.values()) and spec.spec_hash() == h
    assert "masks" not in str(before)
    _write(monkeypatch, spec, {"email": FN})
    assert spec.spec_hash() != h


def test_a_table_with_history_is_refused_not_left_open(monkeypatch) -> None:
    with pytest.raises(ValueError, match="history"):
        _write(monkeypatch, _spec("auto_cdc_snapshot", scd_type=2), {"email": FN})


def test_one_function_for_dev_and_prod() -> None:
    home = {"id": "pl:x", "table": "member"}
    names = {
        gov.function_name("ops.policies", "mask", f"c.{s}.member", "email", home) for s in ("dev", "prod")
    }
    assert len(names) == 1
    keys = {
        gov.Control(
            kind="mask", asset_id=f"c.{s}.member", column_name="email", params={"pipeline": home}
        ).control_id()
        for s in ("dev", "prod")
    }
    assert len(keys) == 1


@pytest.mark.parametrize(
    ("kind", "verb"),
    [
        ("STREAMING_TABLE", "ALTER STREAMING TABLE"),
        ("MATERIALIZED_VIEW", "ALTER MATERIALIZED VIEW"),
        ("MANAGED", "ALTER TABLE"),
    ],
)
def test_each_kind_of_table_has_its_statement(kind, verb) -> None:
    st = gov.TableState(asset_id="c.dev.member", table_type=kind, columns={"email": "string"})
    params = {"strategy": "redact", "clear_groups": ["a"], "function": FN}
    c = gov.Control(kind="mask", asset_id="c.dev.member", column_name="email", params=params)
    sql = statements(c, st)
    assert (
        sql[1]
        == f"{verb} `c`.`dev`.`member` ALTER COLUMN `email` SET MASK `ops`.`policies`.`gaia_mask_member_email_1`"
    )


def test_who_runs_the_pipelines_may_use_the_functions() -> None:
    cfg = GaiaConfig.model_validate(
        {
            "scope": {"include": ["c.raw.*"]},
            "state": {"catalog": "ops", "schema": "gaia"},
            "modules": ["core", "pipelines", "governance"],
            "governance": {"policy_schema": "ops.policies"},
            "pipelines": {
                "dev_schema": "c.dev",
                "prod_schema": "c.prod",
                "run_as_dev": "sp-dev",
                "run_as_prod": "sp-prod",
            },
        }
    )
    sql = "\n".join(governance_section(cfg, "jobs-sp"))
    for want in (
        "GRANT USE SCHEMA, EXECUTE ON SCHEMA `ops`.`policies` TO `sp-prod`;",
        "GRANT USE SCHEMA, EXECUTE ON SCHEMA `ops`.`policies` TO `sp-dev`;",
        "GRANT MANAGE ON SCHEMA `c`.`prod` TO `jobs-sp`;",
        "GRANT MANAGE ON SCHEMA `c`.`dev` TO `jobs-sp`;",
    ):
        assert want in sql, sql


def test_a_blank_dev_schema_is_the_one_the_pipelines_use() -> None:
    cfg = GaiaConfig.model_validate(
        {
            "scope": {"include": ["c.raw.*"]},
            "state": {"catalog": "ops", "schema": "gaia"},
            "modules": ["core", "pipelines", "governance"],
            "governance": {"policy_schema": "ops.policies"},
            "mapping": {"target_schema": "c.silver"},
        }
    )
    assert "GRANT MANAGE ON SCHEMA `c`.`silver_dev` TO `jobs-sp`;" in governance_section(cfg, "jobs-sp")
