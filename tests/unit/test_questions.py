"""D-217: the questions of a table that ask the same thing are one question, answered for the columns a person
picks, column by column through the review service."""

from __future__ import annotations

import json

import pytest

from gaia.domain import Actor
from gaia.domain import questions as q
from gaia.domain.assets import ColumnProfile, ValueCount
from gaia.services import items
from gaia.services import questions as qs
from gaia.services.meanings import blank_note
from gaia.services.review import PermissionDenied, ReviewService

ENG = Actor(name="eng@x", groups=["engineers@x"])
OWNER = Actor(name="steward@x")
OTHER = Actor(name="second@x")
ENGINEER = Actor(name="eng@x", groups=["engineers@x"])
NOBODY = Actor(name="viewer@x")
T = "cat.crm.t"


def _ask(
    col: str, *, own: str | None = None, unclear: bool = False, blank: str = "", hidden: bool = False
) -> dict:
    """A draft the way ``_proposal_row`` writes it."""
    evidence = ["from the model"]
    if unclear:
        evidence.append(q.UNCLEAR_NOTE)
    if hidden:
        evidence.append(q.HIDDEN_NOTE)
    return {
        "question_for_owner": q.compose(
            own,
            unclear=q.UNCLEAR_QUESTION.format(column=col) if unclear else None,
            blank=q.BLANK_QUESTION.format(values=blank, column=col) if blank else None,
            hidden=hidden,
        ),
        "evidence_json": json.dumps(evidence),
    }


def _meaning(store, col: str, *, asset: str = T, conf: float = 0.95, **asks) -> dict:
    asked = _ask(col, **asks)
    waits = bool(asked["question_for_owner"])
    row = {
        "asset_id": asset,
        "column_name": col,
        "data_type": "string",
        "business_name": f"Guess for {col}",
        "description": f"What Gaia thinks {col} is.",
        "semantic_type": "code",
        "unit": "km",
        "pii": "none",
        "alternatives_json": "[]",
        "status": "needs_owner" if waits else "proposed",
        "confidence": conf,
        "rationale": None,
        "proposed_by": "ai:fake",
        "proposed_at": items.now(),
        "assigned_role": "owner" if waits else "engineer",
        "assigned_to": "steward@x" if waits else None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
        **asked,
    }
    return items.add_version(
        store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose"
    )


@pytest.fixture()
def rv(store) -> ReviewService:
    def role(principal: str, kind: str, role: str) -> dict:
        return {
            "principal": principal,
            "principal_type": kind,
            "role": role,
            "scope_pattern": "cat.crm.*",
            "created_by": "t",
            "created_at": items.now(),
        }

    store.insert(
        "gaia_roles",
        [
            role("engineers@x", "group", "engineer"),
            role("steward@x", "user", "owner"),
            role("second@x", "user", "owner"),
        ],
    )
    return ReviewService(store)


def _now(store, row: dict) -> dict:
    got = items.get_current(store, "column_meaning", row["meaning_id"])
    assert got is not None
    return got


def _audit(store, row: dict) -> list[str]:
    log = store.select("gaia_audit_log", {"entity_id": row["meaning_id"]}, order_by="event_at")
    return [str(a["action"]) for a in log]


# -- the words and their reading -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("asks", "causes"),
    [
        ({"unclear": True}, ["unclear"]),
        ({"hidden": True}, ["hidden"]),
        ({"blank": "NA"}, ["blank"]),
        ({"own": "Is it in km or miles?"}, ["own"]),
        ({"unclear": True, "blank": "NA and -", "hidden": True}, ["unclear", "blank", "hidden"]),
        ({"own": "What does HRA represent?", "unclear": True}, ["own", "unclear"]),
        ({"own": "Which unit?", "blank": "NA", "hidden": True}, ["own", "blank", "hidden"]),
        ({}, []),
    ],
)
def test_a_question_reads_back_into_the_parts_it_was_made_of(asks, causes) -> None:
    row = {"column_name": "lgID", **_ask("lgID", **asks)}
    assert [p.cause for p in q.parts(row)] == causes
    for cause in (c for c in causes if c in q.ANSWERS):  # answering one part leaves the others as they were
        left = {**row, "question_for_owner": q.without(row, cause)}
        assert [p.cause for p in q.parts(left)] == [c for c in causes if c != cause]


