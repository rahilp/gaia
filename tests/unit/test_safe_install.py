"""What has to hold before Gaia goes into a customer's workspace: secrets and other sensitive samples stay out of prompts,
the script grants only what the scope needs, and a wheel that doesn't belong to the bundles is refused."""

from __future__ import annotations

import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from conftest import ROOT
from gaia import __version__
from gaia.adapters.databricks.grant_scope import FINDER_COLUMN, also_opened, overlap, scope_plan
from gaia.adapters.databricks.grants import (
    APP_SYSTEM_TABLES,
    JOB_SYSTEM_TABLES,
    grant_script,
    scope_grant_script,
)
from gaia.domain.assets import ColumnProfile, ValueCount
from gaia.domain.config import GaiaConfig, PrivacyConfig
from gaia.domain.sensitivity import Verdict, classify, name_category
from gaia.domain.unfamiliar import unchecked_reason
from gaia.services.masking import NO_SECRET, mask_column_profile, mask_rows, mask_value, prompt_value

SPECIAL = {"secret", "health", "pay", "protected_trait"}


# -- 1. what is sensitive ------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kind", "names"),
    [
        ("secret", "access_token api_key apikey password UserPassword password_hash client_secret refreshToken token "
         "db_password pin cvv private_key connection_string session_token otp_code"),
        ("health", "diagnosis_code diag_cd dx1 PRIN_DX icd10_code allergies blood_type disease_name lab_result"),
        ("pay", "salary base_salary annual_salary_usd hourly_rate wage gross_pay bonus_amount salary_band empSalary"),
        ("protected_trait", "race gender ethnicity sex_cd race_code marital_status religion gender_identity GNDR_CD"),
    ],
)  # fmt: skip
def test_names_of_secrets_health_pay_and_traits(kind: str, names: str) -> None:
    assert {n: name_category(n) for n in names.split()} == dict.fromkeys(names.split(), kind)


def test_ordinary_columns_are_not_taken_for_them() -> None:
    names = [
        "token_count",
        "paid_flag",
        "gender_neutral_name",
        "tokens_used",
        "total_tokens",
        "input_token",
        "output_token",
        "max_tokens",
        "token_type",
        "token_expires_at",
        "password_changed_at",
        "is_secret",
        "has_password",
        "secretary_office",
        "race_id",
        "race_date",
        "status_code",
        "order_type_code",
        "pay_date",
        "payment_amount",
        "payroll_run_id",
        "net_income",
        "operating_income",
        "diagnostic_code",
        "salary_count",
        "diagnosis_count",
        "primary_key",
        "public_key",
        "sort_key",
        "product_key",
        "pass_flag",
        "condition_code",
        "treatment_group",
        "bonus_points",
        "racetrack",
        "sextant",
        "key_count",
        "access_level",
        "procedure_code",
    ]
    assert {n: name_category(n) for n in names if name_category(n) in SPECIAL} == {}


def _col(name: str, *values: str, **kw: Any) -> ColumnProfile:
    longest = max(map(len, values), default=0)
    return ColumnProfile(
        column_name=name,
        data_type="string",
        row_count=10,
        distinct_count=len(values),
        top_values=[ValueCount(value=v, count=1) for v in values],
        min_value=min(values),
        max_value=max(values),
        pattern_shapes=[ValueCount(value="aaa", count=1)],
        **{"max_length": longest, **kw},
    )


@pytest.mark.parametrize("on", [True, False])
def test_a_secret_is_never_kept_shown_or_sent(on: bool) -> None:
    pv = PrivacyConfig(mask_pii=on)
    for name in ("password", "access_token"):
        kept = mask_column_profile(_col(name, "hunter2"), classify(name, privacy=pv), pv)
        assert kept.top_values == [] and kept.pattern_shapes == [] and kept.min_value is None
        assert "hunter2" not in kept.model_dump_json() and kept.sensitive
        assert mask_rows([{name: "hunter2"}], {name: classify(name, privacy=pv)}, pv) == [{name: NO_SECRET}]
    inside = classify("settings", privacy=pv, data_type="struct<host:string,password:string>")
    assert inside.secret
    # a key in a column called something else
    for v in (
        "AKIA" + "ABCD1234EFGH5678",
        "ghp_" + "a1B2" * 9,
        "eyJhbGciOiJI.eyJzdWIiOiIx.abc",
        "x password=hunter2",
    ):
        assert mask_value(v, sensitive_column=False, privacy=pv) == NO_SECRET
        assert prompt_value(v, sensitive_column=False, privacy=pv) == NO_SECRET
    assert mask_value("status: ok", sensitive_column=False, privacy=pv) == "status: ok"


