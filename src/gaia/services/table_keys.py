"""Primary keys and relationships (D-166): Gaia works them out, people approve, Unity Catalog gets the constraint.

No model call: candidates come from column meanings, the table description, query-history joins, approved mapping
joins and matching key names, and every candidate is counted against the table. Only counts are kept.

A primary key the data contradicts (blank or repeated keys) is shown but can't be approved or declared. Unity
Catalog doesn't enforce the key itself, and Gaia never adds RELY, so a later duplicate can't change a query's
result. It does require the key columns to be NOT NULL, which is enforced: the card says so.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations
from typing import TYPE_CHECKING, Any

from gaia.adapters.base import ById, Row
from gaia.domain.assets import AssetRef, TableSchema
from gaia.domain.blanks import MAYBE, SURE
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.keys import (
    GROUPING_NAME,
    UNTIL_FIXED,
    approval_problem,
    checks_of,
    columns_of,
    generic_key,
    key_name,
)
from gaia.domain.scrub import scrub_error
from gaia.services import items, key_evidence
from gaia.services.container import Gaia
from gaia.services.context import APPROVED, SchemaCache, query_usage
from gaia.services.platform_writes import platform_write
from gaia.services.profiling import profile_from_rows
from gaia.services.sqlsafe import text_literal

if TYPE_CHECKING:
    from gaia.services.publish import PublishStats

log = logging.getLogger(__name__)

ITEM = "table_key"
TABLE = "gaia_table_keys"
PRIMARY, FOREIGN = "primary", "foreign"
KEYS = "gaia:keys"
WAITING = {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
MAX_COMPOSITE_TRIALS = 6  # each trial is one count over the table
NEAR_KEY = 0.95  # share of rows with their own key value for a column to be shown as "almost" the key
ONLY_VALUES = "Found from the values, not from a name or a description"
MAX_ORPHANS = 0.05  # above this it isn't a relationship worth proposing
VALUES_CONFIDENCE = 0.6  # for what only the values show: never enough for "approve all"
CHECK_TTL = timedelta(hours=24)  # a publish reuses counts this fresh; a refused one is recounted after it
TABLE_TYPES = {None, "", "MANAGED", "EXTERNAL"}  # views and pipeline tables can't be altered


@dataclass
class KeyStats:
    primary: int = 0
    foreign: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def installed(g: Gaia) -> bool:
    return g.store.table_exists(TABLE)


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def pk_id(asset_id: str) -> str:
    return f"{asset_id.lower()}#pk"


def fk_id(asset_id: str, columns: list[str], ref_asset: str) -> str:
    return f"{asset_id.lower()}#fk:{','.join(c.lower() for c in columns)}->{ref_asset.lower()}"


def _name(kind: str, asset_id: str, ref_asset: str | None = None, columns: list[str] | None = None) -> str:
    """Constraint names are unique per schema, so a relationship's name carries a short hash of what it links."""
    table = AssetRef.parse(asset_id).table.lower()
    if kind == PRIMARY:
        return f"gaia_pk_{table}"[:200]
    h = hashlib.sha256(fk_id(asset_id, columns or [], ref_asset or "").encode()).hexdigest()[:8]
    return f"gaia_fk_{table}"[:190] + f"_{h}"


# --- counting --------------------------------------------------------------------------------------------
def check_primary(g: Gaia, asset_id: str, columns: list[str]) -> dict[str, Any]:
    t = g.engine.table_name(AssetRef.parse(asset_id))
    cols = ", ".join(_q(c) for c in columns)
    blank = " OR ".join(f"{_q(c)} IS NULL" for c in columns)
    r = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT {cols}) AS d, "
        f"SUM(CASE WHEN {blank} THEN 1 ELSE 0 END) AS b FROM {t}"
    )[0]
    n, d, b = int(r["n"] or 0), int(r["d"] or 0), int(r["b"] or 0)
    return {
        "columns": columns,
        "rows": n,
        "blank_rows": b,
        "repeated_rows": max(0, n - b - d),
        "checked_at": items.now().isoformat(),
    }


def check_foreign(
    g: Gaia, asset_id: str, columns: list[str], ref_asset: str, ref_columns: list[str]
) -> dict[str, Any]:
    child, parent = (g.engine.table_name(AssetRef.parse(a)) for a in (asset_id, ref_asset))
    on = " AND ".join(f"p.k{i} = c.{_q(col)}" for i, col in enumerate(columns))
    keys = ", ".join(f"{_q(col)} AS k{i}" for i, col in enumerate(ref_columns))
    filled = " AND ".join(f"c.{_q(col)} IS NOT NULL" for col in columns)

    def one_of(texts: frozenset[str]) -> str:
        values = ", ".join(map(text_literal, sorted(texts)))
        return " OR ".join(f"lower(trim(CAST(c.{_q(col)} AS STRING))) IN ({values})" for col in columns)

    r = g.engine.sql(
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN p.k0 IS NULL THEN 1 ELSE 0 END) AS o, "
        f"SUM(CASE WHEN p.k0 IS NULL AND ({one_of(SURE)}) THEN 1 ELSE 0 END) AS b, "
        f"SUM(CASE WHEN p.k0 IS NULL AND ({one_of(MAYBE)}) THEN 1 ELSE 0 END) AS m FROM {child} c "
        f"LEFT JOIN (SELECT DISTINCT {keys} FROM {parent}) p ON {on} WHERE {filled}"
    )[0]
    # "\\N" or an empty text is a blank, not a broken link. "NA" may be Namibia, so it stays a row without a match,
    # and the reason names it (D-214).
    n, orphans, blanks = int(r["n"] or 0), int(r["o"] or 0), int(r.get("b") or 0)
    out: dict[str, Any] = {
        "columns": columns,
        "rows": n - blanks,
        "orphan_rows": orphans - blanks,
        "checked_at": items.now().isoformat(),
    }
    if blanks:
        out["blank_text_rows"] = blanks
    if r.get("m"):
        out["maybe_blank_rows"] = int(r["m"])
    return out


