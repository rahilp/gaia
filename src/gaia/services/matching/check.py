"""Counting what a plan would do, before anyone approves it. Reads only; keeps counts and hashes, no values."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.matching import MatchPlan, MatchRule
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.matching.paths import BadPath
from gaia.services.matching.sql import STRONG, Limits, Matcher, running

ROUNDS = (3, 6, 12)  # what is longer than this is rare, and is finished outside the database
AGREE_SAMPLE = 5000
EXAMPLES = 20  # joined pairs kept for people to look at
ENOUGH = 5  # comparable pairs below this say little
MAX_CONTRADICTED = 5000  # pairs kept apart because everything but a number differs; more means a wrong rule
MAX_TORN = 20_000  # links read back to separate what people said is different
Pair = tuple[str, str]


class NotMatchable(ValueError):
    """The plan can't be run on this data; the message is for the person who made it."""


class Unreadable(NotMatchable):
    """Whoever runs this can't read a table. The app and Gaia's jobs are different users, so the other may (D-226)."""


@dataclass
class Measured:
    checks: dict[str, Any]
    rounds: int = ROUNDS[0]
    overrides: dict[str, str] = field(default_factory=dict)
    unclear: list[dict[str, Any]] = field(default_factory=list)


def matcher(
    g: Gaia,
    set_id: str,
    plan: MatchPlan,
    same: Sequence[Pair] = (),
    apart: Sequence[Pair] = (),
    columns: dict[str, dict[str, str]] | None = None,
) -> Matcher:
    if columns is None:
        schemas = SchemaCache(g)
        columns = {s.asset: schemas.columns(s.asset) or {} for s in plan.sources}
    tables = {s.asset: g.engine.table_name(AssetRef.parse(s.asset)) for s in plan.sources}
    limits = Limits(g.cfg.mapping.match_max_shared, g.cfg.mapping.match_max_repeated)
    m = Matcher(set_id, plan, tables, columns, same, apart, limits)
    try:
        for s in plan.sources:  # every column is looked up now, so a wrong one is named plainly
            if not columns[s.asset]:
                continue
            m.key_sql(s)
            for f in plan.fields:
                m.values_sql(s, f)
    except BadPath as e:
        raise NotMatchable(f"{str(e)[0].upper()}{str(e)[1:]}.") from e
    if closed := [a for a, cols in columns.items() if not cols]:
        raise Unreadable(
            f"Gaia can't read {' or '.join(closed)}. Either it is gone, or Gaia has no access to it. An admin finds "
            "the script that gives access in Settings, Grants."
        )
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
    # one strong field that agrees is enough; a country or a status agrees by chance, so most of those have to
    need = 0.0 if strong else 0.5
    return sum(bool(x) for x in looked), sum(
        sum(v != "different" for v in x) > need * len(x) for x in looked if x
    )


def confirmed(plan: MatchPlan, rule: MatchRule, pairs: int, compared: int, agree: int, tells: bool) -> bool:
    """Whether the data itself says that what ``rule`` joins is the same thing: the records agree on something
    else, or the values are ones that two systems don't share by chance (``tells``)."""
    if compared >= min(ENOUGH, max(1, pairs)):
        used = {p.field for p in rule.parts}
        strong = any(f.kind in STRONG and f.name not in used for f in plan.fields)
        if agree / compared >= (0.5 if strong else 0.9):
            return True
        if strong:
            return False
    return tells


LONG = (
    8  # characters, for a code to say by itself which thing it is: a postcode or a language code is shorter
)


def telling(plan: MatchPlan, rule: MatchRule, facts: Mapping[tuple[int, int], Mapping[str, Any]]) -> bool:
    """Whether sharing the values of ``rule`` can't be chance: long codes that hardly repeat in either table and
    aren't handed out by counting, or a combination with a name or a code that isn't handed out by counting."""
    names = [f.name for f in plan.fields]
    exact = [names.index(p.field) for p in rule.parts if p.how == "exact"]
    if len(exact) > 1:
        for j in exact:
            rows = [r for (f, _), r in facts.items() if f == j]
            if plan.fields[j].kind in STRONG and all(int(r["vals"]) >= 10 and not running(r) for r in rows):
                return True
        return False
    for j in exact:
        rows = [r for (f, _), r in facts.items() if f == j]
        if plan.fields[j].kind not in ("id", "email", "phone") or len(rows) < 2:
            continue
        if all(
            int(r["vals"]) >= 0.9 * int(r["n"]) and float(r["size"]) >= LONG and not running(r) for r in rows
        ):
            return True
    return False