def test_long_free_text_is_held_back_and_not_suggested_for_a_mask() -> None:
    told = "Called Maria Lopez on Tuesday about the fall she had at work last week"
    assert unchecked_reason(_col("case_description", told)) == "unchecked:long_text"
    assert Verdict(True, ("unchecked:long_text",)).unchecked  # Governance passes over what is only unchecked
    assert unchecked_reason(_col("status_description", "Waiting for parts", "Done")) is None


# -- 3 and 4. grants -----------------------------------------------------------------------------------------
def _cfg(include: list[str], exclude: list[str] | None = None, **more: Any) -> GaiaConfig:
    return GaiaConfig.model_validate(
        {
            "state": {"catalog": "own", "schema": "gaia"},
            "scope": {"include": include, "exclude": exclude or []},
            **more,
        }
    )


def _run(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.startswith(("GRANT", "REVOKE"))]


KNOWN = ["fin.sales.orders", "fin.secret.board_pay", "hr.payroll.bonus", "hr.payroll.salary"]


def test_an_excluded_schema_is_not_granted() -> None:
    cfg = _cfg(["fin.*"], ["fin.secret.*"])
    text = grant_script(cfg, "jobs-sp", app_principal="app-sp", tables=KNOWN)
    grants = [x for x in _run(text) if x.startswith("GRANT")]
    assert not [x for x in grants if "secret" in x]
    assert not [x for x in grants if "ON CATALOG `fin`" in x and re.search("SELECT|MODIFY|USE SCHEMA", x)]
    for who in ("jobs-sp", "app-sp"):
        assert f"GRANT USE SCHEMA, SELECT ON SCHEMA `fin`.`sales` TO `{who}`;" in grants
        assert f"GRANT USE CATALOG ON CATALOG `fin` TO `{who}`;" in grants
    # an install that has the old, wide grant loses it, after the narrow ones are in place
    lines = _run(text)
    old = lines.index("REVOKE SELECT, MODIFY ON CATALOG `fin` FROM `jobs-sp`;")
    assert old > lines.index("GRANT USE SCHEMA, SELECT ON SCHEMA `fin`.`sales` TO `jobs-sp`;")
    assert "REVOKE SELECT ON CATALOG `fin` FROM `app-sp`;" in lines
    assert "fin.secret.*" in text and FINDER_COLUMN in text


def test_one_named_table_does_not_open_its_schema() -> None:
    text = grant_script(_cfg(["hr.payroll.bonus"]), "jobs-sp", app_principal="app-sp", tables=KNOWN)
    grants = [x for x in _run(text) if x.startswith("GRANT") and "`hr`" in x]
    assert grants == [
        "GRANT USE CATALOG ON CATALOG `hr` TO `jobs-sp`;",
        "GRANT USE SCHEMA ON SCHEMA `hr`.`payroll` TO `jobs-sp`;",
        "GRANT SELECT ON TABLE `hr`.`payroll`.`bonus` TO `jobs-sp`;",
        "GRANT USE CATALOG ON CATALOG `hr` TO `app-sp`;",
        "GRANT USE SCHEMA ON SCHEMA `hr`.`payroll` TO `app-sp`;",
        "GRANT SELECT ON TABLE `hr`.`payroll`.`bonus` TO `app-sp`;",
    ]
    assert (
        "GRANT MODIFY ON TABLE" in text.split("SELECT DISTINCT")[1]
    )  # from the query, which knows tables from views


def test_whole_places_are_still_granted_whole() -> None:
    plan = scope_plan(_cfg(["sales.*", "ops.*.*", "crm.core.*"], ["own.gaia.*", "crm.other.*"]))
    assert (plan.catalogs, plan.schemas, plan.partly) == (["sales", "ops"], [("crm", "core")], [])
    # the audit evidence is never opened for changes by a grant on its catalog
    audited = _cfg(["sales.*"], audit={"audit_schema": "sales.evidence", "admin_group": "auditors"})
    assert scope_plan(audited).catalogs == []
    assert overlap("*.tmp_*", "crm.core.*") and not overlap("fin.secret.*", "fin.sales.*")
    assert overlap("a.[bc]?.x", "a.*") and not overlap("a.b", "a.b.*")


