"""``gaia`` command line, mainly for local runs and admins.

Examples (local demo):
  gaia --config demo/gaia.local.yaml --data-dir demo/data --state .gaia/state.db setup
  gaia ... discover && gaia ... profile && gaia ... infer
  gaia ... queue --role owner
  gaia ... approve <item_id> --as eng@x --groups data-engineers@crunchyfit.example
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gaia.domain import Actor

AS_HELP = "local adapter only: who is acting (recorded as unverified). On Databricks: the signed-in identity"
# Commands that record a person's decision: locally they need --as (D-110).
PERSON_CMDS = {
    "dq-import",
    "dq-incident",
    "map-create",
    "kpi-certify",
    "glossary-import",
    "approve",
    "reject",
    "bulk-approve",
    "audit-ack",
    "audit-drop-archive",
    "audit",
    "demo-prep",
}
# What an auditor may run: the audit tools and scores (D-144). Commands that print code, summaries or SQL can
# carry customer values (code lists, literals), so they are refused and logged like any change.
AUDITOR_CLI_OK = {"audit", "dq-scores"}


def _print(obj: Any) -> None:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gaia", description="GAIA: AI drafts, people approve.")
    ap.add_argument("--config", required=True)
    ap.add_argument("--data-dir", help="local adapter: folder made by demo/generate_demo_data.py")
    ap.add_argument("--state", default=".gaia/state.db", help="local adapter: SQLite state file")
    ap.add_argument("--catalog")
    ap.add_argument("--schema")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument(
        "module", nargs="?", default="core", choices=["core", "quality", "mapping", "semantics", "pipelines"]
    )
    sub.add_parser("discover")
    for name in ("profile", "infer"):
        p = sub.add_parser(name)
        p.add_argument("--force", action="store_true")
        p.add_argument("--asset", action="append")
    sub.add_parser("publish")
    sub.add_parser("drift")
    # Quality (spec 9)
    for name in ("dq-draft", "dq-run"):
        p = sub.add_parser(name)
        p.add_argument("--asset", action="append")
    sub.add_parser("dq-monitor")
    p = sub.add_parser("dq-check", help="run an asset's approved rules like a pipeline would")
    p.add_argument("asset")
    p.add_argument("--fail-on", default="error", choices=["error", "warn", "none"])
    p = sub.add_parser("dq-export")
    p.add_argument("asset")
    p.add_argument("--include-proposed", action="store_true")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    p = sub.add_parser("dq-import")
    p.add_argument("file")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p = sub.add_parser("dq-scores")
    p.add_argument("--asset")
    p = sub.add_parser("dq-incidents")
    p.add_argument("--status", default="open")
    p = sub.add_parser("dq-incident")
    p.add_argument("incident_id")
    p.add_argument("status", choices=["acknowledged", "resolved", "dismissed", "open"])
    p.add_argument("--reason", default="", help="why it is resolved or dismissed (required for those)")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    # Mapping (spec 10)
    p = sub.add_parser("map-create", help="create or update a mapping project from a target model YAML")
    p.add_argument("name")
    p.add_argument("--target", help="target model YAML (Appendix E.1)")
    p.add_argument("--from-table", help="load an existing catalog.schema.table: import its columns and key")
    p.add_argument("--source", action="append", required=True)
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    for name in ("map-propose", "map-codegen"):
        p = sub.add_parser(name)
        p.add_argument("--project", action="append")
    p = sub.add_parser("map-export", help="write a project's mapping document (spec 10.8 #16)")
    p.add_argument("project")
    p.add_argument("--xlsx", help="write the Excel workbook here")
    p.add_argument("--md", help="write markdown here (default: print it)")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    p = sub.add_parser("map-show")
    p.add_argument("project")
    p.add_argument("--code", action="store_true")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    # Semantics (spec 11)
    sub.add_parser("kpi-discover", help="find KPI variants in query history and metric views")
    p = sub.add_parser("kpi-show", help="KPI candidates, or one candidate's variants side by side")
    p.add_argument("candidate", nargs="?")
    p = sub.add_parser("kpi-certify", help="owner decision: certify one or more KPIs from a candidate")
    p.add_argument("candidate")
    p.add_argument(
        "--kpi",
        action="append",
        required=True,
        metavar="NAME=VARIANT|SQL",
        help="e.g. --kpi 'Gross revenue=v1' --kpi 'Net revenue=v2' (repeat to split)",
    )
    p.add_argument("--definition", action="append", default=[], metavar="NAME=TEXT")
    p.add_argument("--note")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    sub.add_parser("kpi-list", help="certified KPIs and where they are published")
    sub.add_parser("glossary", help="business terms: column meanings, KPIs, imported terms")
    p = sub.add_parser("glossary-import", help="import a glossary CSV (term, definition[, synonyms, owner])")
    p.add_argument("file")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p = sub.add_parser("grants", help="print the grant script for an admin (spec 13.1); runs nothing")
    p.add_argument("--principal", required=True, help="GAIA's service principal (application id)")
    p.add_argument("--app-principal", help="the review app's service principal")
    p.add_argument(
        "--inspect", action="store_true", help="governed mode: read SHOW GRANTS to list exact REVOKEs"
    )
    p = sub.add_parser("teardown", help="uninstall a module (tables kept unless --purge)")
    p.add_argument("module")
    p.add_argument("--purge", action="store_true", help="archive, then drop the module's tables (D-107)")
    p.add_argument("--reason", default="", help="with --purge: why (goes in the audit log)")
    p.add_argument("--confirm", default="", help='with --purge: "purge <module>"')
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    # Audit evidence (D-103, D-104, D-107)
    p = sub.add_parser("audit-verify", help="check the audit seals, platform history and archives, then seal")
    p.add_argument("--no-seal", action="store_true")
    p = sub.add_parser("audit-seal", help="seal audit rows older than audit.seal_lag_hours")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p = sub.add_parser("audit-ack", help="admin: accept one audit finding once its cause is known")
    p.add_argument("finding_id")
    p.add_argument("--reason", required=True)
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="", help="comma list; one of them must hold the admin role")
    p = sub.add_parser(
        "audit-drop-archive", help="delete a purge archive (only after 6 years, no legal hold)"
    )
    p.add_argument("name")
    p.add_argument("--reason", required=True)
    p.add_argument("--confirm", default="", help='"drop <name>"')
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p = sub.add_parser(
        "audit", help="auditors and admins: export the audit log, build an evidence pack, archive"
    )
    asub = p.add_subparsers(dest="audit_cmd", required=True)
    from gaia.services.audit_view import SOURCES

    x = asub.add_parser(
        "export", help="audit log rows (no data values) plus a manifest with each file's sha256"
    )
    x.add_argument("--source", default="all", choices=[*SOURCES, "integrity", "all"])
    x.add_argument("--since", help="first UTC day (YYYY-MM-DD)")
    x.add_argument("--until", help="last UTC day (YYYY-MM-DD), inclusive")
    x.add_argument("--actor", dest="actor_filter", default="", help="person (contains, any case)")
    x.add_argument("--action", default="", help="action, or a prefix ending in * (platform:*)")
    x.add_argument("--item", default="", help="TYPE:ID or ID")
    x.add_argument("--channel", default="")
    x.add_argument("--module", default="")
    x.add_argument("--outcome", default="")
    x.add_argument("--format", dest="fmt", default="jsonl", choices=["csv", "json", "jsonl"])
    x.add_argument("--out", required=True, help="folder to write the files and manifest.json into")
    x.add_argument("--as", dest="actor_as", default="", help=AS_HELP)
    x.add_argument("--groups", default="")
    x = asub.add_parser("pack", help="one item's evidence pack (zip, no data values)")
    x.add_argument("item_type")
    x.add_argument("item_id")
    x.add_argument("--out", help="zip file to write (default: the pack's own name in this folder)")
    x.add_argument("--as", dest="actor_as", default="", help=AS_HELP)
    x.add_argument("--groups", default="")
    x = asub.add_parser("archive", help="admin: run the daily archive now")
    x.add_argument("--as", dest="actor_as", default="", help=AS_HELP)
    x.add_argument("--groups", default="")
    x = asub.add_parser("archive-verify", help="check an archive manifest (or archive folder) and its files")
    x.add_argument("path")
    x.add_argument("--as", dest="actor_as", default="", help=AS_HELP)
    x.add_argument("--groups", default="")
    p = sub.add_parser("dq-export-dqx", help="approved rules as Databricks Labs DQX checks (YAML)")
    p.add_argument("asset")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    # Dev and demo only (D-153): never on a customer install
    p = sub.add_parser(
        "demo-prep", help="DEV ONLY: the day-before demo prep (DEMO_SCRIPT 2.3/2.4) as stand-ins"
    )
    p.add_argument("--confirm", default="", help="must be prep-demo")
    p.add_argument("--demo-catalog", default="gaia_demo")
    for k in ("only", "skip", "retry"):
        p.add_argument(f"--{k}", default="", help="step names, separated by + or ,")
    p.add_argument("--from-step", default="")
    p.add_argument("--engineer", default="", help="grant engineer to the presenter's helper login")
    p.add_argument("--auditor", default="", help="grant auditor to the presenter's helper login")
    p.add_argument("--audit-jobs", action="store_true", help="also run audit verify and archive")
    p.add_argument("--release-stand-ins", action="store_true", help="revoke the stand-in roles at the end")
    p.add_argument("--job-timeout-minutes", default="120")
    p.add_argument("--as", dest="actor", default="", help=AS_HELP)
    p.add_argument("--groups", default="")
    p = sub.add_parser("demo-mark-dev", help="DEV ONLY, local adapter: mark GAIA's state as dev (D-108)")
    p.add_argument("--confirm", default="", help="must be mark-dev")
    p = sub.add_parser("app", help="run the review app locally (Streamlit) against this config")
    p.add_argument("--port", default="8501")
    q = sub.add_parser("queue")
    q.add_argument("--role")
    q.add_argument("--module")
    q.add_argument("--min-confidence", type=float)
    for name in ("approve", "reject", "bulk-approve"):
        p = sub.add_parser(name)
        p.add_argument("item_ids", nargs="+")
        p.add_argument("--type", default="column_meaning")
        p.add_argument("--as", dest="actor", default="", help=AS_HELP)
        p.add_argument("--groups", default="")
        if name == "approve":
            p.add_argument("--note")
            p.add_argument(
                "--set", action="append", default=[], help="field=value edit, e.g. business_name=Order Date"
            )
        if name == "reject":
            p.add_argument("--reason", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "grants" and not args.inspect:
        from gaia.adapters.databricks.grants import grant_script
        from gaia.domain.config import load_config

        text = grant_script(load_config(args.config), args.principal, app_principal=args.app_principal)
        print(text, end="")
        _log_grants_best_effort(args, text)
        return 0
    if args.cmd == "app":
        return _run_app(args)
    if args.cmd == "demo-prep" and args.confirm != "prep-demo":  # before anything is read (D-153)
        print("DEV ONLY: the scripted demo prep acts as stand-in users. Run it with --confirm prep-demo.")
        return 2
    if args.cmd == "demo-mark-dev" and args.confirm != "mark-dev":
        print("DEV ONLY: marks GAIA's local state as a dev schema. Run it with --confirm mark-dev.")
        return 2
    if args.state and args.state != ":memory:":
        Path(args.state).parent.mkdir(parents=True, exist_ok=True)
    from gaia.factory import build_from_args
    from gaia.jobs import core as jobs

    g = build_from_args(args)
    from gaia.domain import audit_context
    from gaia.services import access, app_logs, identity

    app_logs.configure(g, process="cli")
    if hasattr(args, "actor_as"):
        args.actor = args.actor_as
    rid = audit_context.new_id()
    with audit_context.bind(channel="cli", request_id=rid, correlation_id=rid):
        try:
            ident = identity.cli_identity(
                g,
                getattr(args, "actor", ""),
                getattr(args, "groups", ""),
                needs_person=args.cmd in PERSON_CMDS,
            )
        except access.PermissionDenied as e:
            print(f"Not allowed: {e}", file=sys.stderr)
            return 2
        if hasattr(args, "actor"):
            args.actor = ident.actor.name
        if hasattr(args, "groups"):
            args.groups = ",".join(ident.actor.groups)
        g.extras["job_parameters"] = jobs.job_parameters(args)
        held = _roles(g, ident.actor)
        with audit_context.bind(auth_method=ident.auth_method, principal=ident.actor.name, roles=held):
            try:
                if held and "auditor" in held and args.cmd not in AUDITOR_CLI_OK:
                    raise access.deny(
                        g.store,
                        ident.actor,
                        action=args.cmd,
                        required="a role other than auditor",
                        message="Auditors have read-only access: this command changes data or prints values.",
                        entity_type="cli",
                        entity_id=args.cmd,
                    )
                return _dispatch(g, args, ident.actor)
            except PermissionError as e:
                if not access.is_refusal(e):  # a file the process can't write, not a role refusal
                    raise
                access.note_unaudited(g.store, ident.actor, e, action=args.cmd)
                print(f"Not allowed: {e}", file=sys.stderr)
                return 3


def _log_grants_best_effort(args: argparse.Namespace, text: str) -> None:
    """The plain ``gaia grants`` runs before GAIA's state may exist: log the export if it can (D-124)."""
    from gaia.domain import audit_context, load_config
    from gaia.services import access_log, identity

    try:
        cfg = load_config(args.config)
        if cfg.adapter == "local" and not (args.state and Path(args.state).exists()):
            raise FileNotFoundError(args.state)
        from gaia.factory import build_from_args

        g = build_from_args(args)
        rid = audit_context.new_id()
        with audit_context.bind(channel="cli", request_id=rid, correlation_id=rid):
            ident = identity.cli_identity(g, "", "", needs_person=False)
            with audit_context.bind(auth_method=ident.auth_method, principal=ident.actor.name):
                if not g.store.table_exists(access_log.EXPORT_LOG):
                    raise FileNotFoundError(access_log.EXPORT_LOG)
                access_log.record_export(
                    g.store,
                    ident.actor,
                    what="grant_script",
                    fmt="sql",
                    file_name="(stdout)",
                    content=text,
                    items_=[{"type": "config", "principal": args.principal}],
                    includes_values=False,
                    destination="stdout",
                    strict=False,
                )
    except Exception:
        print("note: this export is not logged: no GAIA state yet.", file=sys.stderr)


