"""Governance (D-170..D-174): propose, approve and apply who may see data.

The scan finds sensitive columns without a mask, broad groups that read sensitive tables, and tables without
the right owner, and proposes a control for each. People can propose their own. Nothing reaches the platform
until someone with the security role, who isn't the proposer, approves the exact statements. The apply job then
reads the table again: if it isn't as the approver saw it, the control goes back for review instead.
"""

from __future__ import annotations

import fnmatch
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import GovernanceOps, Row
from gaia.domain import audit_context
from gaia.domain import governance as gov
from gaia.domain.assets import AssetRef, ColumnSchema
from gaia.domain.config import check_group, check_viewer
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.governance import Control, TableState
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.domain.sensitivity import UNCHECKED, Verdict, name_category, only_people_have, place_or_vehicle
from gaia.services import access, items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity
from gaia.services.pipelines import masks as pipeline_masks
from gaia.services.platform_writes import platform_write

log = logging.getLogger(__name__)

ITEM = "gov_control"
TABLE = "gaia_gov_controls"
SCANNER = "gaia:governance"
APPLIER = "gaia:governance"
DRIFT = "drift:governance"
APPLY_JOB = "gaia-gov-apply"
SCAN_JOB = "gaia-gov-scan"
PROPOSERS = frozenset({Role.SECURITY, Role.ADMIN, Role.ENGINEER, Role.OWNER})
_PENDING = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
_WAITS = (Status.PAUSED.value, Status.PAUSED_OWNER.value)  # until Gaia reads the table again


class CantPropose(ValueError):
    """The control can't be put on this table; the message says why and what to do."""


def ops(g: Gaia) -> GovernanceOps:
    if g.governance_ops is None:
        raise RuntimeError("This Gaia was built without governance access to the platform.")
    return g.governance_ops


def clear_groups(g: Gaia) -> list[str]:
    own = list(g.cfg.governance.clear_groups)
    return own or ([g.cfg.privacy.data_viewer_group] if g.cfg.privacy.data_viewer_group else [])


def deferred(g: Gaia) -> bool:
    """On Databricks the app can't read customer tables (spec 14.3): it records what a person asked for, and
    the apply job checks the table and adds the statements before anyone can approve."""
    return g.cfg.adapter == "databricks" and audit_context.current().channel == "app"


def exempt_principals(g: Gaia) -> list[str]:
    """Who runs GAIA's jobs and pipelines: they see real values, or profiles, rules and loads would read
    masked ones. Empty when ``exempt_gaia_jobs`` is off."""
    if not g.cfg.governance.exempt_gaia_jobs or deferred(g):  # the job fills it in
        return []
    me = _job_principal(g)
    if not me:
        raise CantPropose(
            "Gaia couldn't tell who runs its jobs, so this would hide the data from Gaia too. Deploy the "
            'Governance jobs, or turn off "Gaia\'s jobs see real values" in Settings.'
        )
    out: list[str] = []
    p = g.cfg.pipelines
    for who in (me, p.run_as_dev, p.run_as_prod):
        w = str(who or "").strip()
        if w and "`" not in w and w not in out:
            out.append(w)
    return out


def people_exempt(g: Gaia) -> list[str]:
    """The people whose accounts run Gaia's jobs: they see real values under every mask. Also in the app, which
    can't write them into a mask itself."""
    if not g.cfg.governance.exempt_gaia_jobs:
        return []
    p = g.cfg.pipelines
    who = [str(x or "").strip() for x in (_job_principal(g), p.run_as_dev, p.run_as_prod)]
    return list(dict.fromkeys(x for x in who if "@" in x))


def _job_principal(g: Gaia) -> str:
    """The identity GAIA's own jobs run as; never the app's or a signed-in person's."""
    if known := g.extras.get("gov_job_principal"):
        return str(known)
    who = ""
    try:
        if audit_context.current().channel == "job":
            who = str(g.runtime.current_principal())
        else:
            run_as = getattr(g.runtime, "job_run_as", None)
            who = str((run_as(SCAN_JOB) if callable(run_as) else None) or "")
    except Exception as e:
        log.warning("couldn't read who runs %s: %s", SCAN_JOB, scrub_error(e))
    if who:
        g.extras["gov_job_principal"] = who
    return who


# -- building a control -----------------------------------------------------------------------------------
def _function(
    g: Gaia, kind: gov.Kind, asset_id: str, column: str | None = None, home: dict[str, str] | None = None
) -> str:
    """The function's name, in the catalog of the table it protects (D-264). One that is in place keeps its name:
    under another, Gaia would take its own mask for somebody else's."""
    usual = g.cfg.governance.policy_schema
    place = g.cfg.home(usual, [asset_id])
    if place != usual:
        params = {"pipeline": home} if home else {}
        probe = Control(kind=kind, asset_id=asset_id, column_name=column, params=params)
        for r in items.history(g.store, ITEM, probe.control_id()):
            if r.get("published_at") and (was := control_of(r).function):
                return str(was)
    return gov.function_name(place, kind, asset_id, column, home)


def mask(g: Gaia, asset_id: str, column: str, strategy: str, groups: list[str] | None = None) -> Control:
    """``groups`` None: the groups in settings, followed when they change. On a table one of Gaia's pipelines
    builds, the mask is for that table wherever the pipeline puts it (D-230)."""
    built = pipeline_masks.find(g, asset_id)
    if built and built.is_copy(asset_id):
        raise CantPropose(
            f"This is a copy the pipeline keeps of {built.name}. Mask {built.name}, and this is masked with it."
        )
    home = {"id": built.pipeline_id, "table": built.name} if built else None
    params: dict[str, Any] = {
        "strategy": strategy,
        "clear_groups": [check_viewer(x) for x in (groups if groups is not None else clear_groups(g))],
        "groups_from": "settings" if groups is None else "chosen",
        "exempt": exempt_principals(g),
        "function": _function(g, "mask", asset_id, column, home),
        **({"pipeline": home} if home else {}),
    }
    return Control(kind="mask", asset_id=asset_id, column_name=column, params=params)


def row_filter(
    g: Gaia, asset_id: str, column: str, rules: list[dict[str, Any]], full_access_groups: list[str]
) -> Control:
    clean = [
        {
            "group": check_group(r["group"]),
            "values": [str(v).strip() for v in r.get("values") or [] if str(v).strip()],
        }
        for r in rules
    ]
    if any(not r["values"] for r in clean):
        raise CantPropose("Say which values each group may see.")
    params = {
        "column": column,
        "rules": clean,
        "full_access_groups": [check_group(x) for x in full_access_groups],
        "exempt": exempt_principals(g),
        "function": _function(g, "row_filter", asset_id),
    }
    return Control(kind="row_filter", asset_id=asset_id, params=params)


def grant(asset_id: str, group: str, privilege: str = "SELECT", *, remove: bool = False) -> Control:
    params = {"principal": check_group(group), "privilege": privilege.upper()}
    return Control(kind="grant", operation="remove" if remove else "apply", asset_id=asset_id, params=params)


def owner(asset_id: str, group: str) -> Control:
    return Control(kind="owner", asset_id=asset_id, params={"owner": check_group(group)})


def policy_tag(g: Gaia, asset_id: str, column: str, value: str) -> Control:
    params = {"tag": g.cfg.governance.policy_tag_key, "value": g.cfg.governance.policy_tag_value or value}
    return Control(kind="policy_tag", asset_id=asset_id, column_name=column, params=params)


# -- checks ------------------------------------------------------------------------------------------------
def problem(g: Gaia, c: Control, st: TableState) -> str | None:
    """Why ``c`` can't go on this table now, in words for the person; None when it can."""
    if st.table_type.upper() not in gov.TABLE_TYPES:
        kind = st.table_type.lower().replace("_", " ") or "object"
        if st.table_type.upper() not in gov.PIPELINE_TYPES:
            return f"This is a {kind}. Gaia only changes access on ordinary tables."
        if c.kind != "mask":
            return f"This is a {kind}, and a pipeline builds it. Gaia can only mask its columns."
        if why := _built_problem(g, c, kind):
            return why
    if c.kind in ("mask", "policy_tag") and not st.column(c.column_name):
        return f"The table has no column {c.column_name}."
    if c.kind == "mask":
        return _mask_problem(g, c, st)
    if c.kind == "row_filter":
        return _filter_problem(g, c, st)
    if c.kind == "grant":
        who, priv = str(c.params["principal"]), str(c.params["privilege"])
        if c.operation == "apply":
            if priv not in gov.PRIVILEGES:
                return "Choose read (SELECT) or change (MODIFY) access."
            return f"{who} already has this access." if st.holds(who, priv, "TABLE") else None
        if st.holds(who, priv, "TABLE"):
            return None
        if st.holds(who, priv):
            return f"{who} gets this access from the schema or catalog, so it has to be removed there."
        return f"{who} doesn't have this access."
    if c.kind == "owner":
        if str(st.owner or "").lower() == str(c.params["owner"]).lower():
            return f"{c.params['owner']} already owns it."
        return None
    if why := not_chosen(g, c):
        return why
    live = st.tags.get(str(c.column_name).lower(), {}).get(str(c.params["tag"]))
    if c.operation == "remove":
        return None if live is not None else "The column doesn't have this tag."
    return "The column already has this tag." if live == str(c.params.get("value") or "") else None


