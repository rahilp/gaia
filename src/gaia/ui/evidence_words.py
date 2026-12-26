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
    if n == 1:  # a count over all rows gives one
        return "Gaia tried it on your data, and it works." + cast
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


_WORDS: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(p, re.S), f)
    for p, f in [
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


SCORE = re.compile(
    r" ?\((?:\w+ )?score:? [\d.]+\)| with a score of [\d.]*\d"
)  # the model quotes Gaia's own ranking, which says nothing to a person


def said(line: Any) -> str:
    """One line of evidence in words. A line that already is stays as it is."""
    text = SCORE.sub("", " ".join(str(line or "").split()))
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
