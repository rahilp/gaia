"""Counting what a plan would do, before anyone approves it. Reads only; keeps counts and hashes, no values."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.matching import MatchPlan, MatchRule
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.matching.paths import BadPath
from gaia.services.matching.sql import STRONG, Limits, Matcher

ROUNDS = (3, 6, 12)  # what is longer than this is rare, and is finished outside the database
AGREE_SAMPLE = 5000
EXAMPLES = 20  # joined pairs kept for people to look at
ENOUGH = 5  # comparable pairs below this say little
MAX_TORN = 20_000  # links read back to separate what people said is different
Pair = tuple[str, str]


class NotMatchable(ValueError):
    """The plan can't be run on this data; the message is for the person who made it."""


@dataclass
class Measured:
    checks: dict[str, Any]
    rounds: int = ROUNDS[0]
    overrides: dict[str, str] = field(default_factory=dict)
    unclear: list[dict[str, Any]] = field(default_factory=list)


def matcher(
    g: Gaia, set_id: str, plan: MatchPlan, same: Sequence[Pair] = (), apart: Sequence[Pair] = ()
) -> Matcher:
    schemas = SchemaCache(g)
    columns = {}
    for s in plan.sources:
        got = schemas.columns(s.asset)
        if got is None:
            raise NotMatchable(f"Gaia can't read {s.asset}.")
        columns[s.asset] = got
    tables = {s.asset: g.engine.table_name(AssetRef.parse(s.asset)) for s in plan.sources}
    limits = Limits(g.cfg.mapping.match_max_shared, g.cfg.mapping.match_max_repeated)
    m = Matcher(set_id, plan, tables, columns, same, apart, limits)
    try:
        for s in plan.sources:  # every column is looked up now, so a wrong one is named plainly
            m.key_sql(s)
            for f in plan.fields:
                m.values_sql(s, f)
    except BadPath as e:
        raise NotMatchable(f"{str(e)[0].upper()}{str(e)[1:]}.") from e
    return m


