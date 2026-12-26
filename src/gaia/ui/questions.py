"""Gaia's questions about columns, asked once for the columns they are about (D-217).

Above the list on Meanings and To review: each question says why Gaia asks, shows the columns with Gaia's guess
and what it saw, and takes an answer for all of them or for the ones a person picks. An answer is saved when it is
given, so a person can stop anywhere: the page opens on the next open question, for them and for anyone else.
"""

from __future__ import annotations

import html
import inspect
import re
import zlib
from collections.abc import Sequence
from typing import Any

import streamlit as st

from gaia.domain import questions as q
from gaia.domain.unfamiliar import CHECK, shares_a_word
from gaia.services.link_meanings import FIRST_GUESS, shown_by
from gaia.ui import asks, need
from gaia.ui import screens as ui
from gaia.ui.layout import bring_into_view
from gaia.ui.model import AppModel


def e(text: Any) -> str:
    """Text inside HTML. On one line: a blank line would end the HTML, and what follows would be read as
    Markdown, so a model's description could put a link or a picture on the page."""
    return html.escape(" ".join(str(text).split()))


# What each question tells a person who never heard of it: what is wrong, what to do, and what the answer changes.
PROBLEM = {
    q.UNCLEAR: (
        "Gaia can't read these column names, and no comment, query or approved meaning says what the columns hold. "
        "So the meaning shown for each one is a guess."
    ),
    q.HIDDEN: (
        "Gaia can't tell whether {these} about a person. To be safe, it hides the values from everyone, and from "
        "the AI, until someone who knows the data says."
    ),
    q.BLANK: (
        "Some rows hold {values} as text. That can mean nothing was filled in. It can also be a real value, the "
        "way NA is the country code of Namibia."
    ),
}
DO = {
    q.UNCLEAR: (
        "Compare each guess with the values next to it. Choose <b>Approve</b> if it is right, <b>Edit</b> to write "
        "what the column really holds, or <b>Reject</b> if it is wrong and you don't know the right one. A rejected "
        "column is left without a meaning."
    ),
    q.HIDDEN: (
        "For each {one}, choose <b>Personal</b> if it holds anything about a person, such as a name, an address, "
        "a birth date, a number that stands for them or a note about them. Choose <b>Not personal</b> if it doesn't."
    ),
    q.BLANK: (
        "For each {one}, choose <b>No value</b> if {values} means nothing was filled in, or <b>Real value</b> if it "
        "stands for something."
    ),
}
# What a column is used for, in words that need no database knowledge.
USES = {
    "a key": "tell the rows of a table apart",
    "a link": "connect tables",
    "a mapping": "fill a new table",
}
CHIPS = {"a key": "Tells the rows apart", "a link": "Connects tables", "a mapping": "Fills a new table"}
PICK = {
    q.UNCLEAR: "Which guesses are right?",
    q.HIDDEN: "Which ones is your answer for?",
    q.BLANK: "Which ones is your answer for?",
}


ALONE = "alone"  # the detail of the box that holds the questions about one column each
ROWS = 25  # columns drawn at a time: a wide table can have hundreds in one question
ACTIONS = 236  # the width of a row's buttons, so they line up under each other


def _fold(label: str, first: bool, k: str) -> tuple[Any, bool]:
    """An expander, and whether it is open. Where this Streamlit can say so, a page of closed questions draws none
    of their buttons. Its title counts the columns left, so it is a new expander after each answer: it opens as
    the one before it was. The first question opens by itself."""
    if "on_change" not in inspect.signature(st.expander).parameters:
        return st.expander(label, expanded=first, icon=":material/help:"), True
    ss = st.session_state
    was_label, was_first, start, is_open = ss.get(f"{k}_fold") or ("", False, first, first)
    if (label, first) != (was_label, was_first):
        start = True if first and not was_first else is_open
    fold = st.expander(
        label, expanded=start, icon=":material/help:", key=f"{k}_open_{zlib.crc32(label.encode()):08x}_{first}",
        on_change="rerun",
    )  # fmt: skip
    ss[f"{k}_fold"] = (label, first, start, bool(fold.open))
    return fold, bool(fold.open)


def title(f: q.Family) -> str:
    n, table = len(f.rows), ui._short(f.asset_id)
    if f.column:  # one column, in several tables of a schema
        table = f.asset_id.rsplit(".", 1)[-1]
        if f.cause == q.HIDDEN:
            return f"Is {f.column} personal data? It is in {n} tables of {table}."
        return f"Does {f.detail} mean “no value” in {f.column}? It is in {n} tables of {table}."
    if f.cause == q.UNCLEAR:
        return f"What do {n} column names in {table} mean?"
    if f.cause == q.HIDDEN:
        return f"Are {n} columns in {table} personal data?"
    return f"Does {f.detail} mean “no value” in {n} columns of {table}?"


