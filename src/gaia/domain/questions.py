"""What Gaia asks about a column, and when one question covers several columns (D-217).

A draft with nothing behind it became a question (D-210, D-212, D-214), one for each column: 23 times "what does
this name mean?" about one table. Here the questions of a table that have the same cause are one question, which
a person answers once for the columns they choose. Each column keeps its own question until it is answered, so
nothing here decides what may be approved: this only says how the questions are shown.

A question is put together from parts and read back into them here, so the words and their reading can't drift
apart. Pure: no store access.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from gaia.domain.assets import ColumnProfile
from gaia.domain.unfamiliar import (
    EMPTY_WORDS,
    ID_WORDS,
    PERSON_WORDS,
    PLAIN_WORDS,
    reads_as_harmless,
    says_something,
    words,
)

HIDDEN, UNCLEAR, BLANK, OWN = "hidden", "unclear", "blank", "own"
# The causes one answer can settle for several columns. What the model asked in its own words isn't one: the
# answer to "which unit?" is a change to the draft, made on that column.
SHARED = (UNCLEAR, HIDDEN, BLANK)

HIDDEN_QUESTION = "Is this column personal data? Gaia can't tell, so it keeps the values hidden."
# What drafts written before D-217 ask. Read the same way, so a stored draft is asked and answered like a new one.
HIDDEN_QUESTION_BEFORE = (
    "Is this column personal data? Gaia can't tell, so it keeps the values hidden. If it isn't, approve this with "
    "personal data set to No."
)
_HIDDEN_ASKED = (HIDDEN_QUESTION_BEFORE, HIDDEN_QUESTION)
HIDDEN_NOTE = (
    "Gaia hid this column's values: it can't tell from the name or the data whether they are personal"
)
UNCLEAR_QUESTION = (
    "What does {column} hold? Gaia can't tell from its name, and no comment, query or approved meaning says. "
    "The draft is a guess."
)
UNCLEAR_NOTE = (
    "Nothing but the name and the numbers says what this column holds, and Gaia can't read the name"
)
BLANK_QUESTION = "Does {values} in {column} mean there is no value, or is it a real one?"
_BLANK = re.compile(r"Does (?P<values>.+?) in .+? mean there is no value, or is it a real one\?$", re.DOTALL)

# What a person can answer, and the line the column's evidence gets. {who} answered, {values} is the text asked about.
NO_VALUE, REAL_VALUE, NOT_PERSONAL, PERSONAL = "no_value", "real_value", "not_personal", "personal"
FIRST = "Say first whether it is personal data"  # why a guess can't be approved yet
ANSWERS: dict[str, dict[str, str]] = {
    BLANK: {
        NO_VALUE: "{who} said {values} means there is no value here",
        REAL_VALUE: "{who} said {values} is a real value here",
    },
    HIDDEN: {
        NOT_PERSONAL: "{who} said this isn't personal data",
        PERSONAL: "{who} said this is personal data",
    },
}


def _line(template: str) -> re.Pattern[str]:
    return re.compile(re.escape(template).replace(r"\{who\}", ".+?").replace(r"\{values\}", ".+?"))


_GIVEN = {(cause, choice): _line(t) for cause, said in ANSWERS.items() for choice, t in said.items()}


def answered(row: Mapping[str, Any]) -> dict[str, str]:
    """The answers people gave on this draft: cause -> the line that says who answered what, the latest one."""
    out: dict[str, str] = {}
    for line in _evidence(row):
        for (cause, _choice), pattern in _GIVEN.items():
            if pattern.fullmatch(line):
                out[cause] = line
    return out


def choice_of(line: str) -> str | None:
    return next((choice for (_c, choice), pattern in _GIVEN.items() if pattern.fullmatch(line)), None)


@dataclass(frozen=True)
class Part:
    cause: str
    text: str
    detail: str = ""  # blank: the values asked about, as the question shows them


def compose(
    own: str | None, *, unclear: str | None = None, blank: str | None = None, hidden: bool = False
) -> str | None:
    """One question from its parts, in the order ``parts`` reads them back. The model's own question stands in
    for "what does this name mean?": it asks about the same column in better words."""
    said = [(own or "").strip() or (unclear or ""), blank or "", HIDDEN_QUESTION if hidden else ""]
    return " ".join(x for x in said if x) or None


def asks_if_hidden(question: str | None) -> bool:
    """Whether a draft's question still asks if the column is personal data, in today's words or in the ones
    drafts were written with before. Gaia adds that question last, so only the end counts: the same words
    inside what a model asked are part of its own question."""
    return str(question or "").strip().endswith(_HIDDEN_ASKED)


def count(rows: Iterable[Mapping[str, Any]], needed: Iterable[tuple[str, str]] = ()) -> int:
    """How many questions these column meanings are for a person: one for each family, one for each column
    asked about alone. For the figures on Home and in the menu."""
    return ask(rows, needed).count


def parts(row: Mapping[str, Any]) -> list[Part]:
    """The open questions of one column meaning, by cause."""
    text = str(row.get("question_for_owner") or "").strip()
    if not text:
        return []
    out: list[Part] = []
    if asked := next((h for h in _HIDDEN_ASKED if text.endswith(h)), None):
        out.append(Part(HIDDEN, asked))
        text = text[: -len(asked)].rstrip()
    # the last one, if the model's own question happens to read the same way
    found = [m for m in re.finditer(r"Does ", text) if _BLANK.fullmatch(text[m.start() :])]
    if found:
        m = _BLANK.fullmatch(text[found[-1].start() :])
        assert m is not None
        out.append(Part(BLANK, m.group(0), m.group("values")))
        text = text[: found[-1].start()].rstrip()
    guess = UNCLEAR_QUESTION.format(column=row.get("column_name") or "")
    if text == guess or (text and UNCLEAR_NOTE in _evidence(row)):
        out.append(Part(UNCLEAR, guess))
        text = "" if text == guess else text
    if text:
        out.append(Part(OWN, text))
    return out[::-1]


CODES = "Gaia\u2019s guess at the codes, from their letters alone: "
MOST_CODES = 12


def code_note(guesses: Iterable[tuple[str, str]]) -> str:
    """One evidence line with what each code may stand for, so a person corrects a guess instead of starting from an
    empty box (D-268). "" when there is none."""
    kept = {
        v.strip(): " ".join(says.replace(";", ",").split())[:60]
        for v, says in guesses
        if re.fullmatch(r"(?=.*[A-Za-z])[A-Za-z0-9_-]{1,4}", v.strip()) and says.strip()
    }
    return CODES + "; ".join(f"{v} = {says}" for v, says in list(kept.items())[:MOST_CODES]) if kept else ""


def code_guesses(row: Mapping[str, Any]) -> dict[str, str]:
    """What ``code_note`` put on this row: code -> what it may mean."""
    line = next((x for x in _evidence(row) if x.startswith(CODES)), "")
    pairs = (x.partition(" = ") for x in line.removeprefix(CODES).split("; ") if line)
    return {v: says for v, _, says in pairs if says}


def _evidence(row: Mapping[str, Any]) -> list[str]:
    v = row.get("evidence_json")
    try:
        got = json.loads(v) if isinstance(v, str) and v else v
    except ValueError:
        return []
    return [str(x) for x in got] if isinstance(got, list) else []


def without(row: Mapping[str, Any], cause: str) -> str | None:
    """The column's question once the part for ``cause`` is answered."""
    left = [p for p in parts(row) if p.cause != cause]
    return compose(
        next((p.text for p in left if p.cause == OWN), None),
        unclear=next((p.text for p in left if p.cause == UNCLEAR), None),
        blank=next((p.text for p in left if p.cause == BLANK), None),
        hidden=any(p.cause == HIDDEN for p in left),
    )


