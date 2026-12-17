from __future__ import annotations

import pytest
import yaml

from conftest import ROOT
from gaia.domain import AssetRef, GaiaConfig, Role, Scope, Status, route_proposal
from gaia.domain.review import InvalidTransition, check_transition


def test_asset_ref_roundtrip() -> None:
    a = AssetRef.parse("main.crm.mbr_mstr")
    assert a.asset_id == "main.crm.mbr_mstr" and a.schema_ == "crm"
    with pytest.raises(ValueError):
        AssetRef.parse("crm.mbr_mstr")


def test_scope_include_exclude() -> None:
    s = Scope(include=["sales_prod.crm.*"], exclude=["*.tmp_*"])
    assert s.matches("sales_prod.crm.mbr_mstr")
    assert s.matches("SALES_PROD.CRM.MBR_MSTR")
    assert not s.matches("sales_prod.crm.tmp_load")
    assert not s.matches("sales_prod.pos.txn_hdr")


@pytest.mark.parametrize(
    ("src", "dst", "ok"),
    [
        ("proposed", "approved", True),
        ("proposed", "needs_owner", True),
        ("needs_owner", "approved", True),
        ("approved", "published", True),
        ("published", "drifted", True),
        ("published", "superseded", True),
        ("rejected", "approved", False),
        ("proposed", "published", False),
        ("needs_owner", "proposed", False),
    ],
)
def test_lifecycle(src: str, dst: str, ok: bool) -> None:
    if ok:
        check_transition(src, dst)
    else:
        with pytest.raises(InvalidTransition):
            check_transition(src, dst)


def test_routing_thresholds() -> None:
    high = route_proposal(0.95, [], None)
    assert high.status == Status.PROPOSED and high.assigned_role == Role.ENGINEER and high.bulk_approvable
    mid = route_proposal(0.7, [0.3], None)
    assert mid.status == Status.PROPOSED and not mid.bulk_approvable
    assert route_proposal(0.88, [], None).bulk_approvable is False  # >= 0.85 but below bulk 0.9
    assert route_proposal(0.45, [], None).status == Status.NEEDS_OWNER
    assert route_proposal(0.8, [0.7], None).status == Status.NEEDS_OWNER  # close alternative
    assert route_proposal(0.95, [], "Order or ship date?").status == Status.NEEDS_OWNER


def test_appendix_a_config_loads() -> None:
    spec = (ROOT / "docs" / "GAIA_PRD_and_Build_Spec.md").read_text()
    block = spec.split("## Appendix A. Example `gaia.yaml`")[1].split("```yaml")[1].split("```")[0]
    cfg = GaiaConfig.model_validate(yaml.safe_load(block))
    assert cfg.platform == "databricks"
    assert cfg.review.bulk_approve_min_confidence == 0.9
    assert cfg.roles[1].role == "owner"
