"""What the data says about matching, whatever the model answered (D-211).

Customers run Gaia on the model their workspace has, and it can be wrong about anything: a key that repeats, a
tax number called a text, one thing under two names, or no usable answer at all. So the parts of a draft that can
be counted are counted here. What the model says is kept when the data agrees with it, completed where the data
shows more, and replaced where the data contradicts it, with a plain note for the person who approves.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef, TableProfile
from gaia.domain.enums import Status
from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.project import source_meanings
from gaia.services.matching.check import LONG, NotMatchable, matcher
from gaia.services.matching.paths import is_array, leaves
from gaia.services.profiling import profile_from_rows

log = logging.getLogger(__name__)

UNIQUE = 0.9  # distinct values are estimated, so "never repeats" is a little below 1
SHARED = 0.5  # of the smaller table's values, for two columns to hold the same identifiers
FEW = 20
PAIRS = 8  # columns tried next to a part of a key, each one count
MEASURE = re.compile(r"(array<)?(boolean|float|double|real)", re.I)
# "free_text" isn't here: it is also what a model says when it can't tell
NOT_KEYS = {"name", "address", "amount", "quantity", "percentage", "flag", "date", "timestamp"}
AMOUNTS = {"amount", "quantity", "percentage", "flag"}  # these overlap by chance


@dataclass
class Drafted:
    """A plan and what a person should know about how it came to be."""

    plan: MatchPlan
    notes: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)


class Tables:
    """What profiling knows about the columns of some tables."""

    def __init__(self, g: Gaia, schemas: SchemaCache):
        self.g, self.schemas = g, schemas
        self._profiles: dict[str, TableProfile | None] = {}

    def profile(self, aid: str) -> TableProfile | None:
        if aid not in self._profiles:
            rows = self.g.store.select("gaia_profiles", {"asset_id": aid})
            self._profiles[aid] = profile_from_rows(AssetRef.parse(aid), rows)
        return self._profiles[aid]

    def ratio(self, aid: str, path: str) -> float | None:
        """Distinct values per filled row; None when nobody has looked inside the column."""
        prof = self.profile(aid)
        p = prof.column(path) if prof else None
        return p.unique_ratio if p and p.row_count and not p.read_error else None

    def unique(self, aid: str, path: str) -> bool:
        """The column tells the table's rows apart: always filled, and it never repeats."""
        prof = self.profile(aid)
        p = prof.column(path) if prof else None
        return bool(p and p.unique_ratio >= UNIQUE and p.null_pct < 0.02 and p.distinct_count > 1)

    def numbers(self, aid: str) -> list[str]:
        """The columns that could each be the table's own key."""
        return [
            path
            for path, kind in leaves(self.schemas.columns(aid) or {})
            if not is_array(kind)
            and not MEASURE.match(kind)
            and not kind.lower().startswith(("date", "timestamp", "decimal"))
            and self.kind(aid, path) not in NOT_KEYS
            and self.unique(aid, path)
        ]

    def called(self, aid: str, path: str) -> str:
        said = source_meanings(self.g, aid).get(path.lower()) or {}
        return " ".join(str(said.get("business_name") or path.split(".")[-1]).split())

    def kind(self, aid: str, path: str) -> str:
        return str((source_meanings(self.g, aid).get(path.lower()) or {}).get("semantic_type") or "")

    def primary_key(self, aid: str) -> list[str]:
        try:
            keys = [str(k) for k in self.g.collector.primary_key(AssetRef.parse(aid))]
        except Exception:  # a hint only
            return []
        have = {p.lower(): p for p, _ in leaves(self.schemas.columns(aid) or {})}
        return [have[k.lower()] for k in keys] if all(k.lower() in have for k in keys) else []

    def known_keys(self, aid: str) -> list[list[str]]:
        """The keys the catalog declares or Gaia counted."""
        return [k for k in (self.primary_key(aid), self._gaias_key(aid)) if k]

    def _gaias_key(self, aid: str) -> list[str]:
        """The primary key Gaia found and counted, which the catalog may not have yet. It can be the number a table
        shares with others, so it says which rows are apart, not which column is the table's own."""
        if not self.g.store.table_exists("gaia_table_keys"):
            return []
        for r in self.g.store.select(
            "gaia_table_keys", {"asset_id": aid, "kind": "primary", "is_current": True}
        ):
            seen = items.loads(r.get("checks_json"), {})
            whole = seen.get("blank_rows") == 0 and seen.get("repeated_rows") == 0
            if whole and r["status"] != Status.REJECTED.value:
                key = [str(c) for c in items.loads(r["columns_json"], [])]
                have = {p for p, _ in leaves(self.schemas.columns(aid) or {})}
                return key if have.issuperset(key) else []
        return []

    def whole_key(self, aid: str, first: MatchSource, linked: set[str]) -> list[str]:
        """A key every row of a list has, for one that is blank in some rows (D-243): the declared key, one
        column that never repeats, or two that together never do."""

        def every(key: list[str]) -> bool:
            got = _tell_apart(self.g, first.model_copy(update={"key": key}))
            return got is not None and got[2] == 0 and got[1] == got[0]

        tries = [
            self.primary_key(aid),
            self._gaias_key(aid),
            *([c] for c in first.key),
            self.own_key(aid, first.key, linked),
        ]
        for key in tries:
            if key and every(key):
                return key
        prof = self.profile(aid)
        filled = [
            path
            for path, kind in leaves(self.schemas.columns(aid) or {})
            if not is_array(kind)
            and not MEASURE.match(kind)
            and not kind.lower().startswith(("date", "timestamp", "decimal"))
            and self.kind(aid, path) not in NOT_KEYS
            and prof is not None
            and (p := prof.column(path)) is not None
            and p.null_pct == 0
        ]
        for part in [c for c in first.key if c in filled]:
            for other in [c for c in filled if c != part][:PAIRS]:
                if every(pair := sorted([part, other], key=filled.index)):
                    return pair
        return []

    def own_key(self, aid: str, by: list[str], linked: set[str]) -> list[str]:
        """The columns that tell the rows of a table apart, by what is declared and what never repeats. A
        system's own number is a better key than the one it shares with others (``linked``): the shared one can
        be blank for the next record, and the match table should say which row it is about."""
        if declared := self.primary_key(aid):
            return declared[:4]
        cols = [
            (path, kind)
            for path, kind in leaves(self.schemas.columns(aid) or {})
            if not is_array(kind) and self.unique(aid, path)
        ]
        if not cols:
            return []

        def rank(x: tuple[int, tuple[str, str]]) -> tuple[int, bool, bool, int]:
            at, (path, kind) = x
            measure = kind.lower().startswith(("date", "timestamp", "float", "double", "real"))
            said = self.kind(aid, path)
            tier = 0 if said == "identifier" and path not in linked else 2 if said in NOT_KEYS else 1
            return tier, path not in by, measure, at

        return [min(enumerate(cols), key=rank)[1][0]]


