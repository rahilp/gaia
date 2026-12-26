"""Read-only checks before the installer changes anything. Any FAIL stops the install."""

from __future__ import annotations

import contextlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from gaia.domain.assets import Scope
from gaia.install import APP_NAME, MODULES
from gaia.install.context import Ctx
from gaia.install.runner import SqlFailed

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"
# The CLI version the dev-workspace installs ran with; older ones may work but are untested.
TESTED_CLI = (1, 32, 0)


@dataclass
class Check:
    id: str
    title: str
    status: str
    detail: str = ""
    fix: str = ""
    skippable: bool = False


def norm_host(h: str) -> str:
    h = (h or "").strip().lower().rstrip("/")
    return h if h.startswith("http") else f"https://{h}" if h else ""


def _ver(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.split(".")) if s else ()


def _admin_group_names(groups: set[str]) -> bool:
    return "admins" in groups


def run_preflight(ctx: Ctx, *, skip: set[str] | None = None) -> list[Check]:
    skip = skip or set()
    checks: list[Check] = []
    a, db = ctx.a, ctx.db
    upgrade = ctx.mode == "upgrade"

    def add(c: Check) -> Check:
        if c.status == FAIL and c.id in skip and c.skippable:
            c.status, c.detail = SKIP, f"skipped (--skip-check {c.id}): {c.detail}"
        checks.append(c)
        return c

    # -- local ------------------------------------------------------------------------------------------
    py = sys.version_info
    add(
        Check(
            "L1",
            "Python 3.11+",
            PASS if py >= (3, 11) else FAIL,
            f"{py.major}.{py.minor}.{py.micro}",
            "install Python 3.11 or newer",
        )
    )
    uv = ctx.db.r.run(["uv", "--version"])
    ctx.facts["uv"] = uv.out.strip()
    add(
        Check(
            "L2",
            "uv (builds the GAIA wheel)",
            PASS if uv.ok else FAIL,
            uv.out.strip() or "not found",
            "install uv: https://docs.astral.sh/uv/",
        )
    )
    cli = db.version()
    ctx.facts["cli"] = cli
    if not cli:
        add(
            Check(
                "L3",
                "Databricks CLI",
                FAIL,
                "not found",
                "install the Databricks CLI: https://docs.databricks.com/dev-tools/cli/install.html",
            )
        )
    else:
        old = _ver(cli) < TESTED_CLI
        add(
            Check(
                "L3",
                "Databricks CLI",
                WARN if old else PASS,
                f"v{cli}" + (" (older than the tested v1.32.0)" if old else ""),
                "upgrade the Databricks CLI" if old else "",
            )
        )
    missing = [
        str(p.relative_to(ctx.root))
        for p in [
            *(ctx.root / "platforms" / "databricks" / b / "databricks.yml" for b in ["core", *MODULES]),
            ctx.root / "tools" / "stage_app.py",
        ]
        if not p.exists()
    ]
    add(
        Check(
            "L4",
            "Repository layout",
            FAIL if missing else PASS,
            ", ".join(missing) or "five bundles found",
            "run the installer from a full clone of the GAIA repository",
        )
    )

    # -- signed in to the right workspace ----------------------------------------------------------------
    ar, auth = db.auth()
    mr, me = db.me()
    host = norm_host(str(((auth or {}).get("details") or {}).get("host") or (auth or {}).get("host") or ""))
    want = norm_host(a.workspace.host)
    if not (ar.ok and mr.ok and isinstance(me, dict)):
        add(
            Check(
                "W1",
                "Signed in to the workspace",
                FAIL,
                (ar.text() or mr.text())[-160:] or "not signed in",
                f"databricks auth login --host {a.workspace.host}"
                + (f" --profile {a.workspace.profile}" if a.workspace.profile else ""),
            )
        )
        return checks
    if host and host != want:
        add(
            Check(
                "W1",
                "Signed in to the workspace",
                FAIL,
                f"the CLI points at {host}, the answers say {want}",
                f"pass --profile for {want}, or: databricks auth login --host {want}",
            )
        )
        return checks
    ctx.me.user = str(me.get("userName") or "")
    ctx.me.groups = {str(g.get("display", "")) for g in me.get("groups") or [] if isinstance(g, dict)}
    ctx.me.workspace_admin = _admin_group_names(ctx.me.groups)
    add(Check("W1", "Signed in to the workspace", PASS, f"{ctx.me.user} on {want}"))

    # -- workspace features --------------------------------------------------------------------------------
    metastore_id = ""
    if not upgrade:
        msr, ms = db.metastore()
        metastore_id = str((ms or {}).get("metastore_id") or "")
        add(
            Check(
                "W2",
                "Unity Catalog",
                PASS if metastore_id else FAIL,
                metastore_id or msr.text()[-160:],
                "attach a Unity Catalog metastore to this workspace (account admin)",
            )
        )
        apps = db.apps_available()
        add(
            Check(
                "W3",
                "Databricks Apps",
                PASS if apps.ok else FAIL,
                "available" if apps.ok else apps.text()[-160:],
                "Databricks Apps not enabled: ask your account admin to enable Apps for this workspace",
            )
        )
        add(
            Check(
                "W4",
                "Serverless jobs",
                WARN,
                "can't be checked read-only; confirmed when gaia-core-setup runs",
                "if gaia-core-setup fails with a compute error, enable serverless compute for jobs",
            )
        )

    wr, wh = db.warehouse(a.warehouse_id)
    state = str((wh or {}).get("state") or "")
    if not wr.ok or state in ("DELETED", "DELETING"):
        add(
            Check(
                "W5",
                "SQL warehouse",
                FAIL,
                f"{a.warehouse_id}: {state or 'not found'}",
                "pick a warehouse from SQL Warehouses → Overview (its id) that isn't deleted",
            )
        )
    else:
        _, perms = db.warehouse_permissions(a.warehouse_id)
        manage = ctx.me.workspace_admin or _has_level(perms, ctx.me.user, ctx.me.groups, "CAN_MANAGE")
        add(
            Check(
                "W5",
                "SQL warehouse",
                PASS if manage else WARN,
                f"{wh.get('name', a.warehouse_id)} is {state}"
                + ("" if manage else "; you lack CAN MANAGE on it"),
                ""
                if manage
                else "the app resource gives the app CAN USE on the warehouse, which needs CAN MANAGE: "
                "ask an admin for it before deploying",
            )
        )

    ctx.facts["endpoint_ids"] = {}
    for name in dict.fromkeys([a.models.chat_endpoint, a.models.embed_endpoint]):
        er, ep = db.endpoint(name)
        ready = str(((ep or {}).get("state") or {}).get("ready") or "")
        if er.ok and ready == "READY":
            ctx.facts["endpoint_ids"][name] = str(ep.get("id") or name)
            add(Check("W6", f"Model endpoint {name}", PASS, "READY"))
        else:
            add(
                Check(
                    "W6",
                    f"Model endpoint {name}",
                    FAIL,
                    ready or "not found",
                    "check the name under Serving; it must be READY and approved by the customer",
                )
            )

    if not upgrade:
        cats = dict.fromkeys(
            s.split(".")[0]
            for s in [
                a.state_fq,
                a.audit.schema_,
                a.mapping.target_schema,
                a.semantics.metric_view_schema,
                a.pipelines.dev_schema,
                a.pipelines.prod_schema,
                a.governance.policy_schema,
            ]
            if s
        )
        for c in cats:
            cr, _ = db.catalog(c)
            add(
                Check(
                    "W7",
                    f"Catalog {c}",
                    PASS if cr.ok else FAIL,
                    "exists" if cr.ok else "not found or not visible",
                    f"create the catalog {c} (or grant yourself BROWSE on it); GAIA never creates catalogs",
                )
            )
        if metastore_id:
            sr, rows = db.system_schemas(metastore_id)
            if not sr.ok:
                add(
                    Check(
                        "W8",
                        "System schemas access, query",
                        WARN,
                        "can't list them (needs a metastore admin)",
                        "ask the metastore admin to confirm system.access and system.query are enabled",
                    )
                )
            else:
                states = {str(r.get("schema")): str(r.get("state", "")).upper() for r in rows}
                off = [s for s in ("access", "query") if not states.get(s, "").startswith("ENABLE")]
                add(
                    Check(
                        "W8",
                        "System schemas access, query",
                        WARN if off else PASS,
                        f"not enabled: {', '.join(off)}" if off else "enabled",
                        "a metastore admin enables them: databricks system-schemas enable <metastore id> <schema>"
                        if off
                        else "",
                    )
                )
        _scope_check(ctx, add)

    _privileges(ctx, add, metastore_id_known=bool(metastore_id) or upgrade)

    if a.target != "customer_sp":
        add(
            Check(
                "W11",
                "Who runs the jobs",
                WARN,
                f"{ctx.me.user or 'you'}, a person: Gaia's grants then go to that person's own account",
                "recommended: a service principal of Gaia's own (jobs.run_as: service_principal in the answers). For an "
                "install that is already there, see RUNBOOK 'Jobs as a service principal'",
            )
        )
    else:
        sps = db.service_principal(a.jobs.service_principal)
        ok = len(sps) == 1 and sps[0].get("active", True) is not False
        add(
            Check(
                "W11",
                "Job service principal",
                PASS if ok else FAIL,
                f"{a.jobs.service_principal}: "
                + ("found, active" if ok else f"{len(sps)} found or inactive"),
                "add the service principal to this workspace (Settings → Identity and access) and check its application id",
            )
        )
        add(
            Check(
                "W11b",
                "Service Principal User role",
                WARN,
                "can't be checked read-only",
                f"a workspace admin gives {ctx.me.user} the Service Principal User role on {a.jobs.service_principal} "
                "(deploying with -t customer_sp fails without it)",
            )
        )

    _existing(ctx, add)
    _config_check(ctx, add)
    return checks


