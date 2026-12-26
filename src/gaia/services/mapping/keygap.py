"""A key that doesn't identify one row, and the column that is missing from it.

A customer number is often given out once per company: 500 numbers for 800 customers. Read as "several rows make one",
Gaia offered to group the rows, which merges customers that have nothing to do with each other. So the columns that
divide a table into a few parts are tried next to the key first, and counted in the data."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.keys import GROUPING_NAME
from gaia.domain.nested import table_and_column
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.grain import APPROVED, LINE_KEY, aggregation_id, branch_id, coarser, key_repeats
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.profiling import _q

# What tells several rows of one thing apart (its lines, versions, days, kinds): those rows do make one together.
OF_ONE_THING = re.compile(
    r"(^|_)(TYPE|TYP|KIND|STATUS|STAT|STS|STATE|FLAG|FLG|IND|IS|VER|VERSION|REV|SEQ|SEQUENCE|LINE|LN|ITEM|POS|ROW|"
    r"YEAR|YR|MONTH|MO|WEEK|WK|DAY|PERIOD|QUARTER|DATE|DT|TIME|TS)(_|$)",
    re.I,
)
WHOLE = ("string", "varchar", "char", "int", "bigint", "smallint", "tinyint", "long")
FEW = 50  # a column that divides a table into parts has few values
SAYS = "doesn't identify one row by itself"  # in the rationale of the card about the rows, when a part is missing


@dataclass(frozen=True)
class Gap:
    asset_id: str
    key: list[str]
    missing: list[str]
    rows: int
    distinct: int

    def words(self) -> str:
        n = "doesn't identify" if len(self.key) == 1 else "don't identify"
        table = AssetRef.parse(self.asset_id).table
        by = "itself" if len(self.key) == 1 else "themselves"
        return (
            f"{' and '.join(self.key)} {n} one row by {by}: {self.rows:,} rows of {table} share {self.distinct:,} "
            f"values. Together with {' and '.join(self.missing)}, each row has its own."
        )


def find(g: Gaia, asset_id: str, key: Sequence[str], where: list[str] | None = None) -> Gap | None:
    """The column (or two) that makes ``key`` different in every row of the table, or None: the key is fine, the rows
    are lines or versions of one thing, or nothing here tells them apart."""
    if not key:
        return None
    rows, distinct = key_repeats(g, asset_id, key, where)
    if not coarser(rows, distinct):
        return None
    have = {k.lower() for k in key}
    cols = [
        c
        for c, t in (SchemaCache(g).columns(asset_id) or {}).items()
        if c.lower() not in have
        and str(t).lower().startswith(WHOLE)
        and not OF_ONE_THING.search(c)
        and not LINE_KEY.search(c)
    ]
    if not cols:
        return None
    got = g.engine.sql(
        f"SELECT {', '.join(f'COUNT(DISTINCT {_q(c)}) AS c{i}, COUNT({_q(c)}) AS f{i}' for i, c in enumerate(cols))}, "
        f"COUNT(*) AS n FROM {g.engine.table_name(AssetRef.parse(asset_id))}"
    )[0]
    few = [
        (not GROUPING_NAME.search(c), int(got[f"c{i}"] or 0), i, c)
        for i, c in enumerate(cols)
        if 2 <= int(got[f"c{i}"] or 0) <= min(FEW, distinct / 5)
        and int(got[f"f{i}"] or 0) == int(got["n"] or 0)
        # in a small table a column can fit by chance, so there its name has to say it too
        and (distinct >= FEW or GROUPING_NAME.search(c))
    ]
    tries = [c for *_, c in sorted(few)]
    pairs = [[a, b] for i, a in enumerate(tries[:4]) for b in tries[i + 1 : 4]]
    for more in [*([c] for c in tries), *pairs]:
        n, d = key_repeats(g, asset_id, [*key, *more], where)
        if (n - d) * 200 <= n:
            return Gap(asset_id, list(key), more, rows, distinct)
    return None


def waiting_gap(g: Gaia, project: Project) -> Gap | None:
    """What the last proposal found missing from the saved key, from Gaia's own tables."""
    if project.branch or not g.store.table_exists("gaia_map_branches"):
        return None
    row = items.get_current(g.store, "map_branch", branch_id(project))
    if row is None or SAYS not in str(row.get("rationale") or "") or row["status"] == Status.REJECTED.value:
        return None
    driving = str(row["driving_asset"])
    key = _key_of(g, project, driving)
    said = [str(c) for c in items.loads(row.get("grain_keys_json"), []) or []]
    missing = [c for c in said if c.lower() not in {k.lower() for k in key}]
    filled = {t.lower() for t in _filled_from(g, project, driving)}
    if any(c.name.lower() not in filled for c in project.model.business_keys):
        return None  # the key was changed since: the next proposal counts it again
    return Gap(driving, key, missing, 0, 0) if key and missing else None


