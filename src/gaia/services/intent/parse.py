"""Canonical intent text (D-097): `/type` first, mentions as `@[kind:id]`, plain `@name` for typed names."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from gaia.domain.intent import KINDS, MAX_TEXT, GoalType

TOKEN = re.compile(r"@\[(" + "|".join(KINDS) + r"):([^\]\n]{1,300})\]")
NAME = re.compile(r"(?<![\w@])@([A-Za-z0-9_][\w.\-]*[\w])")
SLASH = re.compile(r"^\s*/([a-z]+)\b", re.I)


@dataclass
class ParsedIntent:
    clean_text: str  # tokens replaced by readable labels, slash removed
    slash: GoalType | None = None
    mentions: list[tuple[str, str]] = field(default_factory=list)  # (kind, id) from tokens
    names: list[str] = field(default_factory=list)  # `@name` typed without the picker
    bad_slash: str | None = None


def parse(text: str) -> ParsedIntent:
    text = (text or "")[:MAX_TEXT]
    slash: GoalType | None = None
    bad: str | None = None
    m = SLASH.match(text)
    if m:
        word = m.group(1).lower()
        if word in {g.value for g in GoalType} and word != GoalType.UNCLEAR:
            slash = GoalType(word)
        else:
            bad = word
        text = text[m.end() :]
    mentions = [(k, i.strip()) for k, i in TOKEN.findall(text)]
    clean = TOKEN.sub(lambda t: _label(t.group(1), t.group(2)), text)
    names = list(dict.fromkeys(NAME.findall(clean)))
    clean = NAME.sub(lambda t: t.group(1), clean)
    return ParsedIntent(
        clean_text=" ".join(clean.split()),
        slash=slash,
        mentions=list(dict.fromkeys(mentions)),
        names=names,
        bad_slash=bad,
    )


def _label(kind: str, ident: str) -> str:
    """Readable form of a token: `crm.mbr_mstr` for a table, the id otherwise."""
    if kind == "table" and ident.count(".") == 2:
        return ident.split(".", 1)[1]
    return ident.split(":", 1)[-1]


def render(slash: GoalType | None, text: str, tokens: list[str]) -> str:
    """Canonical text from parts (the fallback input builds it this way)."""
    head = f"/{slash.value} " if slash and slash != GoalType.UNCLEAR else ""
    tail = " ".join(tokens)
    return (head + text.strip() + (" " + tail if tail else "")).strip()[:MAX_TEXT]