def keep_apart(links: Iterable[dict[str, Any]], apart: Iterable[Pair]) -> dict[str, str]:
    """Regroup records so that no two that a person called different end up together.

    The strongest links are used first: people's own decisions, then the rules in their order, then the value
    the fewest records share. A link that would join two different things is left out."""
    parent: dict[str, str] = {}
    members: dict[str, set[str]] = {}
    foes: dict[str, set[str]] = defaultdict(set)
    for a, b in apart:
        foes[a].add(b)
        foes[b].add(a)

    def root(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by: dict[tuple[int, str], set[str]] = defaultdict(set)
    for r in links:
        rid = str(r["rid"])
        by[(int(r["rule"]), str(r["tok"]))].add(rid)
        parent.setdefault(rid, rid)
        members.setdefault(rid, {rid})
    for (_, _), rids in sorted(by.items(), key=lambda kv: (kv[0][0], len(kv[1]), kv[0][1])):
        made: list[str] = []  # the groups this value has formed: one, unless people keep some of them apart
        for other in sorted(rids):
            for one in made:
                a, b = root(one), root(other)
                if a == b:
                    break
                small, big = sorted((a, b), key=lambda x: len(members[x]))
                if any(foes[x] & members[big] for x in members[small] if x in foes):
                    continue
                a, b = min(a, b), max(a, b)
                parent[b] = a
                members[a] |= members.pop(b)
                break
            else:
                made.append(other)
    return {x: root(x) for x in parent}


def _groups(g: Gaia, m: Matcher) -> tuple[int, dict[str, str], str | None]:
    """How many rounds settle the groups, and the regrouping that people's "different" asks for."""
    rounds, links = ROUNDS[0], []
    for rounds in ROUNDS:
        if not int(g.engine.sql(m.unsettled(rounds))[0]["n"] or 0):
            break
    else:  # a few long chains are finished here
        links = g.engine.sql(m.loose(rounds) + f" LIMIT {MAX_TORN + 1}")
        if len(links) > MAX_TORN:
            return rounds, {}, "These rules chain too many records together. Use a stricter rule."
    if m.apart:
        torn = g.engine.sql(m.torn(rounds) + f" LIMIT {MAX_TORN + 1}")
        if len(torn) > MAX_TORN:
            return (
                rounds,
                {},
                "Records people called different sit in a very large group. Use a stricter rule.",
            )
        links = [*links, *torn]
    return rounds, keep_apart(links, m.apart), None


def measure(
    g: Gaia,
    set_id: str,
    plan: MatchPlan,
    *,
    same: Sequence[Pair] = (),
    apart: Sequence[Pair] = (),
    keep: int | None = None,
) -> Measured:
    """Count one plan. ``checks.problems`` stop an approval, ``checks.notes`` are worth knowing."""
    checks: dict[str, Any] = {
        "plan_hash": plan.plan_hash(),
        "checked_at": items.now().isoformat(),
        "problems": [],
        "notes": [],
    }
    if found := plan.problems():
        checks["problems"] = found
        return Measured(checks)
    try:
        m = matcher(g, set_id, plan, same, apart)
    except NotMatchable as e:
        checks["problems"] = [str(e)]
        return Measured(checks)
    try:
        return _count(g, plan, m, checks, keep if keep is not None else g.cfg.mapping.match_max_unclear)
    except Exception as e:
        checks["problems"] = [f"Gaia couldn't run these rules: {scrub_error(e, 300)}"]
        return Measured(checks)


def _likeness(verdicts: Sequence[str]) -> float:
    """The share of the fields both records have that agree."""
    both = [v for v in verdicts if v != "missing"]
    return sum(v != "different" for v in both) / len(both) if both else 0.0


def agreement(plan: MatchPlan, rule: MatchRule, verdicts: Sequence[Sequence[str]]) -> tuple[int, int]:
    """Of the pairs ``rule`` joins: how many can be compared by something the rule doesn't use, and how many
    of those agree on any of it. Two systems that both count from 1 share every number and agree on nothing.
    Names, identifiers, email and phone say which thing it is; a country or a date counts only without them."""
    used = {p.field for p in rule.parts}
    other = [j for j, f in enumerate(plan.fields) if f.name not in used]
    strong = [j for j in other if plan.fields[j].kind in STRONG]
    looked = [[v[j] for j in strong or other if v[j] != "missing"] for v in verdicts]
    return sum(bool(x) for x in looked), sum(any(v != "different" for v in x) for x in looked)


def _count(g: Gaia, plan: MatchPlan, m: Matcher, checks: dict[str, Any], keep: int) -> Measured:
    problems, notes = checks["problems"], checks["notes"]
    filled = {int(r["src"]): r for r in g.engine.sql(m.filled())}
    sources = []
    for i, s in enumerate(plan.sources):
        c = g.engine.sql(m.count_sources(s))[0]
        got = filled.get(i, {})
        row = {
            "asset": s.asset,
            "rows": int(c["n"] or 0),
            "blank": int(c["blank"] or 0),
            "records": int(got.get("n") or 0),
            "filled": {f.name: int(got.get(f"f{j}") or 0) for j, f in enumerate(plan.fields) if f.columns.get(s.asset)},
        }  # fmt: skip
        sources.append(row)
        if not row["records"]:
            problems.append(f"{s.asset} has no records with a key, so there is nothing to match in it.")
        elif row["blank"]:
            notes.append(f"{row['blank']:,} rows of {s.asset} have no key and are left out.")
    checks["sources"] = sources
    found = {int(r["rule"]): r for r in g.engine.sql(m.rule_counts())}
    names = [f.name for f in plan.fields]
    joined = g.engine.sql(m.joined(AGREE_SAMPLE))
    agree = {
        i: agreement(plan, r, [p["v"] for p in joined if int(p["rule"]) == i])
        for i, r in enumerate(plan.rules)
    }
    rules = []
    for i, r in enumerate(plan.rules):
        row = {"rule": r.label(), "outcome": r.outcome}
        if r.outcome == "same":
            f = found.get(i, {})
            comparable, ok = agree[i]
            row |= {
                "records": int(f.get("records") or 0),
                "too_common": int(f.get("too_common") or 0),
                "compared": comparable,
                "agree": ok,
            }
            off = comparable - ok
            if comparable >= ENOUGH and off / comparable > 0.5:
                problems.append(
                    f"Records with the same {r.label()} mostly differ in everything else "
                    f"({off:,} of {comparable:,}). The systems probably reuse the same values for different "
                    "things. Let a person decide these, or use another rule."
                )
            elif off:
                notes.append(
                    f"{off:,} of {comparable:,} pairs with the same {r.label()} differ in everything else."
                )
            if n := int(f.get("spelled") or 0):
                notes.append(
                    f"{n:,} values of {r.label()} differ only in case, punctuation or leading zeros inside one "
                    "table, so Gaia joins those only when they are spelled exactly the same."
                )
            if row["too_common"]:
                notes.append(
                    f"{row['too_common']:,} values of {r.label()} are shared by too many records to say "
                    "anything, so Gaia doesn't match on them."
                )
        rules.append(row)
    checks["rules"] = rules
    if (m.same or m.apart) and (n := int(g.engine.sql(m.lost())[0]["n"] or 0)):
        notes.append(
            f"{n:,} answer{'' if n == 1 else 's'} people gave no longer count, because a record isn't in its table "
            "any more or is told apart by other columns now."
        )
    rounds, overrides, trouble = _groups(g, m)
    if trouble:
        problems.append(trouble)
        return Measured(checks, rounds)
    c = g.engine.sql(m.group_counts(rounds, overrides))[0]
    checks["groups"] = {
        k: int(c[k] or 0) for k in ("things", "largest", "across", "records_across", "repeats")
    }
    if checks["groups"]["largest"] > g.cfg.mapping.match_max_group:
        problems.append(
            f"These rules join {checks['groups']['largest']:,} records into one. Use a stricter rule."
        )
    pairs = g.engine.sql(m.unclear(rounds, overrides, keep)) if keep else []
    checks["unclear"] = int(pairs[0]["total"]) if pairs else 0

    def shown(p: dict[str, Any], kind: str, score: float) -> dict[str, Any]:
        return {
            "kind": kind,
            "left_asset": plan.sources[int(p["ls"])].asset,
            "right_asset": plan.sources[int(p["rs"])].asset,
            "left_rid": p["l"],
            "right_rid": p["r"],
            "score": round(score, 3),
            "reason": plan.rules[int(p["rule"])].label(),
            "verdicts": dict(zip(names, p["v"], strict=True)),
        }

    out = [shown(p, "ask", float(p["score"])) for p in pairs]
    if keep:  # what the rules join, the least convincing first, so a person can see and correct it
        known = {frozenset(x) for x in (*m.same, *m.apart)}
        doubtful = sorted(joined, key=lambda p: (_likeness(p["v"]), p["l"], p["r"]))
        once: dict[frozenset[str], dict[str, Any]] = {}
        for p in doubtful:
            once.setdefault(frozenset((p["l"], p["r"])), p)
        out += [shown(p, "joined", _likeness(p["v"])) for k, p in once.items() if k not in known][:EXAMPLES]
    if not checks["groups"]["across"] and not checks["unclear"] and not problems:
        problems.append("These rules find nothing that two tables have in common.")
    return Measured(checks, rounds, overrides, out)