def _require_values(g: Any, actor: Actor, assets: list[str | None], entity_type: str, entity_id: str) -> None:
    """Files that carry customer values need data_viewer, engineer, owner or admin (D-125)."""
    from gaia.services import access
    from gaia.services.review import ReviewService

    rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
    for a in assets or [None]:
        if not access.can_view_values(rv.roles_for(actor, a)):
            raise access.deny(
                g.store,
                actor,
                action="export_values",
                required=access.VALUES_REQUIRED,
                message=f"this export holds values from {a or 'customer tables'}: it needs the "
                f"{access.VALUES_REQUIRED} role (locally: --as and --groups)",
                entity_type=entity_type,
                entity_id=entity_id,
            )


def _emit(
    g: Any,
    actor: Actor,
    content: bytes | str,
    *,
    what: str,
    fmt: str,
    items_: list[dict[str, Any]],
    includes_values: bool,
    path: str | None = None,
) -> None:
    """Write ``content`` to ``path`` (or stdout) and log it with the sha256 of exactly those bytes (D-124)."""
    from gaia.services import access_log

    data, _ = access_log.fingerprint(content)
    access_log.record_export(
        g.store,
        actor,
        what=what,
        fmt=fmt,
        file_name=Path(path).name if path else "(stdout)",
        content=data,
        items_=items_,
        includes_values=includes_values,
        destination=f"file:{path}" if path else "stdout",
    )
    if path:
        Path(path).write_bytes(data)
    else:
        sys.stdout.write(data.decode("utf-8"))
        sys.stdout.flush()


