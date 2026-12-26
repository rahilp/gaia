"""D-272: an unclear goal gets a plan straight away, with Gaia's best guess filled in and why."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gaia.domain.intent import GoalType, IntentResponse, ObjRef
from gaia.llm import templates
from gaia.services.intent.catalog import Catalog
from gaia.services.intent.interpret import context, interpret
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import resolve


def _table(tid: str, *names: str) -> ObjRef:
    schema, table = tid.rsplit(".", 1)
    return ObjRef(
        "table",
        tid,
        f"{schema.split('.')[1]}.{table}",
        schema,
        (table, f"{schema.split('.')[1]}.{table}", *names),
    )


def _cat() -> Catalog:
    names = {
        "shop.pos.txn_hdr": ("Refund Amount", "Location ID", "Order Date"),
        "shop.erp.loc": ("Store Name", "City"),
        "shop.pos.item": ("Item Name",),
        "fleet.reports.by_truck": ("Month", "Truck ID"),
        "fleet.reports.by_driver": ("Month", "Driver ID"),
        "fleet.reports.fuel_stop": ("Store Name", "Fuel Level"),
        "shop.crm.person": ("Email", "Region"),
        "fleet.hr.person": ("Email", "Region"),
    }
    return Catalog([_table(t, *n) for t, n in names.items()], {t: list(n) for t, n in names.items()})


REFUNDS = "Tell the store managers which stores give the most refunds each month"


def test_a_question_about_amounts_gets_a_plan_with_the_tables_it_is_about() -> None:
    goal = interpret(None, _cat(), REFUNDS, use_model=False)
    assert goal.goal_type is GoalType.KPI and goal.clarification is None
    assert [o.id for o in goal.objects] == [
        "shop.pos.txn_hdr",
        "shop.erp.loc",
    ]  # nothing from the other catalog
    assert goal.ambiguous == {}  # "each month" is how often, not a column
    assert "best guess is “Define a KPI”" in goal.guess and "refund" in goal.guess


@pytest.mark.parametrize("said", ["unclear", "fails"])
def test_the_model_not_knowing_still_gives_a_plan(said: str) -> None:
    class Gateway:
        def complete_json(self, *_: object, **__: object) -> IntentResponse:
            if said == "fails":
                raise RuntimeError("down")
            return IntentResponse(
                goal_type=GoalType.UNCLEAR, summary="", clarification="What kind?", confidence=0.2
            )

    g = SimpleNamespace(gateway=lambda **_: Gateway())
    templates.render("intent", {"text": REFUNDS})  # the prompt itself can be used
    goal = interpret(g, _cat(), REFUNDS)
    assert goal.goal_type is GoalType.KPI and goal.clarification is None and goal.guess


def test_the_model_sees_the_table_when_one_word_is_plural() -> None:
    cat = _cat()
    ctx = context(cat, REFUNDS, resolve(parse(REFUNDS), cat))
    assert "table:shop.pos.txn_hdr" in [c["ref"] for c in ctx["candidates"]]


def test_a_name_that_fits_two_things_starts_with_the_goals_own_tables() -> None:
    goal = interpret(None, _cat(), "/build from @shop.crm.person and region", use_model=False)
    assert goal.ambiguous == {}  # the goal's own table has it
    goal = interpret(None, _cat(), "/build from @hr.person and @email", use_model=False)
    assert goal.ambiguous == {}
    goal = interpret(None, _cat(), "/build from @reports.by_truck and @email", use_model=False)
    assert goal.ambiguous["email"][0].id == "fleet.hr.person"  # the same catalog first
    assert goal.objects[-1].id == "fleet.hr.person" and "Gaia chose hr.person" in goal.guess


def test_what_a_person_names_is_never_replaced_by_a_guess() -> None:
    goal = interpret(None, _cat(), "Check data quality on @shop.pos.item", use_model=False)
    assert [o.id for o in goal.objects] == ["shop.pos.item"] and goal.guess == ""
    goal = interpret(None, _cat(), "/quality @nothing_like_it refunds", use_model=False)
    assert goal.objects == [] and goal.unknown == ["nothing_like_it"]


def test_nothing_to_go_on_is_still_a_question() -> None:
    goal = interpret(None, _cat(), "hello there", use_model=False)
    assert goal.goal_type is GoalType.UNCLEAR and goal.clarification and goal.guess == ""


def test_what_can_be_added_comes_nearest_first() -> None:
    from gaia.ui.intent import _could_cover

    cat = _cat()
    ids = [o.id for o in _could_cover(cat, interpret(None, cat, "/kpi @shop.pos.txn_hdr", use_model=False))]
    assert ids[:2] == ["shop.pos.txn_hdr", "shop.pos.item"] and ids[2].startswith("shop.")
    assert ids[-1].startswith("fleet.") and len(ids) == len(cat.objects)


def test_a_question_about_time_finds_the_table_that_holds_it() -> None:
    def table(name: str, *cols: str) -> tuple[ObjRef, list[str]]:
        sch, tbl = name.split(".")
        return ObjRef("table", f"care.{name}", name, group=f"care.{sch}", aliases=(tbl, name)), list(cols)

    made = [
        table("ops.clinics", "Clinic ID", "City"),
        table("ops.patients", "Patient ID", "Name"),
        table("ops.visits", "Visit ID", "Clinic ID", "Held Minutes"),
        table("ops.invoices", "Patient ID", "Amount"),
        table("ops.stays", "Patient ID", "Stay Hours"),
        table("ops.shifts", "Nurse", "Hours"),
    ]
    cat = Catalog(objects=[o for o, _ in made], column_names={o.id: c for o, c in made})
    goal = interpret(None, cat, "Find out which clinics keep our patients there the longest", use_model=False)
    assert goal.goal_type is GoalType.KPI
    assert [o.label for o in goal.objects] == ["ops.clinics", "ops.patients", "ops.visits"]
    assert "It added ops.visits, because that table has “Held Minutes” for ops.clinics." in goal.guess
    goal = interpret(None, cat, "Describe clinics and patients", use_model=False)
    assert len(goal.objects) == 2  # nothing about time


def test_the_model_has_room_to_think_before_it_answers() -> None:
    asked: dict[str, int] = {}

    class Gateway:
        def complete_json(self, *_: object, max_tokens: int = 0, **__: object) -> IntentResponse:
            asked["tokens"] = max_tokens
            return IntentResponse(goal_type=GoalType.KPI, summary="Refunds", confidence=0.9)

    interpret(SimpleNamespace(gateway=lambda **_: Gateway()), _cat(), REFUNDS)
    assert asked["tokens"] >= 1500  # 400 cut the answer of a model that reasons first
