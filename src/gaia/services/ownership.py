"""Business ownership (D-074): which domain a table belongs to, who is accountable, and who reviews."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import TYPE_CHECKING

from gaia.domain.config import Domain

if TYPE_CHECKING:
    from gaia.services.container import Gaia


@dataclass(frozen=True)
class Ownership:
    reviewer: str
    domain: str | None = None
    owner: str | None = None
    owner_email: str | None = None


def domain_for(g: Gaia, asset: str) -> Domain | None:
    """The first domain whose table patterns match ``asset``; most specific patterns should come first."""
    a = asset.lower()
    for d in g.cfg.ownership.domains:
        if any(fnmatch.fnmatch(a, p.strip().lower()) for p in d.tables):
            return d
    return None


def owner_for(g: Gaia, asset: str) -> Ownership:
    """Domain stewards first; then the table's catalog owner; then the Gaia admin."""
    d = domain_for(g, asset)
    if d:
        return Ownership(d.stewards[0], d.name, d.owner, d.owner_email)
    rows = g.store.select("gaia_assets", {"asset_id": asset}) if g.store.table_exists("gaia_assets") else []
    return Ownership(str((rows[0].get("owner") if rows else None) or g.admin_principal()))


def reviewer_for(g: Gaia, asset: str) -> str:
    return owner_for(g, asset).reviewer
