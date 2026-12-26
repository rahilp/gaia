"""Drafts that contradict the data give way to what the data shows (D-221).

A model drafts meanings one table at a time, before Gaia has compared tables. For a column whose name says
nothing it can call an airport's id a "Distance", and only later does Gaia find that the values are the ids of
another table. Here the guess gives way: the draft says what the link shows, and stays a question for a person.
No model call. Only an untouched guess from a model is replaced, never what the name or a comment says.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from gaia.adapters.base import Row, StateStore
from gaia.domain import questions
from gaia.domain.assets import ColumnProfile
from gaia.domain.enums import ActorType, Role, SemanticType, Status
from gaia.domain.unfamiliar import CHECK, shares_a_word, words
from gaia.services import items

BY = "rule:link"
FIRST_GUESS = "The AI first guessed “{guess}”, before Gaia compared the tables"
GONE = f"{CHECK}Gaia no longer finds the link this meaning rests on"
_SHARE = re.compile(r"(Every value in|The values of|[\d.]+% of the rows with a value in) ")
WAITING = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
MEASURES = {
    SemanticType.AMOUNT.value,
    SemanticType.QUANTITY.value,
    SemanticType.PERCENTAGE.value,
}
DATES = ("date", "timestamp")


@dataclass(frozen=True)
class Target:
    asset: str
    column: str
    matched: int  # rows whose value is in the other table
    rows: int  # rows with a value; 0 when they were matched on a sample and never counted


def targets(store: StateStore) -> dict[tuple[str, str], list[Target]]:
    """(table, column) in lower case -> the tables whose key holds the column's values, for links of one column.
    A link that was rejected, or that the values don't bear out, says nothing here."""
    out: dict[tuple[str, str], list[Target]] = {}
    if not store.table_exists("gaia_table_keys"):
        return out
    for k in store.select("gaia_table_keys", {"is_current": True, "kind": "foreign"}):
        cols = items.loads(k.get("columns_json"), []) or []
        refs = items.loads(k.get("ref_columns_json"), []) or []
        checks = items.loads(k.get("checks_json"), {}) or {}
        if k.get("status") in (Status.REJECTED.value, Status.RETIRED.value) or len(cols) != 1 or not refs:
            continue
        if checks.get("problem") and not checks.get("joinable") and not checks.get("by_value"):
            continue
        rows, orphans = int(checks.get("rows") or 0), int(checks.get("orphan_rows") or 0)
        out.setdefault((str(k["asset_id"]).lower(), str(cols[0]).lower()), []).append(
            Target(str(k.get("ref_asset") or ""), str(refs[0]), max(0, rows - orphans), rows)
        )
    return out


def _name(store: StateStore, asset: str) -> tuple[str, str]:
    """(what people call the table, its technical name)."""
    table = asset.rsplit(".", 1)[-1]
    if store.table_exists("gaia_table_meanings"):
        row = items.get_current(store, "table_meaning", asset)
        if row and row.get("business_name") and row.get("status") != Status.REJECTED.value:
            return str(row["business_name"]), table
    return table.replace("_", " "), table


def contradicts(row: Row, names: Iterable[str]) -> bool:
    """The draft calls the column a measure, or its name never mentions the table its values come from. The
    description doesn't count: "the flight number in the airline schedule" is still no airline."""
    said = str(row.get("business_name") or "")
    return row.get("semantic_type") in MEASURES or not any(shares_a_word(n, said) for n in names)


