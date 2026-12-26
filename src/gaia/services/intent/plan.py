"""The step plan for a goal, built from live state on every call (spec 3, D-094). Never stored.

Each step says whether it's done, who does it and which screen to open. Nothing here starts a job or saves
anything; "needs" is information, never a gate.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.intent import MAX_PLAN_ASSETS, Goal, GoalType, ObjRef
from gaia.services.intent.catalog import Catalog

WAITING = ("proposed", "needs_owner")
APPROVED = ("approved", "published")
ENGINEER, OWNER, ADMIN, SECURITY = "engineer", "owner", "admin", "security"
# What a goal to connect something says beside the system's own name
_PLAIN = (
    "a an the our my new another other some to of from into in and with for up bring get load pull copy add import "
    "connect connecting hook link data tables system systems source sources application app apps database gaia "
    "databricks please want need i we can you"
)
PLAIN = frozenset(_PLAIN.split())


_QUESTION = re.compile(
    r"\?\s*$|^\W*(?:/\w+\s+)?(?:why|what|which|who|whose|how|where|when|is|are|do|does|did|has|have)\b"
    r"|:\s+(?:what|which|who|whose|how|where|when)\b"
    r"|\b(?:find out|figure out|tell me|show me|want to know|need to know|why)\b",
    re.I,
)


@dataclass(frozen=True)
class Action:
    screen: str
    label: str
    handoff: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlanStep:
    id: str
    title: str
    state: str  # done | ready | waiting | needs | unavailable | optional
    detail: str
    who: str
    roles: tuple[str, ...] = (ENGINEER,)  # who may act; admins always may
    action: Action | None = None
    needs: list[str] = field(default_factory=list)
    uses_ai: bool = False

    @property
    def done(self) -> bool:
        return self.state == "done"


@dataclass
class Plan:
    goal: Goal
    steps: list[PlanStep]
    tables: list[str]
    warnings: list[str] = field(default_factory=list)
    summary_only: bool = False  # the goal covers too many tables to list them

    @property
    def done(self) -> int:
        return sum(1 for s in self.steps if s.done)

    @property
    def counted(self) -> int:
        return sum(1 for s in self.steps if s.state != "optional")

    @property
    def complete(self) -> bool:
        return all(s.done or s.state == "optional" for s in self.steps)

    @property
    def is_question(self) -> bool:
        """The person wants to know something about their data. No list of steps answers that, however done it is."""
        return self.goal.goal_type == GoalType.EXPLAIN or (
            self.goal.goal_type == GoalType.KPI and bool(_QUESTION.search(self.goal.text))
        )

    def next_step(self) -> PlanStep | None:
        return next((s for s in self.steps if s.state in ("ready", "needs")), None)


def _match_tables(row: dict[str, Any]) -> list[str]:
    try:
        return [str(s["asset"]) for s in json.loads(row.get("plan_json") or "{}").get("sources") or []]
    except (ValueError, KeyError, TypeError):
        return []


# --- facts -----------------------------------------------------------------------------------------------
@dataclass
class Facts:
    tables: list[str]
    installed: set[str]
    assets: dict[str, dict[str, Any]]
    meanings: dict[str, Counter[str]]  # table -> status counts (current versions)
    dq_rules: dict[str, Counter[str]]
    dq_checked: set[str]  # tables with any quality result
    biz_rules: dict[str, Counter[str]]
    goal_rules: Counter[str]  # rules drafted from this goal, or named in it
    kpis: dict[str, Counter[str]]  # source table -> KPI status counts
    kpi_candidates: Counter[str]
    projects: list[dict[str, Any]]  # relevant mapping projects with their item counts
    pipelines: list[dict[str, Any]]
    running: dict[str, str]  # job -> started_at


def _rows(store: Any, table: str, where: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return store.select(table, where) if store.table_exists(table) else []


def _by_table(rows: list[dict[str, Any]], col: str, tables: set[str]) -> dict[str, Counter[str]]:
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        t = str(r.get(col) or "")
        if t in tables:
            out[t][str(r.get("status") or "")] += 1
    return out


def gather(g: Any, cat: Catalog, goal: Goal) -> Facts:
    """One read per state table, grouped in Python (spec 3.1)."""
    from gaia.services import items

    s = g.store
    tables = sorted({t for o in goal.objects for t in cat.tables_of(o) if t.count(".") == 2})
    tset = set(tables)
    cur = {"is_current": True}
    assets = {str(r["asset_id"]): r for r in _rows(s, "gaia_assets") if str(r.get("asset_id")) in tset}
    project_ids = {o.id for o in goal.objects if o.kind == "project"}
    pipeline_ids = {o.id for o in goal.objects if o.kind == "pipeline"}
    projects = []
    for r in _rows(s, "gaia_map_projects"):
        if r.get("status") == "archived":
            continue
        srcs = set(cat.project_assets.get(str(r["project_id"]), []))
        if str(r["project_id"]) in project_ids or (tset and tset & srcs):
            projects.append(dict(r))
    for r in _rows(s, "gaia_pipelines", cur):
        if str(r["pipeline_id"]) in pipeline_ids:
            for p in _json(r.get("project_ids_json")):
                if not any(str(x["project_id"]) == str(p) for x in projects):
                    projects += [dict(x) for x in _rows(s, "gaia_map_projects", {"project_id": str(p)})]
    pids = {str(p["project_id"]) for p in projects}
    counts: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for table, kind in (
        ("gaia_mappings", "mapping"),
        ("gaia_map_joins", "join"),
        ("gaia_map_artifacts", "code"),
        ("gaia_map_filters", "filter"),
        ("gaia_map_branches", "branch"),
    ):
        for r in _rows(s, table, cur):
            if str(r.get("project_id")) in pids:
                counts[str(r["project_id"])][kind][str(r.get("status"))] += 1
    for p in projects:
        p["_counts"] = counts[str(p["project_id"])]
    pipelines = []
    arts = _rows(s, "gaia_pipeline_artifacts", cur)
    deps = _rows(s, "gaia_pipeline_deployments")
    for r in _rows(s, "gaia_pipelines", cur):
        linked = {str(x) for x in _json(r.get("project_ids_json"))}
        if str(r["pipeline_id"]) in pipeline_ids or linked & pids:
            pid = str(r["pipeline_id"])
            art = [a for a in arts if str(a.get("pipeline_id")) == pid]
            pipelines.append(
                {
                    **r,
                    "_approved": [a for a in art if a.get("status") in APPROVED],
                    "_artifacts": art,
                    "_dev": [
                        d
                        for d in deps
                        if str(d.get("pipeline_id")) == pid
                        and d.get("env") == "dev"
                        and d.get("result") == "deployed"
                    ],
                    "_prod": [
                        d
                        for d in deps
                        if str(d.get("pipeline_id")) == pid
                        and d.get("env") == "prod"
                        and (
                            d.get("result") == "deployed" or d.get("release_state") in ("released", "merged")
                        )
                    ],
                }
            )
    kpis: dict[str, Counter[str]] = defaultdict(Counter)
    for r in _rows(s, "gaia_kpis", cur):
        if str(r.get("source_asset") or "") in tset or any(
            o.kind == "kpi" and o.id == str(r["kpi_id"]) for o in goal.objects
        ):
            kpis[str(r.get("source_asset") or "")][str(r.get("status"))] += 1
    biz = _rows(s, "gaia_business_rules", cur)
    named_rules = {o.id for o in goal.objects if o.kind == "rule"}
    running = {
        str(r["job"]): str(r.get("started_at") or "")
        for r in _rows(s, "gaia_runs")
        if str(r.get("status") or "").lower() in ("running", "queued", "pending")
    }
    return Facts(
        tables=tables,
        installed=set(items.installed_modules(s)) | {"core"},
        assets=assets,
        meanings=_by_table(_rows(s, "gaia_column_meanings", cur), "asset_id", tset),
        dq_rules=_by_table(_rows(s, "gaia_dq_rules", cur), "asset_id", tset),
        dq_checked={
            str(r.get("asset_id")) for r in _rows(s, "gaia_dq_results") if str(r.get("asset_id")) in tset
        },
        biz_rules=_by_table(biz, "asset_id", tset),
        goal_rules=Counter(
            str(r.get("status"))
            for r in biz
            if str(r.get("origin_ref") or "") in goal_refs(goal) or str(r.get("rule_id")) in named_rules
        ),
        kpis=kpis,
        kpi_candidates=Counter(
            str(r.get("status"))
            for r in _rows(s, "gaia_kpi_candidates", cur)
            if not tset or str(r.get("source_asset") or "") in tset
        ),
        projects=projects,
        pipelines=pipelines,
        running=running,
    )


def _has_code(p: dict[str, Any]) -> bool:
    return sum(p.get("_counts", {}).get("code", Counter())[s] for s in APPROVED) > 0


def goal_refs(goal: Goal) -> set[str]:
    """How a rule drafted from this goal points back at it (origin_ref)."""
    refs = {"goal-text:" + hashlib.sha256(goal.text.strip().lower().encode()).hexdigest()[:12]}
    if goal.goal_id:
        refs.add(f"goal:{goal.goal_id}")
    return refs


def _json(v: Any) -> list[Any]:
    if isinstance(v, list):
        return v
    try:
        out = json.loads(v or "[]")
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


# --- steps -----------------------------------------------------------------------------------------------
MODULE_LABEL = {
    "quality": "Data quality",
    "mapping": "Mapping",
    "pipelines": "Pipelines",
    "semantics": "KPIs",
    "governance": "Governance",
}

MODULE_PAGES = {
    "quality": ("Quality",),
    "mapping": ("Mapping workbench", "Match records"),
    "pipelines": ("Pipelines",),
    "semantics": ("KPI library",),
    "governance": ("Governance",),
}


class _Planner:
    def __init__(self, g: Any, cat: Catalog, goal: Goal, facts: Facts):
        self.g, self.cat, self.goal, self.f = g, cat, goal, facts
        self.t = facts.tables
        self.n = len(self.t)

    def _count(self, done: int, noun: str = "tables") -> str:
        return f"{done} of {self.n} {noun}"

    def _assets(self) -> dict[str, Any]:
        return {"assets": self.t[:MAX_PLAN_ASSETS]}

    def _running(self, job: str) -> str | None:
        return self.f.running.get(job)

    def _reviewers(self, tables: list[str]) -> str:
        from gaia.services.ownership import reviewer_for

        names = sorted({reviewer_for(self.g, t) for t in tables})
        if not names:
            return "Owners"
        return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")

    # Core
    def scope(self) -> PlanStep:
        out = self.goal.out_of_scope
        if out:
            names = ", ".join(o.label for o in out[:5])
            pats = [o.id if o.kind == "table" else f"{o.id}.*" for o in out]
            return PlanStep(
                "scope",
                "Add to Gaia's scope",
                "ready",
                f"Gaia doesn't look at {names} yet. An admin adds it to the scope.",
                "Admins",
                (ADMIN,),
                Action("Settings", "Open scope settings", {"section": "scope", "include": pats}),
            )
        if not self.t:
            return PlanStep(
                "scope",
                "Choose tables",
                "needs",
                "Mention the tables or schemas this is about with @, or pick them under What it covers.",
                "You",
                (ENGINEER, OWNER, ADMIN, "viewer"),
            )
        return PlanStep(
            "scope",
            "Choose tables",
            "done",
            f"{self.n} table{'' if self.n == 1 else 's'} chosen",
            "Admins",
            (ADMIN,),
        )

    def module(self, m: str) -> PlanStep | None:
        if m in self.f.installed or m == "core":
            return None
        return PlanStep(
            f"module_{m}",
            f"Turn on {MODULE_LABEL[m]}",
            "ready",
            f"{MODULE_LABEL[m]} is off, and this goal needs it.",
            "Admins",
            (ADMIN,),
            Action("Settings", f"Turn on {MODULE_LABEL[m]}", {"section": "modules"}),
        )

    def profile(self) -> PlanStep:
        done = sum(1 for t in self.t if self.f.assets.get(t, {}).get("last_profiled_at"))
        run = self._running("gaia-core-discover") or self._running("gaia-core-profile")
        state = "done" if done == self.n and self.n else ("waiting" if run else "ready")
        return PlanStep(
            "profile",
            "Profile the tables",
            state,
            f"Running since {run[:16]}" if run and state != "done" else self._count(done) + " profiled",
            "Engineers",
            action=Action("Run", "Find and profile tables", {"job": "gaia-core-discover"}),
        )

    def meanings_draft(self, optional: bool = False) -> PlanStep:
        done = sum(1 for t in self.t if sum(self.f.meanings.get(t, Counter()).values()))
        run = self._running("gaia-core-infer-meanings")
        state = "done" if done == self.n and self.n else ("waiting" if run else "ready")
        return PlanStep(
            "meanings_draft",
            "Draft column meanings",
            "optional" if optional and state != "done" else state,
            self._count(done) + " have drafted meanings",
            "Engineers",
            action=Action("Column meanings", "Draft meanings", {**self._assets(), "step": "find"}),
            needs=[] if self.f.assets and all(self.f.assets.get(t, {}).get("last_profiled_at") for t in self.t)
            else ["Profile the tables"],
            uses_ai=True,
        )  # fmt: skip

    def meanings_approve(self, optional: bool = False) -> PlanStep:
        waiting_tables = [t for t in self.t if any(self.f.meanings.get(t, Counter())[s] for s in WAITING)]
        waiting = sum(self.f.meanings.get(t, Counter())[s] for t in self.t for s in WAITING)
        approved = sum(self.f.meanings.get(t, Counter())[s] for t in self.t for s in APPROVED)
        drafted = any(sum(self.f.meanings.get(t, Counter()).values()) for t in self.t)
        state = "done" if drafted and not waiting else ("waiting" if waiting else "needs")
        if optional and state != "done":
            state = "optional"
        return PlanStep(
            "meanings_approve",
            "Approve column meanings",
            state,
            f"{approved} approved, {waiting} waiting" if drafted else "Nothing drafted yet",
            self._reviewers(waiting_tables) if waiting else "Owners and engineers",
            (ENGINEER, OWNER),
            Action("Review queue", "Review meanings", {**self._assets(), "types": ["column_meaning"]}),
            needs=[] if drafted else ["Draft column meanings"],
        )

    def meanings_publish(self) -> PlanStep:
        ready = sum(self.f.meanings.get(t, Counter())["approved"] for t in self.t)
        pub = sum(self.f.meanings.get(t, Counter())["published"] for t in self.t)
        return PlanStep(
            "publish",
            "Publish to the catalog",
            "done" if pub and not ready else ("ready" if ready else "needs"),
            f"{pub} published, {ready} ready to publish",
            "Engineers",
            action=Action("Column meanings", "Publish", {**self._assets(), "step": "publish"}),
            needs=[] if ready or pub else ["Approve column meanings"],
        )

    def owners(self) -> PlanStep:
        from gaia.services.ownership import domain_for

        missing = [t for t in self.t if domain_for(self.g, t) is None]
        return PlanStep(
            "owners",
            "Name the business owners",
            "done" if not missing else "optional",
            "Every table has a business domain"
            if not missing
            else f"{len(missing)} tables have no business domain",
            "Admins",
            (ADMIN,),
            Action("Settings", "Set business owners", {"section": "owners"}),
        )

    # Quality
    def dq(self) -> list[PlanStep]:
        drafted = [t for t in self.t if sum(self.f.dq_rules.get(t, Counter()).values())]
        waiting = sum(self.f.dq_rules.get(t, Counter())[s] for t in self.t for s in WAITING)
        approved = [t for t in self.t if any(self.f.dq_rules.get(t, Counter())[s] for s in APPROVED)]
        checked = [t for t in approved if t in self.f.dq_checked]
        first = self.t[0] if self.t else None
        return [
            PlanStep(
                "dq_draft",
                "Draft quality rules",
                "done" if len(drafted) == self.n and self.n else "ready",
                self._count(len(drafted)) + " have rules",
                "Engineers",
                action=Action("Quality", "Draft rules", {"asset": first, **self._assets(), "step": "draft"}),
                uses_ai=True,
            ),
            PlanStep(
                "dq_approve",
                "Approve the rules",
                "done" if drafted and not waiting else ("waiting" if waiting else "needs"),
                f"{waiting} rules waiting" if waiting else (f"{len(approved)} tables have approved rules"),
                "Engineers and owners",
                (ENGINEER, OWNER),
                Action("Review queue", "Review rules", {**self._assets(), "types": ["dq_rule"]}),
                needs=[] if drafted else ["Draft quality rules"],
            ),
            PlanStep(
                "dq_run",
                "Run the checks",
                "done" if approved and len(checked) == len(approved) else ("ready" if approved else "needs"),
                f"{len(checked)} of {len(approved)} tables with approved rules checked",
                "Engineers",
                action=Action("Quality", "Run checks", {"asset": first, **self._assets(), "step": "run"}),
                needs=[] if approved else ["Approve the rules"],
            ),
        ]

    def corrections(self) -> list[PlanStep]:
        """Past the checks (D-218): the corrected values, and what uses them."""
        from gaia.services.quality import corrected_use

        rows = [
            r
            for r in _rows(self.g.store, "gaia_dq_corrections", {"is_current": True})
            if r.get("asset_id") in self.t
        ]
        st = Counter(str(r.get("status")) for r in rows)
        waiting, used = st["proposed"] + st["needs_owner"], st["approved"] + st["published"]
        checked = any(t in self.f.dq_checked for t in self.t)
        clean = checked and not rows and self._all_pass()
        no_place = not self.g.cfg.quality.corrected_schema and not used and not clean
        steps = (
            [
                PlanStep(
                    "corrected_schema",
                    "Choose where the corrected copy goes",
                    "ready",
                    "Gaia never changes the loaded table, so it needs a schema for the corrected copies.",
                    "Admins",
                    (ADMIN,),
                    Action("Settings", "Choose the schema", {"section": "modules"}),
                )
            ]
            if no_place
            else []
        )
        steps.append(
            PlanStep(
                "correct",
                "Approve the corrected values",
                "waiting" if waiting else "done" if used or clean else "ready" if checked else "needs",
                f"{waiting} corrections waiting, {used} in use"
                if rows
                else "Every check passes, so nothing needs correcting"
                if clean
                else "Gaia drafts corrections after a check fails, and you can write your own"
                if checked
                else "Corrections come after the first check",
                "Owners and engineers",
                (ENGINEER, OWNER),
                Action("Quality", "See the corrections", {**self._assets(), "step": "fix"}),
                needs=[] if checked else ["Run the checks"],
            )
        )
        readers = [r for r in corrected_use.readers(self.g) if r["asset"] in self.t] if used else []
        maps = sum(1 for r in readers for p in r["projects"] if not p["reads"] and not p["why_not"])
        kpis = sum(len(r["kpis"]) for r in readers if not r["kpis_read"])
        reads = sum(1 for r in readers for p in r["projects"] if p["reads"] == corrected_use.CORRECTED)
        reads += sum(len(r["kpis"]) for r in readers if r["kpis_read"] == corrected_use.CORRECTED)
        undecided = maps + kpis
        steps.append(
            PlanStep(
                "use_corrected",
                "Use the corrected data",
                "ready" if undecided else "done" if used or clean else "needs",
                f"{undecided} mapping{'' if undecided == 1 else 's'} or KPIs still read the loaded table"
                if undecided
                else f"{reads} mapping{'' if reads == 1 else 's'} or KPIs read the corrected data"
                if reads
                else "The mappings and KPIs on these tables stay on the loaded data"
                if any(r["projects"] or r["kpis"] for r in readers)
                else "No mapping or KPI reads these tables yet"
                if used
                else "Nothing to correct"
                if clean
                else "Mappings and KPIs can read the corrected copy",
                "Owners and engineers" if maps and kpis else "KPI approvers" if kpis else "Engineers",
                # a mapping is an engineer's choice; a table's KPIs belong to whoever approves them
                ((ENGINEER,) if maps or not kpis else ()) + ((OWNER,) if kpis else ()),
                Action("Quality", "Choose what uses it", {**self._assets(), "step": "fix"}),
                needs=[] if used or clean else ["Approve the corrected values"],
            )
        )
        return steps

    def _all_pass(self) -> bool:
        """The last check of every approved rule on these tables passed."""
        last: dict[str, dict[str, Any]] = {}
        for r in _rows(self.g.store, "gaia_dq_results"):
            if str(r.get("asset_id")) in self.t:
                was = last.get(str(r["rule_id"]))
                if was is None or str(r["evaluated_at"]) >= str(was["evaluated_at"]):
                    last[str(r["rule_id"])] = r
        rules = [
            str(r["rule_id"])
            for r in _rows(self.g.store, "gaia_dq_rules", {"is_current": True})
            if r.get("asset_id") in self.t and r["status"] in APPROVED
        ]
        return bool(rules) and all(x in last and bool(last[x]["passed"]) for x in rules)

    # Systems whose data isn't in Databricks yet
    def connect(self) -> list[PlanStep]:
        from gaia.services.pipelines import connect

        rows = connect.systems(self.g)
        said = connect.match(self.goal.text)
        name = said.connector.name if said.connector else str(said.by_hand or "")
        rows = [r for r in rows if r["status"] not in ("rejected", "retired")]
        low = f" {connect._words(self.goal.text)} "

        def named(x: Any) -> bool:
            return bool(connect._words(str(x or ""))) and f" {connect._words(str(x))} " in low

        mine = [r for r in rows if named(r["name"]) or named(r.get("system"))]
        mine = mine or [r for r in rows if said.connector and r["connector"] == said.connector.id]
        own = (
            set(low.split()) - PLAIN
        )  # "our billing app" is the system someone described as "Billing system"
        mine = mine or [
            r
            for r in rows
            if own & (set(connect._words(f"{r['name']} {r.get('system') or ''}").split()) - PLAIN)
        ]
        if not mine and not own:  # the goal names no system: the one described last
            mine = sorted(rows, key=lambda r: str(r.get("proposed_at") or ""), reverse=True)
        s = mine[0] if mine else None
        ok = bool(s and s["status"] in APPROVED)
        got, want = (0, 0)
        if s and ok:
            try:
                got, want = connect.arrived(self.g, s)
            except Exception:  # the platform can't be asked right now
                got, want = 0, 0
        landed = bool(want and got >= want)
        lands = str(s["lands_in"]) if s else ""
        read = bool(lands) and any(
            str(a.get("asset_id") or "").lower().startswith(lands.lower() + ".")
            for a in _rows(self.g.store, "gaia_assets", {"in_scope": True})
        )
        made = bool(s and (s.get("created_json") or s["connector"] == connect.TEAM))
        prefill = {"connect": True, "system": name, "step": "draft"}
        return [
            PlanStep(
                "sys_describe",
                "Say what to connect",
                "done" if s else "ready",
                f"{s['name']}, landing in {lands}" if s
                else f"Databricks has a ready-made connector for {name}" if said.connector
                else "Its name, which tables to copy and where they land. Never a password",
                "Engineers",
                action=Action("Pipelines", "Describe the system", prefill),
            ),
            PlanStep(
                "sys_approve",
                "Approve the setup",
                "done" if ok else "waiting" if s else "needs",
                "Approved" if ok else "Gaia drafts it from what you said",
                "Engineers",
                action=Action("Pipelines", "Review the setup", {"step": "draft"}),
                needs=[] if s else ["Say what to connect"],
            ),
            PlanStep(
                "sys_create",
                "Create it and sign in",
                "done" if made and ok else "ready" if ok else "needs",
                "Your data team brings it in" if s and s["connector"] == connect.TEAM
                else "Someone signs in to the system in Databricks. Gaia never sees the login",
                "Engineers",
                action=Action("Pipelines", "Create it", {"step": "draft"}),
                needs=[] if ok else ["Approve the setup"],
            ),
            PlanStep(
                "sys_read",
                "Let Gaia read the tables that arrive",
                "done" if read else "ready" if landed or got else "needs",
                f"Gaia reads {lands}" if read else f"{got} of {want} tables have arrived" if want
                else "You see here when the tables arrive",
                "Admins",
                (ADMIN,),
                Action("Settings", "Add the tables", {"section": "scope", "include": [f"{lands}.*"] if lands else []}),
                needs=[] if read or got else ["Create it and sign in"],
            ),
        ]  # fmt: skip

    # The same thing in different systems
    def match(self) -> list[PlanStep]:
        sets = [
            r
            for r in _rows(self.g.store, "gaia_match_sets", {"is_current": True})
            if r.get("status") not in ("rejected", "retired", "superseded")
        ]
        if self.t:
            mine = {t.lower() for t in self.t}
            sets = [r for r in sets if mine & {a.lower() for a in _match_tables(r)}]
        waiting = [r for r in sets if r["status"] in WAITING]
        written = [r for r in sets if r.get("written_at")]
        ids = {str(r["set_id"]) for r in sets}
        unclear = sum(
            1 for p in _rows(self.g.store, "gaia_match_pairs", {"status": "open"}) if str(p["set_id"]) in ids
        )
        # Gaia looked and found nothing to match: there is nothing more to do, and that's an answer
        looked = [
            r for r in _rows(self.g.store, "gaia_match_things") if r.get("outcome") not in ("later", "failed")
        ]
        none = not sets and bool(looked) and not self._running("gaia-map-match")
        one = {"match_set": str(sets[0]["set_id"])} if len(sets) == 1 else {}
        targets = {str(r.get("target_object") or "") for r in written}
        used = any(
            targets & set(self.cat.project_assets.get(str(p["project_id"]), []))
            for p in _rows(self.g.store, "gaia_map_projects")
        )
        return [
            PlanStep(
                "match_find",
                "Find what your systems have in common",
                "done" if sets or none else "waiting" if self._running("gaia-map-match") else "ready",
                ", ".join(str(r["name"]) for r in sets[:4]) if sets
                else "The rules Gaia drafted were turned down" if none and any(r.get("set_id") for r in looked)
                else "Gaia looked and found nothing to match. You can add something it missed on Match records" if none
                else "Gaia looks for things more than one table lists",
                "Engineers",
                action=Action("Match records", "Look for matches"),
                uses_ai=True,
            ),
            PlanStep(
                "match_rules",
                "Agree when two records are the same",
                "waiting" if waiting else "done" if sets else "optional" if none else "needs",
                f"{len(waiting)} set{'' if len(waiting) == 1 else 's'} of rules waiting" if waiting else "Gaia tries every rule on your data first",
                "Owners and engineers",
                (ENGINEER, OWNER),
                Action("Match records", "Review the rules", {**one, "match_step": 0}),
                needs=[] if sets else ["Find what your systems have in common"],
            ),
            PlanStep(
                "match_pairs",
                "Decide the unclear pairs",
                "optional" if unclear or not written else "done",
                f"{unclear} pair{'' if unclear == 1 else 's'} for someone who knows them" if unclear else "Nothing unclear",
                "Owners and engineers",
                (ENGINEER, OWNER),
                Action("Match records", "Decide", {**one, "match_step": 1}),
            ),
            PlanStep(
                "match_use",
                "Combine them into one table",
                "done" if used else "ready" if written else "optional" if none else "needs",
                "A mapping uses the matches" if used else "A mapping can use the matches as a source",
                "Engineers",
                action=Action("Match records", "Combine them", {**one, "match_step": 2}),
                needs=[] if written else ["Agree when two records are the same"],
            ),
        ]  # fmt: skip

    # Who can see what
    def protect(self) -> list[PlanStep]:
        rows = [
            r
            for r in _rows(self.g.store, "gaia_gov_controls", {"is_current": True})
            if (not self.t or r.get("asset_id") in self.t)
            and r.get("status") not in ("rejected", "retired", "superseded")
        ]
        st = Counter(str(r.get("status")) for r in rows)
        waiting, on = st["proposed"] + st["needs_owner"], st["published"]
        return [
            PlanStep(
                "gov_find",
                "Choose what to protect",
                "done" if rows else "ready",
                f"{len(rows)} change{'' if len(rows) == 1 else 's'} suggested or asked for" if rows else "Gaia finds sensitive columns people can see, and you can ask for a change yourself",
                "Engineers",
                action=Action("Governance", "See what's exposed", {"step": "find"}),
            ),
            PlanStep(
                "gov_approve",
                "Approve the changes",
                "waiting" if waiting else "done" if rows else "needs",
                f"{waiting} waiting" if waiting else "Security or an admin approves each change",
                "Security",
                (SECURITY,),
                Action("Governance", "Review changes", {"step": "review"}),
                needs=[] if rows else ["Choose what to protect"],
            ),
            PlanStep(
                "gov_on",
                "In force in Databricks",
                "done" if on and not st["approved"] else "waiting" if st["approved"] else "needs",
                f"{on} in force" if on else "Gaia applies them after approval",
                "Gaia",
                action=Action("Governance", "See it", {"step": "watch"}),
                needs=[] if on or st["approved"] else ["Approve the changes"],
            ),
        ]  # fmt: skip

    # Mapping
    def linked_projects(self) -> list[dict[str, Any]]:
        """Projects of the pipelines the goal names (one pipeline can build several)."""
        named = {o.id for o in self.goal.objects if o.kind == "pipeline"}
        ids = {
            str(x)
            for pl in self.f.pipelines
            if str(pl["pipeline_id"]) in named
            for x in _json(pl.get("project_ids_json"))
        }
        return [p for p in self.f.projects if str(p["project_id"]) in ids]

    def project(self) -> dict[str, Any] | None:
        named = {o.id for o in self.goal.objects if o.kind == "project"}
        tset = set(self.t)
        for p in self.f.projects:
            if str(p["project_id"]) in named:
                return p
        linked = self.linked_projects()
        if linked:
            return next((p for p in linked if not _has_code(p)), linked[0])
        for p in self.f.projects:
            srcs = set(self.cat.project_assets.get(str(p["project_id"]), []))
            if tset and tset <= srcs:
                return p
        return None

    def mapping(self, optional_tail: bool = True) -> list[PlanStep]:
        p = self.project()
        title = self.goal.title or self.goal.text[:60]
        if p is None:
            return [
                PlanStep(
                    "project",
                    "Describe the table you need",
                    "ready" if self.t else "needs",
                    "No mapping project uses these tables yet. Gaia can draft the target table for you.",
                    "Engineers",
                    action=Action(
                        "Mapping workbench",
                        "Start a mapping project",
                        {
                            "new_project": True,
                            "sources": self.t,
                            "name": short_name(title),
                            "goal": self.goal.text,
                        },
                    ),
                    needs=[] if self.t else ["Choose tables"],
                    uses_ai=True,
                )
            ]
        pid = str(p["project_id"])
        c = p.get("_counts", {})
        maps, joins, code = (c.get(k, Counter()) for k in ("mapping", "join", "code"))
        waiting = sum(
            c.get(k, Counter())[s] for k in ("mapping", "join", "filter", "branch") for s in WAITING
        )
        proposed = sum(maps.values()) > 0
        built = sum(code[s] for s in APPROVED) > 0
        open_project = {"project": pid}
        return [
            PlanStep("project", "Describe the table you need", "done", f"Project “{p.get('name')}”", "Engineers"),
            PlanStep(
                "propose",
                "Propose the mappings",
                "done" if proposed else ("waiting" if self._running("gaia-map-propose") else "ready"),
                f"{sum(maps.values())} column mappings, {sum(joins.values())} joins" if proposed else "Not proposed yet",
                "Engineers",
                action=Action("Mapping workbench", "Propose mappings", {**open_project, "step": "propose"}),
                uses_ai=True,
            ),
            PlanStep(
                "map_approve",
                "Approve mappings and joins",
                "done" if proposed and not waiting else ("waiting" if waiting else "needs"),
                f"{waiting} waiting" if waiting else "Nothing waiting",
                "Engineers (owners for code translations)",
                (ENGINEER, OWNER),
                Action("Mapping workbench", "Review mappings", {**open_project, "step": "review"}),
                needs=[] if proposed else ["Propose the mappings"],
            ),
            PlanStep(
                "code",
                "Generate and approve the code",
                "done" if built else ("ready" if proposed and not waiting else "needs"),
                "Approved" if built else (f"{sum(code.values())} versions drafted" if sum(code.values()) else "Not generated yet"),
                "Engineers",
                action=Action("Mapping workbench", "Generate code", {**open_project, "step": "code"}),
                needs=[] if proposed and not waiting else ["Approve mappings and joins"],
            ),
        ]  # fmt: skip

    # Pipelines
    def pipeline(self) -> list[PlanStep]:
        p = self.project()
        linked = self.linked_projects()
        built = all(_has_code(x) for x in linked) if linked else p is not None and _has_code(p)
        pls = self.f.pipelines
        steps = []
        if not built:
            steps.append(
                PlanStep(
                    "mapped",
                    "Approved mapping code",
                    "needs",
                    "A pipeline builds approved mapping code. Finish the mapping first.",
                    "Engineers",
                    action=Action(
                        "Mapping workbench", "Open mapping", {"project": str(p["project_id"])} if p else {}
                    ),
                )
            )
        else:
            steps.append(
                PlanStep(
                    "mapped",
                    "Approved mapping code",
                    "done",
                    f"Project “{(p or {}).get('name')}”",
                    "Engineers",
                )
            )
        pl = pls[0] if pls else None
        pid = str(pl["pipeline_id"]) if pl else ""
        open_pl = {"pipeline": pid} if pl else {}
        approved = bool(pl and pl["_approved"])
        validated = bool(pl and any(a.get("validation_report_json") for a in pl["_approved"]))
        dev = bool(pl and pl["_dev"])
        steps += [
            PlanStep(
                "pipe_draft",
                "Draft the pipeline",
                "done" if pl else ("ready" if built else "needs"),
                f"“{pl.get('name')}”" if pl else "Not drafted yet",
                "Engineers",
                action=Action("Pipelines", "Draft pipeline", {"step": "draft"}),
                needs=[] if built else ["Approved mapping code"],
            ),
            PlanStep(
                "pipe_approve",
                "Approve the pipeline code",
                "done" if approved else ("ready" if pl else "needs"),
                "Approved" if approved else "Waiting for review" if pl else "Nothing to review yet",
                "Engineers",
                action=Action("Pipelines", "Review the code", {**open_pl, "step": "review"}),
                needs=[] if pl else ["Draft the pipeline"],
            ),
            PlanStep(
                "pipe_test",
                "Test it in dev",
                "done" if dev else ("ready" if approved else "needs"),
                "Running in dev" if dev else ("Tested, not deployed yet" if validated else "Not tested yet"),
                "Engineers",
                action=Action("Pipelines", "Test in dev", {**open_pl, "step": "test"}),
                needs=[] if approved else ["Approve the pipeline code"],
            ),
            PlanStep(
                "pipe_release",
                "Release to production",
                "done" if pl and pl["_prod"] else "optional",
                "Released" if pl and pl["_prod"] else "Promotion is its own approval: a pull request or a Gaia deploy, as set up",
                "Engineers",
                action=Action("Pipelines", "Release", {**open_pl, "step": "release"}),
            ),
        ]  # fmt: skip
        return steps

    # KPIs
    def kpi(self) -> list[PlanStep]:
        st = Counter[str]()
        for t in dict.fromkeys([*self.t, *[o.group for o in self.goal.objects if o.kind == "kpi"]]):
            st.update(self.f.kpis.get(t, Counter()))
        named = [o for o in self.goal.objects if o.kind == "kpi"]
        found = sum(self.f.kpi_candidates.values()) > 0 or sum(st.values()) > 0
        waiting = self.f.kpi_candidates["proposed"] + self.f.kpi_candidates["needs_owner"]
        certified = st["approved"] + st["published"]
        n, there = sum(self.f.kpi_candidates.values()), sum(st.values())
        return [
            PlanStep(
                "kpi_find",
                "Find KPI definitions",
                "done" if found else ("waiting" if self._running("gaia-kpi-discover") else "ready"),
                f"{n} candidate{'' if n == 1 else 's'} found"
                if n
                else f"Nothing new found. These tables have {there} KPI{'' if there == 1 else 's'} already"
                if found
                else "Not searched yet",
                "Engineers",
                action=Action("KPI library", "Find KPIs", {"step": "find"}),
                uses_ai=True,
            ),
            PlanStep(
                "kpi_certify",
                "Choose the official version",
                "done" if certified else ("waiting" if waiting else ("ready" if found else "needs")),
                f"{certified} official" if certified else f"{waiting} waiting for the business owner",
                "Business owners",
                (OWNER,),
                Action("KPI library", "Certify", {"step": "certify", "kpi": named[0].id if named else None}),
                needs=[] if found else ["Find KPI definitions"],
            ),
            PlanStep(
                "kpi_publish",
                "Publish as a metric view",
                "done" if st["published"] else ("ready" if certified else "needs"),
                f"{st['published']} published" if st["published"] else "Not published yet",
                "Engineers",
                action=Action("KPI library", "Publish", {"step": "publish"}),
                needs=[] if certified else ["Choose the official version"],
            ),
        ]

    # Business rules
    def rule(self) -> list[PlanStep]:
        st = Counter[str](self.f.goal_rules)
        drafted = sum(st.values()) > 0
        waiting = st["proposed"] + st["needs_owner"]
        return [
            PlanStep(
                "rule_draft",
                "Write the rule",
                "done" if drafted else "ready",
                f"{sum(st.values())} rule{'s' if sum(st.values()) != 1 else ''} drafted"
                if drafted
                else "Gaia drafts it from your words",
                "Engineers and owners",
                (ENGINEER, OWNER),
                Action(
                    "Business rules",
                    "Draft the rule",
                    {"text": self.goal.text, "origin_ref": max(goal_refs(self.goal))},
                ),
                uses_ai=True,
            ),
            PlanStep(
                "rule_approve",
                "Approve it (owner, then engineer)",
                "done" if drafted and not waiting else ("waiting" if waiting else "needs"),
                f"{waiting} waiting" if waiting else f"{st['approved']} approved",
                "Business owner, then an engineer",
                (OWNER, ENGINEER),
                Action("Review queue", "Review rules", {**self._assets(), "types": ["business_rule"]}),
                needs=[] if drafted else ["Write the rule"],
            ),
        ]

    def explain(self) -> list[PlanStep]:
        first = self.t[0] if self.t else None
        steps = [self.meanings_approve(optional=True)]
        if "semantics" in self.f.installed:
            steps.append(
                PlanStep(
                    "compare",
                    "Compare KPI versions",
                    "optional",
                    "The KPI library lists every version of a KPI Gaia found, side by side, with what differs.",
                    "Anyone",
                    (ENGINEER, OWNER, ADMIN, "viewer"),
                    Action("KPI library", "See differences", {"step": "certify"}),
                )
            )
        steps.append(
            PlanStep(
                "lineage",
                "Follow the lineage",
                "optional",
                "Where the data comes from and what reads it.",
                "Anyone",
                (ENGINEER, OWNER, ADMIN, "viewer"),
                Action("Asset", "Open the table", {"asset": first} if first else {}),
            )
        )
        return steps


MODULES_FOR = {
    GoalType.CONNECT: ["mapping", "pipelines"],
    GoalType.QUALITY: ["quality"],
    GoalType.FIX: ["quality"],
    GoalType.MATCH: ["mapping"],
    GoalType.PROTECT: ["governance"],
    GoalType.BUILD: ["mapping"],
    GoalType.PIPELINE: ["mapping", "pipelines"],
    GoalType.KPI: ["semantics"],
}


ANY_TABLES = (GoalType.MATCH, GoalType.PROTECT)  # these look at every table when the goal names none


def build_plan(g: Any, cat: Catalog, goal: Goal, facts: Facts | None = None) -> Plan:
    f = facts or gather(g, cat, goal)
    p = _Planner(g, cat, goal, f)
    gt = goal.goal_type
    steps: list[PlanStep] = []
    if gt not in (GoalType.UNCLEAR, GoalType.PIPELINE, GoalType.CONNECT) and not (
        gt in ANY_TABLES and not p.t
    ):
        steps.append(p.scope())
    steps += [s for m in MODULES_FOR.get(gt, []) if (s := p.module(m))]
    if gt == GoalType.CONNECT:
        steps += p.connect()
    elif gt == GoalType.FIX:
        steps += [p.meanings_approve(optional=True), *p.dq(), *p.corrections()]
    elif gt == GoalType.MATCH:
        steps += [p.meanings_approve(optional=True), *p.match()] if p.t else p.match()
    elif gt == GoalType.PROTECT:
        steps += [p.meanings_approve(optional=True), *p.protect()] if p.t else p.protect()
    elif gt == GoalType.DESCRIBE:
        steps += [p.profile(), p.meanings_draft(), p.meanings_approve(), p.meanings_publish(), p.owners()]
    elif gt == GoalType.QUALITY:
        steps += [p.meanings_approve(optional=True), *p.dq()]
    elif gt == GoalType.BUILD:
        # Mapping drafts missing source meanings itself, so meanings are recommended, not required.
        steps += [p.meanings_approve(optional=True), *p.mapping()]
    elif gt == GoalType.PIPELINE:
        steps += p.pipeline()
    elif gt == GoalType.KPI:
        steps += [p.meanings_approve(optional=True), *p.kpi()]
    elif gt == GoalType.RULE:
        steps += p.rule()
    elif gt == GoalType.EXPLAIN:
        steps += p.explain()
    for m in (m for m in MODULES_FOR.get(gt, []) if m not in f.installed and m != "core"):
        for step in steps:  # its pages don't open before it is on
            if step.state == "ready" and step.action and step.action.screen in MODULE_PAGES.get(m, ()):
                step.state = "needs"
                step.needs = [f"Turn on {MODULE_LABEL[m]}"]
    warnings = []
    if len(f.tables) > MAX_PLAN_ASSETS:
        warnings.append(
            f"This goal covers {len(f.tables)} tables. Steps act on the first {MAX_PLAN_ASSETS}; "
            "narrow it to a schema or domain to see every table."
        )
    if goal.unknown:
        warnings.append(
            "Gaia doesn't know " + ", ".join(goal.unknown) + ". It only knows tables in its scope."
        )
    return Plan(goal, steps, f.tables, warnings, summary_only=len(f.tables) > MAX_PLAN_ASSETS)


_ASKS = re.compile(
    r"^(?:(?:please|i|we|gaia|to|want|need|would like|build|make|create|draft|get|me|us|a|an|the|one|new|table|"
    r"summary|of|with|that|has|shows|for)\s+)+",
    re.I,
)


def short_name(said: str) -> str:
    """A project's name out of a goal's sentence: "Build a table of store sales by month, ..." is "Store sales by
    month". The person can change it on the page it opens."""
    text = " ".join(said.split())
    first = re.split(
        r"[,;:.(](?:\s|$)|\s(?:so that|because|from|using|to be)\s", _ASKS.sub("", text) or text
    )[0]
    words = first.split()[:7]
    while len(words) > 1 and words[-1].lower() in {
        "and",
        "or",
        "of",
        "by",
        "the",
        "a",
        "for",
        "with",
        "per",
        "in",
    }:
        words.pop()
    name = " ".join(words) or text[:60]
    return name[:1].upper() + name[1:]


def can_do(step: PlanStep, roles: set[str]) -> bool:
    """An admin may do every step, as on the pages the steps open: one person alone has nobody else to ask."""
    return bool(set(step.roles) & roles) or "admin" in roles


def objects_for_tables(cat: Catalog, tables: list[str]) -> list[ObjRef]:
    return [o for t in tables if (o := cat.get(f"table:{t}"))]
