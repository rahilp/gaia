"""Shared data models. No platform imports allowed in this package."""

from gaia.domain.assets import (
    AssetRef,
    ColumnProfile,
    ColumnSchema,
    ContextPacket,
    KnownMeaning,
    Lineage,
    QueryUsage,
    Scope,
    TableProfile,
    TableSchema,
)
from gaia.domain.config import GaiaConfig, load_config
from gaia.domain.enums import PII, ActorType, Module, Role, SemanticType, Status
from gaia.domain.meanings import ColumnMeaning, ColumnMeaningProposal, ColumnMeaningsResponse
from gaia.domain.review import Actor, ReviewFields, route_proposal

__all__ = [
    "PII",
    "Actor",
    "ActorType",
    "AssetRef",
    "ColumnMeaning",
    "ColumnMeaningProposal",
    "ColumnMeaningsResponse",
    "ColumnProfile",
    "ColumnSchema",
    "ContextPacket",
    "GaiaConfig",
    "KnownMeaning",
    "Lineage",
    "Module",
    "QueryUsage",
    "ReviewFields",
    "Role",
    "Scope",
    "SemanticType",
    "Status",
    "TableProfile",
    "TableSchema",
    "load_config",
    "route_proposal",
]