# What a model asks although Gaia can work the answer out itself. Only a plain "what ...?" counts: a question that
# offers a choice ("a status or a flag?") is about something else.
_ASKS_LINK = re.compile(r"what\b[^.?]*\b(?:refer(?:s|ence|ences)?|points?|belongs?|links?)\b[^.?]*\?", re.I)
_ASKS_VALUES = re.compile(
    r"what\b[^.?]*\b(?:values?|codes?|they|these)\b[^.?]*\b(?:mean|represent|stand for|signify)\b[^.?]*\?",
    re.I,
)
VALUES_SAY = "The values are plain words that say what they mean"
MOST_WORDS = 12  # a column with more different values than this isn't a list of choices


def asks_what_it_links_to(own: str) -> bool:
    return bool(_ASKS_LINK.fullmatch(own.strip()))


def asks_what_values_mean(own: str) -> bool:
    return bool(_ASKS_VALUES.fullmatch(own.strip()))


def values_say(p: ColumnProfile | None) -> bool:
    """Whether every value of the column is made of plain words ("Active", "In transit"), so nobody has to explain
    them. Only when Gaia may look at them and has seen each one."""
    values = [str(x.value) for x in p.top_values if x.value is not None] if p and not p.sensitive else []
    if p is None or not 0 < p.distinct_count <= min(len(values), MOST_WORDS):
        return False
    seen = [words(v) for v in values]
    return all(w and all(x in PLAIN_WORDS for x in w) and any(len(x) >= 4 for x in w) for w in seen)


