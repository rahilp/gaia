"""Keys and links read from the values, for tables whose names say nothing (D-213).

Names and meanings come first, in ``table_keys``. This is for what is left: ``_c0``, ``cca2``, ``日付``. Being unique
or having values in common can be chance, so each finding must be unlikely by chance, and it is proposed with less
confidence than ``approve all`` takes. Every statement returns counts only, never a value.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass
from itertools import combinations

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef, ColumnProfile, TableProfile, TableSchema
from gaia.domain.keys import generic_key, key_name
from gaia.domain.unfamiliar import EMPTY_WORDS, ID_WORDS, unclear_name, words
from gaia.services.container import Gaia
from gaia.services.context import APPROVED

MEASURES = {"amount", "quantity", "percentage", "flag", "free_text"}
MAX_TEXT = 100  # a longer text can be unique without identifying anything
APPROX = 0.1  # an approximate count can be this far off; the exact one decides
PARTS = 10  # columns tried together as a combined key
COMBOS = 40  # combinations counted in one statement
MIN_ROWS = 20  # with fewer rows than this almost any columns are unique together
FEW_ROWS = 5  # and any one column is
BY_CHANCE = 7.0  # repeated pairs of rows to expect if the columns were unrelated: having none is 1 in 1,000
SCREENED = 1000  # different values of a column looked up in the screening
TOGETHER = 40  # tables whose keys are looked at in one statement
ELSEWHERE = 80  # tables of other schemas looked at when no name points there
# How far a value is moved to see whether its neighbours are keys too, in units, days or seconds.
STEPS = {
    "number": (1, -1, 2, -2, 5, -5, 10, -10, 100, -100),
    "date": (1, -1, 7, -7),
    "time": (1, -1, 60, -60, 3600, -3600, 86400, -86400),
}
IN_COMMON = 0.9
SOME = 0.5  # the same name on both sides: enough to say why it isn't a link
CHANCE = 1e-3
CHANCE_ELSEWHERE = 1e-6  # for a table in another schema, more likely about something else


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def family(data_type: str) -> str:
    """Types whose values can be compared as they are."""
    t = data_type.strip().lower()
    if t.startswith(("string", "varchar", "char")):
        return "text"
    if re.match(r"(tinyint|smallint|int|integer|bigint|long|short|byte)\b", t) or re.match(
        r"decimal\(\d+,\s*0\)", t
    ):
        return "number"
    return "date" if t.startswith("date") else "time" if t.startswith("timestamp") else ""


def _measure(name: str, data_type: str, meaning: Row | None) -> bool:
    """A meaning says it is an amount or a text, not something that identifies. A draft only counts for a number
    whose name can be read: the draft of ``_c0`` is a guess, and a text's values speak for themselves."""
    if not meaning or str(meaning.get("semantic_type") or "") not in MEASURES:
        return False
    if meaning.get("status") in APPROVED:
        return True
    return family(data_type) != "text" and not unclear_name(name) and not key_name(name)


def _could_identify(p: ColumnProfile | None, data_type: str, meaning: Row | None) -> bool:
    if p is None or p.read_error or not family(data_type) or _measure(p.column_name, data_type, meaning):
        return False
    return p.distinct_count > 1 and (p.max_length or 0) <= MAX_TEXT


# --- a table's own key -----------------------------------------------------------------------------------
ABOUT_AS_TIGHT = 2  # times as many combinations: too close to say which of two keys is meant


def single_keys(
    schema: TableSchema, prof: TableProfile | None, meanings: dict[str, Row], near: float
) -> list[str]:
    """Columns with a value of their own in (almost) every row, whatever they are called. Identifiers are usually
    the first columns, and named like one, so those are tried first."""
    if prof is None or prof.row_count < FEW_ROWS:
        return []
    out = []
    for i, c in enumerate(schema.columns):
        p = prof.column(c.name)
        if (
            _could_identify(p, c.data_type, meanings.get(c.name.lower()))
            and p
            and not p.null_count
            and p.distinct_count >= near * p.row_count
        ):
            out.append((not key_name(c.name), family(c.data_type) in ("date", "time"), i, c.name))
    return [name for *_, name in sorted(out)]


