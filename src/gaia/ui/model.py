"""What each app screen shows and does (spec 12.1), without Streamlit, so it is tested like any service.

The Streamlit layer (``gaia.ui.app``) only lays these out. Every action goes through ``ReviewService`` and is
attributed to the signed-in user; module screens exist only for modules registered in ``gaia_install``.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import difflib
import fnmatch
import functools
import hashlib
import inspect
import itertools
import json
import logging
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar, cast

from gaia.adapters.base import Row
from gaia.domain import audit_context, evidence, own_words, rule_words
from gaia.domain.assets import AssetRef
from gaia.domain.audit_context import AuditContext
from gaia.domain.config import check_viewer, is_group
from gaia.domain.enums import ActorType, Role
from gaia.domain.evidence import canonical_time
from gaia.domain.keys import approval_problem as key_problem
from gaia.domain.keys import broken_key, missing_part
from gaia.domain.mapping import AUDIT_COLUMNS
from gaia.domain.nested import ref_of
from gaia.domain.pipelines import area_name
from gaia.domain.review import Actor
from gaia.domain.scrub import (
    error_of_trace,
    has_code_literals,
    no_access,
    plain_error,
    redact_code_literals,
    scrub_error,
)
from gaia.domain.sensitivity import NOT_SENSITIVE, Verdict
from gaia.services import (
    access,
    access_log,
    business_rules,
    items,
    job_state,
    leftout,
    module_setup,
    snapshot,
)
from gaia.services import settings as settings_svc
from gaia.services.access_log import AccessLogUnavailable, Shown
from gaia.services.container import Gaia
from gaia.services.items import ITEM_TYPES
from gaia.services.job_state import JobState, unfinished
from gaia.services.mapping import regroup, texts
from gaia.services.mapping.copies import is_copies
from gaia.services.mapping.filters import leaves_rows
from gaia.services.masking import (
    Sensitivity,
    column_value,
    live_values_cleared,
    mask_rows,
    mask_top_values,
)
from gaia.services.ownership import Ownership, domain_for, owner_for
from gaia.services.profiling import profile_from_rows
from gaia.services.publish import CORRECT_JOB, auto_publish_hook
from gaia.services.review import NO_BULK, SECURITY_ITEMS, ReviewService, approvable_together, formula_author
from gaia.services.roles import everywhere
from gaia.services.rule_inputs import Worked
from gaia.ui import first_reads
from gaia.ui.target_form import TARGET_TYPES, yaml_from_rows  # noqa: F401  (TARGET_TYPES: re-exported)

log = logging.getLogger(__name__)

SCREENS = [
    "Home",
    "Run",
    "Review queue",
    "Review item",
    "Asset",
    "Glossary",
    "Business rules",
    "Column meanings",
    "Quality",
    "Mapping workbench",
    "Match records",
    "Pipelines",
    "KPI library",
    "Governance",
    "Audit",
    "Settings",
    "Help",
]
AUDITOR_SCREENS = ["Audit", "Review item", "Help"]
MODULE_SCREENS = {
    "Quality": "quality",
    "Mapping workbench": "mapping",
    "Match records": "mapping",
    "Pipelines": "pipelines",
    "KPI library": "semantics",
    "Governance": "governance",
    "Glossary": "semantics",
}
PUBLISH_JOB = "gaia-core-publish"
MATCH_JOB = "gaia-map-match"
# Home's to-do list (D-175): what each module puts in front of a person, and the step that opens it.
REVIEW_WORDS: dict[str, tuple[tuple[str, str], ...]] = {
    "core": (
        ("column_meaning", "column meaning"),
        ("table_meaning", "table name"),
        ("table_description", "table description"),
        ("table_key", "table key"),
    ),
    "quality": (("dq_rule", "quality rule"), ("dq_correction", "correction")),
    "mapping": (
        ("mapping", "column mapping"),
        ("map_join", "join"),
        ("map_branch", "source"),
        ("map_filter", "row filter"),
        ("map_aggregation", "roll-up"),
        ("map_precedence", "source order"),
        ("ref_table", "code list"),
    ),
    "pipelines": (
        ("pipeline_artifact", "pipeline"),
        ("pipeline_expectation", "pipeline check"),
        ("pipeline_source", "pipeline source"),
        ("pipeline", "pipeline setup"),
        ("source_system", "system to connect"),
    ),
    "semantics": (("kpi_candidate", "KPI"), ("kpi", "KPI")),
}
# Types that can be assigned to someone but aren't in a module line on Home.
OTHER_WORDS = {
    "business_rule": "business rule",
    "map_artifact": "table's code",
    "match_set": "set of matching rules",
    "gov_control": "access change",
}
# More than one of a thing whose name doesn't just take an "s" at the end.
MANY = {"set of matching rules": "sets of matching rules", "table's code": "tables' code"}
# Drafts that ask their owner something when they wait for the owner; ``question`` has the words.
ASKS = (
    "column_meaning",
    "table_meaning",
    "table_description",
    "dq_rule",
    "mapping",
    "kpi_candidate",
)
REVIEW_STEP = {"semantics": "choose"}
NOT_CARRIED_OUT = {
    "promote": "{} wasn't released to production",
    "full_refresh": "The rebuild for {} didn't work",
    "restore": "The approved code of {} wasn't put back",
    "keep": "The edit of {} wasn't kept",
    "unpause": "{} wasn't started again",
    "run": "The run of {} didn't work",
    "connect": "Gaia couldn't create the load for {}",
}
FAILED_SAYS = "See Jobs for the reason, and to run it again."
# Core's jobs that look after the audit log: a page about what columns mean has nothing to do with them
AUDIT_JOBS = ("gaia-core-audit-verify", "gaia-core-audit-archive")
MODULE_SCREEN = {
    "core": "Column meanings",
    "quality": "Quality",
    "mapping": "Mapping workbench",
    "pipelines": "Pipelines",
    "semantics": "KPI library",
    "governance": "Governance",
}
# Steps only a person can take when nothing waits for review. The others are Gaia's own jobs.
PERSON_STEPS = {
    "core": ("scope", "sync"),
    "quality": ("fix",),
    "mapping": ("project", "build"),
    "pipelines": ("dev", "release"),
    "semantics": ("choose",),
    "governance": ("who",),
}
# Home's path (D-218): each module in the words of what it is for, in the order the work builds up
JOURNEY = (
    ("core", "Review meanings"),
    ("quality", "Check data quality"),
    ("governance", "Set access"),
    ("mapping", "Map and combine data"),
    ("semantics", "Agree on KPIs"),
    ("pipelines", "Run pipelines"),
)
MODULE_NAMES = {
    "quality": "Data quality",
    "mapping": "Mapping",
    "pipelines": "Pipelines",
    "semantics": "KPIs",
    "governance": "Governance",
}
# How Home says each of them: what to do, and why it matters now.
STEP_WORDS = {
    ("core", "scope"): ("Choose the tables Gaia should read", "Drafting starts once tables are chosen."),
    ("core", "sync"): (
        "Check changes made outside Gaia",
        "Approved text was changed in the catalog. Keep the change or restore the approved text.",
    ),
    ("quality", "fix"): ("Look at the rules that fail", "Some data breaks an approved rule."),
    ("mapping", "project"): (
        "Describe a table you want to build",
        "Gaia then maps it from the data you have.",
    ),
    ("mapping", "build"): (
        "Read the code for your new tables",
        "Tables are built after their code is approved.",
    ),
    ("pipelines", "dev"): ("Test your pipelines in dev", "Dev tests never touch production tables."),
    ("pipelines", "release"): ("Release your pipelines", "They run in dev but aren't in production yet."),
    ("semantics", "choose"): (
        "Choose the official version of your KPIs",
        "Some were approved without an official version.",
    ),
    ("governance", "who"): (
        "Choose who approves access changes",
        "Needed before access to data can be changed.",
    ),
}
CODEGEN_INPUTS = ("mapping", "map_join", "map_branch", "map_filter", "map_aggregation", "map_precedence")
CORE_SETUP_JOB = "gaia-core-setup"
RESET_SLOW_MINUTES = 20  # when its run can't be read, a reset older than this has most likely stopped
GOV_APPLY_JOB = "gaia-gov-apply"
MODULES = ("quality", "mapping", "semantics", "pipelines", "governance")


# What a module needs set before it's turned on: (setting path, where it is in Settings).
TARGET_SETTING = {
    "mapping": ("mapping.target_schema", "Modules → Mapping → Write mapped tables to"),
    "semantics": ("semantics.metric_view_schema", "Modules → KPIs → Publish metric views to"),
    "pipelines": ("pipelines.prod_schema", "Modules → Pipelines → Production tables go to"),
    "governance": ("governance.policy_schema", "Modules → Governance → Where mask functions live"),
}


def _n(n: int, one: str) -> str:
    return f"{n:,} {one if n == 1 else MANY.get(one, one + 's')}"


def _kinds(by_type: dict[str, int], *, asking: bool = False) -> str:
    """ "6 column meanings, 2 rules and 2 KPIs"; more than three kinds are said as drafts."""
    one = dict(w for words in REVIEW_WORDS.values() for w in words)
    if asking:  # the question is about the column itself
        one["column_meaning"] = "column"
    kinds: Counter[str] = Counter()
    for t, n in by_type.items():
        kinds[one.get(t) or OTHER_WORDS.get(t, "draft")] += n
    if len(kinds) > 3:
        return _n(sum(kinds.values()), "draft")
    said = [_n(n, w) for w, n in kinds.most_common()]
    return " and ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)


def _by_whom(item_type: str, row: Row, hist: list[Row]) -> Row:
    """The row as it is shown. Gaia's reasons and its percentage are about Gaia's words, so a text that a person
    wrote says who wrote it instead (texts changed before this was kept with the change are found by their versions)."""
    fields = own_words.TEXT_OF.get(item_type)
    if not fields or own_words.by_a_person(item_type, row):
        return row
    same: Row = row
    for h in sorted(hist, key=lambda h: -int(h.get("version") or 0)):
        if int(h.get("version") or 0) > int(row.get("version") or 0):
            continue
        if any(str(h.get(k) or "") != str(row.get(k) or "") for k in fields):
            break
        same = h
    by = str(same.get("proposed_by") or "")
    if not by.startswith("user:") or int(same.get("version") or 1) <= 1:
        return row
    wrote = own_words.WROTE.format(who=by.removeprefix("user:"))
    return {**row, "evidence_json": items.dumps([wrote]), "rationale": None}


def _whose(rows: list[Row], own: str, me: set[str] | None = None) -> str:
    """Who these items are assigned to, for the person ``own``: them, their groups, or some of each. ``me``:
    every name this person goes by; an item sent to none of them is theirs because they own its table."""
    if me and any(str(r.get("assigned_to") or "").lower() not in me for r in rows):
        return "About tables you decide on."
    groups = sorted({str(r["assigned_to"]) for r in rows if str(r["assigned_to"]).lower() != own.lower()})
    if not groups:
        return "Assigned to you."
    theirs = f"to {groups[0]}, a group you're in." if len(groups) == 1 else "to groups you're in."
    alone = sum(1 for r in rows if str(r["assigned_to"]).lower() == own.lower())
    return f"{alone} assigned to you, the rest {theirs}" if alone else f"Assigned {theirs}"


def needs_answer(item_type: str, row: Row) -> bool:
    """Whether a waiting draft is a question: Gaia wrote one on it, or found several ways to calculate a KPI. The
    one place that says so, for Home, the questions box on To review and Meanings, and the chips. A draft that only
    went to its owner because Gaia isn't sure is one to review."""
    if str(row.get("question_for_owner") or "").strip():
        return True
    return item_type == "kpi_candidate" and row.get("status") == "needs_owner"


def question(item_type: str, row: Row) -> str:
    """What a waiting draft asks its owner, in words. Empty for a draft that only needs a review: Home and the
    review pages keep the two apart, "answer" for a question and "review" for the rest (D-203)."""
    if asked := str(row.get("question_for_owner") or "").strip():
        return asked
    if row.get("status") != "needs_owner" or item_type not in ASKS:
        return ""
    if item_type == "kpi_candidate":
        n = len(_loads(row.get("variants_json"), []) or [])
        if n > 1:
            return f"{n} versions are in use. Which one is official?"
        return "Is this the official formula?"
    name = str(row.get("business_name") or "")
    others = [
        str(a.get("business_name") or "")
        for a in _loads(row.get("alternatives_json"), []) or []
        if isinstance(a, dict)
    ]
    other = next((x for x in others if x and x.lower() != name.lower()), "")
    if name and other:
        return f"Should this be called “{name}” or “{other}”?"
    return "Is this draft right? It needs someone who knows the data."


_WILD = re.compile(r"[*?\[\]]")


def _few(names: list[str], show: int = 3) -> str:
    return ", ".join(names[:show]) + (f" and {len(names) - show} more" if len(names) > show else "")


DATABRICKS_OWN = (
    "system",
    "samples",
    "__databricks_internal",
)  # catalogs Databricks makes; no company's data


def scope_picks(include: list[str]) -> tuple[list[str], list[str]]:
    """Split scope patterns into what the table picker can show and the rest ("Advanced").

    The picker writes three shapes: `cat.*` (a whole catalog), `cat.schema.*` (a whole schema) and
    `cat.schema.table`. Both wildcard shapes take in tables added later. Anything else stays a typed pattern.
    """
    picks: list[str] = []
    other: list[str] = []
    for p in include:
        parts = p.lower().split(".")
        names = list(parts)
        while names and names[-1] == "*":
            names.pop()
        if not names or any(not x or _WILD.search(x) for x in names):
            other.append(p)
        elif parts in ([names[0], "*"], [names[0], "*", "*"]):
            picks.append(f"{names[0]}.*")  # cat.*.* means the same as cat.*
        elif len(parts) == 3:
            picks.append(".".join(parts))  # cat.schema.* or cat.schema.table
        else:
            other.append(p)
    return picks, other


def _where(pattern: str) -> str:
    """The schema a pattern of tables names, else its catalog, else ""."""
    parts = [x.strip() for x in pattern.split(".")[:2]]
    if len(pattern.split(".")) < 2 or any(ch in parts[0] for ch in "*?["):
        return ""
    return parts[0] if any(ch in parts[1] for ch in "*?[") else ".".join(parts)


def _whole(pattern: str) -> str:
    """A scope pattern as catalog.schema.table: `cat.*` takes in every schema and table of the catalog."""
    return pattern if pattern == "*" else ".".join([*pattern.split("."), "*", "*"][:3])


def _fits(table: str, pattern: str) -> bool:
    return fnmatch.fnmatch(table.lower(), pattern.strip().lower())


def plain_scope(patterns: Iterable[str]) -> set[str]:
    """The patterns in one spelling, to compare two lists: `cat.*.*` and `cat.*` take in the same tables."""
    picks, other = scope_picks([str(p) for p in patterns])
    return {p.lower() for p in (*picks, *other)}


def tables_in(tree: dict[str, dict[str, list[str]]], include: list[str], exclude: list[str]) -> int:
    """How many listed tables a scope takes in."""
    from gaia.domain.assets import Scope

    sc = Scope(include=include, exclude=exclude)
    return sum(
        sc.matches(f"{c}.{s}.{t}") for c, schemas in tree.items() for s, ts in schemas.items() for t in ts
    )


def _job_missing(job: str) -> str:
    """A job the app couldn't start: not deployed, or the app has no CAN_MANAGE_RUN on it."""
    return (
        f"Nothing was started: the {job} job is not deployed, or the app is not allowed to run "
        "it. Ask whoever installed Gaia to run `make upgrade` once."
    )


def _touches_audit(migs: list[Any], applied: int) -> bool:
    """A pending migration changes an append-only audit table (with audit.audit_schema only its admins can)."""
    from gaia.domain.evidence import APPEND_ONLY_TABLES

    for mig in migs:
        if mig.number > applied:
            text = mig.path.read_text()
            if any(re.search(rf"\b{t}\b", text) for t in APPEND_ONLY_TABLES):
                return True
    return False


def _dump(obj: Any) -> dict[str, Any]:
    return obj.model_dump() if hasattr(obj, "model_dump") else {}


def _dig(obj: Any, path: str) -> Any:
    for part in path.split("."):
        obj = getattr(obj, part, None)
    return obj


def _version(v: str) -> tuple[int, ...]:
    """'0.2.10' -> (0, 2, 10); anything unparsable counts as 0."""
    import re

    return tuple(int(x) for x in re.findall(r"\d+", v.split("+")[0])[:3]) or (0,)


PIPELINE_INCIDENTS = {"pipeline_failed", "cost_cap", "schema_change_blocked"}
WAITING = ("proposed", "needs_owner")
YES_NO = {"y", "n", "yes", "no", "true", "false", "t", "f", "1", "0", "1.0", "0.0"}
# Words that say how a KPI is calculated, not what it is about
_CALCULATING = """a an the of per and or in on by for from to with over is are it that which this our we all every
each any total average avg mean median number count counted sum add adds added up amount value share rate ratio percent
percentage divided divide minus plus times multiplied calculated how many much where when only than rows row
year month week day yearly monthly weekly daily today last highest lowest max min"""
CALCULATING = frozenset(_CALCULATING.split())
# Words in the name of a column that says how a row was loaded or kept, which is no KPI of the business
TECHNICAL = frozenset(
    {
        "deleted",
        "delete",
        "tombstone",
        "etl",
        "elt",
        "cdc",
        "ingest",
        "ingested",
        "ingestion",
        "loaded",
        "sync",
        "synced",
        "processed",
        "batch",
        "hash",
        "checksum",
        "current",
        "latest",
        "archived",
        "dummy",
        "test",
        "fivetran",
        "airbyte",
        "dbt",
        "dlt",
        "metadata",
    }
)
KPI_DAY = 1800.0  # seconds the numbers of a table's KPIs are kept
DONE = ("approved", "published")
# Items approved straight from a list. Generated code and KPI versions need their full page (code to read,
# versions to choose between), so lists only link to them.
INLINE_APPROVE = {
    "column_meaning",
    "table_meaning",
    "table_description",
    "table_key",
    "dq_rule",
    "mapping",
    "map_join",
    "kpi",
    "map_branch",
    "map_filter",
}


@dataclass(frozen=True)
class Step:
    """One step of a module's guided flow (D-062). ``done`` drives the progress bar and which step opens."""

    key: str
    title: str
    done: bool
    status: str


@dataclass(frozen=True)
class RunnableJob:
    """A Gaia job people start from the app (the Jobs screen and buttons on module screens)."""

    job: str
    module: str
    label: str
    what: str
    per_pipeline: bool = False  # started from the Pipelines screen with the pipeline's id
    admin_only: bool = False


def publish_reason(error: str) -> str:
    """A platform error as one sentence a reviewer can act on."""
    import re

    from gaia.services.semantics.sql import formula_error

    if "UNRESOLVED_COLUMN" in error and "[dimensions." not in error:
        return f"The formula can't be calculated. {formula_error(error)}"

    first = error.strip().splitlines()[0] if error.strip() else "unknown error"
    dim = re.search(r"\[dimensions\.`?([\w]+)`?\.expr\]", error)
    measure = re.search(r"\[measures\.`?([\w]+)`?\.expr\]", error)
    text = re.sub(r"^\[[A-Z0-9_.]+\]\s*", "", first)
    text = re.sub(r"\s*SQLSTATE: \w+\.?|;?\s*line \d+,? pos \d+;?", "", text).strip()
    shown = re.search(r"==\n(.+)\n", error)
    if dim:
        what = shown.group(1).strip() if shown else dim.group(1)
        return (
            f"Databricks couldn't read the dimension “{what}”: "
            f"{text[:1].lower() + text[1:].rstrip('.')}. Choose the columns to break it down by "
            "below, then publish again."
        )
    if measure:
        return f"Databricks couldn't read the calculation for “{measure.group(1).replace('_', ' ')}” ({text}). Fix it below."
    if "PERMISSION" in error.upper() or "PRIVILEGE" in error.upper():
        return f"Gaia isn't allowed to create the metric view ({text}). An admin needs to run the grants in Settings → Grants."
    if error.startswith("metric view returns"):
        return f"The published view gives a different number than the official calculation: {error}."
    return text[:300]


# The platform jobs a recorded job may be running in, in the order to try: some run as a task of another job.
PLATFORM_JOBS = {
    "gaia-core-profile": ["gaia-core-discover"],
    "gaia-core-infer-meanings": ["gaia-core-infer-meanings", "gaia-core-discover"],
    "gaia-dq-monitor": ["gaia-dq-run"],
}

RUNNABLE_JOBS = [
    RunnableJob(
        "gaia-core-discover",
        "core",
        "Find and describe tables",
        "Finds the tables you chose, reads a sample and drafts what each column means.",
    ),
    RunnableJob(
        "gaia-core-infer-meanings",
        "core",
        "Re-run column meanings",
        "Proposes meanings again for columns that changed, failed or ran out of budget.",
    ),
    RunnableJob(
        PUBLISH_JOB,
        "core",
        "Publish approved items",
        "Writes approved meanings, rules and KPIs to the catalog now, and builds the new tables whose code is approved.",
    ),
    RunnableJob(
        "gaia-core-drift",
        "core",
        "Check for outside changes",
        "Finds comments and KPIs changed outside Gaia and sends them to their owners.",
    ),
    RunnableJob(
        "gaia-core-audit-verify",
        "core",
        "Check audit log now",
        "Checks seals and platform history, then seals what's due.",
        admin_only=True,
    ),
    RunnableJob(
        "gaia-core-audit-archive",
        "core",
        "Archive now",
        "Writes today's sealed evidence to the archive.",
        admin_only=True,
    ),
    RunnableJob(
        "gaia-dq-draft",
        "quality",
        "Draft quality rules",
        "Drafts rules for the tables you chose and tests each one on current data.",
    ),
    RunnableJob(
        "gaia-dq-run",
        "quality",
        "Run approved rules",
        "Runs approved rules (no AI), scores tables and looks for anomalies.",
    ),
    RunnableJob(
        CORRECT_JOB,
        "quality",
        "Update corrected tables",
        "Puts approved corrections in the corrected tables, and takes out the ones someone took back.",
    ),
    RunnableJob(
        "gaia-map-propose",
        "mapping",
        "Propose mappings",
        "Proposes source columns and joins for every mapping project.",
    ),
    RunnableJob(
        "gaia-map-codegen",
        "mapping",
        "Generate code",
        "Writes and checks the transform code once mappings and joins are approved.",
    ),
    RunnableJob(
        MATCH_JOB,
        "mapping",
        "Match records",
        "Finds the same records in different systems, drafts how to match them, and updates "
        "tables with approved rules.",
    ),
    RunnableJob(
        "gaia-pipe-draft",
        "pipelines",
        "Draft pipelines",
        "Turns approved mappings into pipeline code and checks, one pipeline per subject area. Deploys nothing.",
    ),
    RunnableJob(
        "gaia-pipe-harvest",
        "pipelines",
        "Collect pipeline runs",
        "Reads every deployed pipeline's runs into Gaia: rows, quality results, costs and incidents.",
    ),
    RunnableJob(
        "gaia-pipe-drift",
        "pipelines",
        "Check deployed pipeline code",
        "Compares the code running in each environment with the approved code.",
    ),
    RunnableJob(
        "gaia-pipe-validate",
        "pipelines",
        "Test the pipeline",
        "Deploys the definition to dev and checks it without writing data; estimates cost.",
        per_pipeline=True,
    ),
    RunnableJob(
        "gaia-pipe-deploy",
        "pipelines",
        "Deploy to dev",
        "Deploys the approved code to dev, runs it once and reconciles row counts.",
        per_pipeline=True,
    ),
    RunnableJob(
        "gaia-pipe-release",
        "pipelines",
        "Check the release",
        "Follows the promotion pull request and records when it merges.",
        per_pipeline=True,
    ),
    RunnableJob(
        "gaia-pipe-act",
        "pipelines",
        "Carry out approved actions",
        "Promotes, refreshes, restores or resumes a pipeline after a person approved it.",
        per_pipeline=True,
    ),
    RunnableJob(
        "gaia-kpi-discover",
        "semantics",
        "Find KPIs",
        "Finds KPI versions in query history, dashboards and reports.",
    ),
    RunnableJob(
        "gaia-gov-scan",
        "governance",
        "Check who can see data",
        "Finds sensitive columns without a mask, groups that are too broad, and changes made outside Gaia. "
        "Changes nothing.",
    ),
    RunnableJob(
        GOV_APPLY_JOB,
        "governance",
        "Apply approved access changes",
        "Runs the masks, filters, grants and owner changes that the security role approved.",
    ),
]


def _loads(v: Any, default: Any = None) -> Any:
    return items.loads(v, default)


def _month_start() -> str:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def remask_on_approval(g: Gaia, item_type: str, row: Row) -> None:
    """An approved meaning that makes a column sensitive re-masks its stored profile (D-119)."""
    remask_on_approvals(g, item_type, [row])


def remask_on_approvals(g: Gaia, item_type: str, rows: list[Row]) -> None:
    """The same for meanings approved together, which reads each table once instead of once per column."""
    if item_type != "column_meaning" or not rows:
        return
    from gaia.services.masking import Sensitivity, remask_profile_column

    sens, profiles = Sensitivity(g, describe=False), {}  # type: ignore[var-annotated]
    for row in rows:
        try:
            remask_profile_column(
                g, str(row["asset_id"]), str(row["column_name"]), sens=sens, profiles=profiles
            )
        except Exception as e:  # never blocks an approval; setup re-masks everything
            log.warning("couldn't mask a column after its approval: %s", scrub_error(e, 200))


_TABLE_GONE = re.compile(r"(TABLE_OR_VIEW|SCHEMA)_NOT_FOUND|no such table", re.I)


class PublishTrigger:
    """On Databricks the app has no rights on customer tables: approvals start the publish job, at most
    once per ``min_interval_s`` (the job publishes everything pending; spec 8.10).

    ``aside``: the page doesn't wait for it (D-228). Masking the profile, looking for a waiting run and starting
    one took five of the twelve seconds an approval took, and the approval is already saved by then."""

    def __init__(self, g: Gaia, min_interval_s: float = 20.0, *, aside: bool = False) -> None:
        self.g = g
        self.aside = aside
        self.min_interval_s = min_interval_s
        self._last = 0.0
        self._lock = threading.Lock()
        self._later: threading.Timer | None = None
        self._starting = threading.Lock()  # one looks for a waiting run and starts one before the next looks
        self.runs: list[str | None] = []

    def __call__(self, item_type: str, row: Row) -> None:
        if item_type == "gov_control":
            # Each approval starts its own run (they queue): a skipped one would wait for the next approval
            self._start(GOV_APPLY_JOB, item_type, row)
            return
        if self.g.cfg.publish.mode != "auto_on_approve":
            return
        self.many(item_type, [row])

    def many(self, item_type: str, rows: list[Row]) -> None:
        """Items approved together (D-227): their tables are read once, and one run publishes them all."""
        if self.g.cfg.publish.mode != "auto_on_approve" or not rows:
            return
        if self.aside:
            snapshot.aside(lambda: self._quietly(lambda: self._publish(item_type, rows)), "gaia-publish")
        else:
            self._publish(item_type, rows)

    def _quietly(self, do: Callable[[], None]) -> None:
        try:
            do()
        except Exception as e:  # the next approval or the job's schedule publishes them
            log.warning("couldn't start publishing: %s", scrub_error(e, 200))

    def _publish(self, item_type: str, rows: list[Row]) -> None:
        remask_on_approvals(self.g, item_type, rows)
        if item_type == "dq_correction" and self._correct(rows[-1]):
            return
        with self._lock:
            wait = self.min_interval_s - (time.monotonic() - self._last) if self._last else 0.0
            if wait > 0:
                # The run that started may already have read what is approved, so this one needs another
                if self._later is None:
                    ctx = contextvars.copy_context()
                    self._later = threading.Timer(wait, ctx.run, args=(self._catch_up, item_type, rows[-1]))
                    self._later.daemon = True
                    self._later.start()
                return
            self._last = time.monotonic()
        self._start_unless_waiting(item_type, rows[-1])

    def _correct(self, row: Row) -> bool:
        """A correction that is approved or taken back has a short run of its own: ``gaia-core-publish`` can be busy
        for a quarter of an hour, and a corrected copy is read meanwhile. False when that job isn't installed yet."""
        find = getattr(self.g.runtime, "job_id", None)
        if callable(find) and find(CORRECT_JOB, strict=False) is None:
            return False
        with self._starting:
            if not self._waiting(CORRECT_JOB):
                self._start(CORRECT_JOB, "dq_correction", row)
        return True

    def _start_unless_waiting(self, item_type: str, row: Row) -> None:
        if item_type == "dq_correction" and self._correct(row):
            return
        with self._starting:
            if not self._waiting():
                self._start(PUBLISH_JOB, item_type, row)

    def _catch_up(self, item_type: str, row: Row) -> None:
        with self._lock:
            self._later, self._last = None, time.monotonic()
        try:
            self._start_unless_waiting(item_type, row)
        except Exception as e:  # the next approval or the job's schedule publishes them
            log.warning("couldn't start publishing: %s", scrub_error(e, 200))

    def withdraw(self, item_type: str, row: Row) -> None:
        """Not skipped for being soon after another: the run an approval started a moment ago may already have
        read what is undone now. Skipped only when a run is still waiting to start, which reads it afresh."""
        if self.g.cfg.publish.mode != "auto_on_approve":
            return

        def go() -> None:
            self._start_unless_waiting(item_type, row)

        if self.aside:
            snapshot.aside(lambda: self._quietly(go), "gaia-withdraw")
        else:
            go()

    def _waiting(self, job: str = PUBLISH_JOB) -> bool:
        """A publish run is already waiting to start (D-197). Sixty approvals in a few minutes used to start
        some twenty runs, each on its own compute, one after another; the one that is waiting publishes them
        all. A run that has started doesn't count: it may have read before this approval."""
        check = getattr(self.g.runtime, "job_waiting", None)
        if not callable(check):
            return False
        try:
            return bool(check(job))
        except Exception as e:  # can't tell: start one, as before
            log.warning("couldn't see whether a publish run is waiting: %s", scrub_error(e, 200))
            return False

    def _start(self, job: str, item_type: str, row: Row) -> None:
        from gaia.domain import audit_context
        from gaia.services.items import ITEM_TYPES
        from gaia.services.platform_writes import platform_write

        who = audit_context.current().principal or "gaia:app"
        t = ITEM_TYPES.get(item_type)
        with platform_write(
            self.g.store,
            actor=who,
            actor_type=ActorType.USER if "@" in who else ActorType.SERVICE,
            entity_type=item_type,
            entity_id=str(row.get(t.id_col) if t else ""),
            op="trigger_job",
            target={"object": f"job {job}", "kind": "job"},
        ) as w:
            run = self.g.runtime.trigger_job(job)
            w.note(run_id=run)
        self.runs.append(run)


def on_approved_hook(g: Gaia) -> Any:
    if g.cfg.adapter == "databricks":
        return PublishTrigger(g, aside=True)
    publish = auto_publish_hook(g)

    def hook(item_type: str, row: Row) -> None:
        if item_type == "gov_control":
            _apply_controls_here(g)
        else:
            publish(item_type, row)

    return hook


def _apply_controls_here(g: Gaia) -> None:
    """Locally there is no job to start, so the apply job's work runs in place."""
    from gaia.jobs.governance import job_apply

    job_apply(g)


VALUES_WITHHELD = (
    f"Sample values are hidden. Only {access.WHO_SEES} can see them. Evidence can still name "
    "a code, such as a status, if it isn't personal."
)
WHOLE_FORMULA = "(formula)"  # stands for columns Gaia can't name
VALUES_UNLOGGED = (
    "This view could not be recorded, so its values are hidden. An admin may need to finish setup."
)


_RAW_VALUE_COLS = frozenset(
    {"dryrun_samples_json", "variants_json", "evidence_json", "files_json", "diff_text"}
)


def _auditor_safe(obj: Any, key: str = "") -> Any:
    """An auditor's copy of an item (D-144): value keys emptied, quoted literals in code replaced. Types stay,
    so the page renders as usual."""
    from gaia.domain.redact import VALUE_KEYS, _is_code

    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            name = str(k).lower()
            if name in VALUE_KEYS and v not in (None, "", [], {}):
                out[k] = [] if isinstance(v, list | tuple) else {} if isinstance(v, dict) else "<withheld>"
            else:
                out[k] = _auditor_safe(v, name)
        return out
    if isinstance(obj, list | tuple):
        return [_auditor_safe(x, key) for x in obj]
    if isinstance(obj, str) and key and _is_code(key) and has_code_literals(obj):
        return redact_code_literals(obj)
    return obj


HOW_MANY = "n"  # in the rows of a "no two rows alike" rule: how many have that value
ONE_COLUMN_RULES = (
    "accepted_values",
    "pattern",
    "max_length",
    "range",
    "not_null",
    "not_future",
    "referential",
)
HISTORY_COLS = ("version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note")
CODE_WITHHELD = f"Quoted values are hidden. Only {access.WHO_SEES} can see them."


@dataclass
class _ValueView:
    """One block of customer values an item page shows (D-123)."""

    purpose: str
    asset: str | None
    shown: list[Shown]
    row_count: int
    withhold: Callable[[], None]
    # fields the review editor must not offer: their shown text is masked, saving it would store the masks
    locks: tuple[str, ...] = ()
    # every table the values can come from, when it isn't one: seeing them needs a role on each (D-227)
    assets: tuple[str, ...] | None = None


def _split(v: Any) -> list[str]:
    if isinstance(v, list | tuple):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v or "").replace("\n", ",").split(",") if x.strip()]


C = TypeVar("C")

# Every public AppModel method that changes something: refused for auditors, who are read-only (D-144).
# Things in the audit log that aren't reviewed, so items.ITEM_TYPES doesn't have them: their table and id
_NAMED_BY = {
    "map_project": ("gaia_map_projects", "project_id"),
    "dq_incident": ("gaia_dq_incidents", "incident_id"),
}


def _audit_name(kind: str, r: Row) -> str:
    """The table, column or name an audit row is about, without the catalog."""

    def short(x: Any) -> str:
        parts = str(x or "").split(".")
        return ".".join(parts[-2:])

    if r.get("target_entity"):
        return ".".join(str(x) for x in (r["target_entity"], r.get("target_column")) if x)
    if kind in ("kpi", "business_rule", "ref_table", "pipeline", "map_project"):
        return str(r.get("name") or "")
    if kind == "kpi_candidate":
        return str(r.get("kpi_name") or "")
    if kind == "pipeline_expectation":  # its description can quote a value, its name can't
        return f"{r.get('dataset')}: {str(r.get('expectation_name') or '').replace('_', ' ')}"
    if kind == "pipeline_artifact":
        return f"{str(r.get('pipeline_id') or '').removeprefix('pl:')} pipeline"
    if kind == "table_key" and r.get("ref_asset"):
        return f"{short(r.get('asset_id'))} to {short(r['ref_asset'])}"
    return ".".join(str(x) for x in (short(r.get("asset_id")), r.get("column_name")) if x)


WRITE_ACTIONS = frozenset(
    {
        "answer_question",
        "ask_again",
        "confirm_guesses",
        "dont_know",
        "pass_on",
        "use_dictionary",
        "start_due_drafts",
        "reset_demo",
        "continue_demo_reset",
        "approve",
        "reject",
        "undo_decisions",
        "undo_kpi_change",
        "change_item",
        "fix_grouping",
        "retire_item",
        "take_back",
        "reopen_item",
        "send_to_owner",
        "ask",
        "reassign",
        "choose_again",
        "approve_ref_values",
        "reply",
        "reopen_kpi",
        "bulk_approve",
        "approve_confident",
        "start_job",
        "cancel_job",
        "cancel_queued",
        "start_pipeline_job",
        "request_pipeline_action",
        "draft_system",
        "approve_refresh_history",
        "set_incident",
        "assign_incident",
        "import_rules",
        "write_rule",
        "try_rule_again",
        "draft_rule",
        "run_for_table",
        "run_for_tables",
        "draft_target",
        "set_project_archived",
        "generate_code",
        "revise_join",
        "fix_join",
        "add_row_filter",
        "add_join",
        "add_up_first",
        "draft_row_filter",
        "set_no_match",
        "settle_condition",
        "save_ref_values",
        "import_target_yaml",
        "create_mapping_project",
        "fix_target",
        "propose_project",
        "fix_kpi",
        "find_kpi_fix",
        "accept_kpi_fix",
        "withdraw_kpi",
        "define_kpi",
        "draft_kpi",
        "ask_to_release",
        "certify",
        "save_settings",
        "save_settings_all",
        "send_test_message",
        "reset_settings",
        "revert_settings",
        "save_scope",
        "check_scope_grants",
        "test_endpoints",
        "module_action",
        "import_glossary",
        "save_term",
        "delete_term",
        "save_ownership",
        "route_to_stewards",
        "add_role",
        "approve_checks",
        "approve_code_and",
        "approve_controls",
        "delete_set_aside",
        "remove_role",
        "set_roles",
        "propose_business_rule",
        "answer_rule_question",
        "draft_business_rules",
        "regenerate_description",
        "write_description",
        "rerun_inference",
        "turn_masking_off",
        "turn_masking_on",
        "finish_setup",
        "apply_update",
        "acknowledge_finding",
        "set_secret",
        "save_schedules",
        "approve_models",
        "acknowledge_sensitive_copies",
        "propose_control",
        "propose_control_removal",
        "propose_control_again",
        "genie_again",
        "genie_share",
        "apply_dq_fix",
        "apply_dq_fixes",
        "dismiss_dq_fix",
        "propose_correction",
        "use_corrected",
        "use_corrected_kpis",
        "decide_match",
        "add_match",
        "start_match_by_hand",
        "save_match_plan",
    }
)
# Every other public method: reads (the classification test keeps the two lists complete).
READ_ACTIONS = frozenset(
    {
        "failing_query",
        "pipeline_narrows",
        "rows_by_code",
        "rows_gone",
        "tables_without_join",
        "join_columns",
        "rows_back",
        "tables_going",
        "values_changing",
        "open_copies",
        "running_tables",
        "leaves_production",
        "not_ready",
        "loads_until_released",
        "suggest_landing",
        "not_there",
        "after_system",
        "grouping_sql",
        "columns_like",
        "decided_rules",
        "rows_left_out",
        "rebuild_loses",
        "after_note",
        "rule_matches",
        "rule_rows",
        "rule_question",
        "rule_doubts",
        "rule_sql",
        "key_rows",
        "tables_called",
        "matches_of",
        "answers_given",
        "asked",
        "lists_in",
        "questions_count",
        "questions_progress",
        "rests_on",
        "seen_values",
        "values_in",
        "can_connect",
        "connector_name",
        "connectors",
        "download_system",
        "match_system",
        "systems",
        "demo_selected",
        "demo_reset",
        "demo_reset_unfinished",
        "setup_state",
        "job_busy",
        "decides",
        "wrote",
        "is_me",
        "next_pipeline",
        "sees_values_as",
        "can_pass_on",
        "cannot_decide",
        "shut_out",
        "asker",
        "closed_schemas",
        "approved_by_gaia",
        "genie_space",
        "dq_fixes",
        "dq_corrections",
        "correction_effect",
        "mapping_on_corrected",
        "corrections_waiting",
        "corrected_tables",
        "correction_options",
        "audit_item_names",
        "my_tables",
        "undescribed",
        "due_drafts",
        "job_notes",
        "needs_you",
        "waiting_counts",
        "waiting_in",
        "pipelines_ahead",
        "modules_ahead",
        "journey",
        "corrected_readers",
        "kpis_on_corrected",
        "search_index",
        "ask_help",
        "help_admins",
        "next_waiting",
        "access_approvers",
        "who_else_approves_access",
        "matches_a_table",
        "last_admin",
        "connection_seen",
        "catalog_owner",
        "settings_defaults",
        "masked_by_gaia",
        "alone",
        "can_approve_access",
        "access_changes_need",
        "suggest_targets",
        "suggest_protection",
        "who_to_fix",
        "who_really_sees",
        "where_rejected",
        "access_groups",
        "mask_ways",
        "controls_to_approve",
        "not_in_databricks",
        "can_fix",
        "try_change",
        "code_behind",
        "build_stopped",
        "built_before",
        "rows_aside",
        "code_changes",
        "two_to_release",
        "can_propose_access",
        "column_types",
        "governance",
        "matches",
        "match_columns",
        "match_tables",
        "match_pairs",
        "match_pair_values",
        "match_pair_labels",
        "match_groups",
        "may_decide_match",
        "approval_exceptions",
        "approved_names",
        "archive_manifests",
        "audit_download_all",
        "can_finish_setup",
        "get_started",
        "scope_catalog",
        "built_tables",
        "schedules",
        "secret_scope",
        "updates",
        "last_setup_run",
        "last_module_action",
        "verify_archive",
        "asset",
        "asset_lineage",
        "assets",
        "audit_context",
        "audit_download",
        "audit_integrity",
        "audit_sources",
        "audit_status",
        "audit_view",
        "business_rules",
        "rules_written_out",
        "can_approve_history_loss",
        "can_audit",
        "can_bulk",
        "can_create_mapping_project",
        "can_define_kpi",
        "can_describe",
        "can_download_values",
        "can_download_pipeline",
        "can_edit_glossary",
        "can_edit_rules",
        "can_hand_on",
        "can_run_jobs",
        "can_share_genie",
        "publish_wait",
        "can_view_values",
        "command",
        "download_dqx",
        "download_grant_script",
        "download_mapping_document",
        "download_pipeline_bundle",
        "download_rules",
        "download_text",
        "download_mapping_code",
        "drift_for",
        "evidence_pack",
        "glossary",
        "grant_script",
        "grant_links",
        "grant_reach",
        "retention_sql",
        "home",
        "installed",
        "modules_off",
        "is_admin",
        "item",
        "item_counts",
        "code_fixes",
        "job_principal",
        "join_advice",
        "kpi_brief",
        "kpi_numbers",
        "download_kpi_brief",
        "kpi_columns",
        "kpi_dims",
        "kpi_library",
        "kpi_publishing",
        "kpis_in_use",
        "kpi_tables",
        "suggest_kpis",
        "column_names",
        "kpi_fit",
        "kpi_value",
        "kpi_change",
        "kpis_today",
        "kpis_about",
        "kpi_unit",
        "keeps_units",
        "kpi_waits",
        "kpi_copies_next",
        "kpi_table_key",
        "kpi_copies",
        "kpi_uses",
        "kpi_like",
        "kpi_counts",
        "kpi_beside",
        "kpi_words",
        "rule_table_for",
        "failing_rows",
        "rule_advice",
        "tight_ranges",
        "owner_note",
        "problem_words",
        "problems",
        "late_problems",
        "owner_name",
        "unchecked_rules",
        "newest_results",
        "last_run",
        "last_finished",
        "failing_rules",
        "rules_to_fix",
        "last_stats",
        "release_ask",
        "pipeline_of",
        "runs_in_production",
        "outside_pipelines",
        "in_catalog",
        "to_catalog",
        "outside_changes",
        "legal_hold",
        "mapping_projects",
        "key_card",
        "mapping_columns",
        "mapping_column_names",
        "source_choices",
        "key_gap",
        "key_shares",
        "texts_to_check",
        "mapping_waiting",
        "name_from_sources",
        "existing_tables",
        "open_conditions",
        "built_by_gaia",
        "find_table",
        "about_existing",
        "fills_table",
        "name_taken",
        "blank_required",
        "mapping_source_options",
        "mapping_sources",
        "mapping_workbench",
        "grouping_fix",
        "only_in_this_workspace",
        "code_lists_waiting",
        "mapping_choices_waiting",
        "mapping_waiting_elsewhere",
        "table_scores",
        "table_results",
        "job_times",
        "job_plans",
        "job_state",
        "usual_run",
        "job_states",
        "job_signature",
        "active_jobs",
        "may_start",
        "role_tables",
        "still_sees",
        "named_in_masks",
        "can_answer",
        "answerers",
        "waiting_by_type",
        "masking_state",
        "masking_windows",
        "options",
        "owner_of",
        "ownership",
        "area_tables",
        "pipeline",
        "pipeline_code",
        "pipeline_files",
        "pipelines",
        "project",
        "project_impact",
        "project_proposals",
        "project_sources",
        "propose_status",
        "quality",
        "quality_trend",
        "queue",
        "read_only",
        "recent_runs",
        "name_draft",
        "reviewers",
        "roles",
        "rule_approvals",
        "rule_tables",
        "rule_uses",
        "rules_used_by",
        "run_timeout",
        "runnable_jobs",
        "running_jobs",
        "running_runs",
        "scope_preview",
        "screens",
        "set_aside",
        "settings",
        "users",
        "settings_history",
        "settings_changes",
        "month_tokens",
        "setup_done",
        "steps",
        "table_columns",
        "table_description",
        "table_names",
        "target_location",
        "built_elsewhere",
        "project_schema",
        "said_place",
        "unfinished_candidates",
        "waiting",
    }
)
# what customers usually call the schema their masks live in
PROTECTION_SCHEMAS = ("governance", "policies", "policy", "masking", "masks", "security")
SEEN_VALUES = 8  # of a column, beside a question about it
READ_ONLY_MESSAGE = "Auditors have read-only access."


LINEAGE_SECONDS = 600  # how long the tables around a table are shown before Databricks is asked again

# Decisions on one item: what they check is read together once, and kept for the few seconds they take. What
# they write names the version and status that was read, so a decision someone else made in between stays.
DECISIONS = frozenset(
    {
        "approve",
        "reject",
        "change_item",
        "retire_item",
        "reopen_item",
        "undo_decisions",
        "undo_kpi_change",
        "take_back",
        "certify",
        "fix_kpi",
        "accept_kpi_fix",
        "withdraw_kpi",
        "define_kpi",
        "send_to_owner",
        "answer_question",
        "ask_again",
        "dont_know",
        "decide_match",
        "write_description",
        # Not a decision on one item, but the same holds: a role or setting is read once and then written at once,
        # and what was read about a table is forgotten when that table is written.
        "reassign",
        "set_roles",
        "save_ownership",
        "save_settings",
        "save_settings_all",
    }
)


# Work on a mapping, pipeline or system: which argument says what it is about (``services.area``)
IN_AREA: dict[str, tuple[str, int, str]] = {
    "request_pipeline_action": ("pipeline", 0, "pid"),
    "ask_to_release": ("pipeline", 0, "pid"),
    "delete_set_aside": ("pipeline", 0, "pid"),
    "draft_system": ("system", 0, "raw"),
    "set_project_archived": ("project", 0, "project_id"),
    "settle_condition": ("project", 0, "project_id"),
    "add_row_filter": ("project", 0, "project_id"),
    "add_join": ("project", 0, "project_id"),
    "set_no_match": ("filter", 0, "filter_id"),
    "draft_row_filter": ("project", 0, "project_id"),
    "use_corrected": ("project", 0, "project_id"),
    "fix_target": ("project", 0, "project_id"),
    "fix_grouping": ("project", 0, "project_id"),
    "fix_join": ("join", 0, "join_id"),
    "revise_join": ("join", 0, "join_id"),
    "create_mapping_project": ("tables", 2, "sources"),
    "draft_target": ("tables", 0, "sources"),
}


def _reading(m: AppModel, action: str, args: tuple[Any, ...]) -> contextlib.AbstractContextManager[None]:
    if action not in WRITE_ACTIONS:
        return contextlib.nullcontext()
    return _deciding(m, action, args) if action in DECISIONS else snapshot.fresh()


@contextlib.contextmanager
def _deciding(m: AppModel, action: str, args: tuple[Any, ...]) -> Iterator[None]:
    with snapshot.fresh(keep=True):
        if len(args) > 1 and isinstance(args[0], str) and args[0] in ITEM_TYPES:
            snapshot.together(m.g.store, first_reads.decision(str(args[0]), str(args[1])))
        elif action.startswith("save_"):
            snapshot.together(m.g.store, first_reads.saving(action))
        yield


def _audited_actions(cls: C) -> C:
    """Every public AppModel method runs in an app audit context (unless one is bound already, as under
    ``screens.main``) and logs a refusal its raise site didn't (D-111, D-114)."""

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def method(self: AppModel, *args: Any, **kwargs: Any) -> Any:
            try:
                if fn.__name__ in WRITE_ACTIONS and self.read_only():
                    raise self._deny(fn.__name__, "a role other than auditor", READ_ONLY_MESSAGE)
                # An action checks what is stored now, not what the page read when it was drawn (D-204)
                with _reading(self, fn.__name__, args):
                    if about := IN_AREA.get(fn.__name__):
                        kind, at, name = about
                        self._area_guard(fn.__name__, kind, args[at] if len(args) > at else kwargs.get(name))
                    if audit_context.current().channel == "system":
                        with audit_context.bind(self.audit_context(audit_context.new_id())):
                            return fn(self, *args, **kwargs)
                    return fn(self, *args, **kwargs)
            except PermissionError as e:
                access.note_unaudited(self.g.store, self.actor, e, action=fn.__name__)
                raise

        return method

    for name, attr in list(vars(cls).items()):
        # isroutine, not isfunction: in the compiled wheel (D-156) methods are Cython functions
        if (
            name.startswith("_")
            or name == "audit_context"
            or isinstance(attr, (staticmethod, classmethod, property))
            or not inspect.isroutine(attr)
        ):
            continue
        setattr(cls, name, wrap(attr))
    return cls


def _on_behalf(d: dict[str, str] | None) -> Any:
    """The structured on-behalf record from the form, or None (D-134)."""
    if not d or not str(d.get("acting_for") or "").strip():
        return None
    from gaia.domain.review import OnBehalf

    return OnBehalf(
        acting_for=str(d["acting_for"]).strip(),
        method=str(d.get("method") or "other"),  # type: ignore[arg-type]
        evidence_ref=str(d.get("evidence_ref") or ""),
        reason=str(d.get("reason") or ""),
    )


def unmasked(scan: dict[str, Any] | None) -> int:
    """Columns the last check left without a mask because nobody had chosen who decides or where masks live."""
    return sum(
        int(n)
        for why, n in ((scan or {}).get("skipped") or {}).items()
        if "(Settings → Modules → Governance)" in why
    )


def _can_view(name: str) -> bool:
    """Whether a mask can name them: a group or a person, not a service principal."""
    try:
        return bool(check_viewer(name))
    except ValueError:
        return False


def _email(w: Any, member: Any) -> str:
    """A group member's sign-in name. Databricks lists members by display name, and Gaia knows people by email."""
    shown = str(member.display)
    if "@" in shown or "Users/" not in str(getattr(member, "ref", "") or ""):
        return shown
    try:
        return str(w.users.get(member.value).user_name or shown)
    except Exception as e:  # may not read people: the name shown is still better than none
        log.warning("couldn't read a group member: %s", scrub_error(e))
        return shown


def _failed_title(job: str) -> str:
    label = next((j.label for j in RUNNABLE_JOBS if j.job == job), "")
    return f"The job “{label}” failed" if label else "One of Gaia's jobs failed"


@_audited_actions
@dataclass
class AppModel:
    g: Gaia
    actor: Actor
    review: ReviewService = field(init=False)
    auth_method: str = ""  # how the actor was identified; set by the app on Databricks (D-110)
    session_id: str = ""
    no_answer: str = field(default="", init=False)  # why Gaia's own tables can't be read, from setup_done

    def __post_init__(self) -> None:
        if not self.auth_method:
            self.auth_method = (
                audit_context.AUTH_HEADERS if self.g.cfg.adapter == "databricks" else audit_context.AUTH_LOCAL
            )
        self.tried_clean = 0  # checks tried on today's rows by the last approval that no row fails
        self.review = ReviewService(
            self.g.store,
            bulk_min_confidence=self.g.cfg.review.bulk_approve_min_confidence,
            on_approved=on_approved_hook(self.g),
            domains=lambda: self.g.cfg.ownership.domains,
            two_people=lambda: self.g.cfg.review.two_people,
        )
        self.review.mapping_edit = self._mapping_edit
        self.review.mapping_retry = functools.partial(regroup.try_again, self.g)
        self.review.filter_edit = functools.partial(leftout.counted_again, self.g)
        self.review.rule_check = self._rule_check
        self.review.formula_check = self._formula_check
        self.review.formula_runs = self._formula_runs
        self.review.unit_after = self._unit_after
        self._tried: tuple[str, Any] | None = (
            None  # the rule the last approval ran on the data, and its result
        )
        self._schemas: dict[str, Any] | None = (
            None  # tables looked up while several rules are approved together
        )

    def _rule_check(self, row: Row, run: bool) -> None:
        from gaia.services.quality.can_run import check

        def describe(asset: AssetRef) -> Any:
            if self._schemas is None:
                return self.g.collector.describe(asset)
            if asset.asset_id not in self._schemas:
                self._schemas[asset.asset_id] = self.g.collector.describe(asset)
            return self._schemas[asset.asset_id]

        res = check(self.g, row, run=run, describe=describe)
        self._tried = (str(row["rule_id"]), res) if res is not None else None

    def _formula_check(self, row: Row, sql: str) -> str:
        from gaia.services.semantics.sql import checked_formula

        return checked_formula(self.g, str(row["source_asset"]), sql)

    def _formula_runs(self, row: Row) -> None:
        from gaia.services import rule_counts

        if self._rule_tried(row).error:  # tried a moment ago and failed: a link may have been approved since
            rule_counts.check(self.g, row)

    def _unit_after(self, row: Row, sql: str) -> Row:
        from gaia.services.semantics.decide import unit_after

        return unit_after(self.g, row, sql)

    def _mapping_edit(self, row: Row, sql: str) -> Row:
        from gaia.services.mapping.reads import after_edit

        out = after_edit(self.g, row, sql)
        if tried := regroup.try_out(self.g, {**row, **out}, sql):
            out |= {
                "validation_json": items.dumps(tried),
                "sample_null_rate": tried.get("null_rate"),
                "sample_type_ok": tried.get("type_ok"),
            }
        if kept := texts.keep(regroup.project_of(self.g, row), row, out):
            out["validation_json"] = items.dumps({**(_loads(out.get("validation_json"), {}) or {}), **kept})
        return out

    def _fits_the_grouping(self, item_type: str, item_id: str, edits: Row | None) -> regroup.Regroup | None:
        """Raise ``NotGrouped`` when this mapping, once approved, would have no place in a table whose rows are
        grouped, or when an approved mapping has none in this grouping. Returns the grouping to save with it when the
        person has just agreed to that."""
        if item_type not in ("mapping", "map_aggregation") or (item_type == "map_aggregation" and edits):
            return None
        row = self.review.get(item_type, item_id)
        if not self.review.may(self.actor, row, item_type, "approve"):
            return None
        if item_type == "map_aggregation":
            whole = regroup.fix_for(self.g, regroup.project_of(self.g, row))
            if whole is not None and not regroup.is_agreed():
                raise regroup.NotGrouped(whole)
            return whole
        project = regroup.project_of(self.g, row)
        if self._regrouped_after(project, row, edits):
            return None
        fix = regroup.fix_for(self.g, project, {item_id: edits or {}})
        if fix is None or str(row["target_column"]) not in {c.column for c in fix.changes}:
            return None
        if not regroup.is_agreed():
            raise regroup.NotGrouped(fix)
        return fix

    def _regrouped_after(self, project: Any, row: Row, edits: Row | None) -> bool:
        """Whether Gaia works its own waiting grouping out again once this is saved (``_key_moved``): another source for
        a key can mean another grouping, or none, so there is nothing to agree to yet."""
        from gaia.services.mapping.grain import aggregation_id

        if not edits or not self._is_key(project, row):
            return False
        agg = items.get_current(self.g.store, "map_aggregation", aggregation_id(project))
        return bool(
            agg and agg["status"] in WAITING and not str(agg.get("proposed_by") or "").startswith("user:")
        )

    @staticmethod
    def _is_key(project: Any, row: Row) -> bool:
        column = project.model.column(str(row.get("target_column") or ""))
        return column is not None and bool(column.business_key)

    def _key_moved(self, was: Row, now: Row) -> None:
        """A key read from somewhere else than before: how many rows share it, and how they are grouped, was counted
        for the old one (``grain.recount``)."""
        from gaia.services.mapping.grain import recount

        if str(was.get("transform_expr") or "") == str(now.get("transform_expr") or ""):
            return
        try:
            project = regroup.project_of(self.g, now)
            if self._is_key(project, now):
                recount(self.g, project)
        except Exception as e:  # the decision is saved; proposing mappings again counts it too
            log.warning("couldn't count the rows again for %s: %s", now.get("mapping_id"), scrub_error(e))

    def grouping_fix(self, project_id: str) -> regroup.Regroup | None:
        """The grouping that fits this project's approved mappings, when its code can't be written without it."""
        for x in self.mapping_workbench(project_id)["grouping"]:
            if (fix := regroup.fix_for(self.g, regroup.project_of(self.g, x))) is not None:
                return fix
        return None

    def fix_grouping(self, project_id: str) -> None:
        """Accept what ``grouping_fix`` suggests, and write the code again."""
        if (fix := self.grouping_fix(project_id)) is None:
            return
        regroup.save(self.g, self.review, self.actor, fix, "The grouping follows the mappings")
        if self.can_run_jobs():
            self.start_job("gaia-map-codegen", {"project": project_id}, again=True)

    # -- who and what ------------------------------------------------------------------------------
    def audit_context(self, request_id: str | None = None) -> AuditContext:
        """The context every row this user's actions write carries: channel, auth, session, request, roles."""
        try:
            held = sorted(r.value for r in self.review.roles_for(self.actor, None))
        except Exception:  # no roles table yet
            held = []
        return AuditContext(
            channel="app",
            auth_method=self.auth_method,
            principal=self.actor.name,
            session_id=self.session_id or None,
            request_id=request_id,
            correlation_id=request_id,
            roles=tuple(held),
        )

    def _deny(
        self, action: str, required: str, message: str, entity_type: str = "access", entity_id: str = ""
    ) -> access.PermissionDenied:
        return access.deny(
            self.g.store,
            self.actor,
            action=action,
            required=required,
            message=message,
            entity_type=entity_type,
            entity_id=entity_id,
        )

    def installed(self) -> list[str]:
        return items.installed_modules(self.g.store)

    def modules_off(self) -> list[str]:
        """What an admin could turn on, in the words of the menu. Empty for everyone else: they can't."""
        if not self.is_admin():
            return []
        on = set(self.installed())
        return [name for key, name in MODULE_NAMES.items() if key not in on]

    def screens(self) -> list[str]:
        if self.read_only():
            return list(AUDITOR_SCREENS)
        mods = set(self.installed())
        admin = self.is_admin()
        return [
            s
            for s in SCREENS
            if (s not in MODULE_SCREENS or MODULE_SCREENS[s] in mods)
            and (s != "Settings" or admin)
            and (s != "Audit" or self.can_audit())
        ]

    def read_only(self) -> bool:
        """An auditor: sees the audit log, changes nothing, never sees values (D-144)."""
        try:
            return Role.AUDITOR in self.roles()
        except Exception:  # no roles table yet
            return False

    def can_audit(self) -> bool:
        try:
            return bool(self.review.global_roles(self.actor) & {Role.AUDITOR, Role.ADMIN, Role.SECURITY})
        except Exception:
            return False

    def roles(self, asset: str | None = None) -> set[Role]:
        return self.review.roles_for(self.actor, asset)

    def is_admin(self) -> bool:
        """An admin of everything. Settings, roles, masking, the audit log and the admin jobs aren't about one
        table, so the admin role given for some tables only doesn't open them."""
        return Role.ADMIN in self.review.global_roles(self.actor)

    def alone(self) -> bool:
        """An admin who may do every step alone, two-person approvals too: each one is flagged (D-255)."""
        return self.is_admin() and not self.g.cfg.review.two_people

    def _assigned(self, queue: list[Row]) -> dict[str, Any]:
        """The waiting items assigned to this person or to a group they are in: how many of each type, how
        many of those ask something and how many Gaia is sure about, and in words whose the questions and the others are."""
        me, thr = self._me(), self.g.cfg.review.bulk_approve_min_confidence
        # The same rows as To review and the menu's number (D-216). Access changes have their own line on Home.
        mine = [
            r
            for r in self._asking_me(queue)
            if str(r.get("assigned_to") or "").lower() in me or r["item_type"] not in SECURITY_ITEMS
        ]
        own = self.actor.name
        asks = self._asking([r for r in mine if r["item_type"] in ASKS])
        sure = self._sure(mine, thr)
        return {
            "total": len(mine),
            "by_type": dict(Counter(str(r["item_type"]) for r in mine)),
            "asks": dict(Counter(str(r["item_type"]) for r in asks)),
            # a question about something else than a column is on the item's own page
            "ask_first": None
            if not asks or any(r["item_type"] == "column_meaning" for r in asks)
            else (str(asks[0]["item_type"]), str(asks[0]["item_id"])),
            "ask_ids": [str(r["item_id"]) for r in asks if r["item_type"] == "column_meaning"],
            "asks_whose": _whose(asks, own, me),
            "others_whose": _whose([r for r in mine if r not in asks], own, me),
            "sure_by_type": dict(Counter(str(r["item_type"]) for r in sure)),
        }

    def _asking(self, rows: list[Row]) -> list[Row]:
        """The queue's rows that are a question. The queue doesn't carry the question, so the drafts are read."""
        held: dict[tuple[str, str], Row] = {}
        for t in ("column_meaning", "mapping"):  # the kinds Gaia writes a question on
            kind = ITEM_TYPES[t]
            if ids := [str(r["item_id"]) for r in rows if r["item_type"] == t]:
                wanted = set(ids)
                for r in self.g.store.select(kind.table, {"is_current": True}):
                    if str(r[kind.id_col]) in wanted:
                        held[t, str(r[kind.id_col])] = r
        return [
            r
            for r in rows
            if needs_answer(str(r["item_type"]), held.get((str(r["item_type"]), str(r["item_id"])), r))
        ]

    def can_bulk(self) -> bool:
        return bool(self.roles() & {Role.ADMIN, Role.ENGINEER})

    # -- Home --------------------------------------------------------------------------------------
    def home(self) -> dict[str, Any]:
        s = self.g.store
        assets = s.select("gaia_assets", {"in_scope": True})
        read = {str(a["asset_id"]) for a in assets}  # not of tables Gaia doesn't read any more
        meanings = [
            r for r in s.select("gaia_column_meanings", {"is_current": True}) if str(r["asset_id"]) in read
        ]
        approved = sum(1 for m in meanings if m["status"] in ("approved", "published"))
        queue = s.select(items.QUEUE_VIEW) if s.table_exists(items.QUEUE_VIEW) else []
        out: dict[str, Any] = {
            "assets_in_scope": len(assets),
            "catalogs": sorted({str(a["asset_id"]).split(".")[0] for a in assets}),
            "columns": len(meanings),
            "columns_approved": approved,
            "pct_columns_approved": round(100.0 * approved / len(meanings), 1) if meanings else 0.0,
            "pending_by_module": dict(Counter(r["module"] for r in queue)),
            "one_click": len(self._sure(queue, self.g.cfg.review.bulk_approve_min_confidence))
            if self.can_bulk()
            else 0,
            "assigned_to_me": self._assigned(queue),
        }
        month = _month_start()
        calls = evidence.select_window(s, "gaia_llm_calls", column="called_at", since=month)
        out["ai_calls_month"] = len(calls)
        out["ai_tokens_month"] = sum(
            int(c["input_tokens"] or 0) + int(c["output_tokens"] or 0) for c in calls
        )
        out["ai_cost_month"] = round(sum(float(c["est_cost"] or 0) for c in calls), 2)
        out["ai_budget_month"] = self.g.cfg.llm.max_tokens_per_month
        if "quality" in self.installed():
            problems = self.problems()
            out["open_incidents"], out["taken_incidents"] = problems["open"], problems["taken"]
            out["failing_rules"] = self.failing_rules()
            out["quality_trend"] = self.quality_trend()
        out["recent_runs"] = s.select("gaia_runs", order_by="started_at DESC", limit=10)
        return out

    def undescribed(self) -> dict[str, int]:
        """The tables this person works on (an owner's own, otherwise all) -> columns without an approved
        meaning."""
        s = self.g.store
        ids = [str(a["asset_id"]) for a in s.select("gaia_assets", {"in_scope": True})]
        if not self.can_run_jobs():
            ids = [a for a in ids if Role.OWNER in self.roles(a)] or ids
        out = dict.fromkeys(ids, 0)
        for r in s.select("gaia_column_meanings", {"is_current": True, "asset_id": ids}) if ids else []:
            out[str(r["asset_id"])] += r["status"] not in ("approved", "published")
        return out

    def my_tables(self) -> list[dict[str, Any]]:
        """The tables this person owns: name, latest quality score, open problems and columns approved."""
        s = self.g.store
        mine = [
            str(a["asset_id"])
            for a in s.select("gaia_assets", {"in_scope": True})
            if Role.OWNER in self.roles(str(a["asset_id"]))
        ]
        if not mine:
            return []
        columns: Counter[str] = Counter()
        approved: Counter[str] = Counter()
        for r in s.select("gaia_column_meanings", {"is_current": True, "asset_id": mine}):
            columns[str(r["asset_id"])] += 1
            approved[str(r["asset_id"])] += r["status"] in ("approved", "published")
        problems: Counter[str] = Counter()
        if "quality" in self.installed():
            for r in s.select("gaia_dq_incidents", {"status": ["open", "acknowledged"], "asset_id": mine}):
                problems[str(r["asset_id"])] += 1
        scores, names = self.table_scores(), self.table_names(set(mine))
        out = [
            {
                "asset_id": a,
                "name": names.get(a) or ".".join(a.split(".")[-2:]),
                "score": scores.get(a),
                "problems": problems[a],
                "approved": approved[a],
                "columns": columns[a],
            }
            for a in mine
        ]
        return sorted(out, key=lambda t: (-t["problems"], t["name"].lower()))

    def command(self) -> dict[str, Any]:
        """Home's at-a-glance view: health, coverage, budget, each module's state and the next move."""
        h = self.home()
        latest = [
            pts[-1][1] for pts in (h.get("quality_trend") or {}).values() if pts and pts[-1][1] is not None
        ]
        prev = [
            pts[-2][1]
            for pts in (h.get("quality_trend") or {}).values()
            if len(pts) > 1 and pts[-2][1] is not None
        ]
        health = sum(latest) / len(latest) if latest else None
        health_prev = sum(prev) / len(prev) if prev else None
        budget = h["ai_budget_month"] or 0
        runs = h["recent_runs"]
        installed = set(self.installed())
        modules: list[dict[str, Any]] = []
        notes: dict[str, Any] | None = None
        for key, name, screen in (
            ("core", "Meanings", "Column meanings"),
            ("quality", "Data quality", "Quality"),
            ("mapping", "Mapping", "Mapping workbench"),
            ("pipelines", "Pipelines", "Pipelines"),
            ("semantics", "KPIs", "KPI library"),
            ("governance", "Governance", "Governance"),
        ):
            if key not in installed:
                modules.append(
                    {"key": key, "name": name, "screen": screen, "state": "off", "line": "Not installed"}
                )
                continue
            steps = self.steps(key)
            todo = next((s for s in steps if not s.done), None)
            latest_runs: dict[str, str] = {}  # newest first: a job that has worked since isn't broken
            for r in runs:
                if str(r.get("module") or "") == key and r["job"] not in AUDIT_JOBS:
                    latest_runs.setdefault(str(r["job"]), str(r["status"]))
            failed_jobs = [j for j, status in latest_runs.items() if status == "failed"]
            newest = {str(r["job"]): r for r in reversed(runs) if str(r.get("module") or "") == key}
            # the actions of the pipelines have a line of their own, one by one
            undone = {
                j: got[1] for j, r in newest.items() if j != "gaia-pipe-act" and (got := unfinished(r))[0]
            }
            if failed_jobs:  # a job Gaia is running again isn't put in front of anyone yet (D-182)
                notes = self.job_notes() if notes is None else notes
                failed_jobs = [j for j in failed_jobs if getattr(notes.get(j), "state", "") != "retrying"]
            broken = bool(failed_jobs)
            failed = broken or (key == "quality" and h.get("open_incidents", 0) > 0)
            state = (
                "alert" if failed else "ok" if todo is None else "idle" if todo is steps[0] else "attention"
            )
            line = (
                f"{_n(h['open_incidents'], 'problem')} to look at"
                if key == "quality" and h.get("open_incidents")
                else "Last job failed"
                if failed
                else "All done"
                if todo is None
                else f"{todo.title} · {todo.status}"
            )
            modules.append(
                {"key": key, "name": name, "screen": screen, "state": state, "line": line, "step": todo,
                 "steps": [s.done for s in steps], "failed_job": broken, "failed_jobs": failed_jobs,
                 "undone": undone}
            )  # fmt: skip
        order = {"alert": 0, "attention": 1, "idle": 2}
        nxt = min((x for x in modules if x["state"] in order), key=lambda x: order[x["state"]], default=None)
        return {
            **h,
            "pending": sum(h["pending_by_module"].values()),
            "health": health,
            "health_delta": (health - health_prev)
            if health is not None and health_prev is not None
            else None,
            "coverage": h["pct_columns_approved"] / 100.0,
            "budget_used": (h["ai_tokens_month"] / budget) if budget else 0.0,
            "running": sum(1 for r in runs if r["status"] == "running"),
            "modules": modules,
            "next": nxt,
            "audit_failed": self._audit_failed(runs),
        }

    def _actions_not_done(self, add: Callable[..., None]) -> None:
        """Home's lines for what somebody approved and Gaia couldn't carry out: which one, why, and the next step."""
        from gaia.services.pipelines.connect import systems
        from gaia.services.pipelines.requests import not_done

        rows = not_done(self.g)
        if not rows:
            return
        pipes = {str(p["pipeline_id"]): area_name(p) for p in self.pipelines()}
        loads = {
            str(r["system_id"]): str(r["name"])
            for r in systems(self.g)
            if r["status"] not in ("rejected", "retired")
        }
        for r in rows[:3]:
            pid = str(r["pipeline_id"])
            name = pipes.get(pid) or loads.get(pid)
            if name is None:
                continue
            what = NOT_CARRIED_OUT.get(str(r["kind"]), "What was approved for {} wasn't done").format(name)
            why = str(r.get("result") or "").strip().rstrip(".")[:300]
            ctx = {"item": ("source_system", pid)} if pid in loads else {"step": "release", "pipeline": pid}
            add(0, what, f"{why}. Put that right, then ask for it again." if why else FAILED_SAYS, "Pipelines", "Look",
                module="pipelines", **ctx)  # fmt: skip

    def _audit_failed(self, runs: list[Row]) -> list[str]:
        """The jobs on the audit log whose newest run failed and that still need someone: not once a later check
        passed, or everything the check found has been accepted."""
        from gaia.services import audit_view

        if not self.is_admin():  # only an admin can run them and accept what they find
            return []
        newest: dict[str, Row] = {}
        for r in runs:
            if r["job"] in AUDIT_JOBS:
                newest.setdefault(str(r["job"]), r)
        out = [j for j, r in newest.items() if r["status"] == "failed"]
        if "gaia-core-audit-verify" not in out:
            return out
        try:
            seen = audit_view.integrity(self.g.store, self.g)
        except Exception as e:  # never breaks Home
            log.info("couldn't read what the audit check found: %s", type(e).__name__)
            return out
        last, run = seen.get("last_verify") or {}, newest["gaia-core-audit-verify"]
        later = str(last.get("at") or "") >= str(run.get("started_at") or "")
        found = "Audit check failed" in str(run.get("error") or "")
        settled = last.get("passed") if later else False
        if later and (settled or (found and not seen.get("open_findings"))):
            out.remove("gaia-core-audit-verify")
        return out

    # -- What needs a person, and what Gaia starts itself (D-175) ----------------------------------
    def needs_you(self, command: dict[str, Any]) -> list[dict[str, Any]]:
        """Home's to-do list for this person, most urgent first: one line per thing, each with one screen to
        open. Work Gaia does on its own (its jobs, publishing) is left out."""
        out: list[dict[str, Any]] = []

        def add(rank: int, title: str, detail: str, screen: str, button: str, **ctx: Any) -> None:
            out.append(
                {
                    "rank": rank,
                    "title": title,
                    "detail": detail,
                    "screen": screen,
                    "button": button,
                    "icon": "bad" if rank == 0 else ctx.get("module") or "queue",
                    "ctx": ctx,
                }
            )

        # Said once: what is assigned to this person is left out of the module lines below (D-203)
        mine = command["assigned_to_me"]
        if mine["asks"]:
            # columns asked the same thing are one question, as on the page that asks them (D-217)
            n = sum(k for t, k in mine["asks"].items() if t != "column_meaning")
            n += self._questions(mine["ask_ids"])
            title = f"Gaia has {_n(n, 'question')} about "
            add(
                1,
                title + _kinds(mine["asks"], asking=True),
                mine["asks_whose"],
                "Review queue",
                "Answer",
                mine=True,
                kind=next(iter(mine["asks"])),
                item=mine["ask_first"],
            )
        if plain := Counter(mine["by_type"]) - Counter(mine["asks"]):
            add(1, "Review " + _kinds(plain), mine["others_whose"], "Review queue", "Review", mine=True,
                kind=next(iter(plain)))  # fmt: skip
        states = {mod["key"]: mod["state"] for mod in command["modules"]}
        if self.is_admin() and command["assets_in_scope"]:
            # Taken back after Gaia had read tables: its jobs stop, but Home stays Home (D-218)
            stopped = "Gaia's jobs are stopped until this is approved. "
            if not self.g.cfg.llm.models_approved:
                add(0, "Approve the AI models", stopped + "They draft descriptions and rules.", "Settings", "Approve",
                    approve="models")  # fmt: skip
            if closed := self.closed_schemas():
                add(0, "Give Gaia's app access to " + _few(closed),
                    "Its jobs can read it, but the app can't, so some pages don't work. The grant script is "
                    "ready.",
                    "Settings", "Open", section="scope")  # fmt: skip
            if not self.g.cfg.privacy.phi_store_acknowledged:
                add(0, "Agree to copies of sensitive data", stopped + "They stay in Gaia's own schema.", "Settings",
                    "Agree", approve="sensitive")  # fmt: skip
        if self.is_admin() and command["assets_in_scope"] and not command["columns_approved"]:
            # Said until the first meaning is approved: someone who works alone answers for themselves then
            if not self.g.cfg.ownership.domains:
                add(2, "Assign business owners", "They answer questions the data doesn't settle. Until then, questions come to you.",
                    "Settings", "Add people", section="owners")  # fmt: skip
            if not any(s != "off" for k, s in states.items() if k != "core"):
                add(3, "Choose modules", "Data quality, combining tables, KPIs, pipelines or access.",
                    "Settings", "Choose", section="modules")  # fmt: skip
        if states.get("pipelines", "off") != "off" and self.can_run_jobs():
            self._arrived_to_do(add)
        if states.get("governance", "off") != "off" and self.can_approve_access():  # security only (D-171)
            n = self.item_counts("gov_control")["waiting"]
            undone = [
                r
                for r in self._controls()
                if r["status"] in WAITING and str(r["proposed_by"]).startswith("drift:")
            ]
            if undone:  # somebody may see real values now, so it isn't one of many
                k, one = len(undone), len(undone) == 1
                add(0, f"{_n(k, 'access change')} {'was' if one else 'were'} undone outside Gaia",
                    "Changed in Databricks, so people may see real values. Restore "
                    f"{'it' if one else 'them'}, or accept the change.",
                    "Governance", "Look at it" if one else "Look at them", module="governance", step="watch")  # fmt: skip
                n -= k
            if n > 0:
                add(2, "Review " + _n(n, "access change"), "These change who can see your data. Each one shows what other people will see.", "Governance",
                    "Review", module="governance", step="review")  # fmt: skip
        own = mine["by_type"].get("business_rule", 0)
        if n := max(0, self._rules_to_decide() - own):
            more = f" With the {own:,} listed above, {n + own:,} are waiting for you." if own else ""
            add(2, "Review " + _n(n, "business rule"), "Approve the wording first, then the SQL." + more, "Business rules",
                "Review", module=None)  # fmt: skip
        if states.get("quality", "off") != "off":
            self._corrected_to_do(add)
        if states.get("mapping", "off") != "off":
            self._matching_to_do(add, mine["by_type"].get("match_set", 0))
        for job in command.get("audit_failed") or []:
            note = self.job_notes().get(job)
            if note is not None and note.kind == "audit":
                add(0, "The check of the audit log found something", note.says, "Run", "See why", job=job)
            else:
                add(0, _failed_title(job), note.says if note is not None else FAILED_SAYS, "Run", "See why",
                    job=job)  # fmt: skip
        if not self.can_run_jobs():
            counts = states.get("quality", "off") != "off" and command.get("open_incidents")
            if n := sum(t["problems"] for t in self.my_tables()) if counts else 0:
                add(0, f"{_n(n, 'data quality problem')} in your tables", "Each one has a likely cause and next step.", "Quality",
                    "Look", module="quality", step="fix")  # fmt: skip
            return out
        for mod in command["modules"]:
            step, key, screen, name = mod.get("step"), mod["key"], mod["screen"], mod["name"]
            if mod["state"] == "off":
                continue
            if key == "quality" and command.get("open_incidents"):
                n = int(command["open_incidents"])
                fail = int(command.get("failing_rules") or 0)
                more = (
                    f" {_n(fail, 'rule')} {'fails' if fail == 1 else 'fail'} in total, all listed on the page."
                    if fail > n
                    else ""
                )
                if taken := int(command.get("taken_incidents") or 0):
                    more += f" Someone is already looking into {_n(taken, 'other problem')}."
                add(0, f"{_n(n, 'data quality problem')} to look at", "Each one has a likely cause and next step." + more, screen,
                    "Look", module=key, step="fix")  # fmt: skip
            elif key == "quality" and command.get("taken_incidents"):  # it stays in sight until it is solved
                n = int(command["taken_incidents"])
                add(2, f"Someone is looking into {_n(n, 'data quality problem')}", "Resolve it there when it is fixed.",
                    screen, "Look", module=key, step="fix")  # fmt: skip
            for job in (mod.get("failed_jobs") or [])[:1]:
                # Gaia has already run it again, or knows running it again won't help (D-182)
                note = self.job_notes().get(job)
                says = note.says if note is not None else FAILED_SAYS
                add(0, _failed_title(job), says, "Run", "See why", job=job)
            for job, reasons in list((mod.get("undone") or {}).items())[:1]:
                label = next((j.label for j in RUNNABLE_JOBS if j.job == job), "One of Gaia's jobs")
                why = f"{reasons[0].rstrip('.')[:200]}. " if reasons else ""
                add(1, f"{label}: not all of it was done", f"{why}Put that right, then run the job again.",
                    "Run", "See why", job=job)  # fmt: skip
            if key == "pipelines":
                self._actions_not_done(add)
            if key == "semantics":
                failed = self.kpi_publishing()["failed"]
                if failed:
                    fixed = sum(1 for k in failed if (k["fix"] or {}).get("expression_sql"))
                    add(1, f"{_n(len(failed), 'KPI')} couldn't be published",
                        "Gaia drafted a fix. Approve it to publish." if fixed else "See the reason and try a fix.",
                        screen, "Look", module=key, step="publish")  # fmt: skip
            if key == "pipelines" and self.can_run_jobs():
                for p in self.pipelines():
                    ask = self.release_ask(str(p["pipeline_id"]))
                    if ask and str(ask["requested_by"]).lower() not in self._me():
                        name_ = area_name(p)
                        add(1, f"Release {name_} to production",
                            f"{ask['requested_by']} approved the code and asks a second engineer to deploy it.",
                            screen, "Look", module=key, step="release", pipeline=p["pipeline_id"])  # fmt: skip
            if key == "governance" and step is not None and step.key == "who" and not self.is_admin():
                continue  # only an admin sets this up
            counts = [(self.item_counts(t), t, one) for t, one in REVIEW_WORDS.get(key, ())]
            rest = [
                (c["waiting"] - mine["by_type"].get(t, 0), c["high"] - mine["sure_by_type"].get(t, 0), one)
                for c, t, one in counts
            ]
            waiting = [x for x in rest if x[0] > 0]
            if waiting:
                total = sum(n for n, _, _ in waiting)
                sure = sum(h for _, h, _ in waiting)
                kinds = {one for _, _, one in waiting}
                n = self._questions(not_ids=mine["ask_ids"]) if key == "core" and sure < total else 0
                asked = f" ({_n(n, 'question')})" if n else ""
                title = "Review " + (
                    _n(total, waiting[0][2]) if len(kinds) == 1 else f"{_n(total, 'draft')} in {name}"
                )
                add(
                    2,
                    title,
                    ("Review it, then approve or reject it." if total == 1 else "Review each one.")
                    + (f" {_n(n, 'question')} to answer." if n else "")
                    if sure <= 0
                    else "High confidence."
                    if total == 1
                    else f"All {total:,} high confidence. You can approve them together."
                    if sure >= total
                    else f"{sure:,} high confidence, {total - sure:,} to review one by one{asked}.",
                    screen,
                    "Review",
                    module=key,
                    step=REVIEW_STEP.get(key, "review"),
                )
                # the menu counts what is assigned to this person too, so say how the numbers fit (D-272)
                own = sum(mine["by_type"].get(t, 0) for _, t, _ in counts)
                if own and self.waiting_counts().get(screen) == total + own:
                    out[-1]["detail"] += (
                        f" With the {own:,} listed above, that makes the {total + own:,} in the menu."
                    )
            elif any(c["waiting"] for c, _, _ in counts):
                continue  # all of it is assigned to this person, and said above
            elif step is not None and step.key in PERSON_STEPS.get(key, (step.key,)):
                title, detail = STEP_WORDS.get((key, step.key), (step.title, f"{name}. {step.status}"))
                add(3, title, detail, screen, "Open", module=key, step=step.key)
        return sorted(out, key=lambda x: x["rank"])

    def _questions(self, ids: Iterable[str] | None = None, *, not_ids: Iterable[str] = ()) -> int:
        """How many questions Gaia asks about these waiting columns, or about all waiting ones but ``not_ids``."""
        want, leave = None if ids is None else set(ids), set(not_ids)
        id_col = ITEM_TYPES["column_meaning"].id_col
        rows = [
            {**r, "item_type": "column_meaning"}
            for r in self.g.store.select("gaia_column_meanings", {"is_current": True})
            if r["status"] in items.WAITING
            and (want is None or str(r[id_col]) in want)
            and str(r[id_col]) not in leave
        ]
        return self.questions_count(rows)

    def _rules_to_decide(self) -> int:
        """How many business rules wait for a decision this person can take: the words, the SQL, or either."""
        kind = ITEM_TYPES["business_rule"]
        if self.read_only() or not self.g.store.table_exists(kind.table):
            return 0
        rows = self.g.store.select(kind.table, {"is_current": True, "status": list(WAITING)})
        return sum(1 for r in rows if self.rule_approvals(r)["can_approve"])

    def _arrived_to_do(self, add: Callable[..., None]) -> None:
        """Home's line for a connected system whose tables are in Databricks and that Gaia doesn't read (D-218)."""
        from gaia.services.pipelines import connect

        try:
            known = {a.lower() for a in self.assets()}
            for r in connect.systems(self.g):
                want = [str(a) for a in _loads(r.get("landing_json"), []) or []]
                made = r.get("created_json") or r["connector"] == connect.TEAM
                if r["status"] not in DONE or not made or not want or {a.lower() for a in want} <= known:
                    continue
                n = connect.arrived_lately(self.g, r)
                new = n - sum(1 for a in want if a.lower() in known)
                if new <= 0:
                    continue
                title = f"{_n(new, 'table')} arrived from {r['name']}"
                if connect._in_scope(self.g, str(r["lands_in"])):
                    add(2, title, "New tables are read every night. You can start it now.", "Column meanings",
                        "Read them", module="core", step="find")  # fmt: skip
                elif self.is_admin():
                    add(2, title, "Gaia doesn't read them yet. Add them to its tables.", "Settings", "Add them",
                        section="scope", include=[f"{r['lands_in']}.*"])  # fmt: skip
        except Exception as e:  # never breaks Home
            log.info("couldn't look for tables that arrived: %s", e)

    def _corrected_to_do(self, add: Callable[..., None]) -> None:
        """Home's line for corrected data nothing reads yet (D-218). Gone once someone chose, either way."""
        try:
            got = self.corrected_readers()
        except Exception as e:  # never breaks Home
            log.info("couldn't list what reads corrected data: %s", e)
            return
        # an engineer chooses for a mapping, and whoever approves a table's KPIs for those
        maps = sum(1 for t in got for p in t["projects"] if not p["reads"] and not p["why_not"])
        maps = maps if self.can_run_jobs() else 0
        kpis = sum(len(t["kpis"]) for t in got if t["kpis_may"] and not t["kpis_read"])
        if n := len(self.corrections_waiting(mine=True)):
            add(1, f"Decide {_n(n, 'correction')} Gaia drafted",
                "Gaia worked out what wrong values should be. They go into a corrected copy, never into your own table.",
                "Quality", "Look", module="quality", step="fix")  # fmt: skip
        if what := " and ".join(
            x for x in (_n(maps, "mapping") if maps else "", _n(kpis, "KPI") if kpis else "") if x
        ):
            add(3, f"Use the corrected data in {what}",
                "Corrections were approved, but these still read the data as loaded.",
                "Quality", "Look", module="quality", step="fix")  # fmt: skip

    def _matching_to_do(self, add: Callable[..., None], said: int) -> None:
        """Home's lines for matching records: rules to approve, and pairs only this person's kind can decide."""
        seen = self.matches()
        waiting = [s for s in seen["sets"] if s["row"]["status"] in WAITING and s["may"]]
        if n := max(0, len(waiting) - said):
            what = str(waiting[0]["row"]["name"]) if n == 1 else f"{n} kinds of records"
            tried = all(s["checks"].get("groups") for s in waiting)
            add(2, f"Review how to match {what}",
                "The rules were tested on your data. Review what they would join."
                if tried else "Review the rules. What they would join is still being counted.",
                "Match records", "Review", module="mapping", match_set=waiting[0]["row"]["set_id"] if n == 1 else None, match_step=0)  # fmt: skip
        for s in seen["sets"]:
            if s["open"] and s["may"] and s["in_use"]:
                every = int(s["unclear"])  # what Match records says too
                add(3, f"Decide {_n(s['open'], 'unclear pair')} for {s['row']['name']}",
                    "The data doesn't show whether these are the same. Someone who knows them can decide."
                    + (f" These are the likeliest of {every:,}. The rest follow." if every > s["open"] else ""),
                    "Match records", "Decide", module="mapping", match_set=s["row"]["set_id"], match_step=1)  # fmt: skip

    # -- Matching records across systems (D-211) -----------------------------------------------------
    def matches(self) -> dict[str, Any]:
        """Every set of rules with what was counted, and what Gaia found nothing to match for."""
        from gaia.domain.enums import Status
        from gaia.services.matching import draft, sets

        if not sets.installed(self.g):
            return {"sets": [], "things": [], "silent": [], "looked": False}
        kept = self.g.store.select(sets.PAIRS)
        counts = Counter((str(r["set_id"]), str(r["status"])) for r in kept)
        out = []
        things = self.g.store.select(sets.THINGS, order_by="name")
        news = {
            str(t["set_id"]): t["reason"] for t in things if t["set_id"] and t["outcome"] == draft.DRAFTED
        }
        same = {t["thing_id"] for t in things if t["outcome"] == draft.SAME_IDS and not t["set_id"]}
        for row in sets.current(self.g):
            if row["status"] == Status.RETIRED.value and row.get("thing_id") in same:
                continue  # Gaia took its own draft back: it is under "Nothing to match", with the reason
            sid, plan = str(row["set_id"]), sets.plan_of(row)
            use = sets.in_use(self.g, row)
            mine = [r for r in kept if str(r["set_id"]) == sid]
            off = use is None and row["status"] in (Status.REJECTED.value, Status.RETIRED.value)
            out.append(
                {
                    "row": row,
                    "plan": plan,
                    "checks": _loads(row.get("checks_json"), {}) or {},
                    "in_use": use,
                    "news": news.get(sid) or "",
                    "written": _loads((use or {}).get("written_json"), {}) or {},
                    "undelivered": sets.undelivered(self.g, row),
                    "off": off,  # turned down, so its pairs are nobody's work
                    "open": 0 if off else counts[sid, sets.OPEN],
                    "decided": counts[sid, sets.SAME] + counts[sid, sets.DIFFERENT],
                    "unclear": 0 if off else sets.unclear(row, mine),
                    "may": sets.may_decide(self.review, self.actor, [s.asset for s in plan.sources]),
                }
            )
        silent = [x for t in things if not t["name"] for x in _loads(t["tables_json"], [])]
        return {
            "sets": out,
            "silent": [str(x["table"]) for x in silent],
            "things": [
                {**t, "tables": _loads(t["tables_json"], [])}
                for t in things
                if t["name"] and t["outcome"] != draft.DRAFTED
            ],
            "looked": bool(things),
        }

    def match_columns(self, asset: str) -> list[str]:
        """What a rule may read in a table: its columns, and the fields inside them."""
        from gaia.services.context import SchemaCache
        from gaia.services.matching.paths import leaves

        return [p for p, _ in leaves(SchemaCache(self.g).columns(asset) or {})]

    def match_tables(self) -> list[str]:
        """The tables something Gaia missed may be in."""
        from gaia.services.matching import draft

        return [a for a in draft.tables_in_scope(self.g) if self.may_decide_match([a])]

    def add_match(self, name: str, description: str, tables: list[str]) -> str:
        from gaia.services.matching import draft

        return draft.add_thing(self.g, self.review, self.actor, name, description, tables)

    def start_match_by_hand(self, thing_id: str) -> str:
        """Rules a person writes themselves. Returns the set to open."""
        from gaia.services.matching import draft

        return draft.start_by_hand(self.g, self.review, self.actor, thing_id)

    def match_pairs(self, set_id: str, status: str | list[str]) -> list[Row]:
        from gaia.services.matching import sets

        return sets.pairs(self.g, set_id, status)

    def may_decide_match(self, assets: list[str]) -> bool:
        from gaia.services.matching import sets

        return sets.may_decide(self.review, self.actor, assets)

    def match_pair_values(self, set_id: str, pair_id: str) -> dict[str, Any]:
        """Two records side by side as their tables have them now. Personal data stays masked, and the view is
        logged; the comparison itself ("same", "different") was made where the data is."""
        from gaia.services import masking_window
        from gaia.services.matching import show

        pair = next(iter(self.g.store.select("gaia_match_pairs", {"pair_id": pair_id})), None)
        if pair is None:
            raise KeyError("This pair is no longer available, because the data or the rules changed.")
        mask = masking_window.refresh(self.g)
        row = self.review.get("match_set", set_id)
        sens = Sensitivity(self.g, describe=False)
        sides = ("left", "right")
        assets = [str(pair[f"{s}_asset"]) for s in sides]
        if not all(self.can_view_values(a) for a in assets):
            access_log.record_denial(
                self.g.store, self.actor, entity_type="match_pair", entity_id=pair_id, purpose="match_pair"
            )
            return {**show.verdicts(row, pair), "withheld": VALUES_WITHHELD}
        unsure: dict[tuple[str, str], None] = {}

        def hide(asset: str, column: str, ask: bool = True) -> bool:
            v = self._display_verdict(sens, asset, column)
            if not v.sensitive or live_values_cleared(sens, asset, column):
                return False
            if ask and v.unchecked and mask.on:
                unsure[asset, column] = None
            return True

        got = show.values(self.g, row, pair, hide)
        got["unsure"] = [
            {
                "asset": asset,
                "name": column,
                "column": f"{asset.split('.', 1)[-1]}.{column}",
                "meaning_id": (sens._meaning(asset, column) or {}).get("meaning_id"),
            }
            for asset, column in unsure
        ]
        views = [
            {
                "purpose": "match_pair",
                "entity_type": "match_pair",
                "entity_id": pair_id,
                "asset_id": asset,
                "shown": [
                    Shown(c, masked=(hidden or c in got["covered"][side]) and mask.on, sensitive=hidden)
                    for c, hidden in got["shown"][side]
                ],
                "row_count": got[f"{side}_rows"],
                "masking_on": mask.on,
                "masking_off_id": None if mask.on else mask.masking_off_id,
                "dedupe_extra": side,
            }
            for side, asset in zip(sides, assets, strict=True)
        ]
        access_log.record_views(self.g.store, self.actor, views)
        return got

    def sees_values_as(self, assets: Collection[str]) -> str:
        """What decides which values this person sees now, to keep what was read for them only as long as it holds."""
        from gaia.services import masking_window

        mask = masking_window.refresh(self.g)
        may = ",".join(a for a in sorted(assets) if self.can_view_values(a))
        return f"{self.actor.name}|{may}|{'on' if mask.on else mask.masking_off_id}"

    def match_pair_labels(self, set_id: str, pairs: list[Row]) -> dict[str, tuple[str, str]]:
        """pair id -> the record IDs of its two sides, "" where they are hidden, for the list to pick from.
        Looking at them is logged, as looking at the records is."""
        from gaia.services import masking_window
        from gaia.services.matching import show

        assets = {str(p[f"{s}_asset"]) for p in pairs for s in show.SIDES}
        if not pairs or not all(self.can_view_values(a) for a in assets):
            return {}
        mask = masking_window.refresh(self.g)
        sens = Sensitivity(self.g, describe=False)

        def hide(asset: str, column: str, ask: bool = True) -> bool:
            return bool(
                self._display_verdict(sens, asset, column).sensitive
                and not live_values_cleared(sens, asset, column)
            )

        keys, shown = show.labels(self.g, self.review.get("match_set", set_id), pairs, hide)
        views = [
            {
                "purpose": "match_pair_list",
                "entity_type": "match_set",
                "entity_id": set_id,
                "asset_id": asset,
                "shown": [Shown(c, masked=hidden and mask.on, sensitive=hidden) for c in columns],
                "row_count": sum(1 for a, _ in keys if a == asset),
                "masking_on": mask.on,
                "masking_off_id": None if mask.on else mask.masking_off_id,
                "detail": {"pairs": [str(p["pair_id"]) for p in pairs]},
                "dedupe_extra": (asset, *sorted(str(p["pair_id"]) for p in pairs)),
            }
            for asset, (columns, hidden) in shown.items()
        ]
        access_log.record_views(self.g.store, self.actor, views)
        return {
            str(p["pair_id"]): (
                keys.get((str(p["left_asset"]), str(p["left_rid"])), ""),
                keys.get((str(p["right_asset"]), str(p["right_rid"])), ""),
            )
            for p in pairs
        }

    def match_groups(self, set_id: str, most: int, skip: int = 0) -> dict[str, Any]:
        """Every group of records that becomes one, a page at a time, so a person sees them before anything is
        written: the ID of each record, where this person may see it, and which details agree."""
        from gaia.services.matching import show

        total, found = show.groups(self.g, self.review.get("match_set", set_id), most, skip)
        # a record beside itself: its ID is masked and logged as those in the list of pairs are
        alone = [
            {
                "pair_id": r["rid"],
                **{f"{s}_asset": r["asset"] for s in show.SIDES},
                **{f"{s}_rid": r["rid"] for s in show.SIDES},
            }
            for x in found
            for r in x["records"]
        ]
        keys = self.match_pair_labels(set_id, alone)
        for x in found:
            for r in x["records"]:
                r["key"] = keys.get(r["rid"], ("", ""))[0]
        return {"total": total, "skip": skip, "groups": found}

    def decide_match(self, pair_id: str, answer: str, note: str | None = None) -> Row:
        from gaia.services.matching import sets

        return sets.decide(self.g, self.review, self.actor, pair_id, answer, note=note)

    def save_match_plan(
        self, set_id: str, plan: dict[str, Any], *, target: str | None = None, note: str | None = None
    ) -> Row:
        """A person's change to the rules. Gaia counts them again before anyone can approve them."""
        from gaia.domain.matching import MatchPlan
        from gaia.services.matching import sets

        return sets.save_plan(
            self.g, self.review, self.actor, set_id, MatchPlan.model_validate(plan), target=target, note=note
        )

    def due_drafts(self) -> list[tuple[str, str, dict[str, str] | None]]:
        """Drafting and checking jobs whose inputs are ready: (key, job, params). Nothing here approves,
        builds, deploys or publishes (D-181)."""
        from gaia.services import autopilot

        return [(d.key, d.job, d.params) for d in autopilot.due(self.g)]

    def start_due_drafts(self) -> list[str]:
        """Start each due job once, and run failed jobs again, for someone who may run jobs. Returns the jobs
        started. The same pass runs every 15 minutes as the job principal (D-181, D-182)."""
        from gaia.services import autopilot

        if not self.can_run_jobs() or self.role_tables():  # these jobs look at every table
            return []
        # One pass over what is stored now, on its own snapshot: what it writes empties that (D-204)
        store = self.g.store
        with snapshot.page(store, "autopilot", usual=lambda: first_reads.autopilot(self.installed())):
            did = autopilot.advance(self.g, actor=self.actor.name, actor_type=ActorType.USER)
        return [*did["started"], *did["retried"]]

    def job_notes(self) -> dict[str, Any]:
        """Recorded job -> what Gaia did about its latest failed run (D-182)."""
        from gaia.services import autopilot

        try:
            return dict(autopilot.notes(self.g))
        except Exception as e:  # Home is drawn without them
            log.warning("couldn't read what Gaia did about failed jobs: %s", type(e).__name__)
            return {}

    def next_waiting(self, item_type: str, item_id: str) -> tuple[str, str] | None:
        """The next item of this type waiting for this person, to move on to after a decision."""
        rows = self.waiting([item_type], mine=not self.can_bulk())
        at = next((i for i, r in enumerate(rows) if r["item_id"] == item_id), -1)
        rows = [*rows[at + 1 :], *rows[: max(at, 0)]]  # the one after this one, and round again at the end
        if self.can_bulk():  # the sure ones wait together behind approve-all; open one that needs a look
            thr = self.g.cfg.review.bulk_approve_min_confidence
            rows = [r for r in rows if not approvable_together(item_type, r, thr)] or rows
        return (item_type, str(rows[0]["item_id"])) if rows else None

    def _me(self) -> set[str]:
        return {p.lower() for p in self.actor.principals}

    def is_me(self, who: str) -> bool:
        """This person, or a group they are in: nobody gives either of those a role (D-134)."""
        return who.strip().lower() in self._me()

    # -- Review queue ------------------------------------------------------------------------------
    def queue(
        self,
        *,
        module: str | None = None,
        role: str | None = None,
        min_confidence: float | None = None,
        below: float | None = None,
        asset_like: str | None = None,
        mine: bool = False,
        assets: set[str] | None = None,
    ) -> list[Row]:
        """``assets``: the focus lens (D-095), names an item's ``asset`` may have (tables, targets, pipelines).
        ``below``: only what Gaia is less sure of than this, the least sure first."""
        rows = self.review.queue(
            module=module, role=role, min_confidence=min_confidence, asset_like=asset_like
        )
        if below is not None:
            rows = [r for r in reversed(rows) if float(r["confidence"] or 0) < below]
        if assets is not None:
            rows = [r for r in rows if str(r.get("asset") or "") in assets]
        if mine:
            rows = self._asking_me(rows)
        return rows

    def _asking_me(self, rows: list[Row]) -> list[Row]:
        """The waiting items meant for this person: sent to them by name, and, for someone who isn't an
        engineer or admin, the ones their own role decides on their own tables (D-176)."""
        me, builder = self._me(), self.can_run_jobs()
        others = [
            r
            for r in rows
            if not builder
            and "review_note" not in r  # the queue's view doesn't have it
            and r.get("assigned_to")
            and str(r["assigned_to"]).lower() not in me
            and r.get("assigned_role") == Role.OWNER.value
        ]
        passed: set[str] = set()
        for t in {str(r["item_type"]) for r in others}:
            kind = items.ITEM_TYPES[t]
            ids = [str(r["item_id"]) for r in others if r["item_type"] == t]
            for r in self.g.store.select(kind.table, {"is_current": True, kind.id_col: ids}):
                if items.handed_on(r, me):
                    passed.add(str(r[kind.id_col]))
        held: dict[str, set[str]] = {}

        def mine(r: Row) -> bool:
            if self.wrote(str(r.get("item_type") or ""), r):
                return False  # someone else approves it (D-227)
            if str(r.get("assigned_to") or "").lower() in me:
                return True
            if str(r.get("item_id")) in passed or items.handed_on(r, me):
                return False  # they asked someone else, so it waits for that person (D-258)
            role = str(r.get("assigned_role") or "")
            if builder or role not in (Role.OWNER.value, Role.SECURITY.value):
                return False
            asset = str(r.get("asset") or "")
            if asset not in held:
                held[asset] = {x.value for x in self.roles(asset)}
            return role in held[asset]

        return [r for r in rows if mine(r)]

    def wrote(self, item_type: str, row: Row) -> bool:
        """What only someone else can approve now: this person's own new KPI formula (D-135), or the SQL of a
        business rule whose words they approved (D-134). Nothing, for an admin who may give both (D-255)."""
        if self.alone():
            return False
        if item_type == "business_rule":
            if "statement_approved_by" not in row:
                row = items.get_current(self.g.store, "business_rule", str(row.get("item_id") or "")) or {}
            first = str(row.get("statement_approved_by") or "").lower()
            return first == self.actor.name.lower() and business_rules.pending_half(row) == "sql"
        if item_type != "kpi":
            return False
        if "expression_sql" not in row or "proposed_by" not in row:
            row = items.get_current(self.g.store, "kpi", str(row.get("item_id") or row.get("kpi_id"))) or {}
        if not row or row.get("certified_at"):
            return False
        return (formula_author(self.g.store, row) or "").lower() == self.actor.name.lower()

    def decides(self) -> bool:
        """Not an engineer or admin, but asked to decide some things: a business owner or access approver."""
        return not self.can_run_jobs() and bool(self.roles() & {Role.OWNER, Role.SECURITY})

    def bulk_approve(self, item_type: str, item_ids: list[str], progress: Any = None) -> Any:
        if item_type in NO_BULK:
            raise ValueError(f"{item_type} items are approved one at a time")
        self._schemas = {}
        try:
            return self.review.bulk_approve(item_type, item_ids, self.actor, progress=progress)
        finally:
            self._schemas = None

    # -- Review item -------------------------------------------------------------------------------
    def item(self, item_type: str, item_id: str) -> dict[str, Any]:
        from gaia.services import provenance

        t = ITEM_TYPES[item_type]
        snapshot.together(self.g.store, first_reads.item(item_type, item_id))
        row = self.review.get(item_type, item_id)
        call = provenance.drafting_call(self.g.store, item_type, item_id, row.get("version"))
        snapshot.together(self.g.store, first_reads.around(item_type, row, call))
        hist = items.history(self.g.store, item_type, item_id)
        row = _by_whom(item_type, row, hist)
        detail: dict[str, Any] = {
            "type": item_type,
            "row": row,
            "asset": row.get(t.asset_sql) if t.asset_sql in row else None,
            # a unit can't be saved before the update that adds it has run
            "editable": [f for f in t.editable if (item_type, f) != ("kpi", "unit") or self.keeps_units()],
            "evidence": _loads(row.get("evidence_json"), []) or [],
            "history": hist,
            "bulk_allowed": item_type not in NO_BULK,
            "drift": self.drift_for(item_type, item_id),
        }
        if item_type == "column_meaning":
            detail["alternatives"] = _loads(row.get("alternatives_json"), []) or []
            detail["samples"] = self._samples(str(row["asset_id"]), str(row["column_name"]))
            from gaia.services import second_opinion

            detail["second_opinion"] = second_opinion.verdict_for(self.g.store, row)
        elif item_type == "dq_correction":
            detail["preview"] = _loads(row.get("preview_json"), []) or []
            if row["status"] in items.WAITING and row.get("column_name") and not self.read_only():
                detail["rows"], detail["rows_total"] = self._rows_it_changes(row)
        elif item_type == "dq_rule":
            detail["dry_run"] = {
                "rows_checked": row.get("dryrun_rows_checked"),
                "rows_failed": row.get("dryrun_rows_failed"),
                "fail_rate": row.get("dryrun_fail_rate"),
                "samples": _loads(row.get("dryrun_samples_json"), []) or [],
                "when": row.get("dryrun_at"),
                "stale": row["status"] in items.WAITING and self._loaded_since_tried(row),
                "error": next(  # nothing was counted, so its zeros say nothing
                    (
                        str(x).partition("(")[2].rstrip(")") or "Couldn't be tested"
                        for x in detail["evidence"]
                        if str(x).startswith("dry run: could not run")
                    ),
                    "",
                ),
            }
            if row["status"] in items.WAITING and not self.read_only():
                detail["dry_run"] |= self._rows_to_find(row, detail["dry_run"]["samples"])
            last = self.table_results(str(row["asset_id"])).get(item_id)
            if last:
                got = _loads(last.get("samples_json"), []) or []
                detail["latest"] = {
                    "rows_checked": last.get("rows_checked"),
                    "rows_failed": last.get("rows_failed"),
                    "passed": bool(last.get("passed")),
                    "when": last.get("evaluated_at"),
                    "earlier": int(last.get("rule_version") or 0) != int(row["version"]),
                    "error": got.get("error") if isinstance(got, dict) else None,
                    "samples": got if isinstance(got, list) else [],
                }
                if not last.get("passed") and not detail["latest"]["earlier"] and not self.read_only():
                    now = self._rows_to_find(row, detail["latest"]["samples"])
                    detail["latest"]["samples"] = now.get("samples") or detail["latest"]["samples"]
        elif item_type == "map_filter" and is_copies(row):
            detail["editable"] = []  # there is no condition to change: the copies count, or they don't
        elif item_type == "map_filter":
            detail["row"] = {**detail["row"], "only_blanks": self._only_blanks(row)}
        elif item_type == "mapping":
            detail["sources"] = _loads(row.get("source_refs_json"), []) or []
            detail["validation"] = _loads(row.get("validation_json"), {}) or {}
        elif item_type == "map_join":
            fix = _loads(row.get("fix_json"), {}) or {}
            detail["join"] = {
                "impact": _loads(row.get("row_impact_json"), {}) or {},
                "fan_out": bool(row.get("fan_out")),
                "fixes": fix.get("options", []),
                "applied": fix.get("applied"),
                "order_by": fix.get("order_by"),
                "summary": fix.get("summary"),
                "by": fix.get("by"),
                "rows_before": fix.get("rows_before"),
                "unfixed": fix.get("unfixed"),
                "tried": fix.get("tried") or [],
                "keys": _loads(row.get("keys_json"), []) or [],
                "filter": row.get("join_filter_sql"),
                "advice": self.join_advice(row),
            }
        elif item_type == "ref_table":
            from gaia.services.mapping.refdata import values

            detail["ref"] = {
                "values": [
                    {
                        "source_system": v.get("source_system"),
                        "source_code": v["source_code"],
                        "target_value": v.get("target_value"),
                        "rows": v.get("observed_count"),
                        "origin": v.get("origin"),
                    }
                    for v in values(self.g.store, item_id, int(row["version"]))
                ],
                "used_by": [
                    str(r["target_entity"]) + "." + str(r["target_column"])
                    for r in self.g.store.select(
                        "gaia_mappings", {"is_current": True, "ref_table_id": item_id}
                    )
                ],
            }
        elif item_type == "map_artifact":
            detail["validation"] = _loads(row.get("validation_report_json"), {}) or {}
        elif item_type == "pipeline_expectation":
            from gaia.services.pipelines.draft import WHY

            # the reason was written for the action Gaia drafted, and a person may have chosen another since
            if why := WHY.get(str(row.get("action"))):
                detail["row"] = {**detail["row"], "rationale": why}
        elif item_type == "pipeline_artifact":
            detail["code"] = {
                "files": dict(_loads(row.get("files_json"), {}) or {}),
                "diff": str(row.get("diff_text") or ""),
                "pipeline_id": str(row.get("pipeline_id") or ""),
            }
        elif item_type == "source_system":
            detail["system"] = self._system_detail(row)
        elif item_type == "table_key":
            from gaia.services.table_keys import REMOVED

            if row["status"] not in items.WAITING:  # it was approved again since
                detail["evidence"] = [x for x in detail["evidence"] if x != REMOVED]
            detail["key"] = {
                "kind": row.get("kind"),
                "columns": _loads(row.get("columns_json"), []) or [],
                "ref_asset": row.get("ref_asset"),
                "ref_columns": _loads(row.get("ref_columns_json"), []) or [],
                "checks": _loads(row.get("checks_json"), {}) or {},
                "problem": key_problem(row),
                "publish_error": row.get("publish_error"),
            }
        elif item_type == "table_description":
            from gaia.services.publish import table_comment_plan

            detail["table_comment"] = table_comment_plan(self.g, row) if row.get("description") else None
            detail["described"] = {
                "grain": row.get("grain"),
                "keys": _loads(row.get("key_columns_json"), []) or [],
                "source_system": row.get("source_system"),
            }
        elif item_type == "kpi":
            if str(row.get("proposed_by") or "").startswith("candidate:"):  # "v1" is a code
                from gaia.services.semantics.brief import without_ids

                detail["evidence"] = [without_ids(x) or "" for x in detail["evidence"]]
            if row["status"] not in items.WAITING:  # it was approved since, so no other formula is in use
                detail["evidence"] = [
                    x for x in detail["evidence"] if "stays in use until this one" not in str(x)
                ]
            if row["status"] in (*items.WAITING, "approved", "published", "drifted") and not self.read_only():
                detail["today"] = self._kpi_today(row)
        elif item_type == "kpi_candidate":
            detail["variants"] = _loads(row.get("variants_json"), []) or []
        elif item_type == "gov_control":
            detail["control"] = self._control_detail(row)
        elif item_type == "business_rule":
            detail["rule"] = self.rule_approvals(row)
            detail["uses"] = self.rule_uses(item_id)
        if item_type not in ("business_rule", "gov_control"):
            detail["rules"] = self.rules_used_by(item_type, item_id)
        self._guard_values(item_type, item_id, detail)
        # raw value-bearing columns were parsed into the views above (and guarded there); history keeps
        # the decision trail only (D-125)
        detail["row"] = {
            k: v for k, v in detail["row"].items() if k not in _RAW_VALUE_COLS or k in t.editable
        }
        # what the page asks the evidence, which isn't part of the row it gets
        detail["row"]["own_words"] = own_words.by_a_person(item_type, row)
        if item_type == "business_rule":
            from gaia.services.business_rules import sql_behind

            detail["row"]["sql_behind"] = sql_behind(row)
        detail["history"] = [{k: h.get(k) for k in HISTORY_COLS} for h in hist]
        detail["changes"] = self._what_changed(item_type, hist, detail)
        detail["provenance"] = self._provenance(item_type, item_id, row.get("version"))
        if self.read_only():
            detail = _auditor_safe(detail)
        return detail

    def _what_changed(self, item_type: str, hist: list[Row], detail: dict[str, Any]) -> dict[int, list[Row]]:
        """Version -> what is different from the one before it: the field, and its value then and now where this
        person may see both."""
        from gaia.domain.redact import _is_code

        may = not self.read_only() and self.can_view_values(detail.get("asset"))
        hidden = set(detail.get("locked_fields") or []) | ({"params_json"} if not may else set())
        if (
            item_type == "dq_rule" and may and "params_json" not in hidden
        ):  # an older version's column counts too
            sens = Sensitivity(self.g)
            listed = {
                str(h["column_name"])
                for h in hist
                if h.get("column_name") and "values" in (_loads(h.get("params_json"), {}) or {})
            }
            verdicts = [self._display_verdict(sens, str(detail.get("asset")), c) for c in listed]
            if any(v.sensitive or v.secret for v in verdicts):
                hidden.add("params_json")
        out: dict[int, list[Row]] = {}
        old = sorted(hist, key=lambda r: int(r.get("version") or 0))
        for was, now in itertools.pairwise(old):
            found: list[Row] = []
            for f in ITEM_TYPES[item_type].editable:
                a, b = (
                    json.dumps(_loads(x.get(f), None), sort_keys=True) if f.endswith("_json") else x.get(f)
                    for x in (was, now)
                )
                if (a or "") == (b or ""):
                    continue
                # code, and what may name values, is only said to have changed
                show = (
                    may
                    and f not in hidden
                    and (item_type == "dq_rule" or not (f.endswith("_json") or _is_code(f)))
                )
                found.append({"field": f, **({"was": a, "now": b} if show else {})})
            out[int(now["version"])] = found
        return out

    # -- The rows behind a rule, so that a person finds them ----------------------------------------
    def _kept_a_while(self, key: tuple[Any, ...], make: Callable[[], Any], seconds: float = 600) -> Any:
        """A read of the company's tables that a page needs on every click, made once. What is kept is masked as
        stored rows are, and guarded again for whoever looks."""
        kept: Any = self.g.extras.setdefault("rule_rows", {})
        at, v = kept.get(key, (0.0, None))
        if not at or time.monotonic() - at > seconds:
            v = make()
            if len(kept) > 300:
                kept.clear()
            kept[key] = (time.monotonic(), v)
        return json.loads(json.dumps(v, default=str))  # the page changes what it is given

    def _rows_to_find(self, row: Row, samples: list[Row]) -> Row:
        """Rows kept by an earlier version of Gaia hold only the wrong value, five times the same, and lead nobody
        to a row. The rule is tried again then, which shows each row's key or other columns beside it."""
        from gaia.services.quality.can_run import RuleCantRun, try_rule

        own = {str(row.get("column_name") or "").lower()}
        sens, aid = Sensitivity(self.g, describe=False), str(row["asset_id"])
        beside = {
            k
            for k in {str(k).lower() for r in samples for k in r} - own
            if not (self.g.cfg.privacy.mask_pii and self._display_verdict(sens, aid, k).sensitive)
        }
        if not samples or beside or row.get("rule_type") not in ONE_COLUMN_RULES:
            return {}

        def again() -> Row:
            try:
                res = try_rule(self.g, row)
            except (RuleCantRun, ValueError):
                return {}
            return {
                "rows_checked": res.rows_checked,
                "rows_failed": res.rows_failed,
                "fail_rate": res.fail_rate,
                "samples": res.samples,
                "when": items.now(),
            }

        if not self.can_view_values(str(row["asset_id"])):
            return {}
        return cast(Row, self._kept_a_while(("rows", row["rule_id"], row["version"]), again))

    def _rows_it_changes(self, row: Row) -> tuple[list[Row], int]:
        """Some of the rows a correction changes, and how many it changes in all."""
        from gaia.services.quality import correct

        def read() -> tuple[list[Row], int]:
            try:
                return correct.rows_of(self.g, row)
            except Exception as e:  # the values and their counts are shown either way
                log.info("no rows for %s: %s", row["correction_id"], scrub_error(e, 200))
                return [], 0

        if not self.can_view_values(str(row["asset_id"])):
            return [], 0
        rows, total = self._kept_a_while(("fix", row["correction_id"], row["version"]), read)
        return cast(list[Row], rows), int(total)

    def _loaded_since_tried(self, row: Row) -> bool:
        """The rule's table was loaded again after Gaia tried the rule, so its numbers are about older rows."""
        from gaia.services.quality import tried

        aid = str(row["asset_id"])
        if not row.get("dryrun_table") or self.read_only():
            return False
        now = self._kept_a_while(("loaded", aid), lambda: tried.version_of(self.g, aid), seconds=60)
        return tried.loaded_since(row, now)

    def try_rule_again(self, rule_id: str) -> bool:
        """Try a waiting rule on what its table holds now. Nothing is decided."""
        from gaia.services.quality import tried

        row = self.review.get("dq_rule", rule_id)
        if self.read_only() or not self.can_view_values(str(row["asset_id"])):
            raise self._deny(
                "try_rule_again",
                "a role on this table",
                "trying a rule reads its table, so it takes a role on it",
                "dq_rule",
                rule_id,
            )
        if row["status"] not in items.WAITING:
            raise ValueError("This rule is decided already.")
        aid = str(row["asset_id"])
        tried.again(self.g, aid, [row], tried.version_of(self.g, aid))
        self.g.extras.pop("rule_rows", None)
        return True

    def failing_rows(self, rule_id: str) -> dict[str, Any]:
        """The rows that broke a waiting rule when it was tried: ``samples`` as this person may see them, ``hidden``
        with why a column is hidden, and how many rows there are."""
        row = self.review.get("dq_rule", rule_id)
        samples = [] if self.read_only() else _loads(row.get("dryrun_samples_json"), []) or []
        got = {
            "rows_checked": row.get("dryrun_rows_checked"),
            "rows_failed": row.get("dryrun_rows_failed"),
            "samples": samples,
            **self._rows_to_find(row, samples),
        }
        return self._shown_rows(rule_id, row, got)

    def _shown_rows(self, rule_id: str, row: Row, got: dict[str, Any]) -> dict[str, Any]:
        """``got`` with its rows hidden or left out as on the rule's own page, and logged like there."""
        d: dict[str, Any] = {"row": row, "asset": row["asset_id"], "dry_run": got}
        self._guard_values("dq_rule", rule_id, d)
        return {**d["dry_run"], "withheld": d.get("values_withheld") or ""}

    def key_rows(self, key_id: str) -> list[dict[str, Any]]:
        """The rows that keep a primary key from being approved, found as a quality rule finds them and hidden like
        there: ``title``, the ``rule`` and what it ``got``."""
        from gaia.domain.keys import checks_of, columns_of
        from gaia.services.quality.can_run import RuleCantRun, try_rule

        row = self.review.get("table_key", key_id)
        if self.read_only() or row.get("kind") != "primary":
            return []
        cols, checks, asset = columns_of(row), checks_of(row), str(row["asset_id"])
        asked: list[tuple[str, Row]] = []
        if checks.get("repeated_rows"):
            rule: Row = {"rule_type": "unique", "column_name": cols[0]}
            if len(cols) > 1:
                rule = {"rule_type": "unique_combination", "params_json": json.dumps({"columns": cols})}
            asked.append(("Values that more than one row has", rule))
        if checks.get("blank_rows"):
            asked += [
                (f"Rows without a value in {c}", {"rule_type": "not_null", "column_name": c}) for c in cols
            ]
        out = []
        for n, (title, rule) in enumerate(asked):
            rule |= {"rule_id": f"{asset}:key_{n}", "version": row["version"], "asset_id": asset}

            def read(rule: Row = rule) -> Row | None:
                try:
                    res = try_rule(self.g, rule)
                except (RuleCantRun, ValueError) as e:
                    log.info("no rows for the key %s: %s", key_id, scrub_error(e, 200))
                    return None
                return {
                    "rows_checked": res.rows_checked,
                    "rows_failed": res.rows_failed,
                    "samples": res.samples,
                    "when": items.now(),
                }

            if not self.can_view_values(asset):
                return [{"title": title, "rule": rule, "got": {"withheld": VALUES_WITHHELD}}]
            got = self._kept_a_while(("key", key_id, row["version"], n), read)
            if got and got["samples"]:
                detail: dict[str, Any] = {"row": rule, "asset": asset, "dry_run": got}
                self._guard_values("table_key", key_id, detail, like="dq_rule")
                seen = {**detail["dry_run"], "withheld": detail.get("values_withheld") or ""}
                out.append({"title": title, "rule": rule, "got": seen})
        return out

    def rule_advice(self, rule_id: str) -> dict[str, Any] | None:
        """What Gaia recommends for a waiting rule that rows break: approve it, change it or reject it, and why."""
        from gaia.services.quality import fix
        from gaia.services.quality.advice import recommend
        from gaia.services.quality.drafting import speaks_against
        from gaia.services.quality.executor import RuleResult
        from gaia.services.quality.rules import spec_from_row

        row = self.review.get("dq_rule", rule_id)
        bad, seen = int(row.get("dryrun_rows_failed") or 0), int(row.get("dryrun_rows_checked") or 0)
        if not bad or row["status"] not in items.WAITING:
            return None

        def better() -> Row | None:
            try:
                spec, asset = spec_from_row(row), AssetRef.parse(str(row["asset_id"]))
                res = RuleResult(
                    rule_id, int(row["version"]), spec, seen, bad, bad / max(seen, 1), passed=False
                )
                got = fix.suggest(self.g, asset, self.g.collector.describe(asset), res)
            except Exception as e:  # it still has the counts to go by
                log.info("no better rule for %s: %s", rule_id, scrub_error(e, 200))
                return None
            return {"summary": got[0].summary, "edits": got[0].edits} if got else None

        # the change can name values of the table
        may = not self.read_only() and self.can_view_values(str(row["asset_id"]))
        f = self._kept_a_while(("advice", rule_id, row["version"]), better) if may else None
        try:
            against = speaks_against(self.g, row)
        except Exception as e:  # it still has the counts to go by
            log.info("nothing said against %s: %s", rule_id, scrub_error(e, 200))
            against = None
        a = recommend(
            row,
            fix.Fix(fix.CORRECT, f["summary"], f["edits"]) if f else None,
            max_rate=self.g.cfg.quality.max_dryrun_fail_rate,
            against=against,
        )
        return {"verdict": a.verdict, "says": a.says, "edits": a.edits} if a else None

    def owner_note(self, rule_id: str) -> str:
        """The message for whoever can fix the data, with some of the failing rows in it."""
        from gaia.services.quality import origin
        from gaia.services.quality.failing import WHOLE
        from gaia.ui.rule_rows import head

        c = self.dq_corrections([rule_id]).get(rule_id) or {}
        if not c.get("note"):
            return ""
        last = self.item("dq_rule", rule_id).get("latest") or {}
        hidden = {str(k).lower() for k in last.get("hidden") or {}}
        rows: list[Row] = []
        gone: dict[str, None] = {}
        for r in last.get("samples") or []:
            gone |= {str(k): None for k in r if str(k).lower() in hidden}
            seen = {k: v for k, v in r.items() if str(k).lower() not in hidden}
            if seen and seen not in rows:
                rows.append(seen)
        find = self.failing_query(rule_id, full=True) if gone else ""
        names = last.get("names")
        rows = [{head(k, names): v for k, v in r.items()} for r in rows]
        if (self.review.get("dq_rule", rule_id)).get("rule_type") in WHOLE:
            return str(c["note"])
        if not rows and not gone:
            return f"{c['note']}\n\n{origin.SEE_THEM}"
        return origin.with_rows(
            str(c["note"]),
            rows,
            int(last.get("rows_failed") or 0),
            hidden=[head(k, names) for k in gone],
            query=find,
        )

    def unchecked_rules(self) -> dict[str, int]:
        """Table -> how many approved rules have no result yet, for the rules as they are now."""
        done = {str(r["rule_id"]) for r in self.newest_results()}
        known = {a.lower() for a in self.assets()}
        on = self.g.store.select("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]})
        return dict(
            Counter(
                str(r["asset_id"])
                for r in on
                if str(r["rule_id"]) not in done and str(r["asset_id"]).lower() in known
            )
        )

    def _kpi_today(self, row: Row) -> str:
        """What the formula gives on today's data, in words."""
        from gaia.services.semantics.sql import formula_error, measure_value, read_from
        from gaia.services.semantics.today import say

        if why := self._kpi_hidden(str(row["source_asset"]), str(row["expression_sql"])):
            return why
        if not self._kpis_seen(str(row["source_asset"]), [row]):
            return VALUES_UNLOGGED

        # A click draws the page twice, and each time added up the whole table again
        kept: Any = self.g.extras.setdefault("kpi_today", {})
        try:
            table, sql = str(read_from(self.g, str(row["source_asset"]))), str(row["expression_sql"])
            at, v = kept.get((table, sql), (0.0, None))
            if not at or time.monotonic() - at > 60:
                v = measure_value(self.g, str(row["source_asset"]), sql, table=table)
                if len(kept) > 200:
                    kept.clear()
                kept[table, sql] = (time.monotonic(), v)
        except Exception as e:
            return f"It couldn't be calculated. {scrub_error(formula_error(e), 200)}"
        if v is None:
            return "nothing. No rows count for this formula, so check it before you approve."
        if isinstance(v, bool | str) or not isinstance(v, int | float | Decimal):
            return "no number. Check the formula before you approve."
        return say(v, str(row.get("name") or ""), sql, self.kpi_unit(row))

    def keeps_units(self) -> bool:
        """Whether a KPI's unit can be saved: not before the update that adds it to Gaia's tables has run."""
        return bool(items.existing(self.g.store, "gaia_kpis", {"unit": ""}))

    def kpi_unit(self, row: Row) -> str:
        """What a KPI's number is counted in: as it was approved, else as its formula and its columns say."""
        from gaia.services.semantics import units

        if row.get("unit") is not None:
            return str(row["unit"])
        return units.guess_for(self.g, str(row["source_asset"]), str(row["expression_sql"]))

    def _kpi_hidden(self, asset: str, sql: str) -> str:
        """Why this person isn't shown what a formula comes to, or nothing. An amount added up from a private column
        is as private as the column (as in the brief, D-207)."""
        from gaia.services import masking_window

        if not self.can_view_values(asset):
            return f"hidden. Only {access.WHO_SEES} can see it."
        private = self._kpi_private(asset, sql)
        if not private or not masking_window.refresh(self.g).on:
            return ""
        if private == [WHOLE_FORMULA]:
            return "hidden, because the columns it reads are unknown."
        names = self.column_names(asset)
        said = " and ".join(names.get(c.lower(), c) for c in private)
        return f"hidden, because {said} {'is' if len(private) == 1 else 'are'} marked as private."

    def _kpi_private(self, asset: str, sql: str) -> list[str]:
        """The private columns whose values the result would show."""
        from gaia.services.semantics.brief import value_columns

        cols = value_columns(sql)
        if cols is None:
            return [WHOLE_FORMULA]
        sens = Sensitivity(self.g, describe=False)
        return sorted(c for c in cols if self._display_verdict(sens, asset, c).sensitive)

    def _kpis_seen(self, asset: str, rows: list[Row]) -> bool:
        """Log that numbers from private columns are shown, which only happens while masking is off. False when it
        can't be logged, and then they aren't shown (D-123)."""
        from gaia.services import masking_window

        shown = {c for r in rows for c in self._kpi_private(asset, str(r["expression_sql"]))}
        if not shown:
            return True
        try:
            access_log.record_view(
                self.g.store,
                self.actor,
                purpose="kpi_results",
                entity_type="asset",
                entity_id=asset,
                asset_id=asset,
                shown=[Shown(c, masked=False, sensitive=True) for c in sorted(shown)],
                row_count=len(rows),
                masking_on=False,
                masking_off_id=masking_window.refresh(self.g).masking_off_id,
            )
        except AccessLogUnavailable:
            return False
        return True

    def kpis_today(self, rows: list[Row]) -> dict[str, dict[str, str]]:
        """KPI -> what it comes to today (``says``) and what exact copies of rows do to it (``copies``), as this
        person may see it. Reads each table once for all of its KPIs and keeps the answer a while."""
        from gaia.services.semantics import today
        from gaia.services.semantics.sql import read_from

        by: dict[str, list[Row]] = {}
        for r in rows:
            by.setdefault(str(r["source_asset"]), []).append(r)
        kept: Any = self.g.extras.setdefault("kpis_day", {})
        out: dict[str, dict[str, str]] = {}
        for asset, some in by.items():
            open_ = {}
            for r in some:
                kid, sql = str(r["kpi_id"]), str(r["expression_sql"])
                if why := self._kpi_hidden(asset, sql):
                    out[kid] = {"says": f"Today's number is {why}", "copies": ""}
                else:
                    open_[kid] = r
            if open_ and not self._kpis_seen(asset, list(open_.values())):
                out |= {k: {"says": VALUES_UNLOGGED, "copies": ""} for k in open_}
                continue
            if not open_:
                continue
            formulas = {k: str(r["expression_sql"]) for k, r in open_.items()}
            key = (str(read_from(self.g, asset)), tuple(sorted(formulas.items())))
            at, seen = kept.get(key, (0.0, None))
            if seen is None or time.monotonic() - at > KPI_DAY:
                seen = today.numbers(self.g, asset, formulas)
                if len(kept) > 200:
                    kept.clear()
                kept[key] = (time.monotonic(), seen)
            for kid, r in open_.items():
                name, sql, unit = str(r.get("name") or ""), formulas[kid], self.kpi_unit(r)
                v = seen["values"].get(kid)
                if kid in seen["why"]:
                    says = f"It couldn't be calculated. {seen['why'][kid]}"
                elif v is None:
                    says = "No rows count for it today"
                elif isinstance(v, bool | str) or not isinstance(v, int | float | Decimal):
                    says = "It gives no number today"
                else:
                    says = f"Today {today.say(v, name, sql, unit)}"
                out[kid] = {
                    "says": says,
                    "copies": today.copies_said(self.g, asset, seen, kid, name, sql, unit),
                }
        return out

    def kpi_copies(self, asset: str, sql: str, name: str = "", unit: str | None = None) -> str:
        """What exact copies of rows do to a formula that isn't saved yet."""
        row = {"kpi_id": "new", "name": name, "source_asset": asset, "expression_sql": sql, "unit": unit}
        return self.kpis_today([row])["new"]["copies"]

    def kpi_waits(self, kpi_id: str) -> bool:
        row = items.get_current(self.g.store, "kpi", kpi_id)
        return row is not None and row["status"] in WAITING

    def kpi_copies_next(self, asset: str) -> tuple[str, str]:
        """Where the extra copies in a KPI's table are settled (``today.copies_next``)."""
        from gaia.services.semantics.today import copies_next

        step, about = copies_next(self.g, asset)
        if step == "use" and not any(str(k["source_asset"]) == asset for k in self._official_kpis()):
            return "", ""  # nothing uses the table yet, so there is nothing to change over
        return step, about

    def kpi_table_key(self, asset: str) -> str:
        """The columns that identify a row of a table, as far as Gaia knows."""
        if not self.g.store.table_exists("gaia_table_keys"):
            return ""
        rows = self.g.store.select(
            "gaia_table_keys", {"asset_id": asset, "kind": "primary", "is_current": True}
        )
        rows = [r for r in rows if r["status"] not in ("rejected", "retired")]
        return " and ".join(str(c) for c in _loads(rows[0]["columns_json"], [])) if rows else ""

    def kpi_uses(self, rows: list[Row]) -> dict[str, str]:
        """KPI -> where it is used: its metric view, and who worked with this calculation when Gaia found it."""
        from gaia.services.review import same_formula
        from gaia.services.semantics.brief import who_uses
        from gaia.services.semantics.metricview import measure_name
        from gaia.services.semantics.sql import variant_sql

        out: dict[str, str] = {}
        cands = {
            str(c["candidate_id"]): c
            for c in self.g.store.select("gaia_kpi_candidates", {"is_current": True})
        }
        refs = {}
        for p in self.g.store.select("gaia_kpi_publications", order_by="published_at"):
            refs[str(p["kpi_id"])] = str(p["object_ref"])
        for r in rows:
            kid, said = str(r["kpi_id"]), []
            if r["status"] in ("published", "drifted") and kid in refs:
                view = refs[kid].split("#")[0]
                said.append(
                    f"In Databricks as {measure_name(str(r['name']))} in {view}, for dashboards and Genie."
                )
            cand = cands.get(str(r.get("proposed_by") or "").removeprefix("candidate:"))
            for v in items.loads((cand or {}).get("variants_json"), []) or []:
                if same_formula(variant_sql(v["expression"], list(v["filters"])), r["expression_sql"]):
                    n = int(v.get("usage_count") or 0)
                    # counts only: names of people are for the page that logs who saw them
                    who = who_uses({k: x for k, x in v.items() if k != "used_by"})
                    said.append(f"Found {n:,} time{'' if n == 1 else 's'} in your queries and reports: {who}".rstrip(".") + ".")  # fmt: skip
                    break
            out[kid] = " ".join(said)
        return out

    def _provenance(self, item_type: str, item_id: str, version: Any) -> dict[str, Any] | None:
        """Which AI call drafted this version and what it was sent, as names and counts (D-132)."""
        from gaia.services import provenance

        try:
            return provenance.provenance(self.g.store, item_type, item_id, version)
        except Exception as e:  # never stops the item from showing
            log.warning("provenance of %s %s: %s", item_type, item_id, scrub_error(e))
            return None

    # -- customer values: who may see them, and a record of who did (D-123, D-125) ------------------
    def can_view_values(self, asset: str | None = None) -> bool:
        return access.can_view_values(self.roles(asset))

    def _display_verdict(self, sens: Sensitivity, asset: str | None, column: str) -> Verdict:
        """The app reads no tags: a column with no stored flag and no sensitive name/meaning is treated as
        sensitive (fail closed) until it is profiled again."""
        v = sens.verdict(asset, column)
        if v.sensitive or (asset is not None and sens.known(asset, column)):
            return v
        return Verdict(True, ("unknown",))

    def _value_views(self, item_type: str, detail: dict[str, Any]) -> list[_ValueView]:
        from gaia.services import masking_window

        row = detail["row"]
        privacy = self.g.cfg.privacy
        on = privacy.mask_pii
        sens = Sensitivity(self.g, describe=False)
        asset = detail.get("asset")
        views: list[_ValueView] = []

        def clear(key: str, sub: str | None = None, empty: Any = None) -> Callable[[], None]:
            def f() -> None:
                if sub is None:
                    detail[key] = [] if empty is None else empty
                else:
                    detail[key][sub] = [] if empty is None else empty

            return f

        if item_type == "column_meaning" and detail.get("samples"):
            col = str(row["column_name"])
            v = self._display_verdict(sens, asset, col)
            views.append(
                _ValueView(
                    "column_samples",
                    asset,
                    [Shown(col, masked=v.sensitive and on, sensitive=v.sensitive)],
                    len(detail["samples"]),
                    clear("samples"),
                )
            )
        if item_type in ("dq_rule", "dq_correction"):  # so that a person needn't know what DT1 is
            called = self.column_names(str(asset))
            detail["names"] = called
            for which in ("dry_run", "latest"):
                if detail.get(which):
                    detail[which] = {**detail[which], "names": called}
        if item_type == "dq_correction" and detail.get("preview") and row.get("column_name"):
            col = str(row["column_name"])
            v = self._display_verdict(sens, asset, col)
            if other := (_loads(row.get("params_json"), {}) or {}).get("with"):  # a swap shows both columns
                w = self._display_verdict(sens, asset, str(other))
                v = v if v.sensitive or not w.sensitive else w
            for p in detail["preview"]:
                for k in ("was", "now"):
                    if p.get(k) is not None:
                        p[k] = column_value(str(p[k]), col, v, privacy)
            views.append(
                _ValueView(
                    "dq_correction_values",
                    asset,
                    [Shown(col, masked=v.sensitive and on, sensitive=v.sensitive)],
                    len(detail["preview"]),
                    clear("preview"),
                )
            )
        if item_type == "dq_correction" and detail.get("rows"):
            mine = str(row["column_name"])
            cols = list(detail["rows"][0])
            verdicts = {
                c.lower(): self._display_verdict(
                    sens, asset, mine if c == "Becomes" else c.removesuffix(" becomes")
                )
                for c in cols
            }
            detail["rows"] = mask_rows(detail["rows"], verdicts, privacy)
            detail["rows_hidden"] = {
                c: "unchecked" if v.unchecked or v.reasons == ("unknown",) else "personal"
                for c in cols
                if on and (v := verdicts[c.lower()]).sensitive
            }
            views.append(
                _ValueView(
                    "dq_correction_values",
                    asset,
                    [
                        Shown(
                            c,
                            masked=verdicts[c.lower()].sensitive and on,
                            sensitive=verdicts[c.lower()].sensitive,
                        )
                        for c in cols
                    ],
                    len(detail["rows"]),
                    clear("rows"),
                )
            )
        if item_type == "dq_rule":
            for which in ("dry_run", "latest"):
                dr = detail.get(which) or {}
                if not dr.get("samples"):
                    continue
                cols = sorted({str(k) for r in dr["samples"] for k in r})
                verdicts = {c.lower(): self._display_verdict(sens, asset, c) for c in cols}
                if row.get("rule_type") in ("unique", "unique_combination"):
                    verdicts[HOW_MANY] = (
                        NOT_SENSITIVE  # how many rows have the value, not a column of the table
                    )
                dr["samples"] = mask_rows(dr["samples"], verdicts, privacy)
                # kept masked when the check ran, whatever is in force now (D-262)
                kept = not masking_window.was_off(
                    self.g.store, dr.get("when") or row.get("proposed_at") or row.get("updated_at")
                )
                dr["masked"] = on or kept
                dr["hidden"] = {
                    c: "unchecked" if v.unchecked or v.reasons == ("unknown",) else "personal"
                    for c in cols
                    if dr["masked"] and (v := verdicts[c.lower()]).sensitive
                }
                views.append(
                    _ValueView(
                        "dq_failing_rows",
                        asset,
                        [
                            Shown(
                                c,
                                masked=verdicts[c.lower()].sensitive and dr["masked"],
                                sensitive=verdicts[c.lower()].sensitive,
                            )
                            for c in cols
                        ],
                        len(dr["samples"]),
                        clear(which, "samples"),
                    )
                )
            params = _loads(row.get("params_json"), {}) or {}
            if isinstance(params, dict) and isinstance(params.get("values"), list) and row.get("column_name"):
                col = str(row["column_name"])
                v = self._display_verdict(sens, asset, col)
                n = len(params["values"])
                raw_values = list(params["values"])
                params["values"] = [
                    column_value(None if x is None else str(x), col, v, privacy) for x in params["values"]
                ]
                masked_any = [str(x) if x is not None else None for x in raw_values] != params["values"]
                if masked_any:
                    detail["locked_fields"] = sorted({*detail.get("locked_fields", []), "params_json"})
                detail["row"] = row = {**row, "params_json": json.dumps(params)}

                def hide_params(n: int = n) -> None:
                    p2 = _loads(detail["row"].get("params_json"), {}) or {}
                    p2["values"] = f"({n} values: data viewers only)"
                    detail["row"] = {**detail["row"], "params_json": json.dumps(p2)}

                views.append(
                    _ValueView(
                        "dq_accepted_values",
                        asset,
                        [Shown(col, masked=v.sensitive and on, sensitive=v.sensitive)],
                        n,
                        hide_params,
                        locks=("params_json",),
                    )
                )
        if item_type == "map_precedence":
            ex = [e for e in detail["evidence"] if str(e).startswith("for example ")]
            if ex:
                col = str(row.get("target_column") or "")
                key_v, col_v = self._precedence_verdicts(sens, row)

                def drop_examples() -> None:
                    detail["evidence"] = [
                        e for e in detail["evidence"] if not str(e).startswith("for example ")
                    ]

                views.append(
                    _ValueView(
                        "precedence_examples",
                        asset,
                        [
                            Shown("(business key)", masked=key_v and on, sensitive=key_v),
                            Shown(col, masked=col_v and on, sensitive=col_v),
                        ],
                        len(ex),
                        drop_examples,
                    )
                )
        if item_type == "kpi_candidate" and any(
            v.get("examples") or v.get("used_by") for v in detail.get("variants") or []
        ):

            def drop_kpi_examples() -> None:  # the queries, and the names of who ran them
                detail["variants"] = [
                    {k: x for k, x in v.items() if k not in ("examples", "used_by")}
                    for v in detail["variants"]
                ]

            n = sum(len(v.get("examples") or []) for v in detail["variants"])
            views.append(
                _ValueView(
                    "kpi_query_examples",
                    asset,
                    [Shown("(query text)", masked=True, sensitive=False)],
                    n,
                    drop_kpi_examples,
                )
            )
        if item_type == "ref_table" and (detail.get("ref") or {}).get("values"):
            src_asset = str(row.get("source_asset") or "") or None
            col = str(row.get("source_column") or "")
            v = self._display_verdict(sens, src_asset, col) if col else Verdict(False)

            def counts_only() -> None:
                vals = detail["ref"]["values"]
                detail["ref"]["withheld"] = {
                    "codes": len(vals),
                    "untranslated": sum(1 for x in vals if not x.get("target_value")),
                }
                detail["ref"]["values"] = []

            views.append(
                _ValueView(
                    "ref_codes",
                    src_asset or asset,
                    [Shown(col or "(code)", masked=False, sensitive=v.sensitive)],
                    len(detail["ref"]["values"]),
                    counts_only,
                )
            )
        if item_type == "map_artifact" and has_code_literals(str(row.get("code") or "")):

            def redact_artifact() -> None:
                detail["row"] = {**detail["row"], "code": redact_code_literals(str(detail["row"]["code"]))}
                detail["code_withheld"] = CODE_WITHHELD

            views.append(
                _ValueView(
                    "generated_code",
                    asset,
                    [Shown("(code values)", masked=False, sensitive=False)],
                    1,
                    redact_artifact,
                    locks=("code",),
                )
            )
        if item_type == "pipeline_artifact" and detail.get("code"):
            c = detail["code"]
            if any(has_code_literals(x) for x in [*c["files"].values(), c["diff"]]):

                def redact_pipeline() -> None:
                    c["files"] = {f: redact_code_literals(x) for f, x in c["files"].items()}
                    c["diff"] = redact_code_literals(c["diff"])
                    detail["code_withheld"] = CODE_WITHHELD

                views.append(
                    _ValueView(
                        "generated_code",
                        None,
                        [Shown("(code values)", masked=False, sensitive=False)],
                        len(c["files"]),
                        redact_pipeline,
                        assets=self._pipeline_reads(str(c["pipeline_id"])),
                    )
                )
        return views

    def can_download_pipeline(self, pid: str) -> bool:
        return self.can_download_values(self._pipeline_reads(pid))

    def _pipeline_reads(self, pid: str) -> tuple[str, ...]:
        """The tables a pipeline reads, whose values its code can hold."""
        rows = self.g.store.select("gaia_pipeline_sources", {"pipeline_id": pid, "is_current": True})
        return tuple(sorted({str(r["asset_id"]) for r in rows if r.get("asset_id")}))

    def _precedence_verdicts(self, sens: Sensitivity, row: Row) -> tuple[bool, bool]:
        """The business key's and the column's verdicts, as propose_precedence masked them. Fails closed."""
        from types import SimpleNamespace

        from gaia.services.mapping.project import load_project

        proj = SimpleNamespace(project_id=row.get("project_id"))
        col = str(row.get("target_column") or "")
        try:
            col_v = sens.target(proj, col).sensitive
        except Exception:
            col_v = True
        try:
            name = str(self.project(str(row.get("project_id")))["name"])
            key = load_project(self.g, name).model.business_keys[0].name
            key_v = sens.target(proj, key).sensitive
        except Exception:
            key_v = True
        return key_v, col_v

    def _guard_values(self, item_type: str, item_id: str, detail: dict[str, Any], *, like: str = "") -> None:
        """``like``: the item type whose values these are shown as."""
        from gaia.services import masking_window

        mask = masking_window.refresh(self.g)
        views = self._value_views(like or item_type, detail)
        if not views:
            return
        version = detail["row"].get("version")
        ver = int(version) if version is not None else None
        for v in views:
            if not (
                self.can_view_values(v.asset) if v.assets is None else self.can_download_values(v.assets)
            ):
                v.withhold()
                if v.locks:
                    detail["locked_fields"] = sorted({*detail.get("locked_fields", []), *v.locks})
                detail["values_withheld"] = VALUES_WITHHELD
                access_log.record_denial(
                    self.g.store, self.actor, entity_type=item_type, entity_id=item_id, purpose=v.purpose
                )
                continue
            try:
                access_log.record_view(
                    self.g.store,
                    self.actor,
                    purpose=v.purpose,
                    entity_type=item_type,
                    entity_id=item_id,
                    entity_version=ver,
                    asset_id=v.asset,
                    shown=v.shown,
                    row_count=v.row_count,
                    masking_on=mask.on,
                    masking_off_id=None if mask.on else mask.masking_off_id,
                )
            except AccessLogUnavailable:
                v.withhold()
                if v.locks:
                    detail["locked_fields"] = sorted({*detail.get("locked_fields", []), *v.locks})
                detail["values_withheld"] = VALUES_UNLOGGED

    def drift_for(self, item_type: str, item_id: str) -> Row | None:
        rows = self.g.store.select(
            "gaia_drift_events",
            {"entity_type": item_type, "entity_id": item_id},
            order_by="detected_at DESC",
            limit=1,
        )
        return rows[0] if rows else None

    def _samples(self, asset_id: str, column: str) -> list[dict[str, Any]]:
        """Top values from the latest profile, masked the way the model sees them (spec 13.2). One
        sensitivity check (D-118): stored profile flag, approved meaning, name; unknown columns fail closed.
        Not logged here: ``item`` logs what it shows."""
        rows = self.g.store.select("gaia_profiles", {"asset_id": asset_id, "column_name": column})
        if not rows:
            return []
        latest = max(rows, key=lambda r: str(r.get("profiled_at") or ""))
        prof = json.loads(latest["profile_json"])
        sens = Sensitivity(self.g, describe=False)
        v = sens.verdict(asset_id, column, stored=prof.get("sensitive"))
        sensitive = v.sensitive or (prof.get("sensitive") is None and not sens.known(asset_id, column))
        return mask_top_values(
            prof.get("top_values") or [], sensitive_column=sensitive, privacy=self.g.cfg.privacy
        )

    def _look_first(self, asked: list[tuple[str, str, Row | None]], *, changing: bool = False) -> None:
        """Raise ``LookFirst`` with the rows these approvals leave out, unless this person has just agreed to
        them in the window that shows them (D-254). Nothing left out today: there is nothing to show, and it goes on. ``changing``: the items are
        approved already, so only a change of what is left out counts."""
        found: list[leftout.Seen] = []
        new: list[str] = []
        fails: list[leftout.Seen] = []
        still: list[str] = []
        self.tried_clean = 0
        for item_type, item_id, edits in asked:
            row = items.get_current(self.g.store, item_type, item_id)
            if row is None:
                continue
            then = {**row, **(edits or {})}
            what = leftout.signature(item_type, item_id, then)
            if leftout.counts_only(item_type, then):
                if (
                    not leftout.is_agreed(what)
                    and not (changing and what == leftout.signature(item_type, item_id, row))
                    and self.review.may(self.actor, row, item_type, "approve")
                    and (x := self._most_fail(item_id, then))
                ):
                    fails.append(x)
                    still.append(what)
                continue
            if (
                not (item_type == "map_artifact" or leftout.takes_out(item_type, then))
                or leftout.is_agreed(what)
                or (changing and what == leftout.signature(item_type, item_id, row))
                or not self.review.may(self.actor, row, item_type, "approve")
                # a business rule leaves rows out once its SQL is approved, after its words
                or (item_type == "business_rule" and (changing or business_rules.pending_half(row) != "sql"))
            ):
                continue
            new.append(what)
            try:
                parts = leftout.parts(self.g, item_type, then)
                found += [x for p in parts if (x := self._left_out(p, item_type, item_id)).total]
            except leftout.CantShow as e:
                if then.get("action") != "quarantine" and not isinstance(e, leftout.CantTell):
                    raise
                # those rows are kept aside, so they can still be looked at
                found.append(leftout.Seen(str(e), 0, None))
        if found or fails:
            raise leftout.LookFirst(found, new + still, fails=fails)
        self.tried_clean = len(new)  # tried on today's rows, and none is left out

    def _most_fail(self, check: str, row: Row) -> leftout.Seen | None:
        """The rows of a check that only counts, when half of today's rows or more fail it."""
        try:
            got = leftout.most_fail(self.g, row)
        except Exception as e:  # nothing is lost by approving it, so what can't be counted doesn't stop it
            log.info("couldn't try the check %s: %s", check, scrub_error(e, 200))
            return None
        if got is None:
            return None
        part, failed, n = got
        name = part.why.removeprefix("Rows that fail today: ")
        why = f"{name}: {'every row fails' if failed == n else 'most rows fail'} this today, {failed:,} of {n:,}"
        try:
            seen = self._left_out(dataclasses.replace(part, why=why), "pipeline_expectation", check)
        except leftout.CantShow:
            return leftout.Seen(f"{why}. You may not see these rows.", failed, None)
        return seen if seen.total else None

    def pipeline_narrows(self, pid: str) -> list[Row]:
        """The approved filters and joins that can leave rows out, of the mappings whose tables this pipeline
        fills."""
        from gaia.services.pipelines.draft import load_spec

        s = self.g.store
        fills = {str(x.target).lower() for x in load_spec(self.g, pid).datasets if x.target}
        projects = {
            str(a["project_id"]): str(a["target_object"])
            for a in s.select("gaia_map_artifacts", {"is_current": True})
            if str(a["target_object"]).lower() in fills
        }
        return [
            {
                **r,
                "item_type": t,
                "item_id": str(r[ITEM_TYPES[t].id_col]),
                "fills": projects[str(r["project_id"])],
                **(
                    {"only_blanks": self._only_blanks(r), "takes_from": self._takes_from(r)}
                    if t == "map_filter"
                    else {}
                ),
            }
            for t in ("map_filter", "map_join")
            if projects and s.table_exists(ITEM_TYPES[t].table)
            for r in s.select(ITEM_TYPES[t].table, {"is_current": True})
            if str(r.get("project_id")) in projects and r["status"] in DONE and leftout.takes_out(t, r)
        ]

    def _only_blanks(self, row: Row) -> str | None:
        """The main table's name, when this filter reads a joined table and leaves none of the main rows out."""
        from gaia.services.mapping.filters import only_blanks
        from gaia.services.mapping.project import load_project

        try:
            main = only_blanks(self.g, load_project(self.g, str(row["project_id"])), row)
        except (KeyError, ValueError) as e:  # its card still says what the filter keeps
            log.info("can't tell what filter %s does: %s", row.get("filter_id"), scrub_error(e))
            return None
        return AssetRef.parse(main).table if main else None

    def _takes_from(self, row: Row) -> str | None:
        """The main table's name, when this filter reads a joined table and leaves rows of the main one out."""
        from gaia.services.mapping.filters import home, leaves_rows
        from gaia.services.mapping.project import load_project

        if not leaves_rows(row):
            return None
        try:
            main = home(self.g, load_project(self.g, str(row["project_id"])), str(row["asset_id"]))[1]
        except (KeyError, ValueError) as e:  # its condition still says what it keeps
            log.info("can't tell what filter %s takes out: %s", row.get("filter_id"), scrub_error(e))
            return None
        return None if main.lower() == str(row["asset_id"]).lower() else AssetRef.parse(main).table

    def rows_by_code(self, pid: str) -> list[tuple[str, str, list[leftout.Seen]]]:
        """What the code itself leaves out of each table of this pipeline, today: rows that repeat a key. For each:
        the table, the version of the mapping's code, and the rows."""
        from gaia.services.pipelines.draft import load_spec

        out = []
        datasets = [d for d in load_spec(self.g, pid).datasets if d.target and d.kind != "files"]
        rows = self.g.store.select("gaia_map_artifacts") if datasets else []
        for d in datasets:
            arts = [a for a in rows if str(a.get("target_object") or "").lower() == str(d.target).lower()]
            # the version the pipeline loads: a newer one can wait
            made = str(d.properties.get("gaia.mapping_version") or "")
            art = next((a for a in arts if (str(a["version"]) == made if made else a["is_current"])), None)
            if art is None:
                continue
            seen = []
            try:
                parts = leftout.by_code(self.g, art, keys_too=d.kind == "merge_task")
            except leftout.CantShow as e:
                out.append((str(d.target), str(art["version"]), [leftout.Seen(str(e), 0, None)]))
                continue
            for part in parts:
                if d.kind == "streaming_table" and "rows not used" in part.why.lower():
                    continue  # it adds each row it reads, repeats too
                try:
                    seen.append(self._left_out(part, "map_artifact", str(art["artifact_id"])))
                except leftout.CantShow as e:
                    seen.append(leftout.Seen(f"{part.why}. {e}", 0, None))
            if seen:
                out.append((str(d.target), str(art["version"]), seen))
        return out

    def open_copies(self, pid: str) -> list[Row]:
        """The waiting questions about exact copies in the sources of this pipeline's tables: until one is answered,
        the table counts those rows more than once."""
        s = self.g.store
        row = items.get_current(s, "pipeline", pid) or {}
        projects = items.loads(row.get("project_ids_json"), []) or []
        if not projects or not s.table_exists("gaia_map_filters"):
            return []
        names = {str(p["project_id"]): str(p["name"]) for p in self.mapping_projects()}
        return [
            {**r, "fills": str(r.get("target_entity") or names.get(str(r["project_id"])) or "")}
            for r in s.select("gaia_map_filters", {"is_current": True, "status": list(items.WAITING)})
            if str(r["project_id"]) in projects and is_copies(r)
        ]

    def rows_left_out(self, item_type: str, item_id: str) -> list[leftout.Seen]:
        """The rows an approved item leaves out of today's data, to look at again (D-260)."""
        row = self.review.get(item_type, item_id)
        try:
            return [self._left_out(p, item_type, item_id) for p in leftout.parts(self.g, item_type, row)]
        except leftout.CantShow as e:
            return [leftout.Seen(str(e), 0, None)]

    def _sees_rows(self, part: leftout.Part, made_by: list[str]) -> bool:
        """Rows of a table: the role on it, and on the joined tables shown beside it. Rows of a new table: on
        everything that each mapping filling it reads, or on what it fills. What Gaia can't tell isn't a yes, except
        for a role on every table."""
        from gaia.services import area

        if access.can_view_values(self.review.global_roles(self.actor)):
            return True
        if part.asset:
            return all(self.can_view_values(a) for a in (part.asset, *(a for _, a, _ in part.beside)))
        about = [area.of_project(self.g, x) for x in made_by]
        return bool(about) and all(area.missing(self.can_view_values, [x]) == [] for x in about)

    def _made_verdict(self, sens: Sensitivity, projects: list[Any], column: str) -> Verdict:
        """A column of a new table, whose rows can be from any version of the mappings that fill it."""
        said = [sens.target(p, column, ever=True) for p in projects]
        if hit := next((v for v in said if v.sensitive), None):
            return hit
        gaias = column.startswith(("_gaia_", "__")) or column.lower() in AUDIT_COLUMNS
        if gaias or any(sens.ever_filled(p, column) for p in projects):
            return sens.verdict(None, column)
        return Verdict(True, ("unknown",))

    def _left_out(self, part: leftout.Part, entity_type: str, entity_id: str) -> leftout.Seen:
        from gaia.services import area, masking_window
        from gaia.services.mapping.project import load_project

        try:
            total, rows = leftout.look(self.g, part)
        except Exception as e:
            why = no_access(e) or f"They couldn't be read: {scrub_error(e, 200)}"
            raise leftout.CantShow(f"This leaves rows out, and nobody can view them yet. {why}") from e
        if not total:
            return leftout.Seen(part.why, 0, [], blanks=part.blanks)
        # rows of a new table: the mappings that fill it, by which it says whose rows and which columns they are
        made_by = (
            []
            if part.asset
            else [part.project_id]
            if part.project_id
            else area.projects_of(self.g, entity_id, ever=True)
            if entity_type == "pipeline"
            else []
        )
        if not self._sees_rows(part, made_by):
            access_log.record_denial(
                self.g.store,
                self.actor,
                entity_type=entity_type,
                entity_id=entity_id,
                purpose="rows_left_out",
            )
            raise leftout.CantShow(
                "This leaves rows out, and you may not see them. Someone who may see values has to "
                "approve it."
            )
        mask = masking_window.refresh(self.g)
        sens = Sensitivity(self.g, describe=False)
        projects = []
        for x in made_by:
            with contextlib.suppress(KeyError):  # deleted since: its columns are ones Gaia can't judge
                projects.append(load_project(self.g, x))
        verdicts: dict[str, Verdict] = {}
        joined = {x.lower(): (a, c) for x, a, c in part.beside}
        for c in rows[0]:
            if c.lower() in part.personal:
                v = Verdict(True, ("personal",))
            elif c.lower() in joined:
                v = self._display_verdict(sens, *joined[c.lower()])
            elif part.asset:
                v = self._display_verdict(sens, part.asset, c)
            else:
                v = self._made_verdict(sens, projects, c)
            verdicts[c.lower()] = v
        try:
            access_log.record_view(
                self.g.store,
                self.actor,
                purpose="rows_left_out",
                entity_type=entity_type,
                entity_id=entity_id,
                asset_id=part.asset,
                shown=[
                    Shown(c, masked=mask.on and v.sensitive, sensitive=v.sensitive)
                    for c, v in verdicts.items()
                ],
                row_count=len(rows),
                masking_on=mask.on,
                masking_off_id=None if mask.on else mask.masking_off_id,
                dedupe_extra=(part.why,),
            )
        except AccessLogUnavailable as e:
            raise leftout.CantShow(VALUES_UNLOGGED) from e
        # the columns that decide it come first: with personal data masked, the rest of the rows can look alike
        named = {w.lower() for w in re.findall(r"\w+", re.split(r"\bWHERE\b|\bON\b", part.sql)[-1])} | set(
            joined
        )
        order = sorted(rows[0], key=lambda c: c.lower() not in named)
        rows = [{c: r.get(c) for c in order} for r in rows]
        plain = [c for c in order if c.lower() in named and not verdicts[c.lower()].sensitive]
        return leftout.Seen(
            part.why,
            total,
            mask_rows(rows, verdicts, self.g.cfg.privacy),
            part.sql,
            mask.on,
            part.blanks,
            leftout.in_common(rows, plain, total),
        )

    def approve_checks(self, checks: list[tuple[str, Row | None]]) -> Any:
        """Several checks of a pipeline at once, each with what a person picked for a failing row."""
        kind = "pipeline_expectation"
        self._look_first([(kind, x, edits) for x, edits in checks])
        for x, edits in checks:
            if edits:
                self.approve(kind, x, edits=edits)
        return self.review.bulk_approve(kind, [x for x, edits in checks if not edits], self.actor)

    def approve_code_and(
        self, artifact_id: str, checks: list[str], schedule: str | None, note: str | None = None
    ) -> Any:
        """A pipeline's code with the checks and the schedule (its pipeline id) the person was shown beside it. The
        rows the checks leave out are shown first, and the code comes last: when one of the others can't be approved,
        the code still waits. Returns what ``approve_checks`` does, or True."""
        res = self.approve_checks([(x, None) for x in checks]) if checks else True
        if left := getattr(res, "skipped", None):
            raise ValueError(
                f"The code isn't approved yet, because a check couldn't be: {next(iter(left.values()))}. "
                "Decide it under Checks first."
            )
        if schedule:
            self.approve("pipeline", schedule, note=note)
        self.approve("pipeline_artifact", artifact_id, note=note)
        return res

    def set_aside(self, pid: str) -> list[str]:
        """The tables of this pipeline that keep failing rows until someone deletes them."""
        from gaia.services.pipelines import governance as pg
        from gaia.services.pipelines.draft import running_spec
        from gaia.services.pipelines.release import deployed

        out = [
            t
            for env in deployed(self.g, pid)
            for t in pg.quarantine_tables(self.g, running_spec(self.g, pid, env), env, ever=True)
        ]
        return list(dict.fromkeys(t.fq_name for t in out if t.streaming))

    def rows_aside(self, pid: str, env: str) -> list[dict[str, Any]]:
        """The rows this pipeline's checks set aside, for a person to look at: the table they are in, the first
        rows with personal data masked, and how many failed each check, in the check's own words. Read from the
        version that runs there, whatever waits."""
        from gaia.services.pipelines import governance as pg
        from gaia.services.pipelines.draft import running_spec

        spec = running_spec(self.g, pid, env)
        tables = pg.quarantine_tables(self.g, spec, env, ever=True)
        return self._aside_seen(pid, spec, [(t, pg.rows_aside(self.g, t)) for t in tables])

    def rows_back(self, pid: str) -> list[dict[str, Any]]:
        """The rows production keeps aside now that pass the checks of the newest version, because a check changed or
        is gone. Like ``rows_aside``, with ``stays``: they only load when the table is rebuilt."""
        from gaia.services.pipelines import governance as pg
        from gaia.services.pipelines.draft import running_spec
        from gaia.services.pipelines.release import deployed, next_spec

        if "prod" not in deployed(self.g, pid):
            return []
        now = running_spec(self.g, pid, "prod")
        return self._aside_seen(pid, now, pg.rows_back(self.g, now, next_spec(self.g, pid)))

    def rows_gone(self, pid: str) -> list[leftout.Seen]:
        """The rows in production's tables now that the newest version wouldn't make again, table by table."""
        from gaia.services.pipelines.draft import running_spec
        from gaia.services.pipelines.release import deployed, for_env, next_spec

        if "prod" not in deployed(self.g, pid):
            return []
        now = running_spec(self.g, pid, "prod")
        try:
            parts = leftout.rows_gone(self.g, now, next_spec(self.g, pid), for_env(self.g, now, "prod"))
            return [p if isinstance(p, leftout.Seen) else self._left_out(p, "pipeline", pid) for p in parts]
        except leftout.CantShow as e:
            return [leftout.Seen(f"Gaia can't say which rows leave production's tables. {e}", 0, None)]

    def tables_going(self, pid: str) -> list[Any]:
        """The tables in production that the newest version doesn't build any more (``before.Going``)."""
        from gaia.services.pipelines import before

        return before.going(self.g, pid)

    def values_changing(self, pid: str) -> list[Any]:
        """The columns that get another value in rows that are in production now (``before.Changing``)."""
        from gaia.services.pipelines import before

        return before.changing(self.g, pid)

    def _aside_seen(self, pid: str, spec: Any, tables: list[tuple[Any, leftout.Part]]) -> list[Row]:
        from gaia.services.pipelines import governance as pg

        words = {
            x.name: str(x.description or x.name).rstrip(".") for d in spec.datasets for x in d.expectations
        }
        out = []
        for t, part in tables:
            if not self._there(t.fq_name):
                continue
            try:
                seen = self._left_out(part, "pipeline", pid)
                failed = pg.aside_by_check(self.g, t) if seen.total else {}
            except leftout.CantShow as e:
                # its own words are about an approval, and nothing is approved here
                why = (
                    scrub_error(e.__cause__, 200)
                    if e.__cause__
                    else "You may not see values of these tables."
                )
                seen, failed = leftout.Seen(f"The rows in {t.fq_name} can't be shown. {why}", 0, None), {}
            out.append(
                {
                    "table": t.fq_name,
                    "of": t.of,
                    "stays": t.streaming,
                    "seen": seen,
                    "checks": {words.get(k, k.replace("_", " ")): n for k, n in failed.items()},
                }
            )
        return out

    def delete_set_aside(self, pid: str, before: str) -> int:
        """Agree to delete the failing rows this pipeline set aside before ``before`` (a date), once this person
        has seen them. The pipeline's next check deletes them (D-254)."""
        from gaia.services.pipelines import governance as pg

        if not self.can_run_jobs():
            raise self._deny(
                "delete_set_aside", "engineer", "only engineers and admins delete rows", "pipeline", pid
            )
        tables = [t for t in self.set_aside(pid) if self._there(t)]
        what = leftout.signature("quarantine", pid, {"before": before}) + before
        if not leftout.is_agreed(what):
            seen = [self._left_out(pg.old_rows(self.g, pid, t, before), "pipeline", pid) for t in tables]
            if not (seen := [x for x in seen if x.total]):
                return 0
            raise leftout.LookFirst(seen, [what], deletes=True)
        for t in tables:
            pg.agree_to_delete(self.g, t, before, self.actor.name)
        return len(tables)

    def _there(self, table: str) -> bool:
        return bool(self.g.engine.table_exists(AssetRef.parse(table)))

    def approve(
        self,
        item_type: str,
        item_id: str,
        *,
        note: str | None = None,
        edits: Row | None = None,
        on_behalf: dict[str, str] | None = None,
    ) -> Row:
        """``on_behalf``: the decision was agreed outside GAIA (acting_for, method, evidence_ref, reason; D-134)."""
        ob = _on_behalf(on_behalf)
        if item_type == "kpi_candidate":
            # Approving a KPI found by Gaia means certifying its recommended version (D-065); a bare
            # approval would leave nothing to publish.
            from gaia.services.semantics.decide import KPIChoice

            cand = items.get_current(self.g.store, "kpi_candidate", item_id)
            if cand is None:
                raise KeyError(f"no KPI candidate {item_id}")
            variant = (edits or {}).get("recommended_variant") or cand.get("recommended_variant")
            self.certify(
                item_id,
                [KPIChoice(name=str(cand["kpi_name"]), variant=variant)],
                note=note,
                on_behalf=on_behalf,
            )
            return items.get_current(self.g.store, "kpi_candidate", item_id) or cand
        if item_type == "dq_correction":
            from gaia.services.quality.correct import approval_problem

            row = self.review.get(item_type, item_id)
            if self.review.may(self.actor, row, item_type, "approve") and (
                why := approval_problem(self.g, row)
            ):
                raise ValueError(why)
        if item_type == "gov_control":
            self._can_apply(item_id)
        edits = self._unlocked(item_type, item_id, edits)
        if item_type == "kpi" and edits and "name" in edits:
            from gaia.services.semantics.decide import name_is_free

            row = self.review.get("kpi", item_id)
            name_is_free(self.g.store, str(row["source_asset"]), item_id, str(edits["name"] or ""))
        if item_type == "business_rule" and edits:
            edits = self._sql_for_the_words(item_id, edits)
        self._look_first([(item_type, item_id, edits)])
        fix = self._fits_the_grouping(item_type, item_id, edits)
        if fix is not None and item_type == "map_aggregation":  # it is the grouping itself that changes
            edits, fix = fix.edits(), None
        before = items.get_current(self.g.store, item_type, item_id) if item_type == "mapping" else None
        widen = item_type == "map_branch" and self._adds_to_key(item_id)
        out = self.review.approve(
            item_type, item_id, self.actor, note=note, edits=edits or None, on_behalf=ob
        )
        if fix is not None:
            regroup.save(
                self.g, self.review, self.actor, fix, f"Follows the change of {out['target_column']}"
            )
        if item_type == "kpi":
            out = self._own_formula_too(out, note, ob)
        if (
            item_type == "pipeline_artifact"
            and out["status"] in items.WAITING
            and ob is None
            and self.alone()
        ):
            # a breaking change: its impact is accepted, and an admin alone means the code with it (D-255)
            out = self.review.approve(item_type, item_id, self.actor, note=note)
        if before is not None:
            self._key_moved(before, out)
            self._regenerate(before)
        if widen:  # the card asked whether to add it, so approving it does
            self.fix_target(str(out["project_id"]), key=True)
            self.after_note = "The key is changed. Mappings are being proposed again."
            return out
        self._redraft(item_type, out)
        self.after_note = self._what_came_of_it(item_type, item_id, edits, out)
        return out

    def _adds_to_key(self, branch: str) -> bool:
        """Approving this card about a table's rows changes the table's key (``fix_target``)."""
        row = self.review.get("map_branch", branch)
        return (
            bool(missing_part(row))
            and self.can_create_mapping_project()
            and self.key_gap(str(row["project_id"])) is not None
        )

    def _own_formula_too(self, row: Row, note: str | None = None, on_behalf: Any = None) -> Row:
        """An admin who may do every step alone and presses Save and approve gets both: their formula is saved, then
        approved, and the approval is flagged as one person's (D-255). For anyone else it waits (D-198)."""
        if (
            row.get("status") not in items.WAITING
            or str(row.get("proposed_by")) != f"user:{self.actor.name}"
            or not self.alone()
        ):
            return row
        self.review.approve("kpi", str(row["kpi_id"]), self.actor, note=note or None, on_behalf=on_behalf)
        return items.get_current(self.g.store, "kpi", str(row["kpi_id"])) or row

    def _can_apply(self, control_id: str) -> None:
        """An access change that can't be carried out until something is chosen isn't approved: the approval would
        only come back turned down (D-262)."""
        from gaia.services import governance

        row = self.review.get("gov_control", control_id)
        if governance.behind(self.g, row):  # what this person looked at isn't what would be put in place
            governance.follow_choices(self.g, governance.APPLIER, [control_id])
            raise ValueError(
                "The choices in the step Choose who decides changed, so this change was updated and "
                "nothing was approved. Review it again, then approve it."
            )
        if why := governance.not_chosen(self.g, governance.control_of(row)):
            raise ValueError(why)

    def _sql_for_the_words(self, rule_id: str, edits: Row) -> Row:
        """A business rule whose words change gets its SQL written again from the new words, unless the person
        changed the SQL too. When Gaia can't write it, the rule says that the two may not agree."""
        from gaia.services import rule_drafting

        row = self.review.get("business_rule", rule_id)
        edits = {k: v for k, v in edits.items() if v != row.get(k)}
        if edits.get("expression_sql") and "inputs_json" not in edits:  # a column typed into the SQL
            had = _loads(row.get("inputs_json"), []) or []
            names = {str(i["name"]): i.get("column") for i in had}
            got = self.rule_sql(str(edits["expression_sql"]), known=names)
            used = {x.name for x in got.inputs}
            if not got.problem and all(x.sure for x in got.inputs) and used - set(names):
                more = [{"name": x.name, "term": x.term, "column": x.column} for x in got.inputs]
                kept = [i for i in had if str(i["name"]) in used]
                new = [i for i in more if i["name"] not in names]
                edits |= {"expression_sql": got.sql, "inputs_json": items.dumps([*kept, *new])}
        if (
            "statement" not in edits
            or "expression_sql" in edits
            or not row.get("expression_sql")
            or row.get("rule_type") == "precedence"
            or not (
                self.review.may(self.actor, row, "business_rule", "approve")
                or self.review.may(self.actor, row, "business_rule", "change")
            )
        ):
            return edits
        try:
            again = rule_drafting.sql_for(self.g, row, str(edits["statement"]))
        except (
            Exception
        ) as e:  # the change is saved anyway, and the page says the SQL is older than the words
            log.warning("the SQL of rule %s wasn't written again: %s", rule_id, scrub_error(e))
            again = None
        if again:
            self._sql_again = rule_id
            return {**edits, **again}
        return edits

    _sql_again = ""  # the rule whose SQL Gaia has just written again

    after_note = ""  # what the person should know right after an approval, besides that it is approved

    def _what_came_of_it(self, item_type: str, item_id: str, edits: Row | None, saved: Row) -> str:
        if item_type == "dq_rule":
            tried, self._tried = self._tried, None
            return self._new_numbers(item_id, tried[1]) if tried and tried[0] == item_id else ""
        if item_type == "business_rule":
            again, self._sql_again = self._sql_again, ""
            if again == item_id:
                return "The SQL was rewritten for the new wording. Check it before you approve it."
        if item_type == "mapping" and edits and "transform_expr" in edits:
            text = texts.moved(self.g, regroup.project_of(self.g, saved)).get(
                str(saved["target_column"]).lower()
            )
            if text is not None:
                return self._text_follows(text)
        # where a job publishes it later, there is nothing newer than what was saved
        later = getattr(self.review.on_approved, "aside", False)
        now = saved if later else items.get_current(self.g.store, item_type, item_id) or {}
        if now.get("status") == "approved" and now.get("publish_error"):
            return f"Approved, but not in Databricks yet: {plain_error(str(now['publish_error']))}"
        return ""

    @staticmethod
    def _text_follows(x: texts.Moved) -> str:
        return (
            f"The text of {x.column}, “{x.was}”, was written for its old source. "
            + (
                f"The table gets the text of the new one: “{x.now}”. "
                if x.now
                else "It isn't written on the table, and Gaia asks for a new one under Meanings after the build. "
            )
            + "To write your own, change it in step 1 of this project."
        )

    def texts_to_check(self, project_id: str) -> list[str]:
        """The descriptions of a project's columns that were written for a source the column no longer reads."""
        from gaia.services.mapping.project import load_project

        return [self._text_follows(x) for x in texts.moved(self.g, load_project(self.g, project_id)).values()]

    def try_change(self, rule_id: str, edits: Row) -> dict[str, Any]:
        """What a rule would find with a person's change, before they approve it. Nothing is stored (D-263)."""
        from gaia.services.quality.can_run import RuleCantRun, try_rule

        none: dict[str, Any] = {"fail_rate": None, "rows_failed": 0, "rows_checked": 0, "samples": []}
        row = self.review.get("dq_rule", rule_id)
        try:
            res = try_rule(self.g, {**row, **(self._unlocked("dq_rule", rule_id, edits) or {})})
        except (RuleCantRun, ValueError) as e:  # a half typed value: say so, and leave the page usable
            return {**none, "error": str(e)}
        got = {
            "fail_rate": res.fail_rate,
            "rows_failed": res.rows_failed,
            "rows_checked": res.rows_checked,
            "samples": [] if self.read_only() else res.samples,
            "when": items.now(),
        }
        return self._shown_rows(rule_id, row, got)

    def _new_numbers(self, rule_id: str, res: Any) -> str:
        """Keep what the approval's own run found: the numbers beside a changed rule were about the rule before
        (D-260), and one that couldn't run before can now."""
        from gaia.services.quality import tried
        from gaia.services.quality.drafting import dryrun_evidence

        row = items.get_current(self.g.store, "dq_rule", rule_id) or {}
        old = [x for x in _loads(row.get("evidence_json"), []) or [] if not str(x).startswith("dry run:")]
        items.set_fields(
            self.g.store,
            "dq_rule",
            row,
            {
                "dryrun_rows_checked": res.rows_checked,
                "dryrun_rows_failed": res.rows_failed,
                "dryrun_fail_rate": round(res.fail_rate, 6),
                "dryrun_samples_json": items.dumps(res.samples),
                "evidence_json": items.dumps(
                    [*old, *dryrun_evidence(res, self.g.cfg.quality.max_dryrun_fail_rate)]
                ),
                **tried.stamp(self.g, tried.version_of(self.g, str(row["asset_id"]))),
            },
            actor=self.actor.name,
            action="test_run",
        )
        if res.rows_checked <= 1:
            return f"Rule approved. The table {'fails' if res.rows_failed else 'passes'} it today."
        return f"Rule approved. {res.rows_failed:,} of {res.rows_checked:,} rows fail it today."

    def failing_query(self, rule_id: str, *, full: bool = False) -> str:
        """The query for every row that fails a rule, for someone to run with their own access. ``full``: to copy
        from the page, with each table's catalog, which a local copy of the data has no use for."""
        from gaia.adapters.databricks.sql import quote_name
        from gaia.services.quality.compiler import compile_rule
        from gaia.services.quality.rules import spec_from_row

        row = items.get_current(self.g.store, "dq_rule", rule_id)
        if row is None or self.read_only():
            return ""
        asset = AssetRef.parse(str(row["asset_id"]))
        try:
            spec, schema = spec_from_row(row), self.g.collector.describe(asset)
            ref = spec.params.get("ref_asset") if spec.type == "referential" else None

            def name(a: AssetRef) -> str:
                return quote_name(a.catalog, a.schema_, a.table) if full else self.g.engine.table_name(a)

            there = name(AssetRef.parse(str(ref))) if ref else None
            table = name(asset)
            c = compile_rule(spec, schema, table, ref_table=there)
        except Exception:
            return ""
        if c.kind == "row":
            return f"SELECT *\nFROM {table}\nWHERE {c.fail_expr}"
        return c.sample_sql.format(limit=10000) if c.sample_sql else ""

    def _redraft(self, item_type: str, row: Row) -> None:
        """A pipeline check that was changed or rejected isn't what the code does: write the code again (D-222).
        So is the code of a mapping that changed (D-229)."""
        if item_type in ("mapping", "map_join", "map_filter", "map_aggregation", "map_branch"):
            self._code_again(str(row.get("project_id") or ""))
            return
        if item_type not in ("pipeline_expectation", "map_artifact") or not self.can_run_jobs():
            return
        from gaia.services.pipelines.draft import out_of_step

        pid = str(row.get("pipeline_id") or "")
        try:
            if item_type == "map_artifact":  # a pipeline that loads this table takes its newer code
                loads_it = self.pipeline_of(str(row["project_id"]))
                if row["status"] not in DONE or not loads_it or loads_it.get("status") == "retired":
                    return
                pid = str(loads_it["pipeline_id"])
            if out_of_step(self.g, pid):
                self.start_job("gaia-pipe-draft", again=True)
        except Exception as e:  # the decision stands, and the release says what is missing
            log.warning("couldn't start the pipeline draft for %s: %s", pid, e)

    def build_stopped(self, art: Row) -> bool:
        """Approved code whose table isn't built while no run is building it: the run was cut off or never started.
        The page said "being built" for good. The first minutes don't count, since a run takes a moment to start."""
        if art["status"] != "approved":
            return False
        at = canonical_time(art.get("reviewed_at"))
        if at and datetime.now(UTC) - datetime.fromisoformat(at) < timedelta(minutes=3):
            return False
        return not self.job_state(PUBLISH_JOB).busy

    def code_behind(self, project: str) -> bool:
        """Whether this project's mappings were decided differently after its code was written (D-263)."""
        from gaia.services.mapping.codegen import behind

        return behind(self.g, project)

    def _code_again(self, pid: str) -> None:
        """Write and check a project's code again after a change to what it was made from."""
        if not pid or not self.can_run_jobs():
            return
        if not self.g.store.select("gaia_map_artifacts", {"project_id": pid, "is_current": True}):
            return  # no code yet: it is written once every mapping is decided
        try:
            self.start_job("gaia-map-codegen", {"project": pid}, again=True)
        except Exception as e:  # the change stands; "Generate and check" does the same by hand
            log.warning("couldn't start code generation for %s: %s", pid, e)

    def _regenerate(self, mapping: Row) -> None:
        """Once every mapping Gaia changed to fix a project's code is approved, write the code again (D-165)."""
        from gaia.services.mapping.codegen import is_code_fix

        pid = str(mapping["project_id"])
        if not is_code_fix(mapping) or not self.can_run_jobs():
            return
        rows = self.g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
        if any(is_code_fix(r) for r in rows):
            return
        try:
            self.start_job("gaia-map-codegen", {"project": pid}, again=True)
        except Exception as e:  # the approval stands; "Generate code" does the same by hand
            log.warning("couldn't start code generation for %s: %s", pid, e)

    def _unlocked(self, item_type: str, item_id: str, edits: Row | None) -> Row | None:
        """Refuse edits to fields the page showed masked or redacted: saving them would store the masks as
        the real values. An unchanged locked field is dropped from the edits."""
        if not edits or not set(edits) & {"params_json", "code"}:
            return edits
        d = self.item(item_type, item_id)
        out = dict(edits)
        for f in d.get("locked_fields", []):
            if f not in out:
                continue
            if str(out[f]) == str(d["row"].get(f)):
                out.pop(f)
                continue
            raise ValueError(
                f"{f} holds masked values here, so it can't be edited in the app. "
                + ("Change the rule with a rule file (dq-import)." if item_type == "dq_rule" else "")
            )
        return out

    def reject(self, item_type: str, item_id: str, reason: str) -> Row:
        if not reason.strip():
            raise ValueError("Enter a reason before you reject it.")
        row = self.review.reject(item_type, item_id, self.actor, reason=reason)
        self._redraft(item_type, row)
        if item_type == "table_key" and row.get("asset_id"):  # a meaning that rested on this link goes back
            from gaia.services.link_meanings import follow_links

            try:
                follow_links(self.g.store, [str(row["asset_id"])])
            except Exception as e:  # the rejection is saved; the next read of the tables does this too
                log.warning("meanings that rest on a rejected link weren't put back: %s", scrub_error(e))
        return row

    # -- after a decision (D-075) --------------------------------------------------------------------
    def change_item(self, item_type: str, item_id: str, edits: Row, note: str | None = None) -> Row:
        edits = self._unlocked(item_type, item_id, edits) or {}
        if item_type == "kpi":
            k = self.review.get("kpi", item_id)
            dims = edits.get("dimensions_json", k.get("dimensions_json"))
            return self.fix_kpi(
                item_id,
                str(edits.get("expression_sql", k["expression_sql"])),
                [d.get("expr", d) if isinstance(d, dict) else d for d in items.loads(dims, []) or []],
                str(edits.get("business_definition", k.get("business_definition") or "")),
                note or "",
                edits.get("unit"),
                edits.get("name"),
            )
        if item_type == "business_rule":
            edits = self._sql_for_the_words(item_id, edits)
        self._look_first([(item_type, item_id, edits)], changing=True)
        fix = self._fits_the_grouping(item_type, item_id, edits)
        before = self.review.get(item_type, item_id) if item_type == "mapping" else None
        row = self.review.change(item_type, item_id, self.actor, edits=edits, note=note)
        if fix is not None:
            regroup.save(
                self.g, self.review, self.actor, fix, f"Follows the change of {row['target_column']}"
            )
        if before is not None:
            self._key_moved(before, row)
        self._redraft(item_type, row)
        self.after_note = self._what_came_of_it(item_type, item_id, edits, row)
        return row

    def retire_item(self, item_type: str, item_id: str, reason: str) -> Row:
        row = self.review.retire(item_type, item_id, self.actor, reason=reason)
        if item_type == "pipeline_expectation":
            # Gaia itself retires a check that left the code. One a person takes out has to leave the code first,
            # so it counts as turned down, and the code is written again without it (D-222).
            self.review.reopen(item_type, item_id, self.actor, note=reason)
            return self.reject(item_type, item_id, reason)
        self._withdraw(item_type, row)
        return row

    def _withdraw(self, item_type: str, row: Row) -> None:
        """Take what an item had published off the platform: the publish job on Databricks, in place locally."""
        hook = self.review.on_approved
        if self.g.cfg.adapter == "databricks":
            if isinstance(hook, PublishTrigger):
                hook.withdraw(item_type, row)
            elif hook is not None:
                hook(item_type, row)  # starts the publish job, which withdraws it
        else:
            from gaia.services.publish import withdraw_retired

            withdraw_retired(self.g)

    def undo_decisions(self, decided: list[tuple[str, str, int]]) -> dict[str, Any]:
        """Undo this person's own decisions: (item type, id, the version they decided on). Each is checked on
        its own; the ones that changed since are left alone and said (D-177)."""
        undone, kept = 0, []
        yours: dict[
            tuple[str, str, int], Row
        ] = {}  # what they had written over the draft, by its new version
        last: tuple[str, Row] | None = None
        for item_type, item_id, version in decided:
            try:
                if item_type == "kpi_candidate" and self._candidate(item_id)["status"] == "approved":
                    self.choose_again(item_id)
                    undone += 1
                    continue
                was = self.review.get(item_type, item_id)
                if (
                    item_type == "map_branch"
                    and was["status"] in ("approved", "published")
                    and missing_part(was)
                ):
                    raise ValueError(
                        "The table's key was changed with this. To undo it, change the table's columns."
                    )
                row = self.review.undo(item_type, item_id, self.actor, version=version)
                if item_type == "mapping":
                    self._key_moved(was, row)
            except (ValueError, KeyError, access.PermissionDenied) as e:
                kept.append(str(e.args[0] if e.args else e))
                continue
            undone += 1
            fields = ITEM_TYPES[item_type].editable if item_type in ITEM_TYPES else ()
            if int(was["version"]) != version and (
                own := {
                    f: was.get(f)
                    for f in fields
                    if f not in ("pii", "semantic_type") and was.get(f) != row.get(f)
                }
            ):
                yours[item_type, item_id, int(row["version"])] = own
            if row.get("review_note") == items.UNDONE and item_type in (
                "column_meaning",
                "table_description",
                "dq_correction",
                "table_key",
            ):
                last = (item_type, row)
        if last is not None:
            self._withdraw(*last)
        return {"undone": undone, "kept": kept, **({"yours": yours} if yours else {})}

    def take_back(self, decided: list[tuple[str, str, int]]) -> list[Row]:
        """Retire what this person approved a moment ago and that can't wait again as a draft (D-265)."""
        rows = []
        for item_type, item_id, version in decided:
            row = self.review.get(item_type, item_id)
            if (
                int(row["version"]) not in (version, version + 1)
                or str(row.get("reviewer")) != self.actor.name
            ):
                raise ValueError("This has changed since, so it can't be undone here. Open it to change it.")
            rows.append(self.retire_item(item_type, item_id, "Taken back right after it was approved"))
        return rows

    def approved_by_gaia(self, days: int = 7) -> list[tuple[str, str, int]]:
        """Column meanings Gaia approved without a person in the last ``days`` that still stand, as
        (item type, id, version): what ``undo_decisions`` takes (D-187)."""
        from gaia.services.second_opinion import AUTO_REVIEWER, ITEM_TYPE, approved_by_gaia

        since = canonical_time(items.now() - timedelta(days=days)) or ""
        rows = self.g.store.select(
            "gaia_column_meanings",
            {"is_current": True, "reviewer": AUTO_REVIEWER, "status": ["approved", "published"]},
        )
        return [
            (ITEM_TYPE, str(r["meaning_id"]), int(r["version"]))
            for r in rows
            if approved_by_gaia(r) and (canonical_time(r.get("reviewed_at")) or "") >= since
        ]

    def genie_space(self) -> dict[str, Any] | None:
        """The Genie space Gaia keeps from approved work, and how Genie did on the certified KPIs (D-188).
        None when Gaia isn't keeping one. ``pending``: it is, and there is none yet because nothing it could
        be written from is approved."""
        from gaia.services import genie

        if not (self.g.cfg.genie.enabled and self.g.store.table_exists(genie.TABLE)):
            return None
        got = genie.summary(self.g)
        return {"pending": True} if got is None else {"pending": False, **got}

    def genie_again(self) -> bool:
        """Ask for the space again after it was deleted in Databricks or a write was refused. The next
        publish run writes it. Engineers and admins for every table."""
        from gaia.services import genie

        if not self.can_share_genie():
            raise self._deny(
                "genie_again",
                "engineer or admin for every table",
                "engineers and admins for every table can ask for the Genie space again",
                "genie_space",
                genie.KEY,
            )
        return genie.again(self.g, actor=self.actor.name)

    def genie_share(self, names: str) -> list[str]:
        """Ask for groups or people to be able to open the Genie spaces and ask (D-193): names or email
        addresses, separated by commas. Engineers and admins for every table. It gives no access to data. Returns who was
        asked for; the publish job adds them."""
        from gaia.services import genie

        if not self.can_share_genie():
            raise self._deny(
                "genie_share",
                "engineer or admin for every table",
                "engineers and admins for every table can share the Genie space",
                "genie_space",
                genie.KEY,
            )
        asked = [x for x in re.split(r"[,;\n]+", str(names or "")) if x.strip()]
        added = genie.share(self.g, asked, actor=self.actor.name)
        # The app has no rights on the space (D-046): the publish job does the share. Start it now so it
        # takes a minute, not fifteen; the local demo has no job, so it is done here.
        try:
            if self.g.cfg.adapter == "databricks":
                self.start_job(PUBLISH_JOB, again=True)
            else:
                genie.sync(self.g, actor=self.actor.name)
        except Exception as e:  # asked for either way; the next scheduled run does it
            log.warning("couldn't start publishing after a share: %s", scrub_error(e, 200))
        return added

    def reopen_item(self, item_type: str, item_id: str, note: str | None = None) -> Row:
        row = self.review.reopen(item_type, item_id, self.actor, note=note)
        self._redraft(item_type, row)
        return row

    def choose_again(self, candidate_id: str) -> Row:
        """Take back which version of a KPI is official: the KPIs made from it are retired and every version waits
        to be picked again (D-258)."""
        from gaia.services.semantics.decide import choose_again

        cand, gone = choose_again(self.g, self.review, candidate_id, self.actor)
        for row in gone:
            self._withdraw("kpi", row)
        return cand

    def reopen_kpi(self, item_type: str, item_id: str) -> Row:
        """Reopen from the KPI page. A retired KPI that was picked among versions goes back to the picking."""
        if item_type == "kpi":
            by = str((items.get_current(self.g.store, "kpi", item_id) or {}).get("proposed_by") or "")
            cand = items.get_current(self.g.store, "kpi_candidate", by.removeprefix("candidate:"))
            if by.startswith("candidate:") and cand and cand["status"] == "approved":
                return self.choose_again(str(cand["candidate_id"]))
        return self.reopen_item(item_type, item_id)

    def send_to_owner(self, item_type: str, item_id: str, owner: str, note: str | None = None) -> Row:
        return self.review.send_to_owner(item_type, item_id, self.actor, owner=owner, note=note)

    def ask(self, item_type: str, item_id: str, note: str) -> Row:
        return self.review.add_note(item_type, item_id, self.actor, note=note)

    # -- Asset -------------------------------------------------------------------------------------
    def assets(self) -> list[str]:
        return sorted(r["asset_id"] for r in self.g.store.select("gaia_assets", {"in_scope": True}))

    def asset(self, asset_id: str, *, lineage: bool = True) -> dict[str, Any]:
        s = self.g.store
        snapshot.together(s, first_reads.table(asset_id, self.installed()))
        info = s.select("gaia_assets", {"asset_id": asset_id})
        out: dict[str, Any] = {
            "asset": info[0] if info else {"asset_id": asset_id},
            "columns": sorted(
                s.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True}),
                key=lambda r: str(r["column_name"]).lower(),
            ),
        }
        if lineage:
            out["lineage"] = self.asset_lineage(asset_id)
        if "quality" in self.installed():
            out["rules"] = s.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True})
            out["scores"] = s.select(
                "gaia_dq_scores", {"asset_id": asset_id}, order_by="scored_at DESC", limit=30
            )
            out["incidents"] = s.select(
                "gaia_dq_incidents", {"asset_id": asset_id}, order_by="opened_at DESC"
            )
        return out

    def asset_lineage(self, asset_id: str) -> dict[str, Any]:
        """The tables one step before and after this one, as Databricks says it and as Gaia knows from the tables it
        wrote itself, and the official KPIs calculated from this one."""
        from gaia.services.made_tables import made_from

        out, aid = self._databricks_lineage(asset_id), asset_id.lower()
        edges = made_from(self.g)
        for key, more in (
            ("upstream", [s for s, t in edges if t.lower() == aid]),
            ("downstream", [t for s, t in edges if s.lower() == aid]),
        ):
            had = [x if isinstance(x, str) else str(x.get("asset_id") or x) for x in out.get(key) or []]
            known = {x.lower() for x in had}
            out[key] = had + sorted(x for x in more if x.lower() not in known)
        kpis = [*self._official_kpis(), *self._certified_under_a_change()]
        out["kpis"] = sorted({str(k["name"]) for k in kpis if str(k["source_asset"]).lower() == aid})
        return out

    def _databricks_lineage(self, asset_id: str) -> dict[str, Any]:
        """Databricks' lineage log is slow to read and changes when
        jobs run, so an answer is kept for ten minutes; one that couldn't be read isn't."""
        kept: Any = self.g.extras.setdefault("asset_lineage", {})
        at, was = kept.get(asset_id.lower(), (None, None))
        if at is not None and time.monotonic() - at < LINEAGE_SECONDS:
            return dict(was)
        ask = getattr(self.g.collector, "tables_beside", self.g.collector.lineage)
        try:
            lin = ask(AssetRef.parse(asset_id))
        except Exception as e:  # lineage is context, never a reason to fail the page
            return {"error": scrub_error(e)}
        out = {"upstream": lin.upstream_tables, "downstream": lin.downstream_tables, "unread": lin.unread}
        if not lin.unread:
            kept[asset_id.lower()] = (time.monotonic(), out)
        return dict(out)

    # -- Table descriptions (D-140) ---------------------------------------------------------------
    def can_describe(self, asset_id: str) -> bool:
        return bool(self.roles(asset_id) & {Role.ADMIN, Role.ENGINEER, Role.OWNER})

    def _own_key(self, asset_id: str, statuses: Iterable[str] = ("approved", "published")) -> str | None:
        """The approved key of a table, or the one that waits, to open it from the table's own page."""
        if not self.g.store.table_exists("gaia_table_keys"):
            return None
        rows = self.g.store.select("gaia_table_keys", {"asset_id": asset_id, "is_current": True})
        return next(
            (str(k["key_id"]) for k in rows if k.get("kind") != "foreign" and k["status"] in statuses),
            None,
        )

    def _table_keys(self, asset_id: str, row: Row | None) -> tuple[str, list[str]]:
        """("Key", its columns) once one is approved; ("Suggested key", ...) while Gaia's guess is open; nothing after
        it was turned down (D-262). The guess is part of the description, so approving that settles it, unless the key
        itself still waits."""
        guess = [str(c) for c in _loads((row or {}).get("key_columns_json"), []) or []]
        if guess:  # a text drafted before may name a column that the counts say can't be it
            prof = self.g.store.select("gaia_profiles", {"asset_id": asset_id})
            guess = [] if broken_key(guess, profile_from_rows(AssetRef.parse(asset_id), prof)) else guess
        agreed = (row or {}).get("status") in ("approved", "published")
        if self.g.store.table_exists("gaia_table_keys"):
            found = self.g.store.select("gaia_table_keys", {"asset_id": asset_id, "is_current": True})
            mine = [k for k in found if k.get("kind") != "foreign"]
            for k in mine:
                if k["status"] in ("approved", "published"):
                    return "Key", [str(c) for c in _loads(k.get("columns_json"), []) or []]
            if any(k["status"] in ("rejected", "retired") for k in mine):
                return "", []
            agreed = agreed and not mine
        return ("Key" if agreed else "Suggested key", guess) if guess else ("", [])

    def name_draft(self, asset_id: str) -> Row | None:
        """The name Gaia suggests for a table while it waits for a person."""
        row = items.get_current(self.g.store, "table_meaning", asset_id)
        return row if row and row["status"] in WAITING and row.get("business_name") else None

    def table_description(self, asset_id: str) -> dict[str, Any]:
        """The table's current description, and what approving or publishing it does to the table comment."""
        from gaia.services import table_descriptions as td
        from gaia.services.publish import table_comment_plan

        cfg = self.g.cfg.descriptions
        row = td.current(self.g, asset_id)
        out: dict[str, Any] = {
            "installed": td.installed(self.g),
            "row": row,
            "plan": None,
            "drafting": cfg.draft,
            "write_back": cfg.write_to_catalog,
            "overwrite": cfg.overwrite_existing,
            "can_edit": self.can_describe(asset_id),
            "keys": self._table_keys(asset_id, row),
            "key_id": self._own_key(asset_id),
            "key_waits": self._own_key(asset_id, WAITING),
        }
        live = row is not None and row.get("description") and row["status"] not in ("rejected", "retired")
        if live and row is not None:
            out["plan"] = table_comment_plan(self.g, row)
        else:
            try:  # a comment accepted in Catalog Explorer is shown, never silently replaced
                out["current_comment"] = self.g.publisher.get_table_comment(AssetRef.parse(asset_id))
            except Exception:
                out["current_comment"] = None
        return out

    def regenerate_description(self, asset_id: str) -> Row:
        """A new AI draft for one table, to review like any other (a person asked for it)."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services import table_descriptions as td

        if asset_id not in self.assets():
            raise ValueError(f"{asset_id} isn't a table Gaia has found.")
        if not self.can_describe(asset_id):
            raise PermissionError("Engineers, admins and the table's owners describe tables.")
        if not self.g.cfg.descriptions.draft:
            raise ValueError(
                "AI drafting of table descriptions is turned off in Settings. Write one instead."
            )
        try:
            row = td.draft_description(
                self.g,
                self.g.gateway(run_id=None, module="core"),
                asset_id,
                regenerate=True,
                actor=self.actor.name,
            )
        except BudgetExceeded as e:
            raise ValueError("The AI budget is used up. Write the description by hand.") from e
        except AIFailed as e:
            raise ValueError(
                "The AI model didn't answer. Try again, or write the description by hand."
            ) from e
        if row is None:
            raise ValueError("Table descriptions aren't set up yet. An admin runs Core setup.")
        return row

    def write_description(self, asset_id: str, text: str, note: str | None = None) -> Row:
        """A description in a person's words: approves a waiting draft with it, changes an approved one,
        or adds one where there is none (D-140)."""
        from gaia.services import table_descriptions as td

        if asset_id not in self.assets():
            raise ValueError(f"{asset_id} isn't a table Gaia has found.")
        text = " ".join(str(text or "").split())
        if not text:
            raise ValueError("Enter the description first.")
        if len(text) > 1000:
            raise ValueError("Keep the description under 1,000 characters.")
        cur = td.current(self.g, asset_id)
        status = str(cur["status"]) if cur else ""
        if cur is not None and status in WAITING:
            return self.approve("table_description", asset_id, note=note, edits={"description": text})
        if cur is not None and status in DONE:
            return self.change_item("table_description", asset_id, {"description": text}, note)
        row = td.write_by_hand(self.g, self.roles(asset_id), self.actor, asset_id, text)
        if self.review.on_approved:
            self.review.on_approved("table_description", row)
        return items.get_current(self.g.store, "table_description", asset_id) or row

    def rerun_inference(self) -> str | None:
        return self.start_job("gaia-core-infer-meanings")

    # -- Run ---------------------------------------------------------------------------------------
    def can_run_jobs(self) -> bool:
        return bool(self.roles() & {Role.ADMIN, Role.ENGINEER})

    def role_tables(self) -> list[str]:
        """For an engineer or admin of some tables only: the patterns their role is for. Empty for everyone else."""
        want = {Role.ADMIN, Role.ENGINEER}
        if not self.roles() & want or self.review.global_roles(self.actor) & want:
            return []
        me = {p.lower() for p in self.actor.principals}
        return sorted(
            {
                str(r["scope_pattern"])
                for r in self.g.store.select("gaia_roles")
                if str(r["principal"]).lower() in me and Role(r["role"]) in want
            }
        )

    def _covers(self, asset: str) -> bool:
        return bool(self.roles(asset) & {Role.ADMIN, Role.ENGINEER})

    def _area_guard(self, action: str, kind: str, what: Any) -> None:
        """Refuse work on a mapping, pipeline, system or list of tables that a role for some tables only doesn't
        cover. Whoever has no such role at all is refused by the action itself, in its own words."""
        if not (mine := self.role_tables()):
            return
        from gaia.services import area

        g, noun = self.g, {"pipeline": "pipeline", "system": "system", "tables": "work"}.get(kind, "mapping")
        if kind in ("join", "filter"):
            what = (items.get_current(g.store, f"map_{kind}", str(what)) or {}).get("project_id") or ""
        parts = (
            area.of_pipeline(g, str(what))
            if kind == "pipeline"
            else [(area.lands_in(str((what or {}).get("lands_in") or "")), [])]
            if kind == "system"
            else [([str(x) for x in what or []], [])]
            if kind == "tables"
            else [(area.of_matching(g, str(what)), [])]
            if kind == "matching"
            else [area.of_project(g, str(what))]
        )
        out = area.missing(self._covers, parts)
        if out == []:
            return
        if kind == "system" and out is None:  # its own form says that the schema is missing
            return
        uses = f"This {noun} also uses {out[0]}" if out else f"The tables this {noun} uses are unknown"
        if out and len(out) > 1:
            uses += f" and {len(out) - 1} more"
        if kind == "system" and out:
            uses = f"This system lands in {out[0].rpartition('.')[0]}"
        raise self._deny(
            action,
            "engineer or admin for these tables",
            f"Your role is for {' and '.join(mine)} only. {uses}. Ask an engineer or admin of every table.",
            kind,
            str(what) if isinstance(what, str) else "",
        )

    def _job_for_me(self, job: str, params: dict[str, str] | None, again: bool) -> dict[str, str] | None:
        """The parameters of a job for whoever has the role on some tables only: a job that can work on some tables
        gets theirs, and one that looks at every table is refused. What only carries out decisions people made
        (publishing, applying, writing code again after an approval) goes on as it is."""
        if (
            not (mine := self.role_tables())
            or job in (PUBLISH_JOB, CORRECT_JOB, GOV_APPLY_JOB)
            or self._secures_all(job)
        ):
            return params
        from gaia.services import area

        p = params or {}
        if named := [x.strip() for x in str(p.get("asset") or "").split(",") if x.strip()]:
            self._area_guard("start_job", "tables", named)
        elif p.get("pipeline"):
            self._area_guard("start_job", "pipeline", p["pipeline"])
        elif p.get("project"):
            self._area_guard("start_job", "matching" if job == MATCH_JOB else "project", p["project"])
        elif job in area.PER_TABLE and (ours := [a for a in self.assets() if self._covers(a)]):
            return {**p, "asset": ",".join(ours)}
        elif not (again and job == "gaia-pipe-draft"):
            raise self._deny(
                "start_job",
                "engineer or admin for every table",
                f"This job looks at every table, and your role is for {' and '.join(mine)} only. Ask an engineer or "
                "admin of every table to start it.",
                "job",
                job,
            )
        return params

    def publish_wait(self) -> str:
        """How soon the publish job next runs unasked, in words: "within 15 minutes". The Core bundle's
        ``sweep_minutes`` sets the job's trigger and tells the app the same number (D-197)."""
        saved = self.g.cfg.schedules.get(PUBLISH_JOB)  # an admin's own choice in Settings comes first
        try:
            n = int((saved and saved.every_minutes) or os.environ.get("GAIA_SWEEP_MINUTES") or 15)
        except ValueError:
            n = 15
        if n < 60:
            return f"within {max(n, 1)} minutes"
        hours = -(-n // 60)
        return "within an hour" if hours == 1 else f"within {hours} hours"

    def can_share_genie(self) -> bool:
        """The main space describes every schema, so sharing it takes an engineer or admin role on every
        table: a role given for some tables only doesn't count (D-193)."""
        return bool(self.review.global_roles(self.actor) & {Role.ADMIN, Role.ENGINEER})

    def runnable_jobs(self) -> list[RunnableJob]:
        mods = {"core", *self.installed()}
        try:
            admin = self.is_admin()
        except Exception:
            admin = False
        return [j for j in RUNNABLE_JOBS if j.module in mods and (admin or not j.admin_only)]

    def may_start(self, job: str) -> bool:
        """Whether this person may start the job as it is: engineers and admins, and the security role for
        Governance."""
        from gaia.services import area

        whole = job in (*area.PER_TABLE, PUBLISH_JOB, CORRECT_JOB, GOV_APPLY_JOB) or self._secures_all(job)
        if self.role_tables() and not whole:
            return False  # it looks at every table, and their role is for some
        return self._may_run(job)

    def _secures_all(self, job: str) -> bool:
        """A Governance job and the security role on every table: another role on some tables doesn't limit it."""
        return self._is_governance_job(job) and Role.SECURITY in self.review.global_roles(self.actor)

    def _may_run(self, job: str) -> bool:
        return self.can_run_jobs() or (self._is_governance_job(job) and self.can_approve_access())

    def job_state(self, job: str, params: dict[str, str] | None = None) -> JobState:
        """Where the job stands now: queued, running, finished, failed or not run yet (D-202)."""
        return job_state.state(self.g, job, params)

    def job_states(self, jobs: list[str]) -> dict[str, JobState]:
        """``job_state`` of many jobs, read together."""
        return job_state.states(self.g, jobs)

    def usual_run(self, job: str, params: dict[str, str] | None = None) -> float | None:
        """Seconds the job usually takes, from its last runs that worked. None when none has."""
        return job_state.usual(self.g, job, [j.job for j in RUNNABLE_JOBS], params)

    def job_signature(self, jobs: dict[str, dict[str, str] | None]) -> Any:
        """What changes when one of these jobs starts or ends; cheap enough to ask every few seconds."""
        return job_state.signature(self.g, jobs)

    def active_jobs(self) -> list[Row] | None:
        """Every queued or running Gaia run on the platform; None when it can't say."""
        return job_state.active(self.g)

    def start_job(self, job: str, params: dict[str, str] | None = None, *, again: bool = False) -> str | None:
        """Start a Gaia job now. Engineers and admins only; recorded in the audit log.

        Refused while the job is queued or running (D-202). ``again`` is for work that was decided a moment ago
        and that a run already going may have missed: a waiting run that covers it is used, else one more waits
        its turn.

        Returns the platform's run id, or None when the job isn't deployed or the app may not run it."""
        if not self._may_run(job):
            raise self._deny(
                "start_job", "engineer or admin", "engineers and admins can start Gaia jobs", "job", job
            )
        if any(j.job == job and j.admin_only for j in RUNNABLE_JOBS) and not self.is_admin():
            raise self._deny("start_job", "admin", "only admins can start this job", "job", job)
        if job not in {j.job for j in self.runnable_jobs()}:
            raise ValueError(f"{job} isn't a Gaia job for an installed module")
        params = self._job_for_me(job, params, again)
        with job_state.board(self.g).starting:
            if again:
                for r in job_state.active(self.g, fresh=True) or []:
                    if (r["job"], r["state"]) == (job, "queued") and job_state.covers(r["params"], params):
                        return str(r["run_id"])
            elif (now := job_state.state(self.g, job, params, fresh=True)).busy:
                raise job_state.AlreadyGoing(
                    "Already queued, so it wasn't started again."
                    if now.state == job_state.QUEUED
                    else "Already running, so it wasn't started again."
                )
            run_id = self.g.runtime.trigger_job(job, params) if params else self.g.runtime.trigger_job(job)
            if run_id:
                job_state.note_start(self.g, job, run_id, params, self.actor.name)
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="job",
            entity_id=job,
            action="start",
            after={"run_id": run_id, **({"params": params} if params else {})},
        )
        return run_id

    @staticmethod
    def _is_governance_job(job: str) -> bool:
        return any(j.job == job and j.module == "governance" for j in RUNNABLE_JOBS)

    def running_runs(self) -> list[Row]:
        """Every run Gaia has recorded as running, newest first."""
        return self.g.store.select("gaia_runs", {"status": "running"}, order_by="started_at DESC")

    def run_timeout(self) -> timedelta:
        return timedelta(hours=self.g.cfg.audit.run_timeout_hours)

    def running_jobs(self) -> list[Row]:
        """Jobs Gaia has recorded as running, newest first, one row per job."""
        rows = self.g.store.select("gaia_runs", {"status": "running"}, order_by="started_at DESC")
        seen: dict[str, Row] = {}
        for r in rows:
            seen.setdefault(str(r["job"]), r)
        return list(seen.values())

    def cancel_job(self, job: str, run_id: str | None = None) -> int:
        """Stop one run of a job (``run_id``; default its newest running run) and mark its record. Returns
        platform runs cancelled. Only a record with a Databricks run id cancels anything on the platform, and
        only that run (D-112). A record without one (CLI runs, records from before lineage) is only marked;
        a ``run_id`` that is no longer running changes nothing.

        Only a call without ``run_id`` for a job with no platform run id falls back to the job's active runs
        (older callers); never for a CLI-started record. A run whose process died shows as running forever;
        cancelling clears that too."""
        if not self.can_run_jobs():
            raise self._deny(
                "cancel_job", "engineer or admin", "engineers and admins can cancel Gaia jobs", "job", job
            )
        if run_id is not None:
            running = [r for r in self.running_runs() if str(r["run_id"]) == str(run_id)]
        else:
            running = [r for r in self.running_runs() if str(r["job"]) == job]
        chosen = running[0] if running else None
        self._own_run("cancel_job", job, str((chosen or {}).get("requested_by") or ""))
        platform_id = str(chosen.get("platform_run_id") or "") if chosen else ""
        n, stopped = 0, None
        marks: list[Row] = []
        if chosen is None:
            pass  # nothing running (it finished since the page was drawn): nothing to stop or mark
        elif platform_id:
            cancel_run = getattr(self.g.runtime, "cancel_run", None)
            got = cancel_run(platform_id) if callable(cancel_run) else None
            n = 1 if got else 0
            marks = [r for r in self.running_runs() if str(r.get("platform_run_id") or "") == platform_id]
        elif run_id is not None or str(chosen.get("channel") or "") == "cli":
            marks = [chosen]  # no platform run to single out: mark only (D-112)
        else:  # older callers without a run id, on a record from before lineage
            cancel = getattr(self.g.runtime, "cancel_job", None)
            for pj in PLATFORM_JOBS.get(job, [job]):
                got = cancel(pj) if callable(cancel) else 0
                if got:
                    n, stopped = int(got), pj
                    break
            marks = [chosen]
        now = items.now()
        why = (
            f"Cancelled by {self.actor.name}" if n else f"Not running any more; cleared by {self.actor.name}"
        )
        for r in marks:
            self.g.store.update(
                "gaia_runs",
                {"status": "cancelled", "ended_at": now, "error": why},
                {"run_id": r["run_id"], "status": "running"},
            )
            items.run_event(  # the append-only record of each status change (D-102)
                self.g.store,
                str(r["run_id"]),
                str(r["module"]),
                str(r["job"]),
                "cancelled",
                actor=self.actor.name,
                detail={"reason": why},
            )
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="job",
            entity_id=job,
            action="cancel" if chosen is not None else "cancel_noop",
            after={
                "run_id": chosen["run_id"] if chosen else run_id,
                "platform_run_id": platform_id or None,
                "platform_job": stopped,
                "platform_runs": n,
                "marked": [str(r["run_id"]) for r in marks],
            },
        )
        return n

    def _own_run(self, action: str, job: str, by: str) -> None:
        if (mine := self.role_tables()) and not (by and self.is_me(by)):
            raise self._deny(
                action,
                "engineer or admin for every table",
                f"Your role is for {' and '.join(mine)} only, so you can stop the runs you started yourself.",
                "job",
                job,
            )

    def cancel_queued(self, job: str, platform_run_id: str) -> bool:
        """Take a run that hasn't started out of the queue. False when it has started or is gone by now."""
        if not self.can_run_jobs():
            raise self._deny(
                "cancel_queued", "engineer or admin", "engineers and admins can cancel Gaia jobs", "job", job
            )
        runs = job_state.active(self.g, fresh=True) or []
        run = next((r for r in runs if (r["job"], r["run_id"]) == (job, str(platform_run_id))), {})
        self._own_run("cancel_queued", job, str((run.get("params") or {}).get("requested_by") or ""))
        waits = run.get("state") == "queued"
        done = bool(waits and self.g.runtime.cancel_run(str(platform_run_id)))  # type: ignore[attr-defined]
        job_state.forget(self.g)
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="job",
            entity_id=job,
            action="cancel" if done else "cancel_noop",
            after={"platform_run_id": str(platform_run_id), "queued": True, "platform_runs": int(done)},
        )
        return done

    def recent_runs(self, limit: int = 25) -> list[Row]:
        return self.g.store.select("gaia_runs", order_by="started_at DESC", limit=limit)

    # -- Pipelines (spec 12) -----------------------------------------------------------------------
    def pipelines(self) -> list[Row]:
        s = self.g.store
        if not s.table_exists("gaia_pipelines"):
            return []
        return s.select("gaia_pipelines", {"is_current": True}, order_by="subject_area")

    def pipelines_ahead(self, pls: list[Row]) -> None:
        """Fetch together what ``pipeline`` reads for each of these: it used to ask sixteen things one by one, for
        one pipeline after another (D-204)."""
        now = {"is_current": True}
        rows = [snapshot.read(f"gaia_pipeline_{t}", now) for t in ("artifacts", "expectations", "sources")]
        rows += [snapshot.read("gaia_map_artifacts", now), snapshot.read("gaia_gov_controls", now)]
        snapshot.together(self.g.store, rows)
        code = {str(a["pipeline_id"]): a for a in self.g.store.select("gaia_pipeline_artifacts", now) if a}
        reads = [
            snapshot.read("gaia_dq_incidents", order_by="opened_at DESC"),
            snapshot.read("gaia_drift_events", {"entity_type": "pipeline_code", "status": "open"}),
            snapshot.read("gaia_map_projects"),
            *self._pipeline_histories(pls),
            *(
                snapshot.read(t, now)
                for t in (
                    "gaia_mappings",
                    "gaia_map_joins",
                    "gaia_map_branches",
                    "gaia_map_filters",
                    "gaia_map_aggregations",
                    "gaia_map_precedence",
                )
            ),
        ]
        for p in pls:
            of = {"pipeline_id": str(p["pipeline_id"])}
            version = (code.get(of["pipeline_id"]) or {}).get("pipeline_version") or p.get("version") or 0
            reads += [
                snapshot.read(
                    "gaia_pipeline_datasets", {**of, "pipeline_version": int(version)}, order_by="dataset"
                ),
                snapshot.read("gaia_pipeline_deployments", of, order_by="deployed_at DESC"),
                snapshot.read("gaia_pipeline_runs", of, order_by="started_at DESC", limit=30),
                snapshot.read("gaia_pipeline_requests", of, order_by="requested_at DESC", limit=20),
            ]
        snapshot.together(self.g.store, reads)

    def _pipeline_histories(self, pls: list[Row]) -> list[snapshot.Read]:
        """Every version of the code and of the masks these pipelines carry, which say whether they are out of step."""
        now = {"is_current": True}
        projects = {str(x) for p in pls for x in items.loads(p.get("project_ids_json"), []) or []}
        ids = [
            ("map_artifact", str(a["artifact_id"]))
            for a in self.g.store.select("gaia_map_artifacts", now)
            if str(a["project_id"]) in projects
        ]
        if "governance" in self.installed():
            ids += [
                ("gov_control", str(c["control_id"]))
                for c in self.g.store.select("gaia_gov_controls", now)
                if c["kind"] == "mask" and (items.loads(c.get("params_json"), {}) or {}).get("pipeline")
            ]
        types = items.ITEM_TYPES
        return [snapshot.read(types[t].table, {types[t].id_col: i}, order_by="version") for t, i in ids]

    def pipeline_of(self, project_id: str) -> Row | None:
        """The pipeline that loads this mapping's table, also one that was retired. None when there is none."""
        return next(
            (p for p in self.pipelines() if project_id in (items.loads(p.get("project_ids_json"), []) or [])),
            None,
        )

    def runs_in_production(self, pipeline_id: str, project_id: str) -> bool:
        """Whether the version that runs in production loads this project's table. A newer version that waits can have
        added it, and code Gaia has no record of says nothing about it."""
        from gaia.services.pipelines.draft import running_art, spec_of

        art = running_art(self.g, pipeline_id, "prod")
        spec = spec_of(self.g, pipeline_id, art) if art else None
        return spec is not None and project_id in spec.project_ids

    def leaves_production(self) -> dict[str, list[tuple[str, str, str]]]:
        """Pipeline id -> the tables that run in production and that its newest version, not released yet, doesn't
        have: (table, mapping project's id, its name)."""
        from gaia.services.pipelines.draft import running_spec

        names: dict[str, str] = {}
        out: dict[str, list[tuple[str, str, str]]] = {}
        for p in self.pipelines():
            ref = (items.loads(p.get("deployed_json"), {}) or {}).get("prod") or {}
            if p["status"] == "retired" or not ref.get("code_hash") or ref["code_hash"] == p["code_hash"]:
                continue
            pid = str(p["pipeline_id"])
            spec, now = running_spec(self.g, pid, "prod"), items.loads(p.get("project_ids_json"), []) or []
            for d in spec.published():
                project = str(d.properties.get("gaia.mapping_project") or "")
                if project and project not in now:
                    names = names or {str(x["project_id"]): str(x["name"]) for x in self.mapping_projects()}
                    out.setdefault(pid, []).append((d.name, project, names.get(project, d.name)))
        return out

    def not_ready(self, waiting: dict[str, list[str]]) -> dict[str, list[str]]:
        """What the last draft left out, without what was settled since: a project that is archived, that a pipeline
        loads now, or whose code was approved after all."""
        arts = {
            str(a["project_id"]): str(a["status"])
            for a in self.g.store.select("gaia_map_artifacts", {"is_current": True})
        }
        ids = {str(p["name"]): p for p in self.mapping_projects()}
        out = {}
        for name, why in waiting.items():
            if (p := ids.get(name)) is not None:
                pid = str(p["project_id"])
                if (p.get("status") or "active") != "active" or self.pipeline_of(pid) is not None:
                    continue
                if arts.get(pid) in DONE:
                    why = [x for x in why if "approved yet" not in str(x) and "after its code" not in str(x)]
                if not why:
                    continue
            out[name] = why
        return out

    def loads_until_released(self, project_id: str) -> Row | None:
        """The pipeline that loads this project's table: the newest version of it, or the one in production."""
        if (p := self.pipeline_of(project_id)) is not None:
            return p if p["status"] != "retired" else None
        if "pipelines" not in self.installed():
            return None
        pid = next((k for k, v in self.leaves_production().items() if project_id in {x[1] for x in v}), None)
        return next((p for p in self.pipelines() if str(p["pipeline_id"]) == pid), None)

    def outside_pipelines(self) -> dict[str, list[str]]:
        """Mapping projects with code whose newest approved version no pipeline loads: ``new`` ones are in no
        pipeline yet and can go in, ``newer`` ones keep their approved code while newer code waits, and the pipeline
        of ``retired`` ones was retired."""
        out: dict[str, list[str]] = {"new": [], "newer": [], "retired": []}
        if not self.g.store.table_exists("gaia_map_artifacts"):
            return out
        arts = {
            str(a["project_id"]): a for a in self.g.store.select("gaia_map_artifacts", {"is_current": True})
        }
        for p in self.mapping_projects():
            art = arts.get(str(p["project_id"]))
            if art is None or (p.get("status") or "active") != "active":
                continue
            pipe = self.pipeline_of(str(p["project_id"]))
            loaded = pipe is not None
            if pipe is not None and pipe["status"] == "retired":
                out["retired"].append(str(p["name"]))
            elif loaded and art["status"] in items.WAITING:
                out["newer"].append(str(p["name"]))
            elif not loaded and art["status"] in DONE:
                out["new"].append(str(p["name"]))
        return out

    def next_pipeline(self, pid: str) -> Row | None:
        """Another pipeline whose code waits for a decision, to move on to after this one."""
        waits = {
            str(a["pipeline_id"])
            for a in self.g.store.select("gaia_pipeline_artifacts", {"is_current": True})
            if a["status"] in items.WAITING
        }
        return next((p for p in self.pipelines() if str(p["pipeline_id"]) in waits - {pid}), None)

    def pipeline(self, pid: str) -> dict[str, Any]:
        """Everything the Pipelines screen shows for one pipeline."""
        from gaia.services.pipelines import drift, release, requests
        from gaia.services.pipelines.draft import NOT_READ, mapping_moved, out_of_step

        s = self.g.store
        row = items.get_current(s, "pipeline", pid) or {}
        art = items.get_current(s, "pipeline_artifact", f"{pid}:code")
        cur = {"pipeline_id": pid, "is_current": True}
        incidents = [
            i
            for i in (
                s.select("gaia_dq_incidents", order_by="opened_at DESC")
                if s.table_exists("gaia_dq_incidents")
                else []
            )
            if i.get("kind") in PIPELINE_INCIDENTS
            and (
                pid in {str(i.get("rule_id")), str(i.get("asset_id"))}
                or pid in str(i.get("run_id") or "")
                or str(i.get("summary") or "").startswith(str(row.get("name") or "\0"))
            )
        ]
        return {
            "row": row,
            # code and diff come through pipeline_code (gated and logged)
            "artifact": {k: v for k, v in art.items() if k not in ("files_json", "diff_text")}
            if art
            else art,
            "expectations": s.select("gaia_pipeline_expectations", cur, order_by="dataset"),
            "sources": [
                r
                for r in s.select("gaia_pipeline_sources", cur, order_by="asset_id")
                if not (r["status"] == "retired" and r.get("review_note") == NOT_READ)
            ],
            "datasets": s.select(
                "gaia_pipeline_datasets",
                # the code's version: saving a schedule gives the pipeline a newer one, with the same tables
                {
                    "pipeline_id": pid,
                    "pipeline_version": int((art or {}).get("pipeline_version") or row.get("version") or 0),
                },
                order_by="dataset",
            ),
            "deployed": release.deployed(self.g, pid) if row else {},
            "schedule_waits": bool(row) and release.schedule_waits(self.g, pid),
            "out_of_step": bool(row) and out_of_step(self.g, pid),
            "mapping_moved": bool(row) and mapping_moved(self.g, pid),
            "deployments": self._deployments(pid),
            "runs": s.select(
                "gaia_pipeline_runs", {"pipeline_id": pid}, order_by="started_at DESC", limit=30
            ),
            "incidents": incidents,
            "paused": any(
                i["kind"] == "schema_change_blocked" and i["status"] != "resolved" for i in incidents
            ),
            "drift": drift.open_events(self.g, pid) if s.table_exists("gaia_drift_events") else [],
            "requests": requests.recent(self.g, pid) if s.table_exists(requests.TABLE) else [],
            "mode": self.g.cfg.pipelines.deploy_mode(),
        }

    def _deployments(self, pid: str) -> list[Row]:
        """Newest first, each with ``code_version``: the version of the code people see on the page."""
        s = self.g.store
        rows = s.select("gaia_pipeline_deployments", {"pipeline_id": pid}, order_by="deployed_at DESC")
        arts = items.history(s, "pipeline_artifact", f"{pid}:code") if rows else []
        code = {int(a["version"]): a.get("pipeline_version") for a in arts}
        return [{**r, "code_version": code.get(int(r.get("artifact_version") or 0))} for r in rows]

    # -- systems to connect (D-208) ----------------------------------------------------------------
    def can_connect(self) -> bool:
        return bool(self.roles() & {Role.ENGINEER, Role.ADMIN})

    def connectors(self) -> dict[str, Any]:
        from gaia.services.pipelines.connect import connectors

        return connectors()

    def connector_name(self, cid: str) -> str:
        c = self.connectors().get(cid)
        return str(c.name) if c else cid

    def match_system(self, text: str) -> Any:
        from gaia.services.pipelines.connect import match

        return match(text)

    def draft_system(self, raw: dict[str, Any]) -> Row:
        from gaia.services.pipelines import connect

        return connect.draft(self.g, connect.parse(raw), self.actor)

    def suggest_landing(self, name: str) -> dict[str, str]:
        """Where a new system's tables could land and what its connection could be called, from the name someone
        gave it. Both only fill in the form."""
        from gaia.services.pipelines.connect import slug

        short, cfg = slug(name), self.g.cfg
        cat = cfg.mapping.target_schema.split(".")[0] or next(iter(cfg.catalogs_read()), "")
        return {
            "lands_in": f"{cat}.{short}_raw" if short and cat else "",
            "connection": short,
        }

    def connection_seen(self, name: str) -> bool | None:
        """Whether the app finds this connection in Databricks. None: it needs none, or can't be asked."""
        ops: Any = getattr(self.g, "pipeline_ops", None)
        if not name or ops is None:
            return None
        try:
            return ops.connection_type(name) is not None
        except Exception as e:
            log.info("couldn't look up a connection: %s", scrub_error(e, 200))
            return None

    def after_system(self, row: Row) -> str:
        """What happens once this person approves a system's setup."""
        from gaia.services.pipelines import connect

        if row.get("connector") == connect.TEAM:
            return "Your data team loads the tables, using the files on this page."
        if self.two_to_release():
            return (
                "A second engineer then creates the load under Pipelines, once the steps on this page "
                "are done."
            )
        make = (
            "have Gaia create the load"
            if self.g.cfg.pipelines.deploy_mode() == "gaia"
            else "have Gaia open the pull request"
        )
        return f"Once the steps on this page are done, you {make} yourself, under Pipelines."

    def systems(self) -> list[Row]:
        """The systems people are connecting, each with where it stands: (words, chip color)."""
        from gaia.services.pipelines import connect, requests

        out = []
        for r in connect.systems(self.g):
            made = _loads(r.get("created_json"), {}) or {}
            if r["status"] in ("rejected", "retired") and not made:
                continue
            asked = [x for x in requests.recent(self.g, str(r["system_id"])) if x["kind"] == "connect"]
            last = asked[0] if asked else {}
            r["pr_url"] = made.get("pr_url")
            same = made.get("code_hash") == r["code_hash"]
            if r["status"] in ("proposed", "needs_owner"):
                r["state"] = ("Waiting", "mid")
            elif r["status"] in ("rejected", "retired"):
                r["state"] = (str(r["status"]).capitalize(), "lo")
            elif r["connector"] == connect.TEAM:
                r["state"] = ("With the team", "mid")
            elif last.get("status") == "pending":
                r["state"] = ("Being created", "mid")
            elif same:
                r["state"] = ("Sent to Git", "mid") if r["pr_url"] else ("Set up", "hi")
            else:
                r["state"], r["can_create"] = ("Ready to create", "mid"), True
                if (
                    last.get("status") == "failed"
                ):  # what stopped it comes first: it isn't ready until that is done
                    r["state"], r["problem"] = ("Couldn't be created", "lo"), last.get("result")
            if r["state"][0] in ("Set up", "Sent to Git", "With the team"):
                got = connect.arrived(self.g, r)
                r["arrived"] = got if got[1] else None
            out.append(r)
        return out

    def _system_detail(self, row: Row) -> dict[str, Any]:
        from gaia.domain.connect import SystemRequest
        from gaia.services.pipelines import connect

        req = SystemRequest.model_validate_json(str(row["request_json"]))
        c = connect.connectors().get(str(row["connector"]))
        keep = {"latest": "Latest rows", "history": "Every version", "add": "Only new rows"}
        return {
            "files": dict(_loads(row.get("files_json"), {}) or {}),
            "steps": _loads(row.get("steps_json"), []) or [],
            "warnings": _loads(row.get("warnings_json"), []) or [],
            "tables": [
                {
                    "In the source": connect._first(connect._label(t)),
                    "In Databricks": connect.landing_name(t, c.kind if c else "database") or "Same names",
                    "Key columns": ", ".join(t.keys),
                    "Changed-at column": t.changed_by,
                    "Keep": keep[t.keep],
                }
                for t in req.tables
            ],
        }

    def download_system(self, sid: str) -> bytes:
        """The drafted files. They hold names a person typed, no data and no login."""
        import io
        import zipfile

        row = self.item("source_system", sid)["row"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, body in (_loads(row.get("files_json"), {}) or {}).items():
                z.writestr(name, body)
        return self._export(
            what="source_system",
            fmt="zip",
            file_name=f"{sid.split(':')[-1]}.zip",
            content=buf.getvalue(),
            items_=[
                {
                    "type": "source_system",
                    "id": sid,
                    "version": row["version"],
                    "code_hash": row["code_hash"],
                }
            ],
            includes_values=False,
        )

    def pipeline_code(self, pid: str) -> dict[str, Any]:
        """The pipeline's files and diff through the same gate and access log as the review item (D-125):
        quoted values are redacted for people without the data-viewer capability."""
        art = items.get_current(self.g.store, "pipeline_artifact", f"{pid}:code")
        if not art:
            return {"files": {}, "diff": "", "withheld": None}
        d = self.item("pipeline_artifact", str(art["artifact_id"]))
        c = d.get("code") or {}
        return {
            "files": dict(c.get("files") or {}),
            "diff": str(c.get("diff") or ""),
            "withheld": d.get("code_withheld"),
        }

    def pipeline_files(self, pid: str) -> dict[str, str]:
        return dict(self.pipeline_code(pid)["files"])

    def _pipeline_export(self, pid: str, env: str = "dev") -> bytes:
        """The bundle as a zip; reading code deploys nothing."""
        from gaia.services.pipelines.release import export

        return export(self.g, pid, env=env)

    def start_pipeline_job(self, job: str, pid: str) -> str | None:
        return self.start_job(job, {"pipeline": pid})

    def request_pipeline_action(
        self, pid: str, kind: str, params: dict[str, Any] | None = None
    ) -> str | None:
        """Record the approval, then start gaia-pipe-act to carry it out (D-093). Returns the run id."""
        from gaia.services.pipelines.requests import request

        request(self.g, pid, kind, self.actor, params)
        return self.start_job("gaia-pipe-act", {"pipeline": pid}, again=True)

    def ask_to_release(self, pid: str, note: str = "") -> bool:
        """Ask a second engineer to deploy it (D-179). Returns whether a message went out too."""
        from gaia.services.pipelines.requests import ask_release

        return ask_release(self.g, pid, self.actor, note)

    def release_ask(self, pid: str) -> Row | None:
        """The open request for a second engineer on the code that is approved now, or None."""
        from gaia.services.pipelines.requests import open_ask

        return open_ask(self.g, pid)

    def running_tables(self, pid: str, env: str) -> list[Row]:
        """The tables of the version that runs there, which can differ from the newest one: name, and whether a
        rebuild keeps everything."""
        from gaia.services.pipelines.draft import running_spec

        return [
            {"dataset": d.name, "resettable": d.resettable()}
            for d in running_spec(self.g, pid, env).published()
            if d.layer not in ("validation", "quarantine")
        ]

    def approve_refresh_history(self, pid: str, datasets: list[str], note: str = "") -> None:
        """The business owner's half of a full refresh that loses history: an owner of one of its tables."""
        from gaia.services import area
        from gaia.services.pipelines.release import approve_full_refresh

        want = {Role.OWNER, Role.ADMIN}
        if self.roles() & want and not self.review.global_roles(self.actor) & want:
            its = [t for reads, fills in area.of_pipeline(self.g, pid) for t in (*reads, *fills)]
            if not any(self.roles(t) & want for t in its):
                raise self._deny(
                    "approve_full_refresh",
                    "owner of one of its tables, or admin",
                    "You own none of the tables of this pipeline. Ask their business owner or an admin.",
                    "pipeline",
                    pid,
                )

        approve_full_refresh(self.g, pid, datasets, self.actor, note=note)

    def rebuild_loses(self, pid: str, datasets: list[str], env: str) -> list[Row]:
        """For each of these tables, the rows a rebuild can't bring back, to look at before anyone asks for it or
        accepts losing them (D-274): ``seen``, or ``said`` when nothing would be lost. ``unread``: there are such
        rows, or can be, and this person couldn't look at them."""
        from gaia.services.pipelines import rebuild, release
        from gaia.services.pipelines.draft import running_spec

        spec = release.for_env(self.g, running_spec(self.g, pid, env), env)
        out = []
        for x in rebuild.losses(self.g, spec, datasets, env):
            seen, unread = [], bool(x.why_not)
            if x.why_not:
                why = (
                    f"Gaia can't compare {x.dataset} with its source, so it can't tell which rows a rebuild would lose: "
                    f"{x.why_not.rstrip('. ')}. {rebuild.NOT_WITHOUT_A_COPY}"
                )
                seen.append(leftout.Seen(why, 0, None))
            for part in x.parts:
                try:
                    got = self._left_out(part, "pipeline", pid)
                except leftout.CantShow as e:
                    unread = True
                    said = str(e).replace(
                        "This leaves rows out", f"A rebuild can lose rows of {x.dataset}", 1
                    )
                    got = leftout.Seen(
                        said.replace("has to approve it", "has to look first")
                        + f" {rebuild.NOT_WITHOUT_A_COPY}",
                        0,
                        None,
                    )
                if got.rows is None or got.total:
                    seen.append(got)
            said = ""
            if x.again:
                said = (
                    f"{x.dataset}: every load makes the whole table again, so a rebuild loses nothing more."
                )
            elif not seen:
                said = f"{x.dataset}: a rebuild loses no rows." + (
                    f" Gaia compared it with its source by {x.compared}." if x.parts and x.compared else ""
                )
            out.append({"dataset": x.dataset, "seen": seen, "said": said, "unread": unread})
        return out

    def can_approve_history_loss(self) -> bool:
        return bool(self.roles() & {Role.OWNER, Role.ADMIN})

    # -- Quality -----------------------------------------------------------------------------------
    def quality_trend(self) -> dict[str, list[tuple[str, float | None]]]:
        series: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
        for r in self.g.store.select("gaia_dq_scores", order_by="scored_at"):
            series[r["asset_id"]].append((str(r["scored_at"]), r.get("overall")))
        return dict(series)

    def table_scores(self) -> dict[str, float]:
        """The latest quality score (0 to 1) of each table that has one."""
        s = self.g.store
        if "quality" not in self.installed() or not s.table_exists("gaia_dq_scores"):
            return {}
        out: dict[str, float] = {}
        for r in s.select("gaia_dq_scores", order_by="scored_at DESC"):
            if r.get("overall") is not None:
                out.setdefault(str(r["asset_id"]), float(r["overall"]))
        return out

    def table_results(self, asset_id: str) -> dict[str, Row]:
        """Rule id -> its latest result on one table."""
        s = self.g.store
        if not s.table_exists("gaia_dq_results"):
            return {}
        out: dict[str, Row] = {}
        for r in s.select(
            "gaia_dq_results", {"asset_id": asset_id}, order_by="evaluated_at DESC", limit=2000
        ):
            out.setdefault(str(r["rule_id"]), r)
        return out

    def job_times(self) -> dict[str, str]:
        """When each scheduled job runs, in words; a job that isn't here runs only by hand."""
        from gaia.services import schedules

        return schedules.times(self.g)

    def job_plans(self) -> dict[str, dict[str, Any] | None]:
        """Scheduled job -> its schedule, or None when it can't be read."""
        from gaia.services import schedules

        return schedules.plans(self.g)

    def waiting_by_type(self) -> dict[str, int]:
        """How many items of each kind wait for a person."""
        s = self.g.store
        rows = s.select(items.QUEUE_VIEW) if s.table_exists(items.QUEUE_VIEW) else []
        return dict(Counter(str(r["item_type"]) for r in rows))

    def quality(self) -> dict[str, Any]:
        s = self.g.store
        return {
            "trend": self.quality_trend(),
            "results": sorted(
                self.newest_results(),
                key=lambda r: (bool(r["passed"]), str(r["asset_id"]), str(r["rule_id"])),
            ),
            "incidents": s.select("gaia_dq_incidents", order_by="opened_at DESC"),
        }

    def newest_results(self) -> list[Row]:
        """The latest result of every check in use, whichever run it came from: a pipeline or one table's check
        runs a few rules, and says nothing about the others. A result of an earlier wording of a rule isn't one."""
        s = self.g.store
        win: Any = s  # both stores and the page's copy read this way
        got: list[Row] = win.select_window("gaia_dq_results", **first_reads.NEWEST_RESULTS)
        in_use = {
            str(r["rule_id"]): int(r["version"])
            for r in s.select("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]})
        }
        return [
            r
            for r in got
            if (rid := str(r["rule_id"])).startswith("stat:")
            or in_use.get(rid) == int(r.get("rule_version") or 0)
        ]

    def decided_rules(self) -> list[Row]:
        """Every quality rule that was approved, rejected or retired, by table: what a person looks up later. Each
        with ``cant_run``, when an approved one couldn't be tried or checked."""
        from gaia.services.review import could_not_run

        on = {"approved", "published"}
        broken = set()
        for r in self.quality()["results"]:
            got = _loads(r.get("samples_json"), []) or []
            if isinstance(got, dict) and got.get("error"):
                broken.add((str(r["rule_id"]), int(r.get("rule_version") or 0)))
        rows = [
            {
                **r,
                "cant_run": r["status"] in on
                and (could_not_run(r) or (str(r["rule_id"]), int(r["version"])) in broken),
            }
            for r in self.g.store.select("gaia_dq_rules", {"is_current": True})
            if r["status"] in {*on, "rejected", "retired"}
        ]
        return sorted(rows, key=lambda r: (not r["cant_run"], str(r["asset_id"]), str(r["rule_id"])))

    def columns_like(self, words: list[str]) -> dict[str, str]:
        """asset_id -> its first column whose name or meaning holds every word, for the search on Tables."""
        out: dict[str, str] = {}
        if not words:
            return out
        for r in self.g.store.select("gaia_column_meanings", {"is_current": True}):
            col = str(r.get("column_name") or "")
            meant = "" if r.get("status") == "rejected" else str(r.get("business_name") or "")
            if all(w in f"{col} {meant}".lower() for w in words):
                out.setdefault(str(r["asset_id"]), col)
        return out

    def failing_rules(self) -> int:
        """Rules that failed when they were last checked, whether or not a problem was opened for them."""
        return len(self._left_to_fix(self.newest_results()))

    def rules_to_fix(self) -> set[str]:
        """The rules the count of failing rules is about, so that lists add up to it."""
        return {str(r["rule_id"]) for r in self._left_to_fix(self.quality()["results"])}

    def _left_to_fix(self, results: list[Row]) -> list[Row]:
        """The rules that fail, without those whose every failing row an approved correction puts right."""
        from gaia.services.quality import correct, origin

        bad = [r for r in results if not r["passed"] and not str(r["rule_id"]).startswith("stat:")]
        if not bad or not correct.installed(self.g):
            return bad
        used: dict[str, list[Row]] = {}
        for c in self.g.store.select(correct.TABLE, {"is_current": True, "status": list(correct.APPROVED)}):
            if not c.get("publish_error"):
                used.setdefault(str(c["rule_id"]), []).append(c)
        mine = [r for r in bad if str(r["rule_id"]) in used]
        found = origin.latest(self.g, [str(r["rule_id"]) for r in mine]) if mine else {}
        settled = {
            rid
            for r in mine
            if (rid := str(r["rule_id"]))
            and int(r["rows_failed"] or 0)
            and not correct.still_failing(int(r["rows_failed"]), used[rid], found.get(rid))
        }
        return [r for r in bad if str(r["rule_id"]) not in settled]

    def set_incident(self, incident_id: str, status: str, reason: str | None = None) -> None:
        from gaia.services.quality.monitor import set_incident_status

        self._quality_guard("set_incident", self._incident_table(incident_id))
        if status == "acknowledged":  # whoever says "I am looking into it" is the one others see (D-262)
            self.assign_incident(incident_id, self.actor.name)
        set_incident_status(self.g, incident_id, status, self.actor.name, reason)

    def problem_words(self, inc: Row, when: Callable[[datetime], str] | None = None) -> Any:
        """An open or closed problem in plain words (``problem_words.Said``), also one an earlier version stored."""
        from gaia.services.quality import problem_words

        aid, key = str(inc["asset_id"]), str(inc.get("rule_id") or "")
        rules = self.g.store.select("gaia_dq_rules", {"rule_id": key, "is_current": True}) if key else []
        found = next((r for r in self.quality()["results"] if str(r["rule_id"]) == key), None)
        if found is None and key:  # the rule was changed or retired since
            old = self.g.store.select("gaia_dq_results", {"rule_id": key, "run_id": inc.get("run_id")})
            found = old[0] if old else None
        col = key.split(":", 2)[2] if key.startswith("stat:") and key.count(":") > 1 else ""
        return problem_words.say(
            self.g,
            inc,
            table=self.table_names({aid}).get(aid) or aid.rsplit(".", 1)[-1],
            rule=rules[0] if rules else None,
            found=found,
            column=self.column_names(aid).get(col.lower(), col),
            when=when or problem_words.a_day,
            me=self.actor.name,
        )

    def late_problems(self, incidents: list[Row]) -> dict[str, tuple[Row, datetime | None]]:
        """The open problems that say a table got no new data: incident id -> (problem, when its newest data is from)."""
        from gaia.services.quality.problem_words import newest

        ids = [str(i["rule_id"]) for i in incidents if i.get("rule_id")]
        if not ids:
            return {}
        rules = self.g.store.select("gaia_dq_rules", {"rule_id": ids, "is_current": True})
        fresh = {str(r["rule_id"]) for r in rules if r["rule_type"] == "freshness"}
        found = {str(r["rule_id"]): r for r in self.quality()["results"]}
        return {
            str(i["incident_id"]): (i, newest(found.get(str(i["rule_id"]))))
            for i in incidents
            if str(i.get("rule_id") or "") in fresh
        }

    def owner_name(self, asset_id: str) -> str:
        """Who is down as the owner of a table, "" when that is only the default."""
        from gaia.services.ownership import owner_for

        own = owner_for(self.g, asset_id)
        who = own.owner or own.reviewer
        default = own.domain is None and who.lower() in {"admins", self.g.admin_principal().lower()}
        return "" if default else who

    def problems(self) -> dict[str, int]:
        """How many problems wait for someone (``open``) and how many somebody has taken (``taken``)."""
        from gaia.services.quality.monitor import problem_counts

        return problem_counts(self.g)

    def _incident_table(self, incident_id: str) -> str | None:
        rows = self.g.store.select("gaia_dq_incidents", {"incident_id": incident_id})
        return str(rows[0]["asset_id"]) if rows and rows[0].get("asset_id") else None

    def assign_incident(self, incident_id: str, assignee: str) -> None:
        self._quality_guard("assign_incident", self._incident_table(incident_id))
        if not assignee.strip():
            raise ValueError("Choose who should handle it.")
        prior = self.g.store.select("gaia_dq_incidents", {"incident_id": incident_id})
        items.logged_change(
            self.g.store,
            lambda: self.g.store.update(
                "gaia_dq_incidents", {"assignee": assignee.strip()}, {"incident_id": incident_id}
            ),
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="dq_incident",
            entity_id=incident_id,
            action="assign",
            before={"assignee": prior[0].get("assignee")} if prior else None,
            after={"assignee": assignee.strip()},
        )

    def dq_fixes(self, rule_ids: list[str]) -> dict[str, list[Row]]:
        """Gaia's tested suggestions for failing rules, by rule (D-189)."""
        from gaia.services.quality import fix

        return fix.open_for(self.g, rule_ids)

    def tight_ranges(self, rules: Mapping[str, Row], fixes: Mapping[str, list[Row]]) -> list[Row]:
        """Of the suggestions ``dq_fixes`` gave, the wider ranges Gaia recommends itself, because a few real values
        only just miss the range, and that this person may approve."""
        from gaia.services.quality import fix

        return [
            f
            for rid, some in fixes.items()
            for f in some[:1]
            if rid in rules
            and fix.too_tight(rules[rid], f)
            and self.review.may(self.actor, rules[rid], "dq_rule", "change")
        ]

    def apply_dq_fixes(self, fix_ids: list[str]) -> dict[str, Any]:
        """Apply several suggestions a person looked at together. Each table is checked again once. ``failed``: why
        one couldn't be applied, by suggestion."""
        from gaia.services.quality import fix

        done: list[str] = []
        failed: dict[str, str] = {}
        tables: dict[str, None] = {}
        for i in fix_ids:
            try:
                self.apply_dq_fix(i, check=False)
            except (ValueError, KeyError, items.ChangedMeanwhile) as e:
                failed[i] = scrub_error(e, 200)
                continue
            done.append(i)
            tables[str(fix.get(self.g, i)["asset_id"])] = None
        started = 0
        for asset in tables if self.can_run_jobs() else ():
            try:
                started += bool(self.start_job("gaia-dq-run", {"asset": asset, "force": "false"}, again=True))
            except Exception as e:  # applied either way; the next scheduled check uses it
                log.warning("couldn't start the check after a fix: %s", scrub_error(e, 200))
        return {"applied": done, "failed": failed, "checking": started}

    def apply_dq_fix(self, fix_id: str, *, check: bool = True) -> dict[str, Any]:
        """Apply a suggested correction to a rule: a new approved version, by whoever may approve the rule.
        The table is checked again straight away when this person may start jobs."""
        from gaia.services.quality import fix

        f = fix.get(self.g, fix_id)
        self._quality_guard("apply_dq_fix", str(f["asset_id"]))
        if f["kind"] != fix.CORRECT or not f.get("edits_json"):
            raise ValueError(
                "This suggestion is for the data, not the rule. Gaia doesn't change source data."
            )
        rule = self.review.get("dq_rule", str(f["rule_id"]))
        if int(rule["version"]) != int(f["rule_version"]) or f["status"] != fix.SUGGESTED:
            raise ValueError("The rule changed after this suggestion was made. Run the checks again.")
        row = self.review.change(
            "dq_rule",
            str(f["rule_id"]),
            self.actor,
            edits=items.loads(f["edits_json"], {}),
            note=f"Gaia's suggestion: {f['summary']}"[:1000],
        )
        fix.decided(self.g, fix_id, fix.APPLIED, self.actor.name)
        run_id = None
        if check and self.can_run_jobs():
            try:
                run_id = self.start_job(
                    "gaia-dq-run", {"asset": str(f["asset_id"]), "force": "false"}, again=True
                )
            except Exception as e:  # applied either way; the next scheduled check uses it
                log.warning("couldn't start the check after a fix: %s", scrub_error(e, 200))
        return {"rule": row, "run_id": run_id}

    def dismiss_dq_fix(self, fix_id: str) -> bool:
        """Not this: the same suggestion isn't made for the rule again."""
        from gaia.services.quality import fix

        f = fix.get(self.g, fix_id)
        self._quality_guard("dismiss_dq_fix", str(f["asset_id"]))  # a role for another table doesn't count
        items.logged_change(
            self.g.store,
            lambda: fix.decided(self.g, fix_id, fix.DISMISSED, self.actor.name),
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="dq_rule",
            entity_id=str(f["rule_id"]),
            action="dismiss_fix",
            before={"kind": f["kind"], "status": f["status"]},
            after={"status": fix.DISMISSED},
        )
        return True

    def dq_corrections(self, rule_ids: list[str]) -> dict[str, dict[str, Any]]:
        """For each failing rule: where it started, a note for whoever can fix it there, the corrections that wait
        or are in use, and why there is none (D-209). Values a person may not see are left out."""
        from gaia.services.quality import correct, origin, problem_words

        out: dict[str, dict[str, Any]] = {}
        if not rule_ids or not correct.installed(self.g):
            return out
        found = origin.latest(self.g, rule_ids)
        off = self.g.store.select(
            correct.TABLE,
            {"rule_id": rule_ids, "is_current": True, "status": list(correct.OFF)},
            order_by="reviewed_at DESC",
        )
        rows = self.g.store.select(
            correct.TABLE,
            {"rule_id": rule_ids, "is_current": True, "status": [*items.WAITING, *correct.APPROVED]},
            order_by="proposed_at",
        )
        rules = {
            str(r["rule_id"]): r
            for r in self.g.store.select("gaia_dq_rules", {"rule_id": rule_ids, "is_current": True})
        }
        results = {str(r["rule_id"]): r for r in self.quality()["results"]}
        failed_now = {rid: int(r["rows_failed"] or 0) for rid, r in results.items()}
        tables = self.table_names({str(r["asset_id"]) for r in (*rows, *found.values(), *rules.values())})
        columns: dict[str, dict[str, str]] = {}
        for rid in rule_ids:
            mine = []
            for r in rows:
                if str(r["rule_id"]) != rid:
                    continue
                d: dict[str, Any] = {
                    "row": r,
                    "asset": r["asset_id"],
                    "preview": items.loads(r["preview_json"], []),
                }
                self._guard_values(correct.ITEM, str(r["correction_id"]), d)
                shown = {k: v for k, v in r.items() if k not in ("params_json", "preview_json")}
                mine.append(
                    {
                        **shown,
                        "preview": d["preview"],
                        "swap": correct.swapped(r),
                        "params": items.loads(r["params_json"], {}),
                        "withheld": d.get("values_withheld"),
                        "may": self._may_correct(r),
                    }
                )
            o = found.get(rid)
            there = {str(r["fix_hash"]) for r in rows if str(r["rule_id"]) == rid}
            gone = self._taken_back(rid, off, there)
            if o is None and not mine and gone is None:
                continue
            aid = str((o or gone or mine[0])["asset_id"])
            detail = items.loads(o["detail_json"], {}) if o else {}
            hide = any(c["withheld"] for c in mine) or not self.can_view_values(aid)
            why_not = (o or {}).get("no_draft_reason") or ""
            swap = next((c for c in mine if c["swap"]), None)
            if (
                gone and gone["swap"] and not swap
            ):  # it was about the rows that swap left, and there is no swap now
                why_not = ""
            guess = (rules.get(rid) or {}).get("rule_type") == "column_comparison"
            failed, left = failed_now.get(rid), None
            used = [c for c in mine if c["status"] in correct.APPROVED and not c.get("publish_error")]
            if used and failed is not None:
                left = correct.still_failing(failed, used, o)
            # the last check wrote it before the correction that settles every row was approved
            if o and any(
                c["status"] in correct.APPROVED
                and int(c["after_failed"] or 0) == 0
                and str(c.get("reviewed_at") or "") > str(o["created_at"])
                for c in mine
            ):
                why_not = ""
            elif (
                o
                and left is not None
                and any(str(c.get("reviewed_at") or "") > str(o["created_at"]) for c in used)
            ):
                # it was written about more rows than are left now; the next check looks at what is left
                why_not = (
                    (
                        f"{left:,} row{' still fails' if left == 1 else 's still fail'} the rule and will be "
                        "checked again next time."
                    )
                    if left
                    else ""
                )
            if hide:  # these can name values
                if detail.get("leftover"):
                    why_not = "Some of the correct values are unknown."
                detail["facts"] = []
                o = {**o, "detail_json": items.dumps(detail)} if o else None
            values = [] if hide else [v for c in mine if not c["swap"] for v in c["preview"]]
            rule = rules.get(rid) or {}
            if aid not in columns:
                columns[aid] = self.column_names(aid)
            # what Gaia wrote about the data names the columns as people do

            def called(x: str, names: dict[str, str] = columns[aid]) -> str:
                return rule_words.with_names(x, names)

            why_not = called(why_not)
            detail["facts"] = [called(str(x)) for x in detail.get("facts") or []]
            for c in mine:
                c.update({k: called(str(c.get(k) or "")) for k in ("title", "summary", "rationale")})
                c["names"] = columns[aid]
            if gone:
                gone["title"] = called(gone["title"])
            advice = why_not if guess and why_not != correct._CANT["column_comparison"] else ""
            if swap:  # who can fix it there should know what Gaia found
                a, b = (columns[aid].get(x.lower()) or x for x in swap["swap"])
                advice = f"{a} and {b} look entered the wrong way round. {swap['rationale']} {advice}".strip()
            said = rule_words.said(rule) if rule else rid
            home = correct.corrected_row(self.g, aid)
            out[rid] = {
                "waiting": [c for c in mine if c["status"] in items.WAITING],
                "in_use": [c for c in mine if c["status"] in correct.APPROVED],
                "origin": o["summary"] if o else "",
                "facts": detail.get("facts") or [],
                # as the table's own page names them; where the problem started, or else where it was found
                "owner": self.owner_name(str((o or {}).get("started_at_asset") or aid))
                or self.owner_name(aid),
                "why_not": why_not,
                "guess": rule.get("rule_type") == "column_comparison"
                and why_not != correct._CANT["column_comparison"],
                "left": left,
                "note": origin.note(
                    o,
                    said,
                    values,
                    table=f"{tables[aid]} ({aid})" if tables.get(aid) else aid,
                    late=problem_words.late(
                        tables.get(aid) or aid.rsplit(".", 1)[-1], results.get(rid), problem_words.a_day
                    )
                    if rule.get("rule_type") == "freshness"
                    else "",
                    expected=problem_words.expected(rule) if rule.get("rule_type") == "freshness" else "",
                    advice=advice,
                )
                if o
                else "",
                "taken_back": gone,
                "corrected": home["target_object"] if home else None,
                "may_write": not self.read_only()
                and correct.by_hand(rule)
                and bool(self.roles(aid) & {Role.ADMIN, Role.ENGINEER, Role.OWNER}),
            }
        return out

    def _taken_back(self, rule_id: str, off: list[Row], there: set[str]) -> dict[str, Any] | None:
        """The last correction of a rule that someone took back or turned down, unless the same one waits or is in
        use again. Gaia doesn't draft it a second time, so the page says it is there and how to get it back."""
        from gaia.services.quality import correct

        for r in off:
            if str(r["rule_id"]) != rule_id:
                continue
            if str(r["fix_hash"]) in there:
                return None
            return {
                "correction_id": str(r["correction_id"]),
                "asset_id": str(r["asset_id"]),
                "title": str(r["title"]),
                "rejected": r["status"] == "rejected",
                "by": str(r.get("reviewer") or ""),
                "when": r.get("reviewed_at"),
                "why": str(r.get("review_note") or ""),
                "swap": correct.swapped(r),
                "may": self._may_correct(r),
            }
        return None

    def corrections_waiting(self, *, mine: bool = False) -> dict[str, str]:
        """The corrections that wait for a decision: correction id -> its rule. ``mine``: only those this person may decide."""
        from gaia.services.quality import correct

        if not correct.installed(self.g):
            return {}
        where = {"is_current": True, "status": list(items.WAITING)}
        rows = self.g.store.select(correct.TABLE, where)
        return {str(r["correction_id"]): str(r["rule_id"]) for r in rows if not mine or self._may_correct(r)}

    def _may_correct(self, row: Row) -> bool:
        return not self.read_only() and self.review.may(self.actor, row, "dq_correction", "approve")

    def corrected_tables(self) -> list[dict[str, Any]]:
        """The tables Gaia keeps a corrected copy of, each with the corrections in it (D-209)."""
        from gaia.services.quality import correct

        if not correct.installed(self.g):
            return []
        passed = {
            str(r["rule_id"])
            for r in self.quality()["results"]
            if r["passed"] and not str(r["rule_id"]).startswith("stat:")
        }
        out = []
        for h in self.g.store.select(correct.CORRECTED, order_by="asset_id"):
            rows = correct.active(self.g, str(h["asset_id"]))
            leaving = [str(r["title"]) for r in correct.still_in(self.g, h)]
            out.append(
                {
                    "leaving": leaving,  # taken back, and still in the copy until it is written again
                    "read_by": self._reads_corrected(str(h["asset_id"])) if leaving else [],
                    "asset": h["asset_id"],
                    "target": h["target_object"],
                    "corrections": [
                        {
                            k: r.get(k)
                            for k in ("correction_id", "title", "status", "publish_error", "reviewer")
                        }
                        | {"fixed_at_source": str(r["rule_id"]) in passed, "may": self._may_correct(r)}
                        for r in rows
                    ],
                }
            )
        return out

    # -- What reads a corrected copy (D-218) ---------------------------------------------------------
    def corrected_readers(self) -> list[dict[str, Any]]:
        """Corrected copies and the mappings and KPIs that could read them, with what was chosen for each."""
        from gaia.services.quality import corrected_use

        if "quality" not in self.installed():
            return []
        out = corrected_use.readers(self.g)
        for t in out:
            waiting = [k for k in t["kpis"] if k["status"] in WAITING]
            t["kpis_may"] = (
                bool(t["kpis"])
                and not waiting
                and not self.read_only()
                and all(self.review.may(self.actor, k, "kpi", "approve") for k in t["kpis"])
            )
            t["kpis_wait"] = [str(k["name"]) for k in waiting]
            for p in t["projects"]:
                p["code"] = self._code_reads(p, str(t["target"]))
        return out

    def _code_reads(self, project: dict[str, Any], target: str) -> str:
        """Whether a mapping's code does what was chosen for it: "" (nothing is written yet), "done" (its approved
        code reads that table), "waits" (code that does is there to approve) or "writing"."""
        rows = self.g.store.select("gaia_map_artifacts", {"project_id": project["id"], "is_current": True})
        if not rows:
            return ""
        copy = self.g.engine.table_name(AssetRef.parse(target)).lower()
        if (copy in str(rows[0]["code"]).lower()) != (project["reads"] == "corrected"):
            return "writing"
        return "done" if rows[0]["status"] in DONE else "waits" if rows[0]["status"] in WAITING else "writing"

    def mapping_on_corrected(self, project_id: str, asset: str) -> dict[str, Any]:
        """What a mapping gets when it reads the corrected copy, for the window that asks: each correction in use, how
        many rows it changes and some of them, hidden and logged as on its own page. ``has_code``: there is code, so
        nothing changes before someone approves new code."""
        from gaia.services.quality import correct

        out = []
        for r in correct.active(self.g, asset):
            if r["status"] != "published":
                continue
            d: dict[str, Any] = {"row": r, "asset": asset, "preview": items.loads(r["preview_json"], [])}
            total = 0
            if r.get("column_name") and not self.read_only():
                d["rows"], total = self._rows_it_changes(r)
            self._guard_values(correct.ITEM, str(r["correction_id"]), d)
            called = d.get("names") or {}
            out.append(
                {
                    "title": rule_words.with_names(str(r["title"]), called),
                    "changed": max(  # the preview holds the values with the most rows, not all of them
                        sum(int(p["rows"]) for p in d["preview"]),
                        int(r.get("before_failed") or 0) - int(r.get("after_failed") or 0),
                        total,
                    ),
                    "rows": d.get("rows") or [],
                    "rows_hidden": d.get("rows_hidden") or {},
                    "names": called,
                    "withheld": d.get("values_withheld") or "",
                }
            )
        has_code = self.g.store.select("gaia_map_artifacts", {"project_id": project_id}, limit=1)
        return {"corrections": out, "has_code": bool(has_code)}

    def use_corrected(self, project_id: str, asset: str, on: bool = True) -> str | None:
        """What a mapping reads for one source. Its code is written again, and approved again like any code."""
        from gaia.services.quality import corrected_use

        if not self.can_run_jobs():
            raise self._deny(
                "use_corrected",
                "engineer or admin",
                "engineers and admins choose what a mapping reads",
                "map_project",
                project_id,
            )
        if not corrected_use.set_use(self.g, corrected_use.PROJECT, project_id, asset, on, self.actor.name):
            return None
        has_code = self.g.store.select("gaia_map_artifacts", {"project_id": project_id}, limit=1)
        if not has_code:  # nothing is written yet, so the first code already reads the right table
            return None
        return self.start_job("gaia-map-codegen", {"project": project_id}, again=True)

    def kpis_on_corrected(self, asset: str) -> list[dict[str, Any]]:
        """Each of a table's KPIs now and on the other copy, so whoever decides sees what changes."""
        from gaia.services.quality import correct
        from gaia.services.semantics.brief import value_columns
        from gaia.services.semantics.sql import measure_value

        home = correct.corrected_row(self.g, asset)
        sens = Sensitivity(self.g, describe=False)
        out = []
        for k in self.g.store.select(
            "gaia_kpis", {"source_asset": asset, "is_current": True}, order_by="name"
        ):
            if home is None or k["status"] in ("rejected", "retired", "superseded"):
                continue
            row: dict[str, Any] = {"name": str(k["name"]), "failed": [], "hidden": False}
            cols = value_columns(str(k["expression_sql"]))
            private = (
                not self.can_view_values(asset)
                or cols is None
                or any(self._display_verdict(sens, asset, c).sensitive for c in cols)
            )
            for label, table in (("loaded", asset), ("corrected", str(home["target_object"]))):
                try:
                    row[label] = measure_value(self.g, asset, str(k["expression_sql"]), table=table)
                except Exception as e:  # one KPI that can't be calculated doesn't hide the others
                    log.info("couldn't calculate %s on %s: %s", k["name"], table, e)
                    row[label] = None
                    row["failed"].append(label)
            # a number is what the KPI publishes; anything else is one of the column's own values
            if private and any(isinstance(row[x], str | date | bytes) for x in ("loaded", "corrected")):
                row |= {"hidden": True, "changes": row["loaded"] != row["corrected"]}
                row |= {"loaded": None, "corrected": None}
            out.append(row)
        return out

    def use_corrected_kpis(self, asset: str, on: bool = True) -> int:
        from gaia.services.semantics.decide import read_corrected

        n = len(read_corrected(self.g, self.review, asset, on, self.actor))
        if n and self.g.cfg.publish.mode != "auto_on_approve" and self.can_run_jobs():
            self.start_job(PUBLISH_JOB, again=True)
        return n

    def correction_effect(self, asset: str) -> str:
        """What approving a correction for this table does, and who will see it."""
        from gaia.services.quality import correct, corrected_use

        home = correct.corrected_row(self.g, asset)
        where = (
            str(home["target_object"])
            if home
            else self.g.cfg.home(self.g.cfg.quality.corrected_schema, [asset])
        )
        if not where:
            return correct.NO_SCHEMA
        return (
            "The loaded table doesn't change. The correction appears in "
            f"{'' if home else 'a corrected copy in '}{where}, with the loaded value next to each "
            "corrected one. Everyone who can read that schema sees it."
        ) + self._corrected_already(corrected_use.readers(self.g), asset)

    def _reads_corrected(self, asset: str) -> list[str]:
        """What reads a table's corrected copy now, in words."""
        from gaia.services.quality import corrected_use

        out: list[str] = []
        for t in corrected_use.readers(self.g) if "quality" in self.installed() else []:
            if str(t["asset"]).lower() == asset.lower():
                out += [f"the mapping {p['name']}" for p in t["projects"] if p["reads"] == "corrected"]
                if t["kpis_read"] == "corrected":
                    out += [f"the KPI {k['name']}" for k in t["kpis"]]
        return out

    def _corrected_already(self, readers: list[dict[str, Any]], asset: str) -> str:
        """The published numbers and tables a correction changes at once, because they read the copy (D-218)."""
        for t in readers:
            if str(t["asset"]).lower() != asset.lower():
                continue
            kpis = [str(k["name"]) for k in t["kpis"]] if t["kpis_read"] == "corrected" else []
            maps = [str(p["name"]) for p in t["projects"] if p["reads"] == "corrected"]
            what = [
                f"{one if len(x) == 1 else many} {_few(x)}"
                for x, one, many in ((kpis, "KPI", "KPIs"), (maps, "mapping", "mappings"))
                if x
            ]
            if what:
                alone = len(kpis) + len(maps) == 1
                return (
                    f" The {' and the '.join(what)} {'reads' if alone else 'read'} that data, so the numbers "
                    "change too."
                )
        return ""

    def correction_options(self, rule_id: str) -> dict[str, Any]:
        """What this person can do about a failing rule's values by hand (D-209)."""
        from gaia.services.quality import correct

        rule = self.review.get("dq_rule", rule_id)
        self._quality_guard("propose_correction", str(rule["asset_id"]))
        out = correct.options_for(self.g, rule_id)
        d: dict[str, Any] = {"row": rule, "asset": rule["asset_id"], "preview": out["values"]}
        if out["values"]:
            d["row"] = {**rule, "column_name": out["column"]}
            self._guard_values(correct.ITEM, rule_id, d)
            if d.get("values_withheld"):
                out |= {"values": [], "accepted": [], "kinds": [k for k in out["kinds"] if k != "replace"]}
        ref = (_loads(rule.get("params_json"), {}) or {}).get("ref_asset")
        if ref and out.get("accepted") and not self._may_see_choices(rule_id, str(ref), out["accepted"]):
            out["accepted"] = []
        return out

    def _may_see_choices(self, rule_id: str, ref: str, values: list[str]) -> bool:
        """The valid values are another table's: seeing them takes a role there and is logged like any other look."""
        from gaia.services import masking_window
        from gaia.services.quality import correct

        if not self.can_view_values(ref):
            return False
        rule = self.review.get("dq_rule", rule_id)
        col = str((_loads(rule.get("params_json"), {}) or {}).get("ref_column"))
        mask = masking_window.refresh(self.g)
        try:
            access_log.record_view(
                self.g.store,
                self.actor,
                purpose="dq_correction_choices",
                entity_type=correct.ITEM,
                entity_id=rule_id,
                entity_version=int(rule["version"]),
                asset_id=ref,
                shown=[Shown(col, masked=False, sensitive=False)],
                row_count=len(values),
                masking_on=mask.on,
                masking_off_id=None if mask.on else mask.masking_off_id,
            )
        except AccessLogUnavailable:
            return False
        return True

    def propose_correction(self, rule_id: str, kind: str, params: dict[str, Any]) -> Row:
        """A correction in this person's words: tried on the table now, then approved like any other (D-209)."""
        from gaia.services.quality import correct

        rule = self.review.get("dq_rule", rule_id)
        self._quality_guard("propose_correction", str(rule["asset_id"]))
        if not correct.installed(self.g):
            raise ValueError("Finish updating Gaia first.")
        return correct.propose_own(self.g, rule_id, kind, params, self.actor.name)

    def can_fix(self, asset: str) -> bool:
        """Whether this person works on the quality of this table."""
        return bool(self.roles(asset) & {Role.ADMIN, Role.ENGINEER, Role.OWNER})

    def _quality_guard(self, action: str = "quality", asset: str | None = None) -> None:
        """Quality work on a table is for its admins, engineers and owners: a role given for other tables
        doesn't count. With no table, any of the three roles on any table does."""
        if not self.roles(asset) & {Role.ADMIN, Role.ENGINEER, Role.OWNER}:
            raise self._deny(
                action,
                "admin, engineer or owner",
                "admins, engineers and owners work on data quality"
                + (f", and your role doesn't cover {asset}" if asset and self.roles() else ""),
                "asset" if asset else "access",
                asset or "",
            )

    # rule files and hand-written rules (Appendix C); proposals still go through review
    def _export_rules(self, asset: str, include_proposed: bool = False) -> str:
        from gaia.services.quality.drafting import export_yaml

        return export_yaml(self.g, asset, include_proposed=include_proposed)

    def _export_dqx(self, asset: str) -> str:
        from gaia.services.quality.dqx import export_dqx

        return export_dqx(self.g, asset)

    def rule_tables(self) -> list[str]:
        return sorted(
            {str(r["asset_id"]) for r in self.g.store.select("gaia_dq_rules", {"is_current": True})}
        )

    def import_rules(self, yaml_text: str, *, why: str | None = None) -> dict[str, Any]:
        from gaia.services.quality.drafting import import_yaml
        from gaia.services.quality.rules import from_yaml

        self._quality_guard("import_rules")
        self._quality_guard("import_rules", from_yaml(yaml_text)[0].strip())  # the table the file names
        stats = import_yaml(self.g, yaml_text, self.actor.name, why=why)
        return {"proposed": stats.proposed, "invalid": stats.invalid, "errors": stats.errors}

    def write_rule(
        self,
        asset: str,
        rule_type: str,
        column: str,
        params: dict[str, Any],
        severity: str,
        description: str,
    ) -> dict[str, Any]:
        """A rule written by hand: test-run on today's data, then reviewed like any other."""
        import yaml

        from gaia.services.quality.rules import rule_id_for, slug

        # the settings are part of the name: a second condition on the same table is a rule of its own (D-229)
        told = hashlib.sha256(json.dumps([rule_type, column, params], sort_keys=True).encode()).hexdigest()[
            :6
        ]
        name = f"{slug(f'{rule_type}_{column}' if column else rule_type)}_manual_{told}"
        rule: dict[str, Any] = {"id": name, "type": rule_type, "severity": severity}
        if column:
            rule["column"] = column
        if params:
            rule["params"] = params
        if description.strip():
            rule["description"] = description.strip()
        text = yaml.safe_dump({"asset": asset, "rules": [rule]}, sort_keys=False)
        out = self.import_rules(text, why=f"written in Gaia by {self.actor.name}")
        out["errors"] = [
            str(x).removeprefix(f"{name}: ") for x in out["errors"]
        ]  # one rule: no need to name it
        out["rule_id"] = rule_id_for(asset, name)
        return out

    def draft_rule(self, asset: str, words: str) -> Row:
        """A quality rule from a person's sentence: the model writes it, it is test-run, then proposed (D-178)."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services.quality.drafting import rule_from_words

        self._quality_guard("draft_rule", asset)
        if not words.strip():
            raise ValueError("Enter what must be true.")
        gateway = self.g.gateway(run_id=None, module="quality")
        try:
            return rule_from_words(self.g, gateway, asset, words.strip()[:500])
        except BudgetExceeded as e:
            raise ValueError("The AI budget for this month is used up. Fill in the rule yourself.") from e
        except AIFailed as e:
            raise ValueError("The AI model didn't answer. Try again, or fill in the rule yourself.") from e

    def table_columns(self, asset: str) -> list[str]:
        rows = self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        return sorted({str(r["column_name"]) for r in rows}, key=str.lower)

    def run_for_table(self, job: str, asset: str, *, force: bool = False) -> str | None:
        """Start a per-table job: re-run meanings, draft rules, or check rules for one table."""
        if asset not in self.assets():
            raise ValueError(f"{asset} isn't a table Gaia has found.")
        return self.start_job(job, {"asset": asset, "force": "true" if force else "false"})

    def run_for_tables(self, job: str, assets: list[str], *, force: bool = False) -> str | None:
        """The same, for a goal's tables (comma list, D-097)."""
        known = set(self.assets())
        bad = [a for a in assets if a not in known]
        if bad or not assets:
            raise ValueError(f"{', '.join(bad) or 'No tables'}: not tables Gaia has found.")
        return self.start_job(job, {"asset": ",".join(assets), "force": "true" if force else "false"})

    # -- Mapping -----------------------------------------------------------------------------------
    def draft_target(self, sources: list[str], goal: str, table: str = "", one_row_is: str = "") -> Any:
        """An AI draft of the target's columns for the project form (D-098), for the table and the row the person
        already described. Engineers and admins; saves nothing."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services.mapping.target_draft import draft_target_call

        if not self.can_create_mapping_project():
            raise self._deny(
                "draft_target", "engineer or admin", "engineers and admins create mapping projects"
            )
        try:
            model, self.last_draft_call_id, self.last_draft_notes = draft_target_call(
                self.g, sources, goal, table=table, one_row_is=one_row_is
            )
            return model
        except BudgetExceeded as e:
            raise ValueError("The AI budget for this month is used up. Add the columns by hand.") from e
        except AIFailed as e:
            raise ValueError("The AI model didn't answer. Try again, or add the columns by hand.") from e

    def mapping_projects(self) -> list[Row]:
        return self.g.store.select("gaia_map_projects", order_by="created_at DESC")

    def mapping_workbench(self, project_id: str) -> dict[str, Any]:
        s = self.g.store
        targets = s.select("gaia_map_target_columns", {"project_id": project_id})
        names = {str(t["target_column"]).lower() for t in targets}
        return {
            "targets": targets,
            "mappings": [  # nor is a column that another system fills
                x
                for x in s.select("gaia_mappings", {"project_id": project_id, "is_current": True})
                if x["status"] != "superseded" and str(x["target_column"]).lower() in names
            ],
            "joins": [  # one Gaia took back isn't part of the project any more
                j
                for j in s.select("gaia_map_joins", {"project_id": project_id, "is_current": True})
                if j["status"] != "superseded"
            ],
            "artifacts": s.select("gaia_map_artifacts", {"project_id": project_id, "is_current": True}),
            "grouping": [
                r
                for r in (
                    s.select("gaia_map_aggregations", {"project_id": project_id, "is_current": True})
                    if s.table_exists("gaia_map_aggregations")
                    else []
                )
                if r["status"] in ("proposed", "needs_owner", "approved", "published")
            ],
            "choices": [  # approved filters and the like: what they do stays in sight (D-260)
                {
                    **r,
                    "item_type": t,
                    "item_id": r[ITEM_TYPES[t].id_col],
                    **({"only_blanks": self._only_blanks(r)} if t == "map_filter" else {}),
                }
                for t in ("map_filter", "map_branch", "map_aggregation", "map_precedence")
                if s.table_exists(ITEM_TYPES[t].table)
                for r in s.select(ITEM_TYPES[t].table, {"project_id": project_id, "is_current": True})
                if r["status"] in ("approved", "published")
            ],
        }

    def mapping_columns(self, mapping: Row) -> dict[str, str]:
        """The columns a mapping can read, as its SQL writes them (``orders.id``), with their types."""
        from gaia.domain.nested import leaves, written

        project = regroup.project_of(self.g, mapping)

        def read() -> dict[str, str]:
            out = {}
            for asset, alias in project.aliases().items():
                for c in self.g.collector.describe(AssetRef.parse(asset)).columns:
                    out[f"{alias}.{written((c.name,))}"] = c.data_type.split("<")[0]
                    for path, kind in leaves(c.data_type):
                        out[f"{alias}.{written((c.name, *path))}"] = kind.split("<")[0]
            return out

        kept: dict[str, str] = self._kept_a_while(("map_columns", *sorted(project.sources)), read)
        return kept

    def mapping_column_names(self, mapping: Row) -> dict[str, str]:
        """What the columns of ``mapping_columns`` are called in words, for those with an approved meaning."""
        from gaia.domain.nested import written
        from gaia.services.mapping.project import source_meanings

        out = {}
        for asset, alias in regroup.project_of(self.g, mapping).aliases().items():
            for c, meaning in source_meanings(self.g, asset).items():
                if meaning.get("status") in DONE and (
                    said := str(meaning.get("business_name") or "").strip()
                ):
                    out[f"{alias}.{written((str(meaning.get('column_name') or c),))}".lower()] = said
        return out

    def source_choices(self, mapping: Row) -> dict[str, Any]:
        """The columns a mapping's question asks to choose from: ``recommends``, the one the draft reads, and
        ``others`` with the SQL that reads them instead. Empty when it doesn't name another one."""
        from gaia.services.mapping.reads import one_source, with_source

        asked, sql = str(mapping.get("question_for_owner") or ""), str(mapping.get("transform_expr") or "")
        now = one_source(sql)
        if (
            not asked
            or mapping.get("status") not in WAITING
            or mapping.get("transform_type") == "code_map"
            or (sql and now is None)
        ):
            return {}
        try:
            columns = self.mapping_columns(mapping)
        except Exception as e:  # the question stays, with its other buttons
            log.warning("couldn't read the columns for %s: %s", mapping.get("mapping_id"), scrub_error(e))
            return {}
        tables = {v: k for k, v in regroup.project_of(self.g, mapping).aliases().items()}
        named = {}
        for c in columns:
            alias, _, name = c.partition(".")
            ways = {c, f"{tables[alias]}.{name}", f"{AssetRef.parse(tables[alias]).table}.{name}"}
            if len([x for x in columns if x.partition(".")[2].lower() == name.lower()]) == 1 and "_" in name:
                ways |= {name} - {str(mapping.get("target_column"))}
            at = [
                m.start()
                for w in ways
                if (m := re.search(rf"(?<![\w.]){re.escape(w)}(?!\w|\.\w)", asked, re.I))
            ]
            if at and c.lower() != str(now or "").lower():
                named[c] = min(at)
        others = [{"column": c, "sql": with_source(sql, c)} for c in sorted(named, key=named.__getitem__)[:3]]
        return {"recommends": now or "", "others": others} if others else {}

    def grouping_sql(self, mapping: Row) -> str:
        """What grouping the rows fills this column with when its waiting mapping found nothing, or ""."""
        from gaia.services.mapping.grain import grouping_sql

        return grouping_sql(self.g.store, mapping)

    def _mapping_document(self, project_id: str) -> tuple[bytes, str]:
        """The project's mapping document as XLSX bytes and markdown (spec 10.8 #16)."""
        from gaia.services.mapping.export import document, to_markdown, to_xlsx

        doc = document(self.g, str(self.project(project_id)["name"]))
        return to_xlsx(doc), to_markdown(doc)

    # -- downloads: every file that leaves GAIA is logged with the sha256 of its bytes (D-124) -------------
    def _export(
        self,
        *,
        what: str,
        fmt: str,
        file_name: str,
        content: bytes | str,
        items_: list[dict[str, Any]],
        includes_values: bool,
    ) -> bytes:
        data, _ = access_log.fingerprint(content)
        access_log.record_export(
            self.g.store,
            self.actor,
            what=what,
            fmt=fmt,
            file_name=file_name,
            content=data,
            items_=items_,
            includes_values=includes_values,
        )
        return data

    def _require_values(self, assets: list[str | None], entity_type: str, entity_id: str) -> None:
        """Files that carry customer values need the data-viewer capability on every table they draw on."""
        for a in assets or [None]:
            if not (self.can_view_values(a) if assets else self.can_download_values([])):
                raise self._deny(
                    "export_values",
                    access.VALUES_REQUIRED,
                    f"This file holds values from {a or 'customer tables'}: only "
                    f"{access.WHO_SEES} can download it.",
                    entity_type=entity_type,
                    entity_id=entity_id,
                )

    def can_download_values(self, assets: Collection[str] | None = None) -> bool:
        """None: any role that sees values. Tables: a role on each. No tables where some were expected: Gaia can't
        tell what the values come from, so only a role on everything will do (D-227)."""
        if assets is None:
            return self.can_view_values(None)
        if not assets:
            return access.can_view_values(self.review.global_roles(self.actor))
        return all(self.can_view_values(a) for a in assets)

    def project_sources(self, project_id: str) -> list[str]:
        from gaia.services.mapping.project import load_project

        try:
            return list(load_project(self.g, str(self.project(project_id)["name"])).sources)
        except Exception:
            return []

    def download_mapping_document(self, project_id: str, fmt: str = "xlsx") -> bytes:
        from gaia.services.mapping.export import document, document_items, to_markdown, to_xlsx

        name = str(self.project(project_id)["name"])
        self._require_values(self.project_sources(project_id), "map_project", project_id)  # type: ignore[arg-type]
        doc = document(self.g, name)
        content: bytes | str = to_xlsx(doc) if fmt == "xlsx" else to_markdown(doc)
        safe = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in name).strip("_") or "mapping"
        return self._export(
            what="mapping_document",
            fmt=fmt,
            file_name=f"{safe}_mapping.{fmt}",
            content=content,
            items_=document_items(self.g, name),
            includes_values=True,
        )

    def download_pipeline_bundle(self, pid: str, env: str = "dev") -> bytes:
        self._require_values(list(self._pipeline_reads(pid)), "pipeline", pid)
        data = self._pipeline_export(pid, env=env)
        art = items.get_current(self.g.store, "pipeline_artifact", f"{pid}:code") or {}
        pipe = (
            self.g.store.select("gaia_pipelines", {"pipeline_id": pid, "is_current": True})
            if self.g.store.table_exists("gaia_pipelines")
            else []
        )
        return self._export(
            what="pipeline_bundle",
            fmt="zip",
            file_name=f"{pid.split(':')[-1]}.zip",
            content=data,
            items_=[
                {
                    "type": "pipeline",
                    "id": pid,
                    "version": (pipe[0].get("version") if pipe else None),
                    "env": env,
                },
                {
                    "type": "pipeline_artifact",
                    "id": art.get("artifact_id") or f"{pid}:code",
                    "version": art.get("version"),
                    "pipeline_version": art.get("pipeline_version"),
                    "code_hash": art.get("code_hash"),
                },
            ],
            includes_values=True,
        )

    def download_text(self, what: str, fmt: str, file_name: str, text: str) -> bytes:
        """A file built from what the user typed (target YAML): logged, carries no customer values."""
        return self._export(
            what=what, fmt=fmt, file_name=file_name, content=text, items_=[], includes_values=False
        )

    def download_mapping_code(self, artifact_id: str) -> bytes:
        """The generated code as this person may see it: values in it stay hidden without the right to see them."""
        d = self.item("map_artifact", artifact_id)
        code = str(d["row"].get("code") or "")
        return self._export(
            what="mapping_code",
            fmt="py",
            file_name=f"{d['row'].get('target_entity')}.py",
            content=code,
            items_=[{"type": "map_artifact", "id": artifact_id, "version": d["row"].get("version")}],
            includes_values=not d.get("code_withheld") and has_code_literals(code),
        )

    def download_rules(self, asset: str, include_proposed: bool = False) -> bytes:
        self._require_values([asset], "asset", asset)
        text = self._export_rules(asset, include_proposed)
        rows = self.g.store.select("gaia_dq_rules", {"asset_id": asset, "is_current": True})
        if not include_proposed:
            from gaia.services.quality.rules import runnable_rules

            rows = runnable_rules(self.g.store, asset)
        return self._export(
            what="dq_rules",
            fmt="yaml",
            file_name=f"{asset.split('.')[-1]}_rules.yaml",
            content=text,
            items_=[{"type": "dq_rule", "id": r["rule_id"], "version": r.get("version")} for r in rows],
            includes_values=True,
        )

    def download_dqx(self, asset: str) -> bytes:
        from gaia.services.quality.rules import runnable_rules

        self._require_values([asset], "asset", asset)
        text = self._export_dqx(asset)
        return self._export(
            what="dqx_checks",
            fmt="yaml",
            file_name=f"{asset.split('.')[-1]}_dqx.yaml",
            content=text,
            items_=[
                {"type": "dq_rule", "id": r["rule_id"], "version": r.get("version")}
                for r in runnable_rules(self.g.store, asset)
            ],
            includes_values=True,
        )

    def download_grant_script(
        self, patterns: list[str] | None = None, inspect: bool = False, exclude: list[str] | None = None
    ) -> bytes:
        """The script shown on screen (same ``inspect``), so the logged sha256 is what the admin reviewed."""
        from gaia.jobs.core import config_fingerprint

        script = self.grant_script(patterns, inspect=inspect, exclude=exclude)
        return self._export(
            what="grant_script",
            fmt="sql",
            file_name="gaia_scope_grants.sql" if patterns else "gaia_grants.sql",
            content=script,
            items_=[{"type": "config", "config_hash": config_fingerprint(self.g)[0]}],
            includes_values=False,
        )

    def project_impact(self, project_id: str) -> dict[str, Any] | None:
        """The last source schema change found in a project, with what it reopened (spec 10.8 #17)."""
        from gaia.services.mapping.impact import latest

        return latest(self.g, project_id)

    def generate_code(self, project_id: str | None = None) -> str | None:
        return self.start_job("gaia-map-codegen", {"project": project_id} if project_id else None)

    def code_fixes(self, project_id: str) -> list[Row]:
        """Mappings Gaia changed because the generated code failed a check, waiting for approval."""
        from gaia.services.mapping.codegen import is_code_fix

        rows = self.g.store.select("gaia_mappings", {"project_id": project_id, "is_current": True})
        return [r for r in rows if is_code_fix(r)]

    def set_project_archived(self, project_id: str, archived: bool) -> int:
        from gaia.services.mapping.project import set_project_status

        if not self.can_create_mapping_project():
            raise self._deny(
                "archive_project", "engineer or admin", "engineers and admins archive mapping projects"
            )
        return set_project_status(self.g, project_id, "archived" if archived else None, self.actor.name)

    def project(self, project_id: str) -> Row:
        rows = self.g.store.select("gaia_map_projects", {"project_id": project_id})
        if not rows:
            raise KeyError(f"no mapping project {project_id}")
        return rows[0]

    def join_advice(self, row: Row) -> dict[str, Any]:
        """A join's choices in plain words with the rows each keeps, and the one Gaia recommends with its
        reason (D-198). A row filter on the joined table narrows it before the join, and the note says so."""
        from gaia.services.mapping.joins import advice

        right = str(row.get("right_asset") or "").lower()
        s = self.g.store
        filters = (
            s.select("gaia_map_filters", {"project_id": row.get("project_id"), "is_current": True})
            if row.get("project_id") and s.table_exists("gaia_map_filters")
            else []
        )
        return advice(
            row,
            narrowed_by=[
                str(f.get("description") or f.get("filter_sql") or "")
                for f in filters
                if str(f.get("asset_id") or "").lower() == right
                and f["status"] in (*WAITING, "approved")
                and not leaves_rows(f)
            ],
        )

    def fix_join(self, join_id: str) -> Row:
        """Gaia tries to fix a join that multiplies rows; the fixed join goes back for review (D-160)."""
        from gaia.services.mapping import affected
        from gaia.services.mapping.joinfix import fix_join
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny("fix_join", "engineer or admin", "Only engineers and admins can change a join.")
        row = items.get_current(self.g.store, "map_join", join_id)
        if row is None:
            raise KeyError(f"no join {join_id}")
        project = load_project(self.g, str(row["project_id"]))
        before = affected.plan_now(self.g, project) if affected.approved_over_rows(self.g, project) else None
        out = fix_join(self.g, project, join_id)
        affected.note_on_join(self.g, project, join_id, before)
        return out

    def revise_join(
        self,
        join_id: str,
        *,
        join_type: str | None = None,
        join_filter_sql: str | None = None,
        fix: str | None = None,
    ) -> Row:
        """Apply a fan-out fix, a join filter or a join type; the join is measured again and goes back for review."""
        from gaia.services.mapping import affected
        from gaia.services.mapping.joins import revise_join
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny(
                "revise_join", "engineer or admin", "Only engineers and admins can change a join."
            )
        row = items.get_current(self.g.store, "map_join", join_id)
        if row is None:
            raise KeyError(f"no join {join_id}")
        project = load_project(self.g, str(row["project_id"]))
        before = affected.plan_now(self.g, project) if affected.approved_over_rows(self.g, project) else None
        out = revise_join(
            self.g,
            project,
            join_id,
            self.actor.name,
            join_type=join_type,
            join_filter_sql=join_filter_sql,
            fix=fix,
        )
        affected.note_on_join(self.g, project, join_id, before)
        return out

    def open_conditions(self, project_id: str) -> list[dict[str, str]]:
        """What the purpose says about the rows and no filter or join answers yet (``words`` and ``why``)."""
        from gaia.services.mapping import conditions

        purpose = conditions.purpose_of(self.project(project_id))
        return conditions.read(self.g, project_id, purpose) if purpose else []

    def settle_condition(self, project_id: str, words: str, how: str = "fine") -> None:
        """A person answered such a line: a filter for it (``filter``), or it is fine without one."""
        from gaia.services.mapping import conditions

        if not self.can_run_jobs():
            raise self._deny(
                "settle_condition", "engineer or admin", "Only engineers and admins can settle this."
            )
        conditions.settle(self.g, project_id, words, how, self.actor.name)

    def tables_without_join(self, project_id: str) -> tuple[str, list[str]]:
        """(the main table, the source tables no join leads to from it). Nothing can be read from those."""
        from gaia.services.mapping.grain import branch_id
        from gaia.services.mapping.joins import current_joins, out_of_reach
        from gaia.services.mapping.project import load_project
        from gaia.services.mapping.propose import main_so_far
        from gaia.services.mapping.regroup import main_source
        from gaia.services.mapping.union import union_branches

        project = load_project(self.g, project_id)
        rows = self.g.store.select("gaia_mappings", {"project_id": project_id, "is_current": True})
        if len(project.sources) < 2 or not rows or union_branches(self.g, project):
            return "", []  # nothing is planned yet, or each system fills the table by itself
        branch = items.get_current(self.g.store, "map_branch", branch_id(project))
        main = main_source(self.g, project) if branch else main_so_far(self.g, project) or project.sources[0]
        return main, out_of_reach(list(project.sources), current_joins(self.g, project), main)

    def join_columns(self, asset_id: str) -> list[str]:
        from gaia.services.context import SchemaCache

        return list(SchemaCache(self.g).columns(asset_id) or {})

    def add_join(self, project_id: str, left: str, right: str, keys: list[tuple[str, str]]) -> Row:
        """A join a person describes by its columns: measured, then proposed for review."""
        from gaia.services.mapping.joins import add_join
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny("add_join", "engineer or admin", "Only engineers and admins can add a join.")
        return add_join(self.g, load_project(self.g, project_id), left, right, keys, self.actor.name)

    def add_up_first(self, mapping_id: str) -> dict[str, Any]:
        """Start the table that adds this column's value up, as Gaia recommends. One that was started before is opened
        instead of written over."""
        from gaia.services.mapping.filters import add_filter
        from gaia.services.mapping.project import load_project
        from gaia.services.mapping.summed import described, left_out

        row = self.review.get("mapping", mapping_id)
        project = load_project(self.g, str(row["project_id"]))
        name, text, asset = described(self.g, project, row)
        there = next((p for p in self.mapping_projects() if str(p["name"]).lower() == name.lower()), None)
        if there:
            return {"project_id": str(there["project_id"]), "name": str(there["name"]), "run_id": None}
        same_rows = left_out(self.g, project, asset)  # read first: nothing is made when this fails
        made = self.create_mapping_project(name, text, [asset])
        new = load_project(self.g, made["project_id"])
        for sql, words in same_rows:
            add_filter(self.g, new, asset, sql, words, self.actor.name, rows=True)
        return {**made, "filters": len(same_rows)}

    def add_row_filter(self, project_id: str, asset_id: str, filter_sql: str, description: str) -> Row:
        """A row filter typed by a person: measured on the source, then proposed for review."""
        from gaia.services.mapping.filters import add_filter
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny(
                "add_row_filter", "engineer or admin", "Only engineers and admins can add a row filter."
            )
        if not filter_sql.strip():
            raise ValueError("Enter the condition for the rows to keep.")
        project = load_project(self.g, project_id)
        return add_filter(self.g, project, asset_id, filter_sql, description, self.actor.name, rows=True)

    def set_no_match(self, filter_id: str, stay: bool) -> Row:
        """What a waiting filter on a joined table does with the main rows that have no match there."""
        from gaia.services.mapping.filters import set_no_match
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny(
                "set_no_match", "engineer or admin", "Only engineers and admins can change a row filter."
            )
        row = self.review.get("map_filter", filter_id)
        project = load_project(self.g, str(row["project_id"]))
        return set_no_match(self.g, project, row, stay, self.actor.name)

    def draft_row_filter(self, project_id: str, asset_id: str, words: str) -> Row:
        """A row filter from plain words: the model writes it, it's measured, then proposed (D-161)."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services.mapping.filters import filter_from_words
        from gaia.services.mapping.project import load_project

        if not self.can_run_jobs():
            raise self._deny(
                "draft_row_filter", "engineer or admin", "Only engineers and admins can add a row filter."
            )
        if not words.strip():
            raise ValueError("Enter which rows to leave out.")
        gateway = self.g.gateway(run_id=None, module="mapping")
        try:
            project = load_project(self.g, project_id)
            return filter_from_words(
                self.g, gateway, project, asset_id, words.strip(), self.actor.name, rows=True
            )
        except BudgetExceeded as e:
            raise ValueError("The AI budget for this month is used up. Write the SQL yourself.") from e
        except AIFailed as e:
            raise ValueError("The AI model didn't answer. Try again, or write the SQL yourself.") from e

    def approve_ref_values(
        self,
        ref_table_id: str,
        rows: list[dict[str, Any]],
        default_value: str | None,
        *,
        note: str | None = None,
        edits: Row | None = None,
        on_behalf: dict[str, str] | None = None,
    ) -> Row:
        """Save the words as they are on the page and approve those, in one step."""
        cur = items.get_current(self.g.store, "ref_table", ref_table_id)
        if cur is None:
            raise ValueError(f"No code list {ref_table_id}.")
        self.review._require(self.actor, cur, "ref_table", action="approve")
        self.save_ref_values(ref_table_id, rows, default_value)
        return self.approve("ref_table", ref_table_id, note=note, edits=edits, on_behalf=on_behalf)

    def save_ref_values(
        self, ref_table_id: str, rows: list[dict[str, Any]], default_value: str | None
    ) -> Row:
        """A person's edit of a reference table: a new version, reviewed before codegen uses it."""
        from gaia.services.mapping.refdata import save_values

        if not self.can_edit_rules():
            raise self._deny(
                "save_ref_values",
                "admin, engineer or owner",
                "Only admins, engineers and owners change a reference table.",
            )
        of = str((items.get_current(self.g.store, "ref_table", ref_table_id) or {}).get("source_asset") or "")
        if of and not self.roles(of) & {Role.ADMIN, Role.ENGINEER, Role.OWNER}:
            raise self._deny(
                "save_ref_values",
                f"admin, engineer or owner on {of}",
                f"This list comes from {of}, and your role doesn't cover that table.",
                "ref_table",
                ref_table_id,
            )
        return save_values(self.g.store, ref_table_id, rows, default_value, self.actor.name)

    # -- New mapping project (D-063) ---------------------------------------------------------------
    def can_create_mapping_project(self) -> bool:
        """The same roles that start Gaia's jobs: creating a project starts ``gaia-map-propose``."""
        return self.can_run_jobs()

    def mapping_sources(self) -> list[str]:
        """Tables a mapping project can use: discovered, in-scope assets."""
        return sorted(str(a["asset_id"]) for a in self.g.store.select("gaia_assets", {"in_scope": True}))

    def lists_in(self, asset_id: str) -> list[str]:
        """Each column of the table that holds a list, also inside another column: it can become rows (D-215)."""
        from gaia.services.mapping.listrows import lists_in

        rows = self.g.store.select("gaia_profiles", {"asset_id": asset_id})
        found = lists_in({str(r["column_name"]): str(r["data_type"] or "") for r in rows})
        return [".".join((asset_id, *path)) for path in found]

    def mapping_source_options(self) -> list[dict[str, Any]]:
        """Each discovered table with what helps choose it: its description from the catalog, its owner,
        size, how many of its columns have an approved meaning, and its latest quality score."""
        s = self.g.store
        scores: dict[str, float] = {}
        if s.table_exists("gaia_dq_scores"):
            for r in s.select("gaia_dq_scores", order_by="scored_at"):
                if r.get("overall") is not None:
                    scores[str(r["asset_id"])] = float(r["overall"])
        meanings = Counter(
            (str(r["asset_id"]), r["status"] in ("approved", "published"))
            for r in s.select("gaia_column_meanings", {"is_current": True})
        )
        built = self.built_by_gaia()
        out = []
        for a in s.select("gaia_assets", {"in_scope": True}, order_by="asset_id"):
            aid = str(a["asset_id"])
            done, todo = meanings[(aid, True)], meanings[(aid, False)]
            out.append(
                {
                    "asset_id": aid,
                    "business_name": str(a.get("table_comment") or "").strip(),
                    "owner": a.get("owner"),
                    "rows": a.get("row_count_est"),
                    "quality": scores.get(aid),
                    "meanings_ready": f"{done} of {done + todo}" if done + todo else None,
                    "built_by_gaia": aid.lower() in built,
                }
            )
        return sorted(out, key=lambda o: bool(o["built_by_gaia"]))  # the company's own tables first

    def built_by_gaia(self) -> set[str]:
        """The tables Gaia made itself (lower case): a new table seldom starts from one of them."""
        s = self.g.store
        out = {
            str(r["target_object"]).lower()
            for r in s.select("gaia_map_artifacts")
            if r.get("target_object") and r.get("published_at")
        }
        if s.table_exists("gaia_match_sets"):
            out |= {
                str(r["target_object"]).lower() for r in s.select("gaia_match_sets") if r.get("target_object")
            }
        return out

    def find_table(self, typed: str) -> str:
        """The table some typed text means: a full name as it is, or the one known table that has the text in its
        name. Raises ``ValueError`` when there is none, or more than one."""
        text = typed.strip()
        known = self.existing_tables()
        if text.count(".") == 2:
            return next((t for t in known if t.lower() == text.lower()), text)
        hits = [t for t in known if text.lower() in t.lower()]
        whole = [t for t in hits if t.lower().endswith(f".{text.lower()}")]
        hits = whole if len(whole) == 1 else hits
        if len(hits) == 1:
            return hits[0]
        if hits:
            more = f" and {len(hits) - 5} more" if len(hits) > 5 else ""
            raise ValueError(
                f"{len(hits)} tables have “{text}” in their name: {', '.join(hits[:5])}{more}. Choose one."
            )
        raise ValueError(
            f"No table has “{text}” in its name. Choose one from the list, or enter its full name, "
            "such as catalog.schema.table."
        )

    def matches_of(self, sources: list[str]) -> tuple[str, str] | None:
        """What Match records already matched across two or more of these tables, and the table that holds it, when
        it isn't one of them. Without it, a new table lists the same customer once for each system."""
        if len(sources) < 2 or not self.g.store.table_exists("gaia_match_sets"):
            return None
        from gaia.services.matching import sets

        picked = {a.lower() for a in sources}
        for row in sets.current(self.g):
            table = str(row.get("target_object") or "")
            if not row.get("written_at") or not table or table.lower() in picked:
                continue
            if len(picked & {s.asset.lower() for s in sets.plan_of(row).sources}) > 1:
                return str(row["name"]), table
        return None

    def suggest_targets(self, most: int = 3) -> list[dict[str, Any]]:
        """Tables Gaia could build that nobody described yet: one for each thing it found in several tables (D-268).
        ``name``, ``target``, ``one`` row, what it is ``for`` and its ``sources`` fill the form of a new project."""
        from gaia.domain.matching import one_of
        from gaia.services.matching import sets

        if not sets.installed(self.g):
            return []
        opts = {
            str(a["asset_id"]).lower(): str(a["asset_id"])
            for a in self.g.store.select("gaia_assets", {"in_scope": True})
        }
        have = {
            t.strip("'\"").rsplit(".", 1)[-1].lower()
            for p in self.mapping_projects()
            for t in re.findall(r"^target:\s*(\S+)", str(p.get("target_model_yaml") or ""), re.MULTILINE)
        }
        out = []
        for row in sets.current(self.g):
            plan = sets.plan_of(row)
            found = [opts[s.asset.lower()] for s in plan.sources if s.asset.lower() in opts]
            one = one_of(str(row["name"]))
            target = re.sub(r"[^a-z0-9]+", "_", one.lower()).strip("_")
            if row["status"] == "rejected" or len(found) < 2 or not target or target in have:
                continue
            table = str(row.get("target_object") or "").lower()
            if row.get("written_at") and table in opts and opts[table] not in found:
                found.append(opts[table])  # which records are the same is known already
            name, held = str(row["name"]), sorted({s.system for s in plan.sources})
            if sum(self._lists_once(s.asset, s.key) for s in plan.sources) < 2:
                continue  # the lines of orders and receipts name products; they don't list them
            systems = held[0] if len(held) == 1 else f"{', '.join(held[:-1])} and {held[-1]}"
            out.append(
                {
                    "name": name[:1].upper() + name[1:],
                    "target": target,
                    "one": f"One {one}",
                    "for": f"Every {one} once, from {systems}.",
                    "sources": found,
                }
            )
        return out[:most]

    def _lists_once(self, asset: str, key: Sequence[str]) -> bool:
        """The table is a list of the thing, more or less one row each, and not of what happened to it. By the counts
        of the last profile; a key of several columns, or no profile, isn't held against it."""
        from gaia.services.profiling import profile_from_rows

        prof = profile_from_rows(
            AssetRef.parse(asset), self.g.store.select("gaia_profiles", {"asset_id": asset})
        )
        got = [c for k in key if prof and (c := prof.column(k)) and c.row_count]
        return not got or max(c.distinct_count / c.row_count for c in got) >= 0.5

    def said_place(self, place: str | None, sources: Sequence[str]) -> str | None:
        """What a project keeps of its place: nothing when it is the setting's anyway."""
        usual = self.g.cfg.mapping.target_schema
        return None if place == usual == self.g.cfg.home(usual, sources) else place or None

    def project_schema(self, project_id: str) -> str:
        """The catalog and schema a saved project's table goes to."""
        from gaia.services.mapping.project import load_project
        from gaia.services.mapping.target import target_schema

        return target_schema(self.g, load_project(self.g, project_id))

    def built_elsewhere(self, project_id: str, place: str) -> list[str]:
        """Tables the project built that would stay as they are if its table went to ``place``."""
        from gaia.services.mapping.target import left_behind

        return left_behind(self.g, project_id, place)

    def target_location(self, target: str, sources: Sequence[str] = (), chosen: str | None = None) -> str:
        """Where the approved code will create the target: ``chosen`` (catalog.schema), or the setting, beside the
        sources when the setting is among other data (D-264). Raises ValueError, saying exactly what to set, when
        neither says."""
        schema = (chosen or "").strip()
        if schema and not (schema.count(".") == 1 and all(schema.split("."))):
            raise ValueError("Enter the location as catalog.schema, for example main.curated.")
        schema = schema or self.g.cfg.home((self.g.cfg.mapping.target_schema or "").strip(), sources)
        if not schema:
            raise ValueError(
                "No location is set for mapped tables. An admin sets the target schema in Settings → "
                "Modules → Mapping → Write mapped tables to (catalog.schema, for example "
                "main.gaia_targets)."
            )
        return f"{schema}.{target}" if target else f"{schema}.<target name>"

    def import_target_yaml(self, table: str) -> str:
        """The target model of an existing table (its columns, types, comments and primary key). Reads the
        table's description only."""
        from gaia.services.mapping.target import import_target

        if not self.can_create_mapping_project():
            raise self._deny(
                "create_mapping_project", "engineer or admin", "engineers and admins create mapping projects"
            )
        table = self.find_table(table)
        by = self._filled_by(table)
        keys = []
        if by is not None:
            from gaia.services.mapping.project import load_project

            keys = [c.name for c in load_project(self.g, str(by["project_id"])).model.business_keys]
        return import_target(self.g, table, known_key=keys)

    last_draft_call_id: str | None = None  # the AI call behind the last target draft (D-132)
    last_draft_notes: Sequence[str] = ()  # what counting the data changed in it, in words

    def create_mapping_project(
        self, name: str, target_yaml: str, sources: list[str], *, ai_call_id: str | None = None
    ) -> dict[str, Any]:
        """Create (or update) a mapping project the way ``gaia map-create`` does, then start
        ``gaia-map-propose`` for it. Writes Gaia state only: nothing is created in the customer's schemas
        until generated code is approved."""
        from gaia.services.mapping.project import create_project
        from gaia.ui.target_form import check_target

        if not self.can_create_mapping_project():
            raise self._deny(
                "create_mapping_project", "engineer or admin", "engineers and admins create mapping projects"
            )
        if not name.strip():
            raise ValueError("Enter a name for the project.")
        check = check_target(target_yaml)
        if not check.ok:
            raise ValueError(" ".join(i.message for i in check.errors))
        assert check.model is not None
        if not check.model.existing_table:
            # blocks creation until there is a place
            self.target_location(check.model.target, sources, check.model.target_schema)
        if not sources:
            raise ValueError("Choose at least one source table.")
        try:
            p = create_project(
                self.g, name.strip(), target_yaml, sources, self.actor.name, ai_call_id=ai_call_id
            )
        except ValueError as e:
            if "not a discovered asset" in str(e):
                bad = str(e).split("source ", 1)[-1].split(" is not", 1)[0]
                raise ValueError(
                    f"{bad} isn't a table Gaia has found. Choose tables from the list, or add its schema to "
                    "the scope and run Find and describe tables first."
                ) from e
            raise
        run_id = self.propose_project(p.project_id, again=True)  # an earlier run may not know it
        return {"project_id": p.project_id, "name": p.name, "run_id": run_id}

    def mapping_waiting(self, project_id: str) -> int:
        """Everything of a project that waits for a decision, as the steps count it."""
        mp, jn, _ = self._mapping_counts(project_id)
        return (
            mp["waiting"]
            + jn["waiting"]
            + self.mapping_choices_waiting(project_id)
            + self.code_lists_waiting(project_id)
        )

    def name_from_sources(self, sources: list[str]) -> dict[str, str]:
        """A first name, table name and purpose for a table made from these tables, by the form's own field names."""
        from gaia.domain.matching import one_of

        if not sources:
            return {"np_name": "", "np_target": "", "np_desc": "", "np_goal": ""}
        said = {}
        for a in sources:
            row = items.get_current(self.g.store, "table_meaning", a) or {}
            name = str(row.get("business_name") or "") if row.get("status") != "rejected" else ""
            said[a] = name or a.rsplit(".", 1)[-1].replace("_", " ")
        main = said[sources[0]].strip()
        one, rest = one_of(main), [said[a] for a in sources[1:]]
        base = re.sub(r"[^a-z0-9]+", "_", main.lower()).strip("_") or "new_table"
        base = f"t_{base}" if base[0].isdigit() else base
        taken = {str(p["name"]).lower() for p in self.mapping_projects()}
        title = main[:1].upper() + main[1:]
        name, n = title, 2
        while name.lower() in taken:
            name, n = f"{title} {n}", n + 1
        target = base if name == title else f"{base}_{n - 1}"
        thing = one if one.isupper() else one[:1].lower() + one[1:]
        froms = [main, *rest]
        source = froms[0] if not rest else f"{', '.join(froms[:-1])} and {froms[-1]}"
        return {
            "np_name": name,
            "np_target": target,
            "np_desc": f"One row for each {thing}.",
            "np_goal": f"Every {thing}, from {source}.",
        }

    def existing_tables(self) -> list[str]:
        """Tables an existing-table project can load into: those Gaia reads, and those it built."""
        built = {
            str(r["target_object"])
            for r in self.g.store.select("gaia_map_artifacts", {"is_current": True})
            if r.get("target_object") and r["status"] == "published"
        }
        return sorted(set(self.mapping_sources()) | built, key=str.lower)

    def _filled_by(self, table: str) -> Row | None:
        """The open project whose built code fills this table."""
        open_ = {str(p["project_id"]): p for p in self.mapping_projects() if p.get("status") != "archived"}
        return next(
            (
                open_[str(r["project_id"])]
                for r in self.g.store.select("gaia_map_artifacts", {"is_current": True})
                if str(r.get("target_object") or "").lower() == table.lower()
                and r["status"] == "published"
                and str(r["project_id"]) in open_
            ),
            None,
        )

    def fills_table(self, table: str, project_id: str = "") -> Row | None:
        """The other open project that fills this table already, to go to."""
        by = self._filled_by(table)
        return by if by is not None and str(by["project_id"]) != project_id else None

    def about_existing(self, table: str) -> list[str]:
        """What to know before loading into this table: another project may fill it already."""
        by = self._filled_by(table)
        return (
            [
                (
                    f"The project {by['name']} already fills {table}. To change it, open that project "
                    "instead. Two projects that load the same table overwrite each other's rows."
                )
            ]
            if by
            else []
        )

    def name_taken(self, place: str, project_id: str = "") -> str | None:
        """A warning when a table with the new table's name is there and this project didn't build it. Asks the
        engine once for each name."""
        from gaia.services.mapping.target import not_ours

        if (by := self._filled_by(place)) is not None and str(by["project_id"]) != project_id:
            return f"{place} exists: the project {by['name']} built it. Give this table another name."
        known = cast(
            dict[tuple[str, str], tuple[float, str | None]], self.g.extras.setdefault("names_taken", {})
        )
        at, said = known.get((place, project_id), (0.0, None))
        if time.time() - at > 60:
            try:
                said = not_ours(self.g, place, "table", project_id or "new")
            except Exception:  # what the app can't look up, the check of the code finds
                said = None
            known[(place, project_id)] = (time.time(), said)
        return f"{said}." if said else None

    def blank_required(self, project_id: str) -> list[str]:
        """Required columns that the last check of the code found empty: not the key, which has to be filled."""
        art = next(iter(self.mapping_workbench(project_id)["artifacts"]), None)
        report = _loads((art or {}).get("validation_report_json"), {}) or {}
        nulls = ((report.get("checks") or {}).get("required_not_null") or {}).get("nulls") or {}
        required = {
            str(c["target_column"])
            for c in self.g.store.select("gaia_map_target_columns", {"project_id": project_id})
            if c.get("required") and not c.get("is_business_key")
        }
        return [c for c in nulls if c in required]

    def key_gap(self, project_id: str) -> Any:
        """The part that is missing from what identifies a row (``keygap.Gap``), as the last proposal counted it."""
        from gaia.services.mapping import keygap
        from gaia.services.mapping.project import load_project

        return keygap.waiting_gap(self.g, load_project(self.g, project_id))

    def key_shares(self, project_id: str, keys: tuple[str, ...]) -> str:
        """What is wrong with these columns as the key of a saved project, from its source: several rows share a value.
        "" when each row has its own, or when Gaia hasn't mapped all of them yet."""
        from gaia.services.mapping import grain, keygap
        from gaia.services.mapping.project import load_project

        if not project_id or not keys or not self.g.store.table_exists("gaia_map_branches"):
            return ""
        project = load_project(self.g, project_id)
        row = items.get_current(self.g.store, "map_branch", grain.branch_id(project))
        if row is None or {k.lower() for k in keys} == {c.name.lower() for c in project.model.business_keys}:
            return ""  # the saved key was looked at when the mappings were proposed
        asset = str(row["driving_asset"])
        held = {k.lower(): v for k, v in keygap._filled_from(self.g, project, asset).items()}
        cols = [held[k.lower()] for k in keys if k.lower() in held]
        if len(cols) != len(keys):
            return ""

        def look() -> str:
            if (gap := keygap.find(self.g, asset, cols)) is not None:
                own = {v.lower(): k for k, v in held.items()}
                more = " and ".join(own.get(c.lower(), c) for c in gap.missing)
                return (
                    f"{' and '.join(keys)} doesn't tell the rows apart: {gap.rows:,} rows of "
                    f"{AssetRef.parse(asset).table} share {gap.distinct:,} values. Gaia recommends that {more} identifies "
                    "a row too."
                )
            rows, distinct = grain.key_repeats(self.g, asset, cols)
            if not grain.coarser(rows, distinct):
                return ""
            return (
                f"{rows:,} rows of {AssetRef.parse(asset).table} share {distinct:,} values of {' and '.join(keys)}. "
                "The new table gets one row for each value, so every other column has to be added up or picked."
            )

        try:
            said: str = self._kept_a_while(("key_shares", asset, *cols), look)
        except Exception as e:  # saving proposes the mappings again, which counts it too
            log.warning("couldn't count the key of %s: %s", project_id, scrub_error(e))
            return ""
        return said

    def key_card(self, project_id: str) -> str:
        """The waiting card that asks what ``key_gap`` found and that this person may answer: its id, or ""."""
        from gaia.services.mapping.grain import branch_id
        from gaia.services.mapping.project import load_project

        if self.key_gap(project_id) is None:
            return ""
        bid = branch_id(load_project(self.g, project_id))
        row = items.get_current(self.g.store, "map_branch", bid) or {}
        may = row.get("status") in WAITING and self.review.may(self.actor, row, "map_branch", "approve")
        return bid if may else ""

    def fix_target(self, project_id: str, *, key: bool = False, optional: Sequence[str] = ()) -> str | None:
        """Accept what Gaia recommends for the table itself: the missing part joins the key, or columns that are blank
        in the source are no longer required. Saves a new version of the project, and proposes or writes the code
        again. Returns the run."""
        from gaia.services.mapping import keygap
        from gaia.services.mapping.project import create_project, load_project

        if not self.can_create_mapping_project():
            raise self._deny(
                "create_mapping_project", "engineer or admin", "engineers and admins change a mapping's table"
            )
        p = load_project(self.g, project_id)
        gap = keygap.waiting_gap(self.g, p) if key else None
        if key and gap is None:
            raise ValueError("What identifies a row was already changed. Reload the page to see it.")
        if gap and (card := self.key_card(project_id)):  # one question: its card is answered with it
            self.review.approve("map_branch", card, self.actor)
        create_project(
            self.g, p.name, keygap.changed_target(self.g, p, gap, optional), p.sources, self.actor.name
        )
        if gap:
            return self.propose_project(project_id, again=True)
        return self.start_job("gaia-map-codegen", {"project": project_id}, again=True)

    def propose_project(self, project_id: str, *, again: bool = False) -> str | None:
        """Start ``gaia-map-propose`` for one project and remember the run on the project's audit trail."""
        run_id = self.start_job("gaia-map-propose", {"project": project_id}, again=again)
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="map_project",
            entity_id=project_id,
            action="propose_requested",
            after={"run_id": run_id, "job": "gaia-map-propose"},
        )
        return run_id

    def propose_status(self, project_id: str) -> dict[str, Any]:
        """The latest propose run for a project: ``not_started``, ``not_deployed``, ``queued``, ``running``,
        ``done`` or ``failed`` (with the error). The platform's run state comes first; Gaia's own run
        record fills in the error text and covers the local adapter."""
        s = self.g.store
        asks = s.select(
            "gaia_audit_log",
            {"entity_type": "map_project", "entity_id": project_id, "action": "propose_requested"},
            order_by="event_at DESC",
            limit=1,
        )
        if not asks:
            return {"state": "not_started"}
        ask = asks[0]
        run_id = (_loads(ask.get("after_json"), {}) or {}).get("run_id")
        if not run_id:
            return {
                "state": "not_deployed",
                "detail": "The gaia-map-propose job isn't deployed, or the app isn't allowed to run it. "
                "Deploy the Mapping bundle (platforms/databricks/mapping) with app_principal set.",
            }
        out: dict[str, Any] = {"state": "queued", "run_id": run_id, "requested_at": ask["event_at"]}
        run_status = getattr(self.g.runtime, "run_status", None)
        platform = run_status(run_id) if callable(run_status) else None
        if platform:
            out.update(platform)
        after = [
            r
            for r in s.select("gaia_runs", {"job": "gaia-map-propose"}, order_by="started_at DESC", limit=5)
            if str(r.get("started_at") or "") >= str(ask["event_at"])[:19]
        ]
        if after:
            first = after[-1]  # the earliest Gaia run since the request
            if first["status"] in ("failed", "cancelled"):
                out["state"] = "failed"
                out["detail"] = str(first.get("error") or out.get("detail") or "")[-1500:]
            elif not platform:
                out["state"] = {"running": "running", "succeeded": "done"}.get(str(first["status"]), "queued")
            # a run goes on with the other parts and projects when one part fails, and ends well
            name = f"{self.project(project_id)['name']}: "
            got = _loads(first.get("stats_json"), {})
            said = (got.get("errors") or []) if isinstance(got, dict) else []
            out["problems"] = [str(x).removeprefix(name) for x in said if str(x).startswith(name)]
        return out

    def project_proposals(self, project_id: str) -> list[Row]:
        """The project's current mappings and joins, as they land."""
        w = self.mapping_workbench(project_id)
        return [*w["mappings"], *w["joins"]]

    # -- KPI library -------------------------------------------------------------------------------
    def kpi_library(self) -> dict[str, Any]:
        s = self.g.store
        kpis = s.select("gaia_kpis", {"is_current": True}, order_by="name")
        in_use = self.kpis_in_use(kpis)
        return {
            "kpis": kpis,
            "in_use": in_use,
            "turned_down": s.select("gaia_kpi_candidates", {"is_current": True, "status": "rejected"}),
            "candidates": [
                *s.select("gaia_kpi_candidates", {"is_current": True, "status": ["proposed", "needs_owner"]}),
                *self.unfinished_candidates(kpis),
            ],
            "publications": s.select("gaia_kpi_publications", order_by="published_at DESC"),
            "publishing": self.kpi_publishing(kpis, in_use),
        }

    def kpis_in_use(self, kpis: list[Row]) -> list[Row]:
        """The certified version of each KPI whose change is waiting for review: it stays the one in use until
        someone decides (D-198), so the library keeps listing it. ``change_by`` is who changed it, where a
        person did."""
        out: list[Row] = []
        for k in kpis:
            if k["status"] not in WAITING:
                continue
            base = items.standing_version(self.g.store, "kpi", k)
            if base is None:
                continue
            by = str(k.get("proposed_by") or "")
            out.append(
                {
                    **base,
                    "change_waiting": True,
                    "change_by": by.removeprefix("user:") if by.startswith("user:") else "",
                }
            )
        return out

    def unfinished_candidates(self, kpis: list[Row] | None = None) -> list[Row]:
        """Candidates approved without a version being certified, so no KPI came of them (D-065)."""
        if kpis is None:
            kpis = self.g.store.select("gaia_kpis", {"is_current": True})
        made = {  # any version: a KPI later rewritten by hand still came from its candidate
            str(k.get("proposed_by") or "").removeprefix("candidate:")
            for k in [*kpis, *self.g.store.select("gaia_kpis", {"is_current": False})]
        }
        rows = self.g.store.select("gaia_kpi_candidates", {"is_current": True, "status": "approved"})
        return [{**r, "unfinished": True} for r in rows if r["candidate_id"] not in made]

    def kpi_publishing(
        self, kpis: list[Row] | None = None, in_use: list[Row] | None = None
    ) -> dict[str, Any]:
        """Where each certified KPI stands on its way to the catalog. ``in_use``: versions kept while a change to
        them waits (``kpis_in_use``); a published one stays in its metric view."""
        from gaia.services.semantics.kpifix import repairable, stored_fix

        if kpis is None:
            kpis = self.g.store.select("gaia_kpis", {"is_current": True})
        approved = [k for k in kpis if k["status"] == "approved"]
        try:
            from gaia.services.semantics.metricview import NotPublishable, view_refs

            refs = view_refs(self.g, {str(k["source_asset"]) for k in kpis})
            views = {source: v.asset_id for source, v in refs.items()}
            blocked = ""
        except NotPublishable:
            views, blocked = (
                {},
                (
                    "No location is set for publishing KPIs. An admin sets the metric view schema in "
                    "Settings → Modules → KPIs → Publish metric views to (catalog.schema, for example "
                    "main.gaia_metrics)."
                ),
            )
        return {
            "waiting": [k for k in approved if not k.get("publish_error")],
            "failed": [
                {
                    **k,
                    "reason": publish_reason(str(k["publish_error"])),
                    "dims": self.kpi_dims(k),
                    "fix": stored_fix(k),
                    "repairable": repairable(k),
                }
                for k in approved
                if k.get("publish_error")
            ],
            "published": [k for k in [*kpis, *(in_use or [])] if k["status"] == "published"],
            "views": views,
            "blocked": blocked,
            "mode": self.g.cfg.publish.mode,
        }

    def _publish_line(self, kpi: dict[str, int]) -> str:
        failed = len(self.kpi_publishing()["failed"]) if kpi["approved"] else 0
        parts = [
            *([f"{failed} couldn't publish"] if failed else []),
            *([f"{kpi['approved'] - failed} waiting"] if kpi["approved"] - failed else []),
            f"{kpi['published']} published",
        ]
        return " · ".join(parts)

    def kpi_dims(self, k: Row) -> list[str]:
        """The KPI's breakdown columns, as Databricks will build them."""
        from gaia.services.semantics.decide import clean_dimensions

        stored = items.loads(k.get("dimensions_json"), []) or []
        return [d["expr"] for d in clean_dimensions(self.g, str(k["source_asset"]), stored)]

    def column_names(self, asset: str) -> dict[str, str]:
        """Column, in lower case -> what people call it, for a table's columns that have a name."""
        rows = self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        return {
            str(r["column_name"]).lower(): str(r["business_name"])
            for r in rows
            if r.get("business_name") and r["status"] not in ("rejected", "retired")
        }

    def kpi_columns(self, asset: str) -> dict[str, str]:
        """Column -> label ("Order Date (C_O_D)") for picking dimensions."""
        from gaia.services.semantics.sql import measure_columns

        names = {
            str(r["column_name"]).lower(): str(r.get("business_name") or "")
            for r in self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        }
        return {
            c: f"{names[c.lower()]} ({c})" if names.get(c.lower()) else c
            for c in sorted(measure_columns(self.g, asset))
        }

    def find_kpi_fix(self, kpi_id: str) -> Row:
        """Gaia looks for a calculation that publishes and gives the same number; the owner approves it (D-164)."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services.semantics.kpifix import repairable, try_fix

        row = items.get_current(self.g.store, "kpi", kpi_id)
        if row is None:
            raise KeyError(f"no KPI {kpi_id}")
        if not self.can_define_kpi(str(row["source_asset"])):
            raise self._deny(
                "find_kpi_fix",
                "owner, engineer or admin",
                "Only the KPI's owner, engineers and admins can ask Gaia to fix it.",
            )
        if not repairable(row):
            raise ValueError("this KPI has no failed calculation to fix; refresh the page")
        try:
            return try_fix(self.g, self.g.gateway(run_id=None, module="semantics"), row)
        except BudgetExceeded as e:
            raise ValueError("The AI budget for this month is used up. Change the calculation below.") from e
        except AIFailed as e:
            raise ValueError("The AI model didn't answer. Try again, or change the calculation below.") from e

    def accept_kpi_fix(self, kpi_id: str, note: str = "") -> Row:
        """The owner approves Gaia's fix; it's certified as a new version and published again."""
        from gaia.services.semantics.kpifix import accept_fix

        return accept_fix(self.g, self.review, kpi_id, self.actor, note)

    def fix_kpi(
        self,
        kpi_id: str,
        expression_sql: str,
        dimensions: list[str],
        definition: str,
        note: str = "",
        unit: str | None = None,
        name: str | None = None,
    ) -> Row:
        from gaia.services.semantics.decide import fix_kpi

        row = fix_kpi(
            self.g,
            self.review,
            kpi_id,
            self.actor,
            expression_sql=expression_sql,
            dimensions=dimensions,
            definition=definition,
            note=note,
            unit=unit,
            name=name,
        )
        return self._own_formula_too(row, note)

    def withdraw_kpi(self, kpi_id: str, reason: str) -> Row:
        from gaia.services.semantics.decide import withdraw_kpi

        with audit_context.bind(reason=(reason or "").strip() or None):
            return withdraw_kpi(self.g, self.review, kpi_id, self.actor, reason)

    def can_define_kpi(self, asset: str | None = None) -> bool:
        return bool(self.roles(asset) & {Role.ADMIN, Role.ENGINEER, Role.OWNER})

    def kpi_tables(self) -> list[str]:
        """Tables this person may add a KPI to."""
        return [a for a in self.assets() if self.can_define_kpi(a)]

    def suggest_kpis(self, limit: int = 6) -> list[dict[str, str]]:
        """KPIs to start from when no report or query uses one yet: the amounts, rates and yes/no columns of the
        tables this person may add to, from what the columns mean (D-269). A suggestion only fills in the form."""
        from gaia.domain.unfamiliar import words as name_words_of

        may = {a.lower(): a for a in self.kpi_tables()}
        taken = {
            " ".join(name_words_of(str(k.get("name") or k.get("kpi_name") or "")))
            for t in ("gaia_kpis", "gaia_kpi_candidates")
            if self.g.store.table_exists(t)
            for k in self.g.store.select(t, {"is_current": True})
        }
        rows = {
            str(a["asset_id"]).lower(): int(a.get("row_count_est") or 0)
            for a in self.g.store.select("gaia_assets")
        }
        from gaia.services.semantics.today import same_as_official

        official = self._official_kpis()
        order = {"amount": 0, "flag": 1, "percentage": 2}
        found: list[tuple[int, int, str, dict[str, str]]] = []
        for c in self.g.store.select("gaia_column_meanings", {"is_current": True}):
            asset, kind = str(c["asset_id"]).lower(), str(c.get("semantic_type") or "")
            if asset not in may or kind not in order or c["status"] == "rejected":
                continue
            word = str(c.get("business_name") or c["column_name"])
            if (
                TECHNICAL & set(name_words_of(f"{word} {c['column_name']}"))
                or str(c["column_name"])[0] == "_"
            ):
                continue  # how a row was loaded or marked, not how the business does
            # a price or a rate of one thing means nothing added up
            if kind == "amount" and not {"price", "rate", "per", "average", "avg", "unit"} & set(
                name_words_of(f"{word} {c['column_name']}")
            ):
                name = word if word.lower().startswith("total") else f"Total {word}"
                words = f"Add up {c['column_name']} over every row."
            elif kind == "flag":
                if not self._yes_or_no(may[asset], str(c["column_name"])):
                    continue  # two words such as Open and Closed: "the share that is yes" can't be worked out
                plain = re.sub(r"^(?:is|has)\s+|\s+(?:flag|indicator)$", "", word.strip(), flags=re.I) or word
                name, words = (
                    plain if plain.lower().endswith(("rate", "share")) else f"{plain} Rate",
                    f"The share of rows where {c['column_name']} is yes, of the rows that say.",
                )
            else:
                name = word if word.lower().startswith(("average", "avg")) else f"Average {word}"
                words = f"The average of {c['column_name']} over every row."
            if same_as_official(name, may[asset], official):
                continue  # a second number for something that has an official one
            found.append(
                (order[kind], -rows.get(asset, 0), name, {"name": name, "asset": may[asset], "words": words})
            )
        out: list[dict[str, str]] = []
        for *_, name, x in sorted(found, key=lambda f: f[:3]):
            key = " ".join(name_words_of(name))
            if key not in taken:
                taken.add(key)
                out.append(x)
        # every kind has its turn, so a list of amounts doesn't push out the only rate
        kinds: dict[str, list[dict[str, str]]] = {}
        for x in out:
            kinds.setdefault(x["words"].split(" ")[0] + x["words"].split(" ")[1], []).append(x)
        mixed = [x for some in itertools.zip_longest(*kinds.values()) for x in some if x]
        return mixed[:limit]

    def _official_kpis(self) -> list[Row]:
        if not self.g.store.table_exists("gaia_kpis"):
            return []
        live = ("approved", "published", "drifted")
        return self.g.store.select("gaia_kpis", {"is_current": True, "status": list(live)})

    def _certified_under_a_change(self) -> list[Row]:
        """The official version of each KPI with a change that waits: still the one in use."""
        if not self.g.store.table_exists("gaia_kpis"):
            return []
        return self.kpis_in_use(self.g.store.select("gaia_kpis", {"is_current": True}))

    def kpis_about(self, text: str, tables: Collection[str] = (), limit: int = 3) -> list[Row]:
        """The official KPIs that a question is about, the nearest first: by the words they share. A KPI on one of the
        question's own tables wins over an equal one elsewhere."""
        from gaia.services.intent.interpret import content_words

        said, mine = content_words(text), {t.lower() for t in tables}
        found = []
        for k in self._official_kpis():
            if k.get("publish_error"):
                continue
            name = said & content_words(str(k["name"]))
            words = said & content_words(str(k.get("business_definition") or ""))
            if name or words:
                near = str(k["source_asset"]).lower() in mine
                found.append((-3 * len(name) - len(words - name) - near, str(k["name"]), k))
        found.sort(key=lambda x: x[:2])
        return [k for score, _, k in found if score <= min(-2, found[0][0] / 2)][:limit]

    def kpi_like(self, name: str, asset: str, sql: str = "") -> Row | None:
        """The official KPI of this table that a new one called ``name`` would be a second version of."""
        from gaia.services.semantics.today import same_as_official

        return same_as_official(name, asset, self._official_kpis(), sql) if name.strip() else None

    def kpi_counts(self, asset: str, sql: str) -> list[str]:
        """Which rows of the table a formula counts and which it leaves out, a sentence each."""
        from gaia.services.semantics import counted
        from gaia.services.semantics.sql import check_measure

        if not sql.strip():
            return []
        may = not self.read_only() and self.can_view_values(asset)

        def read() -> list[str]:
            return counted.says(
                self.g, asset, check_measure(self.g, asset, sql), self.column_names(asset), count=may
            )

        try:
            return cast(list[str], self._kept_a_while(("kpi_counts", asset, sql, may), read))
        except Exception as e:  # half typed
            log.info("rows of a formula not counted: %s", scrub_error(e, 200))
            return []

    def kpi_beside(
        self, name: str, asset: str, sql: str, drafts: Sequence[Row] = (), kpi_id: str = ""
    ) -> str:
        """That another KPI of the table is about the same thing and counts differently, or "". ``drafts``: what this
        person drafted earlier and didn't add."""
        from gaia.services.semantics import counted

        if not name.strip() or not sql.strip():
            return ""
        first = ["published", "approved", "proposed", "needs_owner", "retired", "rejected"]
        rows = [
            k
            for k in self.g.store.select("gaia_kpis", {"source_asset": asset, "is_current": True})
            if k["status"] in first and k["kpi_id"] != kpi_id
        ]
        rows.sort(key=lambda k: first.index(str(k["status"])))
        found = counted.beside(name, asset, sql, [*rows, *drafts], self.column_names(asset))
        return found[1] if found else ""

    def kpi_words(self, asset: str, sql: str) -> str:
        """The formula as a sentence, to offer as its meaning. Nothing when it can't be said without SQL."""
        from gaia.services.semantics.words import formula_words, is_plain

        try:
            sql = sql.strip()
            return (
                f"{formula_words(sql, self.column_names(asset))}."
                if sql and is_plain({"expression": sql})
                else ""
            )
        except Exception:  # half typed
            return ""

    def _yes_or_no(self, asset: str, column: str) -> bool:
        """Whether a column called a flag really says yes or no, by its type or by the values it has."""
        from gaia.services.profiling import profile_from_rows

        rows = self.g.store.select("gaia_profiles", {"asset_id": asset})
        prof = profile_from_rows(AssetRef.parse(asset), rows)
        p = prof.column(column) if prof else None
        if p is None:
            return False
        top = {str(v.value).strip().lower() for v in p.top_values if v.value not in (None, "")}
        return p.data_type.lower().startswith("bool") or (bool(top) and top <= YES_NO)

    def kpi_fit(self, text: str, asset: str | None = None) -> dict[str, Any]:
        """Which table a KPI described like this belongs to, before anything is calculated. ``tables``: the ones that
        fit, the likeliest first, each with the words it ``has``; Gaia recommends the first and names the others.
        ``missing``: what the text asks for that ``asset`` has nothing about and the likeliest table has."""
        from gaia.domain.unfamiliar import words as name_words_of

        def stems(s: str) -> set[str]:
            return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in name_words_of(s)}  # fmt: skip

        order = list(dict.fromkeys(name_words_of(text)))
        said = stems(text) - {next(iter(stems(w)), w) for w in CALCULATING}
        columns: dict[str, set[str]] = {}
        for c in self.g.store.select("gaia_column_meanings", {"is_current": True}):
            if c["status"] != "rejected":
                columns.setdefault(str(c["asset_id"]).lower(), set()).update(
                    stems(f"{c['column_name']} {c.get('business_name') or ''}")
                )
        size = {
            str(a["asset_id"]): int(a.get("row_count_est") or 0) for a in self.g.store.select("gaia_assets")
        }
        named = self.table_names()
        tables = self.kpi_tables()
        about = {
            a: (
                said & columns.get(a.lower(), set()),
                said & stems(f"{a.rsplit('.', 1)[-1]} {named.get(a, '')}"),
            )
            for a in tables
        }
        # a word that few tables have says more about where the KPI belongs than one that most of them have
        tells = {
            w: math.log(1 + len(tables) / n)
            for w in said
            if (n := sum(w in held | by_name for held, by_name in about.values()))
        }
        found = []
        for a, (held, by_name) in about.items():
            if held or by_name:
                fits = 2 * sum(tells[w] for w in sorted(held)) + sum(tells[w] for w in sorted(by_name))
                found.append((-round(fits, 6), -len(held | by_name), -size.get(a, 0), a, held | by_name))
        found.sort(key=lambda x: x[:4])
        has = {a: h for *_, a, h in found}

        def spoken(stemmed: set[str]) -> list[str]:
            """Each word once: "load" and "loads" are one."""
            said_: dict[str, str] = {}
            for w in order:
                for x in stems(w) & stemmed:
                    said_.setdefault(x, w)
            return list(said_.values())

        best = found[0][3] if found else None
        missing: list[str] = []
        if asset and best and best != asset and len(has[best]) > len(has.get(asset, set())):
            missing = spoken(has[best] - has.get(asset, set()))
        near = [a for a in has if best and len(has[a]) >= max(1, len(has[best]) - 1)]
        return {"tables": [{"asset": a, "has": spoken(has[a])} for a in near[:4]], "missing": missing}

    def rule_table_for(self, text: str) -> dict[str, Any]:
        """The table a sentence about a rule is about (None when it isn't clear), and why in words."""
        from gaia.services.made_tables import made_tables
        from gaia.services.quality.which_table import find

        made = made_tables(self.g)
        meanings = self.g.store.select("gaia_column_meanings", {"is_current": True})
        rules = [
            (str(r["asset_id"]), rule_words.said(r))
            for r in self.g.store.select("gaia_dq_rules", {"is_current": True})
            if r["status"] in (*WAITING, *DONE)
        ]
        got = find(
            text, self.assets(), meanings, {*made.built, *made.own}, names=self.table_names(), rules=rules
        )

        def said(tables: list[str]) -> str:
            some = [x.split(".", 1)[-1] for x in tables[:2]] + (
                [f"{len(tables) - 2} more"] if len(tables) > 2 else []
            )
            return ", ".join(some[:-1]) + (" and " if len(some) > 1 else "") + some[-1]

        if got.table is None:
            if got.others:
                return {
                    "table": None,
                    "why": f"Your description fits {said(got.others)} equally well. Choose the correct one.",
                }
            return {
                "table": None,
                "why": "No table has columns that match your description. Choose the table.",
            }
        has = " and ".join(
            [", ".join(got.columns[:-1]), got.columns[-1]] if len(got.columns) > 1 else got.columns
        )
        why = f"it has {has}" if has and not got.named else "its name is in your description"
        if got.rule and not got.named:
            why = f"it has a rule that says nearly the same: {got.rule.rstrip('.')}"
        near = f" It fits {said(got.others)} nearly as well." if got.others else ""
        return {"table": got.table, "why": f"Selected because {why}.{near}"}

    def draft_kpi(self, name: str, asset: str, words: str, *, elsewhere: bool = True) -> dict[str, Any]:
        """A KPI's calculation from plain words, for the form; it is saved only when the person adds it (D-178).
        ``asset`` in the answer is the table it is on: when the one asked for can't answer it, Gaia tries the others
        that fit, unless the person wants this one (``elsewhere``)."""
        from gaia.llm.gateway import AIFailed, BudgetExceeded
        from gaia.services.semantics.draft import NotOnThisTable, kpi_from_words

        if not self.can_define_kpi(asset):
            raise self._deny(
                "draft_kpi",
                "engineer or owner",
                f"you need the engineer or owner role on {asset} to add a KPI to it",
            )
        if not words.strip():
            raise ValueError("Enter how it is calculated.")

        def on(table: str) -> dict[str, Any]:
            got = kpi_from_words(
                self.g,
                self.g.gateway(run_id=None, module="semantics"),
                table,
                name.strip(),
                words.strip()[:500],
                show_value=self.can_view_values(table),
            )
            got["copies"] = self.kpi_copies(table, got["expression_sql"], name.strip(), got["unit"])
            return {**got, "asset": table}

        try:
            try:
                return on(asset)
            except NotOnThisTable as no:
                fit = self.kpi_fit(f"{name} {words}")["tables"] if elsewhere else []
                others = [str(x["asset"]) for x in fit if x["asset"] != asset]
                for table in others:
                    try:
                        return on(table)
                    except ValueError:  # it can't answer it either
                        continue
                if not others:
                    raise
                called = self.table_names()
                looked = [called.get(a) or a.split(".", 1)[-1] for a in others]
                also = " and ".join([", ".join(looked[:-1]), looked[-1]] if len(looked) > 1 else looked)
                raise NotOnThisTable(f"{no} Gaia also tried {also}, which can't answer it either.") from no
        except BudgetExceeded as e:
            raise ValueError(
                "The AI budget for this month is used up. Write the calculation yourself."
            ) from e
        except AIFailed as e:
            raise ValueError(
                "The AI model didn't answer. Try again, or write the calculation yourself."
            ) from e

    def kpi_value(self, asset: str, sql: str) -> float | None:
        """What a formula someone wrote comes to today, so they can check it before they add it. Saves nothing."""
        from gaia.services.semantics.draft import value_today
        from gaia.services.semantics.sql import check_measure, not_a_number

        if not self.can_define_kpi(asset) or not self.can_view_values(asset):
            raise self._deny(
                "kpi_value", access.VALUES_REQUIRED, f"The result can't be shown: the values of {asset} are hidden."
            )  # fmt: skip
        sql = check_measure(self.g, asset, sql)
        if why := not_a_number(self.g, asset, sql):
            raise ValueError(why)
        return value_today(self.g, asset, sql)

    def kpi_change(self, kpi_id: str, sql: str, unit: str | None = None) -> tuple[str, str]:
        """What a KPI comes to today, and what it would with this formula, in words: (now, then). Saves nothing."""
        from gaia.services.semantics.decide import unit_after
        from gaia.services.semantics.sql import check_measure

        row = self.review.get("kpi", kpi_id)
        sql = check_measure(self.g, str(row["source_asset"]), sql)
        new = {**row, "expression_sql": sql, "unit": None, **unit_after(self.g, row, sql, unit)}
        return self._kpi_today(row), self._kpi_today(new)

    def undo_kpi_change(self, kpi_id: str, saved: int) -> Row:
        """Put back what a KPI was before this person saved version ``saved`` of it, as a new version."""
        row = self.review.get("kpi", kpi_id)
        if int(row["version"]) != saved or str(row.get("reviewer")) != self.actor.name:
            raise ValueError("This KPI has changed since, so it can't be undone here. Open it to change it.")
        hist = items.history(self.g.store, "kpi", kpi_id)
        old = next(
            (
                h
                for h in sorted(hist, key=lambda h: -int(h["version"]))
                if int(h["version"]) < saved and h["status"] in ("approved", "published", "superseded")
            ),
            None,
        )
        if old is None:
            raise ValueError("There is no earlier version of this KPI to put back.")
        from gaia.services.semantics.decide import fix_kpi

        note = f"put back version {old['version']}"
        row = fix_kpi(
            self.g,
            self.review,
            kpi_id,
            self.actor,
            expression_sql=str(old["expression_sql"]),
            dimensions=[
                d.get("expr", d) if isinstance(d, dict) else d
                for d in items.loads(old["dimensions_json"], []) or []
            ],
            definition=str(old.get("business_definition") or ""),
            note=note,
            name=str(old["name"]),
            back=old,
        )
        return self._own_formula_too(row, note)

    def define_kpi(
        self,
        name: str,
        source_asset: str,
        expression_sql: str,
        definition: str,
        dimensions: list[str],
        *,
        by_gaia: bool = False,
        unit: str | None = None,
    ) -> Row:
        """``by_gaia``: the formula is the one Gaia wrote from this person's words, unchanged."""
        from gaia.services.semantics.decide import define_kpi

        if not self.can_define_kpi(source_asset):
            raise self._deny(
                "define_kpi",
                "engineer or owner",
                f"you need the engineer or owner role on {source_asset} to add a KPI to it",
            )
        return define_kpi(
            self.g,
            self.review,
            self.actor,
            name=name,
            source_asset=source_asset,
            expression_sql=expression_sql,
            definition=definition,
            dimensions=dimensions,
            by_gaia=by_gaia,
            unit=unit,
        )

    def certify(
        self,
        candidate_id: str,
        choices: list[Any],
        note: str | None = None,
        on_behalf: dict[str, str] | None = None,
    ) -> list[Row]:
        from gaia.services.semantics.decide import certify

        ob = _on_behalf(on_behalf)
        rows = certify(self.g, self.review, candidate_id, self.actor, choices, note=note, on_behalf=ob)
        return [self._own_formula_too(r, note, ob) for r in rows]

    # -- the one-page brief for a KPI with several versions (D-207) -----------------------------------
    def _candidate(self, candidate_id: str) -> Row:
        cand = items.get_current(self.g.store, "kpi_candidate", candidate_id)
        if cand is None:
            raise KeyError(f"no KPI candidate {candidate_id}")
        return cand

    def kpi_numbers(self, candidate_id: str) -> dict[str, Any]:
        """Every version's result, worked out now on the whole table. For ``kpi_brief``, which decides what of it
        this person is shown."""
        from gaia.services.semantics import brief

        cand = self._candidate(candidate_id)
        self._require_kpi_values(cand)
        return brief.work_out(self.g, cand)

    def _require_kpi_values(self, cand: Row) -> None:
        asset = str(cand["source_asset"])
        if not self.can_view_values(asset):
            raise self._deny(
                "view_values",
                access.VALUES_REQUIRED,
                f"The results on {asset} are hidden. Only {access.WHO_SEES} can see them.",
                entity_type="kpi_candidate",
                entity_id=str(cand["candidate_id"]),
            )

    def kpi_brief(self, candidate_id: str, numbers: dict[str, Any] | None = None) -> dict[str, Any]:
        """What the brief says to this person. ``numbers``: from ``kpi_numbers``; left out when the versions have
        changed since, or when this person may not see values. A result that shows a private column's values is
        said as a percentage only. Seeing results is logged like any view of values."""
        from gaia.services import masking_window
        from gaia.services.semantics import brief

        cand = self._candidate(candidate_id)
        asset = str(cand["source_asset"])
        variants = [
            v for v in self.item("kpi_candidate", candidate_id).get("variants") or [] if v.get("variant_id")
        ]
        names = {
            str(r["column_name"]).lower(): str(r["business_name"])
            for r in self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
            if r.get("business_name")
        }
        if numbers is not None and (
            numbers.get("candidate_id") != candidate_id or numbers.get("version") != cand.get("version")
        ):
            numbers = None
        hidden: list[str] = []
        why_none = None
        if not self.can_view_values(asset):
            numbers = None
            why_none = f"The results are hidden. Only {access.WHO_SEES} can see them."
        if numbers is not None:
            mask = masking_window.refresh(self.g)
            sens = Sensitivity(self.g, describe=False)
            shown: dict[str, Shown] = {}
            for v in brief.shown_versions(variants, cand.get("recommended_variant")):
                if str(v["variant_id"]) not in numbers["all"]:
                    continue
                cols = brief.value_columns(str(v.get("expression") or ""))
                if cols is None:  # can't tell what it reads: treated as private
                    shown["(formula)"] = Shown("(formula)", masked=mask.on, sensitive=True)
                for c in cols or ():
                    private = self._display_verdict(sens, asset, c).sensitive
                    shown[c] = Shown(c, masked=private and mask.on, sensitive=private)
            hidden = sorted(names.get(c.lower(), c) for c, x in shown.items() if x.masked)
            try:
                access_log.record_view(
                    self.g.store,
                    self.actor,
                    purpose="kpi_results",
                    entity_type="kpi_candidate",
                    entity_id=candidate_id,
                    entity_version=int(cand["version"]),
                    asset_id=asset,
                    shown=list(shown.values()),
                    row_count=len(numbers["all"]),
                    masking_on=mask.on,
                    masking_off_id=None if mask.on else mask.masking_off_id,
                )
            except AccessLogUnavailable:
                numbers, hidden, why_none = None, [], VALUES_UNLOGGED
        return brief.build(cand, variants, names, numbers, hidden_columns=hidden, no_numbers=why_none)

    def download_kpi_brief(
        self, candidate_id: str, numbers: dict[str, Any] | None = None, when: str = ""
    ) -> bytes:
        """The brief as one page to send or print, with what this person may see in it."""
        from gaia.services.semantics import brief

        b = self.kpi_brief(candidate_id, numbers)
        cand = self._candidate(candidate_id)
        return self._export(
            what="kpi_brief",
            fmt="html",
            file_name=brief.file_name(b),
            content=brief.to_html(b, when if b["has_values"] else ""),
            items_=[{"type": "kpi_candidate", "id": candidate_id, "version": cand.get("version")}],
            includes_values=bool(b["has_values"]),
        )

    def approval_exceptions(self, limit: int = 500) -> list[dict[str, Any]]:
        """Flagged approvals and blocked same-person attempts (D-134). Admins only."""
        from gaia.services import separation

        if not self.is_admin():
            raise self._deny("approval_exceptions", "admin", "only admins see the approval exceptions")
        return separation.exceptions(self.g.store, limit=limit)

    # -- Guided flows (D-062) ------------------------------------------------------------------------
    def last_run(self, job: str) -> Row | None:
        rows = self.g.store.select("gaia_runs", {"job": job}, order_by="started_at DESC", limit=1)
        return rows[0] if rows else None

    def last_finished(self, job: str) -> Row | None:
        """The job's last run that did its work. One that found its module off, or setup unfinished, ends well
        too, but it checked nothing: it only says why it was skipped (D-228)."""
        rows = self.g.store.select(
            "gaia_runs", {"job": job, "status": "succeeded"}, order_by="started_at DESC", limit=20
        )

        def skipped(r: Row) -> bool:
            got = _loads(r.get("stats_json"), {})
            return isinstance(got, dict) and isinstance(got.get("skipped"), str)

        return next((r for r in rows if not skipped(r)), None)

    def last_stats(self, job: str) -> dict[str, Any]:
        """What the job's last finished run counted; empty when it never finished one."""
        last = self.last_finished(job)
        got = _loads(last.get("stats_json"), {}) if last else {}
        return got if isinstance(got, dict) else {}

    def in_catalog(self, item_type: str = "column_meaning") -> dict[str, list[Row]]:
        """Approved items on their way to the catalog, the ones in it (newest first), and the ones refused."""
        t = ITEM_TYPES[item_type]
        rows = self.g.store.select(t.table, {"is_current": True, "status": ["approved", "published"]})
        done = [r for r in rows if r["status"] == "published"]
        return {
            "published": sorted(done, key=lambda r: str(r.get("published_at") or ""), reverse=True),
            "waiting": [r for r in rows if r["status"] == "approved" and not r.get("publish_error")],
            "failed": [r for r in rows if r["status"] == "approved" and r.get("publish_error")],
        }

    def to_catalog(self) -> dict[str, list[tuple[str, Row]]]:
        """Everything Meanings writes to the catalog, by stage, as (item type, row): what its Publish step counts."""
        by = {t: self.in_catalog(t) for t in ("column_meaning", "table_description", "table_key")}
        if not self.g.cfg.descriptions.write_to_catalog:
            by["table_description"]["waiting"] = []  # they stay in Gaia, so nothing is on its way
        return {
            part: [(t, r) for t in by for r in by[t][part]] for part in ("waiting", "published", "failed")
        }

    def outside_changes(self) -> list[Row]:
        """Descriptions, keys and KPIs somebody changed outside Gaia that still wait for an answer."""
        s = self.g.store
        if not s.table_exists("gaia_drift_events"):
            return []
        out = []
        for ev in s.select("gaia_drift_events", {"status": "open"}, order_by="detected_at DESC"):
            t = ITEM_TYPES.get(str(ev["entity_type"]))
            row = items.get_current(s, str(ev["entity_type"]), str(ev["entity_id"])) if t else None
            if row is not None and row["status"] in WAITING:
                out.append({**ev, "row": row})
        return out

    def _checked_when(self, job: str) -> str:
        """ "Checked today", or the day of the last run, as the reader's own day."""
        from gaia.ui.job_status import clock

        run = self.last_finished(job) or self.last_run(job) or {}
        at = canonical_time(run.get("ended_at") or run.get("started_at"))
        try:
            return f"Checked {clock(datetime.fromisoformat(str(at))).split(',')[0]}" if at else "Checked"
        except ValueError:
            return "Checked"

    def item_counts(self, item_type: str) -> dict[str, int]:
        """Current items of one type by stage: waiting for a person, approved, published, rejected."""
        t = ITEM_TYPES[item_type]
        if not self.g.store.table_exists(t.table):
            return {"total": 0, "waiting": 0, "approved": 0, "published": 0, "rejected": 0, "high": 0}
        rows = self.g.store.select(t.table, {"is_current": True})
        by = Counter(str(r.get("status")) for r in rows)
        thr = self.g.cfg.review.bulk_approve_min_confidence
        doubted = self._doubted_ids(rows) if item_type == "column_meaning" else set()
        high = sum(
            1 for r in rows if approvable_together(item_type, r, thr) and str(r[t.id_col]) not in doubted
        )
        return {
            "total": len(rows),
            "waiting": by["proposed"] + by["needs_owner"],
            "approved": by["approved"],
            "published": by["published"],
            "rejected": by["rejected"],
            "high": high,
        }

    def _sure(self, queue: list[Row], thr: float) -> list[Row]:
        """The rows of the review queue that "Approve all" takes."""
        sure = [r for r in queue if approvable_together(str(r["item_type"]), r, thr)]
        ids = [str(r["item_id"]) for r in sure if r["item_type"] == "column_meaning"]
        if not ids:
            return sure
        full = self.g.store.select("gaia_column_meanings", {"meaning_id": ids, "is_current": True})
        doubted = self._doubted_ids(full)
        return [r for r in sure if str(r["item_id"]) not in doubted]

    def _doubted_ids(self, meanings: list[Row]) -> set[str]:
        """Column meanings a second model didn't agree with. Gaia isn't sure about those, so no count of what it is
        sure about has them."""
        from gaia.services import second_opinion

        rows = second_opinion.attach(
            self.g.store,
            [{**r, "item_type": "column_meaning"} for r in meanings if r.get("status") == "proposed"],
        )
        return {
            str(r["meaning_id"])
            for r in rows
            if (r.get("second_opinion") or {}).get("verdict") in ("disagree", "unsure")
        }

    def waiting_counts(self) -> dict[str, int]:
        """How many items wait for a person, by the screen that shows them; "Review queue" has them all."""
        s = self.g.store
        if not s.table_exists(items.QUEUE_VIEW):
            return {}
        rows = s.select(items.QUEUE_VIEW)
        if not self.can_run_jobs():
            rows = self._asking_me(rows)
        own = {"business_rule": "Business rules", "match_set": "Match records"}
        by = Counter(own.get(str(r["item_type"])) or MODULE_SCREEN[r["module"]] for r in rows)
        return {"Review queue": len(rows), **{k: n for k, n in by.items() if n}}

    def waiting_in(self, module: str) -> int:
        """How many drafts of ``module`` wait for a person: they leave To review while it is turned off."""
        s = self.g.store
        return len(s.select(items.QUEUE_VIEW, {"module": module})) if s.table_exists(items.QUEUE_VIEW) else 0

    def ask_help(
        self, question: str, page: str = "", step: str = "", earlier: list[tuple[str, str]] | None = None
    ) -> Any:
        """Answer a question about Gaia from its written help (D-282). Anyone who can open Gaia may ask."""
        from gaia.services import help as help_svc
        from gaia.ui.screens import _guide

        role = ", ".join(sorted(r.value for r in self.roles())) or "viewer"
        with audit_context.bind(self.audit_context(audit_context.new_id())):
            return help_svc.ask(
                self.g, question, page=page, step=step, role=role, earlier=earlier, guide=_guide()
            )

    def help_admins(self) -> list[str]:
        """Whom to ask when the help has no answer: up to three admins of all of Gaia, never the person asking."""
        if self.is_admin():
            return []
        rows = [
            *({"role": r.role, "scope": r.scope, "principal": r.principal} for r in self.g.cfg.roles),
            *self.g.store.select("gaia_roles"),
        ]
        names = {
            str(r["principal"])
            for r in rows
            if str(r["role"]) == "admin" and r.get("scope") in (None, "", "*")
        }
        return sorted(names)[:3]

    def search_index(self) -> list[Any]:
        """Names the search in the top bar can find. An auditor sees the audit log only."""
        from gaia.services.search import build

        return [] if self.read_only() else build(self.g.store)

    def waiting(
        self,
        item_types: list[str],
        asset_like: str | None = None,
        mine: bool = False,
        *,
        role: str | None = None,
        min_confidence: float | None = None,
        below: float | None = None,
        assets: set[str] | None = None,
    ) -> list[Row]:
        """Items waiting for this user, most confident first, with every field of the proposal."""
        q = [
            r
            for r in self.queue(
                asset_like=asset_like,
                mine=mine,
                role=role,
                min_confidence=min_confidence,
                below=below,
                assets=assets,
            )
            if r["item_type"] in item_types
        ]
        out: list[Row] = []
        wanted: dict[str, tuple[str, Row]] = {}  # item type -> its table, and which rows
        for item_type in item_types:
            if ids := [r["item_id"] for r in q if r["item_type"] == item_type]:
                t = ITEM_TYPES[item_type]
                wanted[item_type] = t.table, {t.id_col: ids, "is_current": True}
        snapshot.together(self.g.store, [snapshot.read(*w) for w in wanted.values()])
        for item_type, (table, where) in wanted.items():
            id_col = ITEM_TYPES[item_type].id_col
            full = {r[id_col]: r for r in self.g.store.select(table, where)}
            for r in q:
                if r["item_type"] == item_type and r["item_id"] in full:
                    out.append({**full[r["item_id"]], **r})
        assets = {str(r.get("asset_id")) for r in out if r.get("asset_id")}
        if assets:
            approved = {
                "asset_id": sorted(assets),
                "is_current": True,
                "status": ["approved", "published"],
            }
            also = [snapshot.read(t, approved) for t in ("gaia_column_meanings", "gaia_table_meanings")]
            if checked := sorted({str(r["asset_id"]) for r in out if r["item_type"] == "column_meaning"}):
                where = {"item_type": "column_meaning", "asset_id": checked}
                also.append(snapshot.read("gaia_second_opinions", where, order_by="checked_at"))
            snapshot.together(self.g.store, also)
        names = self.approved_names(assets)
        tables = self.table_names(assets)
        for r in out:
            if r.get("column_name"):
                r["column_label"] = names.get((str(r.get("asset_id")), str(r["column_name"]).lower()))
            if r.get("asset_id"):
                r["table_label"] = tables.get(str(r["asset_id"]))
            if r["item_type"] == "map_filter":
                r["only_blanks"] = self._only_blanks(r)
        if "column_meaning" in item_types:
            from gaia.services import second_opinion

            second_opinion.attach(self.g.store, out)
        return sorted(out, key=lambda r: -float(r.get("confidence") or 0))

    def approved_names(self, asset_ids: set[str]) -> dict[tuple[str, str], str]:
        """(asset_id, column) -> approved business name."""
        if not asset_ids:
            return {}
        rows = self.g.store.select(
            "gaia_column_meanings",
            {"asset_id": sorted(asset_ids), "is_current": True, "status": ["approved", "published"]},
        )
        return {
            (str(r["asset_id"]), str(r["column_name"]).lower()): str(r["business_name"])
            for r in rows
            if r.get("business_name")
        }

    def table_names(self, asset_ids: set[str] | None = None) -> dict[str, str]:
        """asset_id -> approved table business name (D-101)."""
        if not self.g.store.table_exists("gaia_table_meanings"):
            return {}
        where: dict[str, Any] = {"is_current": True, "status": ["approved", "published"]}
        if asset_ids is not None:
            if not asset_ids:
                return {}
            where["asset_id"] = sorted(asset_ids)
        return {
            str(r["asset_id"]): str(r["business_name"])
            for r in self.g.store.select("gaia_table_meanings", where)
            if r.get("business_name")
        }

    def tables_called(self, asset_id: str, name: str) -> tuple[list[str], str]:
        """The other tables that have this name, and the name with what tells this one apart."""
        from gaia.services.meanings import distinct_name, same_name

        others = same_name(self.g, asset_id, name)
        return others, distinct_name(asset_id, name.strip(), others)

    def approve_confident(
        self,
        item_type: str,
        asset_like: str | None = None,
        assets: set[str] | None = None,
        progress: Any = None,
    ) -> Any:
        """Approve every waiting item of a type at or above the bulk-approve confidence (engineers).
        With ``assets`` (the focus lens), only the items shown are touched (D-095)."""
        thr = self.g.cfg.review.bulk_approve_min_confidence
        ids = [
            r["item_id"]
            for r in self.waiting([item_type], asset_like, assets=assets)
            if approvable_together(item_type, r, thr)
        ]
        return self.bulk_approve(item_type, ids, progress=progress)

    def code_changes(self, project: str) -> dict[str, Any] | None:
        """What approving the newest code changes in the table, in words, compared with the code that built it last:
        a draft in between that nobody approved doesn't count. None when nothing was built yet, or nothing waits."""
        from gaia.services.mapping import sqlchange

        s = self.g.store
        art = next(
            (
                a
                for a in s.select("gaia_map_artifacts", {"project_id": project, "is_current": True})
                if a["status"] in (*WAITING, "approved")
            ),
            None,
        )
        if art is None:
            return None
        built = [
            r
            for r in s.select("gaia_map_artifacts", {"artifact_id": art["artifact_id"]})
            if r.get("published_at") and int(r["version"]) < int(art["version"])
        ]
        if not built:
            return None
        was = max(built, key=lambda r: int(r["version"]))
        a, b = (
            str((_loads(r.get("validation_report_json"), {}) or {}).get("select_sql") or "")
            for r in (was, art)
        )
        if not a or not b:
            return None
        said = [*sqlchange.columns(a, b), *sqlchange.in_words(a, b)]
        if str(was["target_object"]) != str(art["target_object"]):
            said.insert(0, f"it goes to {art['target_object']}, and no longer to {was['target_object']}")
        return {"version": int(was["version"]), "at": was["published_at"], "said": said}

    def built_before(self, project: str) -> bool:
        """The table is there already, so new code replaces it."""
        return self._built_before(project)

    def _built_before(self, project: str) -> bool:
        """An earlier version of the project's code made its table, whatever the newest version waits for."""
        rows = self.g.store.select("gaia_map_artifacts", {"project_id": project, "is_current": False})
        return any(r.get("published_at") for r in rows)

    def _mapping_counts(self, project: str) -> list[dict[str, int]]:
        """``item_counts`` of mappings, joins and code for one mapping project."""
        out = []
        for t in ("mapping", "map_join", "map_artifact"):
            rows = self.g.store.select(ITEM_TYPES[t].table, {"project_id": project, "is_current": True})
            rows = [r for r in rows if r["status"] != "superseded"]
            if t == "mapping":  # one of a column that left the table is no longer part of it
                cols = self.g.store.select("gaia_map_target_columns", {"project_id": project})
                names = {str(c["target_column"]).lower() for c in cols}
                rows = [r for r in rows if str(r["target_column"]).lower() in names]
            n = Counter(str(r["status"]) for r in rows)
            out.append(
                {
                    "total": len(rows),
                    "waiting": n["proposed"] + n["needs_owner"],
                    "approved": n["approved"],
                    "published": n["published"],
                }
            )
        return out

    def mapping_choices_waiting(self, project: str | None = None) -> int:
        """The choices about a new table's rows that wait for someone: the roll-up, the row filters, which table it
        starts from and which system wins. Its code can't be written without them (D-222)."""
        archived = {str(p["project_id"]) for p in self.mapping_projects() if p.get("status") == "archived"}
        n = 0
        for t in ("map_branch", "map_filter", "map_aggregation", "map_precedence"):
            table = ITEM_TYPES[t].table
            if self.g.store.table_exists(table):
                n += sum(
                    r["status"] in ("proposed", "needs_owner")
                    and str(r["project_id"]) not in archived
                    and project in (None, r["project_id"])
                    for r in self.g.store.select(table, {"is_current": True})  # as Home reads it anyway
                )
        return n

    def code_lists_waiting(self, project: str) -> int:
        """The code lists of this project's own tables, as its review step lists them (D-260)."""
        sources = _loads(self.project(project).get("sources_json"), []) or []
        where = {"is_current": True, "status": ["proposed", "needs_owner"]}
        return sum(r.get("source_asset") in sources for r in self.g.store.select("gaia_ref_tables", where))

    def mapping_waiting_elsewhere(self, project: str) -> int:
        """Mappings and joins waiting in the other open projects."""
        ids = {
            str(p["project_id"])
            for p in self.mapping_projects()
            if p["project_id"] != project and p.get("status") != "archived"
        }
        return sum(
            str(r["project_id"]) in ids
            for t in ("mapping", "map_join", "map_branch", "map_filter", "map_aggregation", "map_precedence")
            for r in self.g.store.select(
                ITEM_TYPES[t].table, {"is_current": True, "status": ["proposed", "needs_owner"]}
            )
        ) + sum(self.code_lists_waiting(p) for p in ids)

    def steps(self, module: str, project: str | None = None) -> list[Step]:
        s = self.g.store

        def not_yet(job: str) -> str:
            """Under a step whose job has no result: nothing asked for it, or it is on its way."""
            asked = {"project": project} if module == "mapping" and project else None
            if asked:  # another project's run says nothing about this one
                now = self.job_state(job, asked)
                if now.busy:
                    return "Queued" if now.waits else "Running"
                return "Didn't finish" if now.state == job_state.FAILED else "Not run yet"
            going = {r["state"] for r in job_state.active(self.g) or [] if r["job"] == job}
            if going:
                return "Running" if "running" in going else "Queued"
            return "Didn't finish" if self.job_state(job, asked).state == job_state.FAILED else "Not run yet"

        def none_yet(job: str) -> str:
            """Under a review step without drafts: there may be some in a minute."""
            on = not_yet(job)
            return (
                "Nothing to review yet"
                if on in ("Not run yet", "Didn't finish")
                else "Drafts are being prepared"
            )

        def ran(job: str) -> bool:
            r = self.last_run(job)
            return bool(r and r["status"] == "succeeded" and self.last_finished(job))

        if module == "core":
            assets = len(s.select("gaia_assets", {"in_scope": True}))
            c = self.item_counts("column_meaning")
            stage = self.to_catalog()
            live, ready, stuck = (len(stage[x]) for x in ("published", "waiting", "failed"))
            drift = len(self.outside_changes())  # what the step's page lists, so the two agree
            open_ = sum(
                self.item_counts(t)["waiting"]
                for t in ("column_meaning", "table_meaning", "table_description", "table_key")
            )
            return [
                Step(
                    "scope",
                    "Choose tables",
                    assets > 0 or bool(self.g.cfg.scope.include),
                    f"Gaia reads {_n(assets, 'table')}"
                    if assets or not self.g.cfg.scope.include
                    else "Chosen, not read yet",
                ),
                Step(
                    "find",
                    "Find and describe",
                    c["total"] > 0,
                    f"{c['total']:,} columns described" if c["total"] else not_yet("gaia-core-discover"),
                ),
                Step(
                    "review",
                    "Review meanings",
                    c["total"] > 0 and open_ == 0,
                    f"{open_:,} waiting, {c['approved'] + c['published']:,} columns approved"
                    if c["total"]
                    else none_yet("gaia-core-discover"),
                ),
                Step(
                    "publish",
                    "Publish to the catalog",
                    live > 0 and not ready and not stuck,
                    f"{live} published"
                    + (f", {ready} ready" if ready else "")
                    + (f", {stuck} couldn't publish" if stuck else ""),
                ),
                Step(
                    "sync",
                    "Keep in sync",
                    # open only while somebody has to choose: a check that hasn't run yet asks nothing of anyone
                    live > 0 and drift == 0,
                    f"{drift} changed outside Gaia"
                    if drift
                    else ""
                    if ran("gaia-core-drift")
                    else "Checked automatically",
                ),
            ]
        if module == "quality":
            c = self.item_counts("dq_rule")
            q = self.quality()
            failing = len(self._left_to_fix(q["results"]))
            open_inc = sum(1 for i in q["incidents"] if i["status"] in ("open", "acknowledged"))
            checked = bool(q["results"])
            ran_ids = {str(r["rule_id"]) for r in q["results"]}
            drafts = len(self.corrections_waiting())
            unrun = sum(
                1
                for r in s.select("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]})
                if str(r["rule_id"]) not in ran_ids and r.get("reviewed_at")
            )
            return [
                Step(
                    "draft",
                    "Draft rules",
                    c["total"] > 0,
                    f"{_n(c['total'], 'rule')} drafted" if c["total"] else not_yet("gaia-dq-draft"),
                ),
                Step(
                    "review",
                    "Review rules",
                    c["total"] > 0 and c["waiting"] == 0,
                    f"{c['waiting']:,} waiting, {c['approved'] + c['published']:,} approved"
                    if c["total"]
                    else none_yet("gaia-dq-draft"),
                ),
                Step(
                    "run",
                    "Run checks",
                    checked and not unrun,
                    f"{_n(unrun, 'rule')} not checked yet"
                    if checked and unrun
                    else self._checked_when("gaia-dq-run")
                    if checked
                    else not_yet("gaia-dq-run"),
                ),
                Step(
                    "fix",
                    "Fix what fails",
                    checked and failing == 0 and open_inc == 0,
                    ", ".join(
                        [
                            f"{_n(failing, 'rule')} failing",
                            *([_n(open_inc, "problem")] if open_inc else []),
                            *([f"{_n(drafts, 'correction')} to decide"] if drafts else []),
                        ]
                    )
                    if checked
                    else "Nothing checked yet",
                ),
            ]
        if module == "mapping":

            def proposed_none() -> str:
                """Under the step whose run ended without one mapping for this table."""
                said = not_yet("gaia-map-propose")
                if project and said == "Not run yet" and self.propose_status(project).get("problems"):
                    return "Couldn't finish"
                return said

            projects = len(self.mapping_projects())
            mp, jn, art = (
                self._mapping_counts(project)
                if project
                else [self.item_counts(t) for t in ("mapping", "map_join", "map_artifact")]
            )
            cols = len(s.select("gaia_map_target_columns", {"project_id": project})) if project else 0
            waiting = mp["waiting"] + jn["waiting"] + self.mapping_choices_waiting(project)
            waiting += (
                self.code_lists_waiting(project) if project else self.item_counts("ref_table")["waiting"]
            )
            failed = bool(project) and any(
                r["status"] in ("proposed", "needs_owner") and r.get("validation_status") == "failed"
                for r in s.select("gaia_map_artifacts", {"project_id": project, "is_current": True})
            )
            proposing = project is not None and self.job_state("gaia-map-propose", {"project": project}).busy
            old = bool(project) and self.code_behind(str(project))
            stopped = bool(art["approved"]) and any(
                self.build_stopped(r)
                for r in s.select(
                    "gaia_map_artifacts",
                    {
                        "is_current": True,
                        "status": "approved",
                        **({"project_id": project} if project else {}),
                    },
                )
            )
            going = "not built yet" if stopped else "being built"
            built = f"{art['published']} built" + (f", {art['approved']} {going}" if art["approved"] else "")
            if project and not art["published"] and self._built_before(project):
                built = "Built. New code " + (
                    f"is {going}" if art["approved"] else "waits" if art["waiting"] else "was sent back"
                )
            return [
                Step(
                    "project",
                    "Describe the table",
                    projects > 0,
                    _n(cols, "column") if project else _n(projects, "project") if projects else "Not started",
                ),
                Step(
                    "propose",
                    "Propose mappings",
                    mp["total"] > 0 and not proposing,
                    f"{_n(mp['total'], 'mapping')}, {_n(jn['total'], 'join')}"
                    if mp["total"] and not proposing
                    else proposed_none(),
                ),
                Step(
                    "review",
                    "Review mappings",
                    mp["total"] > 0 and waiting == 0 and not proposing,
                    f"{waiting} waiting" if mp["total"] and not proposing else none_yet("gaia-map-propose"),
                ),
                Step(
                    "code",
                    "Generate code",
                    art["total"] > 0 and not old and not failed,
                    "Out of date"
                    if old
                    else "A check failed"
                    if failed
                    else _n(art["total"], "table")
                    if art["total"]
                    # its code isn't written before the last decision, whatever run is going
                    else "Not run yet"
                    if waiting
                    else not_yet("gaia-map-codegen"),
                ),
                Step(
                    "build", "Approve and build", art["total"] > 0 and art["waiting"] == 0 and not old, built
                ),
            ]
        if module == "pipelines":
            pls = self.pipelines()
            art = self.item_counts("pipeline_artifact")
            exp = self.item_counts("pipeline_expectation")
            waiting = art["waiting"] + exp["waiting"] + self.item_counts("pipeline")["waiting"]
            asked = {"is_current": True, "status": ["proposed", "needs_owner"]}
            unsure = s.select("gaia_pipeline_sources", asked) if pls else []
            # one of a pipeline that is gone is on no page, so nobody could confirm it
            unsure = [r for r in unsure if r["pipeline_id"] in {p["pipeline_id"] for p in pls}]
            sources, at = len(unsure), {r["pipeline_id"] for r in unsure}
            where = (
                f" in {len(at)} pipelines"
                if len(at) > 1
                else f" in {next(area_name(p) for p in pls if p['pipeline_id'] in at)}"
                if at and len(pls) > 1
                else ""
            )
            from gaia.services.pipelines.release import deployed

            refs = {p["pipeline_id"]: deployed(self.g, p["pipeline_id"]) for p in pls}
            # deployed there, and the run that tests it is over and went well
            arts = {
                str(a["pipeline_id"]): a
                for a in s.select("gaia_pipeline_artifacts", {"is_current": True})
                if s.table_exists("gaia_pipeline_artifacts")
            }
            in_dev = sum(
                1
                for p, r in refs.items()
                if "dev" in r
                and r["dev"].code_hash == (arts.get(p) or {}).get("code_hash")
                and (
                    (items.loads((arts.get(p) or {}).get("validation_report_json"), {}) or {}).get(
                        "first_run"
                    )
                    or {}
                ).get("state")
                == "COMPLETED"
            )
            released = sum(
                1
                for p in pls
                if "prod" in refs[p["pipeline_id"]]
                or s.select("gaia_pipeline_deployments", {"pipeline_id": p["pipeline_id"], "env": "prod"})
            )
            # a test in dev is a run too, and there is nothing to watch before a release (it had a tick)
            runs = (
                len(s.select("gaia_pipeline_runs", {"env": "prod"}, limit=1))
                if s.table_exists("gaia_pipeline_runs")
                else 0
            )
            return [
                Step(
                    "build",
                    "Draft pipelines",
                    bool(pls) and not sources,
                    (f"{_n(sources, 'source')} to confirm{where}" if sources else _n(len(pls), "pipeline"))
                    if pls
                    else not_yet("gaia-pipe-draft"),
                ),
                Step(
                    "review",
                    "Review code",
                    bool(pls) and waiting == 0 and art["approved"] + art["published"] > 0,
                    f"{waiting} waiting" if pls else none_yet("gaia-pipe-draft"),
                ),
                Step(
                    "dev",
                    "Test in dev",
                    bool(pls) and in_dev == len(pls),
                    f"{in_dev} of {len(pls)} tested" if pls else "Nothing to test yet",
                ),
                Step(
                    "release",
                    "Release",
                    bool(pls) and released == len(pls),
                    f"{released} released",
                ),
                Step(
                    "watch",
                    "Run and watch",
                    released > 0 and runs > 0,
                    "Nothing released yet" if not released else "Runs collected" if runs else "No runs yet",
                ),
            ]
        if module == "semantics":
            cand, kpi = self.item_counts("kpi_candidate"), self.item_counts("kpi")
            cand["waiting"] += len(self.unfinished_candidates())
            found = cand["total"] > 0 or ran("gaia-kpi-discover")
            certified = kpi["approved"] + kpi["published"]
            return [
                Step(
                    "find",
                    "Find KPIs",
                    found,
                    f"{cand['total']} KPIs found" if found else not_yet("gaia-kpi-discover"),
                ),
                Step(
                    "choose",
                    "Choose versions",
                    found and cand["waiting"] == 0,
                    f"{cand['waiting']} waiting",
                ),
                Step(
                    "library",
                    "KPI library",
                    certified > 0 and kpi["waiting"] == 0,
                    f"{certified} official" + (f", {kpi['waiting']} waiting" if kpi["waiting"] else ""),
                ),
                Step(
                    "publish",
                    "Publish",
                    kpi["published"] > 0 and kpi["approved"] == 0,
                    self._publish_line(kpi),
                ),
            ]
        if module == "governance":
            c, gov = self.item_counts("gov_control"), self.g.cfg.governance
            kept = len(self._kept(self._controls()))
            seen = bool(self._clear_groups())  # without them no mask can be suggested either
            ready = gov.protect_with == "policy_tags" or bool(gov.policy_schema and seen)
            # only an admin can put it right, so only they are sent back there
            wrong = ready and gov.protect_with != "policy_tags" and self.is_admin() and any(self.who_to_fix())
            # a check made before the choices of step 1 couldn't suggest a mask: it has to run again
            again = ready and unmasked(self._last_scan()) > 0
            checked = ran("gaia-gov-scan") and not again
            changed = sum(
                1
                for r in self._controls()
                if r["status"] == "drifted"
                or (r["status"] in WAITING and str(r["proposed_by"]).startswith("drift:"))
            )
            return [
                Step(
                    "who",
                    "Choose who decides",
                    ready and not wrong,
                    "Check who sees real values"
                    if wrong
                    else "Ready"
                    if ready
                    else "Choose who sees real values"
                    if gov.policy_schema
                    else "Not set yet",
                ),
                Step(
                    "find",
                    "Find what's exposed",
                    checked,
                    "Check again"
                    if again and ran("gaia-gov-scan")
                    else self._checked_when("gaia-gov-scan")
                    if checked
                    else not_yet("gaia-gov-scan"),
                ),
                Step(
                    "review",
                    "Review changes",
                    c["total"] > 0 and c["waiting"] == 0,
                    f"{c['waiting']} waiting",
                ),
                Step(
                    "watch",
                    "Watch for changes",
                    kept > 0 and c["approved"] == 0 and changed == 0,
                    f"{kept} in place" + (f", {changed} changed outside Gaia" if changed else ""),
                ),
            ]
        raise ValueError(f"unknown module {module}")

    # -- Governance (D-170): who may see data ---------------------------------------------------------
    def can_approve_access(self, asset: str | None = None) -> bool:
        return bool(self.roles(asset) & {Role.SECURITY, Role.ADMIN})

    def suggest_protection(self) -> dict[str, Any]:
        """What Gaia would choose where Governance isn't set up yet, for an admin to change or save (D-268):
        ``schema`` for the mask functions ("" when one is set), whether it exists, and the ``groups`` that see real
        values: the ones that decide on access, else the admins, so nobody new gets to see them. A mask can't see who
        is in a group that exists only in this workspace, like Databricks' own admins, so its people are named
        instead (D-272); ``unseen``: groups like that which are chosen now. A name Databricks doesn't know is never
        suggested."""
        cfg = self.g.cfg
        out: dict[str, Any] = {"schema": "", "exists": True, "groups": [], "unseen": []}
        if not cfg.governance.policy_schema:
            try:
                known = self.options("schemas")
            except Exception:  # can't be listed: a name can still be suggested
                known = []
            reads = cfg.catalogs_read() or list(dict.fromkeys(x.split(".")[0] for x in known))
            home = cfg.mapping.target_schema.split(".")[0]
            cat = home if home in reads else next(iter(reads), home)
            if cat:
                fits = [x for x in known if x.lower() in {f"{cat}.{w}".lower() for w in PROTECTION_SCHEMAS}]
                out["schema"] = fits[0] if fits else f"{cat}.governance"
                out["exists"] = bool(fits)
        now = self._clear_groups()
        out["unseen"] = self.only_in_this_workspace(now)
        odd = self.not_in_databricks(now)
        if odd and (known_ := [x for x in now if x not in odd and x not in out["unseen"]]):
            out["groups"] = known_
        elif not now or odd or out["unseen"]:
            held = self.g.store.select("gaia_roles", {"role": ["security", "admin"]})
            by: dict[str, list[str]] = {}
            for role in ("security", "admin"):
                names = sorted({str(r["principal"]) for r in held if r["role"] == role}, key=str.lower)
                local = set(self.only_in_this_workspace(names))
                who = [x for n in names for x in ((self._members(n) or []) if n in local else [n])]
                who = list(dict.fromkeys(x.lower() if "@" in x else x for x in who if _can_view(x)))
                gone = self.not_in_databricks(who)
                by[role] = [x for x in who if x not in gone]
            kept = [x for x in now if x not in out["unseen"] and x not in odd]
            groups = [x for x in by["security"] if "@" not in x] or [x for x in by["admin"] if "@" not in x]
            people = [x for x in [*by["security"], *by["admin"]] if "@" in x]  # only when there is no group
            out["groups"] = list(dict.fromkeys([*kept, *(groups or people)]))
        return out

    def who_to_fix(self) -> tuple[list[str], list[str]]:
        """What is wrong with the choices of step 1: the names Databricks doesn't know, among who approves and who
        sees real values, and the groups a mask can't recognise."""
        now = self._clear_groups()
        return self.not_in_databricks([*self.access_approvers(), *now]), self.only_in_this_workspace(now)

    def who_really_sees(self, groups: Iterable[str]) -> str:
        """Who sees real values under a mask for ``groups``, in the words every step uses."""
        from gaia.domain.governance import sees_words
        from gaia.services import governance

        names = [str(x) for x in groups]
        return sees_words(names, governance.people_exempt(self.g), self.only_in_this_workspace(names))

    def access_groups(self) -> list[str]:
        """The groups Gaia can offer for an access change: from its own settings and roles, and the ones Databricks
        lists. Not the ones of this workspace only, which masks and table access don't know."""
        cfg = self.g.cfg.governance
        named = [
            *self._clear_groups(),
            *(str(r["principal"]) for r in self.g.store.select("gaia_roles")),
            *(r.group for r in cfg.owner_groups),
        ]
        out = [x for x in named if is_group(x)]
        gone = {*self.only_in_this_workspace(out), *self.not_in_databricks(out)}
        w: Any = self.g.extras.get("workspace")
        kept: Any = self.g.extras.get("account_groups", (0.0, []))
        at, listed = kept
        if w is not None and (not at or time.monotonic() - at >= 300):
            try:
                found = itertools.islice(w.groups.list(attributes="displayName,meta"), 500)
                listed = [
                    str(x.display_name)
                    for x in found
                    if x.display_name and str(getattr(x.meta, "resource_type", "") or "") == "Group"
                ]
            except Exception as e:  # may not list them: what Gaia knows is offered
                log.warning("couldn't list the groups: %s", scrub_error(e))
                listed = []
            self.g.extras["account_groups"] = (time.monotonic(), listed)
        return sorted(dict.fromkeys(x for x in [*out, *listed] if x not in gone), key=str.lower)

    def mask_ways(self, asset: str, column: str) -> list[str]:
        """The ways to hide a column that make sense for it: its type, and only an email has a part after the @."""
        from gaia.domain.governance import strategies_for
        from gaia.domain.sensitivity import name_category

        rows = self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        row: Row = next((r for r in rows if str(r["column_name"]).lower() == column.lower()), {})
        kind, meant = name_category(column), str(row.get("semantic_type") or "")
        maybe = kind == "email" or meant == "email" or (kind is None and meant in ("", "free_text", "other"))
        ways = strategies_for(str(row.get("data_type") or "string"))
        return [x for x in ways if x != "email_domain" or maybe]

    def only_in_this_workspace(self, names: Iterable[str]) -> list[str]:
        """The groups among ``names`` that Databricks knows only here. ``is_account_group_member``, which masks and
        row filters use, is false for everyone in them (D-272)."""
        w: Any = self.g.extras.get("workspace")
        kept: Any = self.g.extras.setdefault("workspace_groups", {})
        out: list[str] = []
        for name in dict.fromkeys(n for n in names if is_group(n)):
            if name.lower() in ("admins", "users"):  # Databricks makes these two in every workspace
                if self.g.cfg.adapter == "databricks":
                    out.append(name)
                continue
            if w is None:
                continue
            at, here = kept.get(name.lower(), (0.0, False))
            if not at or time.monotonic() - at >= 300:
                quoted = name.replace("\\", "\\\\").replace('"', '\\"')
                try:
                    got = list(
                        w.groups.list(filter=f'displayName eq "{quoted}"', attributes="displayName,meta")
                    )
                    kinds = {str(getattr(x.meta, "resource_type", "") or "") for x in got if x.meta}
                    here = kinds == {"WorkspaceGroup"}
                except Exception as e:  # may not list them: nothing to warn about
                    log.warning("couldn't look up a group: %s", scrub_error(e))
                    here = False
                kept[name.lower()] = (time.monotonic(), here)
            if here:
                out.append(name)
        return out

    def access_changes_need(self) -> str | None:
        """What has to be chosen before any waiting access change can be carried out, None when nothing is missing
        or some of them can go ahead without it."""
        from gaia.services import governance

        why = [
            governance.not_chosen(self.g, governance.control_of(r))
            for r in self._controls()
            if r["status"] in WAITING
        ]
        return why[0] if why and all(why) else None

    def controls_to_approve(self) -> list[dict[str, Any]]:
        """The waiting access changes this person can approve now, each with what other people will see."""
        from gaia.domain.governance import who_sees
        from gaia.domain.sensitivity import name_category
        from gaia.services import governance

        out = []
        rows = self._controls()
        under = governance.in_force(self.g, [r for r in rows if r["status"] in WAITING])
        for r in rows:
            own = governance.proposer(r) == self.actor.name and not self.alone()
            if r["status"] not in WAITING or governance.unchecked(r) or own:
                continue
            if not self.can_approve_access(str(r["asset_id"])):
                continue
            c, checking = governance.expected(self.g, r)
            on_it = under.get(str(r["control_id"]))
            blind = self._blind([r, on_it] if on_it else [r])
            sees = who_sees(
                c,
                _loads(r.get("before_json"), {}) or {},
                name_category(str(r.get("column_name") or "")),
                blind,
                checking,
            )
            out.append(
                {
                    "id": str(r["control_id"]),
                    "title": str(r["title"]),
                    "asset": str(r["asset_id"]),
                    "sees": sees,
                    "kind": str(r["kind"]),
                    # a person's request has no percentage, and neither has a change to put back
                    "sure": float(r.get("confidence") or 0)
                    if str(r["proposed_by"]) == governance.SCANNER
                    else None,
                    "by": governance.proposer(r),
                    "summary": str(r.get("summary") or ""),
                    "warnings": governance.before_approving(r, on_it, blind),
                }
            )
        return out

    def approve_controls(self, ids: list[str], progress: Any = None) -> tuple[list[str], dict[str, str]]:
        """Approve the access changes a person picked, each with its own row in the audit log, and apply them in
        one run. Returns the approved ones and why the others weren't."""
        done: list[str] = []
        left: dict[str, str] = {}
        hook, last = self.review.on_approved, None
        self.review.on_approved = None  # one run for all of them, not one each
        try:
            for i, cid in enumerate(ids):
                try:
                    self._can_apply(cid)
                    last = self.review.approve("gov_control", cid, self.actor, note="Approved with others")
                    done.append(cid)
                except (access.PermissionDenied, ValueError, KeyError) as e:
                    left[cid] = str(e.args[0] if e.args else e)
                if progress:
                    progress(i + 1, len(ids))
        finally:
            self.review.on_approved = hook
            if hook is not None and last is not None:
                hook("gov_control", last)
        return done, left

    def two_to_release(self) -> bool:
        """Whether whoever approved the code can't release it."""
        two = self.g.cfg.pipelines.promotion_second_person or self.g.cfg.review.two_people
        return two and not self.alone()

    def where_rejected(self, control_id: str, title: str) -> str:
        """What to say after an access change was turned down: where it is now. One about something that was decided
        before goes back to how that was."""
        from gaia.services import governance

        now = items.get_current(self.g.store, "gov_control", control_id) or {}
        if now.get("status") != "published":
            return f"Rejected: {title}. It is under Turned down, below the list."
        if governance.in_place(now):
            return f"Rejected: {title}. The current protection stays, under Kept in place in step 4."
        return f"Rejected: {title}. It was removed before, and is listed under Taken off in step 4."

    def can_propose_access(self) -> bool:
        from gaia.services.governance import PROPOSERS

        return bool(self.roles() & PROPOSERS)

    def access_approvers(self) -> list[str]:
        """Who holds the security role."""
        return sorted({str(r["principal"]) for r in self.g.store.select("gaia_roles", {"role": "security"})})

    def who_else_approves_access(self) -> list[str]:
        """Everyone but this person who can approve an access change now. Nobody can sign in under a name Databricks
        doesn't know, so such a name isn't one of them."""
        me = self.actor.name.lower()
        rows = self.g.store.select("gaia_roles", {"role": ["security", "admin"]})
        who = {str(r["principal"]) for r in rows if str(r["principal"]).lower() != me}
        return sorted(who - set(self.not_in_databricks(who)), key=str.lower)

    def _controls(self) -> list[Row]:
        from gaia.services import governance

        rows = governance.controls(self.g)
        blind = self._blind(rows)
        return [{**r, "summary": self._summary(r, blind)} for r in rows]

    def _blind(self, rows: list[Row]) -> list[str]:
        """The groups named in these masks and filters that Databricks doesn't recognise in one (D-272)."""
        named: dict[str, None] = {}
        for r in rows:
            if r["kind"] in ("mask", "row_filter"):
                p = _loads(r.get("params_json"), {}) or {}
                rules = [str(x.get("group")) for x in p.get("rules") or []]
                named |= dict.fromkeys(
                    map(str, [*(p.get("clear_groups") or []), *(p.get("full_access_groups") or []), *rules])
                )
        return self.only_in_this_workspace(named)

    def _summary(self, row: Row, blind: list[str]) -> str:
        """What a mask or filter really shows to whom. The text saved with it can be from before Gaia knew that a
        group in it isn't recognised."""
        from gaia.domain.governance import summary
        from gaia.services import governance

        if row["kind"] not in ("mask", "row_filter"):
            return str(row.get("summary") or "")
        c, checking = governance.expected(self.g, row)
        return summary(c, blind, checking)

    def _last_scan(self) -> dict[str, Any] | None:
        last = self.last_finished("gaia-gov-scan")
        return _loads(last.get("stats_json"), {}) if last else None

    def governance(self) -> dict[str, Any]:
        """Everything the Governance page shows: controls by stage and the last check's numbers."""
        rows = self._controls()
        return {
            "cfg": self.g.cfg.governance,
            "sees_values": self._clear_groups(),
            "approvers": self.access_approvers(),
            "scan": self._last_scan(),
            "masked_since": self._masked_since(rows),
            "waiting": [r for r in rows if r["status"] in WAITING],
            "applying": [r for r in rows if r["status"] == "approved"],
            "in_place": self._kept(rows),
            "removed": [r for r in rows if r["status"] == "published" and r["operation"] == "remove"],
            "rejected": [r for r in rows if r["status"] == "rejected"],
            "drifted": [r for r in rows if r["status"] == "drifted"],
            # changed outside Gaia, with a proposal to put it back
            "changed": [
                r for r in rows if r["status"] in WAITING and str(r["proposed_by"]).startswith("drift:")
            ],
        }

    def _kept(self, rows: list[Row]) -> list[Row]:
        """What is in force on the tables now. A change that waits doesn't take away what is there, so the
        version in force is listed with ``change_waiting``: "remove" or "apply"."""
        from gaia.services import governance

        changing = [
            r
            for r in rows
            if r["status"] in (*WAITING, "approved") and not str(r["proposed_by"]).startswith("drift:")
        ]
        under = governance.in_force(self.g, changing)
        return [
            *(r for r in rows if governance.in_place(r)),
            *(
                {**under[str(r["control_id"])], "change_waiting": str(r["operation"])}
                for r in changing
                if str(r["control_id"]) in under
            ),
        ]

    def _masked_since(self, rows: list[Row]) -> int:
        """How many more columns are protected now than when the last check ran: put on less taken off since. One put
        on and taken off again after it counts for nothing, and one whose removal waits is still protected."""
        from gaia.services.governance import DRIFT, TABLE

        last = self.last_finished("gaia-gov-scan") or {}
        seen, ended = str(last.get("started_at") or ""), str(last.get("ended_at") or "")
        moved = [
            str(r["control_id"])
            for r in rows
            if r["kind"] in ("mask", "policy_tag")
            and any(str(r.get(k) or "") > seen for k in ("proposed_at", "reviewed_at", "published_at"))
        ]
        if not moved:
            return 0
        then: set[str] = set()
        now: set[str] = set()
        for r in sorted(self.g.store.select(TABLE, {"control_id": moved}), key=lambda r: int(r["version"])):
            cid, at = str(r["control_id"]), str(r.get("published_at") or "")
            if (r["proposed_by"] == DRIFT and not at) or r["status"] == "drifted":  # found gone by a check
                now.discard(cid)
                if r["status"] == "drifted" or str(r["proposed_at"]) <= ended:
                    then.discard(cid)
                continue
            if at:
                for on in (now, *([then] if at <= seen else [])):
                    (on.add if r["operation"] == "apply" else on.discard)(cid)
        return len(now) - len(then)

    def masked_by_gaia(self, asset: str) -> dict[str, Row]:
        """Column -> the mask Gaia keeps on it."""
        rows = [
            r for r in self._controls() if r["kind"] == "mask" and str(r["asset_id"]).lower() == asset.lower()
        ]
        return {str(r["column_name"]).lower(): r for r in self._kept(rows)}

    def _clear_groups(self) -> list[str]:
        from gaia.services import governance

        return governance.clear_groups(self.g)

    def _mask_groups(self, want: Iterable[str], had: Iterable[str] = ()) -> None:
        """Stops a new choice whose people would see masked values although the page says they see real ones."""
        if here := self.only_in_this_workspace(x for x in want if x not in set(had)):
            raise ValueError(
                f"{' and '.join(here)} {'exists' if len(here) == 1 else 'exist'} only in this workspace, "
                "and masks can't check membership of such a group. Choose a group from your Databricks "
                "account, or people by email."
            )

    def _control_detail(self, row: Row) -> dict[str, Any]:
        from gaia.domain.governance import who_sees
        from gaia.domain.sensitivity import name_category
        from gaia.services import governance

        on_it = governance.in_force(self.g, [row]).get(str(row["control_id"]))
        blind = self._blind([row, on_it] if on_it else [row])
        c, checking = governance.expected(self.g, row)
        known = _loads(row.get("impact_json"), {}) or {}
        if on_it and "days" not in known:  # not checked yet: who read it when the one in place was
            known = {**(_loads(on_it.get("impact_json"), {}) or {}), **known}
        return {
            "sees": who_sees(
                c,
                _loads(row.get("before_json"), {}) or {},
                name_category(str(row.get("column_name") or "")),
                blind,
                checking,
            ),
            "summary": self._summary(row, blind),
            "evidence": [str(x) for x in _loads(row.get("evidence_json"), []) or []],
            "statements": _loads(row.get("statements_json"), []) or [],
            "impact": {
                **known,
                "warnings": [
                    *governance.before_unmasking(self.g, row),
                    *governance.before_approving(row, on_it, blind),
                ],
            },
            "unchecked": governance.unchecked(row),
            "needs": governance.not_chosen(self.g, governance.control_of(row)),
            "proposer": governance.proposer(row),
            "in_place": governance.in_place(row),
            "can_approve": self.can_approve_access(str(row["asset_id"]))
            and (governance.proposer(row) != self.actor.name or self.alone()),
            "approvers": self.who_else_approves_access(),
        }

    def column_types(self, asset: str) -> dict[str, str]:
        """Column -> data type, as Gaia last read them."""
        rows = self.g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        return {
            str(r["column_name"]): str(r.get("data_type") or "string")
            for r in sorted(rows, key=lambda r: str(r["column_name"]).lower())
        }

    def _proposed(self, row: Row) -> Row:
        """On Databricks the apply job reads the table and adds the statements to approve."""
        from gaia.services import governance

        if governance.unchecked(row) and self.review.on_approved:
            self.review.on_approved("gov_control", row)
        return items.get_current(self.g.store, "gov_control", str(row["control_id"])) or row

    def _real_groups(self, kind: str, values: dict[str, Any]) -> None:
        """A name nobody has would hide the data from everyone, or give access to no one."""
        named = [
            *(values.get("groups") or []),
            *(values.get("full_access") or []),
            *(r["group"] for r in values.get("rules") or []),
            *([values["group"]] if kind in ("grant", "owner") and values.get("group") else []),
        ]
        if kind == "grant" and values.get("remove"):
            return  # a group that is gone can still be taken off
        missing = [str(n) for n in dict.fromkeys(named) if self._group_exists(str(n)) is False]
        if missing:
            raise ValueError(f"Databricks has no group called {', '.join(missing)}. Check the name.")

    def _group_exists(self, name: str) -> bool | None:
        """None: Gaia can't tell here."""
        w: Any = self.g.extras.get("workspace")
        if w is None or name.strip().lower() in ("account users", "users", "admins"):
            return None
        try:
            quoted = name.strip().replace("\\", "\\\\").replace('"', '\\"')
            if list(w.groups.list(filter=f'displayName eq "{quoted}"', attributes="displayName")):
                return True
            # nothing at all to see means no permission to look, not that this one is missing
            return False if list(w.groups.list(attributes="displayName", count=1)) else None
        except Exception as e:
            log.warning("couldn't look up a group: %s", scrub_error(e))
            return None

    def propose_control(self, kind: str, asset: str, values: dict[str, Any], reason: str) -> Row:
        """A person asks for a mask, row filter, group access, owner or policy tag. Nothing changes until the
        security role approves it."""
        from gaia.services import governance as gov

        self._real_groups(kind, values)
        rules = [r["group"] for r in values.get("rules") or []]
        self._mask_groups([*(values.get("groups") or []), *(values.get("full_access") or []), *rules])
        if kind == "mask":
            c = gov.mask(self.g, asset, str(values["column"]), str(values["strategy"]), values.get("groups"))
        elif kind == "row_filter":
            c = gov.row_filter(
                self.g,
                asset,
                str(values["column"]),
                values.get("rules") or [],
                values.get("full_access") or [],
            )
        elif kind == "grant":
            c = gov.grant(
                asset, str(values["group"]), str(values["privilege"]), remove=bool(values.get("remove"))
            )
        elif kind == "owner":
            c = gov.owner(asset, str(values["group"]))
        elif kind == "policy_tag":
            c = gov.policy_tag(self.g, asset, str(values["column"]), str(values.get("value") or "sensitive"))
        else:
            raise ValueError(f"unknown access change {kind}")
        return self._proposed(gov.propose(self.g, c, self.actor, reason=reason))

    def propose_control_removal(self, control_id: str, reason: str) -> Row:
        from gaia.services import governance as gov

        return self._proposed(gov.propose_removal(self.g, control_id, self.actor, reason=reason))

    def propose_control_again(self, control_id: str, reason: str) -> Row:
        from gaia.services import governance as gov

        return self._proposed(gov.propose_again(self.g, control_id, self.actor, reason=reason))

    # -- Settings (admins only, D-071) --------------------------------------------------------------
    def _admin(self, action: str = "settings") -> None:
        if not self.is_admin():
            raise self._deny(action, "admin", "only admins see and change settings")

    def setup_done(self) -> bool:
        """Core setup has run: Gaia's own tables exist. False too when Databricks doesn't answer, and then
        ``no_answer`` says so: a stopped warehouse must not read as a Gaia that was never set up (D-228)."""
        self.no_answer = ""
        try:
            rows = self.g.store.select("gaia_install") if self.g.store.table_exists("gaia_install") else []
        except Exception as e:
            if not _TABLE_GONE.search(str(e)):  # gone between the two reads: a reset is replacing the tables
                self.no_answer = no_access(e) or plain_error(e) or type(e).__name__
                log.warning("couldn't read Gaia's own tables: %s", scrub_error(e, 300))
            return False
        if not rows:
            return False
        self._same_install(min(str(r.get("installed_at") or "") for r in rows))
        return True

    def _same_install(self, since: str) -> None:
        """The app keeps running while a demo reset replaces Gaia's tables (D-195): drop the settings and the
        table list it holds from before."""
        seen = self.g.extras.get("installed_at")
        self.g.extras["installed_at"] = since
        unread = self.g.extras.pop(
            "settings_unread", None
        )  # the app started while they couldn't be read (D-228)
        if seen in (None, since) and not unread:
            return
        if callable(forget := getattr(self.g.store, "forget_tables", None)):
            forget()
        again: list[str] = []
        self.g.cfg = settings_svc.effective(self.base_cfg, self.g.store, again)
        self.g.extras["settings_unread"] = again

    def settings(self) -> dict[str, Any]:
        self._admin("settings")
        cfg = self.g.cfg
        return {
            "installed": self.g.store.select("gaia_install"),
            "roles": self.g.store.select("gaia_roles", order_by="role"),
            "saved": settings_svc.saved(self.g.store),
            "waiting_grants": sorted({*self._still_waiting(), *self.closed_schemas()}),
            "deploy_only": {
                "Gaia's own catalog": cfg.state.catalog,
                "Gaia's own schema": cfg.state.schema_,
                "Audit schema": cfg.audit.audit_schema or "Gaia's own schema",
                "Platform": cfg.platform,
            },
            "cfg": cfg,
        }

    def save_settings(self, section: str, values: dict[str, Any], note: str = "") -> bool:
        """Validated, versioned, audited; every job uses it from its next run."""
        self._admin("save_settings")
        if section == "governance":
            self._mask_groups(values.get("clear_groups") or [], self.g.cfg.governance.clear_groups)
        before, saw = _dump(getattr(self.g.cfg, section, None)), self._clear_groups()
        self.g.cfg = settings_svc.save(self.g.store, self.base_cfg, section, values, self.actor.name, note)
        changed = settings_svc.sensitive_changes(section, before, _dump(getattr(self.g.cfg, section, None)))
        if changed:
            from gaia.services import notify

            sender: Any = self.g.extras.get("sender")
            notify.settings_notice(self.g, section, changed, self.actor.name, note, sender=sender)
        self._masks_follow(section, saw)
        return True

    def _masks_follow(self, section: str, saw: list[str]) -> None:
        """The masks that wait say and do what is chosen now, from the moment it is saved. For the ones on a table
        the change is proposed at once when other people than ``saw`` are to see real values."""
        from gaia.services import governance

        if section not in ("governance", "privacy") or not self.g.store.table_exists(governance.TABLE):
            return
        try:
            governance.follow_choices(self.g, self.actor.name)
        except Exception as e:  # the choices are saved; approval brings a mask up to date by itself
            log.warning("couldn't bring the waiting masks up to date: %s", scrub_error(e))
        if set(saw) == set(self._clear_groups()):
            return
        try:
            asked = governance.follow_in_place(self.g, self.actor.name)
            if first := next((r for r in asked if governance.unchecked(r)), None):
                self._proposed(first)  # one run of the apply job reads every table
        except Exception as e:  # the next check of the tables proposes them
            log.warning("couldn't propose the new people for the masks in place: %s", scrub_error(e))

    def still_sees(self) -> dict[str, list[dict[str, Any]]]:
        """Masks on the tables that show real values to other people than chosen in settings. ``old``: they follow the
        settings, and ``waits`` says whether a change to decide on ends it. ``chosen``: somebody chose those people for that column."""
        out: dict[str, list[dict[str, Any]]] = {"old": [], "chosen": []}
        now = {x.lower() for x in self._clear_groups()}
        controls = self._controls()
        then = {  # whom the version that waits shows them to
            str(r["control_id"]): {str(x).lower() for x in p.get("clear_groups") or []}
            for r in controls
            if r["operation"] == "apply"
            for p in [_loads(r.get("params_json"), {}) or {}]
        }
        for r in self._kept(controls):
            p = _loads(r.get("params_json"), {}) or {}
            who = [str(x) for x in p.get("clear_groups") or [] if str(x).lower() not in now]
            if r["kind"] == "mask" and who:
                kind = "old" if p.get("groups_from") == "settings" else "chosen"
                ends = r.get("change_waiting") == "apply" and not {x.lower() for x in who} & then.get(
                    str(r["control_id"]), set()
                )
                out[kind].append(
                    {"who": who, "asset": str(r["asset_id"]), "column": str(r["column_name"])}
                    | {"waits": ends}
                )
        return out

    def named_in_masks(self, name: str) -> int:
        """How many columns show this person or group real values by name, whatever their role in Gaia is."""
        n = 0
        for r in self._kept(self._controls()):
            p = _loads(r.get("params_json"), {}) or {}
            named = [*(p.get("clear_groups") or []), *(p.get("full_access_groups") or [])]
            n += r["kind"] in ("mask", "row_filter") and name.lower() in {str(x).lower() for x in named}
        return n

    def save_settings_all(self, changes: dict[str, dict[str, Any]], note: str = "") -> list[str]:
        """One Save of a Settings page (D-176): every section is checked first, then each is saved."""
        self._admin("save_settings")
        settings_svc.check_all(self.g.store, self.base_cfg, changes, note)
        for section, values in changes.items():
            self.save_settings(section, values, note)
        return sorted(changes)

    def send_test_message(self, webhook: str) -> bool:
        """Send one test message to ``webhook``: a saved secret's reference, or an address just typed."""
        self._admin("send_test_message")
        from gaia.services import notify

        url = settings_svc.resolve_secret(self.g.runtime, webhook)
        if not str(url or "").startswith("https://"):
            raise ValueError("Enter the webhook's address first. It starts with https.")
        ok, sender = True, cast(Any, self.g.extras.get("sender"))
        try:
            notify.test_message(self.g, url, self.actor.name, sender=sender)
        except Exception as e:  # the address is a secret: only the kind of failure is shown or logged
            ok, why = False, type(e).__name__ + (f" {e.code}" if hasattr(e, "code") else "")
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="settings",
            entity_id="webhook",
            action="test_message",
            after={"sent": ok},
        )
        if not ok:
            raise ValueError(f"The test message failed ({why}). Check the address.")
        return True

    def month_tokens(self) -> int:
        """AI tokens used since the start of this month (UTC), the number the monthly budget counts."""
        self._admin("month_tokens")
        from gaia.llm.gateway import month_tokens_used

        return int(month_tokens_used(self.g.store))

    def settings_changes(self) -> list[dict[str, Any]]:
        """One row per changed setting and per module turned on or off, newest first."""
        self._admin("settings_history")
        out: list[dict[str, Any]] = []
        rows = settings_svc.history(self.g.store)
        defaults = {x: self.settings_defaults(x) for x in {str(r["section"]) for r in rows}}
        for r in rows:
            default = defaults[str(r["section"])]
            for c in r["changes"]:
                before = default.get(c["field"]) if c["before"] is None else c["before"]
                after = default.get(c["field"]) if c["after"] is None else c["after"]
                if before == after:  # the installed value, written down for the first time
                    continue
                out.append(
                    {
                        "at": str(r.get("updated_at") or ""),
                        "who": r.get("updated_by"),
                        "section": r["section"],
                        "field": c["field"],
                        "before": before,
                        "after": after,
                        "note": r.get("note") or "",
                    }
                )
        for w in self.masking_windows(200):
            off = str(w.get("state")) == "off"
            out.append(
                {
                    "at": str(w.get("recorded_at") or ""),
                    "who": w.get("actor"),
                    "section": "privacy",
                    "field": "masking",
                    "before": off,
                    "after": not off,
                    "note": w.get("reason") or "",
                }
            )
        for r in self.g.store.select("gaia_audit_log", {"entity_type": "module"}):
            act = str(r.get("action") or "").split(" ")[0]
            if act in ("install", "uninstall"):
                on = act == "install"
                out.append(
                    {
                        "at": str(r.get("event_at") or ""),
                        "who": r.get("actor"),
                        "section": "module",
                        "field": r.get("entity_id"),
                        "before": not on,
                        "after": on,
                        "note": r.get("reason") or "",
                    }
                )
        return sorted(out, key=lambda x: x["at"], reverse=True)

    # -- Get started (D-157): what the installer no longer asks, an admin settles here -------------------
    def get_started(self) -> list[dict[str, Any]]:
        """What an admin does before Gaia can work, in order: the whole of Home until Gaia has read a table.
        Empty for everyone else, and once it has. ``later`` marks what doesn't hold anything up."""
        if not self.is_admin():
            return []
        cfg = self.g.cfg
        read = len(self.assets())
        must = cfg.llm.models_approved and cfg.privacy.phi_store_acknowledged and bool(cfg.scope.include)
        # once columns are described this is never a new install again, whatever is taken back later
        if read and (must or self.g.store.select("gaia_column_meanings", {"is_current": True}, limit=1)):
            return []
        endpoints = ", ".join(x for x in (cfg.llm.chat_endpoint, cfg.llm.embed_endpoint) if x)
        try:
            on = [m for m in items.installed_modules(self.g.store) if m != "core"]
        except Exception:
            on = []
        coming = [m for m in MODULES if m not in on and module_setup.being_set_up(self.g, m)]
        own = self.ownership()
        areas, nobody = len(own["domains"]), own["places"]
        locked: list[str] = settings_svc.waiting_for_grants(self.g.store) if must else []
        return [
            {
                "key": "models",
                "title": "Approve the AI models",
                "button": "Approve",
                "done": cfg.llm.models_approved,
                "detail": (
                    f"{endpoints or 'The model endpoints in Settings'} draft descriptions and rules. Nothing "
                    "is sent to a model until you approve."
                ),
            },
            {
                "key": "sensitive",
                "title": "Agree that Gaia keeps copies of sensitive data",
                "button": "I agree",
                "done": cfg.privacy.phi_store_acknowledged,
                "detail": (
                    f"The schema {cfg.state.catalog}.{cfg.state.schema_} holds masked profiles and "
                    "failing-row samples, which can include sensitive data. Treat it like the source tables."
                ),
            },
            {
                "key": "scope",
                "title": "Choose the tables",
                "button": "Choose tables",
                "done": bool(cfg.scope.include),
                "detail": f"Chosen: {_few(cfg.scope.include)}."
                if cfg.scope.include
                else (
                    "Start with one part of the business. You can add more later, and load data that isn't "
                    "in Databricks yet."
                ),
            },
            {
                "key": "owners",
                "title": "Assign business owners",
                "button": "Add people",
                "later": True,
                "done": bool(areas and cfg.scope.include and not nobody),
                "detail": f"{_n(areas, 'area')} with a contact."
                if areas and not nobody
                else f"No contact yet for {_few(nobody)}. Questions about those tables come to you."
                if areas
                else (
                    "They answer questions the data doesn't settle. Until you add someone, questions come to "
                    "you."
                ),
            },
            {
                "key": "modules",
                "title": "Choose modules",
                "button": "Choose",
                "later": True,
                "done": bool(on),
                "detail": "Turned on: " + ", ".join(MODULE_NAMES.get(x, x) for x in on) + "."
                if on
                else "Being turned on: " + ", ".join(MODULE_NAMES.get(x, x) for x in coming) + "."
                if coming
                else (
                    "Optional: data quality, combining tables, KPIs, pipelines or access. Descriptions work "
                    "without them."
                ),
            },
            {
                "key": "start",
                "title": "Read tables and draft meanings",
                "done": bool(must and read),
                "locked": locked,
                "detail": "Starts automatically after the first three steps. Takes about a minute for each table."
                if not must
                else (
                    f"Trying to read {_few(locked)}. If it fails, someone who manages it in Databricks runs a "
                    "script first."
                )
                if locked and job_state.state(self.g, "gaia-core-discover").busy
                else (
                    f"Gaia can't read {_few(locked)} yet. Someone who manages it in Databricks runs a script "
                    "first."
                )
                if locked
                else "Takes about a minute for each table. Your first questions appear here when it's done.",
            },
        ]

    def journey(self, command: dict[str, Any]) -> list[dict[str, Any]]:
        """Home's path from the first table to numbers people agree on (D-218). One stage is "now": the first one
        that isn't done, among those this company uses."""
        by = {x["key"]: x for x in command["modules"]}
        read = int(command["assets_in_scope"] or 0)
        own = self.ownership()
        areas, known = len(own["domains"]), own["tables"] - len(own["uncovered"])
        asked = bool(areas and not own["uncovered"])
        columns, approved = int(command["columns"] or 0), int(command["columns_approved"] or 0)
        out: list[dict[str, Any]] = [
            {
                "key": "data",
                "title": "Connect data",
                "line": f"Gaia reads {_n(read, 'table')}" if read else "No tables read yet",
                "screen": "Column meanings",
                "state": "done" if read else "now",
            },
            {
                "key": "people",
                "title": "Assign owners",
                "line": f"{_n(areas, 'area')} with a contact"
                if asked
                else f"{known:,} of {_n(own['tables'], 'table')} with a contact"
                if areas
                else "No contacts yet, so questions come to you",
                "screen": "Settings",
                # once people are answering without anyone being named, this no longer holds the path up
                "state": "done" if asked else "later" if approved else "todo",
            },
        ]
        for key, title in JOURNEY:
            x = by.get(key)
            if x is None or (key == "governance" and x["state"] == "off"):
                continue
            line = x["line"]
            if key == "core" and approved < columns and x["state"] != "alert":
                line = f"{approved:,} of {columns:,} columns approved"
            out.append(
                {
                    "key": key,
                    "title": title,
                    "line": "Not turned on" if x["state"] == "off" else line,
                    "screen": x["screen"],
                    "state": {"off": "off", "ok": "done", "alert": "bad"}.get(x["state"], "todo"),
                }
            )
        if not any(s["state"] == "now" for s in out):
            for s in out:
                if s["state"] in ("todo", "bad"):
                    s["state"] = "now" if s["state"] == "todo" else "bad"
                    break
        return out

    def approve_models(self, note: str = "") -> bool:
        return self.save_settings("llm", {"models_approved": True}, note or "Approved in Get started")

    def acknowledge_sensitive_copies(self, note: str = "") -> bool:
        return self.save_settings(
            "privacy", {"phi_store_acknowledged": True}, note or "Agreed in Get started"
        )

    def reset_settings(self, section: str, keys: list[str] | None = None, note: str = "") -> bool:
        self._admin("reset_settings")
        saw = self._clear_groups()
        settings_svc.reset(self.g.store, section, self.actor.name, keys, note)
        self.g.cfg = settings_svc.effective(self.base_cfg, self.g.store)
        self._masks_follow(section, saw)
        return True

    @property
    def base_cfg(self) -> Any:
        """gaia.yaml as installed, before the app's overrides."""
        return self.g.extras.get("file_cfg") or self.g.cfg

    def settings_history(self, section: str | None = None) -> list[dict[str, Any]]:
        self._admin("settings_history")
        return settings_svc.history(self.g.store, section)

    def settings_defaults(self, section: str) -> dict[str, Any]:
        """What each setting of a section was when Gaia was installed. For a job's schedule that is what Databricks
        had before Gaia first changed it, for the jobs whose schedule was ever saved here."""
        self._admin("settings_history")
        if section != "schedules":
            return _dump(getattr(self.base_cfg, section, None))
        jobs = {j for r in settings_svc.history(self.g.store, section) for j in r["values"]}
        first: dict[str, Any] = {}
        for r in self.g.store.select(
            "gaia_audit_log", {"action": "platform:job_schedule"}, order_by="event_at"
        ):
            first.setdefault(str(r.get("entity_id")), _loads(r.get("before_json"), {}) or {})
        get = getattr(self.g.runtime, "job_schedule", None)
        out: dict[str, Any] = {}
        for job in sorted(jobs):
            was = first.get(job)
            if not was and callable(get):  # saved here, and not applied yet
                try:
                    was = get(job)
                except Exception as e:
                    log.info("couldn't read a job's schedule: %s", scrub_error(e, 200))
            if was:
                out[job] = {
                    "paused": bool(was.get("paused")),
                    "cron": was.get("cron"),
                    "timezone": was.get("timezone") or "UTC",
                    "every_minutes": was.get("every_minutes"),
                }
        return out

    def revert_settings(self, section: str, version: int, note: str = "") -> bool:
        """Make an older version current again. Version 0 is how Gaia was installed."""
        self._admin("revert_settings")
        if (
            section == "schedules"
        ):  # the jobs have to be told, also those the older version says nothing about
            kept = {r["version"]: r["values"] for r in settings_svc.history(self.g.store, section)}
            if version and int(version) not in kept:
                raise ValueError("That version is no longer available.")
            then: dict[str, Any] = kept.get(int(version), {})
            self.save_schedules({**self.settings_defaults(section), **then}, note)
            return True
        if not version:
            return self.reset_settings(section, None, note)
        saw = self._clear_groups()
        self.g.cfg = settings_svc.revert(self.g.store, self.base_cfg, section, version, self.actor.name, note)
        self._masks_follow(section, saw)
        return True

    def scope_catalog(self) -> dict[str, Any]:
        """Every table the app can see, as catalog -> schema -> tables, for the Scope picker."""
        self._admin("scope_catalog")
        from gaia.domain.assets import Scope
        from gaia.services.made_tables import made_tables

        made = made_tables(
            self.g
        )  # a pipeline's own copies aren't offered, and built tables come in by themselves
        try:
            assets = [
                a
                for a in self.g.collector.list_assets(Scope(include=["*"]))
                if a.asset_id.lower() not in made.own
            ]
        except Exception as e:
            return {"tree": {}, "readable": False, "error": scrub_error(str(e))[:300]}
        tree: dict[str, dict[str, list[str]]] = {}
        read = {p.lower().split(".")[0] for p in self.g.cfg.scope.include}
        left_out: set[str] = set()
        for a in assets:
            if a.schema_.lower() == "information_schema":
                continue
            if (own := a.catalog.lower()) in DATABRICKS_OWN and own not in read:
                left_out.add(own)
                continue
            tree.setdefault(a.catalog.lower(), {}).setdefault(a.schema_.lower(), []).append(a.table.lower())
        for schemas in tree.values():
            for ts in schemas.values():
                ts.sort()
        return {
            "tree": {c: dict(sorted(v.items())) for c, v in sorted(tree.items())},
            "readable": True,
            "left_out": sorted(left_out),
        }

    def built_tables(self) -> list[str]:
        """The tables Gaia built for people, lower case: they are in without a pattern that names them."""
        self._admin("built_tables")
        from gaia.services.made_tables import made_tables

        return sorted(made_tables(self.g).built)

    def scope_preview(self, include: list[str], exclude: list[str]) -> dict[str, Any]:
        """What a scope change would do: tables coming in, tables dropping out, schemas needing grants.

        Compared with the tables Gaia works on now, and by the same rules as the job that finds tables.
        ``anyway``: those coming in that the saved scope takes in too, because they are new since the last run."""
        self._admin("scope_preview")
        from gaia.domain.assets import Scope
        from gaia.services.made_tables import made_tables

        new, made = Scope(include=include, exclude=exclude), made_tables(self.g)
        rows = self.g.store.select("gaia_assets")
        known = [str(r["asset_id"]) for r in rows]
        now_in = {str(r["asset_id"]) for r in rows if r.get("in_scope")}
        try:
            listed = {a.asset_id for a in made.list(self.g, new)}
            readable = True
        except Exception:  # the app can't see the new catalog or schema yet
            listed, readable = {a for a in known if made.takes_in(new, a)}, False
        have = {a.lower() for a in now_in}
        added = sorted(a for a in listed if a.lower() not in have)
        dropped = sorted(a for a in now_in if not made.takes_in(new, a))
        seen = {".".join(a.split(".")[:2]) for a in known}
        new_schemas = sorted(
            {
                ".".join(p.split(".")[:2])
                for p in include
                if p not in self.g.cfg.scope.include
                and len(p.split(".")) >= 2
                and not any(ch in ".".join(p.split(".")[:2]) for ch in "*?[")
            }
            - seen
        )
        new_catalogs = sorted(
            {p.split(".")[0] for p in include if p not in self.g.cfg.scope.include}
            - {a.split(".")[0] for a in known}
        )
        needs = new_schemas or [
            c for c in new_catalogs if not any(s.startswith(c + ".") for s in new_schemas)
        ]
        # probably a wrong name: the page says so, and gives the grants for it apart from these
        gone = self.not_there(needs)
        return {
            "not_there": gone,
            "added": added,
            "anyway": [a for a in added if made.takes_in(self.g.cfg.scope, a)],
            "dropped": dropped,
            "readable": readable,
            "needs_grants": [x for x in needs if x not in gone],
            "new_patterns": [
                p for p in include if p not in self.g.cfg.scope.include and _where(p) not in gone
            ],
        }

    def not_there(self, places: Iterable[str]) -> dict[str, str]:
        """The schemas and catalogs among ``places`` that Databricks doesn't find, each with the name that looks most
        like it, or "". It can also answer that for one Gaia may not see, so say both."""
        w: Any = self.g.extras.get("workspace")
        if w is None:
            return {}
        from databricks.sdk.errors import NotFound

        kept: Any = self.g.extras.setdefault("places", {})
        out: dict[str, str] = {}
        for x in dict.fromkeys(places):
            at, gone = kept.get(x.lower(), (0.0, False))
            if not at or time.monotonic() - at >= 60:
                try:
                    (w.schemas if "." in x else w.catalogs).get(x)
                    gone = False
                except NotFound:
                    gone = True
                except Exception as e:  # there, but closed; or it can't be asked
                    log.info("couldn't look up a schema: %s", scrub_error(e, 200))
                    gone = False
                kept[x.lower()] = (time.monotonic(), gone)
            if gone:
                out[x] = ""
        if out:
            try:
                known = [n.lower() for n in self.options("schemas")]
            except Exception:
                known = []
            cats = sorted({n.split(".")[0] for n in known})
            for x in out:
                near = difflib.get_close_matches(x.lower(), known if "." in x else cats, 1, 0.6)
                out[x] = near[0] if near else ""
        return out

    def save_scope(self, include: list[str], exclude: list[str], note: str = "") -> dict[str, Any]:
        """Save the scope; schemas Gaia can't read yet are flagged "waiting for grants". The same choice in other
        words saves nothing, and a pattern that stays keeps its spelling."""
        preview = self.scope_preview(include, exclude)
        old = self.g.cfg.scope
        if plain_scope(include) == plain_scope(old.include) and set(exclude) == set(old.exclude):
            return preview
        spelled = {next(iter(plain_scope([p]))): p for p in old.include}
        include = [spelled.get(next(iter(plain_scope([p]))), p) for p in include]
        self.save_settings("scope", {"include": include, "exclude": exclude}, note)
        waiting = sorted(
            set(settings_svc.waiting_for_grants(self.g.store))
            | set(preview["needs_grants"])
            | set(preview["not_there"])  # said again once it is made and Gaia can't read it
        )
        settings_svc.set_waiting(self.g.store, waiting, self.actor.name)
        return preview

    def _still_waiting(self) -> list[str]:
        """What was marked as closed when it was picked, without what Gaia's jobs have found tables in since."""
        waiting = settings_svc.waiting_for_grants(self.g.store)
        if not waiting:
            return []
        known = {".".join(str(r["asset_id"]).split(".")[:2]) for r in self.g.store.select("gaia_assets")}
        cats = {k.split(".")[0] for k in known}
        left = [w for w in waiting if w not in known and w not in cats and self._chosen(w)]
        gone = self.not_there(left)
        return [w for w in left if w not in gone]

    def _chosen(self, where: str) -> bool:
        """Whether any table of this schema or catalog is among the ones Gaia should read now. One that was picked
        once and left out later needs no access."""
        scope, n = self.g.cfg.scope, where.count(".") + 1
        return any(
            fnmatch.fnmatch(where.lower(), ".".join(p.lower().split(".")[:n])) for p in scope.include
        ) and not any(fnmatch.fnmatch(where.lower() + ".x" * (3 - n), p.lower()) for p in scope.exclude)

    def check_scope_grants(self) -> list[str]:
        """A waiting schema passes once Gaia's jobs have discovered a table in it. Returns what still waits."""
        self._admin("check_scope_grants")
        still = self._still_waiting()
        settings_svc.set_waiting(self.g.store, still, self.actor.name)
        self.g.extras.pop("closed_schemas", None)
        return sorted({*still, *self.closed_schemas()})

    def closed_schemas(self) -> list[str]:
        """Schemas Gaia's jobs have found tables in, but this app can't see (D-226). The jobs may run as someone
        with more access than the app has, and then nothing else says that the app lacks it. Asked again after
        ten minutes, or by Try again."""
        scope = self.g.cfg.scope
        found = {
            ".".join(a.lower().split(".")[:2])
            for r in self.g.store.select("gaia_assets", {"in_scope": True})
            if scope.matches(a := str(r["asset_id"]))
        }
        key = (tuple(scope.include), tuple(scope.exclude), tuple(sorted(found)))
        held: Any = self.g.extras.get("closed_schemas")
        if held and held[0] == key and time.monotonic() - held[1] < 600:
            return list(held[2])
        try:
            seen = {f"{a.catalog}.{a.schema_}".lower() for a in self.g.collector.list_assets(scope)}
        except Exception as e:  # not knowing isn't the same as no access
            log.info("couldn't list what the app can read: %s", scrub_error(e, 200))
            return []
        closed = sorted(found - seen)
        self.g.extras["closed_schemas"] = (key, time.monotonic(), closed)
        return closed

    def job_principal(self) -> str:
        """Who Gaia's jobs run as: GAIA_JOB_PRINCIPAL if set, else the publish job's run_as (D-113)."""
        import os

        if os.environ.get("GAIA_JOB_PRINCIPAL"):
            return os.environ["GAIA_JOB_PRINCIPAL"]
        run_as = getattr(self.g.runtime, "job_run_as", None)
        try:
            who = snapshot.once(("job_run_as",), lambda: run_as(PUBLISH_JOB)) if callable(run_as) else None
        except Exception:
            who = None
        return who or self.g.runtime.current_principal()

    INSPECT_WARNING = (
        "The app can't see every grant, so the REVOKE list may be incomplete. Check with SHOW "
        "GRANTS in the SQL editor."
    )

    def grant_script(
        self, patterns: list[str] | None = None, inspect: bool = False, exclude: list[str] | None = None
    ) -> str:
        """The grants for Gaia's principals and the current scope (or only ``patterns``, less ``exclude`` when what is
        left out isn't saved yet). Runs nothing.

        ``inspect`` reads the current grants (SHOW GRANTS, as the app) to add governed mode's REVOKEs. If any read
        fails, or the app only sees its own grants, no REVOKE is written and the script says why."""
        self._admin("grant_script")
        from gaia.adapters.databricks.grants import grant_script, inspect_grants, scope_grant_script

        app_sp = self.g.runtime.current_principal() if self.g.cfg.adapter == "databricks" else None
        if patterns:
            return scope_grant_script(
                self._leaving_out(exclude),
                self.job_principal(),
                patterns,
                app_principal=app_sp,
                tables=self._known_tables(),
            )
        quarantine: list[Any] = []
        if "pipelines" in self.installed():
            from gaia.services.pipelines.governance import quarantine_tables

            try:
                quarantine = quarantine_tables(self.g)
            except Exception:  # the grants still print; section 8 says the list is missing
                quarantine = []
        current: dict[str, list[tuple[str, str]]] | None = None
        state: list[tuple[str, str]] | None = None
        warning = ""
        if inspect:
            runner = self.g.extras.get("runner")
            try:
                if runner is None:
                    raise RuntimeError("no SQL runner")
                current, state = inspect_grants(runner, self.g.cfg)
                seen = {str(p).lower() for rows in current.values() for p, _ in rows}
                if not seen or seen <= {str(app_sp or "").lower()}:
                    raise RuntimeError("only the app's own grants are visible")
            except Exception as e:
                log.info("grant inspection incomplete: %s", scrub_error(e, 200))
                current, state, warning = None, None, self.INSPECT_WARNING
        cfg = self.g.cfg.model_copy(update={"modules": self.installed()})  # turned on in the app (D-155)
        text = grant_script(
            cfg,
            self.job_principal(),
            app_principal=app_sp,
            quarantine=quarantine,
            current_grants=current,
            state_grants=state,
            tables=self._known_tables(),
        )
        return f"-- {warning}\n{text}" if warning else text

    def _known_tables(self) -> list[str]:
        return [str(r["asset_id"]) for r in self.g.store.select("gaia_assets")]

    def _leaving_out(self, exclude: list[str] | None) -> Any:
        cfg = self.g.cfg
        if exclude is None:
            return cfg
        return cfg.model_copy(update={"scope": cfg.scope.model_copy(update={"exclude": list(exclude)})})

    def grant_reach(
        self, patterns: list[str] | None = None, exclude: list[str] | None = None
    ) -> dict[str, list[str]]:
        """What the page says beside the script. ``partly``: places that are granted table by table; ``chosen_whole``:
        those of them where only the names in ``leaves_out`` are missing. ``also_open``: tables the scope leaves out
        that Gaia can read all the same. ``temporary``: the usual names of temporary tables that are open as well."""
        self._admin("grant_reach")
        from gaia.adapters.databricks.grant_scope import (
            TEMPORARY,
            also_opened,
            by_pattern_only,
            left_out,
            overlap,
            scope_plan,
        )

        cfg = self._leaving_out(exclude).model_copy(update={"modules": self.installed()})
        if patterns:
            cfg = cfg.model_copy(update={"scope": cfg.scope.model_copy(update={"include": patterns})})
        known = self._known_tables()
        plan = scope_plan(cfg, known)
        chosen = [p for p in cfg.scope.exclude if p.lower() not in TEMPORARY]
        own = cfg.model_copy(update={"scope": cfg.scope.model_copy(update={"exclude": chosen})})
        also = also_opened(own, known)
        return {
            "partly": plan.partly,
            "chosen_whole": (whole := by_pattern_only(cfg, plan)),
            "leaves_out": [e for e in left_out(cfg) if any(overlap(e, f"{x}.*") for x in whole)],
            "also_open": also,
            "temporary": [p for p in cfg.scope.exclude if p.lower() in TEMPORARY]
            if len(also_opened(cfg, known)) > len(also)
            else [],
        }

    def grant_links(self) -> dict[str, str]:
        """Workspace pages for the permissions that aren't SQL grants (empty without a workspace)."""
        self._admin("grant_links")
        w = self.g.extras.get("workspace")
        host = str(getattr(getattr(w, "config", None), "host", "") or "").rstrip("/")
        if not host:
            return {}
        cfg = self.g.cfg
        out = {"Open SQL editor": f"{host}/sql/editor"}
        for ep in {cfg.llm.chat_endpoint, cfg.llm.embed_endpoint} - {""}:
            out[f"Model endpoint {ep} (CAN QUERY)"] = f"{host}/ml/endpoints/{ep}"
        wid = str(getattr(cfg.databricks, "warehouse_id", "") or "")
        if wid:
            out["SQL warehouse (CAN USE)"] = f"{host}/sql/warehouses/{wid}"
        return out

    def test_endpoints(self, chat: str, embed: str) -> dict[str, str]:
        """Call each model endpoint once with a tiny request. Endpoint -> "ok" or the error."""
        self._admin("test_endpoints")
        from gaia.factory import make_backend

        cfg = self.g.cfg.model_copy(
            update={"llm": self.g.cfg.llm.model_copy(update={"chat_endpoint": chat, "embed_endpoint": embed})}
        )
        out: dict[str, str] = {}
        try:
            backend = make_backend(cfg, self.g.extras.get("workspace"))
        except Exception as e:
            return {chat or "chat": f"can't connect: {e}"}
        if backend.name == "fake":
            return {chat or "chat": "ok (local demo model, no endpoint to call)"}
        from gaia.llm.gateway import Gateway

        gw = Gateway(backend, self.g.store, cfg.llm, month_used=0)
        try:
            gw.ping(purpose="connection_test")  # logged in gaia_llm_calls like every call (D-132)
            out[chat] = "ok"
        except Exception as e:
            out[chat] = f"failed: {str(e)[:300]}"
        if embed:
            try:
                gw.embed(["ping"], purpose="connection_test")
                out[embed] = "ok"
            except Exception as e:
                out[embed] = f"failed: {str(e)[:300]}"
        return out

    OPTION_KINDS = (
        "chat_endpoints",
        "embed_endpoints",
        "schemas",
        "tables",
        "secret_scopes",
        "secret_keys",
        "principals",
        "service_principals",
    )

    def options(self, kind: str, arg: str = "") -> list[str]:
        """Names Settings offers in its dropdowns. Read from the workspace when there is one, else from what
        Gaia already knows. Empty means "can't list these here", and the field falls back to typing."""
        self._admin("options")
        if kind not in self.OPTION_KINDS:
            raise ValueError(f"unknown option list {kind}")
        w = self.g.extras.get("workspace")
        known = self._known_options(kind)
        if w is None:
            return known
        try:
            listed = self._workspace_options(w, kind, arg)
        except Exception:  # no permission or no network: offer what Gaia knows
            return known
        return sorted(set(listed) | set(known), key=str.lower)

    def _known_options(self, kind: str) -> list[str]:
        if kind in ("schemas", "tables"):
            ids = [str(r["asset_id"]) for r in self.g.store.select("gaia_assets") if r.get("asset_id")]
            if kind == "tables":
                return sorted(set(ids))
            cfg = self.g.cfg
            extra = [
                *cfg.homes(cfg.mapping.target_schema),
                *cfg.homes(cfg.semantics.metric_view_schema),
                *cfg.homes(cfg.quality.corrected_schema),
            ]
            extra += [cfg.pipelines.dev_schema, cfg.pipelines.prod_schema, cfg.governance.policy_schema]
            return sorted({i.rsplit(".", 1)[0] for i in ids} | {x for x in extra if x})
        return []

    @staticmethod
    def _workspace_options(w: Any, kind: str, arg: str) -> list[str]:
        cap = 500
        if kind in ("chat_endpoints", "embed_endpoints"):
            want = "embeddings" if kind == "embed_endpoints" else "chat"
            out = []
            for e in w.serving_endpoints.list():
                task = str(getattr(e, "task", "") or "")
                if not task or want in task or (want == "chat" and "completions" in task):
                    out.append(e.name)
            return out
        if kind == "schemas":
            out = []
            for c in list(w.catalogs.list())[:50]:
                if c.name in DATABRICKS_OWN:
                    continue
                out += [f"{c.name}.{s.name}" for s in w.schemas.list(catalog_name=c.name)]
                if len(out) > cap:
                    break
            return [x for x in out if not x.endswith(".information_schema")]
        if kind == "tables":
            if arg.count(".") != 1:
                return []
            cat, sch = arg.split(".")
            return [f"{arg}.{t.name}" for t in w.tables.list(catalog_name=cat, schema_name=sch)][:cap]
        if kind == "secret_scopes":
            return [s.name for s in w.secrets.list_scopes()]
        if kind == "secret_keys":
            return [s.key for s in w.secrets.list_secrets(arg)] if arg else []
        if kind == "service_principals":
            return [
                str(p.application_id)
                for p in w.service_principals.list(attributes="applicationId,displayName")
                if p.application_id
            ][:cap]
        users = [u.user_name for u in w.users.list(attributes="userName") if u.user_name]
        groups = [g.display_name for g in w.groups.list(attributes="displayName") if g.display_name]
        return (groups + users)[:cap]

    def module_action(
        self, module: str, action: str, purge: bool = False, confirm: str = "", reason: str = ""
    ) -> str | None:
        """Install (its setup job) or uninstall (its teardown job, keeping or dropping its tables).

        Pipelines switched on while Mapping is being set up is written down, and Mapping's setup job starts it:
        ``module_setup.WAITING`` comes back instead of a run id (D-216).

        Dropping tables needs a reason and no legal hold; the teardown job archives them first (D-107)."""
        from gaia.services import retention

        self._admin("module_action")
        if module not in MODULES:
            raise ValueError(
                "only Quality, Mapping, Pipelines, KPIs and Governance are turned on or off here; Core updates "
                "are in Settings → Updates"
            )
        installed = items.installed_modules(self.g.store)
        first = module_setup.NEEDS.get(module)
        waits = action == "install" and first is not None and first not in installed
        if waits and not module_setup.being_set_up(self.g, str(first)):
            raise ValueError("install Mapping first: Pipelines builds approved mappings")
        if action == "uninstall" and module == "mapping" and "pipelines" in installed:
            raise ValueError("remove Pipelines first: its pipelines are built from mappings")
        if action == "uninstall":  # said now, not by a job that fails later
            from gaia.services.discovery import check_uninstall

            check_uninstall(self.g, module)
        params: dict[str, str] | None
        if action == "install":
            need = TARGET_SETTING.get(module)
            if module == "governance" and self.g.cfg.governance.protect_with == "policy_tags":
                need = ("governance.policy_tag_key", "Modules → Governance → Tag your policies look for")
            if need and not _dig(self.g.cfg, need[0]):
                raise ValueError(f"Fill in Settings → {need[1]} first.")
            job, params = f"gaia-{module}-setup", None
        elif action == "uninstall":
            expected = f"purge {module}" if purge else module
            if confirm.strip().lower() != expected:
                raise ValueError(f'type "{expected}" to confirm')
            job, params = f"gaia-{module}-teardown", {"purge": "false"}
            if purge:
                if not reason.strip():
                    raise ValueError("Enter why the tables are being deleted. It is saved in the audit log.")
                retention.require_no_legal_hold(
                    self.g, f"delete {module}'s tables. You can still remove the module and keep its tables"
                )
                params = {"purge": "true", "reason": reason.strip(), "requested_by": self.actor.name}
        else:
            raise ValueError(f"unknown action {action}")
        run_id = module_setup.WAITING if waits else self.g.runtime.trigger_job(job, params)
        if not run_id:
            raise ValueError(_job_missing(job))
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="module",
            entity_id=module,
            action=f"{action}{' purge' if purge else ''}",
            after={
                "job": job,
                **({"waits_for": first} if waits else {"run_id": run_id}),
                **({"reason": reason.strip()} if purge else {}),
            },
            reason=reason.strip() or None,
        )
        return run_id

    # -- Setup and updates in the app (D-155) -----------------------------------------------------------
    def _setup_admin(self) -> bool:
        """Admin before setup too: gaia.yaml's admin roles or audit.admin_group, then gaia_roles once it exists."""
        from gaia.services import roles

        me = self._me()
        cfg = self.base_cfg
        # An admin of every table: setup, updates and a demo reset reach all of them (D-194).
        admins = {
            str(r.principal).lower() for r in cfg.roles if r.role == "admin" and roles.everywhere(r.scope)
        }
        if cfg.audit.admin_group.strip():
            admins.add(cfg.audit.admin_group.strip().lower())
        if me & admins:
            return True
        try:
            return self.is_admin()
        except Exception:  # no roles table yet
            return False

    def can_finish_setup(self) -> bool:
        return self._setup_admin()

    def setup_state(self) -> dict[str, Any]:
        """Before Gaia opens: ``what`` is under way (``setup`` or ``reset``) and its ``state``: ``ready`` to start,
        ``running``, or ``failed`` with a ``detail``. Read from the job's newest run, so a reload or another
        person sees the same."""
        from gaia.demo import reset

        def newest(job: str) -> dict[str, Any]:
            return self.g.runtime.last_run(job) or {}

        minutes = self.demo_reset_unfinished()
        run = newest(reset.JOB) if minutes is not None or self.demo_selected() else {}
        if minutes is not None or run.get("state") in ("queued", "running"):
            busy = run["state"] in ("queued", "running") if run else (minutes or 0) < RESET_SLOW_MINUTES
            return {"what": "reset", **run, "state": "running" if busy else "failed", "job": reset.JOB}
        run = newest(CORE_SETUP_JOB)
        state = {"queued": "running", "running": "running", "failed": "failed"}.get(
            str(run.get("state")), "ready"
        )
        return {"what": "setup", **run, "state": state, "job": CORE_SETUP_JOB}

    def job_busy(self, job: str) -> bool | None:
        """Whether a run of the job is going; None when that can't be read."""
        run = self.g.runtime.last_run(job)
        return None if run is None else run.get("state") in ("queued", "running")

    def finish_setup(self) -> str | None:
        """Start core setup from the app when the installer didn't finish it. Returns the run id."""
        if not self._setup_admin():
            raise self._deny("finish_setup", "admin", "only a Gaia admin can finish setup", "module", "core")
        if self.setup_done():
            raise ValueError("Gaia is already set up; updates are in Settings → Updates")
        if self.no_answer:
            raise ValueError("Databricks isn't responding, so the setup status is unknown. Try again later.")
        now = self.setup_state()
        if now["what"] == "reset":  # two jobs making the same tables get in each other's way
            raise ValueError("The demo is being reset. Gaia's tables are recreated automatically.")
        if now["state"] == "running":
            raise ValueError("Setup is already running.")
        run_id = self.g.runtime.trigger_job(CORE_SETUP_JOB)
        if not run_id:
            raise ValueError(
                "The setup job isn't deployed. Ask whoever installed Gaia to run the installer again."
            )
        try:  # before first setup there is no audit table; the run record keeps requested_by (D-155)
            items.audit(
                self.g.store,
                actor=self.actor.name,
                actor_type=ActorType.USER,
                entity_type="module",
                entity_id="core",
                action="finish_setup",
                after={"job": CORE_SETUP_JOB, "run_id": run_id},
            )
        except Exception as e:
            log.warning(
                "finish setup by %s (run %s) not in the audit log yet: %s", self.actor.name, run_id, e
            )
        return run_id

    # -- Reset the demo (D-195) ---------------------------------------------------------------------------
    def demo_selected(self) -> bool:
        """Every table Gaia is pointed at is in the demo catalog. Decides what the menu shows, nothing else."""
        from gaia.demo import reset

        return self.g.cfg.adapter == "databricks" and reset.selected(self.g.cfg)

    def demo_reset(self) -> dict[str, Any]:
        """Why the demo can't be reset now (empty = it can), and how the last reset went."""
        self._admin("reset_demo")
        from gaia.demo import reset

        why = reset.problems(self.g, in_app=True)
        deployed = getattr(self.g.runtime, "job_id", None)
        if not why and callable(deployed) and deployed(reset.JOB, strict=True) is None:
            why = [f"The {reset.JOB} job isn't deployed. Ask whoever installed Gaia to deploy it."]
        rows = self.g.store.select(
            "gaia_audit_log",
            {"entity_type": reset.ENTITY, "entity_id": reset.ENTITY_ID},
            order_by="event_at DESC",
            limit=20,
        )
        last = next((r for r in rows if r.get("action") == "demo_reset"), None)
        asked = next((r for r in rows if r.get("outcome") == "done" and r is not last), None)
        run: dict[str, Any] | None = None
        if asked and (last is None or str(asked["event_at"]) > str(last["event_at"])):
            run_id = str((json.loads(asked.get("after_json") or "{}") or {}).get("run_id") or "")
            status = getattr(self.g.runtime, "run_status", None)
            run = (status(run_id) if run_id and callable(status) else None) or {"state": "started"}
            mine = self.g.store.select(
                "gaia_runs", {"job": reset.JOB, "correlation_id": asked.get("correlation_id")}
            )
            if mine and mine[0].get("status") == "failed":
                error = str(mine[0].get("error") or "").strip()
                at = error.rfind("DemoRefused: ")
                detail = error[at + len("DemoRefused: ") :] if at >= 0 else error_of_trace(error)
                run = {"state": "failed", "detail": detail}
            run = {**run, "at": asked["event_at"], "by": asked.get("actor")}
        done = {**json.loads(last.get("after_json") or "{}"), "at": last["event_at"]} if last else None
        return {"problems": why, "phrase": reset.PHRASE, "run": run, "last": done}

    def reset_demo(self, confirm: str, note: str = "") -> str:
        """Start the demo over. The job checks everything again before it deletes anything. Returns the run id."""
        self._admin("reset_demo")
        from gaia.demo import reset
        from gaia.domain import audit_context
        from gaia.services.platform_writes import platform_write

        if confirm.strip().lower() != reset.PHRASE:
            raise ValueError(f'Type "{reset.PHRASE}" to confirm.')
        state = self.demo_reset()
        if state["problems"]:
            raise ValueError("The demo can't be reset. " + " ".join(state["problems"]))
        if (state["run"] or {}).get("state") in ("queued", "running"):
            raise ValueError("A reset is already running.")
        with (
            audit_context.bind(correlation_id=audit_context.new_id()),
            platform_write(
                self.g.store,
                actor=self.actor.name,
                actor_type=ActorType.USER,
                entity_type=reset.ENTITY,
                entity_id=reset.ENTITY_ID,
                op=reset.OP,
                target={"object": f"catalog {reset.CATALOG}", "kind": "demo"},
                intended={"job": reset.JOB, "note": note.strip()},
            ) as w,
        ):
            run_id = self.g.runtime.trigger_job(reset.JOB, {"confirm": reset.CONFIRM}, strict=True)
            if not run_id:
                raise ValueError(
                    f"The {reset.JOB} job isn't deployed. Ask whoever installed Gaia to deploy it."
                )
            w.note(run_id=run_id)
        return run_id

    def demo_reset_unfinished(self) -> float | None:
        """Minutes since a reset began replacing Gaia's own tables, while they aren't back; None otherwise."""
        from gaia.demo import reset

        try:
            u = reset.unfinished(self.g)
            if u is None:
                return None
            began = datetime.strptime(u.started, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            return max(0.0, (datetime.now(UTC) - began).total_seconds() / 60)
        except Exception as e:
            log.warning("couldn't tell whether a demo reset is under way: %s", scrub_error(e))
            return None

    def continue_demo_reset(self) -> str:
        """Run a reset that stopped halfway again. Gaia's roles table may be gone, so gaia.yaml's admins decide."""
        if not self._setup_admin():
            raise self._deny("reset_demo", "admin", "only a Gaia admin can reset the demo", "demo", "reset")
        from gaia.demo import reset

        if self.demo_reset_unfinished() is None:
            raise ValueError("No reset is waiting to be finished.")
        if self.job_busy(reset.JOB):
            raise ValueError("The reset is still running.")
        run_id = self.g.runtime.trigger_job(reset.JOB, {"confirm": reset.CONFIRM}, strict=True)
        if not run_id:
            raise ValueError(f"The {reset.JOB} job isn't deployed. Ask whoever installed Gaia to deploy it.")
        return run_id

    def updates(self, schedules: bool = True) -> dict[str, Any]:
        """For core and each installed module: installed version, this code's version and pending migrations;
        with ``schedules``, also jobs whose schedule differs from the saved one (reads each job)."""
        self._admin("updates")
        from gaia import __version__
        from gaia.migrations import current_version, list_migrations

        store = self.g.store
        rows = store.select("gaia_install") if store.table_exists("gaia_install") else []
        out = []
        for m in ["core", *[x for x in MODULES if x in self.installed()]]:
            mine = [r for r in rows if r.get("module") == m]
            latest_row = max(mine, key=lambda r: int(r.get("migration_version") or 0), default={})
            try:
                migs = list_migrations(store.dialect, m)
            except FileNotFoundError:
                migs = []
            cur = current_version(store, m)
            pending = [x.path.name for x in migs if x.number > cur]
            audit_admin = m == "core" and bool(self.g.cfg.audit.audit_schema) and _touches_audit(migs, cur)
            installed_v = str(latest_row.get("version") or "")
            newer = bool(installed_v) and _version(__version__) > _version(installed_v)
            out.append(
                {
                    "module": m,
                    "installed_version": installed_v,
                    "code_version": __version__,
                    "migration_version": cur,
                    "latest_migration": max((x.number for x in migs), default=0),
                    "pending": pending,
                    "code_newer": newer,
                    "needs_update": bool(pending) or newer,
                    "audit_admin": audit_admin,
                }
            )
        from gaia.services import schedules as sched

        drift: list[dict[str, Any]] = []
        if schedules:
            try:
                drift = sched.drift(self.g)
            except Exception:
                drift = []
        return {"modules": out, "schedules_drift": drift, "pending": any(r["needs_update"] for r in out)}

    def last_setup_run(self, module: str = "core") -> dict[str, Any] | None:
        """The latest setup run for ``module``, with its platform state when readable: one the app started, or a
        later one that a deployment did."""
        self._admin("updates")
        ran = self.last_run(CORE_SETUP_JOB) if module == "core" else None
        by_job = (
            {
                "run_id": str(ran["run_id"]),
                "at": ran.get("started_at"),
                "state": {"succeeded": "done", "failed": "failed"}.get(str(ran["status"]), "running"),
            }
            if ran
            else None
        )
        if not self.g.store.table_exists("gaia_audit_log"):
            return by_job
        rs = [
            r
            for r in self.g.store.select(
                "gaia_audit_log",
                {"entity_type": "module", "entity_id": module},
                order_by="event_at DESC",
                limit=20,
            )
            if r.get("action") in ("upgrade", "finish_setup", "install")
        ]
        asked = str(canonical_time(rs[0].get("event_at")) or "") if rs else ""
        if not rs or (by_job and str(canonical_time(by_job["at"]) or "") > asked):
            return by_job
        run_id = str(json.loads(rs[0].get("after_json") or "{}").get("run_id") or "")
        if not run_id:
            return by_job
        status = getattr(self.g.runtime, "run_status", None)
        state = status(run_id) if callable(status) else None
        return {"run_id": run_id, "at": rs[0].get("event_at"), **(state or {"state": "started"})}

    def modules_ahead(self) -> None:
        """Fetch together what ``last_module_action`` reads for each module."""
        reads = [module_setup.last_read(x) for x in MODULES]
        snapshot.together(self.g.store, reads)

    def last_module_action(self, module: str) -> dict[str, Any] | None:
        """The latest time ``module`` was turned on or off here, with its job's state when readable."""
        self._admin("settings")
        return module_setup.last_action(self.g, module)

    def apply_update(self, module: str = "core", force: bool = False) -> str | None:
        """Run a module's setup job to apply the deployed code's migrations (core first)."""
        self._admin("apply_update")
        if module != "core" and module not in self.installed():
            raise ValueError(f"{module} isn't turned on; turn it on in Settings → Modules")
        state = {r["module"]: r for r in self.updates(schedules=False)["modules"]}
        row = state.get(module) or {}
        if module != "core" and state.get("core", {}).get("needs_update"):
            raise ValueError("Update Core first")
        if not row.get("needs_update") and not force:
            raise ValueError(f"{module} is up to date")
        job = CORE_SETUP_JOB if module == "core" else f"gaia-{module}-setup"
        run_id = self.g.runtime.trigger_job(job)
        if not run_id:
            raise ValueError(_job_missing(job))
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="module",
            entity_id=module,
            action="upgrade",
            after={
                "job": job,
                "run_id": run_id,
                "from_version": row.get("installed_version"),
                "to_version": row.get("code_version"),
                "pending": row.get("pending", []),
                "forced": bool(force and not row.get("needs_update")),
            },
        )
        return run_id

    # -- Secrets (values go to Databricks secrets only, D-155) --------------------------------------------
    def secret_scope(self) -> str:
        import os

        return os.environ.get("GAIA_SECRET_SCOPE", "").strip() or "gaia"

    def set_secret(self, key: str, value: str) -> str:
        """Write a secret value to Gaia's scope. Never stored, logged or echoed; returns the reference."""
        import re

        from gaia.services.platform_writes import platform_write

        self._admin("set_secret")
        key = (key or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key):
            raise ValueError("Use letters, digits, '.', '_' or '-' for the key name (up to 64).")
        if not value:
            raise ValueError("Enter the value to save.")
        if len(value.encode("utf-8")) > 10_000:
            raise ValueError("The value is too long (10 KB at most).")
        put = getattr(self.g.runtime, "put_secret", None)
        if not callable(put):
            raise ValueError("Secrets can't be saved in this installation.")
        scope = self.secret_scope()
        try:
            with platform_write(
                self.g.store,
                actor=self.actor.name,
                actor_type=ActorType.USER,
                entity_type="secret",
                entity_id=f"{scope}/{key}",
                op="secret_put",
                target={"scope": scope, "key": key},
            ):
                try:
                    put(scope, key, value)
                except Exception as e:  # redact before the failed row is written: the value is never logged
                    raise RuntimeError(f"{type(e).__name__}: {str(e).replace(value, '<value>')}") from None
        except Exception as e:
            raise ValueError(f"Couldn't save the secret: {scrub_error(e, 300)}") from None
        return "{{secrets/" + scope + "/" + key + "}}"

    # -- Audit actions (admins) ---------------------------------------------------------------------------
    def acknowledge_finding(self, finding_id: str, reason: str) -> dict[str, Any]:
        """Accept an open audit finding with a reason. Gaia checks again first; it's never accepted blind."""
        from gaia.jobs.core import audit_checks
        from gaia.services import audit_chain, audit_view

        self._admin("audit_ack")
        if not reason.strip():
            raise ValueError("Enter why this finding is accepted. It is saved in the audit log.")
        a = self.g.cfg.audit
        f = audit_chain.acknowledge(
            self.g.store,
            finding_id.strip(),
            actor=self.actor,
            reason=reason.strip(),
            lag=timedelta(hours=a.seal_lag_hours),
            admin_group=a.admin_group,
            anchor_path=a.anchor_path,
            checks=audit_checks(self.g),
            run_timeout=timedelta(hours=a.run_timeout_hours),
            reconcile_since=a.reconcile_since,
        )
        # counted again: another admin may have accepted one meanwhile, and one acceptance can cover two rows
        left = len(audit_view.integrity(self.g.store, self.g).get("open_findings") or [])
        return {"finding_id": f.finding_id, "kind": f.kind, "subject": f.subject, "left": left}

    def archive_manifests(self) -> dict[str, Any]:
        """The archive's manifests, newest first, or why the app can't read it."""
        self._audit_guard("archive_manifests")
        root, fs, why = self._archive_fs()
        if fs is None:
            return {"root": root, "manifests": [], "note": why}
        from gaia.services import archive

        try:
            names = archive.manifests(root, fs)
        except Exception as e:
            return {
                "root": root,
                "manifests": [],
                "note": f"Gaia's app can't read {root}: {scrub_error(e, 200)}",
            }
        return {"root": root, "manifests": list(reversed(names)), "note": ""}

    def _archive_fs(self) -> tuple[str, Any, str]:
        from gaia.services import archive

        root = archive.archive_root(self.g)
        if self.g.cfg.adapter != "databricks":
            return root, archive.LocalFS(), ""
        w = self.g.extras.get("workspace")
        if w is None or not root.startswith("/Volumes/"):
            return root, None, f"Gaia's app can't read {root}; ask an admin to check it with the archive job."
        from gaia.adapters.databricks.files import VolumeFS

        return root, VolumeFS(w), ""

    def verify_archive(self, manifest: str | None = None) -> dict[str, Any]:
        """Re-hash one archive day (default: the newest) against its manifest and seal; logged."""
        from gaia.services import archive

        self._audit_guard("audit_archive_verify", manifest or "")
        root, fs, why = self._archive_fs()
        if fs is None:
            return {"ok": False, "problems": [why], "manifests": [], "checked": False}
        if not manifest:
            names = archive.manifests(root, fs)
            manifest = names[-1] if names else None
        res = archive.verify_archive(root, self.g.store, fs=fs, manifest=manifest)
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="archive",
            entity_id=manifest or root,
            action="archive_verify",
            after={"ok": res["ok"], "files": len(res["manifests"]), "problems": res["problems"][:20]},
            outcome="ok" if res["ok"] else "failed",
        )
        return {**res, "checked": True}

    def _who_may(self, fmt: str) -> list[dict[str, Any]]:
        """Who has which role and which access changes are in force, as files of the whole download."""
        from gaia.services import audit_view

        held = [
            {
                "principal": r["principal"],
                "role": r["role"],
                "tables": r.get("scope_pattern"),
                "given_by": r.get("created_by"),
                "given_at": str(r.get("created_at") or ""),
            }
            for r in self.g.store.select("gaia_roles", order_by="principal")
        ]
        kept = [
            {
                "table": r["asset_id"],
                "column": r.get("column_name"),
                "change": r["title"],
                "who_sees_what": r.get("summary"),
                "approved_by": r.get("reviewer"),
                "in_place_since": str(r.get("published_at") or ""),
            }
            for r in self._kept(self._controls())
        ]
        return [
            {
                "file": f"gaia_audit_{name}.{fmt}",
                "source": name,
                "table": table,
                "format": fmt,
                "rows": len(rows),
                "data": audit_view.SERIALIZERS[fmt](rows),
            }
            for name, table, rows in (
                ("roles", "gaia_roles", held),
                ("access_in_place", "gaia_gov_controls", kept),
            )
        ]

    def audit_download_all(
        self, filters: dict[str, Any] | None = None, fmt: str = "csv", file_name: str = ""
    ) -> bytes:
        """Every audit source plus integrity and a manifest, as one zip; logged once in the export log."""
        import io
        import zipfile

        from gaia.services import audit_view

        self._audit_guard("audit_download_all")
        if fmt not in ("csv", "json"):
            raise ValueError("download as csv or json")
        f = audit_view.AuditFilters.from_dict(filters)
        files = [*audit_view.export_files(self.g, f, fmt), *self._who_may(fmt)]
        manifest = audit_view.export_manifest(
            self.g, files, f, actor=self.actor.name, channel="app", ctx=audit_context.current()
        )
        mdata = audit_view.manifest_bytes(manifest)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for x in files:
                data = x["data"].encode("utf-8") if isinstance(x["data"], str) else x["data"]
                z.writestr(x["file"], data)
            z.writestr("manifest.json", mdata)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return self._export(
            what="audit_export_all",
            fmt="zip",
            file_name=file_name or f"gaia_audit_export_{stamp}.zip",
            content=buf.getvalue(),
            items_=[
                {
                    "type": "audit_query",
                    "files": [x["file"] for x in files],
                    "filters": f.to_dict(),
                    "manifest_sha256": hashlib.sha256(mdata).hexdigest(),
                }
            ],
            includes_values=False,
        )

    # -- Schedules (applied by the job principal, D-155) ---------------------------------------------------
    def schedules(self) -> dict[str, Any]:
        self._admin("schedules")
        from gaia.services import schedules

        return {"jobs": schedules.rows(self.g), "last_applied": schedules.last_applied(self.g)}

    def save_schedules(self, values: dict[str, Any], note: str = "") -> str | None:
        """Save job schedules (versioned settings), then start the job that applies them."""
        from gaia.services import schedules

        self._admin("save_schedules")
        unknown = set(values) - set(schedules.SCHEDULED)
        if unknown:
            raise ValueError(f"not a scheduled Gaia job: {', '.join(sorted(unknown))}")
        current = {k: v.model_dump() for k, v in self.g.cfg.schedules.items()}
        self.g.cfg = settings_svc.save(
            self.g.store, self.base_cfg, "schedules", {**current, **values}, self.actor.name, note
        )
        run_id = self.g.runtime.trigger_job(schedules.SETUP_JOB)
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="job",
            entity_id=schedules.SETUP_JOB,
            action="start",
            after={"run_id": run_id, "jobs": sorted(values)},
        )
        return run_id

    def retention_sql(self, days: int) -> str:
        """ALTER TABLE lines that keep the evidence tables' Delta history longer. Runs nothing."""
        self._admin("retention_sql")
        from gaia.adapters.databricks.sql import quote_name
        from gaia.domain.evidence import APPEND_ONLY_TABLES, RETAINED_TABLES, RETENTION_DAYS

        days = max(int(days), RETENTION_DAYS)
        cfg = self.g.cfg
        home = (cfg.state.catalog, cfg.state.schema_)
        audit = tuple(cfg.audit.audit_schema.split(".", 1)) if cfg.audit.audit_schema else home
        props = (
            f"'delta.logRetentionDuration' = 'interval {days} days', "
            f"'delta.deletedFileRetentionDuration' = 'interval {days} days'"
        )
        lines = [f"-- Keep {days} days of Delta history on Gaia's evidence tables. Run as the tables' owner."]
        for t in RETAINED_TABLES:
            cat, sch = audit if t in APPEND_ONLY_TABLES else home
            lines.append(f"ALTER TABLE {quote_name(cat, sch, t)} SET TBLPROPERTIES ({props});")
        return "\n".join(lines) + "\n"

    def legal_hold(self) -> bool:
        from gaia.services.retention import legal_hold_on

        return legal_hold_on(self.g)

    def audit_status(self, near: Callable[[Any], str] | None = None) -> str:
        """The latest nightly audit check, in a sentence. ``near``: says a time in the reader's own time zone."""
        if not self.g.store.table_exists("gaia_audit_log"):
            return "Not checked yet."
        rows = self.g.store.select(
            "gaia_audit_log",
            {"entity_type": "audit_chain", "entity_id": "verify"},
            order_by="event_at DESC",
            limit=1,
        )
        if not rows:
            return "Not checked yet."
        r = rows[0]
        at = r.get("event_at")
        when = near(at) if near else f"on {str(at or '')[:10]} (UTC)"
        after = _loads(r.get("after_json"), {})
        if r.get("action") == "verify_passed":
            accepted = after.get("acknowledged")
            n_acc = len(accepted) if isinstance(accepted, list) else 0
            return f"Last check passed {when}" + (
                f", with {_n(n_acc, 'accepted finding')} still listed." if n_acc else "."
            )
        n = after.get("problems", "some")
        return f"Last check found {_n(n, 'problem')} {when}."

    # -- Audit (auditors and admins, D-144..D-147) ---------------------------------------------------
    def _audit_guard(self, action: str, entity_id: str = "") -> None:
        if not self.can_audit():
            raise self._deny(
                action,
                "auditor, security or admin",
                "Only auditors, admins and people with the security role see the audit log.",
                "audit",
                entity_id,
            )

    def audit_sources(self) -> dict[str, str]:
        """Source key -> label, in screen order."""
        from gaia.services import audit_view

        return {k: s.label for k, s in audit_view.SOURCES.items()}

    def _audit_logged(self, entity_id: str, detail: dict[str, Any], rows: int) -> None:
        """One access row per distinct view in this session (fails closed: nothing shown if it can't be written)."""
        from gaia.services import masking_window

        st = masking_window.current(self.g)
        key = json.dumps(detail, sort_keys=True, default=str)
        access_log.record_view(
            self.g.store,
            self.actor,
            purpose="audit_view",
            entity_type="audit",
            entity_id=entity_id,
            shown=[],
            row_count=rows,
            masking_on=st.on,
            masking_off_id=st.masking_off_id,
            detail=detail,
            dedupe_extra=hashlib.sha256(key.encode()).hexdigest(),
        )

    def audit_view(
        self,
        source: str,
        filters: dict[str, Any] | None = None,
        page: int = 1,
        page_size: int = 50,
        sort: str | None = None,
        desc: bool = True,
    ) -> dict[str, Any]:
        """One page of an audit source, values withheld; the view is logged (purpose ``audit_view``)."""
        from gaia.services import audit_view

        self._audit_guard("audit_view", source)
        f = audit_view.AuditFilters.from_dict(filters)
        pg = audit_view.query(
            self.g.store,
            source,
            f,
            page=page,
            page_size=page_size,
            sort=sort,
            desc=desc,
            names=self.audit_item_names,
        )
        detail = {
            "source": source,
            "filters": f.to_dict(),
            "page": pg.page,
            "page_size": page_size,
            "sort": sort,
            "desc": desc,
            "total": pg.total,
        }
        self._audit_logged(source, detail, len(pg.rows))
        return {
            "rows": pg.rows,
            "total": pg.total,
            "page": pg.page,
            "pages": pg.pages,
            "columns": pg.columns,
            "first_at": pg.first_at,
            "last_at": pg.last_at,
        }

    def audit_item_names(self, rows: list[Row]) -> dict[tuple[str, str], str]:
        """(item type, id) -> what the item is about, for the ids people can't read. Tables, columns and names
        only: a description or a rule's text can quote a value, so those are never used."""
        if not self.can_audit():
            return {}
        want: dict[str, set[str]] = {}
        jobs: dict[tuple[str, str], str] = {}
        for r in rows:
            kind, id_ = str(r.get("entity_type") or ""), str(r.get("entity_id") or "")
            if kind == "job" and (known := next((j for j in RUNNABLE_JOBS if j.job == id_), None)):
                jobs[(kind, id_)] = known.label
            if id_ and kind in (*items.ITEM_TYPES, *_NAMED_BY):
                want.setdefault(kind, set()).add(id_)
        out = jobs
        for kind, ids in want.items():
            t = items.ITEM_TYPES.get(kind)
            table, col = _NAMED_BY[kind] if t is None else (t.table, t.id_col)
            with contextlib.suppress(Exception):  # a module that was never set up: its ids stay as they are
                for r in sorted(
                    self.g.store.select(table, {col: sorted(ids)}), key=lambda r: int(r.get("version") or 0)
                ):
                    if name := _audit_name(kind, r):
                        out[(kind, str(r[col]))] = name
        return out

    def audit_integrity(self) -> dict[str, Any]:
        """Verify and seal status, findings, unconfirmed changes, archive and masking (logged as a view)."""
        from gaia.services import audit_view

        self._audit_guard("audit_view", "integrity")
        out = audit_view.integrity(self.g.store, self.g)
        self._audit_logged("integrity", {"source": "integrity"}, len(out.get("open_findings") or []))
        return out

    def audit_download(
        self, source: str, filters: dict[str, Any] | None = None, fmt: str = "csv", file_name: str = ""
    ) -> bytes:
        """A whole audit source as CSV or JSON (integrity: JSON only), logged in the export log."""
        from gaia.services import audit_view

        self._audit_guard("audit_download", source)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        f = audit_view.AuditFilters.from_dict(filters)
        if source == "integrity":
            fmt = "json"
            content = audit_view.to_json(audit_view.integrity(self.g.store, self.g))
            n = 1
        else:
            if fmt not in ("csv", "json"):
                raise ValueError("download as csv or json")
            rows = audit_view.rows_all(self.g.store, source, f, names=self.audit_item_names)
            if source == "changes":
                called = self.audit_item_names(rows)
                rows = [
                    {
                        **r,
                        "item_name": called.get(
                            (str(r.get("entity_type") or ""), str(r.get("entity_id") or "")), ""
                        ),
                    }
                    for r in rows
                ]
            content = audit_view.SERIALIZERS[fmt](rows)
            n = len(rows)
        return self._export(
            what=f"audit_{source}",
            fmt=fmt,
            file_name=file_name or f"gaia_audit_{source}_{stamp}.{fmt}",
            content=content,
            items_=[{"type": "audit_query", "source": source, "filters": f.to_dict(), "rows": n}],
            includes_values=False,
        )

    def evidence_pack(self, item_type: str, item_id: str) -> bytes:
        """The item's evidence pack (zip, no values), logged in the export log (D-147)."""
        from gaia.services import evidence_pack

        self._audit_guard("evidence_pack", f"{item_type}:{item_id}")
        res = evidence_pack.build(self.g, item_type, item_id, actor=self.actor.name)
        return self._export(
            what="evidence_pack",
            fmt="zip",
            file_name=res.file_name,
            content=res.data,
            items_=[{"type": item_type, "id": item_id, "version": res.manifest["item"]["current_version"]}],
            includes_values=False,
        )

    # -- masking off (admins, D-150) -------------------------------------------------------------------
    def masking_state(self) -> dict[str, Any]:
        from gaia.services import masking_window

        st = masking_window.refresh(self.g)
        return {**st.as_dict(), "max_hours": int(self.g.cfg.privacy.masking_off_max_hours)}

    def masking_windows(self, limit: int = 20) -> list[Row]:
        from gaia.services import masking_window

        self._admin("masking_windows")
        return masking_window.windows(self.g.store, limit=limit)

    def turn_masking_off(
        self, reason: str, hours: float | None = None, approved_by: str = ""
    ) -> dict[str, Any]:
        from gaia.services import masking_window

        if not self.is_admin():
            raise self._deny(
                "masking_off", "admin", "only admins turn masking off", "settings", "privacy.mask_pii"
            )
        who, me = approved_by.strip().lower(), self.actor.name.lower()
        if not self.alone():
            if not who or who in (me, me.split("@")[0]):
                raise ValueError("Enter the person who agreed. It has to be someone other than you.")
            if who not in {str(x["name"]).lower() for x in self.users()["people"]}:
                raise ValueError("Choose someone who has a role in Gaia, so the log names a real person.")
        st = masking_window.turn_off(self.g, self.actor, reason=reason, hours=hours, approved_by=approved_by)
        masking_window.refresh(self.g, force=True)
        return st.as_dict()

    def turn_masking_on(self, reason: str = "") -> dict[str, Any]:
        from gaia.services import masking_window

        if not self.is_admin():
            raise self._deny(
                "masking_on", "admin", "only admins change masking", "settings", "privacy.mask_pii"
            )
        st = masking_window.turn_on(self.g, self.actor, reason=reason)
        masking_window.refresh(self.g, force=True)
        return st.as_dict()

    # -- glossary (spec 11.5) ------------------------------------------------------------------------
    def glossary(self) -> list[Row]:
        from gaia.services.semantics.glossary import GLOSSARY_VIEW, refresh_glossary_view

        if not self.g.store.table_exists(GLOSSARY_VIEW):
            refresh_glossary_view(self.g.store)
        rows = self.g.store.select(GLOSSARY_VIEW, order_by="term")
        also = {
            str(t["term"]): ", ".join(str(x) for x in items.loads(t.get("synonyms_json"), []) or [])
            for t in self.g.store.select("gaia_glossary_terms")
        }  # the view leaves the other names out
        return [
            {**r, "synonyms": also.get(str(r["term"]), "")} if r["kind"] == "glossary" else r for r in rows
        ]

    def can_edit_glossary(self) -> bool:
        return bool(self.roles() & {Role.ADMIN, Role.ENGINEER, Role.OWNER})

    def _glossary_guard(self, action: str = "glossary") -> None:
        if not self.can_edit_glossary():
            raise self._deny(
                action, "admin, engineer or owner", "only admins, engineers and owners change the glossary"
            )

    def import_glossary(self, csv_text: str) -> int:
        from gaia.services.semantics.glossary import import_glossary

        self._glossary_guard("import_glossary")
        return import_glossary(self.g, csv_text, actor=self.actor.name, source="app import")

    def save_term(self, term: str, definition: str, synonyms: str = "", owner: str = "") -> int:
        """Add or replace one business term (same path as a one-row CSV import)."""
        import csv
        import io

        if not term.strip() or not definition.strip():
            raise ValueError("A term needs a name and a definition.")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["term", "definition", "synonyms", "owner"])
        if not owner.strip():  # whoever adds a term answers for it, and a change keeps the owner it has
            was = self.g.store.select("gaia_glossary_terms", {"term": term.strip()})
            owner = str((was[0].get("owner") if was else "") or self.actor.name)
        w.writerow([term.strip(), definition.strip(), synonyms.strip(), owner.strip()])
        return self.import_glossary(buf.getvalue())

    def delete_term(self, term: str) -> None:
        self._glossary_guard("delete_term")
        prior = self.g.store.select("gaia_glossary_terms", {"term": term})
        items.logged_change(
            self.g.store,
            lambda: self.g.store.delete("gaia_glossary_terms", {"term": term}),
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="glossary_term",
            entity_id=term,
            action="delete",
            before={k: prior[0].get(k) for k in ("definition", "synonyms_json", "owner", "source")}
            if prior
            else None,
        )

    # -- business ownership (D-074) -----------------------------------------------------------------
    def ownership(self) -> dict[str, Any]:
        """Domains, plus the in-scope tables no domain covers yet. ``places``: where those are, which before the
        first read is what was chosen. ``empty``: the patterns no table is in."""
        doms, tables = self.g.cfg.ownership.domains, self.assets()
        uncovered = [a for a in tables if domain_for(self.g, a) is None]
        chosen = [] if tables else list(self.g.cfg.scope.include)
        places = {a.rsplit(".", 1)[0] for a in uncovered}
        places |= {
            x.rsplit(".", 1)[0] for x in map(_whole, chosen) if x != "*" and domain_for(self.g, x) is None
        }
        empty = {p for d in doms for p in d.tables if tables and not any(_fits(t, p) for t in tables)}
        return {
            "domains": [d.model_dump() for d in doms],
            "uncovered": uncovered,
            "tables": len(tables),
            "places": sorted(places),
            "empty": empty,
        }

    def area_tables(self, patterns: Iterable[str]) -> list[str]:
        """An area's tables as full patterns. A short name, such as ``crm``, becomes the one place it fits among what
        Gaia reads. One that fits none or several is refused, with what there is to choose from."""
        read = [_whole(x) for x in (self.assets() or self.g.cfg.scope.include)]
        spots: dict[str, set[str]] = {}
        for x in read:
            if x.count(".") != 2:
                continue
            cat, sch, table = x.split(".")
            whole: dict[str, tuple[str, ...]] = {f"{cat}.*": (cat, f"{cat}.*")}
            if sch != "*":
                whole[f"{cat}.{sch}.*"] = (sch, f"{sch}.*", f"{cat}.{sch}")
            if table != "*":
                whole[x] = (table, f"{sch}.{table}")
            for full, names in whole.items():
                for name in names:
                    spots.setdefault(name.lower(), set()).add(full)
        out: list[str] = []
        for p in patterns:
            if any(_fits(x, p) for x in read) or p.count(".") >= 2 or not read:
                out.append(p)  # a full name may be for tables Gaia reads later
                continue
            fits = sorted(spots.get(p.lower(), ()))
            if len(fits) != 1:
                have = fits or sorted({f"{x.rsplit('.', 1)[0]}.*" for x in read if x.count(".") == 2})
                raise ValueError(
                    (f"“{p}” fits more than one place" if fits else f"Gaia reads no table called “{p}”")
                    + f". Enter the full name, such as {_few([x.removesuffix('.*') for x in have])}."
                )
            out.append(fits[0])
        return list(dict.fromkeys(out))

    def owner_of(self, asset: str) -> Ownership:
        return owner_for(self.g, asset)

    def catalog_owner(self, patterns: list[str]) -> str:
        """Who owns most of the tables under these patterns in the catalog: a person or a group to suggest as an
        area's owner. Empty when nobody is known, or only a service principal."""
        owners = Counter(
            str(r.get("owner") or "").strip()
            for r in self.g.store.select("gaia_assets", {"in_scope": True})
            if any(
                fnmatch.fnmatch(str(r["asset_id"]).lower(), p.strip().lower()) for p in patterns if p.strip()
            )
        )
        people = [(n, x) for x, n in owners.items() if x and ("@" in x or is_group(x))]
        return max(people, key=lambda p: (p[0], p[1]))[1] if people else ""

    def save_ownership(self, domains: list[dict[str, Any]], note: str = "") -> int:
        """Save the domains, then send waiting items to their domain's stewards. Returns how many moved."""
        clean = [
            {
                "name": str(d.get("name") or "").strip(),
                "tables": _split(d.get("tables")),
                "owner": str(d.get("owner") or "").strip(),
                "owner_email": str(d.get("owner_email") or "").strip() or None,
                "stewards": _split(d.get("stewards")),
            }
            for d in domains
            if any(str(v or "").strip() for v in d.values())
        ]
        need = {
            "name": "a name",
            "tables": "its tables",
            "owner": "an owner",
            "stewards": "a helper",
        }
        for i, d in enumerate(clean, 1):
            missing = [label for k, label in need.items() if not d[k]]
            if missing:
                raise ValueError(f"{d['name'] or f'Area {i}'} needs {' and '.join(missing)}.")
        names = [str(d["name"]).lower() for d in clean]
        if len(names) != len(set(names)):
            raise ValueError("Each area needs a unique name.")
        before = [list(d.tables) for d in self.g.cfg.ownership.domains]
        for d in clean:
            if d["tables"] not in before:  # an area saved earlier doesn't stop another one now
                d["tables"] = self.area_tables(d["tables"] or [])
        tables = {str(r["asset"]) for r in self.review.queue()}
        was = {t: owner_for(self.g, t).reviewer for t in tables}
        self.save_settings("ownership", {"domains": clean}, note)
        return self.route_to_stewards({t for t in tables if owner_for(self.g, t).reviewer != was[t]})

    def route_to_stewards(self, tables: set[str] | None = None) -> int:
        """Reassign waiting owner decisions whose domain stewards changed. ``tables``: only on these, so that a new
        job title doesn't take back what someone was asked by name (D-262)."""
        if tables is not None and not tables:
            return 0
        wanted: list[tuple[str, str, str]] = []
        for r in self.review.queue():
            if tables is not None and str(r["asset"]) not in tables:
                continue
            if r["status"] != "needs_owner" and r.get("assigned_role") != "owner":
                continue
            want = owner_for(self.g, str(r["asset"])).reviewer
            if r.get("assigned_to") != want:
                wanted.append((str(r["item_type"]), str(r["item_id"]), str(want)))
        return self.review.reassign_many(wanted, self.actor)

    def can_pass_on(self, item_type: str, row: Row) -> bool:
        """Whether this person may ask someone else to decide it."""
        if self.read_only():
            return False
        if row.get("status") == "needs_owner":
            return self.can_run_jobs() or self.review.may(self.actor, row, item_type, "approve")
        return self.review.may(self.actor, row, item_type, "send_to_owner")

    def reassign(self, item_type: str, item_id: str, to: str, question: str | None = None) -> Row:
        if not to.strip():
            raise ValueError("Choose who should decide.")
        return self.review.reassign(
            item_type, item_id, self.actor, assigned_to=to.strip(), role=Role.OWNER, question=question
        )

    def asker(self, item_type: str, row: Row) -> str | None:
        """Who wants this person's answer in words on an item they can't decide."""
        return None if self.read_only() else self.review.asker(self.actor, row, item_type)

    def reply(self, item_type: str, item_id: str, answer: str) -> Row:
        return self.review.reply(item_type, item_id, self.actor, answer=answer)

    def cannot_decide(self, who: str, assets: Iterable[str]) -> list[str]:
        """The tables among ``assets`` where ``who`` holds no role that decides for the owner. A person who has it
        through a group looks the same as one who doesn't, unless Gaia can read the group's members (D-258)."""
        given = self.g.store.select("gaia_roles")
        held = {str(r["principal"]) for r in given if r["role"] in (Role.OWNER.value, Role.ADMIN.value)}
        me = who.strip().lower()
        groups = [x for x in held if "@" not in x and me in {n.lower() for n in self._members(x) or []}]
        actor = Actor(name=who.strip(), groups=groups)
        return sorted(
            a
            for a in {str(x) for x in assets if x}
            if not self.review.roles_for(actor, a, given=given) & {Role.OWNER, Role.ADMIN}
        )

    def shut_out(self, who: str) -> bool:
        """Whether Gaia finds no role at all for ``who``: they can't open the app, so they'd never see a question
        sent to them (D-265). As above, a group whose members Gaia can't read isn't counted."""
        given = self.g.store.select("gaia_roles")
        held = {str(r["principal"]) for r in given}
        held |= {s for d in self.review.domains() for s in d.stewards}
        me = who.strip().lower()
        groups = [x for x in held if "@" not in x and me in {n.lower() for n in self._members(x) or []}]
        return not self.review.roles_for(Actor(name=who.strip(), groups=groups), None, given=given)

    # -- Questions about several columns (D-217) ---------------------------------------------------
    def asked(self, rows: list[Row]) -> Any:
        """The open questions among waiting ``rows`` that this person may answer: the ones that cover several
        columns, and the columns asked about alone. What rests on a column decides the order."""
        from gaia.domain import questions as q
        from gaia.services import questions as qs

        mine = [
            r
            for r in rows
            if r.get("item_type") == "column_meaning"
            and not self.read_only()
            and self.review.may(self.actor, r, "column_meaning", "approve")
        ]
        self.__dict__["_needed"] = qs.needed(self.g.store)
        self.__dict__["_points_to"] = qs.points_to(self.g.store)
        got = q.ask(mine, self.__dict__["_needed"])
        me = self.actor.name
        later = [f for f in got.families if all(qs.didnt_know(r, me) for r in f.rows)]
        first = [f for f in got.families if f not in later]
        return q.Asked((*first, *later), got.single, got.covered)

    def questions_count(self, rows: list[Row]) -> int:
        """How many questions ``rows`` (waiting items of any type) are for this person: columns asked the same
        thing count once (D-217). Items that aren't column meanings count one each, as before."""
        from gaia.domain import questions as q

        columns = [r for r in rows if r.get("item_type") == "column_meaning"]
        return q.count(columns) + sum(1 for r in rows if r.get("item_type") != "column_meaning" and r)

    def rests_on(self, row: Mapping[str, Any]) -> str:
        """What already uses this column: "a key", "a link", "a mapping", or ""."""
        key = (str(row.get("asset_id") or "").lower(), str(row.get("column_name") or "").lower())
        return str(self.__dict__.get("_needed", {}).get(key, ""))

    def values_in(self, row: Mapping[str, Any]) -> str:
        """The other table whose key holds this column's values, or ""."""
        key = (str(row.get("asset_id") or "").lower(), str(row.get("column_name") or "").lower())
        return str(self.__dict__.get("_points_to", {}).get(key, ""))

    def _asked_rows(self, assets: set[str] | None) -> list[Row]:
        """Current column meanings of the tables shown that this person may decide on, read once a draw."""
        cache: dict[Any, list[Row]] = self.__dict__.setdefault("_asked_cache", {})
        key = None if assets is None else frozenset(assets)
        if key not in cache:
            mine: dict[str, bool] = {}

            def decides(asset: str) -> bool:
                if asset not in mine:
                    mine[asset] = bool(self.roles(asset) & {Role.OWNER, Role.ENGINEER, Role.ADMIN})
                return mine[asset]

            cache[key] = [
                r
                for r in self.g.store.select("gaia_column_meanings", {"is_current": True})
                if (assets is None or str(r["asset_id"]) in assets)
                and (decides(str(r["asset_id"])) or self.is_me(str(r.get("assigned_to") or "")))
            ]
        return cache[key]

    def questions_progress(self, assets: set[str] | None = None) -> tuple[int, int]:
        """(answered, asked) columns, over the tables shown that this person may decide on. Everyone's answers
        count, so two people working through one table see the same figure."""
        from gaia.services import questions as qs

        return qs.progress(self._asked_rows(assets))

    def answers_given(self, assets: set[str] | None = None) -> list[tuple[Row, str, str]]:
        """(draft, cause, what was said) for the answers on drafts that still wait, which can be taken back."""
        from gaia.domain import questions as q

        return [
            (r, cause, line)
            for r in self._asked_rows(assets)
            if r["status"] in WAITING
            for cause, line in q.answered(r).items()
            if not any(p.cause == cause for p in q.parts(r))
        ]

    def seen_values(self, asset_id: str, columns: list[str]) -> dict[str, list[str]] | None:
        """Column (lower case) -> the most common values of its latest profile, for the ``columns`` whose values
        may be shown. A column Gaia hides, or can't vouch for, is left out: not even a masked shape of it. None
        when this person may not see values, or that they saw them can't be written down (D-123)."""
        from gaia.services import masking_window

        if not self.can_view_values(asset_id):
            return None
        cache: dict[str, dict[str, list[str]]] = self.__dict__.setdefault("_seen_values", {})
        if asset_id not in cache:
            cache[asset_id] = self._profile_values(asset_id)
        asked = {c.lower() for c in columns}
        out = {c: v for c, v in cache[asset_id].items() if c in asked}
        told = {c: v for c, v in out.items() if v}
        if not told:
            return out
        mask = masking_window.refresh(self.g)
        try:
            access_log.record_view(
                self.g.store,
                self.actor,
                purpose="question_values",
                entity_type="table",
                entity_id=asset_id,
                asset_id=asset_id,
                shown=[Shown(c, masked=False, sensitive=False) for c in sorted(told)],
                row_count=sum(map(len, told.values())),
                masking_on=mask.on,
                masking_off_id=None if mask.on else mask.masking_off_id,
                dedupe_extra=tuple(sorted(told)),
            )
        except AccessLogUnavailable:
            return None
        return out

    def _profile_values(self, asset_id: str) -> dict[str, list[str]]:
        latest: dict[str, Row] = {}
        for r in self.g.store.select("gaia_profiles", {"asset_id": asset_id}):
            col = str(r["column_name"]).lower()
            if col not in latest or str(r.get("profiled_at") or "") > str(
                latest[col].get("profiled_at") or ""
            ):
                latest[col] = r
        sens = Sensitivity(self.g, describe=False)
        out: dict[str, list[str]] = {}
        for col, r in latest.items():
            prof = json.loads(r["profile_json"])
            v = sens.verdict(asset_id, col, stored=prof.get("sensitive"))
            if v.sensitive or (prof.get("sensitive") is None and not sens.known(asset_id, col)):
                continue
            shown = mask_top_values(
                prof.get("top_values") or [], sensitive_column=False, privacy=self.g.cfg.privacy
            )
            out[col] = [str(x["value"]) for x in shown if x.get("value") is not None][:SEEN_VALUES]
        return out

    def _thresholds(self) -> dict[str, float]:
        rv = self.g.cfg.review
        return {
            "high_confidence": rv.high_confidence,
            "owner_threshold": rv.owner_threshold,
            "close_alternative_gap": rv.close_alternative_gap,
            "bulk_approve_min_confidence": rv.bulk_approve_min_confidence,
        }

    def confirm_guesses(self, ids: list[str]) -> Any:
        from gaia.services import questions as qs

        return qs.confirm(self.review, self.actor, ids)

    def use_dictionary(self, ids: list[str], text: str) -> Any:
        from gaia.services import questions as qs

        return qs.use_dictionary(self.review, self.actor, ids, text)

    def answer_question(self, ids: list[str], cause: str, choice: str) -> Any:
        from gaia.services import questions as qs

        return qs.answer(self.review, self.actor, ids, cause, choice, self._thresholds())

    def dont_know(self, ids: list[str]) -> Any:
        from gaia.services import questions as qs

        return qs.dont_know(self.review, self.actor, ids)

    def can_hand_on(self, rows: Iterable[Mapping[str, Any]]) -> bool:
        """Sending a question to someone else is reassigning it: engineers and admins, on every table."""
        return all(
            self.review.roles_for(self.actor, a) & {Role.ADMIN, Role.ENGINEER}
            for a in {str(r["asset_id"]) for r in rows}
        )

    def pass_on(self, ids: list[str], to: str, question: str | None = None) -> Any:
        from gaia.services import questions as qs

        return qs.pass_on(self.review, self.actor, ids, to, question)

    def ask_again(self, item_id: str, cause: str) -> Row:
        return self.review.ask_again(item_id, self.actor, cause=cause)

    def reviewers(self) -> list[str]:
        """People and groups who can decide for owners: domain stewards and owner-role holders."""
        out = {s for d in self.g.cfg.ownership.domains for s in d.stewards}
        out |= {str(r["principal"]) for r in self.g.store.select("gaia_roles", {"role": "owner"})}
        return sorted(out, key=str.lower)

    def can_answer(self, who: str) -> bool:
        """Whether ``who`` sees a question that is sent to them and can answer it: anybody with a role in Gaia, except
        an auditor, who only reads the audit log. A group whose members Gaia can't read counts by its own roles."""
        given = self.g.store.select("gaia_roles")
        held = {str(r["principal"]) for r in given}
        held |= {s for d in self.review.domains() for s in d.stewards}
        me = who.strip().lower()
        groups = [x for x in held if "@" not in x and me in {n.lower() for n in self._members(x) or []}]
        roles = self.review.roles_for(Actor(name=who.strip(), groups=groups), None, given=given)
        return bool(roles - {Role.AUDITOR})

    def answerers(self) -> list[str]:
        """Everyone Gaia knows who would see a question sent to them and can answer it. Not this person: they
        have it already."""
        names = {str(r["principal"]) for r in self.g.store.select("gaia_roles")} | set(self.reviewers())
        return sorted((x for x in names if not self.is_me(x) and self.can_answer(x)), key=str.lower)

    def add_role(self, principal: str, role: str, scope: str = "*", reason: str = "") -> None:
        from gaia.services import roles

        if not self.is_admin():
            raise self._deny(
                "grant_role", "admin", "only admins change roles", "role", f"{principal}:{role}:{scope}"
            )
        roles.grant(
            self.g.store,
            principal,
            role,
            scope or "*",
            actor=self.actor,
            reason=reason,
            source="app",
            alone=self.alone(),
        )

    def users(self) -> dict[str, Any]:
        """Everyone who can do something in Gaia, a person or a group, with their roles and where each one comes
        from; people in a group that holds roles are listed too, with what the group gives them (D-255)."""
        if not self.can_audit():
            self._admin("users")
        held: dict[str, dict[str, Any]] = {}

        def of(name: str) -> dict[str, Any]:
            blank = {"name": name, "group": is_group(name), "members": None, "roles": [], "via": []}
            return held.setdefault(name.lower(), blank)

        for r in self.g.store.select("gaia_roles", order_by="role"):
            scope = str(r.get("scope_pattern") or "*")
            of(str(r["principal"]))["roles"].append({"role": str(r["role"]), "scope": scope})
        for d in self.g.cfg.ownership.domains:
            for s in d.stewards:
                of(s)["via"].append({"role": Role.OWNER.value, "from": f"{d.name} in Business owners"})
        for x in list(held.values()):
            if not x["group"]:
                continue
            x["members"] = self._members(x["name"])
            for person in x["members"] or []:
                p = of(person)
                p["group"] = False
                p["via"] += [{"role": r["role"], "from": x["name"]} for r in x["roles"]]
                p["via"] += [{"role": v["role"], "from": x["name"]} for v in x["via"]]
        me = self.actor.name.lower()  # whoever reads this has their roles, whether or not Databricks says why
        mine = {n.lower() for n in self.actor.groups}
        for x in list(held.values()):
            if x["group"] and x["name"].lower() in mine and me not in {n.lower() for n in x["members"] or []}:
                p = of(self.actor.name)
                p["group"] = False
                p["via"] += [{"role": r["role"], "from": x["name"]} for r in x["roles"]]
                p["via"] += [{"role": v["role"], "from": x["name"]} for v in x["via"]]
        out = sorted(held.values(), key=lambda x: (not x["group"], x["name"].lower()))
        full = [
            x
            for x in out
            if any(r["role"] == Role.ADMIN.value and everywhere(r["scope"]) for r in x["roles"])
        ]
        admins = {p for x in full for p in ((x["members"] or []) if x["group"] else [x["name"]])}
        admins |= {  # the group Gaia can't look into, seen from the person who is in it
            x["name"]
            for x in out
            if not x["group"]
            and any(
                v["role"] == Role.ADMIN.value and v["from"] in {f["name"] for f in full} for v in x["via"]
            )
        }
        return {
            "people": out,
            "admins": sorted(admins, key=str.lower),
            "admin_groups": [x["name"] for x in full if x["group"] and not x["members"]],
        }

    def _members(self, group: str) -> list[str] | None:
        """Who is in a Databricks group, asked at most every five minutes. None: Gaia can't see it here."""
        w: Any = self.g.extras.get("workspace")
        if w is None:
            return None
        kept: Any = self.g.extras.setdefault("group_members", {})
        at, was = kept.get(group.lower(), (0.0, None))
        if time.monotonic() - at < 300 and at:
            return cast("list[str] | None", was)
        who: list[str] | None = None
        try:
            quoted = group.replace("\\", "\\\\").replace('"', '\\"')
            found = list(w.groups.list(filter=f'displayName eq "{quoted}"', attributes="displayName,members"))
            if found:  # an account that may see a group but not who is in it gets the group without members
                in_it = [x for x in found[0].members or [] if x.display]
                look = sum("@" not in str(x.display) for x in in_it) <= 50  # one question each
                who = sorted({_email(w, x) if look else str(x.display) for x in in_it}, key=str.lower) or None
        except Exception as e:  # no permission to read groups: the group itself is still listed
            log.warning("couldn't read who is in a group: %s", scrub_error(e))
        kept[group.lower()] = (time.monotonic(), who)
        return who

    def not_in_databricks(self, names: Iterable[str]) -> list[str]:
        """The names no person or group in this workspace has, to warn about a typing mistake (D-262). Empty when
        Gaia can't look them up here."""
        return [
            n for n in dict.fromkeys(n.strip() for n in names if n and n.strip()) if self._found(n) == "no"
        ]

    def _found(self, name: str) -> str:
        """What Databricks says about a person or group: "yes", "no", "off" for someone who may not sign in any
        more, or empty when it can't be asked. Kept for five minutes, a failed look for half of one."""
        w: Any = self.g.extras.get("workspace")
        if w is None:
            return ""
        kept: Any = self.g.extras.setdefault("known_principals", {})
        at, said = kept.get(name.lower(), (0.0, ""))
        if not at or time.monotonic() - at >= (300 if said else 30):
            quoted = name.replace("\\", "\\\\").replace('"', '\\"')
            try:
                if is_group(name):
                    got: Any = w.groups.list(filter=f'displayName eq "{quoted}"', attributes="displayName")
                else:
                    got = w.users.list(filter=f'userName eq "{quoted}"', attributes="userName,active")
                on = [getattr(x, "active", None) is not False for x in got]
                said = "yes" if any(on) else "off" if on else "no"
            except Exception as e:  # may not list them: nothing to warn about
                log.warning("couldn't look up a name: %s", scrub_error(e))
                said = ""
            kept[name.lower()] = (time.monotonic(), said)
        return str(said)

    def _keep_an_admin(self, store: Any, principal: str) -> None:
        from gaia.services import roles

        asks = self.g.extras.get("workspace") is not None  # without Databricks there is nothing to ask
        roles.keep_an_admin(
            store,
            principal,
            me=self.actor.principals,
            there=(lambda n: {"yes": True, "": None}.get(self._found(n), False)) if asks else None,
        )

    def last_admin(self, principal: str) -> str:
        """Why the admin role can't be taken from this person or group now. Empty: it can, or they don't have it."""
        if not self.can_audit():
            self._admin("users")
        mine = [r for r in self.g.store.select("gaia_roles") if _same_name(r["principal"], principal)]
        if not any(r["role"] == Role.ADMIN.value and everywhere(r.get("scope_pattern")) for r in mine):
            return ""
        try:
            self._keep_an_admin(self.g.store, principal)
        except ValueError as e:
            return str(e)
        return ""

    def matches_a_table(self, pattern: str) -> bool:
        return any(fnmatch.fnmatch(a.lower(), pattern.lower()) for a in self.assets())

    def set_roles(self, principal: str, want: list[tuple[str, str]], reason: str) -> int:
        """Make ``want`` (role, scope) exactly what this person or group holds. Returns how many changed."""
        from gaia.services import roles

        if not self.is_admin():
            raise self._deny("set_roles", "admin", "only admins change roles", "role", principal)
        if not principal.strip():
            raise ValueError("Enter a person or group.")
        if not reason.strip():
            raise ValueError("Enter a reason. It is saved in the audit log.")
        now = {
            (str(r["role"]), str(r.get("scope_pattern") or "*"))
            for r in self.g.store.select("gaia_roles")
            if str(r["principal"]).strip().lower() == principal.strip().lower()
        }
        new = {(Role(r).value, s.strip() or "*") for r, s in want}
        if Role.AUDITOR.value in {r for r, _ in new} and len(new) > 1:
            raise ValueError(
                "An auditor only reads, so they can't hold another role. Choose one or the other."
            )
        was, stays = (any(r == Role.ADMIN.value and everywhere(s) for r, s in x) for x in (now, new))
        if was and not stays:
            self._keep_an_admin(self.g.store, principal)  # before anything is saved
        for r, s in sorted(now - new):
            self.remove_role(principal, r, s, reason)
        for r, s in sorted(new - now):
            roles.grant(
                self.g.store,
                principal,
                r,
                s,
                actor=self.actor,
                reason=reason,
                source="app",
                alone=self.alone(),
            )
        return len(now ^ new)

    # -- business rules (spec 10.9) -------------------------------------------------------------------
    def business_rules(self) -> list[Row]:
        from gaia.services.business_rules import library

        return library(self.g.store)

    def rules_written_out(self, rules: list[Row]) -> dict[str, list[str]]:
        """Rule -> the official KPIs that have its condition in their own formula without using the rule."""
        from gaia.services.business_rules import same_condition

        return same_condition(self.g.store, rules)

    def can_edit_rules(self) -> bool:
        return bool(self.roles() & {Role.ADMIN, Role.ENGINEER, Role.OWNER})

    def rule_approvals(self, row: Row) -> dict[str, Any]:
        from gaia.services.business_rules import pending_half

        half = pending_half(row) if row["status"] in ("proposed", "needs_owner") else None
        roles = self.review.roles_for(self.actor, row.get("asset_id"))
        need = Role.OWNER if half == "statement" else Role.ENGINEER
        first = str(row.get("statement_approved_by") or "").lower()
        both = half != "statement" and first == self.actor.name.lower() and not self.review.alone(roles)
        return {
            "pending": half,
            "can_approve": bool(half) and bool(roles & {Role.ADMIN, need}) and not both,
            "own_first": bool(half) and both,  # they approved the statement: someone else approves the SQL
            "statement": (row.get("statement_approved_by"), row.get("statement_approved_at")),
            "sql": (row.get("sql_approved_by"), row.get("sql_approved_at")),
            "inputs": _loads(row.get("inputs_json"), []) or [],
        }

    def rule_matches(self, row: Row) -> dict[str, Any]:
        """What the formula of a waiting rule gives today: ``rows`` and ``matching``, why none when it can't match any
        (``never``), the values it gives when it isn't a yes or no (``groups``), and ``error``, why it can't be used.
        Empty for a rule without a formula."""
        got = self._rule_tried(row)
        out = {
            k: getattr(got, k) for k in ("rows", "matching", "never", "problem", "error", "table", "kinds")
        }
        return {**out, "groups": got.groups} if any(out.values()) else {}

    def _rule_tried(self, row: Row) -> Any:
        """The formula tried on today's data, with a few rows of each side masked for the page. Kept for ten minutes,
        and a failure for one."""
        from gaia.services import masking_window, rule_counts
        from gaia.services.masking import column_value

        masking_window.refresh(self.g)
        key = (
            str(row.get("rule_id")),
            row.get("asset_id"),
            str(row.get("expression_sql") or ""),
            str(row.get("inputs_json") or ""),
            row.get("rule_type"),
            self.g.privacy_fingerprint(),
        )
        kept: Any = self.g.extras.setdefault("rule_matches", {})
        if (had := kept.get(key)) and time.monotonic() - had[0] < (60 if had[1].error else 600):
            return had[1]
        got = rule_counts.count(self.g, row, examples=True) or rule_counts.Counted()
        privacy = self.g.cfg.privacy
        got = rule_counts.shown(
            self.g,
            got,
            lambda v, c, verdict: column_value(v, c.split(".")[-1], verdict, privacy),
            verdict=self._display_verdict,
        )
        kept[key] = (time.monotonic(), got)
        return got

    def rule_rows(self, row: Row) -> dict[str, Any]:
        """A few rows that match a waiting rule (``yes``) and a few that don't (``no``), hidden and logged as rows are
        everywhere; ``withheld`` says why there are none, and ``hidden`` which columns are masked."""
        got = self._rule_tried(row)
        out: dict[str, Any] = {"yes": got.yes, "no": got.no, "withheld": "", "hidden": got.hidden}
        if self.read_only() or not (got.yes or got.no):
            return {"yes": [], "no": [], "withheld": "", "hidden": {}}
        tables = {".".join(c.split(".")[:3]) for c in got.columns.values()}
        if not all(self.can_view_values(t) for t in tables):
            return {"yes": [], "no": [], "withheld": VALUES_WITHHELD, "hidden": {}}
        for t in sorted(tables):
            mine = [n for n, c in got.columns.items() if c.startswith(f"{t}.")]
            samples = [{got.columns[n].split(".")[-1]: r.get(n) for n in mine} for r in (*got.yes, *got.no)]
            d: dict[str, Any] = {"row": row, "asset": t, "dry_run": {"samples": samples}}
            self._guard_values("business_rule", str(row["rule_id"]), d, like="dq_rule")
            if held := d.get("values_withheld"):
                return {"yes": [], "no": [], "withheld": held, "hidden": {}}
        return out

    def rule_question(self, row: Row) -> Any:
        """What Gaia asks about the formula of a waiting rule after a second look at it, or None."""
        from gaia.services import rule_look

        if row.get("status") not in items.WAITING or not row.get("expression_sql"):
            return None
        full = (
            row
            if row.get("inputs_json") is not None
            else self.review.get("business_rule", str(row["rule_id"]))
        )
        return rule_look.open_question(self.g, full)

    def answer_rule_question(self, rule_id: str, yes: bool) -> Row:
        """Yes takes the formula Gaia recommends; no keeps the one the rule has."""
        from gaia.services import rule_look

        row = self.review.get("business_rule", rule_id)
        may = self.review.may(self.actor, row, "business_rule", "approve")
        if not (may or self.can_edit_rules()):
            raise self._deny(
                "answer_rule_question",
                "admin, engineer or owner",
                "only admins, engineers and owners change business rules",
                "business_rule",
                rule_id,
            )
        return rule_look.answer(self.g, row, yes, self.actor.name)

    def rule_doubts(self, row: Row) -> dict[str, Any] | None:
        """What speaks against a waiting business rule, and what Gaia recommends then: ``verdict``, ``why`` (a
        sentence each) and ``says``. None when nothing does."""
        from gaia.services import rule_check, rule_look
        from gaia.services.rule_counts import Counted

        if row.get("status") not in items.WAITING or not row.get("expression_sql"):
            return None

        def counts(r: Row) -> Counted:
            return Counted(**self.rule_matches(r))

        try:
            found = rule_check.check(self.g, row, counts)
        except Exception as e:  # the page works without it
            log.info("nothing said against %s: %s", row.get("rule_id"), scrub_error(e, 200))
            return None
        if found.doubts and rule_look.asked(self.g, row):  # its question says that already, or was answered
            found.doubts = []
        if not found.any:
            return None
        why = [*found.doubts, *([found.broken] if found.broken else []), *found.against]
        verdict = "reject" if found.reject else "change" if found.doubts else "approve"
        return {"verdict": verdict, "why": why, "says": found.advice, "edits": None}

    def rule_uses(self, rule_id: str) -> list[dict[str, Any]]:
        from gaia.services.business_rules import impact

        return [
            {
                "what": u.label,
                "name": u.title,
                "status": u.status,
                "rule_version": u.usage.get("rule_version"),
                "state": u.usage.get("state"),
                "item_type": u.usage.get("used_by_type"),
                "item_id": u.usage.get("used_by_id"),
            }
            for u in impact(self.g.store, rule_id)
        ]

    def rules_used_by(self, item_type: str, item_id: str) -> list[str]:
        from gaia.services.business_rules import CONSUMERS, names_for

        used_by = next((k for k, v in CONSUMERS.items() if v[0] == item_type), None)
        if used_by is None or not self.g.store.table_exists("gaia_rule_usage"):
            return []
        return names_for(self.g.store, used_by, item_id)

    def rule_sql(self, sql: str, table: str = "", known: dict[str, Any] | None = None) -> Worked:
        """The columns a typed rule reads, worked out from its SQL. ``known``: what the person has picked."""
        from gaia.services.rule_inputs import work_out

        mine = set(self.assets())
        rows = [
            r
            for r in self.g.store.select("gaia_column_meanings", {"is_current": True})
            if r["asset_id"] in mine
        ]
        # a column whose meaning was turned down is still a column, and so is one without a meaning yet: without
        # them a name that several tables have looked as if only one had it
        if unread := sorted(mine - {str(r["asset_id"]) for r in rows}):
            rows += self.g.store.select("gaia_profiles", {"asset_id": unread})
        columns = {
            f"{r['asset_id']}.{ref_of(str(r['column_name']))}": r.get("business_name")
            if r.get("status") not in ("rejected", "retired")
            else None
            for r in rows
        }
        return work_out(sql, columns, table=table, known=known)

    def propose_business_rule(
        self,
        name: str,
        statement: str,
        rule_type: str,
        expression_sql: str,
        inputs: list[dict[str, Any]],
        owner: str = "",
    ) -> Row:
        from gaia.domain.business_rules import BusinessRule, RuleInput
        from gaia.services.business_rules import propose_rule
        from gaia.services.ownership import reviewer_for

        if not self.can_edit_rules():
            raise self._deny(
                "propose_business_rule",
                "admin, engineer or owner",
                "only admins, engineers and owners add business rules",
            )
        if not name.strip():
            raise ValueError("Enter a name for the rule.")
        terms: dict[str, str | None] = {}
        known: dict[str, Any] = {}
        for i in inputs:
            if not (named := str(i.get("name") or "").strip()):
                continue
            column = self._whole_column(str(i.get("column") or "").strip())
            if said := self._no_such_column(column):
                raise ValueError(said)
            terms[named], known[named] = str(i.get("term") or "").strip() or None, column
        got = self.rule_sql(expression_sql, known=known) if expression_sql.strip() else None
        if got and got.problem:
            raise ValueError(got.problem)
        if got and (open_ := [x.name for x in got.inputs if not x.sure]):
            raise ValueError(f"Choose which column {' and '.join(open_)} is.")
        rule = BusinessRule(
            name=name.strip(),
            statement=statement.strip(),
            rule_type=rule_type,
            expression_sql=got.sql if got else None,
            inputs=[
                RuleInput(name=x.name, term=terms.get(x.name) or x.term, column=x.column)
                for x in (got.inputs if got else [])
            ],
            owner=owner.strip() or None,
            origin="typed",
        )
        from gaia.services import rule_counts
        from gaia.services.business_rules import rule_asset

        tried = rule_counts.count(
            self.g,
            {
                "rule_id": rule.name,
                "rule_type": rule.rule_type,
                "expression_sql": rule.expression_sql,
                "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
            },
        )
        if tried is not None and tried.error:
            raise ValueError(f"The SQL can't run, so nothing was saved. {tried.error}")

        asset = rule_asset(rule)
        return propose_rule(
            self.g.store,
            rule,
            actor=self.actor.name,
            confidence=1.0,
            evidence=["typed by a person"],
            assigned_to=reviewer_for(self.g, asset) if asset and not rule.owner else None,
        )

    def _whole_column(self, column: str) -> str:
        """``schema.table.column``, as Gaia writes a column on every page, with its catalog when only one table fits."""
        from gaia.domain.nested import parts_of

        parts = parts_of(column)
        if not 1 < len(parts) < 4:
            return column
        table = ".".join(parts[:-1]).lower()
        fits = [a for a in self.assets() if a.lower().endswith("." + table)]
        return f"{fits[0]}.{ref_of(parts[-1])}" if len(fits) == 1 else column

    def _no_such_column(self, column: str) -> str:
        """Why a column someone typed can't be used, or nothing."""
        from gaia.domain.nested import parts_of

        if not column:
            return ""
        parts = parts_of(column)
        if len(parts) < 4:
            return f"Enter {column} with its table: catalog.schema.table.column."
        table = ".".join(parts[:3])
        known = self.table_columns(next((a for a in self.assets() if a.lower() == table.lower()), table))
        if not known:
            return f"The table {table} was not found."
        if parts[3].lower() not in {c.lower() for c in known}:
            return f"{table} has no column {parts[3]}. It has {_few(known)}."
        return ""

    def draft_business_rules(self, origin: str, text: str = "", origin_ref: str | None = None) -> Any:
        from gaia.services.rule_drafting import draft_rules

        if not self.can_edit_rules():
            raise self._deny(
                "draft_business_rules",
                "admin, engineer or owner",
                "only admins, engineers and owners draft business rules",
            )
        return draft_rules(self.g, origin=origin, text=text, origin_ref=origin_ref, actor=self.actor.name)

    def remove_role(self, principal: str, role: str, scope: str = "*", reason: str = "") -> int:
        from gaia.services import roles

        if not self.is_admin():
            raise self._deny(
                "revoke_role", "admin", "only admins change roles", "role", f"{principal}:{role}:{scope}"
            )
        return roles.revoke(
            self.g.store,
            principal,
            role,
            scope or "*",
            actor=self.actor.name,
            reason=reason,
            source="app",
            keep=self._keep_an_admin,
        )


def _same_name(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def target_yaml_from_rows(target: str, description: str, rows: list[dict[str, Any]]) -> str:
    """Kept for callers of the first version of the form; the form now uses ``gaia.ui.target_form``."""
    if not target.strip():
        raise ValueError("name the target table")
    if not any(str(r.get("name") or "").strip() for r in rows):
        raise ValueError("add at least one target column")
    return yaml_from_rows(target, description, rows)