def _incomparable(
    plan: MatchPlan, facts: Mapping[tuple[int, int], Mapping[str, Any]], shared: Iterable[Mapping[str, Any]]
) -> set[tuple[int, int, int]]:
    """(field, table, table) where a name or code hardly ever has the same value in both tables."""
    met = {(int(r["f"]), int(r["l"]), int(r["r"])): min(int(r["ln"]), int(r["rn"])) for r in shared}
    out = set()
    for j, f in enumerate(plan.fields):
        have = sorted(s for x, s in facts if x == j)
        for a, b in ((a, b) for a in have for b in have if a < b and f.kind in STRONG):
            if met.get((j, a, b), 0) < 0.02 * min(int(facts[j, a]["n"]), int(facts[j, b]["n"])):
                out |= {(j, a, b), (j, b, a)}
    return out


def _own_numbers(
    plan: MatchPlan,
    facts: Mapping[tuple[int, int], Mapping[str, Any]],
    apart: Collection[tuple[int, int, int]],
    rules: Sequence[Mapping[str, Any]],
) -> list[list[str]]:
    """[field, table, table] where a number that differs says nothing about two records, because each system gives
    out its own: hardly any value is in both, or both just count and no rule that holds joins on it."""
    holds = {
        p.field for r, c in zip(plan.rules, rules, strict=True) if c.get("outcome") == "same" and c.get("sure") for p in r.parts
    }  # fmt: skip
    out = []
    for j, f in enumerate(plan.fields):
        have = sorted(s for x, s in facts if x == j) if f.kind == "id" else []
        for a, b in ((a, b) for a in have for b in have if a < b):
            counts = f.name not in holds and all(
                running(facts[j, x]) and float(facts[j, x].get("lettered") or 0) < 0.1 for x in (a, b)
            )
            if counts or (j, a, b) in apart:
                out.append([f.name, plan.sources[a].asset, plan.sources[b].asset])
    return out


