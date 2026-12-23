"""Text that stands for "no value" (D-214): ``\\N``, ``NULL``, ``NA``. Kept as text, it counts as filled in, so a column
looks complete, a list of allowed values allows it, and a link to another table seems broken.

Some spellings can only mean that. Others can be real: NA is Namibia, a baseball league and North America. Those are
never assumed to be blank: Gaia says how many there are and asks."""

from __future__ import annotations

from collections.abc import Iterable

# Compared in lower case, without spaces around them.
SURE = frozenset(("", "\\n", "null", "(null)", "<null>", "[null]", "#n/a", "#null!", "n/a", "nan", "<na>"))
MAYBE = frozenset(("na", "n.a.", "none", "nil", "-", "--", "---", ".", "?", "missing", "not available"))
BLANKS = SURE | MAYBE


def is_blank(value: str | None) -> bool:
    return value is not None and value.strip().lower() in BLANKS


def surely_blank(value: str | None) -> bool:
    return value is not None and value.strip().lower() in SURE


def shown(values: Iterable[str]) -> str:
    """For a sentence: ``NA``, ``\\N``, or "an empty text"."""
    out = [v if v.strip() else "an empty text" for v in values]
    return " and ".join([", ".join(out[:-1]), out[-1]] if len(out) > 1 else out)