def _rule_items(g: Any, asset: str, include_proposed: bool) -> list[dict[str, Any]]:
    from gaia.services.quality.rules import runnable_rules

    rows = (
        g.store.select("gaia_dq_rules", {"asset_id": asset, "is_current": True})
        if include_proposed
        else runnable_rules(g.store, asset)
    )
    return [{"type": "dq_rule", "id": r["rule_id"], "version": r.get("version")} for r in rows]


def _roles(g: Any, actor: Actor) -> list[str] | None:
    if not g.store.table_exists("gaia_roles"):
        return None
    from gaia.services.review import ReviewService

    return sorted(r.value for r in ReviewService(g.store).roles_for(actor, None))


def _demo(g: Any, args: argparse.Namespace, actor: Actor) -> int:
    """Dev and demo only (D-153)."""
    from gaia.demo import prep
    from gaia.demo.load import DEV_PROPERTY, DEV_VALUE
    from gaia.domain import audit_context

    if args.cmd == "demo-mark-dev":
        if g.cfg.adapter != "local":
            print("demo-mark-dev works only with the local adapter; on Databricks the demo loader marks it.")
            return 2
        key = f"{g.cfg.state.catalog}.{g.cfg.state.schema_}"
        g.extras["platform"].set_tag(key, DEV_PROPERTY, DEV_VALUE, actor=actor.name)
        print(f"{key} marked {DEV_PROPERTY}={DEV_VALUE}")
        return 0
    a = argparse.Namespace(**vars(args), prep_admin="", prep_engineer="")
    a.audit_jobs, a.release_stand_ins = str(args.audit_jobs), str(args.release_stand_ins)
    opts = prep.options_from(a, args.confirm)
    opts.bootstrap, opts.bootstrap_auth = actor, audit_context.current().auth_method or ""
    if g.cfg.adapter == "databricks":
        markers: Any = prep.DatabricksMarkers(g)
        runner: Any = prep.DatabricksJobs(g, g.runtime, timeout_s=opts.job_timeout_s)
    else:
        markers, runner = prep.LocalMarkers(g), prep.InProcessJobs(g)
    return prep.execute(g, opts, markers, runner)