def _label(f: q.Family, r: Any) -> str:
    """What a person picks: the column, or the table when the question is about one column in several."""
    if f.detail == ALONE:
        return f"{r['column_name']} in {ui._short(r.get('asset_id'))}"
    return ui._short(r.get("asset_id")) if f.column else str(r["column_name"])


def _held(f: q.Family, r: Any) -> bool:
    """A guess that can't be marked right yet: whether the column is personal is still open, and approving it
    would show its values."""
    return f.cause == q.UNCLEAR and any(p.cause == q.HIDDEN for p in q.parts(r))


def _unblocks(m: AppModel, f: q.Family) -> str:
    used: dict[str, list[str]] = {}
    for r in f.rows:
        if what := m.rests_on(r):
            used.setdefault(what, []).append(str(r["column_name"]))
    does = {
        q.UNCLEAR: "Approved meanings are what everyone sees, and what the AI uses to build KPIs, mappings and "
        "checks. A wrong one leads to wrong numbers.",
        q.HIDDEN: "Personal values stay hidden. Values that aren't personal can be shown and used once Gaia reads "
        "the table again.",
        q.BLANK: "It decides whether these rows count as filled in or as empty.",
    }[f.cause]
    if used:
        whats = list(used)
        cols = list(dict.fromkeys(c for v in used.values() for c in v))
        named = ", ".join(cols[:4]) + (" and others" if len(cols) > 4 else "")
        does += f" This one comes early because Gaia uses {named} to {' and to '.join(USES.get(w, w) for w in whats)}."
    return does


def _ref(r: Any) -> str:
    return f"{r['asset_id']}.{r['column_name']}"


def _seen(m: AppModel, drawn: tuple[Any, ...]) -> dict[str, str]:
    """What Gaia saw in each column, by table and column, for a person who never opened the table. Nothing of a
    column whose values are hidden, not even their shape."""
    out: dict[str, str] = {}
    for asset in dict.fromkeys(str(r["asset_id"]) for r in drawn):
        rows = [r for r in drawn if str(r["asset_id"]) == asset]
        hidden = {
            str(r["column_name"])
            for r in rows
            if any(p.cause == q.HIDDEN for p in q.parts(r)) or q.HIDDEN_NOTE in q._evidence(r)
        }
        try:
            seen = m.seen_values(asset, [c for r in rows if (c := str(r["column_name"])) not in hidden])
        except Exception:  # the columns and guesses are enough to answer
            seen = None
        for r in rows:
            col = str(r["column_name"])
            if col not in hidden and seen is None:
                text = "Hidden for your role"
            elif col in hidden or seen is None or col.lower() not in seen:
                text = '<span class="gaia-chip">Hidden</span>'
            else:
                text = e(", ".join(seen[col.lower()])) or "No values"
            out[_ref(r)] = text
    return out


