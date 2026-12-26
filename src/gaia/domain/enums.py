"""Enums shared by every module."""

from __future__ import annotations

from enum import StrEnum


class Status(StrEnum):
    """Review contract lifecycle (spec 8.4) plus the two AI outcome states (spec 8.6)."""

    PROPOSED = "proposed"
    NEEDS_OWNER = "needs_owner"
    APPROVED = "approved"
    REJECTED = "rejected"
    PUBLISHED = "published"
    DRIFTED = "drifted"
    SUPERSEDED = "superseded"
    RETIRED = "retired"
    AI_FAILED = "ai_failed"
    PENDING_AI = "pending_ai"
    # A draft on a table Gaia no longer reads: nobody is asked about it, and it waits again when the table is back
    PAUSED = "paused"
    PAUSED_OWNER = "paused_owner"


PENDING_STATUSES: frozenset[Status] = frozenset({Status.PROPOSED, Status.NEEDS_OWNER})


class Role(StrEnum):
    ADMIN = "admin"
    ENGINEER = "engineer"
    OWNER = "owner"
    VIEWER = "viewer"
    DATA_VIEWER = "data_viewer"  # may see sample values without engineer or owner rights (D-125)
    SECURITY = "security"  # approves who may see data: masks, row filters, grants, owners (D-170)
    AUDITOR = "auditor"  # read-only, never values, overrides other roles (D-144)


class ActorType(StrEnum):
    USER = "user"
    SERVICE = "service"
    AI = "ai"


class SemanticType(StrEnum):
    IDENTIFIER = "identifier"
    FOREIGN_KEY = "foreign_key"
    DATE = "date"
    TIMESTAMP = "timestamp"
    AMOUNT = "amount"
    QUANTITY = "quantity"
    PERCENTAGE = "percentage"
    CODE = "code"
    CATEGORY = "category"
    FLAG = "flag"
    NAME = "name"
    ADDRESS = "address"
    EMAIL = "email"
    PHONE = "phone"
    FREE_TEXT = "free_text"
    OTHER = "other"


class PII(StrEnum):
    NONE = "none"
    POSSIBLE = "possible"
    LIKELY = "likely"


class Module(StrEnum):
    CORE = "core"
    QUALITY = "quality"
    MAPPING = "mapping"
    SEMANTICS = "semantics"
    PIPELINES = "pipelines"
    GOVERNANCE = "governance"