def _dispatch(g: Any, args: argparse.Namespace, actor: Actor) -> int:
    from gaia.jobs import core as jobs
    from gaia.services.publish import auto_publish_hook
    from gaia.services.review import ReviewService

    if args.cmd in ("demo-prep", "demo-mark-dev"):
        return _demo(g, args, actor)
    if args.cmd == "setup":
        _print(jobs.job_setup(g, args.module))
    elif args.cmd == "discover":
        _print(jobs.job_discover(g))
    elif args.cmd == "profile":
        _print(jobs.job_profile(g, force=args.force, assets=args.asset))
    elif args.cmd == "infer":
        _print(jobs.job_infer(g, force=args.force, assets=args.asset))
    elif args.cmd == "publish":
        _print(jobs.job_publish(g))
    elif args.cmd == "drift":
        _print(jobs.job_drift(g))
    elif args.cmd == "teardown":
        return _teardown(g, args)
    elif args.cmd == "audit":
        return _audit_tools(g, args, actor)
    elif args.cmd.startswith("audit-"):
        return _audit(g, args)
    elif args.cmd == "grants":
        return _grants_inspect(g, args, actor)
    elif args.cmd == "dq-export-dqx":
        from gaia.services.quality.dqx import export_dqx

        _require_values(g, actor, [args.asset], "asset", args.asset)
        _emit(
            g,
            actor,
            export_dqx(g, args.asset),
            what="dqx_checks",
            fmt="yaml",
            items_=_rule_items(g, args.asset, False),
            includes_values=True,
        )
    elif args.cmd.startswith("dq-"):
        return _quality(g, args, actor)
    elif args.cmd.startswith("map-"):
        return _mapping(g, args, actor)
    elif args.cmd.startswith(("kpi-", "glossary")):
        return _semantics(g, args)
    else:
        rv = ReviewService(
            g.store,
            bulk_min_confidence=g.cfg.review.bulk_approve_min_confidence,
            on_approved=auto_publish_hook(g),
            domains=lambda: g.cfg.ownership.domains,
        )
        if args.cmd == "queue":
            rows = rv.queue(module=args.module, role=args.role, min_confidence=args.min_confidence)
            for r in rows:
                print(
                    f"{r['item_id']}  {r['confidence']:.2f}  {r['status']:<11} {r['assigned_role']:<8} "
                    f"{r['asset']}.{r['title']}  {r['summary']}"
                )
            print(f"{len(rows)} item(s)", file=sys.stderr)
            return 0
        if args.cmd == "approve":
            edits = dict(kv.split("=", 1) for kv in args.set) or None
            for iid in args.item_ids:
                rv.approve(args.type, iid, actor, note=args.note, edits=edits)
                _print({"item_id": iid, "status": rv.get(args.type, iid)["status"]})
        elif args.cmd == "reject":
            for iid in args.item_ids:
                rv.reject(args.type, iid, actor, reason=args.reason)
                _print({"item_id": iid, "status": rv.get(args.type, iid)["status"]})
        elif args.cmd == "bulk-approve":
            _print(rv.bulk_approve(args.type, args.item_ids, actor))
    return 0