def _cells(m: AppModel, f: q.Family, r: Any, seen: str, whole: q.Family) -> str:
    guess = f"<b>{e(str(r.get('business_name') or ''))}</b>" if r.get("business_name") else ""
    alone = whole.detail == ALONE
    other = m.values_in(r)
    if (
        alone and f.cause != q.UNCLEAR
    ):  # what this one asks is said beside it: the box holds several questions
        ask = "Is this personal data?" if f.cause == q.HIDDEN else f"Does {f.detail} mean “no value” here?"
        guess += f'<span class="txt">{e(str(r.get("description") or ""))}</span><span class="txt"><b>{e(ask)}</b></span>'
    own = next((p.text for p in q.parts(r) if p.cause == q.OWN), "") if f.cause == q.UNCLEAR else ""
    if own and alone:  # the question itself comes first, then what Gaia recommends and what it has to go on
        guess = f'<b>{e(own)}</b><span class="txt">Gaia recommends: <b>{e(str(r.get("business_name") or "no name"))}</b></span>'
    if f.cause == q.UNCLEAR:
        if r.get("confidence") is not None and not _held(f, r):
            guess += f'<span class="txt">Gaia is {e(ui._conf_word(r["confidence"])[0])}</span>'
        guess += f'<span class="txt">{e(str(r.get("description") or ""))}</span>'
        if r.get("unit"):
            guess += f'<span class="txt">Unit: {e(str(r["unit"]))}</span>'
        for line in q._evidence(r):
            if line.startswith(CHECK):  # the values speak against the guess
                guess += f'<span class="txt"><b>{e(line)}.</b></span>'
        if how := shown_by(r):
            guess += (
                f'<span class="txt">{e(how)}. Approve it if these columns are about the same thing, or choose Edit '
                "to say it more exactly.</span>"
            )
        first = FIRST_GUESS.split("{", 1)[0]
        for line in q._evidence(r):
            if line.startswith(first):  # the link between the tables spoke against it (D-221)
                guess += f'<span class="txt"><i>{e(line)}.</i></span>'
        if lacks := _lacks(r, seen):
            open_ = codes_unsaid(seen, str(r.get("description") or ""))
            # a row that asks something else first has other buttons, and Answer comes after that
            maybe = "; ".join(f"{c} = {w}" for c, w in q.code_guesses(r).items() if c in open_)
            press = ""
            if f.cause == q.UNCLEAR and not _held(f, r):
                press = (
                    f' Choose <b class="in">Answer</b> to {"correct and approve" if maybe else "write"} it.'
                )
            guess += (
                f'<span class="txt">From the letters alone, Gaia would say {e(maybe)}.{press}</span>'
                if maybe
                else f'<span class="txt">This guess {e(lacks)}.{press}</span>'
            )
        if own and not alone:
            guess += f'<span class="txt"><i>Gaia also asks: {e(own)}</i></span>'
    if f.cause != q.UNCLEAR or _held(f, r):  # its buttons ask the personal question first
        guess += _recommended(q.HIDDEN if f.cause == q.UNCLEAR else f.cause, f.detail, r, seen)
    if alone:
        guess += f'<span class="txt"><i>{e(_why_asked(f.cause, own, other))}</i></span>'
    if f.cause == q.BLANK:
        many = next((x for x in q._evidence(r) if ", not a real blank" in x), "")
        if many:  # "8,255 of 336,776 rows hold NA"
            guess += f'<span class="txt">{e(many.split(", not a real blank", 1)[0])}</span>'
    used = m.rests_on(r)
    says = f"Its values are in {ui._short(other)}" if other else CHIPS.get(used, "") if used else ""
    chip = f' <span class="gaia-chip mid">{e(says)}</span>' if says else ""
    if _held(f, r):
        chip += f' <span class="gaia-chip">{e(q.FIRST)}</span>'
    guess += asks.passed_on(r, m.actor.name)
    return (
        f'<div class="row3 qrow"><div><span class="mono">{e(_label(whole, r))}</span>{chip}</div>'
        f"<div>{guess}</div><div class='txt'>{seen}</div></div>"
    )


def _recommended(cause: str, detail: str, r: Any, seen: str) -> str:
    """What Gaia would answer to a question with two answers, and why (HTML). It never answers by itself."""
    if cause == q.HIDDEN:
        name = str(r.get("business_name") or r["column_name"])
        what, why = (
            ("Personal", "it may say something about a person, and hiding it is the safe choice")
            if q.likely_personal(r)
            else ("Not personal", f"“{name}” reads as something about a thing, not about a person")
        )
    else:
        blank = {x.strip("'\"“”‘’ ") for x in detail.split(",")}
        shown = [html.unescape(v).strip() for v in seen.split(", ") if v.strip() and "<" not in v]
        rest = [v for v in shown if v not in blank]
        size = {len(x) for x in blank}
        # NA among AL and US is one more code, NA among names or numbers is a gap
        codes = len(rest) > 1 and all(_CODE.fullmatch(v) and v.isalpha() and len(v) in size for v in rest)
        what, why = (
            ("Real value", "the other values are codes of the same length, so this can be one of them")
            if codes
            else ("No value", "people usually write this where nothing was filled in")
        )
    return f'<span class="txt">Gaia recommends: <b>{e(what)}</b>, because {e(why)}.</span>'


def _why_asked(cause: str, own: str, other: str) -> str:
    """Why this question needs a person, for the ones that stand alone: a group says it above its columns."""
    if cause == q.HIDDEN:
        return "Gaia asks because the name and the values don't settle it. Until someone answers, the values stay hidden."
    if cause == q.BLANK:
        return "Gaia asks because this text can also be a real value, and it decides which rows count as filled in."
    if own and other and q.asks_what_it_links_to(own):
        return (
            f"Gaia found the answer after it wrote this question: the values are in {ui._short(other)}. "
            "It only needs your approval."
        )
    if own:
        return "Gaia asks because no comment, query or approved meaning confirms its answer."
    return (
        "Gaia asks because only the column's name and its values back this meaning. No comment, query or approved "
        "meaning confirms it."
    )


def _lacks(r: Any, seen: str) -> str:
    """What a guess leaves unanswered, in one line; "" when it answers. Such a guess isn't approved by the first
    click (D-262)."""
    said = str(r.get("description") or "")
    out = []
    if says_nothing(said, str(r["column_name"]), str(r.get("business_name") or "")):
        out.append("only repeats the name")
    if codes := codes_unsaid(seen, said):
        out.append(f"doesn’t say what {_and(codes)} {'means' if len(codes) == 1 else 'mean'}")
    return " and ".join(out)


