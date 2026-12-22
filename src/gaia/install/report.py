"""The install report (markdown, in the state folder) and the final console summary.

Built only from whitelisted fields (answers hold no secrets), then scrubbed.
"""

from __future__ import annotations

from typing import Any

from gaia.install.context import Ctx
from gaia.install.preflight import Check, table_markdown
from gaia.install.runner import scrub
from gaia.install.state import utc_stamp
from gaia.install.steps import APP_TODO, Outcome, manual_todos

NEXT_STEPS = [
    "**Settings → Modules**: turn on Quality, Mapping, KPIs, Pipelines and Governance as you need them.",
    "**Settings**: check scope, models and budgets, then **Test connection** on the model endpoints.",
    "**Settings → People → Roles**: add your engineers and table owners (a reason is required).",
    "**Settings → Schedules & alerts → Alerts**: **Set value…** stores a webhook URL in the secret scope; Gaia keeps only the reference.",
    "**Run → Find and describe tables**: the first discovery (it also runs nightly at 02:30 UTC).",
    "**To review**: engineers approve confident drafts; owners answer their own.",
]


def _flatten(d: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for k, v in d.items():
        if isinstance(v, dict):
            out += _flatten(v, f"{prefix}{k}.")
        else:
            out.append((f"{prefix}{k}", ", ".join(map(str, v)) if isinstance(v, list) else str(v)))
    return out


def open_todos(ctx: Ctx) -> list[str]:
    todos = []
    for g in ctx.st.grant_files:
        if g.get("ran_by") == "admin (to do)":
            todos.append(
                f"Admin: run `{g['path']}` (archive volume grants; the audit admins read the archive)."
            )
    sec = ctx.st.steps.get("secrets.scope") or {}
    if str(sec.get("detail", "")).startswith("admin to-do"):
        todos.append(
            f"Workspace admin: run `{ctx.sdir / 'secrets-scope.sh'}` (GAIA's secret scope and its ACLs)."
        )
    todos += manual_todos(ctx)
    if not ctx.a.privacy.data_viewer_group:
        todos.append(
            "Name a data viewer group (privacy.data_viewer_group) for GAIA's PHI copies, then rerun the grants."
        )
    return todos


def app_todos(ctx: Ctx) -> list[str]:
    """Setup runs that didn't finish during the install: each is finished in the app."""
    return [
        f"{name}: {s.get('detail', '')}" for name, s in ctx.st.steps.items() if s.get("status") == APP_TODO
    ]


def report_name(ctx: Ctx) -> str:
    if ctx.mode == "install":
        return "install-report.md"
    return f"upgrade-report-{utc_stamp(ctx.st.started_at or ctx.now())}.md"


def build_report(ctx: Ctx, checks: list[Check]) -> str:
    st, a = ctx.st, ctx.a
    lines = [
        f"# GAIA {ctx.mode} report",
        "",
        f"- Install id: `{st.install_id}`",
        f"- Mode: {ctx.mode}; target: `{a.target}`"
        + (" (dev-marked schema, --allow-dev)" if ctx.facts.get("dev_marked") else ""),
        f"- Started: {st.started_at}; finished: {st.finished_at or ctx.now()} (UTC)",
        f"- Operator: {st.operator}",
        f"- Workspace: {a.workspace.host}",
        f"- GAIA state: `{a.state_fq}`",
        "",
        "## Versions",
        "",
        *[f"- {k}: {v}" for k, v in st.versions.items()],
        "",
        "## Answers",
        "",
        "| Answer | Value |",
        "|---|---|",
        *[f"| {k} | {v} |" for k, v in _flatten(a.dump())],
        "",
        "## Preflight",
        "",
        table_markdown(checks),
        "",
        "## Steps",
        "",
        "| Step | Status | Finished (UTC) | Run id / detail |",
        "|---|---|---|---|",
    ]
    for name, s in st.steps.items():
        rid = s.get("run_id", "")
        ref = f"run {rid}" if rid else str(s.get("detail", "")).replace("\n", " ")[:160]
        lines.append(f"| {name} | {s.get('status')} | {s.get('at', '')} | {ref.replace('|', '/')} |")
    lines += ["", "## Grant files", "", "| File | sha256 | Ran by | When |", "|---|---|---|---|"]
    lines += [f"| {g['path']} | `{g['sha256']}` | {g['ran_by']} | {g['at']} |" for g in st.grant_files]
    lines += [
        "",
        "## App",
        "",
        f"- URL: {st.app.get('url') or '(not known yet)'}",
        f"- Service principal application id: `{st.app.get('principal', '')}`",
        "",
        *(["## First, in the app", "", *[f"- {t}" for t in app_todos(ctx)], ""] if app_todos(ctx) else []),
        "## Admin to-dos still open",
        "",
        *[f"- {t}" for t in open_todos(ctx) or ["none"]],
        "",
        "## Next steps in the app",
        "",
        *[f"{i}. {t}" for i, t in enumerate(NEXT_STEPS, 1)],
        "",
        "## Later",
        "",
        "- Resume a stopped install: `make install-resume`",
        "- Upgrade to a new GAIA version: `git pull`, then `make upgrade`; then Settings → Advanced → Updates in the app",
        "- Everything else (modules, schedules, secrets, audit) is done in the app.",
        "",
    ]
    return scrub("\n".join(lines))


def write_report(ctx: Ctx, checks: list[Check]) -> Outcome:
    ctx.st.finished_at = ctx.now()
    path = ctx.sdir / report_name(ctx)
    path.write_text(build_report(ctx, checks))
    ctx.facts["report_path"] = str(path)
    return Outcome(detail=path.name)


def summary(ctx: Ctx) -> str:
    st = ctx.st
    lines = [
        "",
        "=" * 100,
        f"GAIA {'installed' if ctx.mode == 'install' else 'upgraded'} ({ctx.a.target}) in {ctx.a.workspace.host}",
        f"  App:     {st.app.get('url') or '(see Compute → Apps → gaia-review)'}",
        f"  Report:  {ctx.facts.get('report_path', '')}",
        *(["  First, in the app:", *[f"    - {t}" for t in app_todos(ctx)]] if app_todos(ctx) else []),
        "  Next, in the app:",
        *[f"    {i}. {t.replace('**', '')}" for i, t in enumerate(NEXT_STEPS, 1)],
    ]
    todos = open_todos(ctx)
    if todos:
        lines += ["  Still to do by your admin:", *[f"    - {t.replace('`', '')}" for t in todos]]
    lines.append("=" * 100)
    return scrub("\n".join(lines))