def is_list(t: Tables, entry: dict[str, Any]) -> bool:
    """Whether a table has one row for each of a thing: counted for the column that names the thing, and the
    model's word when that can't be told. A table of something else that happens to name each thing once is none
    (``mark_named``)."""
    if entry.get("named"):
        return False
    ratios = [r for c in entry.get("by") or [] if (r := t.ratio(entry["table"], c)) is not None]
    if ratios and max(ratios) >= UNIQUE:
        return True
    if len(entry.get("by") or []) == 1 and ratios and ratios[0] < 0.5:
        return False
    return bool(entry.get("list"))


def mark_named(t: Tables, found: list[dict[str, Any]]) -> None:
    """Mark a table that only names the things another table lists. A trip has at most one incident, so each trip is
    in the list of incidents once, and an incident still isn't a trip: its own key says that it is an incident."""
    for thing in found:
        for x in thing["tables"]:
            by = [str(c) for c in x.get("by") or []]
            others = [y for y in thing["tables"] if y is not x and not y.get("named") and is_list(t, y)]
            if len(by) != 1 or not others or not is_list(t, x):
                continue
            own = [
                [c.lower() for c in y.get("by") or []]
                for other in found
                if other is not thing
                for y in other["tables"]
                if y["table"] == x["table"] and y.get("list")
            ]
            keys = [[c.lower() for c in k] for k in t.known_keys(x["table"])]
            if [by[0].lower()] not in keys and any(k in own for k in keys):
                x["named"], x["list"] = True, False


