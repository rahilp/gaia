"""Dev only (D-066): reset a demo workspace to a fresh install.

Teardown: destroy the five bundles, drop GAIA's schema (only gaia_* tables) and the demo catalog (only
with its marker). Refuses before anything is destroyed unless GAIA's schema is marked dev (gaia.env=dev,
set by the demo loader) and no legal hold is on (D-108). Install: load the demo, deploy Core and its setup, run the grants for the new app
principal, deploy the modules, start the app. Requires --confirm reset-demo. With --prep, then runs the scripted
day-before prep (gaia-demo-prep, D-153) in the demo bundle.

  .venv/bin/python tools/demo_reset.py --warehouse-id <id> --chat-endpoint <endpoint> --confirm reset-demo [--prep]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BUNDLES = ROOT / "platforms" / "databricks"
# Install order; Pipelines needs Mapping. Governance isn't part of the demo.
MODULES = ["quality", "mapping", "semantics", "pipelines"]
CONFIRM = "reset-demo"
PREP_CONFIRM = "prep-demo"
APP = "gaia-review"


def step(msg: str) -> None:
    print(f"\n== {msg}", flush=True)


def cli(bundle: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["databricks", "bundle", *args]
    print("  $", " ".join(cmd), f"(in {bundle})", flush=True)
    r = subprocess.run(cmd, cwd=BUNDLES / bundle, text=True, capture_output=True)
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    for ln in tail:
        print("   ", ln)
    if check and r.returncode:
        raise SystemExit(f"failed: {' '.join(cmd)}")
    return r


def app_principal() -> str:
    r = subprocess.run(["databricks", "apps", "get", APP, "-o", "json"], text=True, capture_output=True)
    return json.loads(r.stdout).get("service_principal_client_id", "") if r.returncode == 0 else ""


def set_thumbnail(app_name: str) -> None:
    """Listing image shown on the app's overview page."""
    image = base64.b64encode((BUNDLES / "core" / "app-thumbnail.png").read_bytes()).decode()
    body = ROOT / ".thumbnail.json"
    body.write_text(json.dumps({"app_thumbnail": {"thumbnail": image}}))
    try:
        subprocess.run(
            ["databricks", "apps", "update-app-thumbnail", app_name, "--json", f"@{body}"], check=False
        )
    finally:
        body.unlink(missing_ok=True)


class Sql:
    def __init__(self, warehouse_id: str) -> None:
        from databricks.sdk import WorkspaceClient

        self.w = WorkspaceClient()
        self.wh = warehouse_id

    def run(self, stmt: str) -> list[list[str]]:
        from databricks.sdk.service.sql import StatementState

        r = self.w.statement_execution.execute_statement(
            statement=stmt, warehouse_id=self.wh, wait_timeout="50s"
        )
        while r.status and r.status.state in (StatementState.PENDING, StatementState.RUNNING):
            time.sleep(3)
            r = self.w.statement_execution.get_statement(r.statement_id or "")
        if not r.status or r.status.state != StatementState.SUCCEEDED:
            err = r.status.error.message if r.status and r.status.error else r.status
            raise RuntimeError(f"{stmt[:80]}: {err}")
        return [list(x) for x in (r.result.data_array or [])] if r.result else []


def reset_guard(sql: Any, state: str, cfg: Any) -> None:
    """Refuse unless ``state`` is marked as a dev schema and no legal hold is on. Runs before any teardown."""
    from gaia.demo.load import dev_marked

    if cfg.audit.audit_schema and cfg.audit.audit_schema != state:
        raise SystemExit(
            f"Audit evidence for this install is kept in {cfg.audit.audit_schema}. The demo reset never deletes "
            "an audit schema; reset by hand."
        )
    cat, sch = state.split(".")
    if not sql.run(f"SHOW SCHEMAS IN `{cat}` LIKE '{sch}'"):
        return  # nothing to delete
    if not dev_marked(v for r in sql.run(f"DESCRIBE SCHEMA EXTENDED `{cat}`.`{sch}`") for v in r):
        raise SystemExit(
            f"{state} isn't marked as a dev schema, so the reset won't delete it. If this really is a dev "
            f"workspace, an admin can mark it once with: ALTER SCHEMA `{cat}`.`{sch}` SET DBPROPERTIES "
            "('gaia.env' = 'dev')"
        )
    hold = bool(cfg.audit.legal_hold)
    tables = {str(r[1]) for r in sql.run(f"SHOW TABLES IN `{cat}`.`{sch}`") if len(r) > 1}
    if "gaia_settings" in tables:
        rows = sql.run(
            f"SELECT value_json FROM `{cat}`.`{sch}`.gaia_settings WHERE section = 'audit' "
            "ORDER BY version DESC LIMIT 1"
        )
        if rows and rows[0] and rows[0][0]:
            hold = hold or bool(json.loads(rows[0][0]).get("legal_hold", False))
    if hold:
        raise SystemExit(
            f"A legal hold is on for {state}, so the reset won't delete its history. An admin must turn the "
            "legal hold off in Settings → Advanced → Audit & logs (with a reason) first."
        )