def test_the_blank_part_names_the_text_it_asks_about() -> None:
    part = q.parts({"column_name": "c", **_ask("c", blank="NA and -")})[0]
    assert (part.cause, part.detail) == ("blank", "NA and -")


def test_a_model_that_writes_the_personal_question_itself_hides_nothing() -> None:
    """Only the question Gaia adds at the end counts, and answering it never approves anything."""
    row = {"column_name": "c", "question_for_owner": f"{q.HIDDEN_QUESTION} Or is it a code?"}
    assert [p.cause for p in q.parts(row)] == ["own"]


# -- one question for several columns ------------------------------------------------------------------------
def _rows(*specs: tuple[str, dict], asset: str = T) -> list[dict]:
    return [
        {"asset_id": asset, "column_name": c, "meaning_id": f"{asset}.{c}", **_ask(c, **a)} for c, a in specs
    ]


def test_columns_of_one_table_asked_the_same_thing_are_one_question() -> None:
    rows = _rows(("G", {"unclear": True}), ("AB", {"unclear": True}), ("R", {"unclear": True}), ("city", {}))
    asked = q.ask(rows)
    assert [(f.cause, f.columns) for f in asked.families] == [("unclear", ["G", "AB", "R"])]
    assert asked.count == 1 and not asked.single and len(asked.covered) == 3


def test_another_table_another_blank_text_and_a_lone_column_are_asked_apart() -> None:
    rows = [
        *_rows(
            ("a", {"blank": "NA"}), ("b", {"blank": "NA"}), ("c", {"blank": "-"}), ("d", {"hidden": True})
        ),
        *_rows(("a", {"blank": "NA"}), asset="cat.crm.u"),
    ]
    asked = q.ask(rows)
    assert [(f.asset_id, f.cause, f.detail, f.columns) for f in asked.families] == [
        (T, "blank", "NA", ["a", "b"])
    ]
    assert sorted(str(r["column_name"]) for r in asked.single) == ["a", "c", "d"]
    assert asked.count == 4


def test_a_column_with_two_questions_is_in_both_and_what_the_model_asked_itself_stays_alone() -> None:
    rows = _rows(
        ("_c1", {"unclear": True, "hidden": True}),
        ("_c2", {"unclear": True, "hidden": True}),
        ("_c3", {"own": "Miles or kilometers?", "unclear": True}),
        ("temp", {"own": "Is it in F or C?"}),
        ("dewp", {"own": "Is it in F or C?"}),
    )
    asked = q.ask(rows)
    assert {(f.cause, tuple(f.columns)) for f in asked.families} == {
        ("unclear", ("_c1", "_c2", "_c3")),
        ("hidden", ("_c1", "_c2")),
    }
    # the same words about two columns are still two answers: each changes its own draft
    assert [r["column_name"] for r in asked.single] == ["temp", "dewp"] and asked.count == 4


def test_what_something_rests_on_is_asked_first() -> None:
    rows = [
        *_rows(("a", {"unclear": True}), ("b", {"unclear": True}), ("k", {"unclear": True})),
        *_rows(("x", {"hidden": True}), ("id", {"hidden": True}), ("z", {"own": "?"}), asset="cat.crm.u"),
    ]
    asked = q.ask(rows, {("cat.crm.u", "id"), (T, "k"), ("cat.crm.u", "z")})
    # the same number in use: whether a column may be shown comes before what a name means
    assert [(f.asset_id, f.needed) for f in asked.families] == [("cat.crm.u", 1), (T, 1)]
    assert [f.columns[0] for f in asked.families] == ["id", "k"]
    more = q.ask(rows, {(T, "k"), (T, "a")})
    assert [(f.asset_id, f.needed) for f in more.families] == [(T, 2), ("cat.crm.u", 0)]
    assert [r["column_name"] for r in asked.single] == ["z"]


