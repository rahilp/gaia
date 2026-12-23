"""Gaia's questions about columns, asked once for the columns they are about (D-217).

Above the list on Meanings and To review: each question says why Gaia asks, shows the columns with Gaia's guess
and what it saw, and takes an answer for all of them or for the ones a person picks. An answer is saved when it is
given, so a person can stop anywhere: the page opens on the next open question, for them and for anyone else.
"""

from __future__ import annotations

import html
import zlib
from typing import Any

import streamlit as st

from gaia.domain import questions as q
from gaia.ui import screens as ui
from gaia.ui.model import AppModel

e = html.escape
WHY = {
    q.UNCLEAR: (
        "Gaia can't read these column names, and nothing else says what the columns hold. What it wrote for each "
        "one is a guess."
    ),
    q.HIDDEN: (
        "Personal data is anything about a person: a name, an address, a birth date, a note someone wrote. "
        "Gaia can't tell here, so it hides the values from everyone, and from the AI, until someone answers."
    ),
    q.BLANK: (
        "Some rows hold {values} as text. That can mean nothing was filled in. It can also be a real value, the "
        "way NA is the country code of Namibia."
    ),
}
PICK = {
    q.UNCLEAR: "Which guesses are right?",
    q.HIDDEN: "Which ones is your answer for?",
    q.BLANK: "Which ones is your answer for?",
}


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
    them = f"{f.column} in these {len(f.rows)} tables" if f.column else f"these {len(f.rows)} columns"
    does = {
        q.UNCLEAR: f"Your answer lets {them} get a meaning people can trust.",
        q.HIDDEN: f"Your answer decides whether the values of {them} may be shown and used.",
        q.BLANK: f"Your answer says how many rows of {them} are really filled in.",
    }[f.cause]
    if used:
        whats = list(used)
        cols = list(dict.fromkeys(c for v in used.values() for c in v))
        named = ", ".join(cols[:4]) + (" and others" if len(cols) > 4 else "")
        verb = "uses" if len(whats) == 1 else "use"
        does += f" Asked first, because {' and '.join(whats)} {verb} {named}."
    return does


def _ref(r: Any) -> str:
    return f"{r['asset_id']}.{r['column_name']}"


def _seen(m: AppModel, f: q.Family) -> dict[str, str]:
    """What Gaia saw in each column, by table and column, for a person who never opened the table. Nothing of a
    column whose values are hidden, not even their shape."""
    out: dict[str, str] = {}
    for asset in dict.fromkeys(str(r["asset_id"]) for r in f.rows):
        rows = [r for r in f.rows if str(r["asset_id"]) == asset]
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
                text = "Not shown"
            elif col in hidden or seen is None or col.lower() not in seen:
                text = '<span class="gaia-chip">Hidden</span>'
            else:
                text = e(", ".join(seen[col.lower()])) or "No values"
            out[_ref(r)] = text
    return out


def _table(m: AppModel, f: q.Family) -> str:
    seen = _seen(m, f)
    head = (
        f'<div class="row3 qhead"><div>{"Table" if f.column else "Column"}</div><div>Gaia’s guess</div>'
        "<div>What Gaia saw</div></div>"
    )
    body = []
    for r in f.rows:
        guess = f"<b>{e(str(r.get('business_name') or ''))}</b>" if r.get("business_name") else ""
        if f.cause == q.UNCLEAR:
            guess += f'<span class="txt">{e(str(r.get("description") or ""))}</span>'
            own = next((p.text for p in q.parts(r) if p.cause == q.OWN), "")
            if own:
                guess += f'<span class="txt"><i>Gaia also asks: {e(own)}</i></span>'
        used = m.rests_on(r)
        other = m.values_in(r)
        says = f"Its values are in {ui._short(other)}" if other else f"Used by {used}" if used else ""
        chip = f' <span class="gaia-chip mid">{e(says)}</span>' if says else ""
        if _held(f, r):
            chip += f' <span class="gaia-chip">{e(q.FIRST)}</span>'
        body.append(
            f'<div class="row3 qrow"><div><span class="mono">{e(_label(f, r))}</span>{chip}</div>'
            f"<div>{guess}</div><div class='txt'>{seen[_ref(r)]}</div></div>"
        )
    return head + "".join(body)


def _said(key: str, text: str, decided: list[tuple[str, int]], undo: bool) -> None:
    """Say what the answer did on the next draw; approvals can be undone from the same strip (D-177)."""
    ui._remember(key, text, [("column_meaning", i, v) for i, v in decided] if undo else [])
    ui._run().clear()
    st.rerun()