def _built_problem(g: Gaia, c: Control, kind: str) -> str | None:
    if c.operation == "remove":
        return None
    t = pipeline_masks.find(g, c.asset_id)
    if t is None or not c.params.get("pipeline"):
        return (
            f"This is a {kind} that Gaia's pipelines don't build. Its own pipeline would take a mask off again, so "
            "add the mask in that pipeline's code."
        )
    return pipeline_masks.problem(g, t)


def not_chosen(g: Gaia, c: Control) -> str | None:
    """What an admin has to choose in settings before Gaia can carry out ``c``, None when nothing is missing. It is
    about Gaia, not about the table, so it can be said before anyone approves (D-262)."""
    if c.operation == "remove":
        return None
    if c.kind == "policy_tag" and not c.params.get("tag"):
        return "Set the tag your access policies look for first (Settings → Modules → Governance)."
    if c.kind in ("mask", "row_filter") and not g.cfg.governance.policy_schema:
        what = "mask" if c.kind == "mask" else "filter"
        return f"Choose where {what} functions are kept first (Settings → Modules → Governance)."
    if c.kind == "mask" and not c.params.get("clear_groups"):
        return "Choose who sees real values first (Settings → Modules → Governance)."
    return None


def _mask_problem(g: Gaia, c: Control, st: TableState) -> str | None:
    live = st.masks.get(str(c.column_name).lower())
    if c.operation == "remove":
        if live is None or live.function != c.function:
            return "Gaia has no mask on this column."
        return None
    if why := not_chosen(g, c):
        return why
    if c.params.get("strategy") not in gov.strategies_for(st.column_type(c.column_name)):
        return f"This mask doesn't work on a {st.column_type(c.column_name)} column."
    if live is not None and live.function != c.function:
        return f"The column already has a mask Gaia didn't make ({live.function}). Gaia leaves it alone."
    if any(p.kind == "COLUMN_MASK" for p in st.policies or []):
        return (
            "A tag-based mask policy already covers this table. A second mask can make Databricks block the "
            "table, so tag the column for that policy instead."
        )
    if st.row_filter and str(c.column_name).lower() in {x.lower() for x in st.row_filter.columns}:
        return "The table's row filter uses this column, and Databricks doesn't allow a mask on it."
    return None


def _filter_problem(g: Gaia, c: Control, st: TableState) -> str | None:
    live, col = st.row_filter, str(c.params.get("column") or "")
    if c.operation == "remove":
        if live is None or live.function != c.function:
            return "Gaia has no row filter on this table."
        return None
    if why := not_chosen(g, c):
        return why
    if not st.column(col):
        return f"The table has no column {col}."
    if not gov.filterable(st.column_type(col)):
        return (
            f"Rows can't be limited by a {st.column_type(col)} column. Choose a code, like a region or site."
        )
    if not c.params.get("rules") and not c.params.get("full_access_groups"):
        return "Add at least one group, or nobody will see any rows."
    if live is not None and live.function != c.function:
        return f"The table already has a row filter Gaia didn't make ({live.function}). Gaia leaves it alone."
    if live is not None and [x.lower() for x in live.columns] != [col.lower()]:
        return "The table's filter uses another column. Remove that filter first."
    if any(p.kind == "ROW_FILTER" for p in st.policies or []):
        return (
            "A tag-based row filter policy already covers this table. A second filter can make Databricks "
            "block the table."
        )
    if col.lower() in st.masks:
        return "The column is masked, and Databricks doesn't allow a filter to use a masked column."
    v = Sensitivity(g, describe=False).verdict(c.asset_id, col, tags=st.tags.get(col.lower(), {}))
    if v.unchecked:
        return (
            f"Gaia can't tell whether {col} holds personal data. Approve its meaning first, or choose a code."
        )
    if v.sensitive:
        return f"{col} holds personal data, and its values would be written into the filter. Choose a code."
    return None


# -- a pipeline's table, wherever it is ---------------------------------------------------------------------
def placed(
    g: Gaia, c: Control, known: dict[str, TableState] | None = None
) -> tuple[Control, TableState, list[tuple[Control, TableState]]]:
    """``c`` on its table as it is now, and on the other places it covers: for a table a pipeline builds, the same
    table in the other environment and the copies the pipeline keeps. A place that isn't built yet is left out:
    it gets the mask from the pipeline's code."""
    home = c.params.get("pipeline")
    if not home:
        return c, read_state(g, c.asset_id, grants=c.kind == "grant"), []
    t = pipeline_masks.get(g, home["id"], home["table"])
    col = str(c.column_name).lower()
    mains = [c.asset_id] + [a for a in (t.assets if t else []) if not _same(a, c.asset_id)]
    copies = [a for a, only in (t.copies if t else {}).items() if not only or col in map(str.lower, only)]
    found = dict(known or {})
    # ``known``: the scan has read every place already, and what isn't in it isn't there
    if known is None and (ask := [AssetRef.parse(a) for a in (*mains, *copies)]):
        found |= ops(g).states(ask)[0]
    here = [a for a in (*mains, *copies) if a.lower() in found and found[a.lower()].column(c.column_name)]
    if not here or here[0] in copies:  # the table itself isn't there: say so as for any other
        return c, read_state(g, c.asset_id), []
    spots = [(c.model_copy(update={"asset_id": a}), found[a.lower()]) for a in here]
    return *spots[0], spots[1:]


def steps(
    g: Gaia, c: Control, st: TableState, others: list[tuple[Control, TableState]]
) -> list[tuple[Control, list[str]]]:
    """The statements for each place. The function is made before the first mask and dropped after the last."""
    first = (c, ops(g).statements(c, st))
    rest = [(o, [s for s in ops(g).statements(o, s_) if s.startswith("ALTER")]) for o, s_ in others]
    rest = [(o, s) for o, s in rest if s]
    return [*rest, first] if c.operation == "remove" else [first, *rest]


def _flat(todo: list[tuple[Control, list[str]]]) -> list[str]:
    return [s for _, ss in todo for s in ss]


def _before(c: Control, st: TableState, others: list[tuple[Control, TableState]]) -> dict[str, Any]:
    out = gov.before(c, st)
    if others:
        out["also"] = {o.asset_id: gov.before(o, s) for o, s in others}
    return out


def _problem_anywhere(
    g: Gaia, c: Control, st: TableState, others: list[tuple[Control, TableState]]
) -> str | None:
    if why := problem(g, c, st):
        return why
    for o, s in others:
        if s.column_type(o.column_name).lower() != st.column_type(c.column_name).lower():
            return f"{o.column_name} has another type in {o.asset_id}. Release the pipeline's current code there first."
        if c.operation == "apply" and (why := _mask_problem(g, o, s)):
            return f"{o.asset_id}: {why}"
    return None


def read_state(g: Gaia, asset_id: str, *, grants: bool = False) -> TableState:
    asset = AssetRef.parse(asset_id)
    states, errors = ops(g).states([asset])
    st = states.get(asset_id.lower())
    if st is None:
        raise RuntimeError(f"Couldn't read {asset_id}: {errors.get(asset_id.lower(), 'unknown')}")
    if grants:
        st.grants = ops(g).grants(asset)
    return st


# -- what it changes for people ----------------------------------------------------------------------------
STOPS = (
    "Everyday reports and queries keep running. Three special uses of the table stop: looking at it as it was on an "
    "earlier date (time travel), copying it with CLONE, and sharing it with another company through Delta Sharing. If "
    "nobody uses these, nothing stops for you."
)
_OLD_WARNINGS = {"Time travel, clones and Delta Sharing stop working on the table.": STOPS}


def warnings_of(row: Row) -> list[str]:
    """What to know before approving ``row``, also for one that was saved in older words."""
    said = (items.loads(row.get("impact_json"), {}) or {}).get("warnings") or []
    return [_OLD_WARNINGS.get(str(w), str(w)) for w in said]


def before_approving(row: Row, under: Row | None, blind: Iterable[str] = ()) -> list[str]:
    """``warnings_of`` a waiting change, after what it shows that the version on the table (``under``) hides."""
    more = ""
    if under is not None and row["status"] in _PENDING:
        more = gov.shows_more(control_of(under), control_of(row), list(blind))
    return [*([more] if more else []), *warnings_of(row)]


def before_unmasking(g: Gaia, row: Row) -> list[str]:
    """What Gaia knows about a column whose mask would come off, with what it recommends. The person who asks
    gives a reason, and the one who decides needs the other side too."""
    if row["kind"] != "mask" or row["operation"] != "remove" or row["status"] not in _PENDING:
        return []
    col = str(row["column_name"])
    v = Sensitivity(g, describe=False).verdict(row["asset_id"], col)
    if not v.sensitive or v.unchecked:
        return ["Gaia knows nothing that makes this column personal, so it has no reason to keep the mask."]
    kind = gov.category_of(v.reasons, name_category(col))
    return [
        f"This column holds {said_kind(kind)}. Gaia recommends keeping the mask, unless the reason above still "
        "holds when everyone can read them."
    ]