def combined_keys(
    g: Gaia, schema: TableSchema, prof: TableProfile | None, meanings: dict[str, Row], near: float
) -> list[list[str]]:
    """Two or three columns that together look unique, the tightest first: the fewer combinations there could
    be, the less uniqueness is luck. Of two ids for the same team, which are about as tight, the key is the one
    the rest of the schema uses (D-221). One approximate count over the table decides which are worth an exact one."""
    if prof is None or prof.row_count < MIN_ROWS:
        return []
    n = seen = prof.row_count
    own: dict[str, int] = {}
    ranked = []
    for i, c in enumerate(schema.columns):
        p = prof.column(c.name)
        if _could_identify(p, c.data_type, meanings.get(c.name.lower())) and p and not p.null_count:
            own[c.name] = p.distinct_count
            seen = p.row_count  # the rows these counts are of: a large table is profiled from a sample
            ranked.append((not key_name(c.name), family(c.data_type) == "number", i, c.name))
    parts = [name for *_, name in sorted(ranked)[:PARTS]]
    parts.sort(key=[c.name for c in schema.columns].index)
    options: list[tuple[int, int, tuple[str, ...]]] = []
    for size in (2, 3):
        for combo in combinations(parts, size):
            space = math.prod(own[c] for c in combo)
            # rows alike in one column that the others would leave alike too, if they had nothing to do with it
            luck = min(seen * (seen / own[c] - 1) / 2 / (space / own[c]) for c in combo)
            if space >= near * seen and luck >= BY_CHANCE:
                options.append((size, space, combo))
    options = sorted(options)[:COMBOS]
    if not options:
        return []
    # Among those about as tight as the tightest, the columns other tables use too go first.
    known = _named_elsewhere(g, schema.asset, [c for c in parts if key_name(c)])
    size, space, _ = options[0]
    close = [o for o in options if o[0] == size and o[1] <= ABOUT_AS_TIGHT * space]
    close.sort(key=lambda o: -sum(c in known for c in o[2]))  # keeps the order of equals
    options = close + [o for o in options if o not in close]
    counts = ", ".join(
        f"approx_count_distinct(struct({', '.join(map(_q, combo))})) AS d{i}"
        for i, (*_, combo) in enumerate(options)
    )
    row = g.engine.sql(f"SELECT {counts} FROM {g.engine.table_name(schema.asset)}")[0]
    good = [o for i, o in enumerate(options) if int(row[f"d{i}"] or 0) >= (near - APPROX) * n]
    return [list(combo) for *_, combo in good]


def _named_elsewhere(g: Gaia, asset: AssetRef, columns: list[str]) -> set[str]:
    """The columns whose name is in another table of the same schema."""
    here, schema = asset.asset_id.lower(), asset.asset_id.rsplit(".", 1)[0].lower() + "."
    if not columns:
        return set()
    spelled = sorted({x for c in columns for x in (c, c.lower(), c.upper())})
    found = {
        str(r["column_name"]).lower()
        for r in g.store.select("gaia_profiles", {"column_name": spelled})
        if (a := str(r["asset_id"]).lower()) != here and a.startswith(schema)
    }
    return {c for c in columns if c.lower() in found}


# --- what a column points to -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Link:
    column: str
    parent: str
    parent_column: str
    named: bool  # the names point the same way
    comparable: bool  # both types are the same kind, so the values can be compared without converting them


