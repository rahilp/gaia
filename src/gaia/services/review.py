"""Review service: the one approval flow every module uses (spec 8.4, 12.1 Review item actions)."""

from __future__ import annotations

import fnmatch
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import audit_context, keys, matching, own_words, questions, rule_words
from gaia.domain.config import Domain
from gaia.domain.enums import PII, ActorType, Role, Status
from gaia.domain.evidence import canonical_time
from gaia.domain.review import Actor, Approval, OnBehalf, route_proposal
from gaia.services import access, business_rules, items, leftout, separation, sqlread, sqlsafe
from gaia.services import roles as role_grants
from gaia.services.access import PermissionDenied
from gaia.services.items import ITEM_TYPES, QUEUE_VIEW

__all__ = ["NO_BULK", "BulkResult", "PermissionDenied", "ReviewService"]

REPLACED_WAIT = 1.5  # seconds a job needs between ending one version and saving the next


class ReplacedNow(KeyError):
    """A job is saving a new version of the item at this moment, so there is none to decide on yet."""

    def __init__(self) -> None:
        super().__init__(
            "Gaia is updating this one right now, so nothing was saved. Try again in a few seconds."
        )


DECIDED = (Status.APPROVED, Status.PUBLISHED, Status.REJECTED, Status.RETIRED)


class AlreadyDecided(ValueError):
    """The item was decided in the meantime, by someone else or in another tab. ``did``, ``by`` and ``at`` say
    what happened to it, so the page can say it in the person's own time."""

    as_written = True  # it names the person who decided

    def __init__(self, row: Row) -> None:
        status = Status(row["status"])
        self.did = "approved" if status == Status.PUBLISHED else status.value
        self.by, self.at = str(row.get("reviewer") or ""), row.get("reviewed_at")
        self.decided = status in DECIDED
        super().__init__(
            f"This was already {self.did}{f' by {self.by}' if self.by else ''}, so nothing was saved."
            if self.decided
            else "This doesn't wait for a decision any more, so nothing was saved."
        )


# Approving these creates or certifies something on the platform, so each needs its own decision.
NO_BULK = {
    "map_artifact",
    "kpi",
    "kpi_candidate",
    "business_rule",
    "ref_table",
    "gov_control",
    "dq_correction",
    "source_system",
    "match_set",
}
# Who may see data (D-171): only the security role decides, an admin alone can't, nothing is edited on the way,
# and undoing one is a new proposal.
SECURITY_ITEMS = {"gov_control"}
# An approval of these only records a decision and, for meanings and descriptions, writes a comment that can be
# taken back; so whoever just approved one can undo it (D-177). Everything else is retired instead.
UNDOABLE = {
    "column_meaning",
    "table_meaning",
    "table_description",
    "dq_rule",
    "dq_correction",  # its view is built again without it
    "mapping",
    "map_join",
    "map_branch",
    "map_filter",
    "table_key",  # the publisher takes the key off the catalog again
}
TAKEN_BACK = {
    "kpi_candidate"
}  # its choice of a version is undone as a whole (``decide.choose_again``, D-258)
# Taking one back right after its approval retires it: the publisher removes what the catalog already has (D-265)
RETIRED_TO_UNDO = {"ref_table"}
UNDO_MINUTES = 60
# Approving one of these without changing it only sets its status, so many can go in one statement (D-227).
TOGETHER = {"column_meaning", "table_meaning", "table_description", "dq_rule", "mapping"}
TOGETHER_AT_ONCE = 25
# What Gaia may approve without a person, when an admin turns that on (D-187): an approval that only records
# a decision and writes a comment that can be taken back.
AUTO_APPROVABLE = {"column_meaning"}
# SQL a person can type while approving or changing an item. Nobody drafted or test-ran it, so it gets the
# refusals a draft gets (services/sqlsafe): one expression, nothing that reaches outside the data.
COPIES = ":copies"  # the row filter that leaves exact copies out (mapping/copies.py)
SQL_EDITS: dict[str, dict[str, str]] = {
    "mapping": {"transform_expr": "the expression"},
    "map_join": {"condition_sql": "the join condition"},
    "map_filter": {"filter_sql": "the row filter"},
    "kpi": {"expression_sql": "the formula"},
}
# Where GAIA's own references may stand: the mapping code replaces them before the SQL runs.
SQL_REFS: dict[str, tuple[str, ...]] = {"mapping": sqlsafe.MAPPING_REFS, "map_filter": sqlsafe.RULE_REFS}


# What the app says after a save that was not an approval, because the person changed a KPI's formula (D-198).
FORMULA_WAITS = "Saved. Because you changed the formula, someone else has to approve it."


PERSONAL_UNANSWERED = (
    "Say whether this column is personal first. Gaia couldn't tell, so it keeps the values hidden until someone "
    "answers."
)


def asks_if_personal(item_type: str, row: Row) -> bool:
    """The draft still asks whether its column is personal, and approving it as it stands would say it isn't
    and show the values (D-216). Also when it was asked in older words."""
    return (
        item_type == "column_meaning"
        and str(row.get("pii") or "none").lower() == "none"
        and questions.asks_if_hidden(row.get("question_for_owner"))
    )


def approvable_together(item_type: str, row: Row, min_confidence: float) -> bool:
    """Whether "Approve all" takes this waiting draft: Gaia is sure of it and asks nobody anything. The figures
    that say how many Gaia is sure about count the same drafts, so the button does what it says."""
    return (
        item_type not in NO_BULK
        and not str(row.get("proposed_by") or "").startswith("user:")  # Gaia isn't sure of it, a person is
        and row.get("status") == Status.PROPOSED.value
        and row.get("assigned_role") == Role.ENGINEER.value
        and float(row.get("confidence") or 0) >= min_confidence
        and not asks_if_personal(item_type, row)
        and not (item_type == "dq_rule" and (could_not_run(row) or rows_break_it(row)))
        and not leftout.takes_out(item_type, row)  # its rows are looked at first (D-254)
        and not (item_type == "map_branch" and keys.missing_part(row))  # it changes the table's key
        # the review queue's own rows don't carry a key's columns; approving checks them again either way
        and not (item_type == "table_key" and row.get("columns_json") and keys.approval_problem(row))
    )


def rows_break_it(row: Row) -> bool:
    """A quality rule that rows break today: somebody looks at the rows before it counts."""
    return int(row.get("dryrun_rows_failed") or 0) > 0


def could_not_run(row: Row) -> bool:
    """A quality rule whose test run failed: Gaia knows nothing about how it works out on the data."""
    return any("could not run" in str(x) for x in items.loads(row.get("evidence_json"), []) or [])


def _personal_answered(row: Row, edits: Row, actor: Actor) -> Row:
    """What approving with an answer changes: the question is gone and the evidence says who answered it, in the
    words ``answer`` uses."""
    choice = questions.NOT_PERSONAL if str(edits["pii"]).lower() == "none" else questions.PERSONAL
    said = questions.ANSWERS[questions.HIDDEN][choice].format(who=actor.name, values="")
    return {
        "question_for_owner": questions.without(row, questions.HIDDEN),
        "evidence_json": items.dumps([*(items.loads(row.get("evidence_json"), []) or []), said]),
    }


def _own_words(item_type: str, row: Row, edits: Row, actor: Actor) -> Row:
    """The reasons for a text a person has just replaced go with it. The answers people gave stay."""
    if not own_words.rewritten(item_type, row, edits):
        return {}
    given = list(questions.answered(row).values()) if item_type == "column_meaning" else []
    return {
        "evidence_json": items.dumps([own_words.WROTE.format(who=actor.name), *given]),
        "rationale": None,
    }


def same_formula(a: Any, b: Any) -> bool:
    """Whether two KPI formulas read the same to Spark: spacing, comments and the case of names don't count."""
    x, y = str(a or "").strip(), str(b or "").strip()
    if x == y:
        return True
    try:
        return bool(x and y) and sqlread.words(x) == sqlread.words(y)
    except Exception:  # text that isn't SQL is only the same when it is the same text
        return False


def formula_author(store: StateStore, row: Row) -> str | None:
    """The person who wrote the formula a KPI version holds: whoever proposed the first of the versions that
    carry it, going back from this one. None when no person did (Gaia found it in use, a business rule
    changed, someone edited the metric view). Reopening a KPI or editing its name doesn't make it yours."""
    hist = {int(h["version"]): h for h in items.history(store, "kpi", str(row["kpi_id"]))}
    first, v = row, int(row["version"]) - 1
    while v in hist and same_formula(hist[v].get("expression_sql"), row.get("expression_sql")):
        first, v = hist[v], v - 1
    by = str(first.get("proposed_by") or "")
    return by.removeprefix("user:") if by.startswith("user:") else None