def impact(g: Gaia, c: Control, st: TableState) -> dict[str, Any]:
    """{readers, readers_total, days, warnings}: who queried the table lately and what may stop working."""
    out: dict[str, Any] = {"warnings": _warnings(g, c, st)}
    changes_reading = c.kind in ("mask", "row_filter") or (c.kind == "grant" and c.operation != "apply")
    if changes_reading:
        days = g.cfg.context.query_history_days
        out["days"] = days
        try:
            known = {_job_principal(g).lower()}
            history = g.collector.query_history(AssetRef.parse(c.asset_id), days)
            who = sorted(
                {str(q.executed_by) for q in history if q.executed_by and q.executed_by.lower() not in known}
            )
            out |= {"readers": who[:10], "readers_total": len(who)}
        except Exception as e:
            log.info("no query history for %s: %s", c.asset_id, scrub_error(e))
            out["readers"] = None
    return out


def _warnings(g: Gaia, c: Control, st: TableState) -> list[str]:
    warn: list[str] = []
    applying = c.operation == "apply"
    if c.kind in ("mask", "row_filter") and applying:
        warn.append(STOPS)
        warn.append("Copies of the data in other tables aren't covered.")
        if st.policies is None:
            warn.append(
                "Gaia couldn't check for tag-based policies. One on the same column blocks the table."
            )
        if c.params.get("exempt"):
            warn.append(f"Gaia's jobs still see everything (they run as {', '.join(c.params['exempt'])}).")
        else:
            warn.append("Gaia's own jobs see the masked data too, so profiles and rules will change.")
    if home := c.params.get("pipeline"):
        warn.append(
            "This covers the table in dev and production, and the rows its checks set aside."
            if applying
            else "This goes for dev and production, and for the rows its checks set aside."
        )
        warn.append(
            f"The mask {'also goes into' if applying else 'comes off once it is out of'} the pipeline's code. "
            f"Draft {home['id'].removeprefix('pl:')} again and release it"
            + (": until then an update can take the mask off." if applying else " to finish this.")
        )
    if c.kind == "mask" and applying:
        col = str(c.column_name).lower()
        if col not in _join_columns(g, c.asset_id, sure=True) and col in _join_columns(g, c.asset_id):
            # an identifier no key says it joins on, such as a license number
            if c.params["strategy"] != "hash":
                warn.append(
                    "This column tells records apart. People who see it masked can't look one up by it."
                )
        elif col in _join_columns(g, c.asset_id):
            warn.append(
                "This column joins tables. People who see it masked can only join it to columns masked the same way."
                if c.params["strategy"] == "hash"
                else "This column joins tables. People who see it masked can't join on it."
            )
        if c.params["strategy"] == "hash":
            warn.append("A short or predictable value can be guessed from its code.")
        if c.params["strategy"] == "year" and _says_birth(g, c):
            warn.append("A birth year still identifies people over 89.")
    if c.kind == "owner":
        warn.append(f"{st.owner or 'The current owner'} loses the rights that come with owning it.")
        if st.owner and _same(st.owner, _job_principal(g)):
            warn.append("Gaia's jobs own the table now and may need MODIFY to keep loading it.")
    if c.kind == "grant" and not applying:
        warn.append("Reports and jobs that read the table through this group will fail.")
    return warn


def _says_birth(g: Gaia, c: Control) -> bool:
    """Whether the column holds birth dates, by its name or its meaning: a date somebody joined on isn't one."""
    col = str(c.column_name)
    reasons = Sensitivity(g, describe=False).verdict(c.asset_id, col).reasons
    return gov.category_of(reasons, name_category(col)) == "birth_date"


def _join_columns(g: Gaia, asset_id: str, sure: bool = False) -> set[str]:
    """Columns other tables join on. ``sure``: only keys, not every column that identifies something."""
    out: set[str] = set()
    try:
        out |= {c.lower() for c in g.collector.primary_key(AssetRef.parse(asset_id))}
    except Exception as e:
        log.debug("no primary key for %s: %s", asset_id, e)
    for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True}):
        if r.get("semantic_type") in (("foreign_key",) if sure else ("identifier", "foreign_key")):
            out.add(str(r["column_name"]).lower())
    return out


# -- proposals ---------------------------------------------------------------------------------------------
def control_of(row: Row) -> Control:
    return Control(
        kind=row["kind"],
        operation=row["operation"],
        asset_id=row["asset_id"],
        column_name=row.get("column_name"),
        params=items.loads(row.get("params_json"), {}),
    )


def _write(
    g: Gaia,
    c: Control,
    st: TableState | None,
    *,
    actor: str,
    actor_type: ActorType,
    proposed_by: str,
    rationale: str,
    evidence: list[str],
    confidence: float,
    action: str,
    previous: Row | None,
    others: list[tuple[Control, TableState]] | None = None,
) -> Row:
    also = others or []
    new: Row = {
        "control_id": c.control_id(),
        "kind": c.kind,
        "operation": c.operation,
        "asset_id": c.asset_id,
        "column_name": c.column_name,
        "title": gov.title(c),
        "summary": gov.summary(c),
        "params_json": items.dumps(c.params),
        # st None: a request the job still has to check
        "statements_json": items.dumps(_flat(steps(g, c, st, also)) if st else []),
        "before_json": items.dumps(_before(c, st, also) if st else {}),
        "impact_json": items.dumps(impact(g, c, st) if st else {}),
        "applied_json": None,
        "status": Status.PROPOSED.value,
        "confidence": confidence,
        "evidence_json": items.dumps(evidence),
        "rationale": rationale,
        "proposed_by": proposed_by,
        "proposed_at": items.now(),
        "assigned_role": Role.SECURITY.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    return items.add_version(g.store, ITEM, previous, new, actor=actor, actor_type=actor_type, action=action)


def propose(g: Gaia, c: Control, actor: Actor, *, reason: str) -> Row:
    """A person's proposal. It replaces a pending one for the same thing."""
    from gaia.services.review import ReviewService

    if not reason.strip():
        raise CantPropose("Say why. The approver reads it.")
    roles = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains).roles_for(actor, c.asset_id)
    if not roles & PROPOSERS:
        raise access.deny(
            g.store,
            actor,
            action="propose_control",
            required="security, engineer, owner or admin",
            message=f"{actor.name} can't propose access changes on {c.asset_id}",
            entity_type=ITEM,
            entity_id=c.control_id(),
        )
    row = next(
        (r for r in g.store.select("gaia_assets", {"in_scope": True}) if _same(r["asset_id"], c.asset_id)),
        None,
    )
    if row is None and not c.params.get("pipeline"):
        raise CantPropose(f"{c.asset_id} isn't one of the tables Gaia looks after.")
    if row is not None:
        c = c.model_copy(update={"asset_id": row["asset_id"]})
    current = items.get_current(g.store, ITEM, c.control_id())
    if current and current["status"] == Status.APPROVED.value:
        raise CantPropose("A change here is approved and about to be applied. Try again when it's done.")
    st: TableState | None = None
    others: list[tuple[Control, TableState]] = []
    if not deferred(g):
        c, st, others = placed(g, c)
        if why := _problem_anywhere(g, c, st, others):
            raise CantPropose(why)
    return _write(
        g,
        c,
        st,
        actor=actor.name,
        actor_type=ActorType.USER,
        proposed_by=f"user:{actor.name}",
        rationale=reason.strip(),
        evidence=[f"Asked for by {actor.name}"],
        confidence=1.0,
        action="propose",
        previous=current,
        others=others,
    )


def unchecked(row: Row) -> bool:
    """A person's request that the job hasn't checked against the table yet."""
    return row["status"] in _PENDING and not items.loads(row.get("statements_json"), [])


def expected(g: Gaia, row: Row) -> tuple[Control, bool]:
    """The control as it will be once the job has checked it: the job adds whoever runs Gaia's jobs, who then sees
    real values too. True when Gaia can't tell yet who that is."""
    c = control_of(row)
    if c.kind not in ("mask", "row_filter") or c.operation != "apply" or not unchecked(row):
        return c, False
    if c.params.get("exempt") or not g.cfg.governance.exempt_gaia_jobs:
        return c, False
    c = c.model_copy(update={"params": {**c.params, "exempt": people_exempt(g)}})
    return c, not _job_principal(g)