def _has_level(perms: Any, user: str, groups: set[str], level: str) -> bool:
    for e in (perms or {}).get("access_control_list") or []:
        who = e.get("user_name") or e.get("group_name") or e.get("service_principal_name")
        if (who == user or (e.get("group_name") and e["group_name"] in groups)) and any(
            p.get("permission_level") == level for p in e.get("all_permissions") or []
        ):
            return True
    return False


def _scope_check(ctx: Ctx, add: Any) -> None:
    rows_by_cat: dict[str, list[str]] = {}
    for pattern in ctx.a.scope.include:
        cat = pattern.split(".")[0]
        if cat not in rows_by_cat:
            try:
                rows = ctx.db.sql(
                    "SELECT table_catalog, table_schema, table_name FROM system.information_schema.tables "
                    f"WHERE table_catalog = '{cat}' AND table_schema <> 'information_schema' LIMIT 50000",
                    ctx.a.warehouse_id,
                )
            except SqlFailed as e:
                add(
                    Check(
                        "W9",
                        f"Scope {pattern}",
                        FAIL,
                        f"couldn't list tables: {e}",
                        "check the warehouse and your access, or --skip-check W9",
                        skippable=True,
                    )
                )
                rows_by_cat[cat] = []
                continue
            rows_by_cat[cat] = [".".join(str(v) for v in r[:3]) for r in rows]
            ctx.facts.setdefault("tables", []).extend(rows_by_cat[cat])  # what the grant script can name
        scope = Scope(include=[pattern], exclude=ctx.cfg.scope.exclude)
        n = sum(1 for t in rows_by_cat[cat] if scope.matches(t))
        add(
            Check(
                "W9",
                f"Scope {pattern}",
                PASS if n else FAIL,
                f"{n} tables you can see",
                ""
                if n
                else f"no tables match {pattern} that you can see: fix the pattern, or --skip-check W9 if "
                "only the job principal can see them",
                skippable=True,
            )
        )


