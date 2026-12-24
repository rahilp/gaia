"""Two choices that belong to the reviewer (D-198). No Spark needed.

Joins: the join type a reviewer approves decides which rows of the main table stay. A row filter on the joined
table narrows that table before the join, a type Gaia doesn't build is refused in words, and each choice is
explained with the rows it keeps.

KPIs: a formula that a person wrote or changed is certified by someone else, whichever screen or command
they changed it from, and the certified formula stays in use until then.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain.assets import ColumnSchema, TableSchema
from gaia.domain.mapping import load_target_model
from gaia.services import items, roles
from gaia.services.mapping import joins, sqlbuild
from gaia.services.mapping.project import Project
from gaia.services.mapping.sqlbuild import ExprError, from_clause
from gaia.services.review import ReviewService

ADMIN = Actor(name="ada@x")
M, A = "c.s.m", "c.s.a"
MODEL = load_target_model("target: t\ncolumns:\n  - { name: id, type: string, business_key: true }\n")
PROJECT = Project("p1", "proj", MODEL, [M, A], "eng")
ENGINE = SimpleNamespace(table_name=lambda ref: f"`{ref.schema_}`.`{ref.table}`")
COLLECTOR = SimpleNamespace(
    describe=lambda ref: TableSchema(
        asset=ref,
        columns=[ColumnSchema(name=n, data_type="string") for n in ("MBR_ID", "STS", "CITY")],
    )
)
NO_TABLES = SimpleNamespace(table_exists=lambda _t: False)  # nothing is read from a corrected copy
G: Any = SimpleNamespace(engine=ENGINE, collector=COLLECTOR, store=NO_TABLES)
JOIN = {"left_asset": M, "right_asset": A, "join_type": "left", "condition_sql": "m.MBR_ID = a.MBR_ID"}
ACTIVE = {A: ["(a.STS = 'A')"]}


def _item(store: Any, item_type: str, **fields: Any) -> dict[str, Any]:
    """One waiting item, written the way a job writes it."""
    t = items.ITEM_TYPES[item_type]
    row = items.existing(
        store,
        t.table,
        {
            "status": "proposed",
            "confidence": 0.9,
            "evidence_json": "[]",
            "rationale": "r",
            "proposed_by": "gaia:test",
            "proposed_at": items.now(),
            "assigned_role": "engineer",
            **fields,
        },
    )
    return items.add_version(
        store, item_type, None, row, actor="gaia:test", actor_type="service", action="propose"
    )


@pytest.fixture()
def rv(store: Any) -> ReviewService:
    roles.grant(store, ADMIN.name, "admin", actor="installer@x", reason="test")
    return ReviewService(store)


def _join(store: Any, jtype: str = "left", name: str = "a") -> dict[str, Any]:
    return _item(
        store,
        "map_join",
        join_id=f"p1:{M}->c.s.{name}",
        project_id="p1",
        target_entity="member",
        left_asset=M,
        right_asset=f"c.s.{name}",
        join_type=jtype,
        condition_sql=f"m.MBR_ID = {name}.MBR_ID",
        row_impact_json=json.dumps({"left_rows": 100, "matched_rows": 80, "dropped_by_inner": 20}),
        fan_out=False,
    )


# --- a row filter on a joined table ---------------------------------------------------------------------
def test_a_row_filter_on_a_joined_table_narrows_it_before_the_join() -> None:
    """In the WHERE, where it stood before, it left out every main row whose match it removed: a left join
    someone approved to keep every member then behaved as an inner join."""
    sql = from_clause(G, PROJECT, M, [JOIN], narrowed=ACTIVE)
    assert sql == "FROM `s`.`m` AS m\nLEFT JOIN `s`.`a` AS a ON m.MBR_ID = a.MBR_ID AND (a.STS = 'A')"
    both = from_clause(G, PROJECT, M, [{**JOIN, "join_filter_sql": "a.CITY = 'X'"}], narrowed=ACTIVE)
    assert both.endswith("ON m.MBR_ID = a.MBR_ID AND (a.CITY = 'X') AND (a.STS = 'A')")
    assert from_clause(G, PROJECT, M, [JOIN], narrowed={"c.s.other": ["(x.Y = 1)"]}) == from_clause(
        G, PROJECT, M, [JOIN]
    )


def test_the_row_kept_for_a_key_is_picked_among_the_rows_the_filter_keeps() -> None:
    """Picking the newest row first and filtering afterwards would join nothing for a member whose newest
    row the filter leaves out, though an older row of theirs passes it."""
    one = {
        **JOIN,
        "keys_json": json.dumps([["MBR_ID", "MBR_ID"]]),
        "fix_json": json.dumps({"applied": "dedupe"}),
    }
    sql = from_clause(G, PROJECT, M, [one], narrowed=ACTIVE)
    inner = "FROM (SELECT * FROM `s`.`a` AS a WHERE (a.STS = 'A'))) WHERE _gaia_rn = 1) AS a"
    assert inner in sql and sql.endswith("ON m.MBR_ID = a.MBR_ID")


def test_the_main_rows_can_be_numbered_to_count_the_ones_a_join_keeps() -> None:
    sql = from_clause(G, PROJECT, M, [{**JOIN, "join_type": "inner"}], row_id="_gaia_row")
    assert sql.startswith("FROM (SELECT *, monotonically_increasing_id() AS _gaia_row FROM `s`.`m`) AS m\n")
    assert "INNER JOIN `s`.`a` AS a ON" in sql


# --- join types -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("stored", ["right", "full", "cross", "", None])
def test_a_join_type_gaia_does_not_build_is_never_written_as_an_inner_join(stored: Any) -> None:
    """Right and Full were offered in the edit list, stored as picked and then generated as INNER JOIN."""
    with pytest.raises(ExprError, match="left and inner joins"):
        from_clause(G, PROJECT, M, [{**JOIN, "join_type": stored}])
    problem = joins.join_type_problem({**JOIN, "join_type": stored})
    assert problem and "Choose left (keep every m row) or inner" in problem
    assert "has to be the main table" in problem  # what to do to keep every row of the other table
    assert joins.approval_problem({**JOIN, "join_type": stored, "fan_out": False}) == problem


def test_left_and_inner_are_read_whatever_their_case() -> None:
    assert sqlbuild.join_type({**JOIN, "join_type": " Inner "}) == "inner"
    assert "INNER JOIN" in from_clause(G, PROJECT, M, [{**JOIN, "join_type": "INNER"}])
    assert joins.join_type_problem({**JOIN, "join_type": "LEFT"}) is None


def test_each_join_choice_is_explained_with_the_rows_it_keeps() -> None:
    row = {
        **JOIN,
        "target_entity": "member",
        "row_impact_json": json.dumps({"left_rows": 100, "dropped_by_inner": 20}),
    }
    adv = joins.advice(row)
    assert adv["recommended"] == "left" and list(adv["choices"]) == ["left", "inner"]
    assert adv["choices"]["left"] == (
        "Left: keep all 100 m rows. The 20 with no match in a get blanks in the columns from a."
    )
    assert adv["choices"]["inner"] == (
        "Inner: keep only the 80 m rows that have a match in a. The other 20 are left out of the new table."
    )
    assert adv["why"].startswith("Gaia recommends left, so no m row is left out without anyone deciding it.")
    assert "has to be the main table" in adv["other_table"] and adv["note"] == ""

    all_match = joins.advice(
        {**row, "row_impact_json": json.dumps({"left_rows": 100, "dropped_by_inner": 0})}
    )
    assert "Both keep the same rows today" in all_match["why"]
    assert "a row that arrives later without a match would be left out" in all_match["choices"]["inner"]

    unmeasured = joins.advice({**row, "row_impact_json": None})
    assert unmeasured["choices"]["left"].startswith("Left: keep every m row.")

    # a row filter on the joined table takes rows out before the join, which the join's own count didn't see
    noted = joins.advice(row, narrowed_by=["Only active addresses."])
    assert "A row filter also narrows a before this join (Only active addresses)" in noted["note"]
    assert "more m rows can be without a match" in noted["note"]


def test_a_reviewer_cannot_approve_or_keep_a_join_type_gaia_does_not_build(
    store: Any, rv: ReviewService
) -> None:
    j = _join(store)
    with pytest.raises(ValueError, match="can't build a right join"):
        rv.approve("map_join", j["join_id"], ADMIN, edits={"join_type": "right"})
    assert rv.get("map_join", j["join_id"])["status"] == "proposed"  # nothing was stored

    done = rv.approve("map_join", j["join_id"], ADMIN, edits={"join_type": "INNER"})
    assert done["status"] == "approved" and done["join_type"] == "inner"
    # the stored reason follows the type that was picked, with the rows it leaves out
    assert done["rationale"] == (
        "Inner join: keep only m rows that have a match in a. 20 of 100 have none today and are left out."
    )
    with pytest.raises(ValueError, match="can't build a full join"):
        rv.change("map_join", j["join_id"], ADMIN, edits={"join_type": "full"})
    back = rv.change("map_join", j["join_id"], ADMIN, edits={"join_type": "left"})
    assert back["join_type"] == "left" and back["rationale"].startswith("Left join: keep every m row")

    legacy = _join(store, "right", name="b")  # stored before this check existed
    with pytest.raises(ValueError, match="can't build a right join"):
        rv.approve("map_join", legacy["join_id"], ADMIN)
    assert (
        rv.approve("map_join", legacy["join_id"], ADMIN, edits={"join_type": "left"})["status"] == "approved"
    )


# --- KPI formulas ---------------------------------------------------------------------------------------
BOB, CAT = Actor(name="bob@x"), Actor(name="cat@x")
KPI = "c.s.m:revenue"


@pytest.fixture()
def people(store: Any, rv: ReviewService) -> ReviewService:
    for a in (BOB, CAT):
        roles.grant(store, a.name, "admin", actor="installer@x", reason="test")
    return rv


def _kpi(store: Any, **fields: Any) -> dict[str, Any]:
    """A KPI Bob wrote by hand, waiting for its owner; ``fields`` make it something else."""
    return _item(
        store,
        "kpi",
        **{
            "kpi_id": KPI,
            "name": "Revenue",
            "business_definition": "Sales.",
            "expression_sql": "SUM(AMT)",
            "source_asset": M,
            "dimensions_json": "[]",
            "owner": None,
            "certified_at": None,
            "assigned_role": "owner",
            "proposed_by": f"user:{BOB.name}",
            **fields,
        },
    )


def _certified(store: Any, status: str = "approved") -> dict[str, Any]:
    return _kpi(
        store,
        status=status,
        owner=ADMIN.name,
        certified_at=items.now(),
        proposed_by="candidate:c.s.m:revenue",
        reviewer=ADMIN.name,
    )


def _next(store: Any, **fields: Any) -> dict[str, Any]:
    """The next version of the KPI, written the way a job writes one."""
    current = items.get_current(store, "kpi", KPI)
    assert current is not None
    return items.add_version(
        store, "kpi", current, {**current, **fields}, actor="gaia:test", actor_type="service", action="t"
    )


def _actions(store: Any) -> list[str]:
    return [str(r["action"]) for r in store.select("gaia_audit_log", {"entity_type": "kpi"})]


def test_two_formulas_are_the_same_whatever_their_spacing_comments_and_case_of_names() -> None:
    from gaia.services.review import same_formula

    assert same_formula("SUM(AMT)", "sum( amt )  -- total sales")
    assert same_formula(" SUM(AMT) ", "SUM(AMT)")
    assert not same_formula("SUM(AMT)", "SUM(AMT - TAX)")
    assert not same_formula("SUM(CASE WHEN STS = 'A' THEN 1 END)", "SUM(CASE WHEN STS = 'a' THEN 1 END)")
    assert not same_formula("SUM(AMT)", None)


def test_a_formula_changed_while_approving_is_saved_and_waits_for_someone_else(
    store: Any, people: ReviewService
) -> None:
    """The approver could rewrite the formula and approve it in the same step: they then signed off their own
    work, and the audit log showed one approval."""
    _kpi(store)
    saved = people.approve("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"}, note="net of tax")
    assert saved["status"] == "needs_owner" and saved["version"] == 2
    assert saved["proposed_by"] == f"user:{ADMIN.name}" and saved["certified_at"] is None
    assert saved["reviewer"] is None and saved["expression_sql"] == "SUM(AMT - TAX)"
    assert "formula before: SUM(AMT)" in json.loads(saved["evidence_json"])
    assert _actions(store)[-1] == "propose_formula"
    with pytest.raises(PermissionError, match="someone else"):
        people.approve("kpi", KPI, ADMIN)
    assert store.select("gaia_audit_log", {"action": "denied:certify_kpi_same_person"})
    # whoever wrote it can go on changing it, and it still waits
    again = people.approve("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX - FEE)"})
    assert again["status"] == "needs_owner" and again["version"] == 3
    done = people.approve("kpi", KPI, CAT)
    assert done["status"] == "approved" and done["certified_at"] and done["certified_by"] == CAT.name
    assert done["expression_sql"] == "SUM(AMT - TAX - FEE)"


def test_the_meaning_or_the_same_formula_written_differently_is_approved_in_one_step(
    store: Any, people: ReviewService
) -> None:
    _kpi(store)
    done = people.approve(
        "kpi", KPI, ADMIN, edits={"business_definition": "All sales.", "expression_sql": "sum( AMT )"}
    )
    assert done["status"] == "approved" and done["certified_by"] == ADMIN.name
    assert done["business_definition"] == "All sales."


def test_a_certified_formula_someone_changes_stays_in_use_until_someone_else_decides(
    store: Any, people: ReviewService
) -> None:
    """Change (review page and command line) approved the new formula in one step."""
    published: list[dict[str, Any]] = []
    people.on_approved = lambda item_type, row: published.append(row)
    first = _certified(store, "published")
    saved = people.change("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"}, note="net")
    assert saved["status"] == "needs_owner" and saved["certified_at"] is None and not published
    standing = items.standing_version(store, "kpi", saved)
    assert standing is not None and standing["version"] == first["version"]
    assert standing["status"] == "published" and standing["expression_sql"] == "SUM(AMT)"
    assert "the certified formula stays in use until this one is approved" in json.loads(
        saved["evidence_json"]
    )
    with pytest.raises(PermissionError, match="someone else"):
        people.approve("kpi", KPI, ADMIN)
    # going on changing your own waiting change is still a change to the certified formula
    again = people.approve("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX - FEE)"})
    assert again["status"] == "needs_owner" and again["version"] == saved["version"] + 1
    assert "formula before: SUM(AMT)" in json.loads(again["evidence_json"])
    kept = items.standing_version(store, "kpi", again)
    assert kept is not None and kept["version"] == first["version"] and not published


def test_changing_only_the_meaning_of_a_certified_kpi_is_one_step(store: Any, people: ReviewService) -> None:
    published: list[dict[str, Any]] = []
    people.on_approved = lambda item_type, row: published.append(row)
    _certified(store, "published")
    plain = people.change("kpi", KPI, ADMIN, edits={"business_definition": "All sales."})
    assert plain["status"] == "approved" and plain["certified_at"] and len(published) == 1
    assert plain["expression_sql"] == "SUM(AMT)" and _actions(store)[-1] == "change"


def test_rejecting_a_changed_formula_puts_the_certified_one_back(store: Any, people: ReviewService) -> None:
    published: list[dict[str, Any]] = []
    people.on_approved = lambda item_type, row: published.append(row)
    first = _certified(store, "published")
    saved = people.change("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"})
    back = people.reject("kpi", KPI, BOB, reason="tax belongs in revenue")
    assert back["status"] == "approved" and back["version"] == saved["version"] + 1
    stored = next(h for h in items.history(store, "kpi", KPI) if h["version"] == first["version"])
    assert back["expression_sql"] == "SUM(AMT)" and back["certified_at"] == stored["certified_at"]
    assert back["proposed_by"] == first["proposed_by"] and back["reviewer"] == BOB.name
    assert back["review_note"] == "kept the certified formula: the change was rejected"
    assert back["published_at"] is None and [r["version"] for r in published] == [back["version"]]
    assert _actions(store)[-1] == "restore_after_reject"
    rejected = next(h for h in items.history(store, "kpi", KPI) if h["version"] == saved["version"])
    assert rejected["status"] == "rejected"
    # the rejection can't be undone into the approved version: that one was never a draft
    with pytest.raises(ValueError, match="changed since"):
        people.undo("kpi", KPI, BOB, version=saved["version"])


def test_rejecting_a_formula_written_over_a_proposal_makes_that_proposal_wait_again(
    store: Any, people: ReviewService
) -> None:
    _kpi(store)
    people.approve("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"})
    back = people.reject("kpi", KPI, CAT, reason="keep Bob's")
    assert back["status"] == "proposed" and back["version"] == 3 and back["expression_sql"] == "SUM(AMT)"
    assert back["proposed_by"] == f"user:{BOB.name}" and back["reviewer"] is None
    assert "rejected the change made on top of it" in back["review_note"]
    with pytest.raises(PermissionError, match="someone else"):
        people.approve("kpi", KPI, BOB)  # still Bob's formula
    assert people.approve("kpi", KPI, ADMIN)["status"] == "approved"


def test_reopening_a_kpi_does_not_make_its_formula_someone_elses(store: Any, people: ReviewService) -> None:
    """Reopen stamps the reopener as the proposer. The check read that, so the author could then approve their
    own formula and the reopener, who wrote nothing, could not."""
    _kpi(store)
    people.reject("kpi", KPI, CAT, reason="not yet")
    reopened = people.reopen("kpi", KPI, CAT, note="look again")
    assert reopened["proposed_by"] == f"user:{CAT.name}"
    with pytest.raises(PermissionError, match="someone else"):
        people.approve("kpi", KPI, BOB)
    assert people.approve("kpi", KPI, CAT)["status"] == "approved"


def test_an_outside_change_to_a_kpi_is_not_kept_by_the_person_who_made_it(
    store: Any, people: ReviewService
) -> None:
    """Changing the measure in the metric view and then approving "keep their change" in Gaia was the same
    one-person rewrite by another road."""
    _certified(store, "drifted")
    _next(store, status="proposed", expression_sql="SUM(AMT - TAX)", proposed_by=f"drift:{ADMIN.name}")
    with pytest.raises(PermissionError, match="someone else"):
        people.approve("kpi", KPI, ADMIN)
    with pytest.raises(ValueError, match="outside Gaia"):
        people.approve("kpi", KPI, BOB, edits={"expression_sql": "SUM(AMT - FEE)"})
    assert people.approve("kpi", KPI, BOB)["status"] == "approved"


def test_rejecting_an_outside_change_restores_the_certified_formula_under_a_waiting_change(
    store: Any, people: ReviewService
) -> None:
    """A change was waiting when the outside edit was found: the version before the drift question is then the
    waiting change, not the certified one, and rejecting left the KPI rejected."""
    first = _certified(store, "published")
    people.change("kpi", KPI, BOB, edits={"expression_sql": "SUM(AMT - TAX)"})
    store.update("gaia_kpis", {"status": "drifted"}, {"kpi_id": KPI, "version": first["version"]})
    _next(
        store,
        status="proposed",
        expression_sql="SUM(AMT) * 2",
        proposed_by="drift:eve@x",
        certified_at=first["certified_at"],
    )
    back = people.reject("kpi", KPI, CAT, reason="restore it")
    assert back["status"] == "approved" and back["expression_sql"] == "SUM(AMT)" and back["version"] == 4
    assert back["review_note"] == "restored the approved value after drift"
    assert _actions(store)[-1] == "restore_after_drift"


def test_the_published_version_stays_in_the_metric_view_while_a_change_waits(
    store: Any, people: ReviewService
) -> None:
    """The view was built from current versions that are approved or published: the next KPI to publish on
    the table took a KPI with a waiting change out of the view, and dashboards lost the number."""
    from gaia.services.semantics.metricview import live_version, published_kpis, view_kpis

    g: Any = SimpleNamespace(store=store)
    first = _certified(store, "published")
    assert [k["version"] for k in view_kpis(g, M)] == [first["version"]]
    waiting = people.change("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"})
    kept = view_kpis(g, M)
    assert [(k["version"], k["expression_sql"]) for k in kept] == [(first["version"], "SUM(AMT)")]
    assert [k["version"] for k in published_kpis(g)] == [first["version"]]  # still scanned for outside edits
    # the version publishing replaces what was kept
    assert [k["version"] for k in view_kpis(g, M, including=waiting)] == [waiting["version"]]
    # a change sent back by a business rule is kept the same way, through more than one waiting version
    again = _next(store, proposed_by="gaia:business-rules", expression_sql="SUM(AMT - FEE)")
    assert live_version(g, again)["version"] == first["version"]
    # changed outside Gaia, retired or rejected: nothing of it is kept
    for status in ("drifted", "retired", "rejected", "superseded"):
        store.update("gaia_kpis", {"status": status}, {"kpi_id": KPI, "version": first["version"]})
        assert live_version(g, again) is None and view_kpis(g, M) == []


def test_a_version_that_never_published_is_not_put_in_the_view_by_a_waiting_change(
    store: Any, people: ReviewService
) -> None:
    """A certified version that failed to publish, with the published one before it: the view keeps what is
    in it, and the failing formula no longer stops the other KPIs of the table once its fix is waiting."""
    from gaia.services.semantics.metricview import view_kpis

    g: Any = SimpleNamespace(store=store)
    first = _certified(store, "published")
    failing = _next(store, status="approved", expression_sql="SUM(NOPE)", publish_error="no column NOPE")
    assert [k["version"] for k in view_kpis(g, M)] == [failing["version"]]  # as before: it is the current one
    people.change("kpi", KPI, ADMIN, edits={"expression_sql": "SUM(AMT - TAX)"})
    assert [k["version"] for k in view_kpis(g, M)] == [first["version"]]