def check_requests(g: Gaia, stats: ApplyStats) -> None:
    """Requests made in the app: read the table, then add the statements, or say why it can't be done."""
    for row in g.store.select(TABLE, {"is_current": True, "status": list(_PENDING)}):
        if not unchecked(row):
            continue
        try:
            c = control_of(row)
            if c.kind in ("mask", "row_filter") and c.operation == "apply":
                c = c.model_copy(update={"params": {**c.params, "exempt": exempt_principals(g)}})
            c, st, others = placed(g, c)
            if why := _problem_anywhere(g, c, st, others):
                _turn_down(g, row, why, f"Gaia couldn't propose this. {why}")
                stats.turned_down += 1
                continue
            _write(
                g,
                c,
                st,
                actor=APPLIER,
                actor_type=ActorType.SERVICE,
                proposed_by=str(row["proposed_by"]),
                rationale=str(row.get("rationale") or ""),
                evidence=items.loads(row.get("evidence_json"), []),
                confidence=float(row.get("confidence") or 0),
                action="check",
                previous=row,
                others=others,
            )
            stats.checked += 1
        except (
            items.ChangedMeanwhile
        ):  # decided or asked for differently while the table was read: that stands
            stats.decided += 1
        except Exception as e:
            msg = scrub_error(e, 1000)
            stats.failed += 1
            stats.errors.append(f"{row['asset_id']}: {row['title']}: {msg}")
            items.set_fields(
                g.store, ITEM, row, {"publish_error": msg}, actor=APPLIER, action="publish_error"
            )


def _turn_down(g: Gaia, row: Row, why: str, note: str) -> None:
    """GAIA itself can't do it: rejected with the reason; what was in place before is current again."""
    new = {
        **row,
        "status": Status.REJECTED.value,
        "review_note": note,
        "publish_error": why,
        "reviewer": None,  # nobody turned it down: the scan may propose it again once the table allows it
        "reviewed_at": None,
    }
    out = items.add_version(
        g.store, ITEM, row, new, actor=APPLIER, actor_type=ActorType.SERVICE, action="turned_down"
    )
    if not str(row.get("proposed_by") or "").startswith("drift:"):
        after_reject(g.store, out, APPLIER)


def _same(a: Any, b: Any) -> bool:
    return str(a).lower() == str(b).lower()


def propose_again(g: Gaia, control_id: str, actor: Actor, *, reason: str) -> Row:
    """A rejected control, one that couldn't be kept, or one that was taken off, checked against the table as it is
    now."""
    row = _current(g, control_id)
    c = control_of(row)
    if row["status"] == Status.PUBLISHED.value and c.operation == "remove":
        c = c.model_copy(update={"operation": "apply"})  # put it back
    elif row["status"] not in (Status.REJECTED.value, Status.DRIFTED.value):
        raise CantPropose("Only rejected, changed or removed controls can be proposed again.")
    if c.operation == "apply" and c.kind in ("mask", "row_filter") and g.cfg.governance.policy_schema:
        # it goes where functions are kept now, which may have been chosen since
        name = _function(g, c.kind, c.asset_id, c.column_name, c.params.get("pipeline"))
        c = c.model_copy(update={"params": {**c.params, "function": name}})
    if c.operation == "apply" and c.params.get("groups_from") == "settings" and clear_groups(g):
        who = [check_viewer(x) for x in clear_groups(g)]  # and shows real values to who is chosen now
        c = c.model_copy(update={"params": {**c.params, "clear_groups": who}})
    return propose(g, c, actor, reason=reason)


def propose_removal(g: Gaia, control_id: str, actor: Actor, *, reason: str) -> Row:
    """Undo a control that is in place. The security role approves this too."""
    row = _current(g, control_id)
    c = control_of(row)
    if row["status"] != Status.PUBLISHED.value or c.operation != "apply":
        raise CantPropose("Only controls that are in place can be removed.")
    if c.kind == "owner":
        raise CantPropose("A table always has an owner. Propose another group instead.")
    return propose(g, c.model_copy(update={"operation": "remove"}), actor, reason=reason)


# -- the choices of step 1 --------------------------------------------------------------------------------
def follow_choices(g: Gaia, actor: str, control_ids: Iterable[str] | None = None) -> int:
    """Every waiting mask and filter says and does what is chosen in settings now: who sees real values, where the
    functions are kept, and how Gaia hides that kind of data. What a person chose for one change stays. Returns how
    many changed.

    The statements are built from the table as Gaia last read it, because the app can't read tables. The apply step
    reads the table again and builds them once more, so an outdated one never runs."""
    rows = g.store.select(TABLE, {"is_current": True, "status": list(_PENDING), "operation": "apply"})
    only = {str(x) for x in control_ids} if control_ids is not None else None
    rows = [r for r in rows if only is None or str(r["control_id"]) in only]
    placed_ones = in_force(g, rows)
    sens = Sensitivity(g, describe=False)
    changes: list[tuple[Row | None, Row]] = []
    for row in rows:
        try:
            if new := _as_chosen(g, row, placed_ones.get(str(row["control_id"])), sens):
                changes.append((row, new))
        except Exception as e:  # approval holds this one back, see ``behind``
            log.warning("couldn't bring %s up to date: %s", row["title"], scrub_error(e))
    kind = ActorType.SERVICE if actor == SCANNER else ActorType.USER
    saved = items.add_versions(g.store, ITEM, changes, actor=actor, actor_type=kind, action="follow_settings")
    return sum(saved)


FOLLOWS = "Your settings changed who sees real values."
_UNTIL, _AFTER = "real values here until then", "them after it"


def _who_changes(old: Control, now: list[str]) -> list[str]:
    """What the approver reads when ``now`` are to see the real values, and the mask in place names others."""
    was = list(old.params.get("clear_groups") or [])
    gone, new = [x for x in was if x not in now], [x for x in now if x not in was]
    return [
        f"Now: {gov.summary(old)}",
        *([f"{' and '.join(gone)} still {_sees(gone)} {_UNTIL}"] if gone else []),
        *([f"{' and '.join(new)} {_sees(new)} {_AFTER}"] if new else []),
    ]


def follow_in_place(g: Gaia, actor: str) -> list[Row]:
    """Who sees real values was changed: propose it at once for every mask on a table that follows that choice. Until
    each is approved, the table still shows real values to the people it did before. Returns the proposals."""
    now = [check_viewer(x) for x in clear_groups(g)]
    out: list[Row] = []
    if not now:
        return out
    rows = g.store.select(TABLE, {"is_current": True, "status": Status.PUBLISHED.value, "kind": "mask"})
    for row in rows:
        old = control_of(row)
        was = list(old.params.get("clear_groups") or [])
        if not in_place(row) or old.params.get("groups_from") != "settings" or set(was) == set(now):
            continue
        c = old.model_copy(update={"params": {**old.params, "clear_groups": now}})
        st: TableState | None = None
        others: list[tuple[Control, TableState]] = []
        try:
            if not deferred(g):  # else the apply job reads the table and adds the statements
                c, st, others = placed(g, c)
                if _problem_anywhere(g, c, st, others):
                    continue  # the next check of the tables says what is wrong
            out.append(
                _write(
                    g,
                    c,
                    st,
                    actor=actor,
                    actor_type=ActorType.USER,
                    proposed_by=SCANNER,
                    rationale=FOLLOWS,
                    evidence=_who_changes(old, now),
                    confidence=0.9,
                    action="follow_settings",
                    previous=row,
                    others=others,
                )
            )
        except Exception as e:  # the daily check proposes it again
            log.warning("couldn't propose the new people for %s: %s", row["title"], scrub_error(e))
    return out


def _sees(who: list[str]) -> str:
    return "sees" if len(who) == 1 else "see"


def behind(g: Gaia, row: Row) -> bool:
    """Whether a waiting change still says something else than the choices of step 1."""
    if row["status"] not in _PENDING:
        return False
    return _chosen_params(g, row, bool(in_force(g, [row])), Sensitivity(g, describe=False)) is not None


def _chosen_params(g: Gaia, row: Row, live: bool, sens: Sensitivity) -> dict[str, Any] | None:
    """The settings of a waiting change with the choices of step 1, None when it has them already. ``live``: a
    version of it is on the table, so its function keeps its name."""
    if row["kind"] not in ("mask", "row_filter") or row["operation"] != "apply":
        return None
    c = control_of(row)
    new = dict(c.params)
    if c.kind == "mask" and c.params.get("groups_from") == "settings":
        new["clear_groups"] = [check_viewer(x) for x in clear_groups(g)]
    drifted = str(row.get("proposed_by") or "") == DRIFT
    if g.cfg.governance.policy_schema and not live and not drifted:
        col = c.column_name if c.kind == "mask" else None
        new["function"] = _function(g, c.kind, c.asset_id, col, c.params.get("pipeline"))
    # a mask on the table keeps how it hides: an admin's general choice never loosens what was approved for a column
    draft = c.kind == "mask" and row["proposed_by"] == SCANNER and not live
    if draft and (how := _chosen_way(g, c, row, sens)):
        new["strategy"] = how
    return new if new != c.params else None


def _chosen_way(g: Gaia, c: Control, row: Row, sens: Sensitivity) -> str | None:
    """How an admin wants this kind of data hidden, None when they said nothing about it."""
    dtype = str((items.loads(row.get("before_json"), {}) or {}).get("type") or "")
    if not dtype or not g.cfg.governance.mask_styles:
        return None
    col = str(c.column_name)
    kind = gov.category_of(sens.verdict(c.asset_id, col).reasons, name_category(col))
    if kind not in g.cfg.governance.mask_styles:
        return None
    return gov.default_strategy(kind, dtype, g.cfg.governance.mask_styles)