def _teardown(g: Any, args: argparse.Namespace) -> int:
    from gaia.jobs import core as jobs
    from gaia.services.retention import LegalHoldError

    if args.purge:
        if not args.reason.strip():
            raise SystemExit(
                "gaia teardown --purge needs --reason: say why the tables are being deleted. It goes in the audit log."
            )
        if args.confirm.strip().lower() != f"purge {args.module}":
            raise SystemExit(f'gaia teardown --purge needs --confirm "purge {args.module}" to go ahead.')
    actor = args.actor  # the identity: the signed-in one on Databricks, --as locally (D-110)
    try:
        _print(jobs.job_teardown(g, args.module, purge=args.purge, reason=args.reason, requested_by=actor))
    except LegalHoldError as e:
        print(str(e), file=sys.stderr)
        return 2
    return 0


def _audit(g: Any, args: argparse.Namespace) -> int:
    from datetime import timedelta

    from gaia.jobs import core as jobs
    from gaia.services import audit_chain, retention

    a = g.cfg.audit
    lag = timedelta(hours=a.seal_lag_hours)
    if args.cmd == "audit-verify":
        try:
            _print(jobs.job_audit_verify(g, seal=not args.no_seal))
        except audit_chain.AuditVerifyFailed as e:
            print(e.result.summary(), file=sys.stderr)
            _print([f for f in e.result.findings if not f.acknowledged])
            return 1
    elif args.cmd == "audit-seal":
        actor = args.actor or g.runtime.current_principal()
        _print(audit_chain.seal(g.store, actor=actor, lag=lag, anchor_path=a.anchor_path))
    elif args.cmd == "audit-ack":
        who = Actor(name=args.actor, groups=[x for x in args.groups.split(",") if x])
        try:
            f = audit_chain.acknowledge(
                g.store,
                args.finding_id,
                actor=who,
                reason=args.reason,
                lag=lag,
                admin_group=a.admin_group,
                anchor_path=a.anchor_path,
                checks=jobs.audit_checks(g),
                run_timeout=timedelta(hours=a.run_timeout_hours),
                reconcile_since=a.reconcile_since,
            )
        except (ValueError, PermissionError) as e:
            raise SystemExit(str(e)) from e
        _print(f)
    elif args.cmd == "audit-drop-archive":
        if args.confirm.strip() != f"drop {args.name}":
            raise SystemExit(f'gaia audit-drop-archive needs --confirm "drop {args.name}" to go ahead.')
        try:
            retention.drop_archive(g, args.name, actor=args.actor, reason=args.reason)
        except ValueError as e:
            raise SystemExit(str(e)) from e
        _print({"dropped": args.name})
    return 0


def _require_auditor(g: Any, actor: Actor, *, action: str, entity_id: str, admin_only: bool = False) -> None:
    """The audit tools need the auditor or admin role (``archive``: admin)."""
    from gaia.domain.enums import Role
    from gaia.services import access
    from gaia.services.review import ReviewService

    held = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains).roles_for(actor, None)
    need = {Role.ADMIN} if admin_only else {Role.AUDITOR, Role.ADMIN}
    if not held & need:
        raise access.deny(
            g.store,
            actor,
            action=action,
            required="admin" if admin_only else "auditor or admin",
            message=f"{actor.name} can't run gaia audit {entity_id or action}: it needs the "
            + ("admin role" if admin_only else "auditor or admin role")
            + " (locally: --as and --groups)",
            entity_type="audit",
            entity_id=entity_id,
        )


def _audit_filters(args: argparse.Namespace) -> Any:
    from gaia.services.audit_view import AuditFilters

    item_type, _, item_id = args.item.rpartition(":") if ":" in args.item else ("", "", args.item)
    try:
        return AuditFilters.from_dict(
            {
                "since": args.since,
                "until": args.until,
                "actor": args.actor_filter,
                "action": args.action,
                "item_type": item_type,
                "item_id": item_id,
                "channel": args.channel,
                "module": args.module,
                "outcome": args.outcome,
            }
        )
    except ValueError as e:
        raise SystemExit(str(e)) from e


