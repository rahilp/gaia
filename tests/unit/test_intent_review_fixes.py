"""Fixes from the intent-box review: names don't steer the goal type, scope is respected, plans finish."""

from __future__ import annotations

from collections import Counter

from gaia.domain.intent import Goal, GoalType, ObjRef
from gaia.services.intent import keywords
from gaia.services.intent.catalog import Catalog
from gaia.services.intent.parse import parse
from gaia.services.intent.plan import Facts, _Planner, goal_refs
from gaia.services.intent.resolve import match, resolve


def _cat(extra: list[ObjRef] | None = None) -> Catalog:
    objs = [
        ObjRef("schema", "c.crm", "crm"),
        ObjRef("table", "c.crm.customer", "crm.customer", "c.crm"),
        ObjRef("table", "c.crm.old", "crm.old", "c.crm", in_scope=False),
        ObjRef("table", "c.sales.crm_customer", "sales.crm_customer", "c.sales", aliases=("crm_customer",)),
        *(extra or []),
    ]
    return Catalog(objects=objs)


def test_words_inside_names_do_not_score() -> None:
    gt, _, _ = keywords.classify("Describe gaia.metrics.daily_revenue_kpi")
    assert gt is GoalType.DESCRIBE
    assert keywords.classify("Certify net revenue")[0] is GoalType.KPI
    assert keywords.classify("What does mean premium mean?")[0] is GoalType.DESCRIBE


def test_underscore_name_does_not_pick_the_dotted_table() -> None:
    cat = _cat()
    assert [o.id for o in match("crm.customer", cat)] == ["c.crm.customer"]
    assert {o.id for o in match("crm_customer", cat)} == {"c.crm.customer", "c.sales.crm_customer"}


def test_schema_expands_to_in_scope_tables_only() -> None:
    cat = _cat()
    assert cat.tables_of(cat.get("schema:c.crm")) == ["c.crm.customer"]


def test_unknown_dotted_name_is_out_of_scope() -> None:
    cat = _cat()
    r = resolve(parse("Check @erp.orders and hr.staff please"), cat)
    assert {o.id for o in r.out_of_scope} == {"erp.orders", "hr.staff"}
    assert not r.unknown


def test_tagged_goal_still_takes_dotted_plain_names() -> None:
    cat = _cat()
    r = resolve(parse("Build from @[table:c.sales.crm_customer] and crm.customer"), cat, plain_words=False)
    assert {o.id for o in r.objects} == {"c.sales.crm_customer", "c.crm.customer"}


def test_signature_tracks_scope() -> None:
    a, b = _cat(), _cat()
    b.objects[1] = ObjRef("table", "c.crm.customer", "crm.customer", "c.crm", in_scope=False)
    b.reindex()
    assert a.signature() != b.signature()


def _facts(**kw: object) -> Facts:
    base: dict[str, object] = dict(
        tables=[], installed={"core", "pipelines", "mapping"}, assets={}, meanings={}, dq_rules={},
        dq_checked=set(), biz_rules={}, goal_rules=Counter(), kpis={}, kpi_candidates=Counter(),
        projects=[], pipelines=[], running={},
    )  # fmt: skip
    base.update(kw)
    return Facts(**base)  # type: ignore[arg-type]


def test_pipeline_uses_its_linked_projects() -> None:
    cat = _cat([ObjRef("pipeline", "p1", "Customers")])
    goal = Goal(GoalType.PIPELINE, [cat.get("pipeline:p1")])
    code = {"code": Counter({"approved": 1})}
    f = _facts(
        projects=[{"project_id": "a", "name": "A", "_counts": code}, {"project_id": "b", "name": "B", "_counts": code}],
        pipelines=[{"pipeline_id": "p1", "name": "Customers", "project_ids_json": '["a","b"]',
                    "_approved": [], "_artifacts": [], "_dev": [], "_prod": []}],
    )  # fmt: skip
    steps = _Planner(None, cat, goal, f).pipeline()
    assert steps[0].id == "mapped" and steps[0].state == "done"


def test_rule_goal_counts_only_its_own_rules() -> None:
    goal = Goal(GoalType.RULE, [], text="A member is active when status is A or F")
    p = _Planner(None, _cat(), goal, _facts(biz_rules={"c.crm.customer": Counter({"approved": 3})}))
    assert p.rule()[0].state == "ready"
    p = _Planner(None, _cat(), goal, _facts(goal_rules=Counter({"proposed": 1})))
    assert p.rule()[0].state == "done" and p.rule()[1].state == "waiting"
    assert p.rule()[0].action.handoff["origin_ref"] in goal_refs(goal)