def _as_chosen(g: Gaia, row: Row, live: Row | None, sens: Sensitivity) -> Row | None:
    """The waiting change with the choices of step 1, None when it has them. ``live``: the version on the table. A
    change that only followed those choices ends when they are again what is on the table."""
    params = _chosen_params(g, row, live is not None, sens)
    if params is None:
        return None
    follows = live is not None and row.get("rationale") == FOLLOWS and row["status"] in items.WAITING
    if live is not None and follows and _same_mask(params, control_of(live).params):
        return {**live, "review_note": "Still in place. Your settings name the same people again."}
    was = control_of(row)
    c = was.model_copy(update={"params": params})
    out = {**row, "params_json": items.dumps(params), "summary": gov.summary(c), "publish_error": None}
    if live is not None and follows:
        said = [str(x) for x in items.loads(row.get("evidence_json"), []) or []]
        rest = [x for x in said if not x.startswith("Now: ") and not x.endswith((_UNTIL, _AFTER))]
        out["evidence_json"] = items.dumps([*rest, *_who_changes(control_of(live), params["clear_groups"])])
    if unchecked(row):  # the job still has to read the table, and adds the statements then
        return out
    seen = items.loads(row.get("before_json"), {}) or {}
    others = [
        (c.model_copy(update={"asset_id": asset}), _state_seen(c, asset, s))
        for asset, s in (seen.get("also") or {}).items()
    ]
    st = _state_seen(c, c.asset_id, seen)
    out["statements_json"] = items.dumps(_flat(steps(g, c, st, others)))
    if params.get("strategy") != was.params.get("strategy"):
        old = items.loads(row.get("impact_json"), {}) or {}
        out["impact_json"] = items.dumps({**old, "warnings": _warnings(g, c, st)})
    return out


def _same_mask(a: dict[str, Any], b: dict[str, Any]) -> bool:
    who = "clear_groups"
    return {**a, who: set(a.get(who) or [])} == {**b, who: set(b.get(who) or [])}


def _state_seen(c: Control, asset_id: str, seen: dict[str, Any]) -> TableState:
    """The table as ``gov.before`` kept it: what the statements for a mask or filter depend on."""
    col = str((c.column_name if c.kind == "mask" else c.params.get("column")) or "")
    st = TableState(asset_id=asset_id, table_type=str(seen.get("table_type") or "MANAGED"))
    st.columns = {col: str(seen.get("type") or "string")}
    st.policies = None if seen.get("policies") is None else []
    if m := seen.get("mask"):
        st.masks = {col.lower(): gov.MaskState.model_validate(m)}
    if f := seen.get("filter"):
        st.row_filter = gov.FilterState.model_validate(f)
    return st


def _current(g: Gaia, control_id: str) -> Row:
    row = items.get_current(g.store, ITEM, control_id)
    if row is None:
        raise KeyError(f"no control {control_id}")
    return row


def approval_problem(row: Row) -> str | None:
    if not items.loads(row.get("statements_json"), []):
        return (
            row.get("publish_error")
            or "Gaia is still checking this against the table. Try again in a few minutes."
        )
    return None


def proposer(row: Row) -> str:
    return str(row.get("proposed_by") or "").removeprefix("user:")


def after_reject(store: Any, row: Row, actor: str) -> Row | None:
    """A rejected change leaves what was in place before it: that version is current again. A rejected
    re-apply (after an outside change) isn't: Gaia stops watching the control."""
    from gaia.services.publish import resolve_drift_events

    if str(row.get("proposed_by") or "").startswith("drift:"):
        resolve_drift_events(store, str(row["control_id"]), actor, resolution="kept")
        return None
    live = None
    for h in reversed(items.history(store, ITEM, str(row["control_id"]))):
        if h["status"] == Status.PUBLISHED.value:
            live = h
            break
        if h["status"] in (Status.DRIFTED.value, Status.SUPERSEDED.value):
            break
    if live is None:
        return None
    current = items.get_current(store, ITEM, str(row["control_id"]))
    still = "Still in place" if in_place(live) else "Still taken off"
    note = f"{still}. A change to it was rejected: {row.get('review_note') or ''}".strip(": ")
    return items.add_version(
        store,
        ITEM,
        current,
        {**live, "review_note": note},
        actor=actor,
        actor_type=ActorType.SERVICE if actor == APPLIER else ActorType.USER,
        action="keep_after_reject",
    )


# -- the scan ----------------------------------------------------------------------------------------------
@dataclass
class ScanStats:
    tables: int = 0
    sensitive_columns: int = 0
    protected_columns: int = 0
    proposed: int = 0
    drifted: list[str] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)  # why -> columns or tables left as they are
    left: dict[str, list[str]] = field(default_factory=dict)  # why -> which ones, the first MAX_LEFT
    # where each column with personal data and no mask stands: waiting, approved, taken_off, turned_down, cant
    unmasked_as: dict[str, int] = field(default_factory=dict)
    inherited_access: list[dict[str, str]] = field(default_factory=list)  # broad access GAIA can't change
    errors: list[str] = field(default_factory=list)


MAX_INHERITED = 200
MAX_LEFT = 50


def scan(g: Gaia, *, run_id: str | None = None) -> ScanStats:
    with pipeline_masks.remembered(g) as built:
        return _scan(g, built)


def _scan(g: Gaia, built: list[pipeline_masks.Table]) -> ScanStats:
    stats = ScanStats()
    asked = ApplyStats()
    follow_choices(g, SCANNER)
    check_requests(g, asked)
    # approved removals that waited for a pipeline's new code
    left = g.store.select(
        TABLE, {"is_current": True, "status": Status.APPROVED.value, "kind": "mask", "operation": "remove"}
    )
    _run(g, [r for r in left if control_of(r).params.get("pipeline")], asked)
    stats.errors += asked.errors
    assets = [
        AssetRef.parse(r["asset_id"])
        for r in g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")
    ]
    listed = {a.asset_id.lower() for a in assets}
    # tables Gaia's own pipelines build count even when nobody put their schema in scope
    ours = [AssetRef.parse(a) for t in built for a in t.assets if a.lower() not in listed]
    kept = [AssetRef.parse(a) for t in built for a in t.copies if a.lower() not in listed]
    states, errors = ops(g).states([*assets, *ours, *kept])
    unbuilt = {a.asset_id.lower() for a in (*ours, *kept)}  # drafted, or not released there yet
    stats.errors += [f"{a}: {e}" for a, e in sorted(errors.items()) if a not in unbuilt]
    assets += ours
    stats.drifted = check_drift(g, states, stats)
    current = {str(r["control_id"]): r for r in g.store.select(TABLE, {"is_current": True})}
    rejected: dict[str, set[str]] = defaultdict(set)
    for r in g.store.select(TABLE, {"status": Status.REJECTED.value}):
        if r.get("reviewer"):
            was = control_of(r)
            rejected[str(r["control_id"])] |= {was.fingerprint(), _idea(was)}
    sens = Sensitivity(g, describe=False)
    for a in assets:
        st = states.get(a.asset_id.lower())
        if st is None:
            continue
        stats.tables += 1
        try:
            _scan_table(g, st, sens, current, rejected, stats, states, pipeline_masks.find(g, st.asset_id))
        except Exception as e:
            log.warning("governance scan failed for %s: %s", a.asset_id, scrub_error(e))
            stats.errors.append(f"{a.asset_id}: {scrub_error(e)}")
    return stats


def _idea(c: Control) -> str:
    """A mask without who sees real values, when that follows the settings: turned down once, it stays turned down
    after an admin chooses other people there."""
    if c.kind != "mask" or c.params.get("groups_from") != "settings":
        return c.fingerprint()
    return f"{c.operation}:{c.params.get('strategy')}"


def _skip(stats: ScanStats, why: str, what: str = "") -> None:
    stats.skipped[why] = stats.skipped.get(why, 0) + 1
    if what and len(names := stats.left.setdefault(why, [])) < MAX_LEFT:
        names.append(what)


def _place(c: Control) -> str:
    return f"{c.asset_id}{'.' + c.column_name if c.column_name else ''}"