def _clean(c: dict[str, Any]) -> bool:
    return bool(c["rows"]) and not c.get("blank_rows") and not c.get("repeated_rows")


# --- primary keys ----------------------------------------------------------------------------------------
def _key_like(schema: TableSchema, meanings: dict[str, Row]) -> list[str]:
    """Columns that could be part of a key, by approved or draft meaning and by name; never an amount that
    happens to be unique."""
    out = []
    for c in schema.columns:
        kind = str((meanings.get(c.name.lower()) or {}).get("semantic_type") or "")
        if kind in ("identifier", "foreign_key") or (kind in ("", "code", "other") and key_name(c.name)):
            out.append(c.name)
    return out


def _meanings(g: Gaia, asset_id: str) -> dict[str, Row]:
    return {
        str(r["column_name"]).lower(): r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
        if r["status"] not in (Status.REJECTED.value, Status.RETIRED.value)
    }


def find_primary(g: Gaia, asset_id: str, schema: TableSchema) -> tuple[dict[str, Any], list[str]] | None:
    """The best key and why, or the closest one that isn't clean; None when nothing comes near."""
    names = {c.name.lower(): c.name for c in schema.columns}
    meanings = _meanings(g, asset_id)
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    desc = (
        items.get_current(g.store, "table_description", asset_id)
        if g.store.table_exists("gaia_table_descriptions")
        else None
    )
    described = [
        names[str(k).lower()]
        for k in (items.loads((desc or {}).get("key_columns_json"), []) or [])
        if str(k).lower() in names
    ]
    like = _key_like(schema, meanings)

    def ratio(col: str) -> float:
        """Share of all rows with a value of their own in ``col``, from the profile (1.0 when unprofiled)."""
        p = prof.column(col) if prof else None
        return p.distinct_count / p.row_count if p and p.row_count else (0.0 if prof else 1.0)

    trials: list[tuple[list[str], str]] = []
    if described:
        trials.append((described, "the table description names it as the key"))
    single = sorted(
        (c for c in like if ratio(c) >= NEAR_KEY),
        key=lambda c: (meanings.get(c.lower(), {}).get("semantic_type") != "identifier", like.index(c)),
    )
    trials += [([c], f"{c} looks like an identifier and is unique") for c in single[:3]]
    # Combined keys (an order number plus a line number), the most distinguishing columns first.
    parts = sorted(like, key=lambda c: -ratio(c))[:4]
    combos = [list(x) for size in (2, 3) for x in combinations(parts, size)]
    trials += [
        (sorted(c, key=like.index), "these columns together identify each row")
        for c in combos[:MAX_COMPOSITE_TRIALS]
    ]
    best: tuple[dict[str, Any], list[str]] | None = None
    named = False
    seen: set[frozenset[str]] = set()
    for cols, why in trials:
        key = frozenset(c.lower() for c in cols)
        if key in seen:
            continue
        seen.add(key)
        c = check_primary(g, asset_id, cols)
        if _clean(c):
            return c, [why, f"all {c['rows']:,} rows have their own value"]
        own = 1 - (c["blank_rows"] + c["repeated_rows"]) / c["rows"] if c["rows"] else 0.0
        if own >= NEAR_KEY and best is None:
            best = c, [why.replace(" and is unique", "")]
            if all(key_name(x) for x in cols) and not (
                c["repeated_rows"] and _key_elsewhere(g, asset_id, cols)
            ):
                # A column named like the key, with a few blanks or repeats, is still the key: people need to hear
                # that the data has to be fixed, not that some other column (an email) happens to be unique.
                named = True
    if named:
        return best
    # Nothing named like a key is one: ask the values (D-213).
    by_value = [
        ([x], f"{ONLY_VALUES}. {x} has a different value in every row")
        for x in key_evidence.single_keys(schema, prof, meanings, NEAR_KEY)[:3]
    ]
    found = _first_clean(g, asset_id, by_value, seen)
    if not found and best is not None:
        return best
    if not found:
        combined = key_evidence.combined_keys(g, schema, prof, meanings, NEAR_KEY)[:MAX_COMPOSITE_TRIALS]
        found = _first_clean(
            g,
            asset_id,
            [(x, f"{ONLY_VALUES}. {', '.join(x)} together differ in every row") for x in combined],
            seen,
        )
    return found