def _audit_tools(g: Any, args: argparse.Namespace, actor: Actor) -> int:
    """``gaia audit export|pack|archive|archive-verify`` (D-146, D-147, D-151)."""
    from gaia.domain import audit_context, evidence
    from gaia.services import audit_view

    cmd = args.audit_cmd
    ctx = audit_context.current()
    if cmd == "export":
        _require_auditor(g, actor, action="audit_export", entity_id=args.source)
        f = _audit_filters(args)
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        sources = [*audit_view.SOURCES, "integrity"] if args.source == "all" else [args.source]
        files: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for src in sources:
            fmt = "json" if src == "integrity" else args.fmt
            if src == "integrity":
                data = audit_view.to_json(audit_view.integrity(g.store, g))
                n = 1
                table = "(several)"
            else:
                rows = audit_view.rows_all(g.store, src, f)
                data = audit_view.SERIALIZERS[fmt](rows)
                n = len(rows)
                table = audit_view.SOURCES[src].table
            name = f"gaia_audit_{src}.{fmt}"
            _emit(
                g,
                actor,
                data,
                what=f"audit_export:{src}",
                fmt=fmt,
                items_=[{"type": "audit_query", "source": src, "filters": f.to_dict(), "rows": n}],
                includes_values=False,
                path=str(out / name),
            )
            counts[src] = n
            files.append(
                {
                    "file": name,
                    "source": src,
                    "table": table,
                    "format": fmt,
                    "rows": n,
                    "sha256": evidence.sha256(data),
                    "size_bytes": len(data),
                }
            )
        principal = ""
        try:
            principal = str(g.runtime.current_principal())
        except Exception:
            principal = ""
        manifest = {
            "format": "gaia-audit-export/1",
            "generated_at": evidence.canonical_time(datetime.now(UTC)),
            "generated_by": {
                "actor": actor.name,
                "auth_method": ctx.auth_method,
                "channel": "cli",
                "principal": principal,
            },
            "request_id": ctx.request_id,
            "correlation_id": ctx.correlation_id,
            "store": f"{g.cfg.state.catalog}.{g.cfg.state.schema_}",
            "filters": f.to_dict(),
            "values_included": False,
            "files": files,
        }
        mdata = json.dumps(manifest, sort_keys=True, indent=2, default=str).encode("utf-8")
        _emit(
            g,
            actor,
            mdata,
            what="audit_export_manifest",
            fmt="json",
            items_=[{"type": "audit_query", "files": [x["file"] for x in files], "filters": f.to_dict()}],
            includes_values=False,
            path=str(out / "manifest.json"),
        )
        _print(
            {
                "out": str(out),
                "manifest": str(out / "manifest.json"),
                "manifest_sha256": evidence.sha256(mdata),
                "files": len(files),
                "rows": counts,
            }
        )
    elif cmd == "pack":
        from gaia.services import evidence_pack

        _require_auditor(g, actor, action="audit_pack", entity_id=f"{args.item_type}:{args.item_id}")
        try:
            res = evidence_pack.build(g, args.item_type, args.item_id, actor=actor.name)
        except KeyError as e:
            raise SystemExit(str(e).strip("'\"")) from e
        path = args.out or res.file_name
        _emit(
            g,
            actor,
            res.data,
            what="evidence_pack",
            fmt="zip",
            items_=[
                {
                    "type": args.item_type,
                    "id": args.item_id,
                    "version": res.manifest["item"]["current_version"],
                }
            ],
            includes_values=False,
            path=path,
        )
        summary = res.manifest["row_hash_summary"]
        _print(
            {
                "file": path,
                "sha256": res.sha256,
                "manifest_sha256": res.manifest_sha256,
                "files": len(res.manifest["files"]),
                "rows_ok": summary["ok"],
                "rows_mismatched": summary["mismatched"],
                "omitted": res.manifest["omitted"],
            }
        )
    elif cmd == "archive":
        from gaia.jobs import core as jobs

        _require_auditor(g, actor, action="audit_archive", entity_id="archive", admin_only=True)
        _print(jobs.job_audit_archive(g))
    elif cmd == "archive-verify":
        from gaia.services import archive

        _require_auditor(g, actor, action="audit_archive_verify", entity_id=str(args.path))
        checked = archive.verify_archive(args.path, g.store)
        _print(checked)
        return 0 if checked["ok"] else 1
    return 0