def _and(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


_CODE = re.compile(r"(?=.*[A-Z0-9])[A-Z0-9_-]{1,4}")


def codes_unsaid(seen: str, description: str) -> list[str]:
    """The short codes among the values shown whose meaning the guess doesn't say. "Coded value for customer status"
    approved as it is tells nobody what A or F means (D-258). Numbers alone aren't taken for codes."""
    values = [html.unescape(v).strip() for v in seen.split(", ") if v.strip() and "<" not in v]
    if len(values) < 2 or not all(_CODE.fullmatch(v) for v in values) or all(v.isdigit() for v in values):
        return []
    said = {w.strip("'\"“”‘’") for w in re.split(r"[\s,;:=()/.]+", description)}
    return [v for v in values if v not in said]


_FILLER = set(
    [
        "a",
        "an",
        "and",
        "of",
        "the",
        "for",
        "is",
        "are",
        "in",
        "on",
        "to",
        "or",
        "this",
        "that",
        "each",
        "it",
        "its",
        "coded",
        "code",
        "value",
        "values",
        "column",
        "field",
    ]
)
_FILLER |= {
    "holds",
    "contains",
    "stores",
    "category",
    "flag",
    "indicator",
    "whether",
    "name",
    "number",
    "date",
}


def says_nothing(description: str, column: str, name: str) -> bool:
    """Whether a description is only the column's name again: "Coded value for company code" (D-262)."""

    def words(text: str) -> set[str]:
        return set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()))

    return not words(description) - words(column) - words(name) - _FILLER


def _choices(cause: str, detail: str) -> list[tuple[str, str, str]]:
    """(the button, the answer, what is said when it is saved) for a question with two answers."""
    if cause == q.HIDDEN:
        return [("Not personal", q.NOT_PERSONAL, "Marked as not personal:"),
                ("Personal", q.PERSONAL, "Marked as personal:")]  # fmt: skip
    return [(f"{detail} means no value", q.NO_VALUE, "Saved “no value” for"),
            ("It is a real value", q.REAL_VALUE, "Saved “a real value” for")]  # fmt: skip


SHORT = {q.NO_VALUE: "No value", q.REAL_VALUE: "Real value"}


def _singles(m: AppModel, rows: Sequence[Any], key: str, first: bool) -> None:
    """The questions about one column each, answered here like the others: when one of two columns is answered, the
    other one stays in this box instead of moving to the drafts further down (D-256)."""
    n = len(rows)
    label = "1 question about one column" if n == 1 else f"{n:,} questions about one column each"
    k = f"{key}_q_alone"
    fold, is_open = _fold(label, first, k)
    if not is_open:
        return
    with fold:
        st.markdown(
            '<div class="gaia-meta">Compare each guess with the values next to it. Approve it if it is right. '
            "If it isn’t, press the button next to it to write what the column really holds. "
            "<b>Reject</b> leaves the column without a meaning.</div>",
            unsafe_allow_html=True,
        )
        _list(m, q.Family("", q.UNCLEAR, ALONE, tuple(rows)), key, k)


def _one(f: q.Family, r: Any) -> q.Family:
    """The question a row of the single ones asks first, so it gets that question's buttons."""
    if f.detail != ALONE:
        return f
    ps = q.parts(r)
    p = next((p for c in (q.HIDDEN, q.BLANK) for p in ps if p.cause == c), None)
    return q.Family(f.asset_id, p.cause, p.detail, (r,)) if p else f


def _list(m: AppModel, f: q.Family, key: str, k: str) -> None:
    """The columns, each with its own decision."""
    shown = int(st.session_state.get(f"{k}_n", ROWS))
    seen = _seen(m, f.rows[:shown])  # who saw what is written down, so only what is drawn
    with st.container(key=f"qline_head_{k}", horizontal=True):
        st.markdown(
            f'<div class="row3 qhead"><div>{"Table" if f.column else "Column"}</div><div>Gaia’s guess</div>'
            "<div>Values Gaia saw</div></div>",
            unsafe_allow_html=True,
        )
    for r in f.rows[:shown]:
        _line(m, f, r, seen[_ref(r)], key, k)
    left = len(f.rows) - shown
    if left > 0 and st.button(f"Show {min(left, ROWS):,} more of {left:,}", key=f"{k}_more", type="tertiary"):
        st.session_state[f"{k}_n"] = shown + ROWS
        st.rerun()


