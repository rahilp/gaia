"""One spelling for values that mean the same, in Spark SQL and in any script.

Case, accents, full-width letters, other scripts' digits, punctuation and the order of words stop mattering.
No word list: nothing here knows a language. What differs after this is a real difference, and only a person
can say that two such values are the same thing.
"""

from __future__ import annotations

import unicodedata
from functools import cache

from gaia.services.sqlread import text_literal as lit

# Characters that no spelling rule in Unicode maps to a plain one, though people type them for each other.
_EXTRA = {"ı": "i", "ø": "o", "ł": "l", "đ": "d", "ħ": "h", "ŧ": "t", "ς": "σ", "ё": "е", "ى": "ي", "ی": "ي", "ک": "ك", "ة": "ه"}  # fmt: skip
_TWO = {"ß": "ss", "æ": "ae", "œ": "oe", "þ": "th"}
_RANGES = [(0xC0, 0x250), (0x370, 0x400), (0x620, 0x6FF), (0x1E00, 0x2000), (0xFF01, 0xFFA0)]
# Scripts written without spaces between words: a space in one system and none in the other means nothing.
_NO_SPACES = "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]"


@cache
def _tables() -> tuple[str, str]:
    out: dict[str, str] = {}
    chars = [c for lo, hi in _RANGES for c in range(lo, hi)]
    chars += [c for c in range(0x660, 0xFFFF) if unicodedata.category(chr(c)) == "Nd"]
    for code in chars:
        ch = chr(code)
        low = ch.lower()
        if low != ch and not (0xFF01 <= code < 0xFFA0):
            continue  # the text is in lower case already
        if unicodedata.category(ch) == "Nd":
            plain = str(unicodedata.digit(ch))
        else:
            base = unicodedata.normalize("NFKD", ch)
            plain = "".join(c for c in base if not unicodedata.combining(c)).lower()
        if len(plain) == 1 and plain != ch:
            out[ch] = plain
    out |= _EXTRA
    return "".join(out), "".join(out.values())


def fold(x: str) -> str:
    src, dst = _tables()
    # combining marks typed after a letter; the Arabic vowel signs and the stretching line
    x = f"regexp_replace(lower({x}), '[\u0300-\u036f\u064b-\u0652\u0640]', '')"
    x = f"translate({x}, {lit(src)}, {lit(dst)})"
    for a, b in _TWO.items():
        x = f"replace({x}, '{a}', '{b}')"
    return x


# The country calling codes (ITU-T E.164). No code is the start of another, so what follows is the national number.
_COUNTRY = "^(1|7|2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]|[0-9]{3})"
BOTH = "char(31)"  # between an identifier's comparable form and its exact spelling

_INITIALS = r"(?<![\\p{L}\\p{N}])(\\p{L})[.](?=\\p{L}(?![\\p{L}\\p{N}]))"
_WORDS = r"[^\\p{L}\\p{N}\\p{M}]+"


def as_text(x: str, data_type: str, kind: str) -> str:
    """One value as text. 42, 42.0 and 42.00 are one identifier, whatever type each system keeps it in."""
    t = data_type.strip().lower()
    if t.startswith(("float", "double", "real", "decimal", "numeric")):
        return (
            f"CASE WHEN {x} = floor({x}) AND abs({x}) < 1e18 THEN CAST(CAST({x} AS DECIMAL(38,0)) AS STRING) "
            # 42.10 and 42.1 are one number; a tiny double's exponent is left alone
            f"WHEN CAST({x} AS STRING) RLIKE '^-?[0-9]+[.][0-9]+$' "
            f"THEN regexp_replace(CAST({x} AS STRING), '0+$', '') ELSE CAST({x} AS STRING) END"
        )
    if t.startswith("timestamp") and kind == "date":
        return f"CAST(CAST({x} AS DATE) AS STRING)"
    return f"CAST({x} AS STRING)"