def follow_links(store: StateStore, asset_ids: list[str] | None = None) -> int:
    """Replace the guesses the links contradict, and put a guess back when its link is gone. Returns how many
    drafts changed."""
    found = targets(store)
    wanted = {a.lower() for a in asset_ids} if asset_ids else None
    done = 0
    from gaia.services.second_opinion import untouched

    for row in store.select("gaia_column_meanings", {"is_current": True, "status": list(WAITING)}):
        asset, col = str(row["asset_id"]), str(row["column_name"])
        to = found.get((asset.lower(), col.lower()), [])
        if wanted is not None and asset.lower() not in wanted:
            continue
        if len(to) != 1 and row.get("proposed_by") == BY:
            done += _give_back(store, row) if untouched(row) else _say_gone(store, row)
            continue
        if len(to) != 1:
            continue  # values that are in two other tables don't say which one is meant
        if not str(row.get("proposed_by") or "").startswith("ai:") or not untouched(row):
            continue
        asks = questions.parts(row)
        if not any(p.cause == questions.UNCLEAR for p in asks) or questions.answered(row):
            continue
        if str(row.get("data_type") or "").lower().startswith(DATES) or row.get("semantic_type") in DATES:
            continue  # two tables that cover the same days aren't about each other
        t = to[0]
        called, table = _name(store, t.asset)
        if not contradicts(row, (called, table)) or _refused(store, row):
            continue
        short = ".".join(t.asset.split(".")[-2:])
        same = sorted(
            c
            for (a, c), ts in found.items()
            if a == asset.lower() and c != col.lower() and any(x.asset == t.asset for x in ts)
        )
        also = f" {', '.join(same)} {'points' if len(same) == 1 else 'point'} there too." if same else ""
        guess = str(row.get("business_name") or "").strip()
        kept = [
            x
            for x in items.loads(row.get("evidence_json"), []) or []
            if x == questions.HIDDEN_NOTE or "not a real blank" in str(x)
        ]
        evidence = [_share(t, col, f"{short}.{t.column}")]
        if guess:
            evidence.append(FIRST_GUESS.format(guess=guess))
        new = {
            **row,
            "business_name": f"Link to {called}",
            "description": f"Says which row of {short} this row is about.{also}",
            "semantic_type": SemanticType.FOREIGN_KEY.value,
            "unit": None,
            "alternatives_json": "[]",
            # what the model asked was about its own guess: miles or kilometres?
            "question_for_owner": questions.without(row, questions.OWN),
            "evidence_json": items.dumps([*evidence, *kept]),
            "rationale": "Gaia compared the values with the other tables.",
            "proposed_by": BY,
            "proposed_at": items.now(),
        }
        done += _write(store, row, new, "propose:link")
    return done + _check_keys(store, wanted)


def _singular(text: str) -> str:
    return " ".join(
        w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words(text)
    )


def _profile(store: StateStore, asset: str, col: str) -> ColumnProfile | None:
    rows = store.select("gaia_profiles", {"asset_id": asset, "column_name": col})
    last = max(rows, key=lambda r: str(r.get("profiled_at") or ""), default=None)
    return ColumnProfile.model_validate(items.loads(last["profile_json"], {})) if last else None


def settle_questions(store: StateStore, asset_ids: list[str] | None = None) -> int:
    """Put what Gaia can say by now beside its open questions: what a column refers to once the values lead to one
    table, and values that are plain words. The question stays until a person answers it, however sure Gaia is by
    then: one that went away by itself left a draft nobody was asked about. A question an older version took back is
    asked again. Returns how many drafts changed."""
    from gaia.services.second_opinion import untouched

    found = targets(store)
    wanted = {a.lower() for a in asset_ids} if asset_ids else None
    done = 0
    for row in store.select("gaia_column_meanings", {"is_current": True, "status": list(WAITING)}):
        asset, col = str(row["asset_id"]), str(row["column_name"])
        if (wanted is not None and asset.lower() not in wanted) or not untouched(row):
            continue
        if not str(row.get("proposed_by") or "").startswith("ai:"):
            continue
        new = {**row, **(_dropped(store, row) or {})}
        lines = [str(x) for x in items.loads(new.get("evidence_json"), []) or []]
        asks = {p.cause: p.text for p in questions.parts(new)}
        to = found.get((asset.lower(), col.lower()), [])
        if len(to) == 1 and questions.asks_what_it_links_to(asks.get(questions.OWN, "")):
            t = to[0]
            # "Load ID" is about the table loads: one of them, or all of them
            said = {**row, "business_name": _singular(str(row.get("business_name") or ""))}
            says = _share(t, col, f"{'.'.join(t.asset.split('.')[-2:])}.{t.column}")
            if not any(_is_share(x) for x in lines) and not contradicts(
                said, [_singular(n) for n in _name(store, t.asset)]
            ):
                lines.insert(0, says)
        elif (
            questions.HIDDEN not in asks
            and questions.VALUES_SAY not in lines
            and questions.asks_what_values_mean(asks.get(questions.OWN, ""))
            and questions.values_say(_profile(store, asset, col))
        ):
            lines.append(questions.VALUES_SAY)
        new["evidence_json"] = items.dumps(lines)
        if new["question_for_owner"] == row.get("question_for_owner") and lines == [
            str(x) for x in items.loads(row.get("evidence_json"), []) or []
        ]:
            continue
        done += _write(store, row, new, "propose:settled")
    return done


