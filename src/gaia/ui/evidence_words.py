"""Why Gaia proposed something, in words for a person. What is stored keeps the exact figures, for the audit log and
for drafts from before; only what the page shows is put into words here."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

SAME_NAME, LIKE_NAME = 0.8, 0.4  # how much of two names has to agree to be said to match, or to look alike

KEPT_ASIDE = (
    "If the files get new columns later, Gaia keeps their values aside until someone approves adding them."
)


def _meaning(m: re.Match[str]) -> str:
    if m[2] == "no meaning yet":
        return f"The source column is “{m[1]}”. Nobody has approved what it means yet."
    return f"The source column holds “{m[1]}”."


def _name(m: re.Match[str]) -> str:
    n = float(m[1])
    if n >= SAME_NAME:
        return "Its name fits the new column's name or description."
    if n >= LIKE_NAME:
        return "Its name fits the new column's name or description only in part."
    return "Its name differs from the new column's name."


def _rank(m: re.Match[str]) -> str:
    at, of = int(m[1]), int(m[2])
    if of == 1:
        return "It is the only source column that came close."
    if at == 1:
        return f"It fits best of the {of} closest source columns."
    return f"By name and type alone, {at - 1} of the {of} closest source columns {'fits' if at == 2 else 'fit'} better."


def _sample(m: re.Match[str]) -> str:
    n, empty = int(m[1].replace(",", "")), float(m[2])
    cast = " Gaia converts it to the new column's type." if m[3] else ""
    if n == 1:  # a count over all rows gives one
        return f"Gaia tried it on your data, and {'the answer was empty' if empty else 'it works'}.{cast}"
    if not n:
        return "Gaia tried it, but there were no rows to try it on." + cast
    if empty >= 100:
        said = "it was empty in all of them"
    elif empty:
        said = f"it was empty in {m[2]}% of them"
    # one decimal: below 0.05% it says 0.0, which is no row only in a small sample
    elif n < 2000:
        said = "it was filled in all of them"
    else:
        said = "it was filled in nearly all of them"
    return f"Gaia tried it on {n:,} rows, and {said}.{cast}"


def person(who: str) -> str:
    """A person as a name: the part of an address before the @. Groups and service names stay as they are."""
    name, at, _ = who.partition("@")
    if not at or not name:
        return who
    return " ".join(w[:1].upper() + w[1:] for w in re.split(r"[._+-]+", name) if w) or who


def _changed_by(m: re.Match[str]) -> str:
    who = m[1].strip()
    return "Databricks doesn't say who changed it." if who == "unknown" else f"{person(who)} changed it."


def _figure(x: str) -> str:
    try:
        return f"{float(x):,.2f}".rstrip("0").rstrip(".")
    except ValueError:
        return x


# What the reading of a table says about a column, which a quality rule rests on
_COUNTED: list[tuple[str, Any]] = [
    (
        r"profile: p0\.1 (\S+), p99\.9 (\S+)",
        lambda m: f"Nearly all values today are between {_figure(m[1])} and {_figure(m[2])}.",
    ),
    (
        r"Observed p0\.1 to p99\.9, widened by a margin\.",
        lambda m: (
            "Gaia took the range from today's values, without the few most unusual ones, and left some room on "
            "both sides."
        ),
    ),
    (r"profile: 0 nulls in ([\d,]+) rows", lambda m: f"It is filled in on all {m[1]} rows today."),
    (
        r"profile: ([\d,]+) distinct of ([\d,]+) non-null rows",
        lambda m: (
            f"All {m[1]} values are different today."
            if m[1] == m[2]
            else f"There are {m[1]} different values in {m[2]} rows today."
        ),
    ),
    (r"profile: ([\d,]+) distinct values", lambda m: f"The column holds {m[1]} different values today."),
    (r"profile: shape (.*) on ([\d.]+%) of values", lambda m: f"{m[2]} of today's values look like {m[1]}."),
    (
        r"No nulls today and the column is a key or date\.",
        lambda m: "It is a key or a date, and never blank today.",
    ),
    (
        r"Every value is distinct today and the column identifies a row\.",
        lambda m: "The column tells one row from another, and no value repeats today.",
    ),
    (r"Observed value set of a code\.", lambda m: "These are the values the column holds today."),
    (
        r"At least 99% of values share one shape\.",
        lambda m: "Nearly all of today's values are written the same way.",
    ),
    (
        r"Latest timestamp column; default cadence until load history says otherwise\.",
        lambda m: "Gaia doesn't know yet how often this table is loaded, so it starts with its usual limit.",
    ),
    (r"timestamp column: (.*)", lambda m: f"Gaia reads the time of the last load from {m[1]}."),
    (r"cadence: default \(no load history yet\)", lambda m: ""),
    (r"meaning: (.*) \((.*?)\)", lambda m: f"Gaia reads the column as “{m[1]}”."),
]

_WAS = {"name": "The name was", "statement": "The words were", "expression sql": "The SQL was"}
_FROM = {
    "existing code": "the code that was pasted",
    "workshop notes": "the words or notes someone gave it",
    "query history": "conditions that people's queries repeat",
}


def _drafted(m: re.Match[str]) -> str:
    return f"Gaia wrote this from {_FROM[m[1]]}."


def _blank(m: re.Match[str]) -> str:
    n = float(m[1])  # a share between 0 and 1
    return f"{100 * n if n <= 1 else n:.3g}% blank" if n else "no blanks"


# What an AI model calls things in its reasons, in words for a person. Only these terms change, the rest stays.
_TERMS: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(p, re.I), f)
    for p, f in [
        (r"\bdistinct[_ ]count equals (?:the )?row[_ ]count\b", "every row has its own value"),
        (r"\bdistinct[_ ]count(?: of|:| is)? ([\d,]*\d)(?: of [\d,]+ rows)?", r"\1 different values"),
        (r"\bdistinct[_ ]count\b", "number of different values"),
        (r"\bdistinct values\b", "different values"),
        (
            r"(?:,? (?:with |and )?|\b)unique[_ ]ratio(?: of|:| is)? ([\d.]*\d)",
            lambda m: (
                (", and " if m.start() else "")
                + f"{100 * min(1.0, float(m[1])):.0f}% of the rows have their own value"
            ),
        ),
        (r"\bnull_pct(?: of|:| is)? ([\d.]*\d)%?", _blank),
        (r"\b([\d.]*\d)% nulls?\b", lambda m: f"{float(m[1]):.3g}% blank" if float(m[1]) else "no blanks"),
        (r"^aliased as\b", "Called"),
        (r"\bno nulls?(?: values)?\b", "no blanks"),
        (r"\bnon[- ]null\b", "filled in"),
        (r"\bnulls\b", "blank"),
        (r"\bnullable false\b", "it can't be blank"),
        (r"\bknown meaning with same column name in\b", "the same column name has a meaning in"),
        (r"\bknown meaning from\b", "an approved meaning in"),
        (r"\blineage from\b", "it is made from"),
        (r"\bexisting[_ ]comment\b", "comment in the catalog"),
    ]
]


_WORDS: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(p, re.S), f)
    for p, f in [
        *_COUNTED,
        (r"source meaning: (.*) \((.*?)\)", _meaning),
        (r"name match ([\d.]+)(?:, description similarity [\d.]+)?", _name),
        (r"candidate score [\d.]+ \(rank (\d+) of (\d+)\)", _rank),
        (r"sample of ([\d,]+) rows: ([\d.]+)% null, type \S.*?( \(needs a cast\))?", _sample),
        (r"expression does not run: (.*)", lambda m: f"The formula doesn't run on your data: {m[1]}"),
        (
            r"repaired: the first expression, (.*), failed \((.*)\)",
            lambda m: f"Gaia's first formula, {m[1]}, didn't run ({m[2]}). Gaia wrote this one instead.",
        ),
        (r"model: (.*)", lambda m: m[1]),
        # how a pipeline gets its rows, as it was said before
        (
            r"(\d+) tables? from (\d+) approved mapping\(s\)",
            lambda m: (
                f"{m[1]} table{'' if m[1] == '1' else 's'}"
                + (f" from {m[2]} approved mapping{'' if m[2] == '1' else 's'}" if m[2] != "0" else "")
            ),
        ),
        (
            r"Already a Unity Catalog table: the staging view reads it directly\.",
            lambda m: "This table is already in your catalog, so the pipeline reads it directly.",
        ),
        (
            r"(\S+) files arrive in (.*): Auto Loader loads each new file once into the bronze table (.*)\.",
            lambda m: f"{m[1]} files arrive in {m[2]}. Each new file is loaded once, into the table {m[3]}.",
        ),
        (
            r"Landed by the gaia_landing pipeline from (.*); read here as a Unity Catalog table\.",
            lambda m: (
                f"Gaia's landing pipeline loads the files from {m[1]}. This pipeline reads the table they go to."
            ),
        ),
        (r"Columns the files add later go to _rescued_data until .*", lambda m: KEPT_ASIDE),
        # where a meaning came from, as it was said before
        (
            r"inherited from (\S+) \(1:1 lineage\)",
            lambda m: f"Taken from {m[1]}, which this column is made from.",
        ),
        (
            r"inherited from (\S+) \(same table in another environment\)",
            lambda m: f"Taken from {m[1]}, the same table in another environment.",
        ),
        (r"source status: \w+, version \d+", lambda m: "That meaning was approved."),
        (
            r"Deterministic match to an approved meaning; no model call\.?",
            lambda m: "An approved meaning says this already.",
        ),
        (
            r"drafted with the meanings of (\d+) columns?",
            lambda m: f"Gaia read the meanings of {m[1]} column{'' if m[1] == '1' else 's'} first.",
        ),
        (
            r"mapped from nothing via unmapped, mapping approved by .*",
            lambda m: "No source column fills this one.",
        ),
        (
            r"mapped from (\S+) via \w+ \(.*\), mapping approved by (.+)",
            lambda m: f"Filled from {m[1]}" + (f". {m[2]} approved that." if m[2] != "None" else "."),
        ),
        (r"edited by (\S+)", lambda m: f"{m[1]} changed this."),
        (r"changed from version \d+", lambda m: "This is a change of an approved rule."),
        (r"regenerated by (\S+)", lambda m: f"{m[1]} asked Gaia to write it again."),
        # a change made outside Gaia: its question is asked above the draft
        (r"Someone changed this (?:KPI in the metric view )?outside GAIA\b.*", lambda m: ""),
        (r"(?:platform value|in the metric view now): (['\"])(.*)\1", lambda m: f"In Databricks now: {m[2]}"),
        (r"(?:approved value|certified): (['\"])(.*)\1", lambda m: f"Approved in Gaia: {m[2]}"),
        (r"changed by: (.+)", _changed_by),
        (r"(\S+@\S+) wrote these words", lambda m: f"{person(m[1])} wrote these words"),
        (r"origin: typed", lambda m: "Someone typed this rule."),
        (r"drafted from (existing code|workshop notes|query history)", _drafted),
        (r"(name|statement|expression sql): '(.*)' -> '.*'", lambda m: f"{_WAS[m[1]]}: {m[2]}"),
    ]
]


SCORE = re.compile(
    r" ?\((?:\w+ )?score:? [\d.]+\)| with a score of [\d.]*\d"
)  # the model quotes Gaia's own ranking, which says nothing to a person


MATCH_SCORE = re.compile(
    r"\b(?:match(?:ing)?|candidate|similarity) scores?(?: of|:| is)? ?(?:\(\d?\.\d+\)|\d?\.\d+)", re.I
)


def said(line: Any) -> str:
    """One line of evidence in words. A line that already is stays as it is."""
    text = SCORE.sub("", " ".join(str(line or "").split()))
    for pattern, words in _WORDS:
        if m := pattern.fullmatch(text):
            return MATCH_SCORE.sub("match", str(words(m)))
    text = MATCH_SCORE.sub("match", text)
    for term, plain in _TERMS:
        text = term.sub(plain, text)
    return text


def note(text: Any) -> str:
    """The note of a decision. Gaia's own note on what follows from table code names that by its number."""
    m = re.fullmatch(r"follows map artifact \S+ v\d+ approved by (.+)", str(text or "").strip())
    return f"Follows the table code that {m[1]} approved." if m else str(text or "")