def likely_personal(row: Mapping[str, Any]) -> bool:
    """What Gaia recommends when it can't tell whether a column is personal: hidden, unless its draft reads as being
    about a thing. A wrong "not personal" shows values, a wrong "personal" only hides some."""
    if row.get("pii") not in (None, "", "none"):
        return True
    name = str(row.get("business_name") or "")
    return bool(set(words(name)) & (PERSON_WORDS | {"name", "names"})) or not reads_as_harmless(name)


_NUMBER_SHAPE = re.compile(r"[-+]?9+(?:[.,]9+)?%?")


def only_numbers_otherwise(p: ColumnProfile) -> bool:
    """Every value of the column that isn't one of its blank texts is a number. ``NA`` among delays in minutes
    can't be Namibia or a league, so nobody needs to be asked. Read from the shapes of the values, and only when
    those account for every row: a column Gaia saw part of settles nothing."""
    filled = p.row_count - p.null_count
    if not p.blank_text_count or filled <= 0 or sum(s.count for s in p.pattern_shapes) != filled:
        return False
    numbers = [s for s in p.pattern_shapes if _NUMBER_SHAPE.fullmatch(str(s.value or ""))]
    if not numbers or any(_NUMBER_SHAPE.fullmatch(re.sub(r"\d", "9", v)) for v in p.blank_texts):
        return False
    # No blank text looks like a number, so when the counts add up, what isn't a number is a blank text.
    return sum(s.count for s in numbers) + p.blank_text_count == filled


@dataclass(frozen=True)
class Family:
    """One question about several columns of one table."""

    asset_id: str  # the table; for one column in several tables, their schema
    cause: str
    detail: str
    rows: tuple[Mapping[str, Any], ...]
    needed: int = 0  # how many of them a key, a link or a mapping uses
    column: str = ""  # set when this is one column asked about in several tables

    @property
    def key(self) -> str:
        return f"{self.asset_id}|{self.cause}|{self.detail}|{self.column.lower()}"

    @property
    def tables(self) -> list[str]:
        return [str(r.get("asset_id") or "") for r in self.rows]

    @property
    def columns(self) -> list[str]:
        return [str(r.get("column_name") or "") for r in self.rows]


@dataclass(frozen=True)
class Asked:
    """The open questions as a person meets them: ``families`` first, then ``single`` columns whose question, or
    a part of it, is theirs alone. ``covered`` are the columns that only a family asks about."""

    families: tuple[Family, ...]
    single: tuple[Mapping[str, Any], ...]
    covered: tuple[Mapping[str, Any], ...]

    @property
    def count(self) -> int:
        return len(self.families) + len(self.single)


def _id(row: Mapping[str, Any]) -> str:
    return str(
        row.get("meaning_id") or row.get("item_id") or f"{row.get('asset_id')}.{row.get('column_name')}"
    )


# Names that say nothing by themselves: the same one in two tables is no sign of the same column.
_GENERIC = (
    EMPTY_WORDS
    | ID_WORDS
    | frozenset(
        [
            "name",
            "names",
            "code",
            "codes",
            "type",
            "types",
            "date",
            "dates",
            "time",
            "status",
            "state",
            "flag",
            "desc",
            "description",
            "note",
            "notes",
            "text",
            "number",
            "count",
            "amount",
            "total",
            "category",
            "group",
            "label",
            "title",
        ]
    )
)
# One column in several tables is asked once only where the answer is about the column, not about a draft.
# "What does H mean?" isn't: it is hits in one table and hits allowed in the next.
ACROSS = (HIDDEN, BLANK)
ORDER = (HIDDEN, UNCLEAR, BLANK)  # whether a draft may be shown at all comes before what it means


def generic(name: str) -> bool:
    w = words(name)
    return not w or all(x in _GENERIC or (len(x) == 1 and x.isascii()) for x in w)


def _kind(data_type: Any) -> str:
    """Types that can hold the same column: text with text, any number with any number."""
    t = re.split(r"[(<\s]", str(data_type or "").strip().lower(), maxsplit=1)[0]
    if t in ("string", "varchar", "char", "text"):
        return "text"
    if t in ("int", "integer", "bigint", "smallint", "tinyint", "long", "short", "byte", "decimal", "numeric", "double", "float"):  # fmt: skip
        return "number"
    return t