def _numbers_only(plan: MatchPlan, tell: Collection[int]) -> dict[int, tuple[list[int], list[int], int]]:
    """The rules that join on nothing but a number or code: rule -> (its other fields, those that say who it is, how
    many must differ to doubt it). An ID of another field isn't one of them: each system may have its own. A code two
    systems don't share by chance (``tell``) takes two things to doubt."""
    out = {}
    for i, r in enumerate(plan.rules):
        used = {p.field for p in r.parts}
        if r.outcome != "same" or any(plan.field(f).kind not in ("id", "number") for f in used):
            continue
        other = [j for j, f in enumerate(plan.fields) if f.name not in used and f.kind != "id"]
        if who := [j for j in other if plan.fields[j].kind in ("name", "email", "phone")]:
            out[i] = (other, who, 2 if i in tell else 1)
    return out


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
        same = int(c["n"] or 0) - int(c["blank"] or 0) - int(c["records"] or 0)
        row["shared"] = same
        if same > 0 and row["records"]:  # a code that isn't an ID makes one record of many (D-263)
            notes.append(
                f"{same:,} rows of {s.asset} have the same {', '.join(s.key)} as another row, so they count as one "
                "record with it. If they are different records, choose another ID column under Change the rules."
            )
    checks["sources"] = sources
    found = {int(r["rule"]): r for r in g.engine.sql(m.rule_counts())}
    names = [f.name for f in plan.fields]
    joined = g.engine.sql(m.joined(AGREE_SAMPLE))
    agree = {
        i: agreement(plan, r, [p["v"] for p in joined if int(p["rule"]) == i])
        for i, r in enumerate(plan.rules)
    }
    pairs_of = Counter(int(p["rule"]) for p in joined)
    # A rule a person is asked about gets a recommendation, which rests on what its values look like (D-272).
    asked = any(r.outcome == "ask" and all(x.how == "exact" for x in r.parts) for r in plan.rules)
    facts = {(int(r["f"]), int(r["src"])): r for r in g.engine.sql(m.facts())} if pairs_of or asked else {}
    warnings: list[str] = []
    tell = {
        i for i, r in enumerate(plan.rules) if r.outcome == "same" and pairs_of[i] and telling(plan, r, facts)
    }
    only = {i: x for i, x in _numbers_only(plan, tell).items() if pairs_of[i]}
    apart = _incomparable(plan, facts, g.engine.sql(m.overlaps())) if facts else set()
    against = g.engine.sql(m.contradicted(only, apart, MAX_CONTRADICTED + 1)) if only else []
    if len(against) > MAX_CONTRADICTED:
        problems.append(
            f"More than {MAX_CONTRADICTED:,} pairs share only a number and differ in everything else, too many to ask "
            "a person about. Let a person decide the rule that joins them, or use another rule."
        )
    odd: set[tuple[int, int, int]] = set()
    for i in tell:  # a name in another script, or paired with the wrong column, can't speak against a code
        used = {p.field for p in plan.rules[i].parts}
        verdicts = []
        for p in joined:
            if int(p["rule"]) == i:
                at = [(j, int(p["ls"]), int(p["rs"])) for j in range(len(names))]
                mute = {
                    x[0] for x in at if x in apart and names[x[0]] not in used and p["v"][x[0]] == "different"
                }
                odd |= {x for x in at if x[0] in mute}
                verdicts.append(["missing" if j in mute else v for j, v in enumerate(p["v"])])
        agree[i] = agreement(plan, plan.rules[i], verdicts)
    known = {frozenset(x) for x in (*m.same, *m.apart)}
    against = [p for p in against if frozenset((p["l"], p["r"])) not in known]
    # Nobody has said they are the same, so they stay apart until someone does.
    m.apart = [*m.apart, *((str(p["l"]), str(p["r"])) for p in against)]
    set_aside = Counter(int(p["rule"]) for p in against)
    notes += [
        f"{names[j]} has nothing in common between {plan.sources[a].asset} and {plan.sources[b].asset}, so it says "
        "nothing about whether two of their records are the same."
        for j, a, b in sorted(odd)
    ]
    rules = []
    for i, r in enumerate(plan.rules):
        row = {"rule": r.label(), "outcome": r.outcome}
        if r.outcome == "ask" and asked:
            own = {names.index(p.field) for p in r.parts}
            row["counted"] = any(
                running(x) and float(x["lettered"] or 0) < 0.1 for (j, _), x in facts.items() if j in own
            )
        if r.outcome == "same":
            f = found.get(i, {})
            comparable, ok = agree[i]
            row |= {
                "records": int(f.get("records") or 0),
                "too_common": int(f.get("too_common") or 0),
                "compared": comparable,
                "agree": ok,
            }
            tells = i in tell
            row["tells"] = tells
            row["set_aside"] = set_aside[i]
            row["sure"] = not pairs_of[i] or confirmed(plan, r, pairs_of[i], comparable, ok, tells)
            off = comparable - ok
            says = r.label().replace("_", " ")
            if comparable >= ENOUGH and off / comparable > 0.5 and not row["sure"]:
                problems.append(
                    f"Records with the same {says} mostly differ in everything else "
                    f"({off:,} of {comparable:,} pairs). The systems probably reuse the same values for different "
                    "things. Let a person decide these, or use another rule."
                )
            elif not row["sure"]:
                warnings.append(
                    f"Nothing else in these tables confirms that records with the same {says} are the same, "
                    "and those values could repeat by chance. Keep the rule only if you know they are the same."
                )
            elif off > set_aside[i]:
                notes.append(
                    f"{off:,} of {comparable:,} pairs with the same {says} differ in everything else."
                )
            if n := int(f.get("spelled") or 0):
                notes.append(
                    f"Values of {says} that differ only in case, punctuation or leading zeros tell records "
                    f"of one table apart ({n:,}), so Gaia joins those only when they are spelled the same."
                )
            if row["too_common"]:
                notes.append(
                    f"Gaia doesn't match on values of {says} that too many records share "
                    f"({row['too_common']:,})."
                )
            if n := set_aside[i]:
                notes.append(
                    f"{n:,} pair{'' if n == 1 else 's'} with the same {says} differ{'s' if n == 1 else ''} in "
                    f"what says who they are. Gaia keeps {'it' if n == 1 else 'them'} apart and asks a person."
                )
        rules.append(row)
    checks["rules"], checks["warnings"] = rules, warnings
    checks["own"] = _own_numbers(plan, facts, apart, rules)
    if (m.same or m.apart) and (n := int(g.engine.sql(m.lost())[0]["n"] or 0)):
        notes.append(
            f"{n:,} answer{'' if n == 1 else 's'} people gave no longer count, because a record isn't in its table "
            "any more or is told apart by other columns now."
        )
    rounds, overrides, trouble = _groups(g, m)
    if trouble:
        problems.append(trouble)
        return Measured(checks, rounds)
    if m.apart:  # "600 records match this way" counted the pairs that are kept apart too
        left = {int(x["rule"]): int(x["n"] or 0) for x in g.engine.sql(m.rule_records(rounds, overrides))}
        for i, row in enumerate(rules):
            if "records" in row:
                row["records"] = left.get(i, 0)
    c = g.engine.sql(m.group_counts(rounds, overrides))[0]
    checks["groups"] = {
        k: int(c[k] or 0) for k in ("things", "largest", "across", "records_across", "repeats")
    }
    if checks["groups"]["largest"] > g.cfg.mapping.match_max_group:
        problems.append(
            f"These rules join {checks['groups']['largest']:,} records into one. Use a stricter rule."
        )
    pairs = g.engine.sql(m.unclear(rounds, overrides, keep)) if keep else []
    checks["unclear"] = (int(pairs[0]["total"]) if pairs else 0) + (len(against) if keep else 0)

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

    # a score of 0 is only ever these: they come before the pairs of the rules that ask (``sets.pairs``)
    out = [shown(p, "ask", 0.0) for p in against[:keep]]
    out += [shown(p, "ask", float(p["score"])) for p in pairs]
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
