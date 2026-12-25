"""The install and upgrade steps, in order, and the grant files an admin runs.

Each step is idempotent: a rerun or ``--resume`` skips the ones state.json marks done.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gaia.adapters.databricks.grant_scope import FINDER_COLUMN
from gaia.adapters.databricks.grants import archive_volume_grants, grant_script
from gaia.install import APP_NAME, MODULES
from gaia.install.answers import InstallAnswers, bundle_vars
from gaia.install.context import Ctx
from gaia.install.runner import SqlFailed, run_url_id
from gaia.install.state import utc_stamp

DONE, WAITING, FAILED = "done", "waiting_admin", "failed"
TODO = "admin (to do)"
APP_TODO = "to do in the app"  # install only: a setup run failed; the app finishes it (D-155)
CONFIRMED = "admin (confirmed by the operator, not verified)"


@dataclass
class Step:
    name: str
    title: str
    admin: bool = False


@dataclass
class Outcome:
    status: str = DONE
    run_id: str = ""
    detail: str = ""


class StepFailed(RuntimeError):
    pass


def plan(a: InstallAnswers, mode: str) -> list[Step]:
    """Every bundle is deployed; modules are turned on in the app (D-155). Module setups run here only for
    modules pre-enabled in the answers (install) or already turned on (upgrade)."""
    t = a.target
    steps = [
        Step("config.write", "Write platforms/databricks/config/gaia.yaml"),
        Step("app.stage", "Stage the app (GAIA wheel and gaia.yaml next to app.py)"),
    ]
    deploys = [
        Step(f"{m}.deploy", f"Deploy {m.capitalize()} (-t {t}); turned on in the app") for m in MODULES
    ]
    if mode == "install":
        steps += [
            Step("core.deploy", f"Deploy Core (-t {t}): jobs, the review app and its service principal"),
            Step("app.principal", "Look up the app's service principal"),
            Step(
                "secrets.scope", f"Secret scope {a.secret_scope}: the app writes values, the jobs read them"
            ),
            Step("grants", "Grants for the job principal and the app", admin=True),
            Step("core.deploy.app_principal", "Deploy Core again with the app's principal (D-117)"),
            *deploys,
            Step("core.setup", "Run gaia-core-setup (creates GAIA's tables)"),
            Step("grants.after_setup", "Archive volume grants (after setup created the volume)", admin=True),
            *[Step(f"{m}.setup", f"Run gaia-{m}-setup (pre-enabled)") for m in MODULES if m in a.modules],
        ]
    else:
        steps += [
            Step("app.principal", "Look up the app's service principal"),
            Step("secrets.scope", f"Secret scope {a.secret_scope} (already there: unchanged)"),
            Step("core.deploy", f"Deploy Core (-t {t}) with the app's principal"),
            *deploys,
            Step(
                "grants.refresh", "Grant script: only lines that are new since the last install", admin=True
            ),
            Step("core.setup", "Run gaia-core-setup (new migrations only)"),
            *[Step(f"{m}.setup", f"Run gaia-{m}-setup if {m} is turned on") for m in MODULES],
        ]
    steps += [
        Step(
            "app.start",
            "Deploy the app's code and start it" if mode == "install" else "Restart the app on the new code",
        ),
        Step("smoke", "Smoke check: app running, setup runs succeeded, tables present"),
        Step("report", "Write the install report"),
    ]
    return steps


# -- bundle variables ------------------------------------------------------------------------------------


def vars_for(ctx: Ctx, bundle: str, *, with_app: bool = True) -> list[str]:
    a = ctx.a
    values: dict[str, str | None] = {
        "catalog": a.state.catalog,
        "gaia_schema": a.state.schema_,
        "warehouse_id": a.warehouse_id,
        "chat_endpoint": a.models.chat_endpoint,
        "embed_endpoint": a.models.embed_endpoint,
        "notify_email": a.notify_email or None,
        "job_principal": a.jobs.service_principal if a.target == "customer_sp" else None,
        "app_principal": (ctx.app_principal or None) if with_app else None,
        "secret_scope": a.secret_scope,
    }
    return bundle_vars(ctx.root / "platforms" / "databricks" / bundle, values)


def _params(ctx: Ctx) -> str:
    return f"requested_by={ctx.me.user},correlation_id={ctx.st.install_id}"


def _tail(text: str, n: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def _deploy(ctx: Ctx, bundle: str, *, with_app: bool = True) -> Outcome:
    r = ctx.db.bundle(bundle, "deploy", target=ctx.target, vars=vars_for(ctx, bundle, with_app=with_app))
    if not r.ok:
        raise StepFailed(f"bundle deploy failed in platforms/databricks/{bundle}:\n{_tail(r.text())}")
    return Outcome()


def _run_job(ctx: Ctx, bundle: str, key: str, *, in_app: str = "") -> Outcome:
    """``in_app``: on a fresh install a failed run doesn't stop the install; the app is started and this
    says what to do there (the operator never needs the terminal for it)."""
    vs = vars_for(ctx, bundle)
    r = ctx.db.bundle(bundle, "run", target=ctx.target, vars=vs, key=key, params=_params(ctx))
    run_id = run_url_id(r.text()) or ctx.db.latest_run_id(bundle, ctx.target, vs, key)
    if not r.ok:
        if in_app and ctx.mode == "install":
            ctx.out(f"  {key} didn't finish (run {run_id or '?'}):\n{_tail(r.text())}")
            return Outcome(APP_TODO, run_id, f"{key} didn't finish (run {run_id or '?'}): {in_app}")
        raise StepFailed(f"{key} failed (run {run_id or '?'}):\n{_tail(r.text())}")
    return Outcome(run_id=run_id)


def setup_pending(ctx: Ctx) -> bool:
    """Core setup is left for the app's Finish setup."""
    return (ctx.st.steps.get("core.setup") or {}).get("status") == APP_TODO