def test_keys_links_and_mappings_say_what_rests_on_a_column(store) -> None:
    key = {"key_id": "k1", "asset_id": T, "kind": "primary", "columns_json": '["ID"]', "status": "proposed"}
    link = {
        "key_id": "k2",
        "asset_id": "cat.crm.u",
        "kind": "foreign",
        "columns_json": '["t_id"]',
        "ref_asset": T,
        "ref_columns_json": '["ID"]',
        "status": "approved",
    }
    gone = {"key_id": "k3", "asset_id": T, "kind": "primary", "columns_json": '["old"]', "status": "rejected"}
    for k in (key, link, gone):
        store.insert("gaia_table_keys", [{**k, "version": 1, "is_current": True}])
    store.insert(
        "gaia_mappings",
        [
            {
                "mapping_id": "m1",
                "version": 1,
                "is_current": True,
                "status": "proposed",
                "source_refs_json": '["cat.crm.t.amt"]',
            }
        ],
    )
    assert qs.needed(store) == {(T, "id"): "a key", ("cat.crm.u", "t_id"): "a link", (T, "amt"): "a mapping"}
    # and which table a link's values were found in, unless it is one that can't be used
    assert qs.points_to(store) == {("cat.crm.u", "t_id"): T}
    store.update("gaia_table_keys", {"checks_json": '{"problem": "too many rows"}'}, {"key_id": "k2"})
    assert qs.points_to(store) == {}
    checks = '{"problem": "text against number", "by_value": true}'  # not usable as it is, but found there
    store.update("gaia_table_keys", {"checks_json": checks}, {"key_id": "k2"})
    assert qs.points_to(store) == {("cat.crm.u", "t_id"): T}


# -- what the data settles by itself ---------------------------------------------------------------------------
def _col(
    shapes: dict[str, int], blanks: dict[str, int], rows: int | None = None, nulls: int = 0
) -> ColumnProfile:
    n = sum(shapes.values())
    return ColumnProfile(
        column_name="dep_delay",
        data_type="string",
        row_count=rows if rows is not None else n + nulls,
        null_count=nulls,
        pattern_shapes=[ValueCount(value=k, count=v) for k, v in shapes.items()],
        blank_text_count=sum(blanks.values()),
        blank_texts=list(blanks),
    )


def test_na_among_numbers_is_no_value_and_nobody_is_asked() -> None:
    p = _col({"9999": 90, "-99": 5, "9.9": 2, "AA": 3}, {"NA": 3}, nulls=4)
    assert q.only_numbers_otherwise(p)
    note, ask = blank_note(p)
    assert ask is None and "Every other value is a number" in note


@pytest.mark.parametrize(
    "p",
    [
        _col({"AA": 97, "Aa": 3}, {"NA": 3}),  # league codes: NA is one of them
        _col({"999": 90, "AA": 3, "Aa": 2}, {"NA": 3}),  # another word among the numbers
        _col({"999": 90, "AA": 5}, {"NA": 3}),  # more two-letter texts than there are NAs
        _col({"999": 90, "AA": 3}, {"NA": 3}, rows=120),  # shapes Gaia kept don't account for every row
        _col({"999": 90, "-": 3}, {"-": 3}, rows=0),
        _col({"AA": 3}, {"NA": 3}),  # nothing but NA
    ],
)
def test_anything_else_is_still_asked(p) -> None:
    assert not q.only_numbers_otherwise(p)


# -- a pasted list ---------------------------------------------------------------------------------------------
def test_a_pasted_list_is_read_line_by_line_and_never_by_guessing() -> None:
    text = """
    column,description
    mdvis: visits to a doctor
    LFAM = family size, as a logarithm
    | idp | 1 if the plan has an individual deductible |
    - `zper`\tperson id
    xage 42
    unknown_col: something
    mdvis: said twice
    """
    got, unread = q.read_dictionary(text, ["mdvis", "lfam", "idp", "zper", "xage", "num"])
    assert got == {
        "mdvis": "visits to a doctor",
        "lfam": "family size, as a logarithm",
        "idp": "1 if the plan has an individual deductible",
        "zper": "person id",
    }
    assert unread == 4  # the heading, a number where a meaning should be, a column not asked about, a repeat
    assert q.short_name("family size, as a logarithm (base e)") == "Family size"


def test_a_line_of_prose_in_a_pasted_list_is_not_a_meaning() -> None:
    text = "A few notes: this file comes from the 1994 survey\nlfam: see above\nname,description\nzip\tpostal code"
    assert q.read_dictionary(text, ["a", "lfam", "name", "zip"]) == ({"zip": "postal code"}, 3)