def _scan_table(
    g: Gaia,
    st: TableState,
    sens: Sensitivity,
    current: dict[str, Row],
    rejected: dict[str, set[str]],
    stats: ScanStats,
    states: dict[str, TableState],
    built: pipeline_masks.Table | None = None,
) -> None:
    cfg = g.cfg.governance
    if built and built.is_copy(st.asset_id):  # masked with the table it is a copy of
        return
    from_sources = pipeline_masks.from_sources(g, built) if built else {}

    def draft(c: Control, why: str, evidence: list[str], confidence: float) -> str:
        """Propose it unless that was done or decided before. Returns where it stands now, as in ``unmasked_as``."""
        row = current.get(c.control_id())
        if row is not None:
            moved = c.kind == "mask" and row["status"] in _PENDING and row["proposed_by"] == SCANNER
            moved = moved and not row.get("assigned_to") and not row.get("review_note")
            # Gaia's own draft, for another catalog, or Gaia would hide the column another way or say why otherwise
            old = control_of(row)
            moved = moved and (
                old.function != c.function
                or old.params.get("strategy") != c.params.get("strategy")
                or old.params.get("clear_groups") != c.params.get("clear_groups")  # chosen since
                or items.loads(row.get("evidence_json"), []) != evidence
            )
            if (
                row["status"] in (*_PENDING, *_WAITS, Status.APPROVED.value, Status.DRIFTED.value)
                and not moved
            ):
                return "approved" if row["status"] == Status.APPROVED.value else "waiting"
            if row["status"] == Status.PUBLISHED.value and control_of(row).fingerprint() == c.fingerprint():
                return "approved"
            if (
                row["status"] == Status.PUBLISHED.value
                and row["operation"] == "remove"
                and c.operation == "apply"
            ):
                return "taken_off"  # people took it off on purpose
        no = rejected.get(c.control_id(), ())
        if c.fingerprint() in no or (
            _idea(c) in no and not (row and row["status"] == Status.PUBLISHED.value)
        ):
            return "turned_down"
        c, at, others = placed(g, c, states) if c.params.get("pipeline") else (c, st, [])
        if blocked := _problem_anywhere(g, c, at, others):
            _skip(stats, blocked, _place(c))
            return "cant"
        current[c.control_id()] = _write(
            g,
            c,
            at,
            actor=SCANNER,
            actor_type=ActorType.SERVICE,
            proposed_by=SCANNER,
            rationale=why,
            evidence=evidence,
            confidence=confidence,
            action="propose",
            previous=row,
            others=others,
        )
        stats.proposed += 1
        return "waiting"

    open_columns = 0
    n_sensitive = 0
    joined: set[str] | None = None
    ids: set[str] = set()
    found: list[tuple[str, str, dict[str, str], Verdict, bool]] = []
    for name, dtype in st.columns.items():
        tags = st.tags.get(name.lower(), {})
        v = sens.verdict(st.asset_id, ColumnSchema(name=name, data_type=dtype, tags=tags))
        source = from_sources.get(name.lower())
        if source is not None and (not v.sensitive or v.unchecked):
            v = source
        else:
            source = None
        if (
            not v.sensitive or v.unchecked
        ):  # "can't tell" hides values in Gaia; it's no reason to mask a table
            continue
        found.append((name, dtype, tags, v, source is not None))
    # what else in the table is about a person: a city beside it may be where somebody lives or was
    about_people = [
        n for n, _, _, v, _ in found if not place_or_vehicle(n) and not sens.name_alone(st.asset_id, n, v)
    ]
    people_table = any(only_people_have(n) for n in st.columns)
    wanted: set[str] = set()
    for name, dtype, tags, v, from_source in found:
        if sens.name_alone(st.asset_id, name, v):
            _skip(
                stats,
                "Only the column's name looks like a person's, and its meaning says it isn't personal",
                f"{st.asset_id}.{name}",
            )
            continue
        place = place_or_vehicle(name) and not from_source
        if place and not about_people and all(_only_a_place(r) for r in v.reasons):
            _skip(
                stats,
                "A place or a vehicle, in a table where nothing is about a person",
                f"{st.asset_id}.{name}",
            )
            continue
        n_sensitive += 1
        wanted.add(name.lower())
        live = st.masks.get(name.lower())
        covered = live is not None or (bool(cfg.policy_tag_key) and cfg.policy_tag_key in tags)
        if covered:
            stats.protected_columns += 1
            if live is not None:
                _follow_settings(g, st, name, current, draft)
            continue
        open_columns += 1
        category = gov.category_of(v.reasons, name_category(name))
        kind = said_kind(category)
        sure = any(
            r.startswith(("tag:", "meaning:")) and "proposed" not in r and "=possible" not in r
            for r in v.reasons
        )
        reasons = [r for r in v.reasons if not (place and r in _SAYS_NAME)]  # "Origin city" is nobody's name
        evidence = list(dict.fromkeys(_reason(r) for r in reasons))
        if from_source:
            evidence = ["It is made from a column that holds personal data", *evidence]
        why = (
            f"{name} {'holds' if sure else 'may hold'} {kind}, and everyone who can read the table sees them."
        )
        confidence = 0.9 if sure else 0.7
        unsure = ""
        if not people_table and not any(r.startswith("tag:") for r in v.reasons):
            if place:
                near = ", ".join(about_people[:3])
                unsure = (
                    f"Gaia isn't sure: a place or a vehicle is only personal when it is somebody's. This table also has "
                    f"{near}, which may lead to a person"
                    if near
                    else "Gaia isn't sure: nothing else in this table is about a person"
                )
            elif category == "person_name" and not only_people_have(name):
                kind = "names of people, companies or places"
                evidence = [x for x in evidence if x != _reason("name:person_name")]
                unsure = "Gaia isn't sure: these may be names of companies or places, as nothing here is something only a person has"
        if unsure:
            confidence = UNSURE
            why = f"{name} may hold {kind}, and everyone who can read the table sees them."
            evidence.append(unsure)
        if cfg.protect_with == "policy_tags":
            stands = draft(
                policy_tag(g, st.asset_id, name, category or "sensitive"), why, evidence, confidence
            )
        else:
            if joined is None:
                # the same table in another schema, like the one in dev: one of them can't be told apart from the other
                table = st.asset_id.rpartition(".")[2].lower()
                alike = [
                    o.asset_id for k, o in states.items() if k.rpartition(".")[2] == table and o is not st
                ]
                joined = {c for a in (st.asset_id, *alike) for c in _joined_on(g, a)}
                ids = {c for a in (st.asset_id, *alike) for c in _join_columns(g, a)} | {
                    c.lower()
                    for c in st.columns
                    if name_category(c) in gov.RECORD_IDS
                    and any(
                        c.lower() in (x.lower() for x in o.columns) for o in states.values() if o is not st
                    )
                }
            links = name.lower() in joined | ids
            c = mask(
                g, st.asset_id, name, gov.default_strategy(category, dtype, cfg.mask_styles, links=links)
            )
            if c.params.get("strategy") == "hash" and links:
                evidence.append(
                    "Tables are linked by it, so the same value always becomes the same code"
                    if name.lower() in joined
                    else "It tells records apart and joins tables, so the same value always becomes the same code"
                )
            stands = draft(c, why, evidence, confidence)
        stats.unmasked_as[stands] = stats.unmasked_as.get(stands, 0) + 1
    stats.sensitive_columns += n_sensitive
    for row in list(current.values()):  # Gaia's own waiting drafts it wouldn't make any more
        if (
            row["status"] in _PENDING
            and row["proposed_by"] == SCANNER
            and row["kind"] in ("mask", "policy_tag")
            and _same(row["asset_id"], st.asset_id)
            and str(row["column_name"]).lower() not in wanted
        ):
            with items.decision_stands(str(row["title"])):
                current[str(row["control_id"])] = items.set_status(
                    g.store,
                    ITEM,
                    row,
                    Status.SUPERSEDED,
                    check=False,
                    actor=SCANNER,
                    actor_type=ActorType.SERVICE,
                    extra={
                        "review_note": "Gaia took it back: the last check gives no reason for it any more."
                    },
                )
    if open_columns and cfg.broad_groups:
        _broad_access(g, st, open_columns, draft, stats)
    want = next(
        (r.group for r in cfg.owner_groups if fnmatch.fnmatch(st.asset_id.lower(), r.tables.lower())), None
    )
    if want and not _same(st.owner or "", want):
        draft(
            owner(st.asset_id, want),
            f"Your settings say {want} should own this table. {st.owner or 'Nobody'} owns it now.",
            [f"Owner now: {st.owner or 'unknown'}"],
            0.9,
        )


UNSURE = 0.6  # Gaia suggests it all the same: a person says
_SAYS_NAME = ("meaning:type=name", "meaning:name=person_name")


def _only_a_place(reason: str) -> bool:
    """A reason that only says what kind of place or number it is, not that it is somebody's."""
    return reason == "stored" or reason.startswith((UNCHECKED, "name:", "meaning:name=", "meaning:type="))


def _joined_on(g: Gaia, asset_id: str) -> set[str]:
    """This table's columns that link it to others, on either side, unless a person turned the link down."""
    from gaia.domain.keys import columns_of
    from gaia.services import table_keys as tk

    out: set[str] = set()
    if not tk.installed(g):
        return out
    gone = (Status.REJECTED.value, Status.RETIRED.value, Status.SUPERSEDED.value)
    for r in g.store.select(tk.TABLE, {"is_current": True}):
        if r["status"] in gone or r["kind"] == tk.PRIMARY:
            continue
        if str(r["asset_id"]).lower() == asset_id.lower():
            out |= {c.lower() for c in columns_of(r)}
        if str(r["ref_asset"]).lower() == asset_id.lower():
            out |= {str(c).lower() for c in items.loads(r.get("ref_columns_json"), []) or []}
    return out