def ask(rows: Iterable[Mapping[str, Any]], needed: Iterable[tuple[str, str]] = ()) -> Asked:
    """Put the open questions of column meanings together. A family is two or more columns of one table that are
    asked the same thing; for a blank, also about the same text. Before that, a column that is asked whether it
    is personal, or what a blank text means, in several tables of one schema is one question that lists the
    tables: same name whatever the case, a type that fits, and a name that says something. ``needed``: (table,
    column) pairs in lower case that something already rests on. They come first, as do the families that have
    more of them."""
    used = set(needed)

    def wanted(r: Mapping[str, Any]) -> bool:
        return (str(r.get("asset_id") or "").lower(), str(r.get("column_name") or "").lower()) in used

    asked: list[tuple[Mapping[str, Any], list[Part]]] = [(r, mine) for r in rows if (mine := parts(r))]
    across: dict[tuple[str, str, str, str, str], list[Mapping[str, Any]]] = {}
    for r, mine in asked:
        table, name = str(r.get("asset_id") or ""), str(r.get("column_name") or "")
        if "." not in table or generic(name):
            continue
        for p in mine:
            if p.cause in ACROSS:
                key = (table.rsplit(".", 1)[0], p.cause, p.detail, name.lower(), _kind(r.get("data_type")))
                across.setdefault(key, []).append(r)
    families = [
        Family(
            schema,
            cause,
            detail,
            tuple(sorted(rs, key=lambda r: (not wanted(r), str(r.get("asset_id"))))),
            sum(map(wanted, rs)),
            str(rs[0].get("column_name") or ""),
        )
        for (schema, cause, detail, _name, _type), rs in across.items()
        if len({str(r.get("asset_id")) for r in rs}) > 1
    ]
    together = {(f.cause, f.detail, _id(r)) for f in families for r in f.rows}
    groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for r, mine in asked:
        for p in mine:
            if p.cause in SHARED and (p.cause, p.detail, _id(r)) not in together:
                groups.setdefault((str(r.get("asset_id") or ""), p.cause, p.detail), []).append(r)
    families += [
        Family(a, cause, detail, tuple(sorted(rs, key=lambda r: not wanted(r))), sum(map(wanted, rs)))
        for (a, cause, detail), rs in groups.items()
        if len(rs) > 1
    ]
    together = {(f.cause, f.detail, _id(r)) for f in families for r in f.rows}
    single: list[Mapping[str, Any]] = []
    covered: list[Mapping[str, Any]] = []
    for r, mine in asked:
        alone = [p for p in mine if (p.cause, p.detail, _id(r)) not in together]
        if (UNCLEAR, "", _id(r)) in together:  # the model's own words for the same question
            alone = [p for p in alone if p.cause != OWN]
        (single if alone else covered).append(r)
    families.sort(key=lambda f: (-f.needed, ORDER.index(f.cause), f.asset_id, f.detail, f.column))
    single.sort(key=lambda r: not wanted(r))
    return Asked(tuple(families), tuple(single), tuple(covered))


_SEPARATOR = re.compile(r"\s*(?:[:=|\t,;]|\s[-\u2013\u2014]\s|\s)\s*")


def read_dictionary(text: str, columns: Iterable[str]) -> tuple[dict[str, str], int]:
    """A pasted data dictionary -> what it says about each of ``columns``, and how many lines said nothing about
    them. One column a line: its name first, in any case, then ``:``, ``=``, a tab, a comma or a dash, then what
    it means. A line that names no column of the list is left out, never matched by guessing."""
    names = {c.lower(): c for c in columns}
    out: dict[str, str] = {}
    unread = 0
    for raw in str(text or "").splitlines():
        line = raw.strip().lstrip("-*\u2022|").strip()
        if not line:
            continue
        m = re.match(r"[`\"'\[]?(?P<name>[^`\"'\]\s:=|,;]+)[`\"'\]]?", line)
        col = names.get(m.group("name").lower()) if m else None
        rest = line[m.end() :] if m else ""
        sep = _SEPARATOR.match(rest)
        meaning = rest[sep.end() :].strip().strip("|\"'").strip() if sep and sep.end() else ""
        # "A few notes: ..." isn't about column a, nor "name of the file: ..." about column name
        bare = sep is not None and not sep.group().strip(" ")
        prose = bare and (len(col or "") <= 3 or ":" in meaning)
        if col is None or prose or col in out or not says_something(meaning):
            unread += 1
            continue
        out[col] = meaning[:1000]
    return out, unread


def short_name(meaning: str, limit: int = 60) -> str:
    """A name for a column from what a person wrote about it: their words up to the first full stop or bracket."""
    head = re.split(r"[.;(\[]|,\s", meaning.strip(), maxsplit=1)[0].strip() or meaning.strip()
    if len(head) > limit:
        head = head[:limit].rsplit(" ", 1)[0]
    return head[:1].upper() + head[1:]