def checked_edits(item_type: str, edits: Row) -> Row:
    """``edits`` with their SQL checked and stored without comments. Raises ``ValueError`` in plain words."""
    out = dict(edits)

    def safe(sql: str, what: str) -> str:
        try:
            return sqlsafe.checked_expression(sql, SQL_REFS.get(item_type, ()))
        except sqlsafe.UnsafeSQL as e:
            raise ValueError(f"Gaia can't use {what}: {str(e).rstrip('.')}.") from e

    for f, what in SQL_EDITS.get(item_type, {}).items():
        if isinstance(out.get(f), str) and out[f].strip():
            out[f] = safe(out[f], what)
    if item_type == "kpi" and out.get("dimensions_json"):
        try:
            dims = items.loads(out["dimensions_json"], None)
        except ValueError:
            dims = None
        if not isinstance(dims, list):
            raise ValueError('The dimensions must be a list, such as ["region"].')
        for d in dims:
            expr = d.get("expr") if isinstance(d, dict) else d
            if not isinstance(expr, str) or not expr.strip():
                raise ValueError("Every dimension needs a column or an expression.")
            try:  # a column's name with a note passes; it is resolved, or left out, where it is used
                sqlsafe.check_loose(expr)
            except sqlsafe.UnsafeSQL as e:
                raise ValueError(f"Gaia can't use the dimension {expr[:60]}: {str(e).rstrip('.')}.") from e
    return out


@dataclass
class BulkResult:
    approved: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


OnApproved = Callable[[str, Row], None]


def kpi_owner(actor: Actor, row: Row, roles: set[Role], on_behalf: OnBehalf | None) -> str:
    """Who owns a KPI being certified (D-134): whoever agreed on-behalf, the certifier if they hold the owner
    role, else the assigned owner (an admin override doesn't make the admin the owner)."""
    assigned = str(row.get("assigned_to") or row.get("owner") or "")
    if on_behalf is not None:
        return on_behalf.acting_for
    if Role.OWNER in roles or not assigned:
        return actor.name
    return assigned


NEEDS = {
    "owner": "the business owner of this table",
    "engineer": "an engineer",
    "admin": "a Gaia admin",
    "security": "someone with the security role",
}


def _refs(raw: Any) -> set[str]:
    try:
        got = items.loads(raw, []) if isinstance(raw, str) else raw
    except ValueError:  # typed text that isn't a list
        got = None if raw is None else [raw]
    return {str(x).strip().lower() for x in (got if isinstance(got, list | tuple) else [got]) if x}


def wrote_it(row: Row, actor: Actor) -> bool:
    """Whether this person wrote what is waiting: approving it is flagged, turning it down is withdrawing it."""
    return str(row.get("proposed_by") or "").lower() == f"user:{actor.name}".lower()


