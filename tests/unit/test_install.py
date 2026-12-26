"""The customer installer (tools/install.py → gaia.install) against a fake Databricks CLI. Nothing real runs."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import ROOT
from gaia import __version__
from gaia.domain import load_config
from gaia.install import MODULES
from gaia.install.answers import AnswersError, bundle_vars, render_config, validate
from gaia.install.main import Paths, main
from gaia.install.runner import Databricks, ForbiddenCommand, Result, SubprocessRunner, scrub

HOST = "https://adb-1234.5.azuredatabricks.net"
ME = "installer@acme.example"
SP = "11111111-2222-3333-4444-555555555555"
AP = "99999999-8888-7777-6666-555555555555"
URL = "https://gaia-review-1234.aws.databricksapps.com"
TEMPLATE = ROOT / "platforms" / "databricks" / "config" / "gaia.yaml"
FORBIDDEN_WORDS = (
    "bundle destroy",
    "_teardown",
    "apps delete",
    "apps stop",
    "set-permissions",
    "force-lock",
    "DROP ",
)


def answers(**over: Any) -> dict[str, Any]:
    a: dict[str, Any] = {
        "version": 1,
        "workspace": {"host": HOST},
        "warehouse_id": "abc123",
        "state": {"catalog": "acme_gaia", "schema": "gaia"},
        "scope": {"include": ["sales.*"], "exclude": []},
        "admin_group": "data-platform-admins",
        "modules": ["quality", "mapping", "semantics", "pipelines"],
        "models": {"chat_endpoint": "chat-ep", "embed_endpoint": "embed-ep"},
        "models_approved": True,
        "jobs": {"run_as": "installer"},
        "audit": {
            "schema": "acme_audit.evidence",
            "admin_group": "audit-admins",
            "auditor_group": "internal-audit",
        },
        "privacy": {"phi_store_acknowledged": True, "data_viewer_group": "phi-readers"},
        "query_history": {"pii_access": True},
        "mapping": {"target_schema": "acme_curated.targets"},
        "semantics": {"metric_view_schema": "acme_curated.metrics"},
        "pipelines": {"dev_schema": "", "prod_schema": "acme_prod.curated"},
    }
    for k, v in over.items():
        a[k] = v
    return a


class Fake:
    """A scripted Databricks CLI. ``state`` changes as bundles deploy and jobs run, like a workspace."""

    def __init__(self, *, sp: bool = False, admin: bool = False) -> None:
        self.log: list[list[str]] = []
        self.sql: list[str] = []
        self.sp = sp
        self.admin = admin
        self.host = HOST
        self.wh_state = "STOPPED"
        self.ready: dict[str, str] = {}
        self.missing_catalogs: set[str] = set()
        self.tables = {"sales": ["sales.crm.customers", "sales.pos.orders"], "crm": ["crm.core.members"]}
        self.app = False
        self.app_state = "RUNNING"
        self.jobs: dict[str, Any] = {}  # gaia-core-setup: run_as
        self.schema_exists = False
        self.schema_props: dict[str, str] = {}
        self.gaia_tables: set[str] = set()
        self.grants_applied = False
        self.fail: dict[str, str] = {}  # regex on the command -> error text
        self.run_results: dict[str, str] = {}
        self.runs = 100
        self.scopes: set[str] = set()
        self.acls: list[tuple[str, str, str]] = []
        self.installed: set[str] = set()  # gaia_install rows with status installed

    def _j(self, data: Any) -> Result:
        return Result(0, json.dumps(data))

    def run(self, args: list[str], *, cwd: Path | None = None) -> Result:
        from gaia.install.runner import guard

        guard(args, cwd)
        self.log.append(list(args))
        j = " ".join(args)
        for pat, err in self.fail.items():
            if re.search(pat, j):
                return Result(1, "", err)
        if args[0] == "uv":
            return Result(0, "uv 0.5.0")
        if args[0] == "git":
            return Result(0, "abc1234" if "rev-parse" in j else "")
        if args[-1].endswith("stage_app.py"):
            return Result(0, "staged gaia-0.1.0.whl")
        a = args[1:]
        if a == ["--version"]:
            return Result(0, "Databricks CLI v1.32.0")
        if a[:2] == ["auth", "describe"]:
            return self._j({"username": ME, "details": {"host": self.host}})
        if a[:2] == ["current-user", "me"]:
            groups = [{"display": "users"}] + (
                [{"display": "admins"}, {"display": "metastore-admins"}] if self.admin else []
            )
            return self._j({"userName": ME, "groups": groups})
        if a[:2] == ["metastores", "current"]:
            return self._j({"metastore_id": "ms-1"})
        if a[:2] == ["metastores", "summary"]:
            return self._j({"owner": "metastore-admins"})
        if a[:2] == ["apps", "list"]:
            return self._j([])
        if a[:2] == ["warehouses", "get"]:
            return self._j({"name": "Shared", "state": self.wh_state})
        if a[:2] == ["warehouses", "get-permissions"]:
            return self._j(
                {
                    "access_control_list": [
                        {"user_name": ME, "all_permissions": [{"permission_level": "CAN_MANAGE"}]}
                    ]
                }
            )
        if a[:2] == ["serving-endpoints", "get"]:
            return self._j({"id": f"id-{a[2]}", "state": {"ready": self.ready.get(a[2], "READY")}})
        if a[:2] == ["catalogs", "get"]:
            if a[2] in self.missing_catalogs:
                return Result(1, "", f"Catalog '{a[2]}' does not exist.")
            return self._j({"name": a[2], "owner": "someone-else"})
        if a[:2] == ["system-schemas", "list"]:
            return self._j(
                {
                    "schemas": [
                        {"schema": "access", "state": "ENABLE_COMPLETED"},
                        {"schema": "query", "state": "ENABLE_COMPLETED"},
                    ]
                }
            )
        if a[:3] == ["api", "post", "/api/2.0/sql/statements"]:
            stmt = json.loads(a[a.index("--json") + 1])["statement"]
            self.sql.append(stmt)
            rows: list[list[str]] = []
            m = re.search(r"table_catalog = '(\w+)'", stmt)
            if "gaia_install" in stmt:
                rows = [[x] for x in sorted(self.installed)]
            elif m:
                rows = [t.split(".") for t in self.tables.get(m.group(1), [])]
            elif stmt.startswith("CREATE SCHEMA") and "acme_gaia" in stmt:
                self.schema_exists = True
            elif "ALL PRIVILEGES ON SCHEMA `acme_gaia`" in stmt:
                self.grants_applied = True
            return self._j(
                {"statement_id": "s1", "status": {"state": "SUCCEEDED"}, "result": {"data_array": rows}}
            )
        if a[:2] == ["grants", "get-effective"]:
            if a[2] == "catalog":
                return self._j(
                    {
                        "privilege_assignments": [
                            {"principal": ME, "privileges": [{"privilege": "USE_CATALOG"}]}
                        ]
                    }
                )
            who = a[a.index("--principal") + 1]
            privs = []
            if self.grants_applied:
                privs = ["ALL_PRIVILEGES"] if who in (ME, SP) else ["SELECT", "MODIFY", "USE_SCHEMA"]
            return self._j(
                {
                    "privilege_assignments": [
                        {"principal": who, "privileges": [{"privilege": p} for p in privs]}
                    ]
                }
            )
        if a[:2] == ["service-principals", "list"]:
            return self._j({"Resources": [{"applicationId": SP, "active": True}]})
        if a[:2] == ["schemas", "get"]:
            if not (self.schema_exists or self.grants_applied):
                return Result(1, "", "Schema 'acme_gaia.gaia' does not exist.")
            return self._j({"full_name": a[2], "properties": self.schema_props})
        if a[:2] == ["tables", "exists"]:
            return self._j({"table_exists": a[2].split(".")[-1] in self.gaia_tables})
        if a[:2] == ["apps", "get"]:
            if not self.app:
                return Result(1, "", "App gaia-review does not exist")
            return self._j(
                {
                    "name": "gaia-review",
                    "service_principal_client_id": AP,
                    "url": URL,
                    "app_status": {"state": self.app_state},
                }
            )
        if a[:2] == ["apps", "update-app-thumbnail"]:
            return Result(0, "{}")
        if a[:2] == ["jobs", "list"]:
            return self._j([{"job_id": 11, "creator_user_name": ME}] if self.jobs else [])
        if a[:2] == ["jobs", "get"]:
            params = (
                ["--catalog", self.jobs["catalog"], "--schema", self.jobs["schema"]]
                if "catalog" in self.jobs
                else []
            )
            settings = {
                "run_as": self.jobs.get("run_as", {}),
                "tasks": [
                    {"task_key": "setup", "python_wheel_task": {"parameters": ["--config", "x", *params]}}
                ],
            }
            return self._j({"job_id": 11, "creator_user_name": ME, "settings": settings})
        if a[:2] == ["jobs", "get-run"]:
            return self._j({"state": {"result_state": self.run_results.get(a[2], "SUCCESS")}})
        if a[:2] in (["serving-endpoints", "update-permissions"], ["warehouses", "update-permissions"]):
            return Result(0, "{}")
        if a[:2] == ["secrets", "create-scope"]:
            if a[2] in self.scopes:
                return Result(1, "", f"Error: Scope {a[2]} already exists!")
            self.scopes.add(a[2])
            return Result(0, "")
        if a[:2] == ["secrets", "put-acl"]:
            self.acls.append((a[2], a[3], a[4]))
            return Result(0, "")
        if a[0] == "bundle":
            return self._bundle(a, cwd)
        raise AssertionError(f"unexpected command: {j}")

    def _bundle(self, a: list[str], cwd: Path | None) -> Result:
        bundle = cwd.name if cwd else "?"
        target = a[a.index("-t") + 1]
        if a[1] == "deploy":
            if bundle == "core":
                self.app = True
                v = dict(x.removeprefix("--var=").split("=", 1) for x in a if x.startswith("--var="))
                self.jobs = {
                    "run_as": {"service_principal_name": SP}
                    if target == "customer_sp"
                    else {"user_name": ME},
                    "catalog": v.get("catalog", "main"),
                    "schema": v.get("gaia_schema", "gaia"),
                }
            return Result(0, "Deployment complete!")
        if a[1] == "run":
            key = a[2]
            if key == "gaia_app":
                self.app_state = "RUNNING"
                return Result(0, f"App is running at {URL}")
            self.runs += 1
            if key == "gaia_core_setup":
                self.gaia_tables.add("gaia_install")
                self.gaia_tables.update({"gaia_assets", "gaia_settings"})
                self.installed.add("core")
            else:
                from gaia.migrations import module_tables

                self.gaia_tables.update(module_tables(key.split("_")[1]))
                self.installed.add(key.split("_")[1])
            return Result(0, f"Run URL: {HOST}/?o=1#job/11/run/{self.runs}\n\nTERMINATED SUCCESS")
        if a[1] == "summary":
            return self._j({"resources": {"jobs": {}}})
        raise AssertionError(f"unexpected bundle command {a}")

    # -- views on the log ----------------------------------------------------------------------------
    def bundle_cmds(self) -> list[str]:
        return [" ".join(c[1:]) for c in self.log if c[:2] == ["databricks", "bundle"]]

    def changes(self) -> list[str]:
        """Commands that change something (or stage files)."""
        out = []
        for c in self.log:
            j = " ".join(c)
            if c[-1].endswith("stage_app.py"):
                out.append("stage")
            elif c[:2] in (["databricks", "bundle"], ["databricks", "secrets"]) or "update-permissions" in j:
                out.append(j)
            elif c[:3] == ["databricks", "api", "post"] and '"SELECT' not in j:
                out.append("sql")
        return out


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, Any]:
    cfg = tmp_path / "gaia.yaml"
    shutil.copy(TEMPLATE, cfg)
    return {"paths": Paths(root=ROOT, config=cfg, state_base=tmp_path / "state"), "tmp": tmp_path, "cfg": cfg}


def run(
    env: dict[str, Any], fake: Fake, *argv: str, ans: dict[str, Any] | None = None, ask: Any = None
) -> tuple[int, str]:
    out: list[str] = []
    args = list(argv)
    if ans is not None:
        f = env["tmp"] / "answers.yaml"
        f.write_text(yaml.safe_dump(ans))
        args = ["--answers", str(f), *args]
    clock = iter(f"2026-12-20T10:{i // 60:02d}:{i % 60:02d}Z" for i in range(3600))
    rc = main(args, runner=fake, ask=ask, paths=env["paths"], now=lambda: next(clock), out=out.append)
    return rc, "\n".join(out)


def sdir(env: dict[str, Any]) -> Path:
    [d] = list((env["tmp"] / "state").glob("*"))
    return d


def state(env: dict[str, Any]) -> dict[str, Any]:
    return json.loads((sdir(env) / "state.json").read_text())


# -- answers and gaia.yaml -------------------------------------------------------------------------------


def test_answers_render_config(env: dict[str, Any]) -> None:
    a = validate(answers())
    cfg, text, diff = render_config(env["cfg"], a)
    env["cfg"].write_text(text)
    cfg2 = load_config(env["cfg"])
    assert cfg2 == cfg
    assert (cfg2.state.catalog, cfg2.state.schema_) == ("acme_gaia", "gaia")
    assert cfg2.scope.include == ["sales.*"]
    assert cfg2.scope.exclude == ["acme_gaia.gaia.*", "acme_audit.evidence.*"]
    assert (cfg2.llm.chat_endpoint, cfg2.llm.embed_endpoint) == ("chat-ep", "embed-ep")
    assert cfg2.databricks.warehouse_id == "abc123"
    assert [(r.principal, r.role) for r in cfg2.roles] == [
        ("data-platform-admins", "admin"),
        ("internal-audit", "auditor"),
    ]
    assert (cfg2.audit.audit_schema, cfg2.audit.admin_group, cfg2.audit.auditor_group) == (
        "acme_audit.evidence",
        "audit-admins",
        "internal-audit",
    )
    assert cfg2.privacy.data_viewer_group == "phi-readers"
    assert cfg2.mapping.target_schema == "acme_curated.targets"
    assert cfg2.semantics.metric_view_schema == "acme_curated.metrics"
    assert cfg2.pipelines.prod_schema == "acme_prod.curated"
    assert cfg2.context.query_history_table == ""
    tpl = load_config(TEMPLATE)
    assert cfg2.review == tpl.review and cfg2.llm.response_format == tpl.llm.response_format
    assert text.startswith("# Written by tools/install.py") and "+  catalog: acme_gaia" in diff


def test_config_write_keeps_a_backup(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    before = env["cfg"].read_text()
    rc, _ = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 0
    [backup] = list(sdir(env).glob("gaia.yaml.before-*"))
    assert backup.read_text() == before
    assert load_config(env["cfg"]).state.catalog == "acme_gaia"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"modules": ["quality", "pipelines"]}, "Pipelines needs Mapping"),
        ({"jobs": {"run_as": "service_principal"}}, "needs jobs.service_principal"),
        ({"audit": {"schema": "a.b"}}, "audit.schema needs audit.admin_group"),
        ({"scope": {"include": ["*.crm.*"]}}, "needs a fixed catalog"),
        ({"token": "x"}, "secrets never go"),
        ({"notify_email": "dapi" + "0123456789abcdef" * 2}, "access token"),
        ({"admin_group": "bad`group"}, "backticks"),
        ({"workspace": {"host": "http://adb-1.azuredatabricks.net"}}, "https"),
        ({"surprise": 1}, "Extra inputs are not permitted"),
    ],
)
def test_answers_rejected(env: dict[str, Any], change: dict[str, Any], message: str) -> None:
    from gaia.install.answers import require_complete

    with pytest.raises(AnswersError, match=message):
        require_complete(validate(answers(**change)))
    fake = Fake()
    rc, out = run(env, fake, "--yes", ans=answers(**change))
    assert rc == 2 and message.split()[0] in out
    assert fake.log == []  # nothing ran


def test_flags_override_file_and_prompt_fills_missing(env: dict[str, Any]) -> None:
    ans = answers()
    del ans["warehouse_id"]
    asked: list[str] = []

    def ask(q: str, default: str) -> str:
        asked.append(q)
        return "fromprompt1" if "SQL warehouse" in q else ""

    rc, _ = run(
        env,
        Fake(),
        "--dry-run",
        "--catalog",
        "flagcat",
        ans={**ans, "state": {"catalog": "filecat"}},
        ask=ask,
    )
    assert rc == 0
    proposed = yaml.safe_load(next((env["tmp"] / "state").glob("*/gaia.yaml.proposed")).read_text())
    assert proposed["state"]["catalog"] == "flagcat"  # flag beats the file
    assert proposed["databricks"]["warehouse_id"] == "fromprompt1"  # the prompt filled the gap
    assert any("warehouse" in q for q in asked)


def test_yes_with_missing_inputs_exits_2(env: dict[str, Any]) -> None:
    ans = answers()
    del ans["warehouse_id"], ans["state"]
    rc, out = run(env, Fake(), "--yes", ans=ans)
    assert rc == 2 and "warehouse_id" in out and "state.catalog" in out


def test_bundle_vars_only_declared() -> None:
    vals = {
        "catalog": "c",
        "warehouse_id": "w",
        "job_principal": SP,
        "app_principal": AP,
        "notify_email": None,
    }
    core = bundle_vars(ROOT / "platforms/databricks/core", vals)
    assert "--var=warehouse_id=w" in core and "--var=app_principal=" + AP in core
    assert not any("notify_email" in v for v in core)
    for m in MODULES:
        mod = bundle_vars(ROOT / f"platforms/databricks/{m}", vals)
        assert not any("warehouse_id" in v for v in mod) and f"--var=job_principal={SP}" in mod


# -- preflight -------------------------------------------------------------------------------------------


def test_preflight_pass_renders_table(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, out = run(env, fake, "--dry-run", ans=answers())
    assert rc == 0
    rows = [ln for ln in out.splitlines() if re.match(r"^(L|W)\d+b?\s", ln)]
    assert rows and all(re.search(r"\s(PASS|WARN)\s", r) for r in rows)
    for cid in [
        "L1",
        "L2",
        "L3",
        "L4",
        "W1",
        "W2",
        "W3",
        "W4",
        "W5",
        "W6",
        "W7",
        "W8",
        "W9",
        "W10",
        "W12",
        "W13",
        "W14",
    ]:
        assert re.search(rf"^{cid}\s", out, re.M), cid
    assert "fix: if gaia-core-setup fails" in out  # W4's fix
    assert env["cfg"].read_text() == TEMPLATE.read_text()  # dry run changed nothing
    assert fake.changes() == []
    assert (sdir(env) / "grants-1.preview.sql").exists() and "<< your Databricks admin" in out


@pytest.mark.parametrize(
    ("setup", "check", "fix"),
    [
        (lambda f: setattr(f, "wh_state", "DELETED"), "W5", "pick a warehouse"),
        (lambda f: f.ready.update({"chat-ep": "NOT_READY"}), "W6", "must be READY"),
        (lambda f: setattr(f, "host", "https://other.cloud.databricks.com"), "W1", "databricks auth login"),
        (lambda f: f.missing_catalogs.add("acme_gaia"), "W7", "GAIA never creates catalogs"),
        (lambda f: f.tables.update({"sales": []}), "W9", "no tables match sales.*"),
    ],
)
def test_preflight_fail_stops_before_change(env: dict[str, Any], setup: Any, check: str, fix: str) -> None:
    fake = Fake()
    setup(fake)
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 1
    assert re.search(rf"^{check}\s.*FAIL", out, re.M) and fix in out
    assert "Nothing was changed" in out
    assert env["cfg"].read_text() == TEMPLATE.read_text()
    assert fake.changes() == []


def test_skip_check_only_for_skippable(env: dict[str, Any]) -> None:
    fake = Fake()
    fake.tables["sales"] = []
    rc, out = run(env, fake, "--dry-run", "--skip-check", "W9", ans=answers())
    assert rc == 0 and "SKIP" in out
    fake.wh_state = "DELETED"
    rc, _ = run(env, fake, "--dry-run", "--skip-check", "W5", ans=answers())
    assert rc == 1


# -- the steps -------------------------------------------------------------------------------------------


def test_step_order_customer(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 3 and "ADMIN STEP" in out
    assert fake.changes() == [
        "stage",
        "databricks bundle deploy -t customer --var=catalog=acme_gaia --var=gaia_schema=gaia "
        "--var=warehouse_id=abc123 --var=chat_endpoint=chat-ep --var=embed_endpoint=embed-ep "
        "--var=secret_scope=gaia",
        "databricks secrets create-scope gaia",
        f"databricks secrets put-acl gaia {AP} WRITE",  # never MANAGE; no job READ with -t customer
    ]
    fake.grants_applied = True  # the admin ran grants-1.sql
    n = len(fake.log)
    rc, out = run(env, fake, "--resume", "--yes")
    assert rc == 0, out
    after = [" ".join(c[1:]) for c in fake.log[n:] if c[:2] == ["databricks", "bundle"]]
    ap = f"--var=app_principal={AP}"
    # every bundle is deployed before core setup; pre-enabled modules (all four here) are set up after it
    expected = [("deploy", "core")]
    expected += [("deploy", m) for m in MODULES]
    expected.append(("run gaia_core_setup", "core"))
    expected += [(f"run gaia_{m}_setup", m) for m in ["quality", "mapping", "semantics", "pipelines"]]
    expected.append(("run gaia_app", "core"))
    assert len(after) == len(expected)
    for cmd, (verb, _) in zip(after, expected, strict=True):
        assert cmd.startswith(f"bundle {verb} -t customer") and ap in cmd and "job_principal" not in cmd
    setups = [c for c in after if "_setup" in c]
    assert all(f"--params requested_by={ME},correlation_id=inst-" in c for c in setups)
    assert "warehouse_id" in after[0] and not any("warehouse_id" in c for c in after[1:-1] if "core" not in c)
    assert ["databricks", "apps", "get", "gaia-review", "-o", "json"] in fake.log[n:]  # smoke
    assert URL in out and "Test connection" in out


def test_step_order_customer_sp(env: dict[str, Any]) -> None:
    fake = Fake(sp=True)
    rc, out = run(
        env, fake, "--yes", ans=answers(jobs={"run_as": "service_principal", "service_principal": SP})
    )
    assert rc == 3 and re.search(r"^W11\s.*PASS", out, re.M)
    fake.grants_applied = True
    rc, out = run(env, fake, "--resume", "--yes")
    assert rc == 0, out
    cmds = fake.bundle_cmds()
    assert cmds and all("-t customer_sp" in c and f"--var=job_principal={SP}" in c for c in cmds)
    d = sdir(env)
    sql = (d / "grants-1.sql").read_text()
    assert f"GRANT ALL PRIVILEGES ON SCHEMA `acme_gaia`.`gaia` TO `{SP}`;" in sql
    assert " ON VOLUME " not in sql
    sh = (d / "grants-1-permissions.sh").read_text()
    assert "update-permissions" in sh and "set-permissions" not in sh
    assert f'"service_principal_name": "{SP}", "permission_level": "CAN_QUERY"' in sh
    assert f'"service_principal_name": "{AP}"' in sh and "id-chat-ep" in sh and "CAN_USE" in sh
    assert "databricks_pii_access" in out and "Service Principal User" in out


def test_customer_acl_uses_user_name(env: dict[str, Any]) -> None:
    fake = Fake()
    run(env, fake, "--yes", ans=answers())
    sh = (sdir(env) / "grants-1-permissions.sh").read_text()
    assert f'"user_name": "{ME}"' in sh


def test_grants_pause_and_resume(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 3 and "grants-1.sql" in out and "admin" in out.lower()
    s = state(env)
    assert [k for k, v in s["steps"].items() if v["status"] == "done"] == [
        "config.write",
        "app.stage",
        "core.deploy",
        "app.principal",
        "secrets.scope",
    ]
    assert s["steps"]["grants"]["status"] == "waiting_admin"
    assert not any("gaia_core_setup" in c for c in fake.bundle_cmds())
    rc, out = run(env, fake, "--resume", "--yes")  # the admin hasn't run it yet
    assert rc == 3 and "waiting for the admin" in out and "ADMIN STEP" in out
    assert not any("gaia_core_setup" in c for c in fake.bundle_cmds())
    fake.grants_applied = True
    rc, _ = run(env, fake, "--resume", "--yes")
    assert rc == 0
    assert state(env)["grant_files"][0]["ran_by"] == "admin"


def test_interactive_pause_waits_for_enter(env: dict[str, Any]) -> None:
    fake = Fake()
    answers_given: list[str] = []

    def ask(q: str, default: str) -> str:
        answers_given.append(q)
        if q.startswith("Press Enter"):
            fake.grants_applied = True
        return "y" if q.startswith("Proceed") else ""

    rc, _ = run(env, fake, ans=answers(), ask=ask)
    assert rc == 0 and any(q.startswith("Press Enter") for q in answers_given)


def test_declined_confirmation_exits_4(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, _ = run(env, fake, ans=answers(), ask=lambda q, d: "n")
    assert rc == 4 and fake.changes() == [] and env["cfg"].read_text() == TEMPLATE.read_text()


def test_run_grants_requires_admin_then_runs_statements(env: dict[str, Any]) -> None:
    fake = Fake(admin=False)
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 1 and re.search(r"^W10\s.*FAIL", out, re.M) and "drop --run-grants" in out
    fake = Fake(admin=True)
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 0, out
    assert "ADMIN STEP" not in out
    grants = [s for s in fake.sql if s.startswith(("GRANT", "CREATE", "ALTER", "REVOKE"))]
    assert grants and all(not s.endswith(";") for s in grants)
    seq = fake.changes()
    setup_at = next(i for i, c in enumerate(seq) if "gaia_core_setup" in c)
    first_sql = seq.index("sql")
    assert first_sql < setup_at  # grants-1 before setup
    vol_at = [i for i, s in enumerate(fake.sql) if " ON VOLUME " in s]
    assert vol_at  # after-setup lines ran too ...
    n_before_setup = sum(1 for c in seq[:setup_at] if c == "sql")
    assert min(vol_at) >= n_before_setup + sum(
        1 for s in fake.sql if "information_schema" in s
    )  # ... after setup
    files = {g["path"]: g["ran_by"] for g in state(env)["grant_files"]}
    assert files == {
        "grants-1.sql": "installer",
        "grants-1-permissions.sh": "installer",
        "grants-2-after-setup.sql": "installer",
    }


def test_resume_skips_finished_steps(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    fake.fail["bundle run gaia_app"] = "Error: app compute didn't start"
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 1 and "FAILED" in out and "make install-resume" in out
    assert state(env)["steps"]["app.start"]["status"] == "failed"
    fake.fail.clear()
    n = len(fake.log)
    rc, _ = run(env, fake, "--resume", "--yes", "--run-grants")
    assert rc == 0
    again = [" ".join(c[1:]) for c in fake.log[n:] if c[:2] == ["databricks", "bundle"]]
    assert again[0].startswith("bundle run gaia_app")
    assert not any("gaia_mapping_setup" in " ".join(c) for c in fake.log[n:])
    assert not any("gaia_core_setup" in " ".join(c) for c in fake.log[n:])
    assert sum(1 for c in fake.log[n:] if c[1:3] == ["bundle", "deploy"] and "core" in str(c)) == 0
    assert not any(c[-1].endswith("stage_app.py") for c in fake.log[n:])


def test_resume_refuses_changed_answers_without_restart(env: dict[str, Any]) -> None:
    fake = Fake()
    assert run(env, fake, "--yes", ans=answers())[0] == 3
    rc, out = run(env, fake, "--resume", "--yes", "--scope", "crm.core.*")
    assert rc == 2 and "--restart" in out
    rc, _ = run(env, fake, "--yes", "--restart", ans=answers(scope={"include": ["sales.*", "crm.core.*"]}))
    assert rc == 3


def test_existing_install_switches_to_upgrade(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    roles_before = load_config(env["cfg"]).roles
    n = len(fake.log)
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 0, out
    assert "UPGRADE" in out and "ADMIN STEP" not in out
    seq = _changes(fake, n)
    assert seq[0] == "stage"
    bundles = [s for s in seq if s.startswith("databricks bundle")]
    assert (
        bundles[0].startswith("databricks bundle deploy -t customer") and f"app_principal={AP}" in bundles[0]
    )
    n_mod = len(MODULES)
    assert all("bundle deploy" in b for b in bundles[1 : n_mod + 1])  # every module bundle is redeployed
    assert "gaia_core_setup" in bundles[n_mod + 1] and bundles[-1].startswith(
        "databricks bundle run gaia_app"
    )
    # the modules turned on in GAIA are set up again; Governance isn't one of them
    assert [b.split()[3] for b in bundles[n_mod + 2 : -1]] == [
        f"gaia_{m}_setup" for m in MODULES if m != "governance"
    ]
    assert "sql" not in seq  # no grants: the script is unchanged
    assert load_config(env["cfg"]).roles == roles_before
    assert list(sdir(env).glob("upgrade-report-*.md"))
    # a new scope line: pause with only that line in the upgrade grant file
    rc, out = run(env, fake, "--yes", ans=answers(scope={"include": ["sales.*", "crm.core.*"]}))
    assert rc == 3 and "grants-upgrade-" in out
    [up] = [p for p in sdir(env).glob("grants-upgrade-*.sql")]
    body = "\n".join(ln for ln in up.read_text().splitlines() if not ln.startswith("--"))
    assert "`crm`.`core`" in body and "`sales`" not in body and "acme_gaia" not in body
    rc, _ = run(env, fake, "--resume", "--yes", "--grants-done")
    assert rc == 0


def _changes(fake: Fake, n: int) -> list[str]:
    sub = Fake()
    sub.log = fake.log[n:]
    return sub.changes()


def test_upgrade_refuses_target_change(env: dict[str, Any]) -> None:
    fake = Fake(sp=True)
    fake.jobs = {"run_as": {"service_principal_name": SP}}  # an earlier customer_sp install
    rc, out = run(env, fake, "--yes", ans=answers())  # answers say the jobs run as the installer
    assert rc == 1 and re.search(r"^W12\s.*FAIL", out, re.M) and "Jobs as a service principal" in out


def test_upgrade_refuses_state_schema_change(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    rc, out = run(env, fake, "--upgrade", "--yes", "--schema", "gaia2")
    assert rc == 1 and "move, not an upgrade" in out


def test_make_upgrade_reuses_saved_answers(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers(modules=["quality"]))[0] == 0
    n = len(fake.log)
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants", "--add-module", "semantics")
    assert rc == 0, out
    cmds = [" ".join(c[1:]) for c in fake.log[n:] if c[:2] == ["databricks", "bundle"]]
    assert any("gaia_semantics_setup" in c for c in cmds) and any("gaia_quality_setup" in c for c in cmds)
    assert cmds[-1].startswith("bundle run gaia_app")


def test_dev_marked_schema_needs_allow_dev(env: dict[str, Any]) -> None:
    fake = Fake()
    fake.schema_exists = True
    fake.schema_props = {"gaia.env": "dev"}
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 1 and re.search(r"^W13\s.*FAIL", out, re.M) and "demo_reset" in out
    rc, out = run(env, fake, "--yes", "--allow-dev", ans=answers())
    assert rc == 3 and re.search(r"^W13\s.*WARN", out, re.M)


def test_never_destroys(env: dict[str, Any], tmp_path: Path) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    assert run(env, fake, "--upgrade", "--yes")[0] == 0
    joined = "\n".join(" ".join(c) for c in fake.log)
    for word in FORBIDDEN_WORDS:
        assert word not in joined
    r = SubprocessRunner(log_path=tmp_path / "log")
    for bad in (
        ["databricks", "bundle", "destroy", "-t", "customer"],
        ["databricks", "apps", "stop", "gaia-review"],
        ["databricks", "warehouses", "set-permissions", "x"],
        ["databricks", "bundle", "run", "gaia_quality_teardown"],
    ):
        with pytest.raises(ForbiddenCommand):
            r.run(bad)
    with pytest.raises(ForbiddenCommand):
        Databricks(fake, root=ROOT).sql("DROP SCHEMA acme_gaia.gaia CASCADE", "abc123")
    with pytest.raises(ForbiddenCommand):
        fake.run(["databricks", "bundle", "deploy", "-t", "dev"], cwd=ROOT / "platforms/databricks/demo")


@pytest.mark.parametrize("problem", ["setup_failed", "app_down"])
def test_smoke_fails_on_failed_setup_run_or_app_not_running(env: dict[str, Any], problem: str) -> None:
    fake = Fake(admin=True)
    if problem == "setup_failed":
        fake.run_results["101"] = "FAILED"  # gaia-core-setup's run
    else:
        orig = fake._bundle

        def bundle(a: list[str], cwd: Path | None) -> Result:
            r = orig(a, cwd)
            if a[1] == "run" and a[2] == "gaia_app":
                fake.app_state = "CRASHED"
            return r

        fake._bundle = bundle  # type: ignore[method-assign]
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 1 and "smoke check failed" in out
    assert ("run 101 is FAILED" if problem == "setup_failed" else "CRASHED") in out


def test_report_contents_and_no_secrets(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "dapi" + "ab12" * 8
    monkeypatch.setenv("DATABRICKS_TOKEN", token)
    fake = Fake(admin=True)
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 0
    report = (sdir(env) / "install-report.md").read_text()
    st = state(env)
    assert URL in report and AP in report and "run 101" in report
    for g in st["grant_files"]:
        assert g["path"] in report and g["sha256"] in report
    assert (
        f"gaia: {__version__}" in report and "databricks_cli: 1.32.0" in report and "git: abc1234" in report
    )
    assert "| scope.include | sales.* |" in report and "| admin_group | data-platform-admins |" in report
    assert "Test connection" in report and "make upgrade" in report
    assert token not in report and "dapi" not in report and token not in out
    log = tmp_path / "install.log"
    SubprocessRunner(log_path=log)._log(f"$ curl -H 'Authorization: Bearer {token}' token={token}")
    assert token not in log.read_text() and "dapi" not in log.read_text()
    assert scrub(f"x {token} y") == "x <redacted> y"


def test_example_answers_file_is_valid() -> None:
    raw = yaml.safe_load((ROOT / "platforms/databricks/config/install.example.yaml").read_text())
    with pytest.raises(AnswersError, match="still the example"):  # not a service principal anybody has
        validate(raw)
    raw["jobs"]["service_principal"] = SP
    a = validate(raw)
    assert a.target == "customer_sp" and a.modules == [] and a.secret_scope == "gaia"
    assert not a.models_approved  # an admin approves in the app (D-157)
    assert a.missing() == []  # the required and recommended lines are all an install needs


def test_minimal_answers_leave_the_rest_to_the_app(env: dict[str, Any]) -> None:
    """D-157: no scope, admin or approvals in the answers. The person installing becomes the first admin, and
    gaia.yaml says the models aren't approved and the sensitive copies aren't agreed, so the jobs wait."""
    minimal = {
        "workspace": {"host": answers()["workspace"]["host"]},
        "warehouse_id": answers()["warehouse_id"],
        "state": answers()["state"],
    }
    rc, out = run(env, Fake(), "--dry-run", "--yes", ans=minimal)
    assert rc == 0, out
    proposed = yaml.safe_load(next((env["tmp"] / "state").glob("*/gaia.yaml.proposed")).read_text())
    assert proposed["llm"]["models_approved"] is False
    assert proposed["privacy"]["phi_store_acknowledged"] is False
    assert proposed["scope"]["include"] == []
    assert [r["role"] for r in proposed["roles"]] == ["admin"] and proposed["roles"][0]["principal"]


# -- review fixes ---------------------------------------------------------------------------------------


def test_pipeline_dev_schema_is_apart_from_the_mapping_target_when_prod_is_set() -> None:
    from gaia.adapters.databricks.grants import grant_script

    cfg = load_config(TEMPLATE).model_copy(deep=True)
    cfg.mapping.target_schema = "cur.t"
    cfg.pipelines.dev_schema, cfg.pipelines.prod_schema = "", "prod.c"
    cfg.modules = ["quality", "mapping", "pipelines"]
    mv = [ln for ln in grant_script(cfg, SP).splitlines() if "CREATE MATERIALIZED VIEW" in ln]
    assert any("`cur`.`t_dev`" in ln for ln in mv) and any("`prod`.`c`" in ln for ln in mv)


def test_first_upgrade_after_admin_install_does_not_pause(env: dict[str, Any]) -> None:
    fake = Fake()
    assert run(env, fake, "--yes", ans=answers())[0] == 3
    fake.grants_applied = True
    assert run(env, fake, "--resume", "--yes")[0] == 0
    assert {g["path"]: g["ran_by"] for g in state(env)["grant_files"]}[
        "grants-2-after-setup.sql"
    ] == "admin (to do)"
    rc, out = run(env, fake, "--upgrade", "--yes")
    assert rc == 0, out
    assert "grant script unchanged" in out and "still an admin to-do" in out
    assert not list(sdir(env).glob("grants-upgrade-*.sql"))


def test_unrelated_app_without_jobs_fails_preflight(env: dict[str, Any]) -> None:
    fake = Fake()
    fake.app = True  # e.g. a dev trial's gaia-review; its jobs are named '[dev x] gaia-core-setup'
    rc, out = run(env, fake, "--yes", ans=answers())
    assert rc == 1 and re.search(r"^W12\s.*FAIL.*already exists", out, re.M)
    assert fake.changes() == []


def test_install_in_another_schema_than_the_existing_one_fails(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    n = len(fake.log)
    rc, out = run(env, fake, "--yes", ans=answers(state={"catalog": "acme_gaia", "schema": "gaia2"}))
    assert rc == 1 and re.search(r"^W12\s.*FAIL.*already installed in acme_gaia\.gaia", out, re.M)
    assert _changes(fake, n) == []


def test_resume_keeps_flags_given_on_the_first_run(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, _ = run(env, fake, "--yes", "--warehouse-id", "abc999", ans=answers())
    assert rc == 3
    rc, out = run(env, fake, "--resume", "--yes", ans=answers())  # make install-resume ANSWERS=...
    assert rc == 3 and "answers changed" not in out and "uses the saved ones" in out
    fake.grants_applied = True
    assert run(env, fake, "--resume", "--yes", ans=answers())[0] == 0
    assert "--var=warehouse_id=abc999" in " ".join(fake.bundle_cmds())


def test_upgrade_refused_while_an_install_is_unfinished(env: dict[str, Any]) -> None:
    fake = Fake()
    assert run(env, fake, "--yes", ans=answers())[0] == 3
    n = len(fake.log)
    rc, out = run(env, fake, "--upgrade", "--yes")
    assert rc == 2 and "make install-resume" in out and _changes(fake, n) == []


def test_upgrade_keeps_a_legal_hold_set_in_gaia_yaml(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    raw = yaml.safe_load(env["cfg"].read_text())
    raw["audit"]["legal_hold"] = True
    raw["privacy"]["allow_masking_off"] = False
    raw["roles"].append({"principal": "stewards", "role": "engineer", "scope": "*"})
    from gaia.install.answers import HEADER

    env["cfg"].write_text(HEADER + yaml.safe_dump(raw, sort_keys=False))
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants")
    assert rc == 0, out
    cfg = load_config(env["cfg"])
    assert cfg.audit.legal_hold is True and cfg.privacy.allow_masking_off is False
    assert ("stewards", "engineer") in [(r.principal, r.role) for r in cfg.roles]
    assert "kept audit.legal_hold: true" in out


def test_grants_done_only_continues_a_paused_install(env: dict[str, Any]) -> None:
    fake = Fake()
    rc, out = run(env, fake, "--yes", "--grants-done", ans=answers())
    assert rc == 2 and "make install-resume" in out and fake.changes() == []
    assert run(env, fake, "--yes", ans=answers())[0] == 3
    rc, out = run(env, fake, "--resume", "--yes", "--grants-done")
    assert rc == 0, out  # the fake has no grants: core.setup would fail on a real workspace
    files = {g["path"]: g["ran_by"] for g in state(env)["grant_files"]}
    assert files["grants-1.sql"] == "admin (confirmed by the operator, not verified)"


def test_missing_answers_file_is_a_clear_error(env: dict[str, Any]) -> None:
    out: list[str] = []
    rc = main(
        ["--answers", "~/no-such-gaia-answers.yaml", "--dry-run"],
        runner=Fake(),
        paths=env["paths"],
        out=out.append,
    )
    assert rc == 2 and "can't read" in "\n".join(out) and "no-such-gaia-answers.yaml" in "\n".join(out)


def test_config_renders_from_the_committed_template(env: dict[str, Any]) -> None:
    from gaia.install.main import committed_template

    tracked = committed_template(ROOT, TEMPLATE)
    if tracked is None:
        pytest.skip("not a git checkout")
    assert "response_format" in tracked
    assert committed_template(ROOT, env["cfg"]) is None  # outside the checkout: the working file is used
    a = validate(answers())
    env["cfg"].write_text("# Written by tools/install.py from an older release\nstate: {catalog: x}\n")
    cfg, _, diff = render_config(env["cfg"], a, base_text=tracked)
    assert cfg.llm.response_format == load_config(TEMPLATE).llm.response_format
    assert "-state: {catalog: x}" in diff


def test_legal_hold_kept_even_without_the_installer_header(env: dict[str, Any]) -> None:
    raw = yaml.safe_load(TEMPLATE.read_text())
    raw.setdefault("audit", {})["legal_hold"] = True
    env["cfg"].write_text(yaml.safe_dump(raw))  # re-saved by a YAML tool: no header comment
    notes: list[str] = []
    cfg, _, _ = render_config(env["cfg"], validate(answers()), notes=notes)
    assert cfg.audit.legal_hold is True and any("legal_hold" in n for n in notes)
    assert [r.principal for r in cfg.roles] == ["data-platform-admins", "internal-audit"]  # no template roles


def test_functions_allowed_by_hand_are_kept_on_upgrade(env: dict[str, Any]) -> None:
    raw = yaml.safe_load(TEMPLATE.read_text())
    assert raw["sql"]["extra_functions"] == []  # the template allows none
    raw["sql"]["extra_functions"] = ["main.fn.clean_name"]
    env["cfg"].write_text(yaml.safe_dump(raw))
    notes: list[str] = []
    cfg, text, _ = render_config(env["cfg"], validate(answers()), base_text=TEMPLATE.read_text(), notes=notes)
    assert cfg.sql.extra_functions == [
        "main.fn.clean_name"
    ]  # the answers file has no question for it (D-194)
    assert "main.fn.clean_name" in text and any("sql.extra_functions" in n for n in notes)
    fresh, _, _ = render_config(TEMPLATE, validate(answers()))
    assert fresh.sql.extra_functions == []


# -- GUI after install (D-155) ---------------------------------------------------------------------------


def test_plan_deploys_every_module_and_sets_up_only_pre_enabled() -> None:
    from gaia.install.steps import plan

    a = validate(answers(modules=[]))
    names = [s.name for s in plan(a, "install")]
    assert [n for n in names if n.endswith(".deploy") and n != "core.deploy"] == [
        f"{m}.deploy" for m in MODULES
    ]
    assert not [n for n in names if n.endswith(".setup") and n != "core.setup"]
    # modules are deployed before core setup, so it can pause the jobs of modules that are off
    assert names.index("pipelines.deploy") < names.index("core.setup")
    assert names.index("secrets.scope") == names.index("app.principal") + 1
    pre = [s.name for s in plan(validate(answers(modules=["quality"])), "install")]
    assert "quality.setup" in pre and "mapping.setup" not in pre
    assert pre.index("quality.setup") > pre.index("core.setup")


def test_default_answers_pre_enable_nothing_and_keep_target_schemas() -> None:
    raw = answers()
    del raw["modules"]
    a = validate(raw)
    assert a.modules == []
    cfg, _, _ = render_config(TEMPLATE, a)
    assert cfg.mapping.target_schema == "acme_curated.targets"  # set now, used when Mapping is turned on
    assert cfg.pipelines.prod_schema == "acme_prod.curated"


def test_upgrade_sets_up_only_modules_turned_on_in_the_app(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers(modules=[]))[0] == 0
    assert not any("gaia_quality_setup" in c for c in fake.bundle_cmds())
    fake.installed.add("semantics")  # an admin turned KPIs on in the app
    n = len(fake.log)
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants")
    assert rc == 0, out
    cmds = [" ".join(c[1:]) for c in fake.log[n:] if c[:2] == ["databricks", "bundle"]]
    runs = [c.split()[2] for c in cmds if c.startswith("bundle run")]
    assert runs == ["gaia_core_setup", "gaia_semantics_setup", "gaia_app"]
    assert sum(c.startswith("bundle deploy") for c in cmds) == 1 + len(MODULES)
    assert state(env)["steps"]["quality.setup"]["detail"].startswith("not turned on")


def test_upgrade_skips_module_setups_when_gaia_install_is_unreadable(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers(modules=["quality"]))[0] == 0
    fake.fail[r"gaia_install WHERE"] = "PERMISSION_DENIED"
    n = len(fake.log)
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants")
    assert rc == 0, out
    runs = [" ".join(c[1:]) for c in fake.log[n:] if c[:3] == ["databricks", "bundle", "run"]]
    assert not any("gaia_quality_setup" in c for c in runs)
    assert "Settings → Updates" in state(env)["steps"]["quality.setup"]["detail"]


def test_secret_scope_step_customer_sp_and_idempotent(env: dict[str, Any]) -> None:
    fake = Fake(sp=True, admin=True)
    sp_answers = answers(jobs={"run_as": "service_principal", "service_principal": SP})
    assert run(env, fake, "--yes", "--run-grants", ans=sp_answers)[0] == 0
    assert fake.scopes == {"gaia"}
    assert ("gaia", AP, "WRITE") in fake.acls and ("gaia", SP, "READ") in fake.acls
    assert not any(p == "MANAGE" for _, _, p in fake.acls)
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants")  # the scope exists: still fine
    assert rc == 0, out
    assert "admin to-do" not in state(env)["steps"]["secrets.scope"]["detail"]
    assert not any("put-secret" in " ".join(c) for c in fake.log)


def test_secret_scope_failure_is_an_admin_todo_not_a_stop(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    fake.fail[r"secrets create-scope"] = "PERMISSION_DENIED: only admins may create scopes"
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers())
    assert rc == 0, out
    sh = (sdir(env) / "secrets-scope.sh").read_text()
    assert "databricks secrets create-scope gaia" in sh and f"put-acl gaia {AP} WRITE" in sh
    assert "put-secret" not in sh
    report = (sdir(env) / "install-report.md").read_text()
    assert "secrets-scope.sh" in report


def test_guard_refuses_secret_writes_and_scope_deletes(tmp_path: Path) -> None:
    r = SubprocessRunner(log_path=tmp_path / "log")
    for bad in (
        ["databricks", "secrets", "put-secret", "gaia", "teams_webhook", "--string-value", "x"],
        ["databricks", "secrets", "delete-scope", "gaia"],
        ["databricks", "secrets", "delete-secret", "gaia", "k"],
    ):
        with pytest.raises(ForbiddenCommand):
            r.run(bad)


def test_failed_core_setup_on_install_starts_the_app_and_points_to_finish_setup(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    fake.fail[r"bundle run gaia_core_setup"] = "Error: migration 0009 failed"
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers(modules=["quality"]))
    assert rc == 0, out
    runs = [c.split()[2] for c in fake.bundle_cmds() if c.startswith("bundle run")]
    assert runs == ["gaia_core_setup", "gaia_app"]  # the module waits for Finish setup
    steps = state(env)["steps"]
    assert steps["core.setup"]["status"] == "to do in the app"
    assert steps["quality.setup"]["status"] == "to do in the app"
    assert steps["smoke"]["status"] == "done" and steps["report"]["status"] == "done"
    assert all(
        g["ran_by"] == "admin (to do)" for g in state(env)["grant_files"] if "after-setup" in g["path"]
    )
    report = (sdir(env) / "install-report.md").read_text()
    assert "## First, in the app" in report and "press Finish setup" in report
    assert "First, in the app:" in out and "press Finish setup" in out


def test_failed_module_setup_on_install_is_finished_in_the_app(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    fake.fail[r"bundle run gaia_mapping_setup"] = "Error: run failed: table exists"
    rc, out = run(env, fake, "--yes", "--run-grants", ans=answers(modules=["mapping"]))
    assert rc == 0, out
    assert state(env)["steps"]["mapping.setup"]["status"] == "to do in the app"
    assert "Settings → Modules" in (sdir(env) / "install-report.md").read_text()


def test_failed_core_setup_still_stops_an_upgrade(env: dict[str, Any]) -> None:
    fake = Fake(admin=True)
    assert run(env, fake, "--yes", "--run-grants", ans=answers())[0] == 0
    fake.fail[r"bundle run gaia_core_setup"] = "Error: migration failed"
    rc, out = run(env, fake, "--upgrade", "--yes", "--run-grants")
    assert rc == 1 and "gaia_core_setup failed" in out