# -- grant files -----------------------------------------------------------------------------------------


def statements(sql_text: str) -> list[str]:
    """The SQL statements of a grant file, comments dropped, without the trailing semicolon."""
    code = "\n".join(ln for ln in sql_text.splitlines() if not ln.strip().startswith("--"))
    return [s.strip() for s in code.split(";") if s.strip()]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def permission_commands(ctx: Ctx) -> list[tuple[str, list[str]]]:
    """(note, argv) for the non-SQL permissions: CAN QUERY on the endpoints, CAN USE on the warehouse.
    Always update-permissions, which adds to the ACL; never set-permissions, which replaces it."""
    jp_key = "service_principal_name" if ctx.target == "customer_sp" else "user_name"
    jp = {jp_key: ctx.job_principal}
    ids: dict[str, str] = ctx.facts.get("endpoint_ids") or {}
    out = []
    for name in dict.fromkeys([ctx.a.models.chat_endpoint, ctx.a.models.embed_endpoint]):
        acl = [{**jp, "permission_level": "CAN_QUERY"}]
        if ctx.app_principal:
            acl.append({"service_principal_name": ctx.app_principal, "permission_level": "CAN_QUERY"})
        body = json.dumps({"access_control_list": acl})
        out.append(
            (
                f"{name}: pay-per-token endpoints may not accept ACL changes; check Serving → {name} → Permissions",
                [
                    "databricks",
                    "serving-endpoints",
                    "update-permissions",
                    ids.get(name, name),
                    "--json",
                    body,
                ],
            )
        )
    body = json.dumps({"access_control_list": [{**jp, "permission_level": "CAN_USE"}]})
    out.append(
        (
            "warehouse permission not changed: check SQL Warehouses → Permissions",
            ["databricks", "warehouses", "update-permissions", ctx.a.warehouse_id, "--json", body],
        )
    )
    return out


def manual_todos(ctx: Ctx) -> list[str]:
    a, out = ctx.a, []
    if a.query_history.pii_access:
        out.append(
            f"Account console: add {ctx.job_principal} to the account group databricks_pii_access, so GAIA can read "
            "query text in system.query.history (D-041)."
        )
    if a.target == "customer_sp":
        out.append(
            f"Workspace admin: {ctx.me.user} needs the Service Principal User role on {a.jobs.service_principal} "
            "(needed to deploy with -t customer_sp; skip if already done)."
        )
    return out


