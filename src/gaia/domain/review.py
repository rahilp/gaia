"""The review contract (spec 8.4): fields every reviewable item carries, and its lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from gaia.domain.enums import Role, Status

REVIEW_COLUMNS: tuple[str, ...] = (
    "status",
    "confidence",
    "evidence_json",
    "rationale",
    "proposed_by",
    "proposed_at",
    "assigned_role",
    "assigned_to",
    "reviewer",
    "reviewed_at",
    "review_note",
    "version",
    "is_current",
    "published_at",
    "published_hash",
    "publish_error",
)

# Allowed transitions. Keys are "from" states.
TRANSITIONS: dict[Status, frozenset[Status]] = {
    Status.PROPOSED: frozenset({Status.NEEDS_OWNER, Status.APPROVED, Status.REJECTED, Status.PAUSED}),
    Status.NEEDS_OWNER: frozenset({Status.APPROVED, Status.REJECTED, Status.PAUSED_OWNER}),
    # On hold while Gaia doesn't read its table (items.follow_scope): it only goes back to where it waited.
    Status.PAUSED: frozenset({Status.PROPOSED}),
    Status.PAUSED_OWNER: frozenset({Status.NEEDS_OWNER}),
    Status.APPROVED: frozenset({Status.PUBLISHED, Status.SUPERSEDED}),
    Status.PUBLISHED: frozenset({Status.DRIFTED, Status.SUPERSEDED}),
    Status.DRIFTED: frozenset(),  # a drift becomes a *new* proposed version; the old row stays drifted
    Status.AI_FAILED: frozenset({Status.PROPOSED, Status.NEEDS_OWNER, Status.REJECTED}),
    Status.PENDING_AI: frozenset({Status.PROPOSED, Status.NEEDS_OWNER, Status.AI_FAILED}),
    Status.REJECTED: frozenset(),
    Status.SUPERSEDED: frozenset(),
    Status.RETIRED: frozenset(),
}


class InvalidTransition(ValueError):
    pass


def check_transition(current: Status | str, target: Status | str) -> None:
    cur, tgt = Status(current), Status(target)
    if tgt not in TRANSITIONS[cur]:
        raise InvalidTransition(f"cannot move an item from {cur.value} to {tgt.value}")


class ReviewFields(BaseModel):
    """Standard review columns. Module item models extend this."""

    status: Status = Status.PROPOSED
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    rationale: str | None = None
    proposed_by: str = ""
    proposed_at: datetime | None = None
    assigned_role: Role = Role.ENGINEER
    assigned_to: str | None = None
    reviewer: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    version: int = 1
    is_current: bool = True
    published_at: datetime | None = None
    published_hash: str | None = None
    publish_error: str | None = None


@dataclass(frozen=True)
class Routing:
    status: Status
    assigned_role: Role
    bulk_approvable: bool


def route_proposal(
    confidence: float,
    alternative_confidences: list[float],
    question_for_owner: str | None,
    *,
    high_confidence: float = 0.85,
    owner_threshold: float = 0.5,
    close_alternative_gap: float = 0.15,
    bulk_approve_min_confidence: float = 0.9,
) -> Routing:
    """Routing rules of spec 8.7. Thresholds come from ``review`` config."""
    top_alt = max(alternative_confidences, default=0.0)
    close_alt = top_alt > 0 and (confidence - top_alt) < close_alternative_gap
    if confidence < owner_threshold or close_alt or (question_for_owner or "").strip():
        return Routing(Status.NEEDS_OWNER, Role.OWNER, False)
    bulk = confidence >= high_confidence and confidence >= bulk_approve_min_confidence
    return Routing(Status.PROPOSED, Role.ENGINEER, bulk)


class Actor(BaseModel):
    """Who is acting. ``groups`` lets role patterns name groups as well as users."""

    name: str
    actor_type: str = "user"
    groups: list[str] = Field(default_factory=list)

    @property
    def principals(self) -> list[str]:
        return [self.name, *self.groups]


OnBehalfMethod = Literal["email", "meeting", "chat", "phone", "document", "other"]
ON_BEHALF_METHODS: tuple[str, ...] = ("email", "meeting", "chat", "phone", "document", "other")

# Separation-of-duties exceptions (D-134): allowed, but flagged on the audit row and listed for review.
ADMIN_OVERRIDE = "admin_override"
ON_BEHALF = "on_behalf"
SELF_CERTIFIED = "self_certified"
SELF_PROMOTION = "self_promotion"
SELF_GRANT = "self_grant"
SELF_APPROVAL = (
    "self_approval"  # approved their own work, or gave both halves of a two-person approval (D-255)
)
MASKING_OFF = "masking_off"  # personal data shown unmasked on one admin's word (D-227)
DEMO_PREP_STAND_IN = "demo_prep_stand_in"  # dev-only demo prep approved as a stand-in (D-153)


@dataclass(frozen=True)
class OnBehalf:
    """An approval agreed outside GAIA (D-134): who agreed, how, and where the evidence is."""

    acting_for: str
    method: OnBehalfMethod
    evidence_ref: str
    reason: str = ""

    def __post_init__(self) -> None:
        if not str(self.acting_for or "").strip():
            raise ValueError("Say who agreed (the person you're acting for).")
        if self.method not in ON_BEHALF_METHODS:
            raise ValueError(f"How they agreed must be one of: {', '.join(ON_BEHALF_METHODS)}.")
        if not str(self.evidence_ref or "").strip():
            raise ValueError(
                "Give a reference to the evidence (an email subject, meeting date, document link)."
            )

    def note(self) -> str:
        r = f" ({self.reason.strip()})" if self.reason.strip() else ""
        return f"agreed by {self.acting_for} by {self.method}, evidence: {self.evidence_ref}{r}"


@dataclass(frozen=True)
class Approval:
    """How a decision was given, written to its audit row (D-134)."""

    kind: str
    on_behalf: OnBehalf | None = None
    override: bool = False
    override_of: str | None = None
    exceptions: tuple[str, ...] = ()

    def all_exceptions(self) -> tuple[str, ...]:
        out = list(self.exceptions)
        if self.override and ADMIN_OVERRIDE not in out:
            out.append(ADMIN_OVERRIDE)
        if self.on_behalf is not None and ON_BEHALF not in out:
            out.append(ON_BEHALF)
        return tuple(out)

    def audit_fields(self) -> dict[str, str | None]:
        ob = self.on_behalf
        exc = self.all_exceptions()
        return {
            "approval_kind": self.kind,
            "acting_for": ob.acting_for if ob else None,
            "on_behalf_method": ob.method if ob else None,
            "on_behalf_reason": (ob.reason or None) if ob else None,
            "evidence_ref": ob.evidence_ref if ob else None,
            "is_override": "true" if self.override else None,
            "override_of": self.override_of if self.override else None,
            "sod_exception": ",".join(exc) if exc else None,
        }


def as_json_ready(value: Any) -> Any:
    """Turn enums and datetimes into plain values for JSON / storage."""
    if isinstance(value, Status | Role):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return value
