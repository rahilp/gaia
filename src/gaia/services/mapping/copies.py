"""Exact copies of rows in a source: rows that are the same as another row in every column.

When a new table adds rows up, each copy is counted again, and comparing the result with the source can't show it:
the source has the same copies. So Gaia looks for them when it drafts a mapping and again when it writes the code,
recommends leaving the extra copies out, and waits for a person. The question is a row filter of the project with
an id of its own: approved, the code reads one of each row; rejected, every copy counts. Nothing is ever left out
without that answer."""

from __future__ import annotations

from typing import Any

from gaia.domain.assets import AssetRef, TableSchema
from gaia.domain.enums import ActorType, Role, Status
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project
from gaia.services.profiling import _q

FILTERS = "gaia_map_filters"
KEEPS_ALL = "TRUE"  # a condition can't tell a row from its copy: the code reads the table another way instead
ENDS = ":copies"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
_NOT_COMPARED = ("map<", "variant", "geography", "geometry", "object", "interval")


def copies_id(project: Project, asset_id: str) -> str:
    return f"{project.project_id}:{asset_id.lower()}{ENDS}"


def is_copies(row: dict[str, Any]) -> bool:
    """Whether this row filter is the question about exact copies, which has no condition of its own."""
    return str(row.get("filter_id") or "").endswith(ENDS)


def answer(g: Gaia, project: Project, asset_id: str) -> dict[str, Any] | None:
    if not g.store.table_exists(FILTERS):
        return None
    return items.get_current(g.store, "map_filter", copies_id(project, asset_id))


def left_out(g: Gaia, project: Project, asset_id: str) -> bool:
    """Whether a person decided that the extra copies in this source don't count."""
    row = answer(g, project, asset_id)
    return row is not None and row["status"] in APPROVED


def _columns(schema: TableSchema) -> list[str]:
    return [
        f"CAST({_q(c.name)} AS STRING)"
        if any(t in c.data_type.lower() for t in _NOT_COMPARED)
        else _q(c.name)
        for c in schema.columns
    ]


def _numbered(schema: TableSchema, table: str) -> str:
    by = _columns(schema)
    return (
        f"(SELECT *, ROW_NUMBER() OVER (PARTITION BY {', '.join(by)} ORDER BY {by[0]}) AS _gaia_copy "
        f"FROM {table} AS every_row)"
    )


def one_of_each(g: Gaia, asset_id: str, table: str) -> str:
    """``table`` with one of each row, to stand in a FROM."""
    schema = g.collector.describe(AssetRef.parse(asset_id))
    names = [_q(c.name) for c in schema.columns]
    if _columns(schema) == names:
        return f"(SELECT DISTINCT * FROM {table} AS every_row)"
    return f"(SELECT {', '.join(names)} FROM {_numbered(schema, table)} WHERE _gaia_copy = 1)"


def extra_sql(g: Gaia, asset_id: str, table: str) -> str:
    """The rows that leaving the copies out takes away: all but one of each."""
    schema = g.collector.describe(AssetRef.parse(asset_id))
    names = ", ".join(_q(c.name) for c in schema.columns)
    return f"SELECT {names} FROM {_numbered(schema, table)} WHERE _gaia_copy > 1"


def count(g: Gaia, asset_id: str, table: str) -> tuple[int, int]:
    """(rows, how many of them are extra copies)."""
    schema = g.collector.describe(AssetRef.parse(asset_id))
    r = g.engine.sql(
        f"SELECT COALESCE(SUM(n), 0) AS n, COALESCE(SUM(n - 1), 0) AS extra FROM "
        f"(SELECT COUNT(*) AS n FROM {table} GROUP BY {', '.join(_columns(schema))}) each_row"
    )[0]
    return int(r["n"] or 0), int(r["extra"] or 0)


def counts_twice(project: Project, grouped: bool) -> bool:
    """Whether a copy would count in this table. Not when it keeps one row for each key: the copies go with the
    other repeats of a key, and the code's own approval shows those rows."""
    return grouped or not (project.model.business_keys and project.model.dedupe_business_key)


def ask(g: Gaia, project: Project, asset_id: str) -> dict[str, Any] | None:
    """The waiting question about this source's exact copies, asked now if it has some and nobody was asked.
    None: there are none, or a person has answered."""
    from gaia.services.mapping.grain import GRAIN_KEY
    from gaia.services.mapping.sqlbuild import read_from
    from gaia.services.mapping.target import write_mode

    cur = answer(g, project, asset_id)
    if cur is not None and cur["status"] in items.WAITING:
        return cur
    if cur is not None and cur["status"] in (*APPROVED, Status.REJECTED.value):
        return None
    if not g.store.table_exists(FILTERS) or write_mode(g, project.model) == "append":
        return None  # rows are read as they arrive, so a copy can't be compared with the ones before it
    total, extra = count(g, asset_id, g.engine.table_name(read_from(g, project, asset_id)))
    if not extra:
        return None
    ref = AssetRef.parse(asset_id)
    ids = [c.name for c in g.collector.describe(ref).columns if GRAIN_KEY.search(c.name)]
    are, them = ("is", "it is") if extra == 1 else ("are", "each of them is")
    sure = (
        f"They have the same {ids[0]} too, so this looks like the same row loaded twice."
        if ids
        else f"{ref.table} has no column that numbers its rows, so two real events could look the same. "
        "Look at the rows first."
    )
    row = {
        "filter_id": copies_id(project, asset_id),
        "project_id": project.project_id,
        "target_entity": project.entity,
        "branch_id": project.item_prefix if project.branch else None,
        "asset_id": asset_id,
        "filter_sql": KEEPS_ALL,
        "rule_id": None,
        "description": f"Leave out exact copies of rows in {ref.table}",
        "rows_total": total,
        "rows_removed": extra,
        "status": Status.PROPOSED.value,
        "confidence": 0.8 if ids else 0.6,  # never approved with the others: it takes rows out
        "evidence_json": items.dumps(
            [
                f"{extra:,} of {total:,} rows in {ref.table} {are} the same as another row in every column",
                sure,
            ]
        ),
        "rationale": f"With the copies in, {them} counted again in {project.entity}. Gaia recommends leaving "
        "the extra copies out and keeping one of each.",
        "proposed_by": "rule:exact_copies",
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
    return items.add_version(
        g.store,
        "map_filter",
        cur,
        row,
        actor="rule:exact_copies",
        actor_type=ActorType.SERVICE,
        action="propose:filter",
    )