def _line(m: AppModel, f: q.Family, r: Any, seen: str, key: str, k: str) -> None:
    ss, iid = st.session_state, str(r["meaning_id"])
    # The version is part of the keys: a click on a draft that changed since it was drawn does nothing.
    rk = f"{k}_{zlib.crc32(iid.encode()):08x}_{r['version']}"
    name = _label(f, r)
    plain = ui.md_plain(name)
    whole, f = f, _one(f, r)
    doing = ss.get(f"{k}_act") or ("", "")

    def act(what: str) -> None:
        ss[f"{k}_act"] = (iid, what) if what else ("", "")

    def answer(cause: str, choice: str, did: str) -> None:
        out = ui._guard(m.answer_question, [iid], cause, choice)
        if out is None:
            return
        if out.kept:
            st.error(f"{name} stayed open: {next(iter(out.kept.values()))}.")
            return
        _said(key, f"{did} {name}. You can take it back under “Answers given” below.", [], False)

    with st.container(key=f"qline_{rk}", horizontal=True):
        st.markdown(_cells(m, f, r, seen, whole), unsafe_allow_html=True)
        with st.container(key=f"qacts_{rk}", horizontal=True, width=ACTIONS):
            if f.cause != q.UNCLEAR or _held(f, r):
                cause = q.HIDDEN if f.cause == q.UNCLEAR else f.cause
                for word, choice, did in _choices(cause, f.detail):
                    if st.button(SHORT.get(choice, word), key=f"{rk}_{choice}", help=f"{word}: {plain}"):
                        answer(cause, choice, did)
            else:
                empty = bool(_lacks(r, seen))
                if empty:
                    st.button(
                        "Answer",
                        key=f"{rk}_edit",
                        on_click=act,
                        args=("edit",),
                        help=f"Say what {plain} holds",
                    )
                if st.button(
                    "Approve anyway" if empty else "Approve",
                    key=f"{rk}_ok",
                    type="tertiary" if empty else "secondary",
                    help=f"Approve this meaning for {plain}",
                ) and ui._guard(m.approve, "column_meaning", iid):
                    _said(key, f"Approved: {name}.", [(iid, int(r["version"]))], True)
                if not empty:
                    st.button("Edit", key=f"{rk}_edit", on_click=act, args=("edit",), help=f"Edit {plain}")
                st.button("Reject", key=f"{rk}_no", on_click=act, args=("reject",), help=f"Reject {plain}")
            if m.can_pass_on("column_meaning", r):
                st.button(
                    "Ask someone else",
                    key=f"{rk}_ask",
                    on_click=act,
                    args=("ask",),
                    type="tertiary",
                    help=plain,
                )
    if doing == (iid, "edit") and f.cause == q.UNCLEAR and not _held(f, r):
        codes = codes_unsaid(seen, str(r.get("description") or ""))
        _edit(m, r, name, key, rk, act, codes)
    elif doing == (iid, "reject") and f.cause == q.UNCLEAR and not _held(f, r):
        _reject(m, r, name, key, rk, act, "Answer" if _lacks(r, seen) else "Edit")
    elif doing == (iid, "ask"):
        with st.container(key=f"qform_{rk}"):
            who, ask, send = ui.ask_form(m, f"{rk}_ask", [str(r["asset_id"])], "")
            st.button("Cancel", key=f"{rk}_cancel", type="tertiary", on_click=act, args=("",))
            fn = m.reassign if r.get("status") == "needs_owner" else m.send_to_owner
            if send and ui._guard(fn, "column_meaning", iid, who, ask or None) is not None:
                act("")
                _said(key, f"Sent to {who}: {name}. It waits for them now.", [], False)


def _not_said(means: Sequence[tuple[str, str]], description: str) -> list[str]:
    """The codes left blank that the description doesn't explain either."""
    said = {w.strip("'\"“”‘’") for w in re.split(r"[\s,;:=()/.]+", description)}
    return [c for c, word in means if not word and c not in said]