def test_governance_manages_only_the_tables_in_scope() -> None:
    cfg = _cfg(["hr.payroll.bonus"], modules=["governance"], governance={"policy_schema": "own.policies"})
    text = grant_script(cfg, "jobs-sp")
    assert "GRANT MANAGE ON TABLE `hr`.`payroll`.`bonus` TO `jobs-sp`;" in text
    assert "GRANT MANAGE ON SCHEMA `hr`" not in text
    assert "REVOKE SELECT, MODIFY, MANAGE ON SCHEMA `hr`.`payroll` FROM `jobs-sp`;" in text


def test_a_persons_own_access_is_not_taken_away() -> None:
    text = grant_script(_cfg(["hr.payroll.bonus"]), "ana@acme.example", app_principal="app-sp")
    assert not [x for x in _run(text) if x.startswith("REVOKE") and "ana@" in x]
    assert "-- REVOKE SELECT, MODIFY ON SCHEMA `hr`.`payroll` FROM `ana@acme.example`;" in text
    assert "REVOKE SELECT ON SCHEMA `hr`.`payroll` FROM `app-sp`;" in _run(text)


def test_tables_left_open_are_listed() -> None:
    cfg = _cfg(["fin.*"], ["fin.curated.private*"], mapping={"target_schema": "fin.curated"})
    assert also_opened(cfg) == ["any table in fin.curated that matches fin.curated.private*"]
    known = ["fin.curated.private_notes", "fin.curated.mapped"]
    assert also_opened(cfg, known) == ["fin.curated.private_notes"]
    text = grant_script(cfg, "jobs-sp", tables=known)
    assert "ALSO OPEN TO GAIA" in text and "--       fin.curated.private_notes" in text
    assert "ON SCHEMA `fin`.`curated` FROM" not in text  # Gaia writes there: it keeps that grant


def test_the_query_writes_the_lines_for_tables_gaia_does_not_know() -> None:
    import sqlglot

    from gaia.install.steps import statements

    cfg = _cfg(["fin.*", "hr.p?y.x_*"], ["fin.secret.*"])
    text = scope_grant_script(
        cfg, "jobs-sp", cfg.scope.include, app_principal="app-sp", tables=["fin.sales.orders"]
    )
    [query] = [s for s in statements(text) if s.startswith("SELECT")]
    sqlglot.parse_one(query, dialect="databricks")
    wanted, out, done = (re.compile(x) for x in re.findall(r"RLIKE '([^']+)'", query))
    assert wanted.match("fin.any.table") and wanted.match("hr.pay.x_1") and not wanted.match("hr.pay.y")
    assert out.match("fin.secret.t") and done.match("fin.sales.orders")


def test_only_the_system_tables_gaia_reads() -> None:
    text = grant_script(_cfg([]), "jobs-sp", app_principal="app-sp")
    grants = [x for x in _run(text) if x.startswith("GRANT")]
    assert not [x for x in grants if re.search(r"SELECT.* ON SCHEMA system", x)]
    for who, names in (("jobs-sp", JOB_SYSTEM_TABLES), ("app-sp", APP_SYSTEM_TABLES)):
        got = {
            x.split()[4] for x in grants if x.startswith("GRANT SELECT ON TABLE system") and f"`{who}`" in x
        }
        assert got == set(names)
        assert f"REVOKE SELECT ON SCHEMA system.access FROM `{who}`;" in text
    read = set()
    for p in (ROOT / "src/gaia").rglob("*.py"):
        if "install" not in p.parts and "demo" not in p.parts:
            read |= set(re.findall(r"FROM (system\.(?:access|query)\.\w+)", p.read_text()))
    assert read <= set(JOB_SYSTEM_TABLES)


def test_run_grants_also_runs_what_the_query_returns() -> None:
    from types import SimpleNamespace

    from gaia.install.steps import _run_statements

    ran: list[str] = []

    def sql(s: str, _: str) -> list[list[str]]:
        ran.append(s)
        found = ["GRANT SELECT ON TABLE `a`.`b`.`c` TO `x`;", "DROP TABLE t"]
        return [[f] for f in found] if FINDER_COLUMN in s else []

    ctx: Any = SimpleNamespace(
        db=SimpleNamespace(sql=sql, allowed_sql=set()), a=SimpleNamespace(warehouse_id="w"), out=print
    )
    _run_statements(ctx, [f"SELECT 1 AS {FINDER_COLUMN}"])
    assert "GRANT SELECT ON TABLE `a`.`b`.`c` TO `x`" in ran and "DROP TABLE t" not in ran