def write_grant_files(ctx: Ctx, stem: str, sql_text: str, *, with_permissions: bool = True) -> list[Path]:
    ctx.sdir.mkdir(parents=True, exist_ok=True)
    head = (
        f"-- {stem}.sql for GAIA install {ctx.st.install_id} ({ctx.a.workspace.host}).\n"
        f"-- Run as a metastore or catalog admin in a SQL editor on any warehouse. GAIA never runs this itself\n"
        f"-- unless the installer was started with --run-grants by an admin.\n\n"
    )
    sql = ctx.sdir / f"{stem}.sql"
    sql.write_text(head + sql_text)
    files = [sql]
    ctx.db.allowed_sql.update(statements(sql_text))
    if with_permissions:
        sh = ctx.sdir / f"{stem}-permissions.sh"
        lines = [
            "#!/usr/bin/env bash",
            "# GAIA permissions that aren't SQL grants (grant script section 6). Run as a workspace admin with the",
            f"# Databricks CLI signed in to {ctx.a.workspace.host} (add --profile <name> if you use profiles).",
            "# update-permissions adds to each ACL; it never replaces what is there.",
            "set -u",
        ]
        for note, argv in permission_commands(ctx):
            lines.append(f"{shlex.join(argv)} || echo {shlex.quote('note: ' + note)}")
        sh.write_text("\n".join(lines) + "\n")
        sh.chmod(0o755)
        files.append(sh)
    return files


def _run_grant_files(ctx: Ctx, sql_text: str, *, with_permissions: bool) -> None:
    _run_statements(ctx, statements(sql_text))
    if with_permissions:
        for note, argv in permission_commands(ctx):
            r = ctx.db.r.run(argv)
            if not r.ok:
                ctx.out(f"  note: {note} ({_tail(r.text(), 1)})")


def _run_statements(ctx: Ctx, stmts: list[str]) -> None:
    for i, s in enumerate(stmts, 1):
        try:
            rows = ctx.db.sql(s, ctx.a.warehouse_id)
            if FINDER_COLUMN in s:  # it returns the grants for single tables: they are run like the others
                more = [str(r[0]).strip().rstrip(";") for r in rows if r and str(r[0]).startswith("GRANT ")]
                ctx.db.allowed_sql.update(more)
                _run_statements(ctx, more)
        except SqlFailed as e:
            if s.upper().startswith("GRANT INSERT ON SCHEMA"):  # optional (see the script's comment)
                ctx.out(f"  note: {e}")
                continue
            raise StepFailed(f"grant statement {i} failed: {e}\nFix it, then rerun with --resume.") from None


def _admin_box(ctx: Ctx, files: list[Path], extra: list[str]) -> None:
    who = "metastore admin + workspace admin"
    lines = [
        f"ADMIN STEP ({who}): GAIA never grants itself data or Unity Catalog privileges. Your Databricks admin must:"
    ]
    for f in files:
        how = "in a SQL editor" if f.suffix == ".sql" else "with the Databricks CLI"
        lines.append(f"  - run {f} {how}")
    lines += [f"  - {t}" for t in extra]
    lines.append(
        "Then press Enter here, or stop now and rerun: make install-resume (tools/install.py --resume)"
    )
    bar = "=" * 100
    ctx.out("\n".join(["", bar, *lines, bar]))