def _family(m: AppModel, f: q.Family, key: str, first: bool, passed: bool) -> None:
    label = title(f) + ("  ·  You said you don’t know" if passed else "")
    with st.expander(label, expanded=first, icon=":material/help:"):
        why = WHY[f.cause].format(values=e(f.detail))
        st.markdown(
            f'<div class="gaia-meta">{why} {e(_unblocks(m, f))}</div>{_table(m, f)}',
            unsafe_allow_html=True,
        )
        ids = {_label(f, r): str(r["meaning_id"]) for r in f.rows if not _held(f, r)}
        everyone = [str(r["meaning_id"]) for r in f.rows]
        if len(ids) < len(everyone):
            st.markdown(
                f'<div class="gaia-meta">{len(everyone) - len(ids):,} of these can’t be marked right yet. Gaia '
                "hides their values, and approving a guess would show them. Answer the question about personal "
                "data first.</div>",
                unsafe_allow_html=True,
            )
        k = f"{key}_q_{zlib.crc32(f.key.encode()):08x}"
        picked = st.multiselect(
            PICK[f.cause],
            list(ids),
            default=list(ids) if f.cause == q.BLANK else [],
            key=f"{k}_cols",
            placeholder="Pick the tables" if f.column else "Pick the columns",
            help="Your answer is saved for the ones you pick. The others stay open.",
        )
        chosen = [ids[c] for c in picked]
        with st.container(horizontal=True, key=f"decide2_{k}"):
            _answers(m, key, k, f, chosen, list(ids.values()))
            rest = chosen or everyone
            if st.button("I don’t know", key=f"{k}_dk", type="tertiary"):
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
                people = m.reviewers()
                who = st.selectbox(
                    "Who knows this?",
                    people,
                    index=None,
                    key=f"{k}_who",
                    accept_new_options=True,
                    placeholder="A person or group",
                    help="They need access to this app.",
                )
                if st.button("Send", key=f"{k}_send", type="primary", disabled=not who):
                    out = ui._guard(m.pass_on, rest, str(who))
                    if out is not None:
                        _said(key, out.say(f"Asked {who} about"), [], False)


def _answers(m: AppModel, key: str, k: str, f: q.Family, chosen: list[str], every: list[str]) -> None:
    none = not chosen
    if f.cause == q.UNCLEAR:
        if st.button("These guesses are right", key=f"{k}_ok", type="primary", disabled=none):
            out = ui._guard(m.confirm_guesses, chosen)
            if out is not None:
                _said(key, out.say("Approved Gaia’s guess for"), out.done, True)
        with st.popover("I have a list of what they mean"):
            text = st.text_area(
                "Paste it here, one column on each line",
                key=f"{k}_dict",
                height=160,
                placeholder="mdvis: visits to a doctor\nlfam: family size, as a logarithm",
                help="The column name first, then what it means. Columns the list doesn't name stay open.",
            )
            if st.button("Use my list", key=f"{k}_usedict", type="primary", disabled=not text.strip()):
                out = ui._guard(m.use_dictionary, every, text)
                if out is not None:
                    said = out.say("Saved your meaning for")
                    if out.unread:
                        said += f" {out.unread:,} lines named none of these columns."
                    _said(key, said, out.done, True)
        return
    if f.cause == q.HIDDEN:
        choices = [("Not personal", q.NOT_PERSONAL, "Marked as not personal:"),
                   ("Personal", q.PERSONAL, "Marked as personal:")]  # fmt: skip
    else:
        choices = [(f"{f.detail} means no value", q.NO_VALUE, "Saved “no value” for"),
                   ("It is a real value", q.REAL_VALUE, "Saved “a real value” for")]  # fmt: skip
    for n, (word, choice, did) in enumerate(choices):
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
    with st.container(key=f"panel_rows_asked_{key}"):
        with st.container(
            key=f"panelhead_asked_{key}",
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
        ):
            n = asked.count
            lead = (
                "Every question is answered"
                if done == total
                else f"Gaia has {n:,} question{'' if n == 1 else 's'} for you"
                if n
                else "No question is waiting for you"
            )
            left = " What you leave open stays a draft, and the other columns go on without it." if n else ""
            st.markdown(
                f'<div class="panel-title">{lead}</div>'
                f'<div class="panel-sub">Answered for {done:,} of {total:,} columns. Each answer is saved as you '
                f"give it, so you can stop and come back.{left}</div>",
                unsafe_allow_html=True,
                width="content",
            )
            if asked.covered and st.button(
                "Group them again" if one_by_one else "Show them one by one",
                key=f"{key}_qtoggle",
                type="tertiary",
            ):
                st.session_state[f"{key}_qlist"] = not one_by_one
                st.rerun()
        st.progress(done / total)
        me = m.actor.name
        from gaia.services.questions import didnt_know

        for i, f in enumerate(asked.families):
            _family(m, f, key, i == 0, all(didnt_know(r, me) for r in f.rows))
        _given(m, key, in_focus)
        if asked.single and asked.families:
            with st.container(key=f"prow_{key}_single"):
                k = len(asked.single)
                st.markdown(
                    f'<div class="gaia-meta">{k:,} more question{"" if k == 1 else "s"} about one column each '
                    "are in the list below.</div>",
                    unsafe_allow_html=True,
                )
    if one_by_one:
        return rows
    covered = {str(r.get("meaning_id")) for r in asked.covered}
    return [
        r
        for r in rows
        if not (r.get("item_type") == "column_meaning" and str(r.get("meaning_id")) in covered)
    ]