def said_kind(category: str | None) -> str:
    """A kind of personal data the way people say it, for several values: "email addresses"."""
    known = {
        "name": "people's names",
        "person_name": "people's names",
        "email": "email addresses",
        "phone": "phone numbers",
        "address": "addresses",
        "geo": "locations",
        "ssn": "social security numbers",
        "birth_date": "birth dates",
        "service_date": "dates of care",
        "mrn": "medical record numbers",
        "ip_address": "IP addresses",
        "url": "web addresses",
        "biometric": "biometric data",
        "photo": "photos",
        "secret": "passwords, keys or tokens",
        "health": "health details",
        "pay": "what people are paid",
        "protected_trait": "personal traits the law protects",
    }
    c = str(category or "")
    if c in known:
        return known[c]
    return (
        c.replace("_", " ").removesuffix(" id").removesuffix(" number") + " numbers"
        if c
        else "personal values"
    )


def _reason(r: str) -> str:
    kind, _, what = r.partition(":")
    return {
        "tag": f"Tagged {what} in the catalog",
        "meaning": "Its meaning says it may be personal"
        if what == "pii=possible"
        else "Its meaning says it is personal"
        if "pii=" in what
        else f"Its meaning says it holds {said_kind(what.rpartition('=')[2])}",
        "name": f"Its name is one used for {said_kind(what)}",
        "field": f"The name of a field inside it is one used for {said_kind(what)}",
    }.get(kind, "Its profile was marked sensitive")


def _follow_settings(g: Gaia, st: TableState, column: str, current: dict[str, Row], draft: Any) -> None:
    """GAIA's own mask whose groups come from settings: propose the update when settings changed."""
    built = pipeline_masks.find(g, st.asset_id) if st.table_type.upper() in gov.PIPELINE_TYPES else None
    home = {"pipeline": {"id": built.pipeline_id, "table": built.name}} if built else {}
    probe = Control(kind="mask", asset_id=st.asset_id, column_name=column, params=home)
    row = current.get(probe.control_id())
    if row is None or row["status"] != Status.PUBLISHED.value or row["operation"] != "apply":
        return
    old = control_of(row)
    if old.params.get("groups_from") != "settings" or not clear_groups(g):
        return
    exempt = exempt_principals(g)
    if old.params.get("clear_groups") == clear_groups(g) and old.params.get("exempt") == exempt:
        return
    params = {**old.params, "clear_groups": clear_groups(g), "exempt": exempt}
    draft(
        old.model_copy(update={"params": params}),
        "Your settings changed who sees real values.",
        [f"Now: {gov.summary(old)}"],
        0.9,
    )


def _broad_access(g: Gaia, st: TableState, open_columns: int, draft: Any, stats: ScanStats) -> None:
    try:
        st.grants = ops(g).grants(AssetRef.parse(st.asset_id))
    except Exception as e:
        stats.errors.append(f"{st.asset_id}: couldn't read who has access: {scrub_error(e)}")
        return
    broad = {b.lower() for b in g.cfg.governance.broad_groups}
    for gr in st.grants:
        if gr.principal.lower() not in broad or gr.privilege not in ("SELECT", "MODIFY", "ALL PRIVILEGES"):
            continue
        if gr.level != "TABLE":
            if len(stats.inherited_access) < MAX_INHERITED:
                stats.inherited_access.append(
                    {"asset": st.asset_id, "group": gr.principal, "privilege": gr.privilege, "from": gr.level}
                )
            continue
        cols = "column" if open_columns == 1 else "columns"
        draft(
            grant(st.asset_id, gr.principal, gr.privilege, remove=True),
            f"{gr.principal} can read this table, and {open_columns} sensitive {cols} in it have no mask.",
            ["If you approve the masks instead, this group sees masked values and can keep its access."],
            0.7,
        )


# -- drift -------------------------------------------------------------------------------------------------
def check_drift(g: Gaia, states: dict[str, TableState], stats: ScanStats) -> list[str]:
    """Controls in place that someone changed outside GAIA: record it and propose putting them back."""
    out: list[str] = []
    rows = g.store.select(
        TABLE, {"is_current": True, "status": [Status.PUBLISHED.value, Status.DRIFTED.value]}
    )
    for row in rows:
        c = control_of(row)
        if c.operation == "remove" and c.kind != "grant":
            continue
        st = states.get(c.asset_id.lower())
        others: list[tuple[Control, TableState]] = []
        if c.params.get("pipeline"):
            try:
                c, st, others = placed(g, c, states)
            except Exception as e:
                stats.errors.append(f"{c.asset_id}: {scrub_error(e)}")
                continue
        if st is None:
            continue  # out of scope, or unreadable (in errors): never reported as changed
        try:
            if c.kind == "grant":
                st.grants = ops(g).grants(AssetRef.parse(c.asset_id))
        except Exception as e:
            stats.errors.append(f"{c.asset_id}: couldn't read who has access: {scrub_error(e)}")
            continue
        applied = items.loads(row.get("applied_json"), {}) or {}
        if gov.satisfied(c, st, applied.get("body")) and all(gov.satisfied(o, s) for o, s in others):
            if row["status"] == Status.DRIFTED.value:  # someone put it back
                _keep(g, row)
            continue
        live = _before(c, st, others)
        if row["status"] == Status.PUBLISHED.value:
            g.store.insert(
                "gaia_drift_events",
                [
                    items.existing(
                        g.store,
                        "gaia_drift_events",
                        {
                            "drift_id": items.new_id(),
                            "entity_type": ITEM,
                            "entity_id": row["control_id"],
                            "platform_value": items.dumps(live),
                            "gaia_value": row["params_json"],
                            "changed_by": None,
                            "changed_by_source": "unknown",
                            "detected_at": items.now(),
                            "status": "open",
                            "drift_kind": c.kind,
                        },
                    )
                ],
            )
            items.set_status(g.store, ITEM, row, Status.DRIFTED, actor=SCANNER, actor_type=ActorType.SERVICE)
            out.append(f"{c.asset_id}: {gov.title(c)}")
        if blocked := _problem_anywhere(g, c, st, others):
            _skip(stats, blocked, _place(c))
            items.set_fields(
                g.store, ITEM, row, {"publish_error": blocked}, actor=SCANNER, action="publish_error"
            )
            continue
        _write(
            g,
            c,
            st,
            actor=SCANNER,
            actor_type=ActorType.SERVICE,
            proposed_by=DRIFT,
            rationale=(
                "The mask is gone from a table the pipeline builds: an update of code without the mask took it off, or "
                "someone did. Approve to put it back, and release the pipeline's new code so that it stays."
                if c.params.get("pipeline")
                else "Someone changed this outside Gaia. Approve to put it back, reject to accept the change."
            ),
            evidence=[f"Approved: {gov.summary(c)}", f"Now: {_now_words(c, live)}"],
            confidence=1.0,
            action="drift_proposal",
            previous=row,
            others=others,
        )
    return out


def _now_words(c: Control, live: dict[str, Any]) -> str:
    """What someone outside Gaia left on the table, in a sentence."""
    if c.kind == "mask":
        if not (now := live.get("mask")):
            return f"{c.column_name} has no mask, so everyone who can read the table sees its values."
        name = str((now or {}).get("function") or "") if isinstance(now, dict) else ""
        return f"{c.column_name} has another mask{f', {name}' if name else ''}."
    if c.kind == "row_filter":
        return (
            "The table has another row filter."
            if live.get("filter")
            else "The table has no row filter, so everyone who can read it sees every row."
        )
    if c.kind == "owner":
        return f"{live.get('owner') or 'Nobody'} owns the table."
    if c.kind == "grant":
        return (
            f"{c.params.get('principal')} has this access."
            if c.operation == "remove"
            else f"{c.params.get('principal')} doesn't have this access any more."
        )
    return f"{c.column_name} doesn't have the tag any more."


def _keep(g: Gaia, row: Row) -> None:
    from gaia.services.publish import resolve_drift

    resolve_drift(g, str(row["control_id"]), SCANNER, resolution="restored")
    items.add_version(
        g.store,
        ITEM,
        row,
        {**row, "status": Status.PUBLISHED.value, "publish_error": None},
        actor=SCANNER,
        actor_type=ActorType.SERVICE,
        action="restored_outside",
    )


# -- applying ----------------------------------------------------------------------------------------------
@dataclass
class ApplyStats:
    decided: int = 0  # requests a person decided while Gaia was checking them
    checked: int = 0  # requests from the app that now have their statements
    turned_down: int = 0
    applied: int = 0
    waiting: int = 0  # masks to take off once the pipeline's code no longer has them
    back_to_review: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def apply_approved(g: Gaia, control_ids: Iterable[str] | None = None) -> ApplyStats:
    """Check what people asked for in the app, then run every approved control not applied yet. Failures stay
    approved and are tried again on the next run."""
    stats = ApplyStats()
    follow_choices(g, APPLIER)
    check_requests(g, stats)
    only = {str(x) for x in control_ids} if control_ids is not None else None
    rows = g.store.select(
        TABLE, {"is_current": True, "status": Status.APPROVED.value}, order_by="reviewed_at"
    )
    todo = []
    for row in rows:
        if only is None or str(row["control_id"]) in only:
            todo.append(row)
    _run(g, todo, stats)
    return stats