def teardown(sql: Sql, state: str, demo_catalog: str, marker: str) -> None:
    step("Remove the review app and every GAIA job")
    for b in [*reversed(MODULES), "core"]:
        cli(b, "destroy", "-t", "customer", "--auto-approve", check=False)

    cli("demo_reset", "destroy", "-t", "dev", "--auto-approve", check=False)

    step(f"Drop GAIA's schema {state}")
    cat, schema = state.split(".")
    if [r for r in sql.run(f"SHOW SCHEMAS IN `{cat}` LIKE '{schema}'")]:
        tables = [r[1] for r in sql.run(f"SHOW TABLES IN `{cat}`.`{schema}`")]
        if tables and "gaia_install" not in tables:
            raise SystemExit(f"{state} has no gaia_install table; not dropping it")
        others = [t for t in tables if not t.startswith("gaia_")]
        if others:
            raise SystemExit(
                f"{state} holds tables that aren't GAIA's ({', '.join(others[:5])}); not dropping it"
            )
        sql.run(f"DROP SCHEMA `{cat}`.`{schema}` CASCADE")
        print(f"  dropped {state} ({len(tables)} tables)")
    else:
        print("  not there")

    step(f"Drop the demo catalog {demo_catalog}")
    found = [r for r in sql.run("SHOW CATALOGS") if r and r[0] == demo_catalog]
    if not found:
        print("  not there")
        return
    rows = sql.run(f"DESCRIBE CATALOG EXTENDED `{demo_catalog}`")
    if not any(marker in str(v) for r in rows for v in r):
        raise SystemExit(f"{demo_catalog} isn't a GAIA demo catalog (no marker); not dropping it")
    sql.run(f"DROP CATALOG `{demo_catalog}` CASCADE")
    print(f"  dropped {demo_catalog}")


def install(sql: Sql, a: argparse.Namespace, cat: str, schema: str) -> None:
    core_vars = [
        f"--var=catalog={cat}",
        f"--var=gaia_schema={schema}",
        f"--var=warehouse_id={a.warehouse_id}",
        f"--var=chat_endpoint={a.chat_endpoint}",
    ]
    step("Load the demo data")
    demo_vars = [f"--var=warehouse_id={a.warehouse_id}", f"--var=gaia_state={cat}.{schema}"]
    cli("demo", "deploy", "-t", "dev", *demo_vars)  # the loader marks GAIA's schema dev again (D-108)
    cli("demo", "run", "gaia_demo_load", "-t", "dev", *demo_vars, "--params", "confirm=load-demo-data")

    step("Install Core and its setup")
    subprocess.run([sys.executable, str(ROOT / "tools" / "stage_app.py")], check=True, cwd=ROOT)
    cli("core", "deploy", "-t", "customer", *core_vars)
    cli("core", "run", "gaia_core_setup", "-t", "customer", *core_vars)

    app = json.loads(
        subprocess.run(
            ["databricks", "apps", "get", APP, "-o", "json"], text=True, capture_output=True, check=True
        ).stdout
    )
    sp = app.get("service_principal_client_id") or ""
    os.environ["BUNDLE_VAR_app_principal"] = sp  # noqa: SIM112 (bundle variable names are case-sensitive)
    if not sp:
        raise SystemExit("the app has no service principal yet; rerun with --skip-teardown")
    print(f"  app service principal: {sp}")

    step("Grants for the jobs and the new app (the grant script, run as you)")
    from gaia.adapters.databricks.grants import grant_script
    from gaia.domain import load_config

    cfg = load_config(ROOT / "platforms" / "databricks" / "config" / "gaia.yaml")
    me = sql.w.current_user.me().user_name or ""
    # Mapping and KPI output schemas in the demo catalog must exist before their grants.
    for target in (cfg.mapping.target_schema, cfg.semantics.metric_view_schema):
        if target and target.split(".")[0] == a.demo_catalog:
            sql.run(f"CREATE SCHEMA IF NOT EXISTS {target}")
    script = grant_script(cfg, me, app_principal=sp)
    code = "\n".join(ln for ln in script.splitlines() if not ln.strip().startswith("--"))
    stmts = [x.strip() for x in code.split(";") if x.strip().upper().startswith("GRANT")]
    for s in stmts:
        try:
            sql.run(s)
        except RuntimeError as e:  # e.g. a grant on an object a later step creates
            print(f"  skipped: {e}")
    print(f"  ran {len(stmts)} grants")

    mod_vars = [
        f"--var=catalog={cat}",
        f"--var=gaia_schema={schema}",
        f"--var=chat_endpoint={a.chat_endpoint}",
        f"--var=app_principal={sp}",
    ]
    for m in MODULES:
        step(f"Install {m}")
        cli(m, "deploy", "-t", "customer", *mod_vars)
        cli(m, "run", f"gaia_{m}_setup", "-t", "customer", *mod_vars)

    step("Deploy the job behind Settings, Demo (D-195)")
    cli("demo_reset", "deploy", "-t", "dev", *mod_vars, f"--var=warehouse_id={a.warehouse_id}")

    step("Start the review app")
    cli("core", "run", "gaia_app", "-t", "customer", *core_vars)
    set_thumbnail(APP)
    if a.prep:
        prep(a, demo_vars)
    print(f"\nDone. Open {app.get('url')}")


