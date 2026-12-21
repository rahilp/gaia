"""The step plan for a goal, built from live state on every call (spec 3, D-094). Never stored.

Each step says whether it's done, who does it and which screen to open. Nothing here starts a job or saves
anything; "needs" is information, never a gate.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.intent import MAX_PLAN_ASSETS, Goal, GoalType, ObjRef
from gaia.services.intent.catalog import Catalog

WAITING = ("proposed", "needs_owner")
APPROVED = ("approved", "published")
ENGINEER, OWNER, ADMIN = "engineer", "owner", "admin"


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

    def next_step(self) -> PlanStep | None:
        return next((s for s in self.steps if s.state in ("ready", "needs")), None)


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
                "Mention the tables or schemas this is about with @, or pick them below.",
                "You",
                (ENGINEER, OWNER, ADMIN, "viewer"),
            )
        return PlanStep("scope", "Tables in scope", "done", f"{self.n} tables in scope", "Admins", (ADMIN,))

    def module(self, m: str) -> PlanStep | None:
        if m in self.f.installed or m == "core":
            return None
        return PlanStep(
            f"module_{m}",
            f"Install {MODULE_LABEL[m]}",
            "ready",
            f"{MODULE_LABEL[m]} isn't installed here.",
            "Admins",
            (ADMIN,),
            Action("Settings", f"Install {MODULE_LABEL[m]}", {"section": "modules"}),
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
                    "Describe the target table",
                    "ready" if self.t else "needs",
                    "No mapping project uses these tables yet. Gaia can draft the target table for you.",
                    "Engineers",
                    action=Action(
                        "Mapping workbench",
                        "Start a mapping project",
                        {"new_project": True, "sources": self.t, "name": title, "goal": self.goal.text},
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
            PlanStep("project", "Describe the target table", "done", f"Project “{p.get('name')}”", "Engineers"),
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
        return [
            PlanStep(
                "kpi_find",
                "Find KPI definitions",
                "done" if found else ("waiting" if self._running("gaia-kpi-discover") else "ready"),
                f"{sum(self.f.kpi_candidates.values())} candidates found" if found else "Not searched yet",
                "Engineers",
                action=Action("KPI library", "Find KPIs", {"step": "find"}),
                uses_ai=True,
            ),
            PlanStep(
                "kpi_certify",
                "Choose the official version",
                "done" if certified else ("waiting" if waiting else ("ready" if found else "needs")),
                f"{certified} certified" if certified else f"{waiting} waiting for the business owner",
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
    GoalType.QUALITY: ["quality"],
    GoalType.BUILD: ["mapping"],
    GoalType.PIPELINE: ["mapping", "pipelines"],
    GoalType.KPI: ["semantics"],
}


def build_plan(g: Any, cat: Catalog, goal: Goal, facts: Facts | None = None) -> Plan:
    f = facts or gather(g, cat, goal)
    p = _Planner(g, cat, goal, f)
    gt = goal.goal_type
    steps: list[PlanStep] = []
    if gt not in (GoalType.UNCLEAR, GoalType.PIPELINE):
        steps.append(p.scope())
    steps += [s for m in MODULES_FOR.get(gt, []) if (s := p.module(m))]
    if gt == GoalType.DESCRIBE:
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


def can_do(step: PlanStep, roles: set[str]) -> bool:
    return "admin" in roles or bool(set(step.roles) & roles)


def objects_for_tables(cat: Catalog, tables: list[str]) -> list[ObjRef]:
    return [o for t in tables if (o := cat.get(f"table:{t}"))]
