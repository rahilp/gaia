"""Slice 4 review fixes: version-scoped on-behalf, impact on-behalf, group self-grants, KPI drift window,
history purge per row, history re-masking, manifests, the logged connection test, protection findings."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.adapters.base import PlatformChange
from gaia.domain.enums import Role
from gaia.domain.review import Actor, OnBehalf
from gaia.services import items
from gaia.services.access import PermissionDenied

MSTR = "gaia_demo.crm.mbr_mstr"


def _rule(store: Any) -> dict[str, Any]:
    from gaia.domain.business_rules import BusinessRule, RuleInput
    from gaia.services.business_rules import propose_rule

    rule = BusinessRule(
        name="Active member",
        statement="Members with status A count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A')",
        inputs=[RuleInput(name="status", term="Member status", column=f"{MSTR}.MBR_STS_CD")],
    )
    return propose_rule(store, rule, actor="ana@x", assigned_to="olive@x")


def test_on_behalf_of_an_older_rule_version_does_not_block(store: Any) -> None:
    from gaia.services.business_rules import approve_half, change_rule

    row = _rule(store)
    ob = OnBehalf("olive@x", "email", "RE: v1")
    row = approve_half(store, row, Actor(name="ada@x"), {Role.ADMIN}, None, on_behalf=ob)
    row = approve_half(store, row, Actor(name="eve@x"), {Role.ENGINEER}, None)
    assert row["status"] == "approved"
    v2 = change_rule(store, row["rule_id"], {"statement": "Members with status A or P count."}, "ana@x")
    v2 = approve_half(store, v2, Actor(name="bob@x"), {Role.OWNER}, None)  # v2's statement, directly
    done = approve_half(store, v2, Actor(name="olive@x"), {Role.ENGINEER}, None)
    assert done["status"] == "approved"
    assert not store.select("gaia_audit_log", {"action": "denied:approve_rule_sql_same_person"})


def _breaking_artifact(store: Any) -> dict[str, Any]:
    row = {
        "artifact_id": "pl:x:code",
        "pipeline_id": "pl:x",
        "pipeline_version": 2,
        "code_hash": "h",
        "change_class": "breaking",
        "approvals_needed_json": json.dumps(["owner", "engineer"]),
        "status": "proposed",
        "confidence": 1.0,
        "evidence_json": "[]",
        "proposed_by": "gaia:pipelines",
        "proposed_at": items.now(),
        "assigned_role": "owner",
        "assigned_to": "olive@x",
    }
    return items.add_version(
        store, "pipeline_artifact", None, row, actor="gaia", actor_type="service", action="x"
    )


def test_person_the_impact_was_approved_for_cannot_approve_the_code(store: Any) -> None:
    from gaia.services import roles
    from gaia.services.review import ReviewService

    roles.grant(store, "ada@x", "admin", actor="root@x", reason="r")
    roles.grant(store, "olive@x", "engineer", actor="root@x", reason="r")
    art = _breaking_artifact(store)
    rs = ReviewService(store)
    ob = OnBehalf("olive@x", "meeting", "steering 12-01")
    rs.approve("pipeline_artifact", art["artifact_id"], Actor(name="ada@x"), on_behalf=ob)
    with pytest.raises(PermissionDenied):
        rs.approve("pipeline_artifact", art["artifact_id"], Actor(name="olive@x"))
    (d,) = store.select("gaia_audit_log", {"action": "denied:approve_code_same_person"})
    assert "olive@x" in json.loads(d["after_json"])["first_half_by"]


def test_admin_cannot_grant_a_role_to_themselves_or_their_group(store: Any) -> None:
    from gaia.services import roles, separation
    from gaia.services.review import ReviewService

    boss = Actor(name="boss@x", groups=["finance@x"])
    for principal in ("finance@x", "BOSS@x"):
        with pytest.raises(PermissionDenied):
            roles.grant(store, principal, "owner", actor=boss, reason="me")
    denied = store.select("gaia_audit_log", {"action": "denied:grant_role_same_person"})
    assert len(denied) == 2 and not store.select("gaia_roles")
    assert [e["sod_exception"] for e in separation.exceptions(store)] == ["blocked_same_person"] * 2
    roles.grant(store, "finance@x", "owner", actor=Actor(name="root@x"), reason="second admin")
    assert Role.OWNER in ReviewService(store).roles_for(boss, None)


def test_kpi_drift_blames_only_changes_after_the_publish(store: Any) -> None:
    from gaia.services.semantics.metricview import detect_kpi_drift

    g = gaia(store)

    class Pub:
        def change_history(self, asset: Any, column: Any) -> list[PlatformChange]:
            return [PlatformChange("alice@x", "2026-03-01T00:00:00+00:00", "metric_view", "local_audit")]

        def last_changed_by(self, *a: Any) -> None:
            return None

    g.publisher = Pub()  # type: ignore[assignment]
    row = {
        "kpi_id": f"{MSTR}:members",
        "name": "Members",
        "business_definition": "How many members",
        "owner": "olive@x",
        "status": "approved",
        "version": 1,
        "source_asset": MSTR,
        "published_at": "2026-04-01T00:00:00+00:00",
        "expression_sql": "COUNT(1)",
    }
    detect_kpi_drift(g, row, {"measures": {}})
    (ev,) = store.select("gaia_drift_events")
    assert ev["changed_by"] is None and ev["changed_by_source"] == "unknown"  # Alice's edit predates it


def test_observation_purge_is_per_row(store: Any, tmp_path: Any) -> None:
    from gaia.services import archive, history

    g = gaia(store)
    old = items.now() - timedelta(days=4000)
    rows = [
        {"snapshot_id": "s1", "obs_id": "a", "taken_at": old},
        {"snapshot_id": "s1", "obs_id": "b", "taken_at": old},  # b was never seen again
        {"snapshot_id": "s2", "obs_id": "a", "taken_at": items.now()},
    ]
    history.append_observations(g, rows)
    archive.run(g, actor="test", root=tmp_path, now=items.now() + timedelta(hours=2))
    counts = history.purge(g)
    assert counts[history.OBSERVATIONS] == 1
    left = {(r["snapshot_id"], r["obs_id"]) for r in store.select(history.OBSERVATIONS)}
    assert left == {("s1", "b"), ("s2", "a")}  # each obs keeps its latest row; a's old row went


def test_setup_masks_old_history_even_when_the_current_profile_is_masked(store: Any) -> None:
    from gaia.services import history, masking

    g = gaia(store, privacy__mask_pii=True)
    raw = {
        "column_name": "EMAIL_ADDR",
        "data_type": "string",
        "row_count": 3,
        "null_count": 0,
        "null_pct": 0.0,
        "distinct_count": 2,
        "top_values": [{"value": "ann@example.com", "count": 3}],
    }
    history.append_profile(
        g,
        [{"asset_id": MSTR, "column_name": "EMAIL_ADDR", "profile_json": json.dumps(raw)}],
        snapshot_id="s1",
    )
    masked = {**raw, "top_values": [], "values_masked": True, "sensitive": True}
    store.insert(
        "gaia_profiles",
        [
            items.existing(
                store,
                "gaia_profiles",
                {"asset_id": MSTR, "column_name": "EMAIL_ADDR", "profile_json": json.dumps(masked)},
            )
        ],
    )
    masking.remask_all_profiles(g)
    (h,) = store.select(history.PROFILES)
    assert "ann@example.com" not in h["profile_json"] and json.loads(h["profile_json"])["values_masked"]
    assert store.select("gaia_audit_log", {"action": "profile_history:remask"})


def test_manifest_merge_unions_what_the_call_site_states() -> None:
    from gaia.llm.templates import render

    ctx = {
        "reference_table": "status_codes",
        "source": f"{MSTR}.MBR_STS_CD",
        "observed": [{"code": "A", "rows": 3}],
        "target_column": {"name": "status"},
        "existing": [],
    }
    p = render(
        "crosswalks",
        ctx,
        manifest_extra={"tables": [MSTR], "columns": [f"{MSTR}.MBR_STS_CD"], "sample_values_sent": 1},
    )
    assert p.manifest["tables"] == [MSTR] and p.manifest["columns"] == [f"{MSTR}.MBR_STS_CD"]
    assert p.manifest["sample_values_sent"] == 1
    assert "A" not in json.dumps(p.manifest)


def test_connection_test_chat_is_logged(store: Any) -> None:
    from gaia.domain import load_config
    from gaia.llm.gateway import Gateway

    class Backend:
        name = "endpoint"
        endpoint = "chat-ep"

        def chat(self, **kw: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(text="{}", input_tokens=1, output_tokens=1, model="m")

    import conftest

    cfg = load_config(conftest.DEMO_CONFIG)
    call = Gateway(Backend(), store, cfg.llm, month_used=0).ping()
    (row,) = store.select("gaia_llm_calls", {"call_id": call.call_id})
    assert row["purpose"] == "connection_test" and row["call_kind"] == "chat" and row["status"] == "ok"
    assert row["prompt_hash"] and row["response_hash"] and "ping" not in json.dumps(row, default=str)


def test_a_redeploy_clears_a_failed_reprotect(store: Any) -> None:
    from gaia.services import audit_chain
    from gaia.services.platform_writes import platform_write

    target = {"object": "pipeline p (dev)", "kind": "pipeline", "env": "dev"}
    with (
        pytest.raises(RuntimeError),
        platform_write(
            store,
            actor="eng@x",
            entity_type="pipeline",
            entity_id="pl:p",
            op="reprotect_pipeline",
            target=target,
        ),
    ):
        raise RuntimeError("deploy timed out")
    assert [f.kind for f in audit_chain.protection_findings(store)] == ["history_protection_off"]
    with platform_write(
        store,
        actor="eng@x",
        entity_type="pipeline",
        entity_id="pl:p",
        op="deploy_pipeline",
        target={**target, "code_hash": "h"},
    ):
        pass
    assert not audit_chain.protection_findings(store)


def test_a_translated_bi_measure_keeps_its_ai_call(store: Any) -> None:
    from types import SimpleNamespace

    from gaia.domain.ai_lineage import AICall
    from gaia.domain.contracts import KPIFormulaResponse
    from gaia.readers.bi import BIMeasure
    from gaia.services.semantics.discover import DiscoverStats, collect_bi

    txn = "gaia_demo.pos.txn_hdr"
    g = gaia(store)
    m = BIMeasure("powerbi", "powerbi:Sales/Big", "Big sales", "SUMX(Sales, Sales[AMT])", "dax", [txn])
    g.extras["bi_sources"] = [("powerbi", lambda: ([], [m]))]
    cols = [SimpleNamespace(name="AMT", data_type="double")]

    class Schemas:
        def get(self, aid: str) -> Any:
            return SimpleNamespace(columns=cols) if aid == txn else None

    class Gw:
        last_call: AICall | None = None

        def complete_json(self, purpose: str, prompt: Any, schema: Any) -> Any:
            assert prompt.manifest["tables"] == [txn] and f"{txn}.AMT" in prompt.manifest["columns"]
            self.last_call = AICall(call_id="c-bi")
            return KPIFormulaResponse(supported=True, sql_expression="SUM(`AMT`)", tables=[txn])

    out = collect_bi(g, [txn], Schemas(), Gw(), DiscoverStats())  # type: ignore[arg-type]
    (obs,) = out["powerbi"]
    assert obs.ai_call_id == "c-bi"