def _key_elsewhere(g: Gaia, asset_id: str, cols: list[str]) -> bool:
    """Another table has this column with a value of its own in every row: here, where values repeat, it points
    there (a payment's ``order_id``) and nothing has to be fixed."""
    if len(cols) != 1:
        return False
    col = cols[0]
    for name in dict.fromkeys((col, col.lower(), col.upper())):
        for r in g.store.select("gaia_profiles", {"column_name": name}):
            other = str(r["asset_id"])
            prof = (
                profile_from_rows(AssetRef.parse(other), [r]) if other.lower() != asset_id.lower() else None
            )
            p = prof.column(name) if prof else None
            if p is None or p.null_count or p.distinct_count < NEAR_KEY * p.row_count:
                continue
            if _clean(check_primary(g, other, [name])):
                return True
    return False


def _which(parent: str, key: list[str], asset_id: str, likely: dict[str, list[str]]) -> bool:
    """``parent`` is the table a key's name means. Several tables can have the key, even if the data of one doesn't
    allow it yet (members and their addresses): then it is the one the key is named after, or a guess."""
    low = [c.lower() for c in key]
    holders = [t for t, k in likely.items() if k == low and t != asset_id.lower()]
    if len(holders) <= 1:
        return True
    after = [t for t in holders if any(key_evidence.named_after(c, t) for c in key)]
    return after == [parent.lower()]


def _first_clean(
    g: Gaia, asset_id: str, trials: list[tuple[list[str], str]], seen: set[frozenset[str]]
) -> tuple[dict[str, Any], list[str]] | None:
    for cols, why in trials:
        if frozenset(c.lower() for c in cols) in seen:
            continue
        c = check_primary(g, asset_id, cols)
        if _clean(c):
            return {**c, "by_value": True}, [why, f"all {c['rows']:,} rows have their own value"]
    return None


# --- relationships ---------------------------------------------------------------------------------------
def _parents(g: Gaia, asset_ids: list[str]) -> dict[str, list[str]]:
    """Table -> its primary key: declared in the catalog, or a clean one Gaia proposed that wasn't turned down."""
    out: dict[str, list[str]] = {}
    ours = {
        str(r["asset_id"]).lower(): r for r in g.store.select(TABLE, {"kind": PRIMARY, "is_current": True})
    }
    for aid in asset_ids:
        cols = list(g.collector.primary_key(AssetRef.parse(aid)))
        r = ours.get(aid.lower())
        if not cols and r and r["status"] in (*WAITING, *APPROVED) and not approval_problem(r):
            cols = columns_of(r)
        if cols:
            out[aid] = cols
    return out


def _joins_seen(g: Gaia, asset_id: str, schemas: SchemaCache) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """(other table, its column) -> [(this table's column, evidence)], from query history and approved joins."""
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for j in query_usage(g, AssetRef.parse(asset_id), schemas).joins:
        out.setdefault((j.other_asset.lower(), j.other_column.lower()), []).append(
            (j.column, f"joined on {j.column} = {j.other_column} in {j.count} queries")
        )
    if g.store.table_exists("gaia_map_joins"):
        for r in g.store.select("gaia_map_joins", {"is_current": True, "status": APPROVED}):
            for pair in items.loads(r.get("keys_json"), []) or []:
                if not isinstance(pair, list | tuple) or len(pair) != 2:
                    continue
                left, right = str(r["left_asset"]), str(r["right_asset"])
                for (a, ac), (b, bc) in (
                    ((left, pair[0]), (right, pair[1])),
                    ((right, pair[1]), (left, pair[0])),
                ):
                    if a.lower() == asset_id.lower():
                        out.setdefault((b.lower(), str(bc).lower()), []).append(
                            (str(ac), "an approved mapping joins these tables on it")
                        )
    return out


def _candidates(g: Gaia, parents: dict[str, list[str]]) -> dict[str, list[str]]:
    """Every table's likely key (lower-case names), the ones the data doesn't allow yet included."""
    out = {
        str(r["asset_id"]).lower(): [c.lower() for c in columns_of(r)]
        for r in g.store.select(TABLE, {"kind": PRIMARY, "is_current": True})
        if r["status"] in (*WAITING, *APPROVED)
    }
    return out | {k.lower(): [c.lower() for c in v] for k, v in parents.items()}


def _match_tables(g: Gaia) -> set[str]:
    """The tables that say which records are the same thing."""
    from gaia.services.matching import sets

    return {t.lower() for t in sets.output_tables(g)} if sets.installed(g) else set()