def _privileges(ctx: Ctx, add: Any, *, metastore_id_known: bool) -> None:
    db, me = ctx.db, ctx.me
    _, summary = db.metastore_summary()
    owner = str((summary or {}).get("owner") or "")
    me.metastore_admin = bool(owner) and (owner == me.user or owner in me.groups)
    privs = db.effective_privileges("catalog", ctx.a.state.catalog, me.user) or set()
    _, cat = db.catalog(ctx.a.state.catalog)
    use = bool({"USE_CATALOG", "ALL_PRIVILEGES"} & privs) or (cat or {}).get("owner") in {me.user, *me.groups}
    detail = (
        f"metastore admin: {'yes' if me.metastore_admin else 'no'}; workspace admin: "
        f"{'yes' if me.workspace_admin else 'no'}; USE CATALOG on {ctx.a.state.catalog}: {'yes' if use else 'no'}"
    )
    if ctx.run_grants and not (me.metastore_admin and me.workspace_admin):
        add(
            Check(
                "W10",
                "Your privileges",
                FAIL,
                detail,
                "--run-grants needs a metastore and workspace admin: drop --run-grants and let your admin run the file",
            )
        )
    else:
        add(
            Check(
                "W10",
                "Your privileges",
                PASS,
                detail + ("" if ctx.run_grants else "; your admin runs the grant files"),
            )
        )