def _semantics(g: Any, args: argparse.Namespace) -> int:
    from gaia.jobs import semantics as sjobs
    from gaia.services import items
    from gaia.services.publish import auto_publish_hook
    from gaia.services.review import ReviewService
    from gaia.services.semantics.decide import KPIChoice, certify
    from gaia.services.semantics.glossary import GLOSSARY_VIEW, import_glossary

    if args.cmd == "kpi-discover":
        _print(sjobs.job_discover(g))
    elif args.cmd == "kpi-show" and not args.candidate:
        for c in g.store.select("gaia_kpi_candidates", {"is_current": True}, order_by="candidate_id"):
            print(f"{c['candidate_id']:<40} {c['status']:<11} {c['kpi_name']}: {c['diff_summary'] or ''}")
    elif args.cmd == "kpi-show":
        c = items.get_current(g.store, "kpi_candidate", args.candidate)
        if c is None:
            raise SystemExit(f"no KPI candidate {args.candidate}")
        print(f"{c['kpi_name']} on {c['source_asset']} ({c['status']}, owner {c['assigned_to']})")
        print(f"  differences: {c['diff_summary']}")
        print(f"  proposed:    {c['proposed_definition']}  [{c['proposed_sql']}]")
        print(f"  recommended: {c['recommended_variant']}: {c['rationale']}")
        for v in items.loads(c["variants_json"], []):
            print(
                f"  {v['variant_id']:<4} {v['usage_count']:>4} uses  {v['sql']}"
                f"{'  by ' + v['time_column'] if v.get('time_column') else ''}  names {', '.join(v['names'])}"
            )
    elif args.cmd == "kpi-certify":
        defs = dict(d.split("=", 1) for d in args.definition)
        choices = []
        for spec in args.kpi:
            name, _, how = spec.partition("=")
            is_variant = bool(re.fullmatch(r"v\d+", how.strip()))
            choices.append(
                KPIChoice(
                    name=name.strip(),
                    variant=how.strip() if is_variant else None,
                    expression_sql=None if is_variant or not how.strip() else how.strip(),
                    definition=defs.get(name.strip()),
                )
            )
        rv = ReviewService(g.store, on_approved=auto_publish_hook(g), domains=lambda: g.cfg.ownership.domains)
        actor = Actor(name=args.actor, groups=[x for x in args.groups.split(",") if x])
        rows = certify(g, rv, args.candidate, actor, choices, note=args.note)
        _print(
            [
                {k: r.get(k) for k in ("kpi_id", "name", "status", "expression_sql", "publish_error")}
                for r in rows
            ]
        )
    elif args.cmd == "kpi-list":
        for k in g.store.select("gaia_kpis", {"is_current": True}, order_by="kpi_id"):
            print(
                f"{k['kpi_id']:<44} {k['status']:<10} {k['expression_sql']}  owner {k['owner']}"
                + (f"  ERROR {k['publish_error']}" if k.get("publish_error") else "")
            )
    elif args.cmd == "glossary":
        for r in g.store.select(GLOSSARY_VIEW, order_by="term"):
            print(f"{r['term']:<28} {r['kind']:<8} {r['used_in'] or '':<40} {r['definition'] or ''}")
    elif args.cmd == "glossary-import":
        _print({"imported": import_glossary(g, Path(args.file).read_text(), actor=args.actor)})
    return 0


def _mapping(g: Any, args: argparse.Namespace, actor: Actor | None = None) -> int:
    from gaia.jobs import mapping as mjobs
    from gaia.services.mapping.project import create_project, load_project

    if args.cmd == "map-create":
        from gaia.services.mapping.target import import_target

        if bool(args.target) == bool(args.from_table):
            raise SystemExit("map-create needs exactly one of --target or --from-table")
        text = Path(args.target).read_text() if args.target else import_target(g, args.from_table)
        p = create_project(g, args.name, text, args.source, args.actor)
        _print({"project_id": p.project_id, "target": p.entity, "sources": p.sources})
    elif args.cmd == "map-propose":
        _print(mjobs.job_propose(g, projects=args.project))
    elif args.cmd == "map-codegen":
        _print(mjobs.job_codegen(g, projects=args.project))
    elif args.cmd == "map-export":
        from gaia.services.mapping.export import document, document_items, to_markdown, to_xlsx

        who = actor or Actor(name=args.actor or "")
        p = load_project(g, args.project)
        _require_values(g, who, list(p.sources), "map_project", p.project_id)
        doc = document(g, args.project)
        its = document_items(g, args.project)
        kw: dict[str, Any] = {"what": "mapping_document", "items_": its, "includes_values": True}
        if args.xlsx:
            _emit(g, who, to_xlsx(doc), fmt="xlsx", path=args.xlsx, **kw)
        if args.md:
            _emit(g, who, to_markdown(doc), fmt="md", path=args.md, **kw)
        elif not args.xlsx:
            _emit(g, who, to_markdown(doc) + "\n", fmt="md", **kw)
    elif args.cmd == "map-show":
        p = load_project(g, args.project)
        print(f"{p.name}: target {p.entity} from {', '.join(p.sources)}")
        for j in g.store.select("gaia_map_joins", {"project_id": p.project_id, "is_current": True}):
            print(
                f"  join  {j['status']:<11} {j['join_type']} {j['condition_sql']}  match {j['expected_match_rate']:.1%}"
            )
        for m in g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True}):
            print(
                f"  map   {m['status']:<11} {m['confidence']:.2f} {m['target_column']:<16} <- "
                f"{m['transform_type'] or '-'}: {m['transform_expr'] or ''}"
            )
        for a in g.store.select("gaia_map_artifacts", {"project_id": p.project_id, "is_current": True}):
            print(
                f"  code  {a['status']:<11} validation {a['validation_status']} -> {a['target_object']} ({a['write_mode']})"
            )
            if args.code:  # generated code embeds code lists (CODE_MAP CASE): an export of values
                who = actor or Actor(name=args.actor or "")
                _require_values(g, who, list(p.sources), "map_artifact", str(a["artifact_id"]))
                _emit(
                    g,
                    who,
                    str(a["code"]) + "\n",
                    what="map_code",
                    fmt="sql",
                    items_=[{"type": "map_artifact", "id": a["artifact_id"], "version": a.get("version")}],
                    includes_values=True,
                )
    return 0


