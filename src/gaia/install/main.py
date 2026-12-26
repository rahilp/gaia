"""tools/install.py: install GAIA in a customer's Databricks workspace with one command (D-154).

  make install-check ANSWERS=gaia-install.yaml   # preflight and plan only; changes nothing
  make install ANSWERS=gaia-install.yaml         # install (pauses once for your Databricks admin)
  make install-resume                            # continue after the admin ran the grant files
  make upgrade                                   # new GAIA version: deploy, setup jobs, restart the app

Exit codes: 0 done, 1 preflight or step failed, 2 bad or missing answers, 3 paused for the admin,
4 you declined the confirmation.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from gaia import __version__
from gaia.adapters.databricks.grants import grant_script
from gaia.install import MODULES
from gaia.install.answers import (
    AnswersError,
    InstallAnswers,
    deep_merge,
    fill_missing,
    get_path,
    load_file,
    render_config,
    require_complete,
    set_path,
    template_defaults,
    validate,
)
from gaia.install.context import Ask, Ctx
from gaia.install.preflight import FAIL, Check, failed, render_table, run_preflight
from gaia.install.report import summary, write_report
from gaia.install.runner import Databricks, Runner, SubprocessRunner
from gaia.install.state import InstallState, find_state_dirs, state_dir, utc_now
from gaia.install.steps import execute, plan

ROOT = Path(__file__).resolve().parents[3]


@dataclass
class Paths:
    root: Path = ROOT
    config: Path | None = None  # default: <root>/platforms/databricks/config/gaia.yaml
    state_base: Path | None = None  # default: <root>/.gaia/install

    @property
    def config_path(self) -> Path:
        return self.config or self.root / "platforms" / "databricks" / "config" / "gaia.yaml"

    @property
    def base(self) -> Path:
        return self.state_base or self.root / ".gaia" / "install"


# flag -> answers path (lists for repeatable flags)
FLAG_PATHS = {
    "host": "workspace.host",
    "profile": "workspace.profile",
    "warehouse_id": "warehouse_id",
    "catalog": "state.catalog",
    "schema": "state.schema",
    "scope": "scope.include",
    "scope_exclude": "scope.exclude",
    "admin_group": "admin_group",
    "chat_endpoint": "models.chat_endpoint",
    "embed_endpoint": "models.embed_endpoint",
    "audit_schema": "audit.schema",
    "audit_admin_group": "audit.admin_group",
    "auditor_group": "audit.auditor_group",
    "data_viewer_group": "privacy.data_viewer_group",
    "mapping_target_schema": "mapping.target_schema",
    "metric_view_schema": "semantics.metric_view_schema",
    "pipelines_dev_schema": "pipelines.dev_schema",
    "pipelines_prod_schema": "pipelines.prod_schema",
    "policy_schema": "governance.policy_schema",
    "security_group": "governance.security_group",
    "notify_email": "notify_email",
}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="tools/install.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    g = ap.add_argument_group("answers (flags win over the answers file, which wins over saved answers)")
    g.add_argument(
        "--answers", type=Path, help="answers file (see platforms/databricks/config/install.example.yaml)"
    )
    g.add_argument("--host", help="workspace URL, https://...")
    g.add_argument("--profile", help="Databricks CLI profile")
    g.add_argument("--warehouse-id")
    g.add_argument("--catalog", help="catalog for GAIA's own tables")
    g.add_argument("--schema", help="schema for GAIA's own tables (default gaia)")
    g.add_argument("--scope", action="append", help="table pattern GAIA may read, e.g. sales.* (repeatable)")
    g.add_argument("--scope-exclude", action="append")
    g.add_argument("--admin-group", help="first GAIA admin (group or user)")
    g.add_argument(
        "--modules",
        help=f"pre-enable these ({','.join(MODULES)}); default none: turn modules on in the app (Settings → Modules)",
    )
    g.add_argument("--chat-endpoint")
    g.add_argument("--embed-endpoint")
    g.add_argument(
        "--job-sp", metavar="APPID", help="jobs run as this service principal (target customer_sp)"
    )
    g.add_argument("--run-as-installer", action="store_true", help="jobs run as you (target customer)")
    g.add_argument("--audit-schema", metavar="CAT.SCH")
    g.add_argument("--audit-admin-group")
    g.add_argument("--auditor-group")
    g.add_argument("--data-viewer-group")
    g.add_argument("--mapping-target-schema")
    g.add_argument("--metric-view-schema")
    g.add_argument("--pipelines-dev-schema")
    g.add_argument("--pipelines-prod-schema")
    g.add_argument("--policy-schema", metavar="CAT.SCH", help="Governance keeps mask functions here")
    g.add_argument("--security-group", help="group that approves access changes (Governance)")
    g.add_argument("--notify-email")
    g.add_argument("--models-approved", action="store_true", help="the customer approved the model endpoints")
    g.add_argument(
        "--phi-acknowledged", action="store_true", help="GAIA's schema holds copies of sensitive data"
    )
    m = ap.add_argument_group("mode")
    m.add_argument(
        "--upgrade", action="store_true", help="reuse saved answers: deploy, setup jobs, restart the app"
    )
    m.add_argument(
        "--add-module",
        choices=MODULES,
        help="upgrade and turn this module on (the app's Settings → Modules does it too)",
    )
    m.add_argument("--resume", action="store_true", help="continue a stopped install")
    m.add_argument("--restart", action="store_true", help="start the steps over (they are safe to rerun)")
    m.add_argument(
        "--dry-run", action="store_true", help="preflight, plan and grant files only; changes nothing"
    )
    b = ap.add_argument_group("behaviour")
    b.add_argument("--yes", action="store_true", help="no confirmation and no prompts")
    b.add_argument(
        "--run-grants", action="store_true", help="run the grant files yourself (metastore + workspace admin)"
    )
    b.add_argument(
        "--grants-done", action="store_true", help="your admin ran the grant files; skip the check"
    )
    b.add_argument("--allow-dev", action="store_true", help="allow a schema marked gaia.env=dev (dev trial)")
    b.add_argument(
        "--skip-check", action="append", default=[], metavar="ID", help="skip a skippable preflight check"
    )
    b.add_argument("--state-dir", type=Path)
    b.add_argument(
        "--wheel",
        type=Path,
        help="GAIA's compiled release wheel (make fetch-release): the customer's workspace gets no source code",
    )
    return ap


def bundle_entry_points(root: Path) -> dict[str, str]:
    """Every entry point the bundles' jobs start, with the bundle it is in."""
    out: dict[str, str] = {}

    def walk(x: Any, bundle: str) -> None:
        if isinstance(x, dict):
            task = x.get("python_wheel_task")
            if isinstance(task, dict) and task.get("entry_point"):
                out.setdefault(str(task["entry_point"]), bundle)
            for v in x.values():
                walk(v, bundle)
        elif isinstance(x, list):
            for v in x:
                walk(v, bundle)

    for b in ("core", *MODULES):
        path = root / "platforms" / "databricks" / b / "databricks.yml"
        if path.is_file():
            walk(yaml.safe_load(path.read_text()) or {}, b)
    return out