def _existing(ctx: Ctx, add: Any) -> None:
    db, a = ctx.db, ctx.a
    sr, schema = db.schema(a.state_fq)
    props = (schema or {}).get("properties") or {} if sr.ok else {}
    installed = db.table_exists(f"{a.state_fq}.gaia_install") if sr.ok else False
    app = db.app()
    jobs = db.jobs_by_name("gaia-core-setup")
    ctx.facts["app"] = app
    elsewhere = sorted({t for j in jobs if (t := job_schema(j)) and t != a.state_fq})
    if elsewhere:
        add(
            Check(
                "W12",
                "Existing install",
                FAIL,
                f"GAIA is already installed in {', '.join(elsewhere)} (its gaia-core-setup job); a deploy "
                f"would re-point that install at {a.state_fq}",
                "one GAIA per workspace and deployer: upgrade that install (put its catalog and schema in the "
                "answers), or uninstall it first (docs/INSTALL_DATABRICKS.md, Uninstalling)",
            )
        )
        return
    app_sp = str((app or {}).get("service_principal_client_id") or "")
    if app and not jobs and not (app_sp and ctx.st.app.get("principal") == app_sp):
        add(
            Check(
                "W12",
                "Existing install",
                FAIL,
                f"an app named {APP_NAME} already exists, with no GAIA jobs that go with it (a dev trial "
                "deployed with -t dev, or another install)",
                f"remove or rename that app after checking with its owner, or move it to this install with "
                f"databricks bundle deployment bind gaia_app {APP_NAME} -t {a.target} (RUNBOOK 'Jobs as a "
                "service principal')",
            )
        )
        return
    if app:  # ours: its jobs are here, or this install recorded it
        ctx.st.app.setdefault("principal", app_sp)
        ctx.st.app.setdefault("url", str(app.get("url") or ""))
    problems: list[str] = []
    for j in jobs:
        run_as = (j.get("settings") or {}).get("run_as") or j.get("run_as") or {}
        sp = run_as.get("service_principal_name")
        if a.target == "customer_sp" and not sp:
            problems.append("GAIA's jobs run as a user, the answers say a service principal")
        elif a.target == "customer" and sp:
            problems.append(f"GAIA's jobs run as service principal {sp}, the answers say they run as you")
        elif sp and sp != a.jobs.service_principal:
            problems.append(
                f"GAIA's jobs run as service principal {sp}, the answers say {a.jobs.service_principal}"
            )
        creator = j.get("creator_user_name")
        if creator and ctx.me.user and creator.lower() != ctx.me.user.lower():
            problems.append(
                f"the bundles were deployed by {creator}; a deployment belongs to the user who deployed it "
                f"(its root_path), so deploying as {ctx.me.user} would create a second copy of every job"
            )
    if problems:
        add(
            Check(
                "W12",
                "Existing install",
                FAIL,
                "; ".join(dict.fromkeys(problems)),
                "this is a target or owner move, not an install: see RUNBOOK 'Jobs as a service principal', "
                "or run the installer as the original deployer",
            )
        )
        return
    if installed is None and jobs:
        installed = True  # gaia_install isn't readable for you, but GAIA's jobs are there
    ctx.facts["installed"] = bool(installed)
    if ctx.mode == "upgrade":
        add(
            Check(
                "W12",
                "Existing install",
                PASS if installed else FAIL,
                "gaia_install found: upgrade" if installed else f"no GAIA install in {a.state_fq}",
                "" if installed else "nothing to upgrade: run make install",
            )
        )
    elif installed and ctx.st.unfinished:
        add(Check("W12", "Existing install", PASS, f"install {ctx.st.install_id} in progress: resuming"))
    elif installed:
        ctx.facts["switch_upgrade"] = True
        add(
            Check(
                "W12",
                "Existing install",
                WARN,
                f"GAIA is already installed in {a.state_fq}: switching to an "
                "UPGRADE (deploy and setup jobs only; settings kept)",
            )
        )
    elif app or jobs:
        add(
            Check(
                "W12",
                "Existing install",
                WARN,
                f"an earlier partial install in {a.state_fq} (GAIA's jobs, no gaia_install yet); "
                "continuing is safe",
            )
        )
    else:
        add(Check("W12", "Existing install", PASS, f"none in {a.state_fq}: new install"))
    dev = str(props.get("gaia.env", "")).lower() == "dev"
    ctx.facts["dev_marked"] = dev
    if dev:
        msg = (
            f"{a.state_fq} is marked as a demo/dev install (gaia.env=dev); tools/demo_reset.py may delete it"
        )
        add(
            Check(
                "W13",
                "Dev marker",
                WARN if ctx.allow_dev else FAIL,
                msg + (" (--allow-dev: dev trial)" if ctx.allow_dev else ""),
                "use another schema for a real install, or --allow-dev for a dev trial",
            )
        )
    else:
        add(Check("W13", "Dev marker", PASS, "not marked dev"))