def test_the_app_asks_only_who_is_signed_in() -> None:
    import yaml

    raw = yaml.safe_load((ROOT / "platforms/databricks/core/databricks.yml").read_text())
    assert raw["resources"]["apps"]["gaia_app"]["user_api_scopes"] == ["iam.current-user:read"]


# -- 2. the wheel --------------------------------------------------------------------------------------------
def _wheel(folder: Path, *, version: str = __version__, without: str = "", sql: bool = True) -> Path:
    from gaia.install.main import bundle_entry_points

    path = folder / f"gaia-{version}-cp311-cp311-manylinux_2_28_x86_64.whl"
    jobs = [e for e in bundle_entry_points(ROOT) if e != without]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            f"gaia-{version}.dist-info/METADATA", f"Metadata-Version: 2.4\nName: gaia\nVersion: {version}\n"
        )
        z.writestr(
            f"gaia-{version}.dist-info/entry_points.txt",
            "[console_scripts]\n" + "\n".join(f"{j} = gaia.jobs:x" for j in jobs),
        )
        for p in (ROOT / "src/gaia/migrations").rglob("*.sql") if sql else ():
            z.writestr(p.relative_to(ROOT / "src").as_posix(), "")
    return path


def test_a_wheel_that_does_not_fit_the_bundles_is_refused(tmp_path: Path) -> None:
    from gaia.install.main import Paths, check_wheel, main

    assert check_wheel(_wheel(tmp_path), ROOT) == ""
    assert check_wheel(_wheel(tmp_path, version=f"{__version__}+c20270101000000"), ROOT) == ""
    old = check_wheel(_wheel(tmp_path, version="0.1.0"), ROOT)
    assert "version 0.1.0" in old and __version__ in old and "make fetch-release" in old
    bad = _wheel(tmp_path, without="governance_apply")
    assert "governance_apply (governance)" in check_wheel(bad, ROOT)
    assert "database changes" in check_wheel(_wheel(tmp_path, sql=False), ROOT)
    said: list[str] = []
    args = ["--wheel", str(_wheel(tmp_path, without="core_setup"))]
    assert main(args, paths=Paths(root=ROOT), out=said.append) == 2
    assert "core_setup (core)" in said[0]


def test_the_version_is_written_in_one_place() -> None:
    import tomllib

    assert tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"] == __version__
    made = subprocess.run(
        ["make", "-n", "fetch-release"], cwd=ROOT, capture_output=True, text=True, timeout=30, check=True
    )
    assert f"gh release download v{__version__} " in made.stdout
    for doc in ("INSTALL_DATABRICKS.md", "INSTALL_QUICKSTART.md"):
        assert "VERSION=v" not in (ROOT / "docs" / doc).read_text()


# -- 4 and 5. who runs the jobs, and who sees what -----------------------------------------------------------
def test_a_first_install_suggests_a_service_principal() -> None:
    from gaia.install.answers import JOBS_QUESTION, fill_missing

    base = {"workspace": {"host": "https://x.example"}, "warehouse_id": "w1", "state": {"catalog": "c"}}
    asked: list[str] = []

    def ask(q: str, _: str) -> str:
        asked.append(q)
        return "1234"

    got = fill_missing(base, ask, first=True)
    assert asked == [JOBS_QUESTION]
    assert got["jobs"] == {"run_as": "service_principal", "service_principal": "1234"}
    assert "jobs" not in fill_missing({**base}, ask) or len(asked) == 1  # an upgrade isn't asked


def test_the_install_guides_say_who_sees_values() -> None:
    for doc in ("INSTALL_DATABRICKS.md", "INSTALL_QUICKSTART.md"):
        assert re.search(r"can't\s+open in Databricks", (ROOT / "docs" / doc).read_text())


def test_masks_suggested_for_the_new_kinds_make_sense() -> None:
    from gaia.domain import governance as gov
    from gaia.services.governance import said_kind

    pv = PrivacyConfig()
    for name, dtype, how in (("gender", "string", "redact"), ("salary", "decimal(10,2)", "null")):
        v = classify(name, privacy=pv)
        assert v.sensitive and not v.unchecked  # so Governance may suggest a mask
        assert gov.default_strategy(gov.category_of(v.reasons, name_category(name)), dtype) == how
    assert not classify("status_code", privacy=pv) and not classify("order_type_code", privacy=pv)
    for kind in SPECIAL:
        assert not said_kind(kind).endswith(" numbers")  # not "pay numbers"
