"""What a drafted text states and the data, or time, contradicts. The text goes in the catalog and stays there, so it
holds no date of the last load, nothing about Gaia's own work, and nothing the counts of a column speak against.

Pure: no store access. The caller passes the column's profile and says what the checks find."""

from __future__ import annotations

import re

from gaia.domain.assets import ColumnProfile
from gaia.domain.unfamiliar import words

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE = rf"(?:\d{{4}}-\d\d-\d\d|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}|\d{{1,2}}\.?\s+{_MONTH}\s+\d{{4}}|{_MONTH}\s+\d{{4}})"
_FRESH = re.compile(
    rf"\b{_DATE}\b"
    r"|\b(?:not|n[o’']t|never)\s+(?:been\s+)?(?:refreshed|updated|loaded)\b"
    r"|\blast\s+(?:refreshed|updated|loaded|load|refresh|update)\s+(?:on|in|was|is|since|at)\b"
    r"|\b(?:as of|up to)\s+(?:today|now|the last (?:load|run|check))\b",
    re.I,
)
_WORK = re.compile(
    r"\b(?:columns?|definitions?|meanings?|descriptions?|names?)\b[^.]*\b(?:still|are|is)\b[^.]*\bdrafts?\b"
    r"|\bdraft[- ](?:status|meanings?|definitions?|columns?|names?)\b"
    r"|\b(?:meanings?|definitions?|descriptions?)\b[^.]*\b(?:not (?:yet )?approved|await\w*|pending|wait\w* for)\b"
    r"|\bgaia(?:'s|’s)?\s+(?:draft\w*|approv\w*|review\w*|meanings?)",
    re.I,
)


def _cut(text: str, wrong: re.Pattern[str]) -> str:
    """``text`` without the parts of a sentence, or the whole sentences, that ``wrong`` finds."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if not wrong.search(sentence):
            out.append(sentence)
            continue
        end = sentence[-1] if sentence[-1:] in ".!?" else ""
        # a comma inside "Dec 25, 2025" ends no part
        parts = re.split(
            r"(?<!\d),\s+|(?<=\d),\s+(?!\d{4}\b)|;\s+|\s+(?=\()|\s+(?=but\b)", sentence.removesuffix(end)
        )
        if wrong.search(parts[0]) or len(parts[0].split()) < 3:
            continue
        kept = [p for p in parts if not wrong.search(p)]
        out.append(re.sub(r",\s+(\(|but\b)", r" \1", ", ".join(kept)) + end)
    return " ".join(out).strip()


def without_today(text: str, about: str = "") -> str:
    """The text without when the data was last loaded, and without what is still a draft in Gaia. ``about``: names and
    meanings of the table; when those speak of drafts themselves, the word is about the data and stays."""
    out = _cut(text, _FRESH)
    if not re.search(r"(?<![a-z])(?:draft|gaia)", about, re.I):
        out = _cut(out, _WORK)
    return out or text


_PART = re.compile(
    r"\b(?:share|fraction|proportion|ratio|usage|utili[sz]ation|use|part|portion)\b[^.;]{0,60}?"
    r"\b(?:of|over|to|against|versus|divided by|compared (?:to|with)|relative to)\b[^.;]{0,40}?"
    r"\b(?:capacity|total|available|availability|maximum|whole|all|possible|limit)\b",
    re.I,
)
PART_NOTE = (
    "The draft says it is a part of a whole, but the values go up to {top}, which is neither a part of 1 nor of 100. "
    "Check what it counts"
)


def part_against(description: str, p: ColumnProfile) -> str | None:
    """A share of a whole whose values go above the whole: a rate per day described as "usage over capacity"."""
    if not _PART.search(description) or p.data_type.lower().startswith(("string", "varchar", "char")):
        return None
    try:
        top = float(p.max_value) if p.max_value is not None and not p.values_masked else 0.0
    except ValueError:
        return None
    # up to 3: far too small for percentages, too large for a part of 1
    return PART_NOTE.format(top=f"{top:g}") if 1.05 < top <= 3 or top > 105 else None


_PERIODS = {
    "hour": ("hour", "hr", "hourly"),
    "day": ("day", "daily"),
    "week": ("week", "weekly", "wk"),
    "month": ("month", "monthly", "mth", "mo"),
    "quarter": ("quarter", "quarterly", "qtr"),
    "year": ("year", "yearly", "annual", "annually", "yr"),
}
_PER = re.compile(r"\b(?:per|each|every)\s+(hour|day|week|month|quarter|year)\b", re.I)
PERIOD_NOTE = "Nothing in the name, a comment or a query says that it is per {period}: that part is a guess"


def period_guessed(description: str, known: str) -> str | None:
    """A number "per month" where nothing Gaia read says over which time. ``known``: the name, comments, queries and
    approved meanings of the column."""
    if re.search(r"\bdivided by\b", description, re.I):  # it says how it is worked out, so it isn't a slip
        return None
    said = {m[1].lower() for m in _PER.finditer(description)}
    seen = set(words(known)) | {w.rstrip("s") for w in words(known)}
    for period in sorted(said):
        if not seen & set(_PERIODS[period]):
            return PERIOD_NOTE.format(period=period)
    return None


_ONE_OF_A_KIND = re.compile(r"\bunique(?:ly)?\b|\bidentif(?:y|ies|ied|ying|ier)\b", re.I)
_SAYS_SO = re.compile(
    r"\b(?:repeats?|shared?|not unique|isn[’']t unique|more than one|several|to identify)\b", re.I
)
REPEATS_NOTE = "The draft says it identifies one thing in each row, but it has {kinds:,} different values in {rows:,} rows"


def identity_against(description: str, p: ColumnProfile, table: str, semantic_type: str) -> str | None:
    """A column that is said to identify the rows' own thing, and whose values come back. The number of a customer on
    an order may repeat: it identifies the customer, in another table."""
    said = _ONE_OF_A_KIND.search(description)
    rows = p.row_count - p.null_count
    if (
        not said
        or _SAYS_SO.search(description)
        or not rows
        or p.distinct_count >= rows
        or semantic_type == "foreign_key"
    ):
        return None
    thing = (words(table.split(".")[-1]) or [""])[-1].rstrip("s")  # customer_addresses holds addresses
    own = thing in {w.rstrip("s") for w in words(p.column_name)}
    if not own and p.unique_ratio < (0.5 if "unique" in said[0].lower() else 0.95):
        return None
    return REPEATS_NOTE.format(kinds=p.distinct_count, rows=rows)


_VAGUE = re.compile(
    r"\b(?:allowed|allowable|acceptable|accepted|agreed|configured|defined|certain|given|set|specified|permitted)\s+"
    r"(?:\w+\s+)?(?:window|threshold|limit|range|tolerance|period|margin|time)\b",
    re.I,
)
VAGUE_QUESTION = "What exactly is the {limit}? The description should say it."


def vague_limit(description: str) -> str | None:
    """ "Within the allowed window": the limit a description speaks of and doesn't give."""
    m = _VAGUE.search(description)
    return m[0].lower() if m and not re.search(r"\d", description) else None


def exact_limit(top: float, above: float | None) -> int | None:
    """The whole minutes that separate the rows at or under ``top`` from those at or over ``above``, when the data
    draws the line sharply: 120 for 119 and 121. None when it could be many numbers."""
    if above is None or not top < above or top <= 0:
        return None
    lo, hi = int(-(-top // 1)), above
    for step in (60, 30, 15, 5, 1):
        n = -(-lo // step) * step
        if n < hi:
            return n if hi - top <= max(5.0, 0.1 * n) else None
    return None