def _dropped(store: StateStore, row: Row) -> Row | None:
    """The question of this draft that a job took away without an answer, and whom it was for. Only where the
    draft is the same one: one drafted anew asks what it needs to."""
    if str(row.get("question_for_owner") or "").strip() or int(row.get("version") or 1) < 2:
        return None
    if questions.answered(row):
        return None
    was = max(
        (
            h
            for h in items.history(store, "column_meaning", str(row["meaning_id"]))
            if int(h["version"]) < int(row["version"])
        ),
        key=lambda h: int(h["version"]),
        default=None,
    )
    if (
        was is None
        or was.get("status") not in WAITING
        or not str(was.get("question_for_owner") or "").strip()
        or any(str(was.get(k) or "") != str(row.get(k) or "") for k in ("proposed_by", "proposed_at"))
    ):
        return None
    fields = ("question_for_owner", "evidence_json", "status", "assigned_role", "assigned_to")
    return {k: was.get(k) for k in fields}


def _check_keys(store: StateStore, wanted: set[str] | None) -> int:
    """A guess for a table's own key that is about another table: "Route ID" for the key of airlines. The key
    says what one row is, so the two can't both be right. The guess stays, and says what speaks against it."""
    if not store.table_exists("gaia_table_keys"):
        return 0
    own = {}
    for k in store.select("gaia_table_keys", {"is_current": True, "kind": "primary"}):
        cols = items.loads(k.get("columns_json"), []) or []
        if len(cols) == 1 and k.get("status") not in (Status.REJECTED.value, Status.RETIRED.value):
            own[(str(k["asset_id"]).lower(), str(cols[0]).lower())] = str(k["asset_id"])
    if wanted is not None:
        own = {k: v for k, v in own.items() if k[0] in wanted}
    if not own:
        return 0
    tables = [str(r["asset_id"]) for r in store.select("gaia_assets", {"in_scope": True})]
    from gaia.services.second_opinion import untouched

    done = 0
    for row in store.select("gaia_column_meanings", {"is_current": True, "status": list(WAITING)}):
        asset = own.get((str(row["asset_id"]).lower(), str(row["column_name"]).lower()))
        said = str(row.get("business_name") or "")
        if not asset or not said or not str(row.get("proposed_by") or "").startswith("ai:"):
            continue
        if not untouched(row) or not any(p.cause == questions.UNCLEAR for p in questions.parts(row)):
            continue
        if any(shares_a_word(n, said) for n in _name(store, asset)):
            continue
        schema = asset.rsplit(".", 1)[0].lower() + "."
        other = next(
            (
                t
                for t in tables
                if t.lower() != asset.lower()
                and t.lower().startswith(schema)
                and shares_a_word(t.rsplit(".", 1)[-1], said)
            ),
            None,
        )
        if other is None:
            continue
        here, there = (".".join(t.split(".")[-2:]) for t in (asset, other))
        line = f"{CHECK}each value stands for one row of {here}, but the guess is about {there}"
        evidence = items.loads(row.get("evidence_json"), []) or []
        if line in evidence:
            continue
        done += _write(store, row, {**row, "evidence_json": items.dumps([*evidence, line])}, "propose:check")
    return done