def _gate(
    ctx: Ctx,
    step: str,
    files: list[Path],
    sql_text: str,
    verify: Callable[[], tuple[bool | None, str]],
    *,
    with_permissions: bool,
    todos: list[str],
) -> Outcome:
    """Run the grant files (--run-grants), or hand them to the admin and wait (pause or exit 3)."""
    now = ctx.now()
    if ctx.run_grants:
        _run_grant_files(ctx, sql_text, with_permissions=with_permissions)
        for f in files:
            ctx.st.add_grant_file(f, _sha(f), "installer", now)
        return Outcome(detail="ran by the installer (--run-grants)")
    # --grants-done counts only for files already handed to the admin (this step paused before).
    handed = ctx.st.steps.get(step, {}).get("status") == WAITING
    confirmed = False
    if ctx.grants_done and handed:
        ok, why, confirmed = True, "--grants-done", True
    else:
        if ctx.grants_done:
            ctx.out("  note: --grants-done ignored: these grant files were not handed to the admin before")
        ok_v, why = verify()
        ok = bool(ok_v)
    if not ok:
        _admin_box(ctx, files, todos)
        if not ctx.interactive or ctx.ask is None:
            ctx.out(f"  waiting for the admin: {why}")
            return Outcome(WAITING, detail=why)
        for _ in range(20):
            ctx.ask("Press Enter when your admin has run them (Ctrl-C to stop)", "")
            ok_v, why = verify()
            if ok_v is None:
                ok = confirmed = ctx.ask(
                    f"Can't check the grants ({why}). Has your admin run the files? [y/N]", ""
                ).lower() in ("y", "yes")
            else:
                ok = ok_v
            if ok:
                break
            ctx.out(f"  not yet: {why}")
        if not ok:
            return Outcome(WAITING, detail=why)
    ran_by = CONFIRMED if confirmed else "admin"
    for f in files:
        ctx.st.add_grant_file(f, _sha(f), ran_by, ctx.now())
    if confirmed:
        return Outcome(detail=f"you confirmed the admin ran the grant files; not verified ({why})")
    return Outcome(detail=f"admin ran the grant files ({why})")


def _perms_key(ctx: Ctx) -> str:
    return json.dumps([argv for _, argv in permission_commands(ctx)])


def _verify_install_grants(ctx: Ctx) -> tuple[bool | None, str]:
    db, state = ctx.db, ctx.a.state_fq
    sr, _ = db.schema(state)
    if not sr.ok:
        return False, f"{state} doesn't exist yet (the grant file creates it)"
    jp = db.effective_privileges("schema", state, ctx.job_principal)
    ap = db.effective_privileges("schema", state, ctx.app_principal) if ctx.app_principal else set()
    if jp is None or ap is None:
        return (
            None,
            "you can't read the grants on GAIA's schema; rerun with --resume --grants-done once the admin is done",
        )
    missing = []
    if "ALL_PRIVILEGES" not in jp:
        missing.append(f"{ctx.job_principal} has no ALL PRIVILEGES on {state}")
    if ctx.app_principal and not {"SELECT", "ALL_PRIVILEGES"} & ap:
        missing.append(f"the app ({ctx.app_principal}) has no SELECT on {state}")
    return (not missing), "; ".join(missing) or "grants found"


# -- steps -----------------------------------------------------------------------------------------------


def s_config_write(ctx: Ctx, step: Step) -> Outcome:
    path = Path(ctx.config_path)
    old = path.read_text() if path.exists() else ""
    if old == ctx.config_text:
        return Outcome(detail="unchanged")
    ctx.sdir.mkdir(parents=True, exist_ok=True)
    backup = ctx.sdir / f"gaia.yaml.before-{utc_stamp(ctx.now())}"
    backup.write_text(old)
    path.write_text(ctx.config_text)
    return Outcome(detail=f"previous file kept as {backup.name}")


def s_app_stage(ctx: Ctx, step: Step) -> Outcome:
    r = ctx.db.r.run([sys.executable, str(ctx.root / "tools" / "stage_app.py")], cwd=ctx.root)
    if not r.ok:
        raise StepFailed(f"staging the app failed:\n{_tail(r.text())}")
    return Outcome()


def s_core_deploy(ctx: Ctx, step: Step) -> Outcome:
    return _deploy(ctx, "core", with_app=ctx.mode != "install")


def s_core_deploy_app(ctx: Ctx, step: Step) -> Outcome:
    return _deploy(ctx, "core", with_app=True)


def s_app_principal(ctx: Ctx, step: Step) -> Outcome:
    app = ctx.db.app()
    sp = str((app or {}).get("service_principal_client_id") or "")
    if not sp:
        raise StepFailed(
            f"the app {APP_NAME} has no service principal yet; wait a minute, then rerun with --resume"
        )
    ctx.st.app.update(principal=sp, url=str((app or {}).get("url") or ""))
    ctx.st.save()
    return Outcome(detail=sp)