def find_foreign(
    g: Gaia,
    asset_id: str,
    parents: dict[str, list[str]],
    schemas: SchemaCache,
) -> list[tuple[str, dict[str, Any], list[str], bool]]:
    """(referenced table, counts, evidence, seen in a join) for each relationship from ``asset_id``."""
    matches = _match_tables(g)
    if asset_id.lower() in matches:
        return []  # source_key holds the keys of every system together, so it points to no one table
    mine = {k.lower(): (k, v) for k, v in (schemas.columns(asset_id) or {}).items()}
    seen = _joins_seen(g, asset_id, schemas)
    likely = _candidates(g, parents)
    own_key = likely.get(asset_id.lower(), [])
    own_clean = any(p.lower() == asset_id.lower() for p in parents)
    declared = {
        (tuple(c.lower() for c in cols), ref.lower())
        for _, cols, ref, _ in g.collector.foreign_keys(AssetRef.parse(asset_id))
    }
    copies: set[str] | None = None
    out: list[tuple[str, dict[str, Any], list[str], bool]] = []

    def add(parent: str, pcols: list[str], cols: list[str], evidence: list[str], how: str) -> None:
        """Count it, and keep it, keep it with the reason it can't be used, or drop it."""
        ptypes = {k.lower(): v for k, v in (schemas.columns(parent) or {}).items()}
        types = [
            (mine[c.lower()][1], str(ptypes.get(p.lower(), ""))) for c, p in zip(cols, pcols, strict=True)
        ]
        if (tuple(c.lower() for c in cols), parent.lower()) in declared:
            return
        if parent.lower() in matches and how != JOINED:
            return  # its record_id is worked out from a record and is no table's number
        if any(key_evidence.family(a) != key_evidence.family(b) for a, b in types if a.lower() != b.lower()):
            c = _other_types(cols, pcols, parent, types)
            if how == VALUES:
                c["by_value"] = True  # the values are in the other table, written as another type
            out.append((parent, c, evidence, how == JOINED))
            return
        same_key = [x.lower() for x in cols] == own_key
        if same_key and not own_clean:
            return  # the other direction may be the right one once this table's key is clean
        c = check_foreign(g, asset_id, cols, parent, pcols)
        if not c["rows"]:
            return
        share = c["orphan_rows"] / c["rows"]
        if share > MAX_ORPHANS:
            # Someone who knows the names or the queries expects this link: say why it isn't one.
            if how == VALUES or c["orphan_rows"] == c["rows"]:
                return
            c["problem"] = (
                f"{c['orphan_rows']:,} of {c['rows']:,} rows with a value in {', '.join(cols)} ({share:.0%}) have no "
                f"match in {AssetRef.parse(parent).table}, so this isn't a safe link. Check whether rows are missing "
                "there, or whether the values are written differently."
            )
        elif same_key:
            # Both keys are the same columns: point from the table whose rows are all found in the other.
            back = check_foreign(g, parent, pcols, asset_id, cols)
            if (c["orphan_rows"], c["rows"], asset_id.lower()) > (
                back["orphan_rows"],
                back["rows"],
                parent.lower(),
            ):
                return
        if any(a.lower() != b.lower() for a, b in types) and "problem" not in c:
            c["problem"] = (
                f"The values match, but {_typed(cols, [a for a, _ in types])} and "
                f"{_typed(pcols, [b for _, b in types])} have different types, and Unity Catalog only links columns "
                "of the same type. Joins still work."
            )
            c["joinable"] = True
        if how == VALUES:
            c["by_value"] = True
        if c.get("blank_text_rows"):
            evidence = [
                *evidence,
                f"{c['blank_text_rows']:,} rows hold an empty text, NULL or similar instead of a blank; not counted",
            ]
        if c.get("maybe_blank_rows"):
            evidence = [
                *evidence,
                f"{c['maybe_blank_rows']:,} of the rows without a match hold a text such as NA, which may mean no value",
            ]
        out.append((parent, c, evidence, how == JOINED))

    for parent, pcols in parents.items():
        if parent.lower() == asset_id.lower():
            continue
        if len(pcols) == 1:  # a table can point to the same one more than once: from and to
            for col in _joined_columns(seen.get((parent.lower(), pcols[0].lower()), [])):
                if col[0].lower() in mine and not GROUPING_NAME.search(pcols[0]):
                    add(parent, pcols, [mine[col[0].lower()][0]], [col[1]], JOINED)
        if any(p.lower() == parent.lower() and joined for p, _, _, joined in out):
            continue
        cols: list[str] = []
        evidence: list[str] = []
        joined = False
        for pc in pcols:
            hit = max(seen.get((parent.lower(), pc.lower()), []), key=lambda h: h[1], default=None)
            got = mine.get((hit[0] if hit else pc).lower())
            if got is None:
                break
            cols.append(got[0])
            if hit:
                evidence.append(hit[1])
                joined = joined or not GROUPING_NAME.search(pc)
        if len(cols) != len(pcols):
            continue
        if not joined:
            # Only the names match: it takes a real key column, and not a copy of the same rows.
            if not any(key_name(c) and not generic_key(c) and not GROUPING_NAME.search(c) for c in pcols):
                continue
            # Two tables with this key (members and their addresses): which one is meant is a guess.
            if not _which(parent, pcols, asset_id, likely):
                continue
            if copies is None:
                copies = _copies(g, asset_id)
            if parent.lower() in copies:
                continue
            evidence.append(f"both tables have {', '.join(cols)}")
        add(parent, pcols, cols, evidence, JOINED if joined else NAMED)

    # What neither queries nor equal names showed: a name that says the other table, or only the values (D-213).
    schema = schemas.get(asset_id)
    if schema is None or not parents:
        return out
    if copies is None:
        copies = _copies(g, asset_id)
    ones = {
        p: (c[0], str({k.lower(): v for k, v in (schemas.columns(p) or {}).items()}.get(c[0].lower(), "")))
        for p, c in parents.items()
        if len(c) == 1 and p.lower() not in copies
    }
    done = {(c["columns"][0].lower(), p.lower()) for p, c, _, _ in out if len(c["columns"]) == 1}
    linked = {c["columns"][0].lower() for _, c, _, _ in out if len(c["columns"]) == 1 and "problem" not in c}
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    links = key_evidence.links_by_value(g, asset_id, schema, prof, _meanings(g, asset_id), ones, done)
    named = {x.column.lower() for x in links if x.named}
    for x in links:
        key = x.column.lower()
        # Another table has this key too, even if its data doesn't allow it yet: which one is meant is a guess.
        if (
            x.named
            and key == x.parent_column.lower()
            and not _which(x.parent, [x.parent_column], asset_id, likely)
        ):
            continue
        if x.named:
            add(
                x.parent,
                [x.parent_column],
                [x.column],
                [_why_named(x)],
                NAMED,
            )
            continue
        if key in linked or key in named or own_key == [key]:
            continue  # its link is known, or it is this table's own key
        others = [y.parent for y in links if y.column == x.column and y.parent != x.parent]
        why = [
            f"{ONLY_VALUES}. The values of {x.column} are in {AssetRef.parse(x.parent).table}.{x.parent_column}"
        ]
        if others:
            why.append(f"They are also in {', '.join(AssetRef.parse(o).table for o in others[:3])}")
        add(x.parent, [x.parent_column], [x.column], why, VALUES)
    return out