class ReviewService:
    def __init__(
        self,
        store: StateStore,
        *,
        bulk_min_confidence: float = 0.9,
        on_approved: OnApproved | None = None,
        domains: Callable[[], list[Domain]] | None = None,
        two_people: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        self.bulk_min_confidence = bulk_min_confidence
        self.on_approved = on_approved
        self.domains = domains or (lambda: [])
        # ``review.two_people`` (D-255). Not given: the strict rules, for admins too
        self.two_people = two_people or (lambda: True)
        # what else changes with a mapping's SQL when a person rewrites it; raises when it can't run (D-227)
        self.mapping_edit: Callable[[Row, str], Row] | None = None
        # tries a mapping whose SQL didn't run once more, and gives the new result to keep; raises when it still doesn't
        self.mapping_retry: Callable[[Row], Row] | None = None
        # what a row filter with a changed condition leaves out; raises when it can't run
        self.filter_edit: Callable[[Row], Row] | None = None
        # raises when a quality rule can't run, so it is never approved; told whether to run it on the data
        self.rule_check: Callable[[Row, bool], object] | None = None
        # raises when the formula of a business rule can't run, so nobody approves it
        self.formula_runs: Callable[[Row], object] | None = None
        # a KPI's formula as a person changed it -> the text to store; raises in words when it doesn't work
        self.formula_check: Callable[[Row, str], str] | None = None
        # the unit that goes with a KPI's changed formula, when the person didn't give one
        self.unit_after: Callable[[Row, str], Row] | None = None

    # -- roles ------------------------------------------------------------------------------------
    def roles_for(self, actor: Actor, asset: str | None, *, given: list[Row] | None = None) -> set[Role]:
        """``given``: the rows of ``gaia_roles``, when they were read a moment ago for several items at once."""
        out: set[Role] = set()
        principals = {p.lower() for p in actor.principals}
        for r in self.store.select("gaia_roles") if given is None else given:
            if str(r["principal"]).lower() not in principals:
                continue
            pattern = str(r.get("scope_pattern") or "*").lower()
            if asset is None or fnmatch.fnmatch(str(asset).lower(), pattern):
                out.add(Role(r["role"]))
        # domain stewards review their domain's tables (D-074)
        for d in self.domains():
            if {s.lower() for s in d.stewards} & principals and (
                asset is None or any(fnmatch.fnmatch(str(asset).lower(), p.lower()) for p in d.tables)
            ):
                out.add(Role.OWNER)
        # The auditor role is read-only and overrides every other role, a steward's owner role included (D-144)
        if Role.AUDITOR in out:
            return {Role.AUDITOR}
        return out

    def global_roles(self, actor: Actor) -> set[Role]:
        """The roles ``actor`` holds on every table. Settings, roles, masking and the audit log aren't about one
        table, so a role given for some tables (``sales.*.*``) or a domain steward's owner role doesn't count
        for them. ``roles_for(actor, None)`` answers the looser question: any role on any table."""
        principals = {p.lower() for p in actor.principals}
        out = {
            Role(r["role"])
            for r in self.store.select("gaia_roles")
            if str(r["principal"]).lower() in principals and role_grants.everywhere(r.get("scope_pattern"))
        }
        return {Role.AUDITOR} if Role.AUDITOR in out else out

    def alone(self, roles: set[Role]) -> bool:
        """Whether someone with ``roles`` may do every step alone, with each one flagged: an admin, unless this
        company wants two people (D-255)."""
        return Role.ADMIN in roles and not self.two_people()

    def _roles_ok(self, actor: Actor, row: Row, item_type: str, action: str) -> tuple[bool, str, set[Role]]:
        """(allowed, the role it needs, the actor's roles). Checks only; logs nothing."""
        t = ITEM_TYPES[item_type]
        asset = row.get(t.asset_sql) if t.asset_sql in row else None
        roles = self.roles_for(actor, asset)
        if item_type == "match_set":  # the rules read several tables, so the role has to hold on every one
            for s in (items.loads(row.get("plan_json"), {}) or {}).get("sources") or []:
                roles &= self.roles_for(actor, str(s.get("asset")))
        assigned = Role(row.get("assigned_role") or Role.ENGINEER.value)
        status = Status(row["status"])
        if item_type in SECURITY_ITEMS:
            own = (
                action == "reject" and str(row.get("proposed_by") or "") == f"user:{actor.name}"
            )  # withdraw it
            ok = (
                Role.AUDITOR not in roles
                and (own or bool(roles & {Role.SECURITY, Role.ADMIN}))  # their own proposal: _check_control
                and action != "send_to_owner"
            )
            return ok, Role.SECURITY.value, roles
        if action == "send_to_owner":
            need = Role.ENGINEER
        elif assigned == Role.OWNER or status == Status.NEEDS_OWNER:
            need = Role.OWNER
            if not roles & {Role.OWNER, Role.ADMIN, Role.AUDITOR} and self._was_asked(actor, row, item_type):
                roles = roles | {Role.OWNER}
        else:
            need = Role.ENGINEER
        return (Role.ADMIN in roles or need in roles), need.value, roles

    def _was_asked(self, actor: Actor, row: Row, item_type: str) -> bool:
        """Whether Gaia or an admin asked this person, or their group, to decide this one item for the owner. That
        is enough for this item alone: Gaia asks a table's owner in the catalog, who often has no role in Gaia, and
        about a new table it asks the owner of the table it reads first. An engineer or another owner who passes
        it on gives nobody a role (D-227, D-258)."""
        to = str(row.get("assigned_to") or "").lower()
        if not to or to not in {p.lower() for p in actor.principals}:
            return False
        if Role.AUDITOR in self.roles_for(actor, None):
            return False
        asked = self._askings(row, item_type)
        return not asked or Role.ADMIN.value in (items.loads(asked[0].get("roles_json"), []) or [])

    def _askings(self, row: Row, item_type: str) -> list[Row]:
        """The times a person asked whoever this item is assigned to now, newest first."""
        to = str(row.get("assigned_to") or "").lower()
        return [
            r
            for r in self.store.select(
                "gaia_audit_log",
                {
                    "entity_type": item_type,
                    "entity_id": str(row[ITEM_TYPES[item_type].id_col]),
                    "action": ["reassign", f"status:{Status.NEEDS_OWNER.value}"],
                    "actor_type": ActorType.USER.value,
                },
                order_by="event_at DESC",
            )
            if str((items.loads(r.get("after_json"), {}) or {}).get("assigned_to") or "").lower() == to
        ]

    def _approval(
        self, actor: Actor, row: Row, item_type: str, kind: str, on_behalf: OnBehalf | None = None
    ) -> Approval:
        """How this decision is given (D-134): an admin deciding where the owner is needed is a flagged
        override; an approval agreed outside GAIA carries who, how and the evidence."""
        _, need, roles = self._roles_ok(actor, row, item_type, "approve")
        if str(row.get("assigned_to") or "").lower() in {p.lower() for p in actor.principals}:
            roles = {*roles, Role.OWNER}  # it was theirs to decide: nobody was passed over
        return separation.override_for(kind, roles, need, row, on_behalf)

    def _rewritten(self, item_type: str, row: Row, edits: Row) -> Row:
        if item_type == "map_filter" and self.filter_edit is not None:
            sql = str(edits.get("filter_sql") or "").strip()
            if sql and sql != str(row.get("filter_sql") or "").strip():
                return {**edits, **self.filter_edit({**row, **edits})}
        if item_type != "mapping" or self.mapping_edit is None:
            return edits
        was = str(row.get("transform_expr") or "")
        sql = str(edits.get("transform_expr") or was).strip()
        refs = edits.get("source_refs_json")
        moved = refs is not None and _refs(refs) != _refs(row.get("source_refs_json"))
        if not sql or (sql == was and not moved):
            return edits
        out = self.mapping_edit({**row, **edits}, sql)
        if moved and _refs(refs) != _refs(out["source_refs_json"]):
            raise ValueError(
                "The source columns come from the SQL, and it reads other ones. Change the SQL to read another column."
            )
        return {**edits, **out}

    def labelled(self, row: Row) -> Row:
        """A rule with the approved name of its column, for the sentence Gaia writes about it."""
        col = str(row.get("column_name") or "")
        if not col or row.get("column_label"):
            return row
        named = self.store.select("gaia_column_meanings", {"asset_id": row["asset_id"], "is_current": True})
        for c in named:
            if str(c["column_name"]).lower() == col.lower() and c["status"] in ("approved", "published"):
                return {**row, "column_label": c.get("business_name")}
        return row

    def _can_run(self, row: Row, new: Row) -> None:
        """Raise when this quality rule can't run on its table. One whose check changed, or whose last try failed,
        is run on today's data first."""
        if self.rule_check is not None:
            changed = any(row.get(k) != new.get(k) for k in ("rule_type", "column_name", "params_json"))
            self.rule_check(new, changed or could_not_run(new))

    def _formula_works(self, row: Row, edits: Row) -> Row:
        """The changed formula, tried on the table as Add KPI does: one that names a wrong column would only fail
        minutes later, when it is published."""
        if self.formula_check is None:
            return edits
        sql = self.formula_check(row, str(edits["expression_sql"]))
        given = "unit" in edits and edits["unit"] != row.get("unit")
        counted = self.unit_after(row, sql) if self.unit_after and not given else {}
        return {**edits, **counted, "expression_sql": sql}

    def may(self, actor: Actor, row: Row, item_type: str, action: str) -> bool:
        """Whether ``actor`` may take ``action`` on ``row``; a probe, so nothing is logged."""
        return self._roles_ok(actor, row, item_type, action)[0]

    def _require(self, actor: Actor, row: Row, item_type: str, *, action: str) -> set[Role]:
        ok, need, roles = self._roles_ok(actor, row, item_type, action)
        if not ok:
            t = ITEM_TYPES[item_type]
            who = f": {row['assigned_to']}" if row.get("assigned_to") and need == Role.OWNER.value else ""
            raise self._deny(
                actor,
                action,
                f"{need} role",
                f"You can't {action} this. It takes {NEEDS.get(str(need), f'the {need} role')}{who}.",
                item_type,
                str(row[t.id_col]),
            )
        return roles

    def _deny(
        self, actor: Actor, action: str, required: str, message: str, entity_type: str, entity_id: str
    ) -> PermissionDenied:
        return access.deny(
            self.store,
            actor,
            action=action,
            required=required,
            message=message,
            entity_type=entity_type,
            entity_id=entity_id,
        )

    # -- reads ------------------------------------------------------------------------------------
    def queue(
        self,
        *,
        module: str | None = None,
        role: str | None = None,
        assigned_to: str | None = None,
        min_confidence: float | None = None,
        asset_like: str | None = None,
    ) -> list[Row]:
        where: dict[str, Any] = {}
        if module:
            where["module"] = module
        if role:
            where["assigned_role"] = role
        if assigned_to:
            where["assigned_to"] = assigned_to
        rows = self.store.select(QUEUE_VIEW, where or None)
        if min_confidence is not None:
            rows = [r for r in rows if float(r["confidence"] or 0) >= min_confidence]
        if asset_like:
            rows = [r for r in rows if fnmatch.fnmatch(str(r["asset"]).lower(), asset_like.lower())]
        return sorted(rows, key=lambda r: (-float(r["confidence"] or 0), str(r["asset"]), str(r["title"])))

    def get(self, item_type: str, item_id: str) -> Row:
        row = items.get_current(self.store, item_type, item_id)
        if row is None:
            if items.history(self.store, item_type, item_id):
                raise ReplacedNow
            raise KeyError("This item isn't in Gaia any more, or the link to it is wrong.")
        return row

    # -- actions ----------------------------------------------------------------------------------
    def approve(
        self,
        item_type: str,
        item_id: str,
        actor: Actor,
        *,
        note: str | None = None,
        edits: Row | None = None,
        on_behalf: OnBehalf | None = None,
        exceptions: tuple[str, ...] = (),
    ) -> Row:
        row = self.get(item_type, item_id)
        if Status(row["status"]) not in (Status.PROPOSED, Status.NEEDS_OWNER):
            raise AlreadyDecided(row)
        alone = self.alone(self._roles_ok(actor, row, item_type, "approve")[2])
        if item_type in SECURITY_ITEMS:
            exceptions += self._check_control(row, actor, item_type, edits, on_behalf, alone)
        if item_type == "business_rule":
            return self._approve_rule(row, actor, note, edits, on_behalf)
        if item_type == "pipeline_artifact" and "owner" in items.loads(row.get("approvals_needed_json"), []):
            return self._approve_impact(row, actor, note, on_behalf)
        if item_type == "pipeline_artifact" and row.get("change_class") == "breaking":
            exceptions += separation.second_person(
                self.store,
                actor,
                self._impact_approver(row),
                action="approve_code_same_person",
                entity_type="pipeline_artifact",
                entity_id=str(row["artifact_id"]),
                what="this breaking change (you accepted its impact)",
                alone=alone,
            )
        # A KPI formula a person wrote is certified by someone else (D-135, D-198). Changing the formula here
        # is not an approval: it is saved as that person's proposal, further down.
        rewrites = (
            item_type == "kpi"
            and bool(edits)
            and "expression_sql" in (edits or {})
            and not same_formula((edits or {}).get("expression_sql"), row.get("expression_sql"))
        )
        by = str(row.get("proposed_by") or "")
        if item_type == "kpi" and not rewrites and (not row.get("certified_at") or by.startswith("drift:")):
            outside = by.startswith("drift:")  # the formula someone put in the metric view outside Gaia
            exceptions += separation.second_person(
                self.store,
                actor,
                {by.removeprefix("drift:") if outside else formula_author(self.store, row)},
                action="certify_kpi_same_person",
                entity_type="kpi",
                entity_id=str(row["kpi_id"]),
                what="this KPI (you changed it in the metric view)"
                if outside
                else "this KPI's formula (you wrote it)",
                alone=alone,
            )
        self._require(actor, row, item_type, action="approve")
        approval = self._approval(actor, row, item_type, "approve", on_behalf)
        if not exceptions and wrote_it(row, actor):
            exceptions = (separation.SELF_APPROVAL,)
        if exceptions:
            approval = Approval(
                approval.kind,
                approval.on_behalf,
                approval.override,
                approval.override_of,
                (*approval.exceptions, *exceptions),
            )
        if item_type == "mapping" and not {"transform_expr", "transform_type"} & set(edits or {}):
            from gaia.services.mapping.grain import grouping_sql

            if sql := grouping_sql(self.store, row):  # what the grouping counts becomes the mapping
                edits = {**(edits or {}), "transform_expr": sql, "transform_type": "derive"}
        if edits:
            bad = set(edits) - set(ITEM_TYPES[item_type].editable)
            if bad:
                raise ValueError(f"fields not editable on {item_type}: {sorted(bad)}")
            if item_type == "map_filter" and str(row["filter_id"]).endswith(COPIES):
                raise ValueError(
                    "This has no condition to change. To leave out other rows, add a row filter of its own."
                )
            edits = self._rewritten(item_type, row, checked_edits(item_type, edits))
            if item_type == "map_join":
                from gaia.services.mapping.joins import typed_edits

                edits = typed_edits(row, edits)
        asked = asks_if_personal(item_type, row)
        if asked and str((edits or {}).get("pii") or "").lower() not in set(PII):
            raise ValueError(PERSONAL_UNANSWERED)
        merged = {**row, **(edits or {})}
        business_rules.check_usable(self.store, item_type, merged)
        if item_type == "kpi":  # one reopened or restored may find its name taken since
            from gaia.services.semantics.decide import name_is_free

            name_is_free(
                self.store, str(row["source_asset"]), str(row["kpi_id"]), str(merged["name"]), official=True
            )
        if item_type == "map_join":
            from gaia.services.mapping.joins import approval_problem

            if problem := approval_problem(merged):
                raise ValueError(problem)
        if item_type == "table_key" and (problem := keys.approval_problem(merged)):
            raise ValueError(problem)
        if item_type == "map_artifact":
            from gaia.services.mapping.writer import approval_problem as code_problem

            if problem := code_problem(merged):
                raise ValueError(problem)
        if item_type == "match_set" and (problem := matching.approval_problem(merged)):
            raise ValueError(problem)
        if item_type == "dq_rule":
            self._can_run(row, merged)
        if rewrites:
            if by.startswith("drift:"):
                raise ValueError(
                    "This is a change someone made outside Gaia. Keep it or reject it as it is; after that "
                    "the formula can be changed in the KPI library."
                )
            return self.propose_formula(row, actor, self._formula_works(row, edits or {}), note=note)
        stamp = {"reviewer": actor.name, "reviewed_at": items.now(), "review_note": note}
        if item_type == "mapping" and self.mapping_retry is not None:
            stamp |= self.mapping_retry(merged)
        if item_type == "kpi" and not row.get("certified_at"):
            # A KPI written by hand: its approver certifies it. The owner is the business owner (whoever
            # agreed, the approver if they hold the owner role, else the assigned owner); D-134 amends D-100.
            _, _, roles = self._roles_ok(actor, row, item_type, "approve")
            owner = kpi_owner(actor, row, roles, on_behalf)
            stamp |= {"owner": owner, "certified_at": items.now(), "assigned_to": owner}
            stamp |= items.existing(self.store, "gaia_kpis", {"certified_by": actor.name})
        if edits:
            new = {k: v for k, v in row.items()}
            new.update(edits)
            if item_type == "dq_rule":
                new["description"] = rule_words.after_edit(
                    self.labelled(row), self.labelled(new), kept="description" in edits
                )
            new.update(_own_words(item_type, row, edits, actor))
            if asked:
                new.update(_personal_answered(new, edits, actor))
            new.update(stamp)
            new.update(
                status=Status.APPROVED.value,
                proposed_by=f"user:{actor.name}",
                proposed_at=items.now(),
                published_at=None,
                published_hash=None,
                publish_error=None,
            )
            result = items.add_version(
                self.store,
                item_type,
                row,
                new,
                actor=actor.name,
                actor_type=ActorType.USER,
                action="edit_and_approve",
                approval=approval,
            )
        else:
            result = items.set_status(
                self.store, item_type, row, Status.APPROVED, actor=actor.name, extra=stamp, approval=approval
            )
        business_rules.after_item_approved(self.store, item_type, result)
        if item_type == "ref_table" and result["status"] == Status.APPROVED.value:
            from gaia.services.mapping.refdata import after_approved

            after_approved(self.store, result)
        if self.on_approved:
            self.on_approved(item_type, result)
        return result

    def propose_formula(self, row: Row, actor: Actor, values: Row, *, note: str | None = None) -> Row:
        """Save a KPI formula a person wrote or changed as a version that waits for someone else (D-198).

        Whoever may approve the KPI could rewrite its formula and certify it in the same step, from the review
        page, the library or the command line: one person then signed off their own work on a number the
        whole company uses. The version this one is put on stays the one in use (``items.standing_version``):
        the metric view keeps it, and rejecting this one restores it."""
        back = Status.NEEDS_OWNER if row.get("assigned_role") == Role.OWNER.value else Status.PROPOSED
        owner = str(row.get("assigned_to") or row.get("owner") or "")
        standing = items.standing_version(self.store, "kpi", row)
        certified = row["status"] in (Status.APPROVED.value, Status.PUBLISHED.value) or standing is not None
        # Someone who goes on changing their own waiting change still changes the certified formula, so that
        # is the one their reviewer compares with, not their earlier try.
        revising = standing is not None and str(row.get("proposed_by") or "") == f"user:{actor.name}"
        was = str((standing if revising and standing is not None else row).get("expression_sql") or "")
        new: Row = {
            **row,
            **values,
            "status": back.value,
            "proposed_by": f"user:{actor.name}",
            "proposed_at": items.now(),
            "certified_at": None,
            "assigned_to": owner if owner and owner.lower() != actor.name.lower() else None,
            "evidence_json": items.dumps(
                [
                    f"formula written by {actor.name}",
                    f"formula before: {was}",
                    *(["the official formula stays in use until this one is approved"] if certified else []),
                ]
            ),
            "rationale": "A person changed the formula, so it is approved before it is used.",
            "reviewer": None,
            "reviewed_at": None,
            "review_note": note,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
            **items.existing(self.store, "gaia_kpis", {"certified_by": None, "publish_fix_json": None}),
        }
        return items.add_version(
            self.store, "kpi", row, new, actor=actor.name, actor_type=ActorType.USER, action="propose_formula"
        )

    def auto_approve(self, item_type: str, item_id: str, *, opinion: Row) -> Row:
        """Approve a draft without a person (D-187): Gaia is sure and a second model agrees. The caller checks
        the setting and the conditions; this records it. The audit row is ``auto_approve`` by a service, with
        the checker and its reason, and anyone who may approve the item can undo it."""
        from gaia.services import second_opinion as so

        if item_type not in AUTO_APPROVABLE:
            raise ValueError(f"{item_type} items are approved by a person")
        row = self.get(item_type, item_id)
        if row["status"] != Status.PROPOSED.value or row.get("assigned_role") != Role.ENGINEER.value:
            raise ValueError(f"{item_type} {item_id} isn't waiting for an engineer")
        if opinion.get("verdict") != so.AGREE or opinion.get("draft_hash") != so.draft_hash(row):
            raise ValueError("the second opinion isn't an agreement with this draft")
        if asks_if_personal(item_type, row):
            raise ValueError(PERSONAL_UNANSWERED)
        business_rules.check_usable(self.store, item_type, row)
        note = (
            f"{so.AUTO_NOTE}: Gaia was {float(row.get('confidence') or 0):.0%} sure and a second "
            f"model ({opinion.get('model') or opinion.get('endpoint') or 'unnamed'}) agreed."
        )
        result = items.set_status(
            self.store,
            item_type,
            row,
            Status.APPROVED,
            actor=so.AUTO_ACTOR,
            actor_type=ActorType.SERVICE,
            extra={"reviewer": so.AUTO_REVIEWER, "reviewed_at": items.now(), "review_note": note},
            approval=Approval("auto"),
            action=so.AUTO_APPROVE,
        )
        if self.on_approved:
            self.on_approved(item_type, result)
        return result

    def _check_control(
        self,
        row: Row,
        actor: Actor,
        item_type: str,
        edits: Row | None,
        on_behalf: OnBehalf | None,
        alone: bool,
    ) -> tuple[str, ...]:
        from gaia.services import governance

        self._require(actor, row, item_type, action="approve")
        flags = separation.second_person(
            self.store,
            actor,
            {governance.proposer(row)},
            action="approve_control_same_person",
            entity_type=item_type,
            entity_id=str(row["control_id"]),
            what="this access change (you proposed it)",
            alone=alone,
        )
        if edits:
            raise ValueError("Access changes are approved exactly as shown. Reject it and propose another.")
        if on_behalf is not None:
            raise ValueError("Someone with the security role has to approve access changes themselves.")
        if problem := governance.approval_problem(row):
            raise ValueError(problem)
        return flags

    def _approve_rule(
        self, row: Row, actor: Actor, note: str | None, edits: Row | None, on_behalf: OnBehalf | None = None
    ) -> Row:
        """Business rules need two approvals by two people: the owner's statement, then an engineer's SQL
        (spec 10.9; D-134 amends D-078)."""
        roles = self.roles_for(actor, row.get("asset_id"))
        self._formula_runs(row, edits, roles)
        if edits:
            # its inputs change only with SQL that Gaia wrote again for new words
            bad = set(edits) - set(ITEM_TYPES["business_rule"].editable) - {"inputs_json"}
            if bad:
                raise ValueError(f"These fields can't be changed: {', '.join(sorted(bad))}.")
            result = business_rules.edit_waiting(
                self.store,
                row,
                checked_edits("business_rule", edits),
                actor,
                roles,
                note,
                on_behalf=on_behalf,
                alone=self.alone(roles),
            )
        else:
            result = business_rules.approve_half(
                self.store, row, actor, roles, note, on_behalf=on_behalf, alone=self.alone(roles)
            )
        if result["status"] == Status.APPROVED.value:
            if int(result["version"]) > 1:
                business_rules.apply_rule_change(self.store, result, actor.name)
            business_rules.compile_validation(self.store, result, actor.name)
            if self.on_approved:
                self.on_approved("business_rule", result)
        return result

    def _formula_runs(self, row: Row, edits: Row | None, roles: set[Role]) -> None:
        """The words can be approved while the formula still has to be put right; the formula itself can't."""
        changed = any(
            k in ("expression_sql", "inputs_json") and v != row.get(k) for k, v in (edits or {}).items()
        )
        half = business_rules.pending_half(row)
        if self.formula_runs is None or not (half == "sql" or changed):
            return
        if roles & {
            Role.ADMIN,
            Role.OWNER if half == "statement" else Role.ENGINEER,
        }:  # others are told so instead
            self.formula_runs({**row, **(edits or {})})

    def _impact_approver(self, row: Row) -> set[str | None]:
        """Who accepted this breaking change's impact (the latest ``pipeline_impact`` approval of this version),
        and whoever they acted for."""
        best: Row | None = None
        for r in self.store.select(
            "gaia_audit_log", {"entity_type": "pipeline_artifact", "entity_id": row["artifact_id"]}
        ):
            if r.get("approval_kind") != "pipeline_impact":
                continue
            if str((items.loads(r.get("after_json"), {}) or {}).get("version")) != str(row["version"]):
                continue
            if best is None or str(r.get("event_at")) > str(best.get("event_at")):
                best = r
        if best is None:
            return set()
        return {str(best["actor"]), str(best["acting_for"]) if best.get("acting_for") else None}

    def _approve_impact(
        self, row: Row, actor: Actor, note: str | None, on_behalf: OnBehalf | None = None
    ) -> Row:
        """A breaking pipeline change: the business owner (or a steward, or an admin) accepts the impact first;
        an engineer then approves the code and migration plan (spec 12.9)."""
        roles = self.roles_for(actor, None)
        if not roles & {Role.OWNER, Role.ADMIN}:
            raise self._deny(
                actor,
                "approve_impact",
                "owner or admin",
                "A breaking change needs the business owner's approval first.",
                "pipeline_artifact",
                str(row["artifact_id"]),
            )
        need = [n for n in items.loads(row.get("approvals_needed_json"), []) if n != "owner"]
        ev = [*items.loads(row.get("evidence_json"), []), f"impact approved by {actor.name}"]
        approval = separation.override_for("pipeline_impact", roles, Role.OWNER, row, on_behalf)
        return items.set_status(
            self.store,
            "pipeline_artifact",
            row,
            Status.PROPOSED,
            actor=actor.name,
            extra={
                "approvals_needed_json": items.dumps(need),
                "assigned_role": Role.ENGINEER.value,
                "assigned_to": None,
                "review_note": note,
                "evidence_json": items.dumps(ev),
            },
            check=False,
            approval=approval,
        )

    @staticmethod
    def _not_a_control(item_type: str, what: str) -> None:
        """Undoing or changing who sees data is itself such a change: a new proposal, approved again."""
        if item_type in SECURITY_ITEMS:
            raise ValueError(
                f"Access controls aren't {what} here. Propose the change on the Governance page."
            )

    # -- after a decision (D-075): change, retire or reopen ---------------------------------------
    def _next_version(
        self,
        row: Row,
        item_type: str,
        actor: Actor,
        values: Row,
        action: str,
        approval: Approval | None = None,
    ) -> Row:
        new = {**row, **values, "reviewer": actor.name, "reviewed_at": items.now()}
        return items.add_version(
            self.store,
            item_type,
            row,
            new,
            actor=actor.name,
            actor_type=ActorType.USER,
            action=action,
            approval=approval,
        )

    def change(
        self,
        item_type: str,
        item_id: str,
        actor: Actor,
        *,
        edits: Row,
        note: str | None = None,
        on_behalf: OnBehalf | None = None,
    ) -> Row:
        """A new approved version of something already approved or published; it publishes again."""
        self._not_a_control(item_type, "changed")
        row = self.get(item_type, item_id)
        if row["status"] not in (Status.APPROVED.value, Status.PUBLISHED.value):
            raise ValueError("Only approved or published items can be changed. Review this one instead.")
        self._require(actor, row, item_type, action="approve")
        if item_type == "business_rule":  # a changed rule needs both approvals again
            if self.formula_runs is not None and edits.get(
                "expression_sql", row.get("expression_sql")
            ) != row.get("expression_sql"):
                self.formula_runs({**row, **edits})
            return business_rules.change_rule(self.store, item_id, edits, actor.name, note)
        t = ITEM_TYPES[item_type]
        bad = set(edits) - set(t.editable)
        if bad:
            raise ValueError(f"These fields can't be changed: {', '.join(sorted(bad))}.")
        kept = "description" in edits
        edits = {k: v for k, v in edits.items() if v != row.get(k)}
        if not edits:
            raise ValueError("Nothing changed.")
        edits = self._rewritten(item_type, row, checked_edits(item_type, edits))
        if item_type == "table_key" and (problem := keys.approval_problem({**row, **edits})):
            raise ValueError(problem)
        if item_type == "dq_rule":
            self._can_run(row, {**row, **edits})
            new = self.labelled({**row, **edits})
            edits = {**edits, "description": rule_words.after_edit(self.labelled(row), new, kept=kept)}
        if item_type == "map_join":
            from gaia.services.mapping.joins import approval_problem as join_problem
            from gaia.services.mapping.joins import typed_edits

            edits = typed_edits(row, edits)
            if problem := join_problem({**row, **edits}):
                raise ValueError(problem)
        if item_type == "kpi" and not same_formula(
            edits.get("expression_sql", row.get("expression_sql")), row.get("expression_sql")
        ):
            edits = self._formula_works(row, edits)
            return self.propose_formula(row, actor, edits, note=note)  # someone else approves it (D-198)
        result = self._next_version(
            row,
            item_type,
            actor,
            {
                **edits,
                **_own_words(item_type, row, edits, actor),
                "status": Status.APPROVED.value,
                "proposed_by": f"user:{actor.name}",
                "proposed_at": items.now(),
                "review_note": note,
                "published_at": None,
                "published_hash": None,
                "publish_error": None,
            },
            "change",
            self._approval(actor, row, item_type, "change", on_behalf),
        )
        business_rules.after_item_approved(self.store, item_type, result)
        if item_type == "ref_table" and result["status"] == Status.APPROVED.value:
            from gaia.services.mapping.refdata import after_approved

            after_approved(self.store, result)
        if self.on_approved:
            self.on_approved(item_type, result)
        return result

    def retire(
        self, item_type: str, item_id: str, actor: Actor, *, reason: str, on_behalf: OnBehalf | None = None
    ) -> Row:
        """Stop using an approved item: rules stop running, KPIs leave their metric view."""
        self._not_a_control(item_type, "retired")
        if not reason or not reason.strip():
            raise ValueError("Say why it's being retired.")
        row = self.get(item_type, item_id)
        if row["status"] not in (Status.APPROVED.value, Status.PUBLISHED.value, Status.DRIFTED.value):
            raise ValueError("Only approved or published items can be retired.")
        self._require(actor, row, item_type, action="approve")
        with audit_context.bind(reason=reason.strip()):
            return self._next_version(
                row,
                item_type,
                actor,
                {"status": Status.RETIRED.value, "review_note": reason.strip()},
                "retire",
                self._approval(actor, row, item_type, "retire", on_behalf),
            )

    def reopen(self, item_type: str, item_id: str, actor: Actor, *, note: str | None = None) -> Row:
        """Put a rejected or retired item back in the queue for a fresh decision."""
        self._not_a_control(item_type, "reopened")
        row = self.get(item_type, item_id)
        if row["status"] not in (Status.REJECTED.value, Status.RETIRED.value):
            raise ValueError("Only rejected or retired items can be reopened.")
        roles = self._roles_ok(actor, row, item_type, "reopen")[2]
        if not roles & {Role.ADMIN, Role.ENGINEER, Role.OWNER}:
            raise self._deny(
                actor,
                "reopen",
                "admin, engineer or owner",
                f"{actor.name} can't reopen items on this table",
                item_type,
                item_id,
            )
        status = Status.NEEDS_OWNER if row.get("assigned_role") == Role.OWNER.value else Status.PROPOSED
        fresh: Row = {"status": status.value}
        if item_type == "business_rule":
            # A fresh decision means both approvals again. The copied ones would leave nothing to approve,
            # so the rule could never come back.
            fresh = business_rules.fresh_review(self.store, row.get("owner"), row.get("asset_id"))
        return self._next_version(
            row,
            item_type,
            actor,
            {
                **fresh,
                "review_note": note,
                "proposed_by": f"user:{actor.name}",
                "proposed_at": items.now(),
            },
            "reopen",
        )

    def undo(self, item_type: str, item_id: str, actor: Actor, *, version: int) -> Row:
        """Take back your own decision of the last hour: the draft you decided on (``version``) waits again, as
        Gaia wrote it. What the approval had published is withdrawn by the publisher (D-177)."""
        self._not_a_control(item_type, "undone")
        row = self.get(item_type, item_id)
        status = Status(row["status"])
        gone = ValueError("This has changed since, so it can't be undone here. Open it to change it.")
        if status not in (Status.APPROVED, Status.PUBLISHED, Status.REJECTED):
            raise gone
        if status != Status.REJECTED and item_type not in UNDOABLE:
            if int(row["version"]) != version:  # a rejection that put the approved version back
                raise gone
            raise ValueError("This approval can't be undone. Retire the item instead.")
        self._require(actor, row, item_type, action="approve")
        from gaia.services.second_opinion import approved_by_gaia

        # What Gaia approved without a person, anyone who may approve it can take back, at any time (D-187).
        if not (approved_by_gaia(row) and status != Status.REJECTED):
            if str(row.get("reviewer") or "") != actor.name:
                raise ValueError("Only the person who decided can undo it.")
            since = canonical_time(items.now() - timedelta(minutes=UNDO_MINUTES)) or ""
            if (canonical_time(row.get("reviewed_at")) or "") < since:
                raise ValueError("This was decided a while ago. Open it to change it.")
        now = int(row["version"])
        draft = row
        if now != version:  # approved with edits: the draft is the version before
            hist = {int(h["version"]): h for h in items.history(self.store, item_type, item_id)}
            before = hist.get(version)
            waiting = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
            if now != version + 1 or before is None or before["status"] not in waiting:
                raise gone
            draft = before
        if item_type == "table_key":  # what the publisher needs to take off again what it put there
            draft = {**draft, **{k: row.get(k) for k in ("constraint_name", "not_null_set_json")}}
        back = self._waited_as(item_type, item_id, row, draft)
        return items.add_version(
            self.store,
            item_type,
            row,
            {
                **draft,
                "status": back.value,
                "reviewer": None,
                "reviewed_at": None,
                "review_note": None if status == Status.REJECTED else items.UNDONE,
                "published_at": None,
                "published_hash": None,
                "publish_error": None,
            },
            actor=actor.name,
            actor_type=ActorType.USER,
            action="undo",
        )

    def _waited_as(self, item_type: str, item_id: str, row: Row, draft: Row) -> Status:
        """How a decided draft waited: a question that Gaia couldn't settle comes back as that question."""
        waiting = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
        if draft["status"] in waiting:  # approved with edits, so the draft is a version of its own
            return Status(draft["status"])
        log = self.store.select("gaia_audit_log", {"entity_type": item_type, "entity_id": item_id})
        for r in sorted(log, key=lambda r: str(r.get("event_at")), reverse=True):
            before = items.loads(r.get("before_json"), {}) or {}
            if str(before.get("version")) == str(draft["version"]) and before.get("status") in waiting:
                return Status(before["status"])
        return Status.NEEDS_OWNER if row.get("assigned_role") == Role.OWNER.value else Status.PROPOSED

    def reject(
        self, item_type: str, item_id: str, actor: Actor, *, reason: str, on_behalf: OnBehalf | None = None
    ) -> Row:
        if not reason or not reason.strip():
            raise ValueError("Say why it is wrong before you reject it.")

        def said(r: Row | None) -> list[Any]:
            return [(r or {}).get(k) for k in ("title", "summary", *ITEM_TYPES[item_type].editable)]

        hist = items.history(self.store, item_type, item_id)
        seen = next((r for r in hist if r.get("is_current")), hist[-1] if hist else None)
        for left in (4, 3, 2, 1, 0):
            try:
                return self._reject(item_type, item_id, actor, reason=reason, on_behalf=on_behalf)
            except (items.ChangedMeanwhile, ReplacedNow):
                if not left:
                    raise
            # A job wrote the same thing again as a new version. The person's no is about the thing itself, so it goes
            # on the newest version. When it says something else now, or a person has decided it, they are told.
            time.sleep(REPLACED_WAIT)
            now = items.get_current(self.store, item_type, item_id)
            if now is not None and (now["status"] not in items.WAITING or said(now) != said(seen)):
                raise items.ChangedMeanwhile
        raise AssertionError("unreachable")

    def _reject(
        self, item_type: str, item_id: str, actor: Actor, *, reason: str, on_behalf: OnBehalf | None = None
    ) -> Row:
        row = self.get(item_type, item_id)
        self._require(actor, row, item_type, action="reject")
        if Status(row["status"]) in DECIDED:
            raise AlreadyDecided(row)
        with audit_context.bind(reason=reason.strip()):
            result = items.set_status(
                self.store,
                item_type,
                row,
                Status.REJECTED,
                actor=actor.name,
                extra={"reviewer": actor.name, "reviewed_at": items.now(), "review_note": reason},
                approval=self._approval(actor, row, item_type, "reject", on_behalf),
                action="withdraw" if wrote_it(row, actor) else None,
            )
            if item_type in SECURITY_ITEMS:
                from gaia.services import governance

                return governance.after_reject(self.store, result, actor.name) or result
            restored = self._restore_after_reject(item_type, row, actor)
        return restored or result

    def _restore_after_reject(self, item_type: str, row: Row, actor: Actor) -> Row | None:
        """Rejecting a drift proposal, or a mapping Gaia changed to fix a failed check (D-165), means "keep the
        approved value": re-approve the version before it. Rejecting a KPI formula a person changed means the
        same (D-198): the certified formula is approved again, or the proposal it was written over waits
        again."""
        if int(row["version"]) < 2:
            return None
        id_col = ITEM_TYPES[item_type].id_col
        hist = {int(h["version"]): h for h in items.history(self.store, item_type, row[id_col])}
        by = str(row.get("proposed_by") or "")
        outside = by.startswith("drift:")
        own_formula = item_type == "kpi" and by.startswith("user:") and not row.get("certified_at")
        v = int(row["version"]) - 1
        if item_type == "kpi" and (outside or own_formula):
            # Waiting versions can stand between this one and the one it changes: the same person's earlier
            # tries, and under an outside edit any change that was waiting when it was found.
            while (
                v in hist
                and hist[v]["status"] in items.WAITING
                and (outside or hist[v].get("proposed_by") == by)
            ):
                v -= 1
        if item_type in ("match_set", "business_rule"):  # what uses it goes on with the rules it had
            while v in hist and hist[v]["status"] in (*items.WAITING, Status.REJECTED.value):
                v -= 1
        base = hist.get(v)
        if base is None:
            return None
        drift = base["status"] == Status.DRIFTED.value
        code_fix = item_type == "mapping" and ":code_fix." in by
        certified = item_type == "kpi" and base["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)
        waits_again = own_formula and base["status"] in items.WAITING
        if drift and not (own_formula and not outside):
            note = "restored the approved value after drift"
        elif code_fix and base["status"] == Status.APPROVED.value:
            note = "kept the approved mapping: Gaia's change was rejected"
        elif certified and (outside or own_formula):
            note = (
                "restored the approved value after drift"
                if outside
                else "kept the official formula: the change was rejected"
            )
        elif waits_again:
            note = f"back for review: {actor.name} rejected the change made on top of it"
        elif item_type == "match_set" and base["status"] in (Status.APPROVED.value, Status.PUBLISHED.value):
            note = "kept the approved rules: the change was rejected"
        elif item_type == "business_rule" and base["status"] in (
            Status.APPROVED.value,
            Status.PUBLISHED.value,
        ):
            note = "kept the approved rule: the change was rejected"
        else:
            return None
        restore = dict(base)
        if waits_again:
            restore.update(reviewer=None, reviewed_at=None, review_note=note, publish_error=None)
        else:
            restore.update(
                status=Status.APPROVED.value,
                reviewer=actor.name,
                reviewed_at=items.now(),
                review_note=note,
                published_at=None,
                published_hash=None,
                publish_error=None,
            )
            if item_type == "business_rule":  # it was in force all along, so who approved it and when stands
                restore.update(reviewer=base["reviewer"], reviewed_at=base["reviewed_at"])
            elif not (own_formula and certified):  # a certified formula keeps who proposed it
                restore.update(proposed_by=f"user:{actor.name}", proposed_at=items.now())
        current = items.get_current(self.store, item_type, row[id_col])
        new = items.add_version(
            self.store,
            item_type,
            current,
            restore,
            actor=actor.name,
            actor_type=ActorType.USER,
            action="restore_after_drift" if drift or outside else "restore_after_reject",
        )
        if self.on_approved and not waits_again:
            self.on_approved(item_type, new)
        return new

    def send_to_owner(
        self, item_type: str, item_id: str, actor: Actor, *, owner: str, note: str | None = None
    ) -> Row:
        row = self.get(item_type, item_id)
        self._require(actor, row, item_type, action="send_to_owner")
        return items.set_status(
            self.store,
            item_type,
            row,
            Status.NEEDS_OWNER,
            actor=actor.name,
            extra={
                "assigned_role": Role.OWNER.value,
                "assigned_to": owner,
                "review_note": items.asked_note(None, actor.name, owner, note),
            },
        )

    def reassign(
        self,
        item_type: str,
        item_id: str,
        actor: Actor,
        *,
        assigned_to: str,
        role: Role,
        question: str | None = None,
    ) -> Row:
        row = self.get(item_type, item_id)
        if item_type in SECURITY_ITEMS and role != Role.SECURITY:
            raise ValueError("Access changes stay with the security role.")
        t = ITEM_TYPES[item_type]
        roles = self.roles_for(actor, row.get(t.asset_sql) if t.asset_sql in row else None)
        # an owner who may decide it can pass it to another owner (D-227): being asked gives nobody a role
        passes = role == Role.OWNER and self._roles_ok(actor, row, item_type, "approve")[0]
        if not roles & {Role.ADMIN, Role.ENGINEER} and not passes:
            raise self._deny(
                actor,
                "reassign",
                "engineer or admin",
                f"{actor.name} can't reassign items",
                item_type,
                item_id,
            )
        items.logged_change(
            self.store,
            lambda: self.store.update(
                t.table,
                {
                    "assigned_to": assigned_to,
                    "assigned_role": role.value,
                    "review_note": items.asked_note(
                        row.get("review_note"), actor.name, assigned_to, question
                    ),
                },
                {t.id_col: item_id, "version": row["version"]},
            ),
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type=item_type,
            entity_id=item_id,
            action="reassign",
            before={"assigned_to": row["assigned_to"], "assigned_role": row["assigned_role"]},
            after={"assigned_to": assigned_to, "assigned_role": role.value},
        )
        return self.get(item_type, item_id)

    def reassign_many(self, wanted: Sequence[tuple[str, str, str]], actor: Actor) -> int:
        """``reassign`` to other owners for many items (type, id, to whom): what each one needs is read, logged and
        changed together, because on a SQL warehouse four statements an item take seconds each. Returns how many."""
        if any(kind in SECURITY_ITEMS for kind, _, _ in wanted):
            raise ValueError("Access changes stay with the security role.")
        if items.transactional(self.store):
            for item_type, iid, to in wanted:
                self.reassign(item_type, iid, actor, assigned_to=to, role=Role.OWNER)
            return len(wanted)
        moved, given = 0, self.store.select("gaia_roles")
        for item_type in dict.fromkeys(x[0] for x in wanted):
            t = ITEM_TYPES[item_type]
            to_whom = {iid: to for kind, iid, to in wanted if kind == item_type}
            rows = items.get_current_many(self.store, item_type, list(to_whom))
            for iid, row in rows.items():
                if not self.roles_for(actor, row.get(t.asset_sql), given=given) & {Role.ADMIN, Role.ENGINEER}:
                    said = f"{actor.name} can't reassign items"
                    raise self._deny(actor, "reassign", "engineer or admin", said, item_type, iid)
            moved += items.reassign_many(
                self.store,
                item_type,
                [(row, to_whom[iid]) for iid, row in rows.items()],
                role=Role.OWNER.value,
                actor=actor.name,
            )
        return moved

    def asker(self, actor: Actor, row: Row, item_type: str) -> str | None:
        """Who asked this person about a waiting item, when they may answer in words: the item was sent to them, or
        to their group. None for an access change, for an auditor and when nobody asked."""
        to = str(row.get("assigned_to") or "").lower()
        if item_type in SECURITY_ITEMS or not to or to not in {p.lower() for p in actor.principals}:
            return None
        if row["status"] not in items.WAITING or Role.AUDITOR in self.roles_for(actor, None):
            return None
        asked = self._askings(row, item_type)
        return str(asked[0]["actor"]) if asked else None

    def reply(self, item_type: str, item_id: str, actor: Actor, *, answer: str) -> Row:
        """Answer a colleague's question in words. The item goes back to whoever asked, who still decides it, so
        this takes no role and gives none (D-261)."""
        row = self.get(item_type, item_id)
        back_to = self.asker(actor, row, item_type)
        if back_to is None:
            raise self._deny(
                actor,
                "reply",
                "the person who was asked",
                "Only the person this was sent to can answer it.",
                item_type,
                item_id,
            )
        if not answer.strip():
            raise ValueError("Write your answer first.")
        t = ITEM_TYPES[item_type]
        line = items.answered_note(row.get("review_note"), actor.name, back_to, answer)
        items.logged_change(
            self.store,
            lambda: self.store.update(
                t.table,
                {"assigned_to": back_to, "review_note": line},
                {t.id_col: item_id, "version": row["version"]},
            ),
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type=item_type,
            entity_id=item_id,
            action="reply",
            before={"assigned_to": row["assigned_to"]},
            after={"version": row["version"], "assigned_to": back_to},  # as the audit check reads it
        )
        return self.get(item_type, item_id)

    def add_note(self, item_type: str, item_id: str, actor: Actor, *, note: str) -> Row:
        row = self.get(item_type, item_id)
        t = ITEM_TYPES[item_type]
        stamp = f"[{items.now():%Y-%m-%d %H:%M} {actor.name}] {note}"
        merged = f"{row['review_note']}\n{stamp}" if row.get("review_note") else stamp
        items.logged_change(
            self.store,
            lambda: self.store.update(
                t.table, {"review_note": merged}, {t.id_col: item_id, "version": row["version"]}
            ),
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type=item_type,
            entity_id=item_id,
            action="note",
            after={"note": note},
        )
        return self.get(item_type, item_id)

    def answer(
        self,
        item_id: str,
        actor: Actor,
        *,
        cause: str,
        choice: str,
        thresholds: dict[str, float] | None = None,
    ) -> Row:
        """A person answers one of the questions a column meaning asks (D-217): whether a text such as NA
        stands for no value, or whether hidden values are personal. The answer is a new version of the draft
        with that question gone and what was said in its evidence. It isn't an approval: the draft goes on as
        it would have without the question, and stays with its owner while another question is open."""
        item_type = "column_meaning"
        row = self.get(item_type, item_id)
        if Status(row["status"]) not in (Status.PROPOSED, Status.NEEDS_OWNER):
            raise AlreadyDecided(row)
        said = questions.ANSWERS.get(cause, {}).get(choice)
        part = next((p for p in questions.parts(row) if p.cause == cause), None)
        if said is None or part is None:
            raise ValueError("This column doesn't ask that question any more.")
        self._require(actor, row, item_type, action="approve")
        left = questions.without(row, cause)
        values: Row = {
            "question_for_owner": left,
            "evidence_json": items.dumps(
                [*items.loads(row.get("evidence_json"), []), said.format(who=actor.name, values=part.detail)]
            ),
            "proposed_at": items.now(),
        }
        if choice == questions.PERSONAL:
            values["pii"] = PII.LIKELY.value
        routing = route_proposal(
            float(row["confidence"] or 0),
            [float(a.get("confidence") or 0) for a in items.loads(row.get("alternatives_json"), [])],
            left,
            **{"bulk_approve_min_confidence": self.bulk_min_confidence, **(thresholds or {})},
        )
        values["status"] = routing.status.value
        if routing.status == Status.PROPOSED:
            values |= {"assigned_role": routing.assigned_role.value, "assigned_to": None}
        return items.add_version(
            self.store,
            item_type,
            row,
            {**row, **values},
            actor=actor.name,
            actor_type=ActorType.USER,
            action=f"answer:{cause}:{choice}",
            approval=self._approval(actor, row, item_type, "answer", None),
        )

    def ask_again(self, item_id: str, actor: Actor, *, cause: str) -> Row:
        """Take back an answer given with ``answer``: the question is open again as it was asked, and what the
        answer changed is put back. For anyone who may decide on the draft as it is now, or could answer the
        question when it was asked: the answer may have moved the draft on to an engineer."""
        item_type = "column_meaning"
        row = self.get(item_type, item_id)
        if Status(row["status"]) not in (Status.PROPOSED, Status.NEEDS_OWNER):
            raise ValueError("This is decided. Open it to change it.")
        given = questions.answered(row).get(cause)
        hist = sorted(items.history(self.store, item_type, item_id), key=lambda h: -int(h["version"]))
        asked = next((h for h in hist if any(p.cause == cause for p in questions.parts(h))), None)
        if not self.may(actor, row, item_type, "approve"):
            self._require(actor, asked or row, item_type, action="approve")
        if given is None or asked is None or any(p.cause == cause for p in questions.parts(row)):
            raise ValueError("There is no answer to take back here.")
        both = [*questions.parts(row), *(p for p in questions.parts(asked) if p.cause == cause)]
        values: Row = {
            "question_for_owner": questions.compose(
                next((p.text for p in both if p.cause == questions.OWN), None),
                unclear=next((p.text for p in both if p.cause == questions.UNCLEAR), None),
                blank=next((p.text for p in both if p.cause == questions.BLANK), None),
                hidden=any(p.cause == questions.HIDDEN for p in both),
            ),
            "evidence_json": items.dumps(
                [x for x in items.loads(row.get("evidence_json"), []) if x != given]
            ),
            # only this question's own answer is taken back: another one may have said it is personal
            "pii": asked.get("pii") if cause == questions.HIDDEN else row.get("pii"),
            "status": Status.NEEDS_OWNER.value,
            "assigned_role": Role.OWNER.value,
            "assigned_to": row.get("assigned_to") or asked.get("assigned_to"),
            "proposed_at": items.now(),
        }
        return items.add_version(
            self.store,
            item_type,
            row,
            {**row, **values},
            actor=actor.name,
            actor_type=ActorType.USER,
            action=f"ask_again:{cause}",
        )

    def bulk_approve(
        self,
        item_type: str,
        item_ids: list[str],
        actor: Actor,
        progress: Callable[[BulkResult, int], None] | None = None,
    ) -> BulkResult:
        """Engineers only, and only items at or above ``bulk_approve_min_confidence`` (spec 8.4).
        ``progress(res, total)`` is called before the first item and after each one, so a screen can show
        how many are approved and how many are still to go."""
        res = BulkResult()
        total = len(item_ids)
        if progress:
            progress(res, total)
        opinions: dict[tuple[str, str], Row] = {}
        if item_type == "column_meaning":  # read once, not once per item
            from gaia.services import second_opinion as so

            opinions = so.latest(self.store)
        if item_type not in TOGETHER or items.transactional(self.store):
            for iid in item_ids:
                self._bulk_one(item_type, iid, actor, res, opinions)
                if progress:
                    progress(res, total)
            return res
        for start in range(0, total, TOGETHER_AT_ONCE):
            self._bulk_together(item_type, item_ids[start : start + TOGETHER_AT_ONCE], actor, res, opinions)
            if progress:
                progress(res, total)
        return res

    def _bulk_together(
        self,
        item_type: str,
        ids: list[str],
        actor: Actor,
        res: BulkResult,
        opinions: dict[tuple[str, str], Row],
    ) -> None:
        """A group of items at once: one read, one update. Anything that needs more than its status set goes
        through ``approve`` on its own."""
        t, ids = ITEM_TYPES[item_type], list(dict.fromkeys(ids))
        rows = {
            str(r[t.id_col]): r
            for r in self.store.select(t.table, {t.id_col: ids, "is_current": True})
            if r.get(t.id_col) is not None
        }
        given = self.store.select("gaia_roles")
        linked = business_rules.items_with_rules(self.store, item_type, ids)
        plain: list[tuple[Row, Approval | None]] = []
        for iid in ids:
            row = rows.get(str(iid))
            if row is None or str(iid) in linked or business_rules.uses_rules(item_type, row):
                self._bulk_one(item_type, iid, actor, res, opinions)
                continue
            roles = self.roles_for(actor, row.get(t.asset_sql), given=given)
            if self._bulk_ok(item_type, iid, row, roles, actor, res, opinions):
                own = (separation.SELF_APPROVAL,) if wrote_it(row, actor) else ()
                plain.append((row, separation.override_for("approve", roles, Role.ENGINEER, row, None, own)))
        if not plain:
            return
        stamp = {
            "reviewer": actor.name,
            "reviewed_at": items.now(),
            "review_note": "approved together with others",
        }
        done = items.set_status_many(
            self.store, item_type, plain, Status.APPROVED, actor=actor.name, extra=stamp
        )
        res.approved += [str(r[t.id_col]) for r in done]
        for r, _ in plain:
            if str(r[t.id_col]) not in res.approved:
                res.skipped[str(r[t.id_col])] = "someone else just decided it"
        many = getattr(self.on_approved, "many", None)
        if callable(many):
            many(item_type, done)
        elif self.on_approved:
            for r in done:
                self.on_approved(item_type, r)

    def _bulk_one(
        self,
        item_type: str,
        iid: str,
        actor: Actor,
        res: BulkResult,
        opinions: dict[tuple[str, str], Row] | None = None,
    ) -> None:
        try:
            row = self.get(item_type, iid)
        except KeyError as e:
            res.skipped[iid] = str(e)
            return
        roles = self.roles_for(actor, row.get(ITEM_TYPES[item_type].asset_sql))
        if self._bulk_ok(item_type, iid, row, roles, actor, res, opinions):
            self.approve(item_type, iid, actor, note="approved together with others")
            res.approved.append(iid)

    def _bulk_ok(
        self,
        item_type: str,
        iid: str,
        row: Row,
        roles: set[Role],
        actor: Actor,
        res: BulkResult,
        opinions: dict[tuple[str, str], Row] | None,
    ) -> bool:
        """Whether this item may be approved with the others; if not, ``res.skipped`` says why."""
        if not roles & {Role.ENGINEER, Role.ADMIN}:
            res.skipped[iid] = "approving many at once is for engineers"
            access.record(
                self.store,
                actor,
                action="bulk_approve",
                required="engineer or admin",
                message=res.skipped[iid],
                entity_type=item_type,
                entity_id=iid,
            )
            return False
        if item_type in NO_BULK:
            res.skipped[iid] = f"{item_type} items are approved one at a time"
            return False
        if row["status"] != Status.PROPOSED.value or row.get("assigned_role") != Role.ENGINEER.value:
            res.skipped[iid] = f"status {row['status']} / assigned to {row.get('assigned_role')}"
            return False
        if float(row["confidence"] or 0) < self.bulk_min_confidence:
            res.skipped[iid] = f"confidence {row['confidence']} below {self.bulk_min_confidence}"
            return False
        if asks_if_personal(item_type, row):
            res.skipped[iid] = "someone has to say whether this column is personal"
            return False
        if item_type != "pipeline_expectation" and leftout.takes_out(item_type, row):
            # the Pipelines page shows the rows of every check it approves together (AppModel.bulk_approve)
            res.skipped[iid] = "it leaves rows out, so someone looks at them first"
            return False
        if item_type == "table_key" and (problem := keys.approval_problem(row)):
            res.skipped[iid] = problem
            return False
        if item_type == "dq_rule" and could_not_run(row):
            res.skipped[iid] = "Gaia couldn't try this rule on the data"
            return False
        if item_type == "dq_rule" and rows_break_it(row):
            res.skipped[iid] = "rows break it today, so someone looks at them first"
            return False
        if item_type == "dq_rule":
            try:
                self._can_run(row, row)
            except ValueError as e:
                res.skipped[iid] = str(e)
                return False
        if item_type == "column_meaning":  # a second model looked and disagreed: a person reads it (D-187)
            from gaia.services import second_opinion as so

            op = (opinions or {}).get((str(iid), so.draft_hash(row)))
            if op and op.get("verdict") in (so.DISAGREE, so.UNSURE):
                said = "disagreed" if op["verdict"] == so.DISAGREE else "couldn't tell"
                res.skipped[iid] = f"a second model {said}: {op.get('reason') or 'no reason given'}"
                return False
        return True