def s_grants(ctx: Ctx, step: Step) -> Outcome:
    sql_text = grant_script(
        ctx.cfg,
        ctx.job_principal,
        app_principal=ctx.app_principal,
        include_volume=False,
        tables=ctx.facts.get("tables", ()),
    )
    files = write_grant_files(ctx, "grants-1", sql_text)
    out = _gate(
        ctx,
        step.name,
        files,
        sql_text,
        lambda: _verify_install_grants(ctx),
        with_permissions=True,
        todos=manual_todos(ctx),
    )
    if out.status == DONE:  # what upgrades compare against
        (ctx.sdir / "grants-current.sql").write_text(sql_text)
        (ctx.sdir / "grants-current-permissions.json").write_text(_perms_key(ctx))
    return out


def s_grants_after_setup(ctx: Ctx, step: Step) -> Outcome:
    lines = archive_volume_grants(ctx.cfg, ctx.job_principal, app_principal=ctx.app_principal or None)
    if not lines:
        return Outcome(detail="no volume grants (audit.archive_path is set)")
    sql_text = (
        "\n".join(["-- Archive volume grants (D-151): gaia-core-setup has created the volume.", *lines])
        + "\n"
    )
    [f] = write_grant_files(ctx, "grants-2-after-setup", sql_text, with_permissions=False)
    run = ctx.run_grants and not setup_pending(ctx)  # the volume isn't there until setup finishes
    if run:
        _run_grant_files(ctx, sql_text, with_permissions=False)
    # Known to upgrades either way: the admin's to-do is tracked in grant_files, not re-asked by grants.refresh.
    cur = ctx.sdir / "grants-current.sql"
    cur.write_text((cur.read_text() if cur.exists() else "") + sql_text)
    if run:
        ctx.st.add_grant_file(f, _sha(f), "installer", ctx.now())
        return Outcome(detail="ran by the installer")
    ctx.st.add_grant_file(f, _sha(f), TODO, ctx.now())
    return Outcome(detail=f"admin to-do: run {f.name} (not blocking: the job principal owns the volume)")


def s_grants_refresh(ctx: Ctx, step: Step) -> Outcome:
    full = grant_script(
        ctx.cfg, ctx.job_principal, app_principal=ctx.app_principal, tables=ctx.facts.get("tables", ())
    )
    stamp = utc_stamp(ctx.st.started_at or ctx.now())
    ctx.sdir.mkdir(parents=True, exist_ok=True)
    (ctx.sdir / f"grants-full-{stamp}.sql").write_text(full)
    cur = ctx.sdir / "grants-current.sql"
    prev = set(statements(cur.read_text())) if cur.exists() else set()
    new = [s for s in statements(full) if s not in prev]
    perms = _perms_key(ctx)
    perms_file = ctx.sdir / "grants-current-permissions.json"
    perms_changed = not perms_file.exists() or perms_file.read_text() != perms
    todo = [g["path"] for g in ctx.st.grant_files if g.get("ran_by") == TODO]
    if todo:
        ctx.out(f"  reminder: {', '.join(todo)} is still an admin to-do in the install record")
    if not new and not perms_changed:
        return Outcome(detail="grant script unchanged")
    said = "-- New since the last install or upgrade:\n"
    if any(FINDER_COLUMN in s for s in new):
        said += (
            "-- The SELECT changes nothing. It returns the GRANTs for single tables of your scope: run those lines too, "
            "before any REVOKE below.\n"
        )
    if any(s.startswith("REVOKE") for s in new):
        said += (
            "-- The REVOKEs take back wider access that earlier versions asked for and Gaia doesn't need.\n"
        )
    sql_text = said + "".join(f"{s};\n" for s in new)
    files = write_grant_files(ctx, f"grants-upgrade-{stamp}", sql_text, with_permissions=perms_changed)
    out = _gate(
        ctx,
        step.name,
        files,
        sql_text,
        lambda: (
            None,
            "new grant lines can't be checked; rerun with --resume --grants-done once the admin is done",
        ),
        with_permissions=perms_changed,
        todos=[],
    )
    if out.status == DONE:
        cur.write_text(full)
        perms_file.write_text(perms)
    return out


