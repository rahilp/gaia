"""/build: the AI drafts the target table from approved meanings; every column traces to a source (D-098)."""

from __future__ import annotations

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.mapping.target_draft import context, draft_target
from gaia.ui.model import AppModel

SOURCES = ["gaia_demo.crm.mbr_mstr", "gaia_demo.erp.cust"]


@pytest.fixture()
def described(gaia_local):
    g = gaia_local
    job_setup(g, "core")
    job_setup(g, "mapping")
    job_discover(g)
    job_profile(g, assets=SOURCES)
    job_infer(g, assets=SOURCES)
    return g


def test_draft_has_a_business_key_and_traceable_columns(described) -> None:
    model = draft_target(described, SOURCES, "Build a clean customer table")
    assert model.columns and any(c.business_key for c in model.columns)
    assert described.store.select("gaia_map_projects") == []


def test_columns_the_model_cannot_trace_are_dropped(described, monkeypatch) -> None:
    from gaia.domain.mapping import TargetDraftResponse

    class Gw:
        def complete_json(self, *a, **k):
            return TargetDraftResponse.model_validate(
                {
                    "target": "Customer",
                    "description": "One row per customer.",
                    "grain": "one row per customer",
                    "columns": [
                        {
                            "name": "Customer ID",
                            "type": "string",
                            "business_key": True,
                            "description": "Id",
                            "from_columns": ["crm.mbr_mstr.MBR_ID"],
                        },
                        {
                            "name": "loyalty_tier",
                            "type": "string",
                            "description": "Made up",
                            "from_columns": ["crm.mbr_mstr.TIER_NOPE"],
                        },
                    ],
                }
            )

    monkeypatch.setattr(described, "gateway", lambda **_: Gw())
    model = draft_target(described, SOURCES, "customers")
    assert [c.name for c in model.columns] == ["customer_id"] and model.target == "customer"


def test_model_sees_meanings_only_once_approved(described) -> None:
    ctx = context(described, SOURCES, "customers")
    for s in ctx["sources"]:
        for c in s["columns"]:
            assert set(c) <= {"column", "type", "business_name", "meaning"}
    proposed = {
        (r["asset_id"], r["column_name"])
        for r in described.store.select("gaia_column_meanings", {"is_current": True})
        if r["status"] not in ("approved", "published")
    }
    assert all(
        "business_name" not in c
        for s in ctx["sources"]
        for c in s["columns"]
        if (s["table"], c["column"]) in proposed
    )


def test_only_engineers_draft(described) -> None:
    with pytest.raises(PermissionError):
        AppModel(described, Actor(name="ops-stewards@crunchyfit.example")).draft_target(SOURCES, "x")