def normal(x: str, kind: str) -> str:
    """The SQL for the comparable form of text ``x``; blank when nothing comparable is left."""
    if kind == "email":
        v = f"trim({fold(x)})"
        return f"CASE WHEN {v} LIKE '%_@_%' THEN {v} END"
    if kind == "phone":  # the national number: 0049 30 1234567, +49 30 1234567 and 030 1234567 are one number
        digits = f"regexp_replace({fold(x)}, '[^0-9]', '')"
        abroad = f"regexp_replace(regexp_replace({digits}, '^00', ''), '{_COUNTRY}', '')"
        v = f"CASE WHEN {fold(x)} RLIKE '^[^0-9a-z]*([+]|00)' THEN {abroad} ELSE {digits} END"
        v = f"regexp_replace({v}, '^0+', '')"
        # 1 212 555 0100: the 1 in front is dialled, or is the country code without its plus sign
        return f"CASE WHEN length({v}) >= 6 THEN regexp_replace({v}, '^1(?=[0-9]{{10}}$)', '') END"
    if kind == "date":
        day = f"CASE WHEN {x} RLIKE '^\\\\s*[0-9]{{4}}-[0-9]{{1,2}}-[0-9]{{1,2}}' THEN {x} END"  # a year isn't a day
        return (
            f"coalesce(date_format(try_cast(trim({day}) AS DATE), 'yyyyMMdd'), "
            f"regexp_replace({fold(x)}, '[^\\\\p{{L}}\\\\p{{N}}]', ''))"
        )
    if kind == "number":
        n = f"try_cast({x} AS DOUBLE)"
        return f"CASE WHEN isnan({n}) THEN NULL ELSE coalesce(CAST({n} AS STRING), trim({fold(x)})) END"
    if kind == "id":
        v = f"regexp_replace({fold(x)}, '^\\\\s*(-?[0-9]+)[.]0+\\\\s*$', '$1')"
        v = f"regexp_replace({v}, '^\\\\s*-(?=[0-9]+([.][0-9]+)?\\\\s*$)', 'minus')"  # -7 isn't 7
        v = f"regexp_replace({v}, '{_WORDS}', '')"
        return f"regexp_replace({v}, '^0+(?=.)', '')"
    # S.A. is SA and G.m.b.H. is GmbH: a dot between single letters separates nothing
    short = f"regexp_replace({fold(x)}, '{_INITIALS}', '$1')"
    spaced = f"trim(regexp_replace({short}, '{_WORDS}', ' '))"
    words = f"array_join(array_sort(split({spaced}, ' ')), ' ')" if kind == "name" else spaced
    return f"CASE WHEN {x} RLIKE '{_NO_SPACES}' THEN replace({spaced}, ' ', '') ELSE {words} END"


def exact(x: str) -> str:
    """An identifier as it is spelled, for the ones that only differ in case, punctuation or leading zeros."""
    return f"regexp_replace(trim({x}), '^(-?[0-9]+)[.]0+$', '$1')"


def similarity(a: str, b: str) -> str:
    """0 to 1 for two normal names: letters changed, or one name's words all inside the other's."""
    wa, wb = f"split({a}, ' ')", f"split({b}, ' ')"
    shared, fewer = f"size(array_intersect({wa}, {wb}))", f"least(size({wa}), size({wb}))"
    return (
        f"greatest(1 - levenshtein({a}, {b}) / greatest(length({a}), length({b}), 1), "
        f"CASE WHEN {shared} = {fewer} AND length(CASE WHEN length({a}) < length({b}) THEN {a} ELSE {b} END) >= 4 "
        f"THEN CASE WHEN {fewer} > 1 THEN 0.9 ELSE 0.8 END ELSE 0 END)"
    )


def blocks(v: str) -> str:
    """What two similar names are likely to share, so that only those are compared: a word, the start or end
    of one, two neighbouring words, or two neighbouring characters where words aren't spaced."""
    w = f"split({v}, ' ')"
    ends = f"transform(filter({w}, w -> length(w) >= 5), w -> concat('<', left(w, 4)))"
    starts = f"transform(filter({w}, w -> length(w) >= 5), w -> concat('>', right(w, 4)))"
    two = f"CASE WHEN size({w}) > 1 THEN transform(sequence(0, size({w}) - 2), i -> concat({w}[i], ' ', {w}[i + 1])) ELSE array() END"  # fmt: skip
    chars = f"transform(sequence(1, greatest(length({v}) - 1, 1)), i -> substring({v}, i, 2))"
    return (
        f"array_distinct(CASE WHEN {v} RLIKE '{_NO_SPACES}' THEN concat(array({v}), {chars}) "
        f"ELSE concat(array({v}), {w}, {ends}, {starts}, {two}) END)"
    )