FINISH_IN_APP = "open the app as a GAIA admin and press Finish setup"


def s_core_setup(ctx: Ctx, step: Step) -> Outcome:
    return _run_job(ctx, "core", "gaia_core_setup", in_app=FINISH_IN_APP)


def _upgrade_modules(ctx: Ctx) -> list[str] | None:
    """Modules to set up in an upgrade: those turned on in GAIA, plus --add-module. None: can't tell."""
    if "upgrade_modules" not in ctx.facts:
        on = ctx.db.installed_modules(ctx.a.state_fq, ctx.a.warehouse_id)
        add = ctx.facts.get("add_module")
        ctx.facts["upgrade_modules"] = None if on is None else sorted({*on, *([add] if add else [])})
    found: list[str] | None = ctx.facts["upgrade_modules"]
    return found


def s_module(ctx: Ctx, step: Step) -> Outcome:
    m, verb = step.name.split(".")
    if verb == "deploy":
        return _deploy(ctx, m)
    if ctx.mode != "install":
        on = _upgrade_modules(ctx)
        add = ctx.facts.get("add_module")
        if on is None and m != add:
            return Outcome(
                detail="couldn't read which modules are on: apply the update in Settings → Updates"
            )
        if on is not None and m not in on:
            return Outcome(detail="not turned on (Settings → Modules)")
        return _run_job(ctx, m, f"gaia_{m}_setup")
    if setup_pending(ctx):
        return Outcome(APP_TODO, detail="after Finish setup, turn it on in Settings → Modules")
    return _run_job(ctx, m, f"gaia_{m}_setup", in_app="turn it on again in Settings → Modules")


SECRET_TODO = "admin to-do"


def secret_scope_commands(ctx: Ctx) -> list[list[str]]:
    """Create the scope, let the app write values (WRITE includes READ) and, for a job service principal,
    let the jobs read them. The installer never writes a value (put-secret is forbidden)."""
    scope = ctx.a.secret_scope
    out = [["databricks", "secrets", "create-scope", scope]]
    if ctx.app_principal:
        out.append(["databricks", "secrets", "put-acl", scope, ctx.app_principal, "WRITE"])
    if ctx.target == "customer_sp":  # with -t customer the installer owns the scope and runs the jobs
        out.append(["databricks", "secrets", "put-acl", scope, ctx.a.jobs.service_principal, "READ"])
    return out


def s_secrets_scope(ctx: Ctx, step: Step) -> Outcome:
    """Never blocks the install: a workspace that restricts scope creation gets an admin to-do instead."""
    failed: list[tuple[list[str], str]] = []
    for argv in secret_scope_commands(ctx):
        r = ctx.db.r.run(argv)
        if r.ok or (argv[2] == "create-scope" and "already exists" in r.text().lower()):
            continue
        failed.append((argv, _tail(r.text(), 1)))
    if not failed:
        return Outcome(detail=f"scope {ctx.a.secret_scope} ready")
    ctx.sdir.mkdir(parents=True, exist_ok=True)
    sh = ctx.sdir / "secrets-scope.sh"
    lines = [
        "#!/usr/bin/env bash",
        "# GAIA's secret scope (D-155). Run as a workspace admin with the Databricks CLI signed in to",
        f"# {ctx.a.workspace.host}. It creates the scope and its ACLs only; it never writes a secret value.",
        "set -u",
        *[shlex.join(argv) for argv in secret_scope_commands(ctx)],
    ]
    sh.write_text("\n".join(lines) + "\n")
    sh.chmod(0o755)
    for argv, why in failed:
        ctx.out(f"  note: {shlex.join(argv)} failed: {why}")
    return Outcome(detail=f"{SECRET_TODO}: run {sh.name} (until then, secret values can't be set in the app)")