# -- answering -------------------------------------------------------------------------------------------------
def test_marking_guesses_right_approves_those_and_leaves_the_rest_asked(store, rv) -> None:
    g, ab, r = (_meaning(store, c, unclear=True) for c in ("G", "AB", "R"))
    out = qs.confirm(rv, OWNER, [g["meaning_id"], r["meaning_id"]])
    assert [i for i, _ in out.done] == [g["meaning_id"], r["meaning_id"]] and not out.kept
    assert [_now(store, x)["status"] for x in (g, ab, r)] == ["approved", "needs_owner", "approved"]
    assert _now(store, g)["reviewer"] == "steward@x" and _now(store, g)["review_note"] == qs.GROUP_NOTE
    assert _audit(store, g)[-1] == "status:approved" and len(_audit(store, ab)) == 1  # one audit row a column
    assert q.ask([_now(store, x) for x in (g, ab, r)]).count == 1


def test_a_pasted_list_approves_the_columns_it_names_in_the_persons_words(store, rv) -> None:
    idp, num = _meaning(store, "idp", unclear=True), _meaning(store, "num", unclear=True)
    ids = [idp["meaning_id"], num["meaning_id"]]
    out = qs.use_dictionary(rv, OWNER, ids, "idp: 1 if the plan has an individual deductible\nother: x y")
    assert len(out.done) == 1 and out.unread == 1
    got = _now(store, idp)
    assert (got["status"], got["business_name"]) == ("approved", "1 if the plan has an individual deductible")
    assert got["description"] == "1 if the plan has an individual deductible" and got["unit"] is None
    assert got["proposed_by"] == "user:steward@x" and _audit(store, idp)[-1] == "edit_and_approve"
    assert _now(store, num)["status"] == "needs_owner"
    assert got["semantic_type"] == "other"  # the guess's own fields don't stay beside the person's words


def test_taking_back_one_answer_keeps_the_other(store, rv) -> None:
    m = _meaning(store, "nota", blank="NA", hidden=True)
    rv.answer(m["meaning_id"], OWNER, cause=q.BLANK, choice=q.NO_VALUE)
    rv.answer(m["meaning_id"], OWNER, cause=q.HIDDEN, choice=q.PERSONAL)
    rv.ask_again(m["meaning_id"], OWNER, cause=q.BLANK)
    assert _now(store, m)["pii"] == "likely"
    rv.ask_again(m["meaning_id"], OWNER, cause=q.HIDDEN)
    assert _now(store, m)["pii"] == "none" and [p.cause for p in q.parts(_now(store, m))] == [
        "blank",
        "hidden",
    ]


def test_an_answer_about_a_blank_is_not_an_approval(store, rv) -> None:
    a = _meaning(store, "dep_delay", blank="NA")
    b = _meaning(store, "lgID", blank="NA", unclear=True)
    out = qs.answer(rv, OWNER, [a["meaning_id"], b["meaning_id"]], q.BLANK, q.NO_VALUE)
    assert len(out.done) == 2
    got = _now(store, a)
    # nothing else was open: it goes on as a draft Gaia is sure about, for an engineer
    assert (got["status"], got["assigned_role"], got["question_for_owner"]) == ("proposed", "engineer", None)
    assert "steward@x said NA means there is no value here" in json.loads(got["evidence_json"])
    assert got["reviewer"] is None and got["proposed_by"] == "ai:fake" and got["version"] == 2
    assert _audit(store, a)[-1] == "answer:blank:no_value"
    still = _now(store, b)  # the name is still a guess
    assert still["status"] == "needs_owner" and [p.cause for p in q.parts(still)] == ["unclear"]


def test_a_draft_gaia_was_not_sure_about_stays_with_the_owner_after_the_answer(store, rv) -> None:
    low = _meaning(store, "x", blank="NA", conf=0.3)
    qs.answer(rv, OWNER, [low["meaning_id"]], q.BLANK, q.REAL_VALUE)
    got = _now(store, low)
    assert got["status"] == "needs_owner" and got["question_for_owner"] is None