def _run(g: Gaia, rows: list[Row], stats: ApplyStats) -> None:
    rewrite: set[str] = set()
    for row in rows:
        try:
            _apply(g, row, stats)
        except Exception as e:
            msg = scrub_error(e, 1000)
            stats.failed += 1
            stats.errors.append(f"{row['asset_id']}: {row['title']}: {msg}")
            items.set_fields(
                g.store, ITEM, row, {"publish_error": msg}, actor=APPLIER, action="publish_error"
            )
        if home := control_of(row).params.get("pipeline"):
            rewrite.add(str(home["id"]))
    for pid in sorted(rewrite):
        _rewrite_code(g, pid)


def _rewrite_code(g: Gaia, pid: str) -> None:
    """Draft the pipeline again when its code lacks a mask or still has one. An engineer approves the code."""
    from gaia.services.pipelines import draft

    try:
        if not draft.out_of_step(g, pid):
            return
        projects = [str(p) for p in draft.load_spec(g, pid).project_ids]
        names = [
            str(r["name"]) for r in g.store.select("gaia_map_projects") if str(r["project_id"]) in projects
        ]
        draft.draft(g, sorted(set(names)))
    except Exception as e:  # the mask stands, and the release says what is missing
        log.warning("couldn't draft %s again: %s", pid, scrub_error(e))


def _alone(g: Gaia, row: Row) -> bool:
    """Whether the approval was given as an admin's own, with that flag in the audit log (D-255). The row alone could
    have been written by anything; the review service is what writes the flag, after checking the role."""
    return any(
        "self_approval" in str(r.get("sod_exception") or "")
        for r in g.store.select(
            "gaia_audit_log",
            {"entity_type": ITEM, "entity_id": str(row["control_id"]), "actor": str(row["reviewer"])},
        )
    )


def _apply(g: Gaia, row: Row, stats: ApplyStats) -> None:
    if not row.get("reviewer") or (_same(row["reviewer"], proposer(row)) and not _alone(g, row)):
        raise PermissionError("It wasn't approved by a second person, so Gaia won't run it.")
    c = control_of(row)
    c, st, others = placed(g, c)
    approved = items.loads(row["statements_json"], [])
    seen, live = items.loads(row["before_json"], {}), items.loads(items.dumps(_before(c, st, others)), {})
    retry = bool(row.get("publish_error"))
    # The statements are built again from the reviewed settings, never taken from the stored text alone.
    todo = steps(g, c, st, others)
    now = _flat(todo)
    if c.params.get("pipeline") and c.operation == "remove":
        if _wait_for_code(g, row, c, stats):
            return
        # The new code may have taken the mask off by itself: what is left to run was approved.
        blocked = None
        changed = not set(now) <= set(approved)
    else:
        # A run that stopped half way may have done it already: nothing is left but recording it.
        if retry and _done_already(g, c, st) and all(gov.satisfied(o, s) for o, s in others):
            _published(g, row, c, st, stats)
            return
        blocked = _problem_anywhere(g, c, st, others)
        changed = seen != live or now != approved
    if not items.unchanged(g.store, ITEM, row):
        # Decided or asked for differently since this run read it: nothing runs, and nothing of this version
        # goes back to review either. What the person left is checked on its own (D-283).
        stats.decided += 1
        return
    if changed or blocked:
        _back_to_review(g, row, c, st, blocked, stats, others)
        return
    with platform_write(
        g.store,
        actor=APPLIER,
        entity_type=ITEM,
        entity_id=str(row["control_id"]),
        op=f"governance_{c.kind}",
        target={
            "object": f"{c.asset_id}{'.' + c.column_name if c.column_name else ''}",
            "kind": c.kind,
            "operation": c.operation,
        },
        before=live,
        intended={"operation": c.operation, "statements": now},
        approval_ref=f"{ITEM}:{row['control_id']}:v{row['version']} by {row['reviewer']}",
    ) as w:
        for where, sql in todo:
            ops(g).apply(where, sql)
        c, after, rest = placed(g, c)
        if not all(gov.satisfied(o, s) for o, s in [(c, after), *rest]):
            raise RuntimeError("Databricks accepted the change, but the table doesn't show it yet.")
        w.note(result=_before(c, after, rest))
    _published(g, row, c, after, stats)


def _wait_for_code(g: Gaia, row: Row, c: Control, stats: ApplyStats) -> bool:
    """A pipeline whose code still has the mask would put it back, and would fail once the function is gone. So
    the function goes last, after the new code is deployed everywhere."""
    where = pipeline_masks.still_deployed(g, c.params["pipeline"]["id"], c.function)
    if not where:
        return False
    stats.waiting += 1
    msg = (
        f"Approved. Waiting for the pipeline's new code, without this mask, in {' and '.join(where)}. Draft and "
        "release the pipeline; Gaia finishes this at its next daily check."
    )
    if row.get("publish_error") != msg:
        items.set_fields(g.store, ITEM, row, {"publish_error": msg}, actor=APPLIER, action="waiting_for_code")
    return True


def _done_already(g: Gaia, c: Control, st: TableState) -> bool:
    if not gov.satisfied(c, st):
        return False
    if c.kind in ("mask", "row_filter"):
        if c.operation == "remove":
            return True
        done = [r for r in _writes(g, c) if r.get("outcome") == "failed"]
        return bool(done) and _expected_body(g, c, st) == _squash(gov.live_body(c, st))
    return True


def _writes(g: Gaia, c: Control) -> list[Row]:
    return g.store.select(
        "gaia_audit_log",
        {"entity_type": ITEM, "entity_id": c.control_id(), "action": f"platform:governance_{c.kind}"},
    )


def _squash(sql: str | None) -> str:
    return " ".join(str(sql or "").split())


def _expected_body(g: Gaia, c: Control, st: TableState) -> str:
    create = next((s for s in ops(g).statements(c, st) if s.startswith("CREATE")), "")
    return _squash(create.partition(" RETURN ")[2])


def _published(g: Gaia, row: Row, c: Control, st: TableState, stats: ApplyStats) -> None:
    from gaia.services.publish import resolve_drift, text_hash

    resolve_drift(g, str(row["control_id"]), APPLIER, resolution="restored")
    for h in items.history(g.store, ITEM, str(row["control_id"])):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(g.store, ITEM, h, Status.SUPERSEDED, actor=APPLIER, actor_type=ActorType.SERVICE)
    items.set_published(
        g.store,
        ITEM,
        row,
        actor=APPLIER,
        extra={
            "published_at": items.now(),
            "published_hash": text_hash(str(row["statements_json"])),
            "publish_error": None,
            "applied_json": items.dumps({"body": gov.live_body(c, st)}),
        },
    )
    stats.applied += 1


def _back_to_review(
    g: Gaia,
    row: Row,
    c: Control,
    st: TableState,
    blocked: str | None,
    stats: ApplyStats,
    others: list[tuple[Control, TableState]] | None = None,
) -> None:
    """The table isn't as the approver saw it: nothing runs, and the approver decides on it again."""
    stats.back_to_review += 1
    if blocked:
        _turn_down(g, row, blocked, f"Not applied. {blocked}")
        return
    _write(
        g,
        c,
        st,
        actor=APPLIER,
        actor_type=ActorType.SERVICE,
        proposed_by=str(row["proposed_by"]),
        rationale=str(row.get("rationale") or ""),
        evidence=[
            f"The table changed after {row['reviewer']} approved this, so it needs a new decision.",
            *items.loads(row.get("evidence_json"), []),
        ],
        confidence=float(row.get("confidence") or 0),
        action="back_to_review",
        previous=row,
        others=others,
    )


# -- for the app -------------------------------------------------------------------------------------------
def in_place(row: Row) -> bool:
    return row["status"] == Status.PUBLISHED.value and row["operation"] == "apply"


def in_force(g: Gaia, rows: list[Row]) -> dict[str, Row]:
    """Control id -> the version still on the table under a waiting or approved change (``rows``): nothing
    changes there until the new one is applied."""
    ids = [str(r["control_id"]) for r in rows if int(r.get("version") or 1) > 1]
    if not ids:
        return {}
    older = g.store.select(TABLE, {"control_id": ids, "status": Status.PUBLISHED.value, "is_current": False})
    out: dict[str, Row] = {}
    for r in sorted(older, key=lambda r: int(r["version"])):
        out[str(r["control_id"])] = r
    return {k: r for k, r in out.items() if r["operation"] == "apply"}


def controls(g: Gaia) -> list[Row]:
    if not g.store.table_exists(TABLE):
        return []
    return g.store.select(TABLE, {"is_current": True}, order_by="asset_id")