def _write(store: StateStore, row: Row, new: Row, action: str) -> bool:
    """Save a draft unless someone got there first: a person may have decided on it, or answered its question,
    since the drafts were read. What a person did is never written over."""
    now = items.get_current(store, "column_meaning", str(row["meaning_id"]))
    same = (
        "version",
        "status",
        "proposed_by",
        "question_for_owner",
        "evidence_json",
        "reviewer",
        "review_note",
    )
    if now is None or any(now.get(f) != row.get(f) for f in same):
        return False
    items.add_version(
        store, "column_meaning", row, new, actor=BY, actor_type=ActorType.SERVICE, action=action
    )
    return True


def _is_share(line: str) -> bool:
    return bool(_SHARE.match(line))


def shown_by(row: Row) -> str:
    """How sure the link is that a draft rests on ("Every value in _c3 is in air.airports._c0"), or ""."""
    if row.get("proposed_by") != BY:
        return ""
    return next((str(x) for x in items.loads(row.get("evidence_json"), []) or [] if _is_share(str(x))), "")


def _give_back(store: StateStore, row: Row) -> bool:
    """Someone rejected the link, or the data stopped bearing it out: the guess before it stands again. The
    answers people gave since then stay given."""
    before = [
        h
        for h in items.history(store, "column_meaning", str(row["meaning_id"]))
        if int(h["version"]) < int(row["version"]) and h.get("proposed_by") != BY
    ]
    if not before:
        return False
    old = max(before, key=lambda h: int(h["version"]))
    fields = ("business_name", "description", "semantic_type", "unit", "alternatives_json", "rationale",
              "proposed_by")  # fmt: skip
    asked = {p.cause: p.text for p in questions.parts(row)}
    own = next((p.text for p in questions.parts(old) if p.cause == questions.OWN), None)
    lines = [str(x) for x in items.loads(old.get("evidence_json"), []) or []]
    lines += [x for x in questions.answered(row).values() if x not in lines]
    new = {
        **row,
        **{f: old.get(f) for f in fields},
        "question_for_owner": questions.compose(
            own,
            unclear=asked.get(questions.UNCLEAR),
            blank=asked.get(questions.BLANK),
            hidden=questions.HIDDEN in asked,
        ),
        "evidence_json": items.dumps(lines),
        "proposed_at": items.now(),
    }
    return _write(store, row, new, "propose:unlink")


def _say_gone(store: StateStore, row: Row) -> bool:
    """The link is gone, but a person has been at this draft, so its words aren't Gaia's to change."""
    lines = [str(x) for x in items.loads(row.get("evidence_json"), []) or []]
    if not any(_is_share(x) for x in lines):
        return False
    lines = [GONE if _is_share(x) else x for x in lines]
    return _write(store, row, {**row, "evidence_json": items.dumps(lines)}, "propose:unlink")


def _refused(store: StateStore, row: Row) -> bool:
    """A person already said that this column is no such link."""
    past = items.history(store, "column_meaning", str(row["meaning_id"]))
    return any(h.get("proposed_by") == BY and h.get("status") == Status.REJECTED.value for h in past)


def _share(t: Target, col: str, there: str) -> str:
    if not t.rows:  # stored as another type: matched on a sample, and never counted row by row
        return f"The values of {col} are in {there}"
    if t.matched == t.rows:
        return f"Every value in {col} is in {there}"
    p = 100 * t.matched / t.rows
    return f"{min(p, 99.9):.1f}% of the rows with a value in {col} match {there}"