def wheel_mismatch(path: Path, root: Path) -> str:
    """What the bundles of this checkout need and the wheel doesn't have; "" when they belong together."""
    import configparser
    import zipfile

    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        meta = {n.rsplit("/", 1)[1]: n for n in names if ".dist-info/" in n}
        points = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        points.optionxform = str  # type: ignore[assignment,method-assign]
        if "entry_points.txt" in meta:
            points.read_string(z.read(meta["entry_points.txt"]).decode())
        about = z.read(meta["METADATA"]).decode() if "METADATA" in meta else ""
    has = set(points["console_scripts"]) if points.has_section("console_scripts") else set()
    version = next((x.split(":", 1)[1].strip() for x in about.splitlines() if x.startswith("Version:")), "")
    said = []
    if version.split("+")[0] != __version__:
        said.append(f"it is version {version or 'unknown'} and this checkout is {__version__}")
    jobs = [f"{e} ({b})" for e, b in sorted(bundle_entry_points(root).items()) if e not in has]
    if jobs:
        said.append(f"it lacks jobs the bundles start: {', '.join(jobs)}")
    src = root / "src"
    steps = {p.relative_to(src).as_posix() for p in (src / "gaia" / "migrations").rglob("*.sql")} - set(names)
    if steps:
        said.append(
            f"it lacks database changes: {', '.join(sorted(steps)[:5])}{', ...' if len(steps) > 5 else ''}"
        )
    if not said:
        return ""
    return (
        f"{path.name} doesn't belong to this checkout: {'; '.join(said)}. Get the matching release with "
        f"'make fetch-release' (v{__version__}). If that release isn't there, check out the release you have the wheel of"
    )