def test_personal_or_not_is_answered_only_for_the_columns_picked(store, rv) -> None:
    a, b, c = (_meaning(store, col, hidden=True) for col in ("apellidos", "region", "note"))
    qs.answer(rv, OWNER, [b["meaning_id"]], q.HIDDEN, q.NOT_PERSONAL)
    qs.answer(rv, OWNER, [a["meaning_id"]], q.HIDDEN, q.PERSONAL)
    assert _now(store, b)["pii"] == "none" and _now(store, b)["status"] == "proposed"
    assert _now(store, a)["pii"] == "likely" and _now(store, a)["question_for_owner"] is None
    left = _now(store, c)  # not picked: still hidden, still asked, still out of approve-all
    assert left["status"] == "needs_owner" and q.HIDDEN_QUESTION in left["question_for_owner"]
    res = rv.bulk_approve("column_meaning", [c["meaning_id"]], ENG)
    assert not res.approved and c["meaning_id"] in res.skipped
    # "not personal" shows the values only once the meaning is approved (D-210): the answer alone doesn't
    from gaia.domain.sensitivity import says_not_personal

    assert not says_not_personal(_now(store, b))


def test_only_someone_who_may_decide_on_the_column_can_answer(store, rv) -> None:
    a = _meaning(store, "a", hidden=True)
    with pytest.raises(PermissionDenied):
        rv.answer(a["meaning_id"], NOBODY, cause=q.HIDDEN, choice=q.NOT_PERSONAL)
    out = qs.answer(rv, ENG, [a["meaning_id"]], q.HIDDEN, q.NOT_PERSONAL)  # the owner's question
    assert not out.done and out.kept == {"a": "it isn't yours to decide"}
    assert _now(store, a)["version"] == 1
    with pytest.raises(ValueError, match="no longer has that question"):
        rv.answer(a["meaning_id"], OWNER, cause=q.BLANK, choice=q.NO_VALUE)
    with pytest.raises(ValueError, match="no longer has that question"):
        rv.answer(a["meaning_id"], OWNER, cause=q.HIDDEN, choice="approve")


def test_a_second_person_meets_what_the_first_left_and_a_clash_is_said(store, rv) -> None:
    rows = [_meaning(store, c, blank="NA") for c in ("a", "b", "c", "d")]
    ids = [r["meaning_id"] for r in rows]
    qs.answer(rv, OWNER, ids[:2], q.BLANK, q.NO_VALUE)
    now = store.select("gaia_column_meanings", {"is_current": True})
    assert qs.progress(now) == (2, 4)
    asked = q.ask(now)
    assert [sorted(f.columns) for f in asked.families] == [["c", "d"]]
    # the second person still had all four on their screen
    out = qs.answer(rv, OTHER, ids, q.BLANK, q.REAL_VALUE)
    assert [i for i, _ in out.done] == ids[2:] and set(out.kept) == {"a", "b"}
    assert "second@x said NA is a real value here" in json.loads(_now(store, rows[3])["evidence_json"])
    assert "steward@x said NA means there is no value here" in json.loads(
        _now(store, rows[0])["evidence_json"]
    )
    assert qs.progress(store.select("gaia_column_meanings", {"is_current": True})) == (4, 4)


def test_an_answer_can_be_taken_back_by_anyone_who_may_decide(store, rv) -> None:
    a = _meaning(store, "a", hidden=True, blank="NA")
    rv.answer(a["meaning_id"], OWNER, cause=q.HIDDEN, choice=q.PERSONAL)
    rv.answer(a["meaning_id"], OWNER, cause=q.BLANK, choice=q.NO_VALUE)
    assert _now(store, a)["status"] == "proposed" and set(q.answered(_now(store, a))) == {"hidden", "blank"}
    with pytest.raises(PermissionDenied):
        rv.ask_again(a["meaning_id"], NOBODY, cause=q.HIDDEN)
    back = rv.ask_again(a["meaning_id"], OTHER, cause=q.HIDDEN)
    assert (back["status"], back["pii"], back["assigned_role"]) == ("needs_owner", "none", "owner")
    assert [p.cause for p in q.parts(back)] == ["hidden"] and set(q.answered(back)) == {"blank"}
    assert _audit(store, a)[-1] == "ask_again:hidden"
    with pytest.raises(ValueError, match="no answer to withdraw"):
        rv.ask_again(a["meaning_id"], OWNER, cause=q.HIDDEN)
    assert qs.progress([back]) == (0, 1)