def _edit(m: AppModel, r: Any, name: str, key: str, rk: str, act: Any, codes: Sequence[str] = ()) -> None:
    v = r["version"]
    old = {x: str(r.get(x) or "") for x in ("business_name", "description", "unit")}
    # what was typed is kept for when they come back (D-258)
    yours = ui._yours("column_meaning", r["meaning_id"], v)
    boxes = [f"{rk}_{x}_{v}" for x in ("bn", "ds", "un", *(f"code_{c}" for c in codes))]
    told_blank = f"{rk}_blank_{v}"

    def close() -> None:
        ui._start_again(*boxes, told_blank)
        act("")

    with st.container(key=f"qform_{rk}"):
        new = {
            "business_name": ui._typed_in(
                st.text_input,
                "What is this column called?",
                yours.get("business_name", old["business_name"]),
                key=f"{rk}_bn_{v}",
            ),
            "description": ui._typed_in(
                st.text_area,
                "What does it hold?",
                yours.get("description", old["description"]),
                key=f"{rk}_ds_{v}",
                height=90,
                max_chars=1000,
            ),
            "unit": old["unit"],
        }
        if old["unit"]:
            new["unit"] = ui._typed_in(
                st.text_input,
                "Unit (leave empty if it has none)",
                yours.get("unit", old["unit"]),
                key=f"{rk}_un_{v}",
            )
        new = {x: str(y).strip() for x, y in new.items()}
        maybe = {c: w for c, w in q.code_guesses(r).items() if c in codes}
        if maybe:
            st.markdown(
                '<div class="gaia-meta">Gaia filled in what the codes may mean, from their letters alone. '
                "Correct them, or empty the ones you don’t know.</div>",
                unsafe_allow_html=True,
            )
        means = [
            (
                c,
                ui._typed_in(
                    st.text_input,
                    f"What does {c} mean?",
                    "" if yours else maybe.get(c, ""),  # the person's own words say it already
                    key=f"{rk}_code_{c}_{v}",
                    max_chars=120,
                ).strip(),
            )
            for c in codes
        ]
        if told := "; ".join(f"{c} = {said}" for c, said in means if said):
            new["description"] = f"{new['description'].rstrip('. ')}. {told}."
        with st.container(horizontal=True, key=f"small_{rk}_edit"):
            save = need.button(
                "Save and approve",
                key=f"{rk}_save",
                type="primary",
                needs=bool(new["business_name"] and new["description"]),
                say="Give it a name and say what it holds.",
            )
            st.button("Cancel", key=f"{rk}_cancel", type="tertiary", on_click=close)
        if (
            save
            and (blank := _not_said(means, new["description"]))
            and st.session_state.get(told_blank) != "|".join(blank)
        ):
            st.session_state[told_blank] = "|".join(blank)
            st.warning(
                f"You left out what {_and(blank)} {'means' if len(blank) == 1 else 'mean'}. Write it above, or press "
                "Save and approve again to go on without it.",
                icon=":material/edit:",
            )
            save = False
        if save:
            edits: dict[str, Any] = {x: y or None for x, y in new.items() if y != old[x].strip()}
            if not m.values_in(r) and not shares_a_word(old["business_name"], new["business_name"]):
                edits["semantic_type"] = (
                    "other"  # another thing altogether: the kind that was guessed goes too
                )
            if ui._guard(m.approve, "column_meaning", str(r["meaning_id"]), edits=edits or None):
                close()
                said = "Approved with your changes" if edits else "Approved"
                _said(key, f"{said}: {name}.", [(str(r["meaning_id"]), int(v))], True)


def _reject(m: AppModel, r: Any, name: str, key: str, rk: str, act: Any, better: str) -> None:
    """``better``: the button on the same row for someone who knows what the column holds."""
    with st.container(key=f"qform_{rk}"):
        why = ui._typed_in(
            st.text_input,
            "Why is this guess wrong?",
            key=f"{rk}_why",
            help=f"The column is left without a meaning. If you know what it holds, press {better} instead.",
        )
        with st.container(horizontal=True, key=f"small_{rk}_reject"):
            go = need.button("Reject it", key=f"{rk}_reject", type="primary", needs=why)
            st.button("Cancel", key=f"{rk}_cancel", type="tertiary", on_click=act, args=("",))
        if go and ui._guard(m.reject, "column_meaning", str(r["meaning_id"]), why.strip()):
            act("")
            ui._remember_rejected(key, {**r, "item_type": "column_meaning", "item_id": r["meaning_id"]})
            st.session_state[f"{key}_undo"]["text"] = f"Rejected: {name}."
            ui._run().clear()
            st.rerun()


def _said(key: str, text: str, decided: list[tuple[str, int]], undo: bool) -> None:
    """Say what the answer did on the next draw; approvals can be undone from the same strip (D-177)."""
    ui._remember(key, text, [("column_meaning", i, v) for i, v in decided] if undo else [])
    st.session_state[f"{key}_told"] = True
    ui._run().clear()
    st.rerun()


def _in_place(families: Sequence[q.Family], passed: dict[str, bool], k: str) -> list[q.Family]:
    """The questions in the order this visit first showed them. What is asked first changes with every answer (a
    question a key no longer waits on is less urgent), and the one someone is halfway through would jump away.
    New ones come last, and so does one the person doesn't know: that they asked for."""
    order: list[str] = st.session_state.setdefault(k, [])
    order.extend(f.key for f in families if f.key not in order)
    return sorted(families, key=lambda f: (passed[f.key], order.index(f.key)))