REPEATS = 0.5  # distinct values per row: below it, a row is something that happened to the thing


def events_key(t: Tables, entry: dict[str, Any], key: list[str], compared: set[str]) -> list[str] | None:
    """What a record of this table is when its rows are events or lines, as sales are of products: one different ID
    of the thing, not one row. None when ``key`` can stay: it is that ID, or a number the tables are ``compared`` by."""
    by = [str(c) for c in entry.get("by") or []]
    if len(by) != 1 or entry.get("why") or entry.get("made") or is_list(t, entry):
        return None
    ratio = t.ratio(entry["table"], by[0])
    if ratio is None or ratio >= REPEATS or by == key or (len(key) == 1 and key[0] in compared):
        return None
    own = (
        t.unique(entry["table"], key[0]) if len(key) == 1 else True
    )  # it tells the rows apart, not the things
    return by if own else None


# --- things that go by several names -----------------------------------------------------------------------
def connect(
    g: Gaia,
    found: list[dict[str, Any]],
    aids: list[str],
    t: Tables,
    shared: Callable[..., list[dict[str, Any]]],
) -> None:
    """Put together what the model kept apart: tables of different places whose own identifiers are the same are
    about the same thing, whatever each was called, and a table it said nothing about joins the ones it matches."""
    cols = {
        a: [
            p
            for p, kind in leaves(t.schemas.columns(a) or {})
            if (t.ratio(a, p) or 0) >= UNIQUE
            and t.kind(a, p) not in {"name", *AMOUNTS}
            and not MEASURE.match(kind)
        ][:8]
        for a in aids
    }
    try:
        links = shared(g, [a for a in aids if cols[a]], t.schemas, only=cols)
    except Exception as e:  # the model's own grouping still stands
        log.warning("couldn't compare the identifiers of the tables: %s", scrub_error(e, 300))
        return
    links = [
        r
        for r in links
        if strong(r)
        and r["shared"] >= 5
        and r["size"] >= LONG
        and _schema(r["table_a"]) != _schema(r["table_b"])
        and not _refers(t, r)
    ]
    for r in links:
        a, b = r["table_a"], r["table_b"]
        ta, tb = (_about(found, x, r[f"column_{s}"]) for x, s in ((a, "a"), (b, "b")))
        if (ta and any(x["table"] == b for x in ta["tables"])) or (
            tb and any(x["table"] == a for x in tb["tables"])
        ):
            continue
        why = (
            f"{short(b)} and {short(a)} share {r['shared']:,} values of {r['column_b']} and {r['column_a']}, "
            "so Gaia takes them for the same thing"
        )
        if ta and tb:
            mine = {x["table"] for x in ta["tables"]}
            more = [{**x, "why": why} for x in tb["tables"] if x["table"] not in mine]
            found.remove(tb)
        else:
            if not ta and not tb:
                ta = {"name": _name(g, a, found), "description": "", "tables": [_entry(a, r["column_a"], "")]}
                found.append(ta)
            elif not ta:
                ta, b, r = tb, a, {**r, "column_b": r["column_a"]}
            assert ta is not None
            more = [_entry(b, r["column_b"], why)]
        ta["tables"] += more


def strong(r: dict[str, Any]) -> bool:
    """Two columns that hold the same identifiers: codes, more than a handful, and neither counted from 1."""
    part = r["shared"] / max(1, min(r["values_a"], r["values_b"]))
    return bool(r["codes"] and not r["running"] and r["shared"] >= 3 and part >= SHARED)