def prep_params(a: argparse.Namespace) -> str:
    """gaia_demo_prep's --params: comma-separated, so values never carry a comma."""
    out = [f"confirm={PREP_CONFIRM}"]
    for k in ("engineer", "auditor"):
        v = str(getattr(a, k, "") or "").strip()
        if "," in v or "=" in v:
            raise SystemExit(f"--{k} must be one user name")
        if v:
            out.append(f"{k}={v}")
    return ",".join(out)


def prep(a: argparse.Namespace, demo_vars: list[str]) -> None:
    """The scripted day-before prep (DEMO_SCRIPT 2.3/2.4), as a job in the dev-only demo bundle (D-153)."""
    step("Day-before prep (gaia-demo-prep, about two hours)")
    cli("demo", "deploy", "-t", "dev", *demo_vars)  # the prep job reads the new gaia.yaml
    cli("demo", "run", "gaia_demo_prep", "-t", "dev", *demo_vars, "--params", prep_params(a))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--warehouse-id", required=True)
    ap.add_argument("--chat-endpoint", default="databricks-gpt-oss-120b")
    ap.add_argument("--state", default="workspace.gaia", help="GAIA's catalog.schema")
    ap.add_argument("--demo-catalog", default="gaia_demo")
    ap.add_argument("--teardown-only", action="store_true")
    ap.add_argument("--skip-teardown", action="store_true", help="only install (after a teardown)")
    ap.add_argument("--confirm", default="")
    ap.add_argument("--prep", action="store_true", help="then run the scripted day-before prep (D-153)")
    ap.add_argument("--engineer", default="", help="with --prep: grant engineer to this helper login")
    ap.add_argument("--auditor", default="", help="with --prep: grant auditor to this helper login")
    a = ap.parse_args(argv)
    if a.confirm != CONFIRM:
        print(f"This deletes GAIA's app, jobs and schema {a.state} and the demo catalog {a.demo_catalog}.")
        print(f"Run again with --confirm {CONFIRM} to go ahead.")
        return 2
    from gaia.demo.load import MARKER

    cat, schema = a.state.split(".")
    sql = Sql(a.warehouse_id)
    if not a.skip_teardown:  # refuse before any bundle or table is touched (D-108)
        from gaia.domain import load_config

        reset_guard(sql, a.state, load_config(ROOT / "platforms" / "databricks" / "config" / "gaia.yaml"))
    # Every bundle command (destroy included) needs its required variables.
    os.environ.update(
        BUNDLE_VAR_catalog=cat,
        BUNDLE_VAR_gaia_schema=schema,
        BUNDLE_VAR_warehouse_id=a.warehouse_id,
        BUNDLE_VAR_chat_endpoint=a.chat_endpoint,
        BUNDLE_VAR_app_principal=app_principal() or "none",
    )
    if not a.skip_teardown:
        teardown(sql, a.state, a.demo_catalog, MARKER)
    if not a.teardown_only:
        install(sql, a, cat, schema)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
