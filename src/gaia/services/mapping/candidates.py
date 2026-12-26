"""Candidate retrieval (spec 10.3 step 2, no model): score every source column for every target column."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef, ColumnProfile, TableSchema
from gaia.domain.keys import generic_key
from gaia.domain.mapping import TargetColumn
from gaia.domain.nested import Path, fields, leaves, ref_of, written
from gaia.llm.gateway import LLMGateway, embed_logged
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.profiling import profile_from_rows

STOP = {
    "the",
    "a",
    "an",
    "of",
    "for",
    "and",
    "or",
    "in",
    "on",
    "to",
    "is",
    "it",
    "its",
    "by",
    "from",
    "when",
    "there",
    "was",
    "this",
    "that",
    "each",
    "one",
    "per",
    "row",
    "with",
    "who",
    "which",
    "as",
    "at",
    "no",
}

log = logging.getLogger(__name__)
SAME_NAME = 0.8  # what a source column with the target's own name scores at least
SAME_NAME_SAID = "the source column has the same name"


def tokens(text: str | None) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "").lower()):
        if w in STOP:
            continue
        for suf in ("ing", "ed", "es", "s"):
            if len(w) > 4 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def dice(a: set[str], b: set[str]) -> float:
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


def family(data_type: str) -> str:
    t = data_type.lower()
    if t.startswith(("string", "varchar", "char")):
        return "string"
    if t.startswith(("int", "bigint", "smallint", "tinyint", "long", "short", "byte")):
        return "integer"
    if t.startswith(("double", "float", "decimal", "real")):
        return "number"
    if t.startswith("timestamp"):
        return "timestamp"
    if t.startswith("date"):
        return "date"
    if t.startswith("bool"):
        return "boolean"
    return "other"


def type_fit(target: str, source: str) -> float:
    t, s = family(target), family(source)
    if t == s or {t, s} <= {"integer", "number"}:
        return 1.0
    if {t, s} == {"date", "timestamp"}:
        return 0.7
    if t == "string":
        return 0.6
    return 0.2


_EXPECT: list[tuple[re.Pattern[str], set[str]]] = [
    (re.compile(r"(^|_)(id|key|number|no|num)$"), {"identifier", "foreign_key"}),
    (re.compile(r"amount|price|cost|revenue|tax|total|fee"), {"amount"}),
    (re.compile(r"qty|quantity|count"), {"quantity"}),
    (re.compile(r"email"), {"email"}),
    (re.compile(r"phone"), {"phone"}),
    (re.compile(r"state|zip|postal|city|address|street"), {"address", "code"}),
    (re.compile(r"(^|_)(first|last|full)?_?name$"), {"name"}),
    (re.compile(r"status|type|code|region|category|channel"), {"code", "category", "flag"}),
]


def expected_types(col: TargetColumn) -> set[str]:
    fam = family(col.type)
    if fam == "date":
        return {"date", "timestamp"}
    if fam == "timestamp":
        return {"timestamp", "date"}
    out: set[str] = set()
    for rx, types in _EXPECT:
        if rx.search(col.name.lower()):
            out |= types
    if col.business_key:
        out |= {"identifier"}
    return out


def value_overlap(listed: list[str], profile: ColumnProfile | None) -> float | None:
    """Share of the target's listed values that the source's values cover (exactly, or as one-letter codes)."""
    if not listed or profile is None or not profile.top_values:
        return None
    vals = {str(v.value).lower() for v in profile.top_values if v.value is not None}
    if not vals:
        return 0.0
    hit = 0
    for x in listed:
        x = x.lower()
        if x in vals or (all(len(v) == 1 for v in vals) and x[:1] in vals):
            hit += 1
    return hit / len(listed)


def same_name(target: str, source: SourceColumn) -> bool:
    """The source column is named like the target's: ``unit_price``, ``UNIT_PRICE`` or ``unitPrice``. ``id`` alone
    says nothing, since every table can have one."""
    a, b = (re.sub(r"[^a-z0-9]", "", x.lower()) for x in (target, (source.column, *source.path)[-1]))
    return bool(a) and a == b and not generic_key(target)


def cosine(a: list[float], b: list[float]) -> float:
    num = sum(x * y for x, y in zip(a, b, strict=False))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


@dataclass
class SourceColumn:
    asset_id: str
    alias: str
    column: str
    data_type: str
    meaning: dict[str, Any] | None
    profile: ColumnProfile | None
    path: Path = ()  # the fields inside the column, down to this one
    expr: str | None = None  # how it is read when that isn't alias.column: an item of a list (D-215)

    @property
    def ref(self) -> str:
        return ref_of(*self.asset_id.split("."), self.column, *self.path)

    @property
    def alias_ref(self) -> str:
        return self.expr or f"{self.alias}.{written((self.column, *self.path))}"

    @property
    def label(self) -> str:
        m = self.meaning or {}
        return " ".join((str(m.get("business_name") or self.column), *self.path))

    @property
    def text(self) -> str:
        m = self.meaning or {}
        return f"{self.label}: {m.get('description') or ''}"


@dataclass
class Candidate:
    source: SourceColumn
    score: float
    parts: dict[str, float]
    evidence: list[str] = field(default_factory=list)


def load_sources(
    g: Gaia, project: Project, schemas: dict[str, TableSchema] | None = None
) -> list[SourceColumn]:
    aliases = project.aliases()
    out = []
    for aid in project.sources:
        asset = AssetRef.parse(aid)
        schema = (schemas or {}).get(aid) or g.collector.describe(asset)
        meanings = source_meanings(g, aid)
        prof = profile_from_rows(asset, g.store.select("gaia_profiles", {"asset_id": aid}))
        for c in schema.columns:
            out.append(
                SourceColumn(
                    aid,
                    aliases[aid],
                    c.name,
                    c.data_type,
                    meanings.get(c.name.lower()),
                    prof.column(c.name) if prof else None,
                )
            )
            # the fields inside it, with its meaning; they have no statistics of their own
            out += [
                SourceColumn(aid, aliases[aid], c.name, kind, meanings.get(c.name.lower()), None, path)
                for path, kind in leaves(c.data_type)
            ]
    return out + _items(g, project, out)


def _items(g: Gaia, project: Project, sources: list[SourceColumn]) -> list[SourceColumn]:
    """The item, its fields and its place, when the target has a row for each item of a list."""
    from gaia.services.mapping.listrows import list_rows

    rows = list_rows(g, project)
    if rows is None:
        return []
    alias = project.aliases()[rows.asset_id]
    meaning = next(s.meaning for s in sources if (s.asset_id, s.column) == (rows.asset_id, rows.path[0]))
    inside = [((), rows.type)] if not fields(rows.type) else list(leaves(rows.type))
    out = [
        SourceColumn(
            rows.asset_id, alias, rows.path[0], kind, meaning, None, (*rows.path[1:], "item", *path),
            f"{alias}.{written((rows.item, *path))}",
        )
        for path, kind in inside
    ]  # fmt: skip
    place = f"{alias}.{written((rows.position,))}"
    return [
        *out,
        SourceColumn(
            rows.asset_id, alias, rows.path[0], "int", meaning, None, (*rows.path[1:], "position"), place
        ),
    ]


def retrieve(
    g: Gaia, gateway: LLMGateway, project: Project, sources: list[SourceColumn]
) -> dict[str, list[Candidate]]:
    w = g.cfg.mapping.candidate_weights
    k = g.cfg.mapping.candidates_top_k
    targets = project.model.columns
    t_texts = [f"{c.name.replace('_', ' ')}: {c.description or ''}" for c in targets]
    try:
        vecs = embed_logged(
            gateway,
            t_texts + [s.text for s in sources],
            purpose="mapping_candidates",
            manifest={
                "project_id": project.project_id,
                "target_columns": len(t_texts),
                "source_columns": len(sources),
            },
        )
    except Exception as e:  # no embedding endpoint: rank on the other signals (DECISIONS D-045)
        log.warning("embeddings unavailable, ranking candidates without them: %s", e)
        vecs = []  # not a similarity of 0, which would put every score below what counts as a match (D-251)
    t_vecs, s_vecs = vecs[: len(targets)], vecs[len(targets) :]
    out: dict[str, list[Candidate]] = {}
    for ti, t in enumerate(targets):
        t_name, t_all = (
            tokens(t.name.replace("_", " ")),
            tokens(t.name.replace("_", " ") + " " + (t.description or "")),
        )
        expect = expected_types(t)
        listed = t.listed_values()
        cands = []
        for si, s in enumerate(sources):
            m = s.meaning or {}
            bn = s.label
            s_name = tokens(bn)
            alike = max(0.0, cosine(t_vecs[ti], s_vecs[si])) if vecs else None
            parts: dict[str, float] = {
                **({"embedding": alike} if alike is not None else {}),
                # how well the target's name matches, and how much of the source's business name the
                # target's name and description cover ("the CRM member ID" covers "Member ID")
                "name": 0.4 * dice(t_name, s_name)
                + 0.6 * (len(s_name & t_all) / len(s_name) if s_name else 0.0),
                "data_type": type_fit(t.type, s.data_type),
            }
            stype = str(m.get("semantic_type") or "")
            if expect:
                parts["semantic_type"] = 1.0 if stype in expect else 0.0
            ov = value_overlap(listed, s.profile)
            if ov is not None:
                parts["values"] = ov
            total_w = sum(w.get(p, 0) for p in parts)
            score = sum(w.get(p, 0) * v for p, v in parts.items()) / total_w if total_w else 0.0
            same = same_name(t.name, s) and parts["data_type"] >= 0.6
            if same:  # a strong candidate whatever its meaning says, and several still rank by the rest
                score = max(score, SAME_NAME + (1 - SAME_NAME) * score)
            ev = [
                *([SAME_NAME_SAID] if same else []),
                f"source meaning: {bn} ({stype or 'no meaning yet'})",
                f"name match {parts['name']:.2f}"
                + (f", description similarity {alike:.2f}" if alike is not None else ""),
                f"type {s.data_type} for target {t.type} (fit {parts['data_type']:.1f})",
            ]
            if ov is not None:
                ev.append(f"values cover {ov:.0%} of the target's listed values")
            cands.append(Candidate(s, round(score, 4), {p: round(v, 3) for p, v in parts.items()}, ev))
        cands.sort(key=lambda c: (-c.score, c.source.ref))
        out[t.name] = cands[:k]
    return out
