"""Turn mentions and plain words into objects (spec 4.3). Ambiguous names are never picked silently."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from gaia.domain.intent import MAX_OBJECTS, ObjKind, ObjRef
from gaia.services.intent.catalog import Catalog, norm
from gaia.services.intent.parse import ParsedIntent

KIND_RANK = {"table": 0, "schema": 1, "project": 2, "pipeline": 3, "kpi": 4, "rule": 5, "domain": 6}
STOP = {
    "the", "a", "an", "and", "or", "of", "for", "from", "to", "in", "on", "with", "by", "all", "my", "our",
    "table", "tables", "data", "make", "sure", "build", "clean", "every", "each", "is", "are", "be", "it",
    "new", "into", "that", "this", "these", "those", "what", "why", "how", "when", "do", "does", "has", "have",
}  # fmt: skip
# How often, not what: "each month" isn't about the tables that have a column called Month (D-272)
WHEN = {
    "hour", "hourly", "day", "daily", "night", "nightly", "week", "weekly", "month", "monthly", "quarter",
    "quarterly", "year", "yearly", "today", "yesterday", "date", "time",
}  # fmt: skip


DOTTED = re.compile(r"^[A-Za-z_]\w+\.[A-Za-z_]\w+(\.[A-Za-z_]\w+)?$")


def _outside(name: str) -> ObjRef:
    """A `schema.table` or `catalog.schema.table` Gaia hasn't discovered: offer to add it to scope."""
    kind: ObjKind = "table" if name.count(".") == 2 else "schema"
    return ObjRef(kind, name.lower(), name.lower(), in_scope=False)


@dataclass
class Resolution:
    objects: list[ObjRef] = field(default_factory=list)
    ambiguous: dict[str, list[ObjRef]] = field(default_factory=dict)
    unknown: dict[str, list[str]] = field(default_factory=dict)  # name -> closest known names
    out_of_scope: list[ObjRef] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # tokens for objects that no longer exist


def resolve(parsed: ParsedIntent, cat: Catalog, *, plain_words: bool = True) -> Resolution:
    """Tokens first, then `@names`, then (optionally) plain words that match an object name exactly."""
    res = Resolution()
    picked: dict[str, ObjRef] = {}

    def add(o: ObjRef) -> None:
        if not o.in_scope:
            if o.ref not in {x.ref for x in res.out_of_scope}:
                res.out_of_scope.append(o)
            return
        picked.setdefault(o.ref, o)

    for kind, ident in parsed.mentions:
        o = cat.get(f"{kind}:{ident}")
        if o is None:
            res.gone.append(ident)
        else:
            add(o)
    for name in parsed.names:
        hits = match(name, cat)
        if len(hits) == 1:
            add(hits[0])
        elif hits:
            res.ambiguous[name] = hits[:5]
        elif DOTTED.match(name):
            add(_outside(name))
        else:
            res.unknown[name] = nearest(name, cat)
    for w in re.findall(r"\b\w+\.\w+(?:\.\w+)?\b", parsed.clean_text):
        if DOTTED.match(w) and not cat.named(w) and not any(w.lower() == n.lower() for n in parsed.names):
            add(_outside(w))
    for phrase in candidates_in_text(parsed.clean_text, cat):
        if not (plain_words or "." in phrase):  # with tags, only exact dotted names still count
            continue
        hits = match(phrase, cat, exact_only=True)
        if len(hits) == 1:
            add(hits[0])
        elif len(hits) > 1 and not any(h.ref in picked for h in hits):
            res.ambiguous.setdefault(phrase, hits[:5])
    res.objects = list(picked.values())[:MAX_OBJECTS]
    return res


def match(name: str, cat: Catalog, *, exact_only: bool = False) -> list[ObjRef]:
    """Best matches for a name: exact (`schema.table` beats a bare table name), then prefix."""
    key = norm(name)
    if not key:
        return []
    exact = cat.named(key)
    if exact:
        raw = name.strip().lower()
        full = [o for o in exact if "." in raw and raw in (o.id.lower(), o.label.lower())]
        hits = full or exact
        return sorted(hits, key=lambda o: (KIND_RANK[o.kind], o.id))
    if exact_only:
        return []
    pre = {o.ref: o for n in cat.names() if n.startswith(key) and len(key) >= 3 for o in cat.named(n)}
    return sorted(pre.values(), key=lambda o: (KIND_RANK[o.kind], o.id))[:5]


def nearest(name: str, cat: Catalog, n: int = 3) -> list[str]:
    return difflib.get_close_matches(norm(name), cat.names(), n=n, cutoff=0.6)


def candidates_in_text(text: str, cat: Catalog) -> list[str]:
    """Dotted names and one- or two-word phrases that are names of something Gaia knows."""
    words = [w for w in re.findall(r"[A-Za-z0-9_][\w.]*", text.lower())]
    out: list[str] = []
    known = set(cat.names())
    for i, w in enumerate(words):
        if "." in w and norm(w) in known:
            out.append(w)
            continue
        if w in STOP or len(w) < 3:
            continue
        two = f"{w} {words[i + 1]}" if i + 1 < len(words) else ""
        if two and norm(two) in known:
            out.append(two)
        elif w not in WHEN and norm(w) in known:
            out.append(w)
    return list(dict.fromkeys(out))