JOINED, NAMED, VALUES = "joined", "named", "values"  # what a relationship was found by


def _why_named(x: key_evidence.Link) -> str:
    if x.column.lower() == x.parent_column.lower():
        return f"both tables have {x.column}, and the values match"
    return f"{x.column} names the table {AssetRef.parse(x.parent).table}"


def _joined_columns(hits: list[tuple[str, str]]) -> list[tuple[str, str]]:
    best: dict[str, tuple[str, str]] = {}
    for col, why in hits:
        if col.lower() not in best or why > best[col.lower()][1]:
            best[col.lower()] = (col, why)
    return list(best.values())


def _copies(g: Gaia, asset_id: str) -> set[str]:
    """Tables this one is made from or feeds: sharing rows with them links nothing."""
    lin = g.collector.lineage(AssetRef.parse(asset_id), g.cfg.context.lineage_hops)
    return {t.lower() for t in (*lin.upstream_tables, *lin.downstream_tables)}


def _typed(cols: list[str], types: list[str]) -> str:
    return ", ".join(f"{c} ({t})" for c, t in zip(cols, types, strict=True))


def _other_types(
    cols: list[str], pcols: list[str], parent: str, types: list[tuple[str, str]]
) -> dict[str, Any]:
    return {
        "columns": cols,
        "rows": 0,
        "orphan_rows": 0,
        "checked_at": items.now().isoformat(),
        "problem": (
            f"{_typed(cols, [a for a, _ in types])} and {AssetRef.parse(parent).table}'s "
            f"{_typed(pcols, [b for _, b in types])} are different kinds of value, so they can't be compared as they "
            "are. Convert one of them first."
        ),
    }