def _refers(t: Tables, r: dict[str, Any]) -> bool:
    """One table's own key, named by the other: an invoice names its order. Those two are linked already, and
    they aren't the same thing. Both tables of a thing usually have a number of their own besides the shared one."""
    sides = [(r[f"table_{s}"], r[f"column_{s}"]) for s in "ab"]
    if any(t.kind(*x) == "foreign_key" for x in sides):
        return True
    only = [t.numbers(aid) == [path] or t.primary_key(aid) == [path] for aid, path in sides]
    return only[0] != only[1]


def short(aid: str) -> str:
    """A table as people say it, without the catalog."""
    return aid.split(".", 1)[-1]


def _schema(aid: str) -> str:
    return aid.lower().rsplit(".", 1)[0]


def _entry(aid: str, column: str, why: str) -> dict[str, Any]:
    out = {"table": aid, "system": AssetRef.parse(aid).schema_, "by": [column], "list": True}
    return {**out, "why": why} if why else {**out, "made": True}


def _about(found: list[dict[str, Any]], aid: str, column: str) -> dict[str, Any] | None:
    """The thing this column of a table identifies: a table can be about several."""
    mine = [(x, e) for x in found for e in x["tables"] if e["table"] == aid]
    best = [x for x, e in mine if column in (e.get("by") or [])] or [x for x, e in mine if e.get("list")]
    return best[0] if best else None


def _name(g: Gaia, aid: str, found: list[dict[str, Any]]) -> str:
    rows = g.store.select("gaia_table_meanings", {"asset_id": aid, "is_current": True})
    name = str(next((r["business_name"] for r in rows if r.get("business_name")), aid.split(".")[-1]))
    taken = {x["name"].casefold() for x in found}
    return name if name.casefold() not in taken else f"{name} ({aid.split('.', 1)[-1]})"


# --- completing one draft ----------------------------------------------------------------------------------
def complete(
    g: Gaia,
    plan: MatchPlan,
    thing: dict[str, Any],
    shared: list[dict[str, Any]],
    t: Tables,
    *,
    answered: bool,
) -> Drafted:
    """The model's plan with what the data adds. With no usable answer (``answered``), the plan comes from the
    data alone."""
    out = Drafted(plan)
    lists = {e["table"] for e in thing["tables"] if is_list(t, e)}

    def tells(r: dict[str, Any]) -> bool:
        """The columns say which one it is, and not where it is or what state it's in: they don't repeat in a list."""
        seen = [(r[f"table_{s}"], t.ratio(r[f"table_{s}"], r[f"column_{s}"]) or 0) for s in "ab"]
        return max(x for _, x in seen) >= UNIQUE and all(x >= UNIQUE or a not in lists for a, x in seen)

    good = [r for r in shared if strong(r) and tells(r)]
    _sources(g, out, thing, good, t, answered=answered)
    _wrong_column(out, shared, t)
    _identifiers(out, good, t)
    _kinds(g, out, shared)
    if not out.plan.rules:
        _names(out, shared, t)
    return out


