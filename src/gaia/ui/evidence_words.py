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
        return "Its name matches the new column's name."
    if n >= LIKE_NAME:
        return "Its name looks like the new column's name."
    return "Its name differs from the new column's name."


def _rank(m: re.Match[str]) -> str:
    at, of = int(m[1]), int(m[2])
    if of == 1:
        return "It is the only source column that came close."
    if at == 1:
        return f"It fits best of the {of} closest source columns."
    return f"By name and type alone it came {at} of the {of} closest source columns."


def _sample(m: re.Match[str]) -> str:
    n, empty = int(m[1].replace(",", "")), float(m[2])
    cast = " Gaia converts it to the new column's type." if m[3] else ""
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
    ]
]


def said(line: Any) -> str:
    """One line of evidence in words. A line that already is stays as it is."""
    text = " ".join(str(line or "").split())
    for pattern, words in _WORDS:
        if m := pattern.fullmatch(text):
            return str(words(m))
    return text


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