def _quality(g: Any, args: argparse.Namespace, actor: Actor | None = None) -> int:
    from gaia.jobs import quality as qjobs
    from gaia.services.quality import drafting
    from gaia.services.quality.monitor import set_incident_status
    from gaia.services.quality.run import DQCheckFailed, check

    if args.cmd == "dq-draft":
        _print(qjobs.job_draft(g, assets=args.asset))
    elif args.cmd == "dq-run":
        _print(qjobs.job_run(g, assets=args.asset))
    elif args.cmd == "dq-monitor":
        _print(qjobs.job_monitor(g))
    elif args.cmd == "dq-check":
        try:
            report = check(g, args.asset, fail_on=None if args.fail_on == "none" else args.fail_on)
        except DQCheckFailed as e:
            print(e.report.summary())
            return 2
        print(report.summary())
    elif args.cmd == "dq-export":
        who = actor or Actor(name=args.actor or "")
        _require_values(g, who, [args.asset], "asset", args.asset)
        _emit(
            g,
            who,
            drafting.export_yaml(g, args.asset, include_proposed=args.include_proposed),
            what="dq_rules",
            fmt="yaml",
            items_=_rule_items(g, args.asset, args.include_proposed),
            includes_values=True,
        )
    elif args.cmd == "dq-import":
        _print(drafting.import_yaml(g, Path(args.file).read_text(), args.actor))
    elif args.cmd == "dq-scores":
        where = {"asset_id": args.asset} if args.asset else {}
        for r in g.store.select("gaia_dq_scores", where, order_by="scored_at"):
            dims = " ".join(
                f"{k}={r[k]:.3f}" if r[k] is not None else f"{k}=-"
                for k in ("completeness", "validity", "uniqueness", "consistency", "timeliness", "overall")
            )
            print(f"{str(r['scored_at'])[:19]}  {r['asset_id']:<28} {dims}")
    elif args.cmd == "dq-incidents":
        for r in g.store.select("gaia_dq_incidents", {"status": args.status}, order_by="opened_at"):
            print(
                f"{r['incident_id']}  {r['asset_id']}  {r['kind']}\n  {r['summary']}\n  -> {r['suggested_action']}"
            )
    elif args.cmd == "dq-incident":
        set_incident_status(g, args.incident_id, args.status, args.actor, args.reason)
        _print({"incident_id": args.incident_id, "status": args.status})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def _grants_inspect(g: Any, args: argparse.Namespace, actor: Actor | None = None) -> int:
    """Governed mode with live grants: SHOW GRANTS on each in-scope schema or catalog (Databricks only)."""
    from gaia.adapters.databricks.grants import grant_script, scope_targets
    from gaia.adapters.databricks.sql import quote_name

    runner = g.extras.get("runner")
    if runner is None:
        raise SystemExit("--inspect needs the databricks adapter")
    catalogs, schemas = scope_targets(g.cfg)
    current: dict[str, list[tuple[str, str]]] = {}
    for cat in catalogs:
        rows = runner.query(f"SHOW GRANTS ON CATALOG {quote_name(cat)}")
        current[f"{cat}.*"] = [
            (r.get("Principal") or r.get("principal"), r.get("ActionType") or r.get("action_type"))
            for r in rows
        ]
    for cat, sch in schemas:
        rows = runner.query(f"SHOW GRANTS ON SCHEMA {quote_name(cat, sch)}")
        current[f"{cat}.{sch}"] = [
            (r.get("Principal") or r.get("principal"), r.get("ActionType") or r.get("action_type"))
            for r in rows
        ]
    state_rows = runner.query(f"SHOW GRANTS ON SCHEMA {quote_name(g.cfg.state.catalog, g.cfg.state.schema_)}")
    state_grants = [
        (r.get("Principal") or r.get("principal"), r.get("ActionType") or r.get("action_type"))
        for r in state_rows
    ]
    from gaia.services import access_log
    from gaia.services.pipelines.governance import quarantine_tables

    try:
        quarantine = quarantine_tables(g) if g.store.table_exists("gaia_pipelines") else []
    except Exception:
        quarantine = []
    text = grant_script(
        g.cfg,
        args.principal,
        app_principal=args.app_principal,
        current_grants=current,
        quarantine=quarantine,
        state_grants=state_grants,
    )
    print(text, end="")
    access_log.record_export(
        g.store,
        actor or g.runtime.current_principal(),
        what="grant_script",
        fmt="sql",
        file_name="(stdout)",
        content=text,
        items_=[{"type": "config", "principal": args.principal}],
        includes_values=False,
        destination="stdout",
        strict=False,
    )
    return 0


def _run_app(args: argparse.Namespace) -> int:
    """``streamlit run`` the review app with this CLI's config and local paths."""
    import os
    import subprocess
    from importlib.util import find_spec

    from gaia.domain import load_config
    from gaia.ui.theme import env as theme_env

    if (
        load_config(args.config).adapter != "local"
    ):  # D-110: off Databricks Apps, sign-in headers are forgeable
        print(
            "Not allowed: `gaia app` runs the local demo only. On Databricks, deploy the app bundle and open it "
            "through its Databricks App URL.",
            file=sys.stderr,
        )
        return 2
    env = dict(os.environ, **theme_env(), GAIA_CONFIG=str(Path(args.config).resolve()))
    if args.data_dir:
        env["GAIA_DATA_DIR"] = str(Path(args.data_dir).resolve())
    if args.state:
        env["GAIA_STATE"] = str(Path(args.state).resolve())
    spec = find_spec("gaia.ui.app")  # the file path only: importing gaia.ui.app would run the app
    assert spec is not None and spec.origin
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        spec.origin,
        "--server.port",
        args.port,
    ]
    return subprocess.call(cmd, env=env)