def job_schema(job: dict[str, Any]) -> str:
    """catalog.schema from a GAIA job's --catalog/--schema task parameters ("" if not readable)."""
    for t in (job.get("settings") or {}).get("tasks") or []:
        ps = [str(x) for x in (t.get("python_wheel_task") or {}).get("parameters") or []]
        try:
            return f"{ps[ps.index('--catalog') + 1]}.{ps[ps.index('--schema') + 1]}"
        except (ValueError, IndexError):
            continue
    return ""


def _config_check(ctx: Ctx, add: Any) -> None:
    raw: dict[str, Any] = {}
    with contextlib.suppress(OSError, yaml.YAMLError):
        raw = yaml.safe_load(Path(ctx.config_path).read_text()) or {}
    text = yaml.safe_dump(raw)
    demo = "gaia_demo." in text or bool(((raw.get("context") or {}).get("query_history_table")) or "")
    add(
        Check(
            "W14",
            "gaia.yaml",
            WARN if demo else PASS,
            "the current gaia.yaml is a demo config; it will be replaced (see the diff)" if demo else "valid",
        )
    )


def failed(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.status == FAIL]


def render_table(checks: list[Check]) -> str:
    w_id = max([len(c.id) for c in checks] + [2])
    w_t = max([len(c.title) for c in checks] + [5])
    lines = [f"{'ID':<{w_id}}  {'Check':<{w_t}}  Result  Detail", "-" * (w_id + w_t + 40)]
    pad = " " * (w_id + w_t + 12)
    for c in checks:
        lines.append(f"{c.id:<{w_id}}  {c.title:<{w_t}}  {c.status:<6}  {c.detail}")
        if c.fix and c.status in (FAIL, WARN):
            lines.append(f"{pad}fix: {c.fix}")
    return "\n".join(lines)


def table_markdown(checks: list[Check]) -> str:
    rows = ["| ID | Check | Result | Detail / fix |", "|---|---|---|---|"]
    for c in checks:
        d = c.detail + (f" Fix: {c.fix}" if c.fix and c.status in (FAIL, WARN) else "")
        rows.append(f"| {c.id} | {c.title} | {c.status} | {re.sub(r'[|]', '/', d)} |")
    return "\n".join(rows)