def check_wheel(path: Path, root: Path = ROOT) -> str:
    """Why ``path`` can't be deployed as GAIA's compiled wheel; "" when it can (D-156)."""
    import zipfile

    if not path.is_file():
        return f"{path} doesn't exist"
    if not path.name.startswith("gaia-") or "-cp311-" not in path.name or "linux" not in path.name:
        return f"{path.name} isn't a compiled GAIA wheel for Databricks (gaia-*-cp311-*linux*.whl)"
    try:
        names = zipfile.ZipFile(path).namelist()
    except zipfile.BadZipFile:
        return f"{path.name} isn't a wheel"
    source = [n for n in names if n.endswith((".py", ".c")) and n.startswith("gaia/")]
    return f"{path.name} holds source files ({source[0]}, ...)" if source else wheel_mismatch(path, root)


def _flag_answers(args: argparse.Namespace) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    for flag, path in FLAG_PATHS.items():
        v = getattr(args, flag)
        if v not in (None, [], ""):
            set_path(raw, path, v)
    if args.modules:
        raw["modules"] = [x.strip() for x in args.modules.split(",") if x.strip()]
    if args.job_sp:
        set_path(raw, "jobs.run_as", "service_principal")
        set_path(raw, "jobs.service_principal", args.job_sp)
    elif args.run_as_installer:
        set_path(raw, "jobs.run_as", "installer")
    if args.models_approved:
        raw["models_approved"] = True
    if args.phi_acknowledged:
        set_path(raw, "privacy.phi_store_acknowledged", True)
    return raw


def _saved_dir(base: Path, raw: dict[str, Any]) -> Path | None:
    """The saved install the answers file points at (same workspace, catalog and schema), if any."""
    host = str(get_path(raw, "workspace.host") or "").strip().rstrip("/")
    cat = str(get_path(raw, "state.catalog") or "").strip()
    sch = str(get_path(raw, "state.schema") or "gaia").strip()
    d = state_dir(base, host, cat, sch) if host and cat else None
    return d if d is not None and (d / "answers.yaml").exists() else None