def _bare(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def names_agree(column: str, parent: str, parent_column: str) -> bool:
    """The names say which table is meant: ``artistId`` and ``artist.id``, or one key name on both sides
    (``MBR_ID``). ``id`` in both tables says nothing."""
    if not key_name(column) or generic_key(column):
        return False
    return column.lower() == parent_column.lower() or named_after(column, parent)


def named_after(column: str, parent: str) -> bool:
    """``order_id`` and the table ``orders``."""
    told = {_bare(w) for w in words(column) if w not in EMPTY_WORDS and w not in ID_WORDS}
    table = {_bare(w) for w in words(AssetRef.parse(parent).table)}
    return bool(told) and told <= table


DATE_TEXT, WHOLE_TEXT = r"^\\d{4}-\\d{2}-\\d{2}$", r"^\\d{1,18}$"


def _sampled(g: Gaia, asset_id: str, prof: TableProfile, stacked: str, size: int, names: str) -> str:
    """Up to SCREENED different values ``v`` of each stacked column, picked by hash: the same ones every time, and
    no run of neighbours. A table too large to profile whole is sampled here too."""
    source = g.engine.table_name(AssetRef.parse(asset_id))
    if prof.sampled:
        share = min(100.0, max(0.01, 100.0 * g.cfg.profile.max_rows / max(1, prof.row_count)))
        source += f" TABLESAMPLE ({share:.4f} PERCENT) REPEATABLE (7)"
    by = names.rsplit(",", 1)[0]
    return (
        f"SELECT {names}, count(*) OVER (PARTITION BY {by}) AS d FROM (SELECT {names}, row_number() OVER "
        f"(PARTITION BY {by} ORDER BY xxhash64(v), v) AS n FROM (SELECT DISTINCT {names} FROM "
        f"(SELECT stack({size}, {stacked}) AS ({names}) FROM {source}) WHERE v IS NOT NULL)) WHERE n <= {SCREENED}"
    )


def _texts(g: Gaia, parents: list[tuple[str, str]]) -> dict[str, tuple[str, float]]:
    """What the text keys of ``parents`` hold: dates, whole numbers or text, and how many of all texts that long
    are taken."""
    out: dict[str, tuple[str, float]] = {}
    for start in range(0, len(parents), TOGETHER):
        part = parents[start : start + TOGETHER]
        for r in g.engine.sql(
            " UNION ALL ".join(
                f"SELECT {j} AS j, min(CASE WHEN {k} RLIKE '{DATE_TEXT}' THEN 1 ELSE 0 END) AS dates, "
                f"min(CASE WHEN {k} RLIKE '{WHOLE_TEXT}' THEN 1 ELSE 0 END) AS whole, count(DISTINCT {k}) AS d, "
                f"percentile_approx(length({k}), 0.5) AS size, "
                f"max(CASE WHEN {k} RLIKE '[^0-9]' THEN 1 ELSE 0 END) AS letters "
                f"FROM {g.engine.table_name(AssetRef.parse(p))} WHERE {k} IS NOT NULL"
                for j, (p, k) in enumerate((p, _q(k)) for p, k in part)
            )
        ):
            kind = "date" if int(r["dates"] or 0) else "number" if int(r["whole"] or 0) else "text"
            room = (26 if int(r["letters"] or 0) else 10) ** min(int(r["size"] or 1), 12)
            out[part[int(r["j"])][0]] = (kind, min(1.0, int(r["d"] or 0) / max(1, room)))
    return out


def _as_number(kind: str, col: str) -> str:
    if kind == "date":
        return f"CAST(datediff(try_cast({col} AS DATE), DATE'1970-01-01') AS DECIMAL(36,0))"
    if kind == "time":
        return f"CAST(unix_timestamp(try_cast({col} AS TIMESTAMP)) AS DECIMAL(36,0))"
    return f"try_cast({col} AS DECIMAL(36,0))"


def _luck(
    g: Gaia, asset_id: str, prof: TableProfile, links: list[Link], kinds: dict[str, str]
) -> dict[Link, float]:
    """The share of values that would be in the parent's key anyway. For numbers and dates it is measured: how many
    of the column's values are still keys when moved a little. A count of 37 is "in" any list of numbers from 1, and
    so is 38. For other texts it is how many of all texts that long are taken."""
    texts = _texts(g, sorted({(x.parent, x.parent_column) for x in links if kinds[x.parent] == "text"}))
    out: dict[Link, float] = {}
    moved: dict[tuple[str, str, str], Link] = {}  # (kind, column, parent)
    for x in links:
        kind, luck = texts.get(x.parent, (kinds[x.parent], 1.0))
        if kind == "text":
            out[x] = luck
        else:
            out[x] = 0.0
            moved[(kind, x.column, x.parent)] = x
    if not moved:
        return out
    # A text that isn't like the parent's ("NA") has no neighbours, and isn't in the parent either.
    columns = sorted({(kind, c) for kind, c, _ in moved})
    parents = sorted({(kind, x.parent, x.parent_column) for (kind, _, _), x in moved.items()})
    values = _sampled(
        g,
        asset_id,
        prof,
        ", ".join(f"{i}, '{kind}', {_as_number(kind, _q(c))}" for i, (kind, c) in enumerate(columns)),
        len(columns),
        "i, t, v",
    )
    steps = " ".join(
        f"WHEN '{kind}' THEN array({', '.join(map(str, STEPS[kind]))})"
        for kind in sorted({k for k, _ in columns})
    )
    # moved before the join, so the tables are matched on equal values and not compared row by row
    near = (
        f"SELECT i, t, v, d, o, CAST(v + o AS DECIMAL(36,0)) AS w FROM ({values}) "
        f"LATERAL VIEW explode(CASE t {steps} END) s AS o"
    )
    for start in range(0, len(parents), TOGETHER):
        keys = " UNION ALL ".join(
            f"SELECT {j} AS j, '{kind}' AS t, {_as_number(kind, _q(k))} AS v "
            f"FROM {g.engine.table_name(AssetRef.parse(p))}"
            for j, (kind, p, k) in enumerate(parents[start : start + TOGETHER], start)
        )
        for r in g.engine.sql(
            f"SELECT c.i, p.j, c.o, max(c.d) AS d, count(DISTINCT c.v) AS m FROM ({near}) c "
            f"JOIN ({keys}) p ON p.t = c.t AND p.v = c.w GROUP BY c.i, p.j, c.o"
        ):
            kind, column = columns[int(r["i"])]
            link = moved.get((kind, column, parents[int(r["j"])][1]))
            if link:
                out[link] = max(out[link], int(r["m"]) / int(r["d"]))
    return out


def _by_chance(d: int, m: int, luck: float) -> float:
    """The logarithm of the chance (Chernoff's bound) that ``m`` or more of ``d`` values match when each does with
    the probability ``luck``."""
    share = m / d
    luck = min(1.0, max(luck, 1e-9))
    if share <= luck:
        return 0.0
    rest = (1 - share) * math.log((1 - share) / (1 - luck)) if share < 1 else 0.0
    return -d * (share * math.log(share / luck) + rest)


def _screen(g: Gaia, asset_id: str, prof: TableProfile, links: list[Link]) -> dict[Link, tuple[int, int]]:
    """For each link, how many different values were looked up and how many the parent has. Every column and up to
    TOGETHER parents take one statement, so no pair has to be left out to keep the cost down."""
    columns = sorted({x.column for x in links})
    parents = sorted({(x.parent, x.parent_column) for x in links})
    at = {(x.column, x.parent): x for x in links}
    stacked = ", ".join(f"{i}, CAST({_q(c)} AS STRING)" for i, c in enumerate(columns))
    values = _sampled(g, asset_id, prof, stacked, len(columns), "i, v")
    out: dict[Link, tuple[int, int]] = {}
    for start in range(0, len(parents), TOGETHER):
        keys = " UNION ALL ".join(
            f"SELECT {j} AS j, CAST({_q(k)} AS STRING) AS v FROM {g.engine.table_name(AssetRef.parse(p))}"
            for j, (p, k) in enumerate(parents[start : start + TOGETHER], start)
        )
        for r in g.engine.sql(
            f"SELECT c.i, p.j, max(c.d) AS d, count(DISTINCT c.v) AS m FROM ({values}) c "
            f"JOIN ({keys}) p ON p.v = c.v GROUP BY c.i, p.j"
        ):
            link = at.get((columns[int(r["i"])], parents[int(r["j"])][0]))
            if link:
                out[link] = (int(r["d"]), int(r["m"]))
    return out


def links_by_value(
    g: Gaia,
    asset_id: str,
    schema: TableSchema,
    prof: TableProfile | None,
    meanings: dict[str, Row],
    parents: dict[str, tuple[str, str]],
    skip: set[tuple[str, str]],
) -> list[Link]:
    """Columns of ``asset_id`` whose values are found in another table's one-column key. ``parents``: table ->
    (key column, type). A pair whose names agree is
    returned even when its types differ or few values match: a person who expects the link is told why it isn't
    one. A link seen only in the values has to be one chance wouldn't produce."""
    if prof is None:
        return []
    schema_of = {p: AssetRef.parse(p).schema_.lower() for p in parents}
    here = AssetRef.parse(asset_id).schema_.lower()
    far = set(sorted(p for p in parents if schema_of[p] != here)[ELSEWHERE:])
    kinds = {c.name: family(c.data_type) for c in schema.columns} | {
        p: family(t) for p, (_, t) in parents.items()
    }
    links: list[Link] = []
    for c in schema.columns:
        p = prof.column(c.name)
        if not _could_identify(p, c.data_type, meanings.get(c.name.lower())):
            continue
        for parent, (pcol, _) in parents.items():
            if parent.lower() == asset_id.lower() or (c.name.lower(), parent.lower()) in skip:
                continue
            named = names_agree(c.name, parent, pcol)
            same = kinds[c.name] == kinds[parent]
            if parent in far and not named and c.name.lower() != pcol.lower():
                continue
            if same or "text" in (kinds[c.name], kinds[parent]):  # a number may be stored as text
                links.append(Link(c.name, parent, pcol, named, same))
    if not links:
        return []
    out: list[Link] = []
    likely: list[tuple[Link, int, int]] = []
    got = _screen(g, asset_id, prof, links)
    for x in links:
        d, m = got.get(x, (0, 0))
        if x.named:
            if m or not x.comparable:
                out.append(x)
            continue
        same_name = x.column.lower() == x.parent_column.lower() and not unclear_name(x.column)
        if d >= 2 and m >= (SOME if same_name else IN_COMMON) * d:
            likely.append((dataclasses.replace(x, named=same_name), d, m))
    luck = _luck(g, asset_id, prof, [x for x, _, _ in likely], kinds) if likely else {}
    for x, d, m in likely:
        limit = CHANCE if schema_of[x.parent] == here or x.named else CHANCE_ELSEWHERE
        if _by_chance(d, m, luck[x]) <= math.log(limit):
            out.append(x)
    return out