def _family(m: AppModel, f: q.Family, key: str, first: bool, passed: bool) -> None:
    label = ui.md_plain(title(f)) + ("  ·  You said you don’t know" if passed else "")
    k = f"{key}_q_{zlib.crc32(f.key.encode()):08x}"
    fold, is_open = _fold(label, first, k)
    if not is_open:  # its rows are drawn when it is opened
        return
    with fold:
        said = {
            "values": e(f.detail),
            "one": "table" if f.column else "column",
            "these": f"{e(f.column)} says something" if f.column else "these columns say something",
        }
        st.markdown(
            '<dl class="qask">'
            f"<div><dt>The problem</dt><dd>{PROBLEM[f.cause].format(**said)}</dd></div>"
            f"<div><dt>Why it matters</dt><dd>{e(_unblocks(m, f))}</dd></div>"
            f"<div><dt>What to do</dt><dd>{DO[f.cause].format(**said)}</dd></div></dl>",
            unsafe_allow_html=True,
        )
        ids = {_label(f, r): str(r["meaning_id"]) for r in f.rows if not _held(f, r)}
        everyone = [str(r["meaning_id"]) for r in f.rows]
        if held := len(everyone) - len(ids):
            st.markdown(
                f'<div class="gaia-meta qheld">Gaia hides the values of {held:,} of these, because it can’t tell '
                "whether they are personal, and approving a guess would show them. For "
                f"{'that one' if held == 1 else 'those'}, choose <b>Personal</b> if it says anything about a "
                "person, or <b>Not personal</b>. Then you can approve, edit or reject the guess.</div>",
                unsafe_allow_html=True,
            )
        _list(m, f, key, k)
        picked: list[str] = []
        drawn = int(st.session_state.get(f"{k}_n", ROWS))
        if ids:
            st.markdown(
                '<div class="gaia-label qmany">Or answer for several at once</div>', unsafe_allow_html=True
            )
            picked = st.multiselect(
                PICK[f.cause],
                list(ids),
                # never one that isn't on the screen yet
                default=[_label(f, r) for r in f.rows[:drawn]] if f.cause == q.BLANK else [],
                key=f"{k}_cols",
                placeholder="Pick the tables" if f.column else "Pick the columns",
                help="Your answer is saved for the ones you pick. The others stay open.",
            )
        chosen = [ids[c] for c in picked]
        with st.container(horizontal=True, key=f"decide2_{k}"):
            if ids:
                _answers(m, key, k, f, chosen, list(ids.values()))
            rest = chosen or everyone
            everything = not chosen and len(everyone) > 1
            if st.button(
                "I don’t know any of these" if everything else "I don’t know", key=f"{k}_dk", type="tertiary"
            ):
                out = ui._guard(m.dont_know, rest)
                if out is not None:
                    _said(
                        key,
                        "Noted. It stays open, and an engineer can send it to someone who knows.",
                        [],
                        False,
                    )
            if not m.can_hand_on(f.rows):
                return
            with st.popover("Ask someone else", type="tertiary"):
                who, ask, send = ui.ask_form(m, k, [str(r["asset_id"]) for r in f.rows])
                if send and (out := ui._guard(m.pass_on, rest, who, ask or None)) is not None:
                    _said(key, out.say(f"Asked {who} about"), [], False)


def _answers(m: AppModel, key: str, k: str, f: q.Family, chosen: list[str], every: list[str]) -> None:
    none = not chosen
    if f.cause == q.UNCLEAR:
        now = ",".join(f"{r['meaning_id']}:{r['version']}" for r in f.rows if str(r["meaning_id"]) in chosen)
        # as for one row: a click on guesses that changed since they were drawn does nothing
        if st.button(
            "These guesses are right",
            key=f"{k}_ok_{zlib.crc32(now.encode()):08x}",
            type="primary",
            disabled=none,
        ):
            out = ui._guard(m.confirm_guesses, chosen)
            if out is not None:
                _said(key, out.say("Approved Gaia’s guess for"), out.done, True)
        with st.popover("I have a list of what they mean"):
            text = ui._typed_in(
                st.text_area,
                "Paste it here, one column on each line",
                key=f"{k}_dict",
                height=160,
                placeholder="mdvis: visits to a doctor\nlfam: family size, as a logarithm",
                help="The column name first, then what it means. Columns the list doesn't name stay open.",
            )
            if need.button(
                "Use my list",
                key=f"{k}_usedict",
                type="primary",
                needs=text,
                say="Type or paste something first.",
            ):
                out = ui._guard(m.use_dictionary, every, text)
                if out is not None:
                    said = out.say("Saved your meaning for")
                    if out.unread:
                        said += f" {out.unread:,} lines named none of these columns."
                    _said(key, said, out.done, True)
        return
    for n, (word, choice, did) in enumerate(_choices(f.cause, f.detail)):
        if st.button(
            word,
            key=f"{k}_a{n}",
            type="primary" if n == 0 and f.cause == q.BLANK else "secondary",
            disabled=none,
        ):
            out = ui._guard(m.answer_question, chosen, f.cause, choice)
            if out is not None:
                _said(key, out.say(did), [], False)