def committed_template(root: Path, config: Path) -> str | None:
    """gaia.yaml as committed (the template), so a pulled release's template reaches the config even though
    the installer rewrote the working copy. None outside a git checkout: the working file is used."""
    try:
        rel = config.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    try:
        r = subprocess.run(
            ["git", "show", f"HEAD:{rel.as_posix()}"], cwd=root, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout.strip() else None


def _tty_ask(question: str, default: str) -> str:
    try:
        v = input(f"{question}{f' [{default}]' if default else ''}: ")
    except EOFError:
        v = ""
    return v.strip() or default


def _versions(r: Runner, ctx: Ctx) -> dict[str, str]:
    sha = r.run(["git", "rev-parse", "--short", "HEAD"], cwd=ctx.root)
    dirty = r.run(["git", "status", "--porcelain"], cwd=ctx.root)
    return {
        "gaia": __version__,
        "git": (sha.out.strip() or "unknown") + ("+dirty" if dirty.ok and dirty.out.strip() else ""),
        "databricks_cli": str(ctx.facts.get("cli", "")),
        "uv": str(ctx.facts.get("uv", "")),
    }


def _answers_table(a: InstallAnswers) -> str:
    rows = [
        (
            "Workspace",
            a.workspace.host + (f" (profile {a.workspace.profile})" if a.workspace.profile else ""),
        ),
        ("GAIA's schema", a.state_fq),
        ("Warehouse", a.warehouse_id),
        (
            "Scope",
            (
                ", ".join(a.scope.include)
                + (f" (except {', '.join(a.scope.exclude)})" if a.scope.exclude else "")
            )
            or "none yet: chosen in the app (Settings, Tables)",
        ),
        ("First admin", a.admin_group or "you, the person installing"),
        ("Modules", "all deployed; on now: " + ", ".join(["core", *a.modules])),
        ("Models", f"{a.models.chat_endpoint}, {a.models.embed_endpoint}"),
        (
            "Jobs run as",
            f"service principal {a.jobs.service_principal} (-t customer_sp)"
            if a.target == "customer_sp"
            else "you, the installer (-t customer). Recommended: a service principal of Gaia's own",
        ),
        (
            "Audit schema",
            (a.audit.schema_ and f"{a.audit.schema_} (owned by {a.audit.admin_group})")
            or "GAIA's own schema",
        ),
        ("Auditor group", a.audit.auditor_group or "-"),
        ("Data viewer group", a.privacy.data_viewer_group or "- (set it before production)"),
        ("Legal hold", "on" if a.audit.legal_hold else "off"),
        ("Mapping target", a.mapping.target_schema or "-"),
        ("Metric views", a.semantics.metric_view_schema or "-"),
        (
            "Pipelines dev / prod",
            f"{a.pipelines.dev_schema or '(mapping target)'} / {a.pipelines.prod_schema}"
            if "pipelines" in a.modules
            else "-",
        ),
        ("Mask functions", a.governance.policy_schema or "-"),
        ("Access approvers", a.governance.security_group or "-"),
    ]
    w = max(len(k) for k, _ in rows)
    return "\n".join(f"  {k:<{w}}  {v}" for k, v in rows)


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner | None = None,
    ask: Ask | None = None,
    paths: Paths | None = None,
    now: Callable[[], str] | None = None,
    out: Callable[[str], None] | None = None,
) -> int:
    args = parser().parse_args(argv)
    paths = paths or Paths()
    now = now or utc_now
    say = out or (lambda s: print(s, flush=True))
    interactive = not args.yes and (ask is not None or sys.stdin.isatty())
    asker: Ask | None = (ask or _tty_ask) if interactive else None
    config_path = paths.config_path
    if args.wheel:
        bad = check_wheel(args.wheel.expanduser(), paths.root)
        if bad:
            say(f"--wheel: {bad}")
            return 2
        # the bundles' build step and the app staging deploy this wheel instead of building from source
        os.environ["GAIA_WHEEL"] = str(args.wheel.expanduser().resolve())
    elif not args.allow_dev:
        say(
            "note: no --wheel given, so GAIA is built from this checkout and its Python source is readable in "
            "the workspace. For a customer, use the compiled release wheel: make fetch-release, then WHEEL=..."
        )

    # -- answers ---------------------------------------------------------------------------------------
    sdir: Path | None = args.state_dir.expanduser() if args.state_dir else None
    continuing = args.upgrade or args.resume or args.restart
    saved: dict[str, Any] = {}
    try:
        from_file = load_file(args.answers) if args.answers else {}
        flags = _flag_answers(args)
        if sdir is None and continuing and args.answers:
            sdir = _saved_dir(paths.base, deep_merge(from_file, flags))
        if sdir is None and continuing and not args.answers:
            dirs = find_state_dirs(paths.base)
            if len(dirs) > 1:
                say("Several installs are saved here: pass --state-dir (one of below) or --answers.")
                say("\n".join(f"  {d}" for d in dirs))
                return 2
            if not dirs:
                say(
                    "No saved install found here: pass --answers (for an install made by hand, write one from "
                    "platforms/databricks/config/install.example.yaml)."
                )
                return 2
            sdir = dirs[0]
        if sdir is not None and (sdir / "answers.yaml").exists():
            saved = load_file(sdir / "answers.yaml")
        if args.resume and saved:
            # A resume continues with the answers it started with (flags and make variables included);
            # only flags given now can change them, and then the sha check below asks for --restart.
            if from_file and deep_merge(saved, from_file) != saved:
                say(
                    "note: the answers file differs from the answers this install started with; --resume uses "
                    "the saved ones (to apply the file, rerun with --restart)."
                )
            layers = [from_file, saved, flags]
        else:
            layers = [saved, from_file, flags]
        raw = template_defaults(config_path)
        for layer in layers:
            raw = deep_merge(raw, layer)
        if args.add_module:
            raw["modules"] = [*raw.get("modules", []), args.add_module]
        raw = fill_missing(
            raw,
            asker,
            optional=interactive and not args.answers and not saved,
            first=not saved and not continuing,
        )
        a = validate(raw)
        require_complete(a)
        prev = validate(saved) if saved else None
    except AnswersError as e:
        say(f"Answers: {e}")
        if not interactive:
            say("Give them in the answers file or as flags (tools/install.py --help).")
        return 2
    moved = prev is not None and (prev.target, prev.state_fq) != (a.target, a.state_fq)
    if prev is not None and moved and (args.upgrade or args.resume):
        say(
            f"FAIL: the saved install is {prev.target} in {prev.state_fq}; these answers say {a.target} in "
            f"{a.state_fq}. That's a move, not an upgrade (RUNBOOK 'Jobs as a service principal')."
        )
        return 1
    sdir = sdir or state_dir(paths.base, a.workspace.host, a.state.catalog, a.state.schema_)
    src = str(args.answers or (sdir / "answers.yaml"))
    notes: list[str] = []
    try:
        cfg, config_text, diff = render_config(
            config_path,
            a,
            src=src,
            base_text=committed_template(paths.root, config_path),
            notes=notes,
            prev=prev,
        )
    except AnswersError as e:
        say(f"Answers: {e}")
        return 2

    st = InstallState.load(sdir) or InstallState(path=sdir)
    resuming = st.unfinished and not args.restart
    if args.resume and not st.unfinished:
        say(
            "Nothing to resume: no unfinished install in " + str(sdir) + ". Run make install or make upgrade."
        )
        return 2
    if resuming and st.answers_sha256 != a.sha256():
        say(
            "The answers changed since this install started: rerun with --restart (the steps are safe to rerun)."
        )
        return 2
    wanted = "upgrade" if args.upgrade or args.add_module else ""
    if resuming and wanted and st.mode != wanted:
        say(
            f"An unfinished {st.mode} ({st.install_id}) is saved in {sdir}: finish it first with "
            "make install-resume, or rerun with --restart to start the upgrade over."
        )
        return 2
    if args.grants_done and not resuming:
        say(
            "--grants-done only continues a paused install whose grant files your admin has run: "
            "make install-resume ARGS=--grants-done"
        )
        return 2

    if runner is None:
        sdir.mkdir(parents=True, exist_ok=True)
        runner = SubprocessRunner(
            profile=a.workspace.profile, host=a.workspace.host, log_path=sdir / "install.log"
        )
    mode = "upgrade" if args.upgrade or args.add_module else (st.mode if resuming else "install")
    ctx = Ctx(
        a=a,
        cfg=cfg,
        root=paths.root,
        config_path=config_path,
        sdir=sdir,
        db=Databricks(runner, root=paths.root),
        st=st,
        out=say,
        now=now,
        ask=asker,
        interactive=interactive,
        run_grants=args.run_grants,
        grants_done=args.grants_done,
        allow_dev=args.allow_dev,
        mode=mode,
        config_text=config_text,
    )
    if args.add_module:
        ctx.facts["add_module"] = args.add_module

    # -- preflight ---------------------------------------------------------------------------------------
    say(
        f"GAIA {__version__} installer: {a.workspace.host}, {a.state_fq}, target {a.target}"
        + (" (resuming " + st.install_id + ")" if resuming else "")
    )
    say("\nPreflight (read-only; W9 lists tables through the warehouse, which may start it)")
    checks = run_preflight(ctx, skip=set(args.skip_check))
    if not a.admin_group and ctx.me.user:  # no admin group given: the person installing is the first admin
        try:
            ctx.cfg, ctx.config_text, _ = render_config(
                config_path,
                a,
                src=src,
                base_text=committed_template(paths.root, config_path),
                prev=prev,
                first_admin=ctx.me.user,
            )
        except AnswersError as e:
            say(f"Answers: {e}")
            return 2
    if resuming and a.target == "customer" and st.operator and ctx.me.user and st.operator != ctx.me.user:
        checks.append(
            Check(
                "R1",
                "Same operator",
                FAIL,
                f"{st.operator} started this install; you are {ctx.me.user}",
                "with -t customer the jobs run as the deployer: resume as the same user",
            )
        )
    say(render_table(checks))
    if failed(checks):
        say("\nPreflight failed: fix the FAIL rows above, then rerun. Nothing was changed.")
        return 1
    if ctx.facts.get("switch_upgrade") and ctx.mode == "install" and not resuming:
        ctx.mode = "upgrade"
        say(
            "\nGAIA is already installed in this schema: this run is an UPGRADE (settings in the app are kept)."
        )
    steps = plan(a, ctx.mode)

    # -- dry run -----------------------------------------------------------------------------------------
    if args.dry_run:
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "gaia.yaml.proposed").write_text(ctx.config_text)
        jp = ctx.job_principal
        preview = grant_script(
            ctx.cfg,
            jp,
            app_principal=ctx.app_principal or None,
            include_volume=False,
            tables=ctx.facts.get("tables", ()),
        )
        (sdir / "grants-1.preview.sql").write_text(
            "-- PREVIEW: the real file is written during the install, with the app's principal once it exists.\n"
            + preview
        )
        say(f"\nDry run ({ctx.mode}, -t {a.target}). Nothing was changed in the workspace or in gaia.yaml.")
        say(_answers_table(a))
        say("\nPlan:")
        say(
            "\n".join(
                f"  {i:>2}. {s.title}" + ("   << your Databricks admin" if s.admin else "")
                for i, s in enumerate(steps, 1)
            )
        )
        say(f"\nWrote {sdir / 'gaia.yaml.proposed'} and {sdir / 'grants-1.preview.sql'} for review.")
        if diff:
            say("\ngaia.yaml changes:\n" + diff)
        for n in notes:
            say(f"note: {n}")
        return 0

    # -- confirm -----------------------------------------------------------------------------------------
    if not resuming:
        say(f"\nAbout to {ctx.mode} GAIA ({a.target}):")
        say(_answers_table(a))
        say("\nSteps:")
        say(
            "\n".join(
                f"  {i:>2}. {s.title}" + ("   << your Databricks admin" if s.admin else "")
                for i, s in enumerate(steps, 1)
            )
        )
        if diff:
            say("\ngaia.yaml changes (the old file is kept in the state folder):\n" + diff)
        for n in notes:
            say(f"note: {n}")
        if not args.yes:
            if asker is None:
                say("No terminal to confirm in: rerun with --yes.")
                return 2
            if asker("Proceed? [y/N]", "").lower() not in ("y", "yes"):
                say("Stopped. Nothing was changed.")
                return 4
        st.new_run(ctx.mode, a.target, a.sha256(), ctx.me.user, now())
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "answers.yaml").write_text(
            "# Saved by tools/install.py; make upgrade reuses it. No secrets.\n"
            + yaml.safe_dump(a.dump(), sort_keys=False)
        )
    st.versions = _versions(runner, ctx)
    st.save()

    rc = execute(ctx, steps, report=lambda c: write_report(c, checks))
    if rc == 3:
        say(f"\nPAUSED for your Databricks admin (state saved in {sdir}).")
        say("When the admin has run the files above: make install-resume   (or tools/install.py --resume)")
    elif rc == 1:
        say(f"\nStopped at a failed step (state saved in {sdir}; log: {sdir / 'install.log'}).")
        say("Fix the cause, then: make install-resume   (finished steps are skipped)")
    else:
        st.save()
        say(summary(ctx))
    return rc
