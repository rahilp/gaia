"""The table a person's sentence is about, and why Gaia thinks so.

Each word of the sentence counts for a table when one of its columns, or its own name, says it. A word that many
tables use says little, a word only one table uses says a lot. Of tables that fit nearly as well, Gaia
picks the best and names the others. Two that fit exactly as well it leaves to the person: a rule on the wrong table
is worse than a question.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.unfamiliar import words as name_words

CLEAR = 1.15  # how much better the best table must fit than the next one
_SAYS_LITTLE = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "all",
        "always",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "below",
        "between",
        "but",
        "by",
        "can",
        "cannot",
        "each",
        "every",
        "everything",
        "exactly",
        "fine",
        "for",
        "from",
        "given",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "isn",
        "it",
        "its",
        "least",
        "less",
        "many",
        "may",
        "more",
        "most",
        "must",
        "never",
        "no",
        "not",
        "of",
        "on",
        "once",
        "one",
        "only",
        "or",
        "other",
        "over",
        "same",
        "should",
        "some",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "under",
        "up",
        "was",
        "we",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "without",
        "yes",
        "column",
        "row",
        "table",
        "value",
    ]
)


@dataclass(frozen=True)
class Fit:
    table: str | None = None
    columns: list[str] = field(default_factory=list)  # what in it the sentence names, in people's words
    others: list[str] = field(
        default_factory=list
    )  # the tables that fit nearly as well as ``table``, or all that fit the same when there is no best one


def _stem(w: str) -> str:
    for end, put in (("ies", "y"), ("sses", "ss"), ("ches", "ch"), ("shes", "sh"), ("xes", "x")):
        if w.endswith(end) and len(w) > len(end) + 1:
            return w[: -len(end)] + put
    return w[:-1] if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3 else w


def _stems(text: str) -> set[str]:
    return {s for w in name_words(text) if w not in _SAYS_LITTLE and (s := _stem(w)) not in _SAYS_LITTLE}


def find(
    text: str, tables: Iterable[str], meanings: Iterable[Mapping[str, Any]], made: Collection[str] = ()
) -> Fit:
    """``meanings``: current column meanings. ``made``: tables Gaia built, which repeat the columns of the tables
    they came from; between two that fit as well, the one people load wins."""
    said, tables = _stems(text), list(tables)
    known = {t.lower(): t for t in tables}
    columns: dict[str, list[tuple[str, set[str]]]] = {}
    for c in meanings:
        if (at := str(c["asset_id"]).lower()) in known:
            label = str(c.get("business_name") or c["column_name"])
            columns.setdefault(at, []).append((label, _stems(f"{c['column_name']} {label}")))
    has = {
        at: _stems(t.rsplit(".", 1)[-1]).union(*(w for _, w in columns.get(at, []))) & said
        for at, t in known.items()
    }
    used = {w: sum(w in ws for ws in has.values()) for w in said}
    score = {
        at: sum(math.log(1 + len(tables) / used[w]) for w in ws)
        # a column the sentence names in full is worth more than its words here and there
        + sum(0.5 for _, w in columns.get(at, []) if len(w & said) > 1 and _stems(_) <= said)
        for at, ws in has.items()
        if ws
    }
    if not score:
        return Fit()

    def name_in(at: str) -> bool:
        """The sentence names the table itself: "every trip" is about the trips."""
        own = _stems(at.rsplit(".", 1)[-1])
        return bool(own) and own <= said

    top = max(score.values())
    near = [at for at, s in score.items() if s * CLEAR > top]
    built = {str(x).lower() for x in made}
    loaded = [at for at in near if at not in built and not at.rsplit(".", 1)[-1].startswith("_")]
    near = loaded or near
    near.sort(key=lambda at: (-score[at], not name_in(at), at))
    at, rest = near[0], [known[x] for x in near[1:]]
    if rest and (score[at], name_in(at)) == (score[near[1]], name_in(near[1])):
        return Fit(others=[known[x] for x in near])
    named = sorted(((len(w & said), label) for label, w in columns.get(at, []) if w & said), reverse=True)
    most = named[0][0] if named else 0
    return Fit(known[at], list(dict.fromkeys(label for n, label in named if n == most))[:3], rest)