def _sources(
    g: Gaia, out: Drafted, thing: dict[str, Any], good: list[dict[str, Any]], t: Tables, *, answered: bool
) -> None:
    linked = {r[f"table_{s}"] for r in good for s in "ab"}
    have = {s.asset: s for s in out.plan.sources}
    counted: dict[str, tuple[int, int]] = {}
    sources = []
    for entry in thing["tables"]:
        aid = entry["table"]
        said = have.get(aid)
        if said is None and answered and aid not in linked:
            continue  # the model left it out, and nothing in the data speaks against that
        lists = is_list(t, entry)
        tied = {r[f"column_{s}"] for r in good for s in "ab" if r[f"table_{s}"] == aid}
        by = [c for c in entry.get("by") or [] if t.ratio(aid, c) is not None][:4]
        if entry.get("why") or entry.get("made"):
            by = []  # what connects it to the others, which needn't be its own number
        first = said or (MatchSource(asset=aid, system=entry["system"], key=by) if by else None)
        same = {c for f in out.plan.fields if f.kind == "id" for c in f.columns.get(aid, [])} | tied
        if said and first and (ids := events_key(t, entry, said.key, same)):
            out.notes.append(
                f"The rows of {short(aid)} are not a list of {thing['name']}, so Gaia compares the different values of "
                f"{', '.join(ids)} in it"
            )
            first = said = said.model_copy(update={"key": ids})
        size = _tell_apart(g, first) if first else None
        if size is None:
            first = None  # it can't be a key
        n, records, blank = size or (0, 0, 0)
        if first and lists and blank:
            # the rows without a key would be left out, and a table built from the matches would miss them
            said_key = ", ".join(first.key)
            if whole := t.whole_key(aid, first, tied):
                sources.append(first.model_copy(update={"key": whole}))
                out.notes.append(
                    f"{blank:,} of {n + blank:,} rows of {short(aid)} have no {said_key}, so Gaia tells its records "
                    f"apart by {', '.join(whole)}"
                )
                continue
            out.questions.append(
                f"Which columns identify every row of {aid}? {blank:,} of its {n + blank:,} rows have a blank in "
                f"{said_key}, and they would be left out."
            )
        if (
            first
            and not lists
            and records <= FEW
            and n >= 10 * records
            and (link := _linking(good, aid))
            and link != first.key
        ):
            out.notes.append(
                f"{', '.join(first.key)} has only {records:,} different values in {n:,} rows of {short(aid)}, so Gaia "
                f"tells its records apart by {', '.join(link)}"
            )
            sources.append(first.model_copy(update={"key": link}))
            continue
        words = bool(first and lists and len(first.key) == 1 and t.kind(aid, first.key[0]) == "name")
        if words and first and (own := t.own_key(aid, [], tied)) and t.kind(aid, own[0]) == "identifier":
            sources.append(first.model_copy(update={"key": own}))
            out.notes.append(f"Gaia tells the records of {short(aid)} apart by {', '.join(own)}, not by name")
            continue
        if first and (not lists or records >= UNIQUE * n or n == 0):
            sources.append(first)
            counted[aid] = (n, records)
            if said is None:
                out.notes.append(f"Gaia took {', '.join(first.key)} as what identifies them in {short(aid)}")
            continue
        own = t.own_key(aid, by, tied) or _linking(good, aid)
        if own:
            sources.append(MatchSource(asset=aid, system=(said.system if said else entry["system"]), key=own))
            if first and own != first.key:
                out.notes.append(
                    f"{', '.join(first.key)} has only {records:,} different values in {n:,} rows of {short(aid)}, so "
                    f"Gaia tells its records apart by {', '.join(own)}"
                )
            elif said is None:
                out.notes.append(f"Gaia took {', '.join(own)} as what identifies them in {short(aid)}")
        elif first:
            sources.append(first)
            counted[aid] = (n, records)
    most = max((r for _, r in counted.values()), default=0)
    for s in sources:
        n, records = counted.get(s.asset, (0, 0))
        if 0 < records <= FEW and n >= 10 * records and (most >= 5 * records or records < 5):
            out.questions.append(
                f"Does {', '.join(s.key)} say which one a row of {s.asset} is about? It has only {records:,} "
                f"different value{'' if records == 1 else 's'} in {n:,} rows."
            )
    out.plan = out.plan.model_copy(update={"sources": sources})


def _tell_apart(g: Gaia, s: MatchSource) -> tuple[int, int, int] | None:
    """(rows with a key, records, rows without one)."""
    try:
        m = matcher(g, "count", MatchPlan(sources=[s], fields=[], rules=[]))
        r = g.engine.sql(m.count_sources(s))[0]
        blank = int(r["blank"] or 0)
        return int(r["n"] or 0) - blank, int(r["records"] or 0), blank
    except NotMatchable:
        return None


def _linking(good: list[dict[str, Any]], aid: str) -> list[str]:
    return next(([r[f"column_{s}"]] for r in good for s in "ab" if r[f"table_{s}"] == aid), [])


