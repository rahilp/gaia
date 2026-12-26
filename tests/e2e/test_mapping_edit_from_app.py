"""SQL a person types for a mapping reads columns that exist, and shows no check results of the SQL before it
(D-227)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.services import items
from gaia.services.mapping.project import create_project
from gaia.services.mapping.propose import propose
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ACCOUNT = """target: erp2_account_edit
write_mode: merge
columns:
  - {name: cust_no, type: string, required: true, business_key: true}
  - {name: cust_name, type: string}
"""


@pytest.fixture(scope="module")
def m(tmp_path_factory: Any, demo_data: Any) -> AppModel:
    import shutil

    import conftest
    from gaia.domain import load_config
    from gaia.factory import build_local
    from gaia.jobs.core import job_discover, job_profile, job_setup

    data = tmp_path_factory.mktemp("map_edit")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include = ["gaia_demo.erp2.*"]
    g = build_local(cfg, data, data / "state.db")
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_setup(g, "mapping")
    create_project(g, "edit_account", ACCOUNT, ["gaia_demo.erp2.cust_hdr"], "eng")
    propose(g, ["edit_account"])
    return AppModel(g, ADMIN)


def test_a_column_the_source_lacks_is_refused_and_old_checks_go(m: AppModel) -> None:
    store = m.g.store
    row = next(
        r for r in store.select("gaia_mappings", {"is_current": True}) if r["target_column"] == "cust_name"
    )
    mid = str(row["mapping_id"])
    with pytest.raises(ValueError, match="NO_SUCH_COL"):
        m.approve("mapping", mid, edits={"transform_expr": "upper(cust_hdr.NO_SUCH_COL)"})
    assert items.get_current(store, "mapping", mid)["status"] == row["status"], "nothing was saved"
    with pytest.raises(ValueError, match="turns many rows into one"):
        m.approve("mapping", mid, edits={"transform_expr": "max(cust_hdr.CUST_NO)"})
    for typed in ('["gaia_demo.erp2.cust_hdr.NOPE"]', "nonsense"):
        with pytest.raises(ValueError, match="come from the SQL"):
            m.approve("mapping", mid, edits={"source_refs_json": typed})
    m.approve("mapping", mid, edits={"transform_expr": "upper(cust_hdr.CUST_NO)"})
    now = items.get_current(store, "mapping", mid)
    assert now["status"] == "approved" and now["transform_expr"] == "upper(cust_hdr.CUST_NO)"
    assert "CUST_NO" in now["source_refs_json"].upper()
    # the old SQL's results are gone: these are of the SQL the person wrote, tried when it was saved
    tried = json.loads(now["validation_json"])
    assert tried["compiled"] and tried["expr"] == "UPPER(cust_hdr.CUST_NO)"
    assert tried["reads"] == ["gaia_demo.erp2.cust_hdr.CUST_NO"]