_ABOUT_TABLE = [
    (r"column", "what its columns mean"),
    (r"\bkeys?\b", "what tells its rows apart"),
    (r"row[_ ]count", "how many rows it has"),
    (r"upstream", "the tables it is made from"),
    (r"downstream", "the tables made from it"),
    (r"existing[_ ]comment", "its comment in the catalog"),
    (r"business[_ ]name|table[_ ]name|summary", "its name"),
    (r"schema", "the schema it is in"),
]


def table_lines(evidence: Iterable[Any]) -> list[str]:
    """The reasons for a table's description. The model lists the fields it was given ("upstream_tables list"), so
    those become one sentence on what Gaia looked at. Whole sentences stay."""
    looked: list[str] = []
    rest: list[str] = []
    for x in evidence:
        text = " ".join(str(x or "").split())
        what = next((w for p, w in _ABOUT_TABLE if re.search(p, text, re.I)), None)
        if re.search(r"no source system mentioned", text, re.I):
            continue
        if what is None or text.lower().startswith(
            ("quality note", "the rows ", "the table ", "regenerated")
        ):
            rest.append(text)
        elif what not in looked:
            looked.append(what)
    if looked:
        said_ = ", ".join(looked[:-1]) + (" and " if looked[1:] else "") + looked[-1]
        rest.append(f"Gaia wrote this from {said_}.")
    return lines(rest)


def _same(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().lower()


def lines(evidence: Iterable[Any], *shown: Any) -> list[str]:
    """The evidence in words, each thing once and nothing that the page says already (``shown``)."""
    seen = {_same(said(x)) for x in shown if x}
    out = []
    for x in evidence:
        words = said(x)
        if (key := _same(words)) and key not in seen:
            seen.add(key)
            out.append(words)
    return out


def by_gaia(row: Mapping[str, Any]) -> bool:
    """A KPI someone added whose formula Gaia wrote from their words."""
    return "Gaia wrote the formula" in str(row.get("evidence_json") or "")
