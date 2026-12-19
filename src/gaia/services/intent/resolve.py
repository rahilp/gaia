"""Turn mentions and plain words into objects (spec 4.3). Ambiguous names are never picked silently."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from gaia.domain.intent import MAX_OBJECTS, ObjRef
from gaia.services.intent.catalog import Catalog, norm
from gaia.services.intent.parse import ParsedIntent

KIND_RANK = {"table": 0, "schema": 1, "project": 2, "pipeline": 3, "kpi": 4, "rule": 5, "domain": 6}
STOP = {
    "the", "a", "an", "and", "or", "of", "for", "from", "to", "in", "on", "with", "by", "all", "my", "our",
    "table", "tables", "data", "make", "sure", "build", "clean", "every", "each", "is", "are", "be", "it",
    "new", "into", "that", "this", "these", "those", "what", "why", "how", "when", "do", "does", "has", "have",
}  # fmt: skip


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
        else:
            res.unknown[name] = nearest(name, cat)
    if plain_words:
        for phrase in candidates_in_text(parsed.clean_text, cat):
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
        full = [o for o in exact if norm(o.id) == key or (o.kind == "table" and norm(o.label) == key)]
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
        elif norm(w) in known:
            out.append(w)
    return list(dict.fromkeys(out))