def s_app_start(ctx: Ctx, step: Step) -> Outcome:
    vs = vars_for(ctx, "core")
    r = ctx.db.bundle("core", "run", target=ctx.target, vars=vs, key="gaia_app")
    if not r.ok:
        raise StepFailed(f"starting the app failed:\n{_tail(r.text())}")
    thumb = ctx.root / "platforms" / "databricks" / "core" / "app-thumbnail.png"
    if thumb.exists():  # best effort: the listing image on the app's page
        body = ctx.sdir / "thumbnail.json"
        body.write_text(
            json.dumps({"app_thumbnail": {"thumbnail": base64.b64encode(thumb.read_bytes()).decode()}})
        )
        try:
            ctx.db.cli("apps", "update-app-thumbnail", APP_NAME, "--json", f"@{body}")
        finally:
            body.unlink(missing_ok=True)
    return Outcome()


def s_smoke(ctx: Ctx, step: Step) -> Outcome:
    from gaia.migrations import module_tables

    problems, warns = [], []
    app = ctx.db.app() or {}
    state = str((app.get("app_status") or {}).get("state") or "")
    if state != "RUNNING":
        problems.append(f"the app {APP_NAME} is {state or 'not found'}, not RUNNING")
    if app.get("url"):
        ctx.st.app["url"] = str(app["url"])
    for name, s in ctx.st.steps.items():
        if name.endswith(".setup") and s.get("run_id") and s.get("status") != APP_TODO:
            run = ctx.db.get_run(s["run_id"]) or {}
            result = str(
                (run.get("state") or {}).get("result_state")
                or ((run.get("status") or {}).get("termination_details") or {}).get("code")
                or ""
            )
            if result != "SUCCESS":
                problems.append(f"{name} run {s['run_id']} is {result or 'unknown'}")
    pre = ctx.a.modules if ctx.mode == "install" else (ctx.facts.get("upgrade_modules") or [])
    pre = [m for m in pre if (ctx.st.steps.get(f"{m}.setup") or {}).get("status") != APP_TODO]
    tables = [] if setup_pending(ctx) else ["gaia_install"] + [t for m in pre for t in module_tables(m)[:1]]
    for t in tables:
        found = ctx.db.table_exists(f"{ctx.a.state_fq}.{t}")
        if found is False:
            problems.append(f"{ctx.a.state_fq}.{t} is missing")
        elif found is None:
            warns.append(t)
    if problems:
        raise StepFailed("smoke check failed: " + "; ".join(problems))
    return Outcome(detail="ok" + (f" (couldn't see: {', '.join(warns)})" if warns else ""))


HANDLERS: dict[str, Callable[[Ctx, Step], Outcome]] = {
    "config.write": s_config_write,
    "app.stage": s_app_stage,
    "core.deploy": s_core_deploy,
    "app.principal": s_app_principal,
    "grants": s_grants,
    "core.deploy.app_principal": s_core_deploy_app,
    "core.setup": s_core_setup,
    "grants.after_setup": s_grants_after_setup,
    "grants.refresh": s_grants_refresh,
    "secrets.scope": s_secrets_scope,
    "app.start": s_app_start,
    "smoke": s_smoke,
}


def execute(ctx: Ctx, steps: list[Step], *, report: Callable[[Ctx], Outcome]) -> int:
    """Run the steps not yet done. 0 done, 1 a step failed, 3 waiting for the admin."""
    total = len(steps)
    for i, step in enumerate(steps, 1):
        if ctx.st.done(step.name):
            ctx.out(f"[{i}/{total}] {step.title}: done earlier")
            continue
        ctx.out(f"\n[{i}/{total}] {step.title}" + ("  (ADMIN)" if step.admin else ""))
        try:
            res = report(ctx) if step.name == "report" else HANDLERS.get(step.name, s_module)(ctx, step)
        except StepFailed as e:
            ctx.st.mark(step.name, FAILED, ctx.now(), detail=str(e)[:2000])
            ctx.out(f"  FAILED: {e}")
            return 1
        ctx.st.mark(step.name, res.status, ctx.now(), run_id=res.run_id, detail=res.detail)
        if res.status == WAITING:
            return 3
        ctx.out(
            ("  to do in the app" if res.status == APP_TODO else "  done")
            + (f": run {res.run_id}" if res.run_id else "")
            + (f" ({res.detail})" if res.detail else "")
        )
    return 0