# --- proposing -------------------------------------------------------------------------------------------
def _draft(
    g: Gaia,
    kind: str,
    asset_id: str,
    checks: dict[str, Any],
    evidence: list[str],
    confidence: float,
    ref_asset: str | None = None,
    ref_columns: list[str] | None = None,
) -> tuple[Row | None, Row] | None:
    """(the version there is, the new one) to save, or None when there is nothing new to say."""
    cols = list(checks["columns"])
    kid = pk_id(asset_id) if kind == PRIMARY else fk_id(asset_id, cols, ref_asset or "")
    cur = items.get_current(g.store, ITEM, kid)
    if cur is not None and not (cur["status"] == Status.SUPERSEDED.value and cur.get("proposed_by") == KEYS):
        if cur["status"] not in WAITING or cur.get("proposed_by") != KEYS:
            aside = cur["status"] == Status.REJECTED.value and cur.get("review_note") == UNTIL_FIXED
            if not aside or checks.get("problem") or (kind == PRIMARY and not _clean(checks)):
                return None  # a person decided, or is deciding on something they wrote
        old = checks_of(cur)
        facts = ("blank_rows", "repeated_rows", "orphan_rows")
        if columns_of(cur) == cols and all(old.get(k) == checks.get(k) for k in facts):
            return None
    row: Row = {
        "key_id": kid,
        "asset_id": asset_id,
        "kind": kind,
        "columns_json": items.dumps(cols),
        "ref_asset": ref_asset,
        "ref_columns_json": items.dumps(ref_columns) if ref_columns else None,
        "constraint_name": _name(kind, asset_id, ref_asset, cols),
        "checks_json": items.dumps(checks),
        "not_null_set_json": None,
        "status": Status.PROPOSED.value,
        "confidence": confidence,
        "evidence_json": items.dumps(evidence[:6]),
        "proposed_by": KEYS,
        "proposed_at": items.now(),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    row["rationale"] = approval_problem(row)
    return cur, row


NO_LONGER = "Gaia looked again and no longer suggests this link."


def _drop_unusable(g: Gaia, asset_id: str, found: set[str]) -> None:
    """A suggested link nobody could approve, which Gaia itself no longer suggests, stops waiting."""
    for r in g.store.select(TABLE, {"kind": FOREIGN, "is_current": True, "status": sorted(WAITING)}):
        if (
            str(r["asset_id"]).lower() == asset_id.lower()
            and str(r["key_id"]) not in found
            and r.get("proposed_by") == KEYS
            and not r.get("review_note")
            and approval_problem(r)
        ):
            items.set_status(
                g.store,
                ITEM,
                r,
                Status.SUPERSEDED,
                actor=KEYS,
                actor_type=ActorType.SERVICE,
                extra={"review_note": NO_LONGER},
                check=False,
            )


def _save(g: Gaia, kind: str, drafts: list[tuple[Row | None, Row]]) -> int:
    """Save the drafted keys of all tables together (D-246). Returns how many went in."""
    once = {str(row["key_id"]): (cur, row) for cur, row in drafts}
    saved = items.add_versions(
        g.store,
        ITEM,
        list(once.values()),
        actor=KEYS,
        actor_type=ActorType.SERVICE,
        action=f"propose:{kind}_key",
    )
    return sum(saved)


def _sig(*parts: Any) -> str:
    return hashlib.sha256(items.dumps(parts).encode()).hexdigest()[:16]


def propose_keys(g: Gaia, *, asset_ids: list[str] | None = None, force: bool = False) -> KeyStats:
    """The job step, after meanings and descriptions: primary keys first, then the relationships that point at
    them. A table is counted again only when its profile, its meanings or the keys around it changed."""
    stats = KeyStats()
    if not g.cfg.keys.propose or not installed(g):
        return stats
    schemas = SchemaCache(g)
    assets = [
        r
        for r in g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")
        if r.get("last_profiled_at") and schemas.get(str(r["asset_id"])) is not None
    ]
    assets = [
        r for r in assets if getattr(schemas.get(str(r["asset_id"])), "table_type", None) in TABLE_TYPES
    ]
    wanted = {a.lower() for a in asset_ids} if asset_ids else None
    todo = [r for r in assets if wanted is None or str(r["asset_id"]).lower() in wanted]
    before = {str(r["asset_id"]): items.loads(r.get("keys_signature"), {}) or {} for r in assets}
    after = {k: dict(v) for k, v in before.items()}
    base = {str(r["asset_id"]): _sig(r.get("profile_signature"), r.get("meaning_signature")) for r in assets}
    drafts: list[tuple[Row | None, Row]] = []
    for r in todo:
        aid = str(r["asset_id"])
        if not force and before[aid].get("pk") == base[aid]:
            stats.skipped += 1
            continue
        try:
            schema = schemas.get(aid)
            if schema is not None and not g.collector.primary_key(AssetRef.parse(aid)):
                found = find_primary(g, aid, schema)
                if found:
                    c, why = found
                    conf = 0.4 if not _clean(c) else (0.95 if len(c["columns"]) == 1 else 0.85)
                    conf = min(conf, VALUES_CONFIDENCE) if c.get("by_value") else conf
                    if drafted := _draft(g, PRIMARY, aid, c, why, conf):
                        drafts.append(drafted)
            after[aid]["pk"] = base[aid]
        except Exception as e:  # one table must not stop the run
            log.warning("no key worked out for %s: %s", aid, scrub_error(e))
            stats.errors.append(f"{aid} key: {scrub_error(e)}")
    stats.primary += _save(g, PRIMARY, drafts)
    drafts = []
    parents = _parents(g, [str(r["asset_id"]) for r in assets])
    around = _sig(sorted((k, v, base[k]) for k, v in parents.items()))
    for r in todo:
        aid = str(r["asset_id"])
        want = _sig(base[aid], around, "without match tables")
        if force or before[aid].get("fk") != want:
            try:
                links = find_foreign(g, aid, parents, schemas)
                _drop_unusable(g, aid, {fk_id(aid, c["columns"], ref) for ref, c, _, _ in links})
                for ref, c, why, joined in links:
                    conf = (0.95 if joined else 0.8) - (0.1 if c["orphan_rows"] else 0.0)
                    conf = (
                        0.4
                        if c.get("problem")
                        else min(conf, VALUES_CONFIDENCE)
                        if c.get("by_value")
                        else conf
                    )
                    if drafted := _draft(g, FOREIGN, aid, c, why, round(conf, 2), ref, parents[ref]):
                        drafts.append(drafted)
                after[aid]["fk"] = want
            except Exception as e:
                log.warning("no relationships worked out for %s: %s", aid, scrub_error(e))
                stats.errors.append(f"{aid} relationships: {scrub_error(e)}")
    stats.foreign += _save(g, FOREIGN, drafts)
    # only once the drafts are saved: a run that stopped before counts these tables again
    counted = {a: items.dumps(after[a]) for a in (str(r["asset_id"]) for r in todo) if after[a] != before[a]}
    if counted:
        g.store.update(
            "gaia_assets", {"keys_signature": ById("asset_id", counted)}, {"asset_id": sorted(counted)}
        )
    return stats


# --- publishing ------------------------------------------------------------------------------------------
def _same(a: list[str], b: list[str]) -> bool:
    return [x.lower() for x in a] == [x.lower() for x in b]


def _fresh(checks: dict[str, Any], columns: list[str]) -> bool:
    try:
        at = datetime.fromisoformat(str(checks["checked_at"]))
    except (KeyError, ValueError):
        return False
    return _same(list(checks.get("columns") or []), columns) and items.now() - at < CHECK_TTL


def _kept(g: Gaia, row: Row, why: str) -> Row:
    from gaia.services.publish import PUBLISHER

    return items.set_fields(
        g.store, ITEM, row, {"publish_error": why}, actor=PUBLISHER, action="publish_error"
    )


def live_columns(g: Gaia, row: Row) -> list[str] | None:
    """The columns of the constraint Gaia named, as the catalog has it now; None when it isn't there."""
    asset = AssetRef.parse(row["asset_id"])
    if row["kind"] == PRIMARY:
        name, cols = g.publisher.get_primary_key(asset)
        return cols if name and name.lower() == str(row["constraint_name"]).lower() else None
    for name, cols, _, _ in g.collector.foreign_keys(asset):
        if name.lower() == str(row["constraint_name"]).lower():
            return cols
    return None


def publish_key(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    """Declare an approved key. What isn't possible yet stays approved with the reason; the sweep tries again."""
    from gaia.services.publish import PUBLISHER, PublishStats, text_hash

    stats = stats or PublishStats()
    if not g.cfg.keys.write_to_catalog:
        return row  # kept in Gaia only
    asset, cols = AssetRef.parse(row["asset_id"]), columns_of(row)
    primary = row["kind"] == PRIMARY
    ref = None if primary else AssetRef.parse(row["ref_asset"])
    ref_cols = [] if primary else [str(c) for c in items.loads(row.get("ref_columns_json"), []) or []]
    not_null: list[str] = [str(c) for c in items.loads(row.get("not_null_set_json"), []) or []]
    try:
        known = {c.name.lower() for c in g.collector.describe(asset).columns}
        if missing := [c for c in cols if c.lower() not in known]:
            return _kept(g, row, f"{asset.table} has no column {', '.join(missing)}.")
        ours = live_columns(g, row)
        declared = ours is not None and _same(ours, cols)
        if primary and ours is None and (theirs := g.publisher.get_primary_key(asset)[1]):
            return _kept(
                g, row, f"The table already declares a primary key ({', '.join(theirs)}); Gaia kept it."
            )
        if ref is not None and not _same(g.collector.primary_key(ref), ref_cols):
            return _kept(
                g,
                row,
                f"Waiting for {ref.table}'s primary key ({', '.join(ref_cols)}) to be approved and published.",
            )
        if not declared:
            checks = checks_of(row)
            if not _fresh(checks, cols):
                checks = (
                    check_primary(g, asset.asset_id, cols)
                    if primary
                    else check_foreign(g, asset.asset_id, cols, str(row["ref_asset"]), ref_cols)
                )
                row = items.set_fields(
                    g.store,
                    ITEM,
                    row,
                    {"checks_json": items.dumps(checks)},
                    actor=PUBLISHER,
                    action="check_key",
                )
            if problem := approval_problem(row):
                return _kept(g, row, problem)
            if not items.unchanged(g.store, ITEM, row):
                return row  # decided or replaced since this run read it: nothing is declared (D-283)
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type=ITEM,
                entity_id=str(row["key_id"]),
                op=f"add_{row['kind']}_key",
                target={"object": asset.asset_id, "kind": "constraint", "version": row["version"]},
                before={"columns": ours},
                intended={
                    "name": row["constraint_name"],
                    "columns": cols,
                    "references": row.get("ref_asset"),
                },
            ) as w:
                if ours is not None:  # Gaia's own, on other columns: replaced
                    g.publisher.drop_constraint(asset, str(row["constraint_name"]))
                if ref is None:
                    for c in g.publisher.nullable_columns(asset, cols):
                        g.publisher.set_not_null(asset, c, True)
                        if c not in not_null:
                            not_null.append(c)
                        w.note(not_null_set=list(not_null))
                    g.publisher.add_primary_key(asset, str(row["constraint_name"]), cols)
                else:
                    g.publisher.add_foreign_key(asset, str(row["constraint_name"]), cols, ref, ref_cols)
    except Exception as e:
        row = items.set_fields(
            g.store,
            ITEM,
            row,
            {
                "publish_error": scrub_error(e, 1000),
                "not_null_set_json": items.dumps(not_null) if not_null else None,
            },
            actor=PUBLISHER,
            action="publish_error",
        )
        stats.failed += 1
        stats.errors.append(f"{row['asset_id']} key: {scrub_error(e)}")
        return row
    for h in items.history(g.store, ITEM, row["key_id"]):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(
                g.store, ITEM, h, Status.SUPERSEDED, actor=PUBLISHER, actor_type=ActorType.SERVICE
            )
    stats.published += 1
    done = items.set_published(
        g.store,
        ITEM,
        row,
        actor=PUBLISHER,
        extra={
            "published_at": items.now(),
            "published_hash": text_hash(items.dumps(cols)),
            "publish_error": None,
            "not_null_set_json": items.dumps(not_null) if not_null else None,
        },
    )
    if primary:  # relationships that were waiting for this key
        for r in g.store.select(
            TABLE, {"kind": FOREIGN, "is_current": True, "status": Status.APPROVED.value}
        ):
            if str(r["ref_asset"]).lower() == asset.asset_id.lower():
                publish_key(g, r, stats)
    return done


def _made_not_null(g: Gaia, r: Row) -> list[str]:
    """The columns Gaia made NOT NULL for this key. A key that was retired, or whose approval was undone, while
    Gaia was still declaring it doesn't hold them itself: the version before it got them a moment later (D-283)."""
    own = [str(c) for c in items.loads(r.get("not_null_set_json"), []) or []]
    if own or int(r["version"]) < 2:
        return own
    before = g.store.select(TABLE, {"key_id": r["key_id"], "version": int(r["version"]) - 1}, limit=1)
    if before and before[0]["status"] == Status.PUBLISHED.value:
        return [str(c) for c in items.loads(before[0].get("not_null_set_json"), []) or []]
    return own


def withdraw_keys(g: Gaia, stats: PublishStats) -> None:
    """Retired keys, and keys whose approval was undone, leave the catalog, and columns Gaia made NOT NULL accept blanks again. Relationships go
    first: Unity Catalog won't drop a key something still points at, and Gaia never cascades."""
    from gaia.services.publish import PUBLISHER

    if not installed(g):
        return
    waiting = [Status.PROPOSED.value, Status.NEEDS_OWNER.value]
    rows = [
        *g.store.select(TABLE, {"is_current": True, "status": Status.RETIRED.value}),
        *g.store.select(TABLE, {"is_current": True, "status": waiting, "review_note": items.UNDONE}),
    ]
    for r in sorted(rows, key=lambda r: r["kind"] == PRIMARY):
        asset = AssetRef.parse(r["asset_id"])
        try:
            live = live_columns(g, r)
            if live is None:
                continue
            not_null = _made_not_null(g, r)
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type=ITEM,
                entity_id=str(r["key_id"]),
                op=f"drop_{r['kind']}_key",
                target={"object": asset.asset_id, "kind": "constraint"},
                before={"name": r["constraint_name"], "columns": live},
                intended={"allow_blank": not_null},
            ):
                g.publisher.drop_constraint(asset, str(r["constraint_name"]))
                for c in not_null:
                    g.publisher.set_not_null(asset, c, False)
            stats.withdrawn += 1
        except Exception as e:
            stats.errors.append(f"{r['asset_id']} key: {scrub_error(e)}")