def test_not_knowing_decides_nothing_and_the_question_can_be_handed_on(store, rv) -> None:
    a, b = _meaning(store, "a", unclear=True), _meaning(store, "b", unclear=True)
    ids = [a["meaning_id"], b["meaning_id"]]
    qs.dont_know(rv, OWNER, ids)
    got = _now(store, a)
    assert (
        got["status"] == "needs_owner"
        and qs.didnt_know(got, "steward@x")
        and not qs.didnt_know(got, "second@x")
    )
    refused = qs.pass_on(rv, NOBODY, ids, "second@x")  # only someone who may decide it can pass it on
    assert not refused.done and len(refused.kept) == 2 and _now(store, b)["assigned_to"] != "second@x"
    out = qs.pass_on(rv, OWNER, ids, "second@x")  # an owner, to another owner (D-227)
    assert len(out.done) == 2 and _now(store, b)["assigned_to"] == "second@x"
    assert _audit(store, a)[-3:] == ["note", "denied:reassign", "reassign"]
    with pytest.raises(ValueError, match="Choose who"):
        qs.pass_on(rv, OWNER, ids, " ")


# -- the same column in several tables ---------------------------------------------------------------------------
def _in(table: str, col: str, dtype: str = "string", **asks) -> dict:
    asset = f"cat.ball.{table}"
    return {
        "asset_id": asset,
        "column_name": col,
        "data_type": dtype,
        "meaning_id": f"{asset}.{col}",
        **_ask(col, **asks),
    }


def test_a_column_asked_the_same_in_several_tables_of_a_schema_is_asked_once() -> None:
    rows = [
        _in("people", "playerID", hidden=True),
        _in("people", "debut", hidden=True),
        _in("people", "retroID", hidden=True),
        _in("batting", "playerid", "varchar(9)", hidden=True),  # another case, a type that fits
        _in("pitching", "playerID", hidden=True),
        _in("batting", "lgID", blank="NA"),
        _in("teams", "lgID", blank="NA"),
        _in("teams", "park", blank="-"),
    ]
    asked = q.ask(rows, {("cat.ball.batting", "playerid")})
    got = [(f.cause, f.column, [t.split(".")[-1] for t in f.tables]) for f in asked.families]
    assert got == [
        ("hidden", "playerID", ["batting", "people", "pitching"]),  # what a link uses comes first
        ("hidden", "", ["people", "people"]),
        ("blank", "lgID", ["batting", "teams"]),
    ]
    assert [r["column_name"] for r in asked.single] == ["park"] and asked.count == 4


@pytest.mark.parametrize(
    "rows",
    [
        [_in("a", "_c0", hidden=True), _in("b", "_c0", hidden=True)],  # a name that says nothing
        [_in("a", "id", hidden=True), _in("b", "ID", hidden=True)],
        [_in("a", "generic_key", hidden=True), _in("b", "generic_key", hidden=True)],
        [_in("a", "name", hidden=True), _in("b", "Name", hidden=True)],
        [_in("a", "ref", "bigint", hidden=True), _in("b", "ref", hidden=True)],
        [_in("a", "regione", "bigint", hidden=True), _in("b", "regione", hidden=True)],  # a number and a text
        [_in("a", "lgID", blank="NA"), _in("b", "lgID", blank="-")],  # another text asked about
        [_in("a", "G", unclear=True), _in("b", "G", unclear=True)],  # games played, games pitched
        [_in("a", "regione", hidden=True), {**_in("a", "regione", hidden=True), "asset_id": "cat.other.a"}],
    ],
)
def test_but_not_where_the_same_name_is_no_sign_of_the_same_column(rows) -> None:
    asked = q.ask(rows)
    assert not asked.families and len(asked.single) == 2


def test_an_answer_for_some_tables_leaves_the_others_asked(store, rv) -> None:
    a = _meaning(store, "playerID", asset="cat.crm.people", hidden=True)
    b = _meaning(store, "playerID", asset="cat.crm.batting", hidden=True)
    c = _meaning(store, "playerID", asset="cat.crm.pitching", hidden=True)
    family = q.ask([_now(store, x) for x in (a, b, c)]).families[0]
    assert family.column == "playerID" and len(family.rows) == 3
    qs.answer(rv, OWNER, [a["meaning_id"], b["meaning_id"]], q.HIDDEN, q.PERSONAL)  # one table unticked
    assert [_now(store, x)["pii"] for x in (a, b, c)] == ["likely", "likely", "none"]
    left = q.ask([_now(store, x) for x in (a, b, c)])
    assert not left.families and [r["asset_id"] for r in left.single] == ["cat.crm.pitching"]
    assert [_audit(store, x)[-1] for x in (a, b)] == ["answer:hidden:personal"] * 2 and len(
        _audit(store, c)
    ) == 1


