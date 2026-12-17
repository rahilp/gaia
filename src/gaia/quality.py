"""Pipeline hook (spec 9.5): ``gaia.quality.check(table_or_df, gaia=g, fail_on="error")``.

    from gaia.quality import check, DQCheckFailed
    check(df, gaia=g, asset_id="sales_prod.pos.txn_hdr")   # raises DQCheckFailed on an error rule

Approved rules run deterministically; no model is called.
"""

from __future__ import annotations

from typing import Any

from gaia.services.container import Gaia
from gaia.services.quality.run import DQCheckFailed, DQReport
from gaia.services.quality.run import check as _check

__all__ = ["DQCheckFailed", "DQReport", "check"]


def check(
    target: Any,
    *,
    gaia: Gaia,
    asset_id: str | None = None,
    fail_on: str | None = "error",
    record: bool = True,
) -> DQReport:
    return _check(gaia, target, asset_id=asset_id, fail_on=fail_on, record=record)