# --- drift -----------------------------------------------------------------------------------------------
REMOVED = (
    "This key was published, but it's no longer on the table: someone removed it, or the table was rebuilt. "
    "Approve to declare it again, or reject to leave it off."
)


def _after_rebuild(g: Gaia, row: Row) -> Row:
    """The key as it is once what Gaia's own build took off the table is put back. A key somebody else took off
    stays off."""
    from gaia.services.publish import put_back_texts

    try:
        put_back_texts(g, str(row["asset_id"]))
    except Exception as e:
        log.warning("texts of %s not put back: %s", row["asset_id"], scrub_error(e))
    return items.get_current(g.store, ITEM, str(row["key_id"])) or row


def detect_key_drift(g: Gaia) -> tuple[int, list[str]]:
    """(published keys checked, those gone from the catalog). A missing key goes back to review."""
    if not installed(g) or not g.cfg.keys.write_to_catalog:
        return 0, []
    rows = g.store.select(TABLE, {"is_current": True, "status": Status.PUBLISHED.value})
    gone = []
    for r in rows:
        try:
            live = live_columns(g, r)
        except Exception as e:  # unreadable isn't removed
            log.warning("couldn't read the keys of %s: %s", r["asset_id"], scrub_error(e))
            continue
        if live is not None and _same(live, columns_of(r)):
            continue
        if live is None:
            r = _after_rebuild(g, r)
            try:
                back = r["status"] != Status.PUBLISHED.value or live_columns(g, r) is not None
            except Exception as e:
                log.warning("couldn't read the keys of %s: %s", r["asset_id"], scrub_error(e))
                continue
            if back:  # Gaia's own build took it off, and it is declared again or says why it can't be
                continue
        items.set_status(
            g.store, ITEM, r, Status.SUPERSEDED, actor="gaia:drift", actor_type=ActorType.SERVICE
        )
        items.add_version(
            g.store,
            ITEM,
            r,
            {
                **r,
                "status": Status.PROPOSED.value,
                "evidence_json": items.dumps([REMOVED, *(items.loads(r.get("evidence_json"), []) or [])][:6]),
                "rationale": None,
                "proposed_by": "drift:unknown",
                "proposed_at": items.now(),
                "reviewer": None,
                "reviewed_at": None,
                "review_note": None,
                "published_at": None,
                "published_hash": None,
                "publish_error": None,
            },
            actor="gaia:drift",
            actor_type=ActorType.SERVICE,
            action="drift_proposal",
        )
        gone.append(str(r["key_id"]))
    return len(rows), gone