def test_a_guess_is_not_approved_while_gaia_still_asks_whether_the_column_is_personal(store, rv) -> None:
    """Approving shows the values (D-210), so "this guess is right" is never the answer to that."""
    both = _meaning(store, "_c1", unclear=True, hidden=True)
    plain = _meaning(store, "_c2", unclear=True)
    out = qs.confirm(rv, OWNER, [both["meaning_id"], plain["meaning_id"]])
    assert [i for i, _ in out.done] == [plain["meaning_id"]] and out.kept == {"_c1": q.FIRST}
    listed = qs.use_dictionary(rv, OWNER, [both["meaning_id"]], "_c1: the airline's name")
    assert not listed.done and listed.kept == {"_c1": q.FIRST}
    assert _now(store, both)["status"] == "needs_owner" and _now(store, both)["version"] == 1
    qs.answer(rv, OWNER, [both["meaning_id"]], q.HIDDEN, q.NOT_PERSONAL)
    assert len(qs.confirm(rv, OWNER, [both["meaning_id"]]).done) == 1
    assert _now(store, both)["status"] == "approved"


# -- drafts stored before D-217 ----------------------------------------------------------------------------------
def test_a_draft_stored_with_the_older_words_is_asked_and_answered_the_same(store, rv) -> None:
    old = _meaning(store, "apellidos")
    asked = f"Is it a family name? {q.HIDDEN_QUESTION_BEFORE}"
    store.update(
        "gaia_column_meanings",
        {"question_for_owner": asked, "status": "needs_owner", "assigned_role": "owner"},
        {"meaning_id": old["meaning_id"]},
    )
    new = _meaning(store, "nota", hidden=True)
    assert "approve this" in q.HIDDEN_QUESTION_BEFORE and "approve this" not in q.HIDDEN_QUESTION
    assert q.asks_if_hidden(asked) and q.asks_if_hidden(new["question_for_owner"])
    row = _now(store, old)
    assert [p.cause for p in q.parts(row)] == ["own", "hidden"]
    assert q.without(row, q.HIDDEN) == "Is it a family name?"
    # both are one question, and neither guess can be approved from a list before it is answered
    assert [f.columns for f in q.ask([row, _now(store, new)]).families] == [["apellidos", "nota"]]
    rv.answer(old["meaning_id"], OWNER, cause=q.HIDDEN, choice=q.NOT_PERSONAL)
    got = _now(store, old)
    assert got["question_for_owner"] == "Is it a family name?" and not q.asks_if_hidden(
        got["question_for_owner"]
    )
    assert got["pii"] == "none" and "steward@x said this isn't personal data" in json.loads(
        got["evidence_json"]
    )
    rv.answer(new["meaning_id"], OWNER, cause=q.HIDDEN, choice=q.PERSONAL)
    got = _now(store, new)
    assert got["pii"] == "likely" and "steward@x said this is personal data" in json.loads(
        got["evidence_json"]
    )


def test_only_the_question_gaia_adds_last_counts_as_asking() -> None:
    assert not q.asks_if_hidden(None) and not q.asks_if_hidden("Which unit?")
    assert not q.asks_if_hidden(f"{q.HIDDEN_QUESTION} Or is it a code?")
    assert q.asks_if_hidden(f"Which unit? {q.HIDDEN_QUESTION} ")


def test_the_count_for_home_is_families_plus_columns_asked_alone() -> None:
    rows = _rows(("a", {"unclear": True}), ("b", {"unclear": True}), ("c", {"own": "Which unit?"}), ("d", {}))
    assert q.count(rows) == 2 and q.count([]) == 0


def test_a_guess_that_leaves_codes_unexplained_is_said() -> None:
    from gaia.ui.questions import codes_unsaid

    assert codes_unsaid("A, I, F, P", "Coded value for customer status.") == ["A", "I", "F", "P"]
    assert codes_unsaid("A, I", "A = active, I = inactive") == []
    assert codes_unsaid("A, I", "A means active") == ["I"]
    for seen in ("1, 2, 3", "Chicago, Dallas", '<span class="gaia-chip">Hidden</span>', "A", "No values"):
        assert codes_unsaid(seen, "Something") == []