def _filled_from(g: Gaia, project: Project, asset_id: str) -> dict[str, str]:
    """Target column -> the one column of the table it is read from."""
    out = {}
    for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True}):
        refs = [table_and_column(r) for r in items.loads(m.get("source_refs_json"), []) or []]
        if len(refs) == 1 and refs[0][0].lower() == asset_id.lower() and m["status"] != Status.REJECTED.value:
            out[str(m["target_column"])] = refs[0][1]
    return out


def _key_of(g: Gaia, project: Project, asset_id: str) -> list[str]:
    from_ = {k.lower(): v for k, v in _filled_from(g, project, asset_id).items()}
    return [from_[c.name.lower()] for c in project.model.business_keys if c.name.lower() in from_]


def column_for(g: Gaia, asset_id: str, column: str, taken: Collection[str] = ()) -> dict[str, Any]:
    """The target column for a part of the key that no column holds yet."""
    m = source_meanings(g, asset_id).get(column.lower()) or {}
    ok = m.get("status") in APPROVED
    base = re.sub(r"[^a-z0-9]+", "_", str((ok and m.get("business_name")) or column).lower()).strip("_")
    name = base = base if base and not base[0].isdigit() else f"c_{base}"
    n = 2
    while name in {t.lower() for t in taken}:
        name, n = f"{base}_{n}", n + 1
    typ = str((SchemaCache(g).columns(asset_id) or {}).get(column) or "string").lower()
    return {
        "name": name,
        "type": typ if typ in ("int", "bigint", "smallint") else "string",
        "required": True,
        "business_key": True,
        "description": str(
            (ok and m.get("description")) or f"From {column}. Part of what identifies one row."
        ),
    }


def changed_target(g: Gaia, project: Project, gap: Gap | None, optional: Collection[str] = ()) -> str:
    """The project's target, with the missing parts in the key and the named columns no longer required."""
    row = g.store.select("gaia_map_projects", {"project_id": project.project_id})[0]
    doc = yaml.safe_load(str(row["target_model_yaml"])) or {}
    cols: list[dict[str, Any]] = doc["columns"]
    free = {c.lower() for c in optional}
    for c in cols:
        if str(c["name"]).lower() in free and not c.get("business_key"):
            c.pop("required", None)
    for asset, part in [(gap.asset_id, c) for c in gap.missing] if gap else []:
        held = {t.lower() for t, s in _filled_from(g, project, asset).items() if s.lower() == part.lower()}
        own = next(
            (c for c in cols if str(c["name"]).lower() in held or str(c["name"]).lower() == part.lower()),
            None,
        )
        if own is not None:
            own |= {"required": True, "business_key": True}
        else:
            at = 1 + max((i for i, c in enumerate(cols) if c.get("business_key")), default=-1)
            cols.insert(at, column_for(g, asset, part, [str(c["name"]) for c in cols]))
    if gap:
        doc.pop("grain", None)  # it named the old key
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def drop_grouping(g: Gaia, project: Project, actor: str, why: str, *, decided: bool = False) -> None:
    """Take back the grouping of a key the table no longer has. ``decided``: also one that was approved."""
    if not g.store.table_exists("gaia_map_aggregations"):
        return
    for r in g.store.select("gaia_map_aggregations", {"project_id": project.project_id, "is_current": True}):
        if str(r["aggregation_id"]) != aggregation_id(project) and project.branch:
            continue
        if r["status"] in items.WAITING or (decided and r["status"] in APPROVED):
            items.set_status(
                g.store,
                "map_aggregation",
                r,
                Status.SUPERSEDED,
                actor=actor,
                actor_type=ActorType.SERVICE if actor.startswith("rule:") else ActorType.USER,
                extra={"review_note": why},
                check=False,
            )