def _wrong_column(out: Drafted, shared: list[dict[str, Any]], t: Tables) -> None:
    """A number compared by a column that has nothing in common with the other tables, while another column of the
    same table holds their numbers: a system that numbered everything again usually keeps the old number too."""
    pairs = [
        (r, (r[f"table_{x}"], r[f"column_{x}"]), (r[f"table_{y}"], r[f"column_{y}"]))
        for r in shared
        if r["codes"]
        for x, y in ("ab", "ba")
    ]
    fields = [f.model_copy(update={"columns": dict(f.columns)}) for f in out.plan.fields]
    for f in fields:
        if f.kind != "id":
            continue
        for aid, was in list(f.columns.items()):
            rest = {(a, c[0]) for a, c in f.columns.items() if a != aid and len(c) == 1}
            if len(was) != 1 or any(mine == (aid, was[0]) and other in rest for _, mine, other in pairs):
                continue
            used = {c[0] for x in fields for a, c in x.columns.items() if a == aid and len(c) == 1}
            for r, (table, column), other in pairs:
                part = r["shared"] / max(1, min(r["values_a"], r["values_b"]))
                if (
                    table == aid
                    and other in rest
                    and column not in used
                    and r["shared"] >= 3
                    and part >= SHARED
                    and (t.ratio(table, column) or 0) >= UNIQUE
                ):
                    f.columns[aid] = [column]
                    out.notes.append(
                        f"Gaia compares {f.name} by {column} in {short(aid)}: {was[0]} has nothing in common with the "
                        f"other tables, and {column} has {r['shared']:,} values in common with {other[1]} in {short(other[0])}"
                    )
                    break
    out.plan = out.plan.model_copy(update={"fields": fields})


def _identifiers(out: Drafted, good: list[dict[str, Any]], t: Tables) -> None:
    """Identifiers two tables share and the plan doesn't compare. Gaia counts the new rule like any other."""
    assets = {s.asset for s in out.plan.sources}
    fields = [f.model_copy(update={"columns": dict(f.columns)}) for f in out.plan.fields]
    rules = [r.model_copy(deep=True) for r in out.plan.rules]
    right: set[str] = set()  # fields whose columns hold the same identifiers
    sure = {p.field for r in rules if r.outcome == "same" and len(r.parts) == 1 for p in r.parts}
    for r in good:
        a, b = (r["table_a"], [r["column_a"]]), (r["table_b"], [r["column_b"]])
        if a[0] not in assets or b[0] not in assets:
            continue
        fits = [
            f
            for f in fields
            if f.columns.get(a[0], a[1]) == a[1]
            and f.columns.get(b[0], b[1]) == b[1]
            and (a[0] in f.columns or b[0] in f.columns)
        ]
        have = next((f for f in fits if f.name in right), fits[0] if fits else None)
        if have is None:
            name = _free(t.called(*_flat(a)), fields)
            have = MatchField(name=name, kind="id", columns={})
            fields.append(have)
        right.add(have.name)
        whole = have.columns.get(a[0]) == a[1] and have.columns.get(b[0]) == b[1]
        for aid, cols in (a, b):
            if aid not in have.columns:
                have.columns[aid] = cols
        if have.kind not in ("id", "email", "phone"):  # called a text or a number, but the values are codes
            have.kind = "id"
            out.notes.append(f"Gaia compares {have.name} as a number or code")
            for x in rules:
                x.parts = [
                    p.model_copy(update={"how": "exact"}) if p.field == have.name else p for p in x.parts
                ]
        common = f"{r['column_a']} in {short(a[0])} and {r['column_b']} in {short(b[0])} have {r['shared']:,} values in common"
        if have.name not in sure:
            sure.add(have.name)
            rules = [x for x in rules if x.parts != [RulePart(field=have.name)]]
            rules.insert(0, MatchRule(parts=[RulePart(field=have.name)], outcome="same"))
            out.notes.append(f"Gaia added the rule for the same {have.name}: {common}")
        elif not whole:
            out.notes.append(f"Gaia compares {have.name} in one more table: {common}")
    held = {(aid, tuple(c)) for f in fields if f.name in right for aid, c in f.columns.items()}
    for f in fields:
        if f.name not in right:  # a tax number paired with a name: the number belongs elsewhere
            f.columns = {aid: c for aid, c in f.columns.items() if (aid, tuple(c)) not in held}
    out.plan = out.plan.model_copy(update={"fields": fields, "rules": rules[:6]})


