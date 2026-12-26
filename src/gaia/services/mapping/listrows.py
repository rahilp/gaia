"""One row for each item of a list (D-215): order lines kept inside an order become rows of their own.

The target names the list (``one_row_per: orders.lines``). Its table is then the main table, and the code reads it
with one row per item, with two columns more: the item (``lines_item``, whose fields are ``lines_item.sku``) and its
place in the list (``lines_position``, from 1)."""

from __future__ import annotations

from dataclasses import dataclass

from gaia.domain.assets import AssetRef
from gaia.domain.nested import Path, fields, item_type, leaves, parts_of, written
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project
from gaia.services.mapping.sqlbuild import FOUND, ExprError, count_alias
from gaia.services.profiling import _q


@dataclass(frozen=True)
class ListRows:
    asset_id: str
    path: Path  # the column, and the fields down to the list
    item: str  # the names of the two columns added
    position: str
    type: str  # of one item

    @property
    def added(self) -> dict[str, str]:
        """The two columns added -> the source column that holds the list, all in lower case."""
        return {self.item.lower(): self.path[0].lower(), self.position.lower(): self.path[0].lower()}


def lists_in(columns: dict[str, str]) -> list[Path]:
    """Every list in these columns (name -> type), also one inside a struct."""
    out: list[Path] = []
    for name, kind in columns.items():
        if item_type(kind) is not None:
            out.append((name,))
        out += [(name, *p) for p, k in leaves(kind) if item_type(k) is not None]
    return out


def list_rows(g: Gaia, project: Project) -> ListRows | None:
    """The list the target has a row per item of, or None. Raises ``ExprError`` when it isn't one."""
    asked = (project.model.one_row_per or "").strip()
    if not asked:
        return None
    for asset, alias in project.aliases().items():
        cols = {c.name: c.data_type for c in g.collector.describe(AssetRef.parse(asset)).columns}
        for path in lists_in(cols):
            names = [p.lower() for p in parts_of(asked)]
            tail = [p.lower() for p in path]
            if names in ([alias.lower(), *tail], [*asset.lower().split("."), *tail]):
                kind = cols[path[0]]
                for name in path[1:]:
                    kind = dict(fields(kind))[name]
                taken = {c.lower() for c in cols}
                item, position = f"{path[-1]}_item", f"{path[-1]}_position"
                while item.lower() in taken or position.lower() in taken:
                    item, position = f"{item}_", f"{position}_"
                return ListRows(asset, path, item, position, item_type(kind) or "")
    raise ExprError(
        f"there is no list {asked} in the source tables, so there can't be a row for each of its items"
    )


def read_as_rows(table: str, rows: ListRows) -> str:
    """``table`` with a row for each item. A row whose list is empty has no item, so it gives none."""
    return (
        f"(SELECT _gaia_t.*, _gaia_l._gaia_p + 1 AS {_q(rows.position)}, _gaia_l._gaia_i AS {_q(rows.item)} "
        f"FROM {table} AS _gaia_t LATERAL VIEW posexplode(_gaia_t.{written(rows.path)}) _gaia_l AS _gaia_p, _gaia_i)"
    )


def without_items(g: Gaia, rows: ListRows) -> int:
    """How many rows of the table have an empty list, or none, and so aren't in the target."""
    r = g.engine.sql(
        f"SELECT COUNT(*) AS n FROM {g.engine.table_name(AssetRef.parse(rows.asset_id))} AS _gaia_t "
        f"WHERE COALESCE(size(_gaia_t.{written(rows.path)}), 0) <= 0"
    )
    return int(r[0]["n"] or 0)


def source_columns(g: Gaia, project: Project) -> dict[str, set[str]]:
    """Table alias -> the columns an expression may read, with the item and its place."""
    out = {
        alias: {c.name for c in g.collector.describe(AssetRef.parse(asset)).columns}
        for asset, alias in project.aliases().items()
    }
    for alias in project.aliases().values():
        out.setdefault(count_alias(alias), {FOUND})
    if rows := list_rows(g, project):
        out[project.aliases()[rows.asset_id]] |= {rows.item, rows.position}
    return out