def _given(m: AppModel, key: str, in_focus: set[str] | None) -> None:
    """The answers on drafts that still wait, each with a way to take it back."""
    given = [] if m.read_only() else m.answers_given(in_focus)
    if not given:
        return
    with st.expander(f"Answers given ({len(given):,})", icon=":material/check_circle:"):
        st.markdown(
            '<div class="gaia-meta">These are saved. You can open a question again if an answer was wrong. '
            "A meaning you approved can be changed on the Meanings page.</div>",
            unsafe_allow_html=True,
        )
        for n, (r, cause, line) in enumerate(given[:50]):
            with st.container(
                horizontal=True, horizontal_alignment="distribute", key=f"prow_{key}_given_{n}"
            ):
                st.markdown(
                    f'<span class="mono">{e(str(r["column_name"]))} · {e(ui._short(r.get("asset_id")))}</span>'
                    f'<div class="gaia-meta">{e(line).replace("@", "&#64;")}</div>',
                    unsafe_allow_html=True,
                )
                if (
                    st.button("Ask again", key=f"{key}_again_{n}", type="tertiary")
                    and ui._guard(m.ask_again, str(r["meaning_id"]), cause) is not None
                ):
                    _said(key, f"The question about {r['column_name']} is open again.", [], False)


def panel(
    m: AppModel, rows: list[dict[str, Any]], key: str, in_focus: set[str] | None
) -> list[dict[str, Any]]:
    """Draw the questions and return the rows for the list below: the columns a question here covers are left
    out of it, unless the person wants them one by one."""
    asked = m.asked(rows)
    done, total = m.questions_progress(in_focus)
    if not total:
        return rows
    one_by_one = bool(st.session_state.get(f"{key}_qlist"))
    if st.session_state.pop(
        f"{key}_told", False
    ):  # the form that was answered is gone, so the page moved up and what the answer did is out of sight
        bring_into_view(f"okstrip_{key}")
    with st.container(key=f"panel_rows_asked_{key}"):
        with st.container(
            key=f"panelhead_asked_{key}",
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
        ):
            n = asked.count
            owed = 0 if n else sum(r.get("item_type") == "column_meaning" for r in rows)
            waits = (
                f". {owed:,} column meaning{' still waits' if owed == 1 else 's still wait'} for a decision below"
                if owed
                else ""
            )
            guesses = sum(
                r.get("item_type") == "column_meaning" and r["status"] != "needs_owner" and ui.a_guess(r)
                for r in rows
            )
            it = "one column meaning" if guesses == 1 else f"{guesses:,} column meanings"
            lead = (
                f"Gaia has {n:,} question{'' if n == 1 else 's'} for you about columns"
                if n
                else f"Gaia has no more questions, but it isn't sure about {it}{waits}"
                if guesses
                else f"Every question about your columns is answered{waits}"
                if done == total
                else f"Gaia has no more questions{waits}"
                if owed
                else "No question about a column is waiting for you"
            )
            asks = (
                "Gaia read your tables and needs you where the data alone doesn’t settle something. "
                if n
                else ""
            )
            left = (
                " Each answer is saved as you give it, so you can stop and come back. What you leave open stays a draft."
                if n
                else ""
            )
            if guesses:
                left += (
                    f" Gaia is less than {ui.GUESS:.0%} sure about {it} it doesn't ask about. Its best guess stands "
                    "in each draft below, for you to approve or change."
                )
            st.markdown(
                f'<div class="panel-title">{lead}</div>'
                f'<div class="panel-sub">{asks}Answered for {done:,} of {total:,} columns.{left}</div>',
                unsafe_allow_html=True,
                width="content",
            )
            grouped = one_by_one or any(len(f.rows) > 1 for f in asked.families)
            if (
                n
                and grouped
                and st.button(
                    "Group them again" if one_by_one else "Show them one by one",
                    key=f"{key}_qtoggle",
                    type="tertiary",
                )
            ):
                st.session_state[f"{key}_qlist"] = not one_by_one
                st.rerun()
        st.progress(done / total)
        me = m.actor.name
        from gaia.services.questions import didnt_know

        passed = {f.key: all(didnt_know(r, me) for r in f.rows) for f in asked.families}
        for i, f in enumerate(_in_place(asked.families, passed, f"{key}_order")):
            _family(m, f, key, i == 0, passed[f.key])
        if asked.single:
            _singles(m, asked.single, key, not asked.families)
        _given(m, key, in_focus)
    if one_by_one:
        return rows
    covered = {str(r.get("meaning_id")) for r in (*asked.covered, *asked.single)}
    return [
        r
        for r in rows
        if not (r.get("item_type") == "column_meaning" and str(r.get("meaning_id")) in covered)
    ]