def _flat(x: tuple[str, list[str]]) -> tuple[str, str]:
    return x[0], x[1][0]


def _free(name: str, fields: list[MatchField]) -> str:
    taken = {f.name.casefold() for f in fields}
    return next(n for n in (name, *(f"{name} {i}" for i in range(2, 99))) if n.casefold() not in taken)


def _kinds(g: Gaia, out: Drafted, shared: list[dict[str, Any]]) -> None:
    """A number or code that was called something else finds nothing: compare both ways and keep what works.
    Values that are mostly letters stay words, whatever finds more."""
    codes = [{(r[f"table_{s}"], r[f"column_{s}"]) for s in "ab"} for r in shared if r["codes"]]
    doubt = [
        f
        for f in out.plan.fields
        if f.kind != "id" and any(x <= {(a, c) for a, cs in f.columns.items() for c in cs} for x in codes)
    ]
    if not doubt or len(out.plan.sources) < 2:
        return
    fields = [f.model_copy(update={"name": f"{i}", "kind": k}) for i, f in enumerate(doubt) for k in (f.kind, "id")]  # fmt: skip
    trial = MatchPlan(sources=out.plan.sources, fields=fields, rules=[])
    found = [0] * len(fields)
    try:
        for r in g.engine.sql(matcher(g, "kinds", trial).overlaps()):
            found[int(r["f"])] += min(int(r["ln"]), int(r["rn"]))
    except NotMatchable:
        return
    wrong = {
        f.name for i, f in enumerate(doubt) if found[2 * i + 1] >= 3 and found[2 * i + 1] > 2 * found[2 * i]
    }
    if not wrong:
        return
    out.notes += [f"Gaia compares {n} as a number or code, because that finds far more in common" for n in sorted(wrong)]  # fmt: skip
    fixed = [f.model_copy(update={"kind": "id"}) if f.name in wrong else f for f in out.plan.fields]
    rules = [
        r.model_copy(update={"parts": [p.model_copy(update={"how": "exact"}) if p.field in wrong else p for p in r.parts]})
        for r in out.plan.rules
    ]  # fmt: skip
    out.plan = out.plan.model_copy(update={"fields": fixed, "rules": rules})


def _names(out: Drafted, shared: list[dict[str, Any]], t: Tables) -> None:
    """Nothing identifies them, but two columns of words have a lot in common: enough to ask a person about."""
    assets = {s.asset for s in out.plan.sources}
    for r in shared:
        a, b = r["table_a"], r["table_b"]
        part = r["shared"] / max(1, min(r["values_a"], r["values_b"]))
        if r["codes"] or r["shared"] < 3 or part < 0.2 or not {a, b} <= assets:
            continue
        if min(t.ratio(a, r["column_a"]) or 0, t.ratio(b, r["column_b"]) or 0) < 0.5:
            continue  # a country or a colour is in both, and says nothing
        have = next((f for f in out.plan.fields if f.columns.get(a) == [r["column_a"]] and f.columns.get(b) == [r["column_b"]]), None)  # fmt: skip
        fields = list(out.plan.fields)
        if have is None:
            have = MatchField(
                name=_free(t.called(a, r["column_a"]), fields),
                kind="name",
                columns={a: [r["column_a"]], b: [r["column_b"]]},
            )
            fields.append(have)
        how = "similar" if have.kind in ("name", "text") else "exact"
        rule = MatchRule.model_validate({"parts": [{"field": have.name, "how": how}], "outcome": "ask"})
        out.notes.append(f"Gaia added a question for a person when {have.name} is similar")
        out.plan = out.plan.model_copy(update={"fields": fields, "rules": [rule]})
        return
