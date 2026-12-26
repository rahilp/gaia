"""Values that a mask or a row filter hides from Gaia itself. The app reads tables as its own account, which a mask
doesn't let through, so a comparison that goes by a masked column would match ``[hidden]`` with ``[hidden]``."""

from __future__ import annotations

import logging
from collections.abc import Collection

import sqlglot
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.pipelines import Dataset
from gaia.services.container import Gaia

log = logging.getLogger(__name__)


class CantCompare(ValueError):
    """The reason in words, without a full stop."""


def deciding(tree: exp.Expr, names: Collection[str]) -> set[str]:
    """The names of the columns (lower case) that decide which rows a query gives and what ``names`` hold: those in
    its conditions, joins and groups, and what they are made from. By name alone, so sooner one too many."""

    def read(node: exp.Expr) -> set[str]:
        return {c.name.lower() for c in node.find_all(exp.Column)}

    out = {n.lower() for n in names}
    for node in tree.find_all(exp.Where, exp.Having, exp.Qualify, exp.Group):
        out |= read(node)
    for j in tree.find_all(exp.Join):
        if j.args.get("on"):
            out |= read(j.args["on"])
        out |= {x.name.lower() for x in j.args.get("using") or []}
    made = [
        (x.alias_or_name.lower(), read(x), bool(s.args.get("distinct")))
        for s in tree.find_all(exp.Select)
        for x in s.expressions
    ]
    while True:
        more = {c for name, cols, always in made if always or name in out for c in cols} - out
        if not more:
            return out
        out |= more


class Hidden:
    """The masks and row filters on the tables that one comparison reads: those in Databricks, and those in the code."""

    def __init__(self, g: Gaia, catalog: str) -> None:
        self.g, self.catalog = g, catalog
        self.masks: dict[str, set[str]] = {}
        self.filtered: set[str] = set()
        self.read: set[str] = set()

    def coded(self, table: AssetRef, d: Dataset) -> None:
        self.masks.setdefault(table.asset_id.lower(), set()).update(c.lower() for c in d.masks)

    def _look(self, tables: Collection[AssetRef]) -> None:
        new = {t.asset_id.lower(): t for t in tables if t.asset_id.lower() not in self.read}
        self.read |= set(new)
        ops = getattr(self.g, "governance_ops", None)
        if not new or ops is None:
            return
        states, errors = ops.states(list(new.values()))
        for asset, st in states.items():
            self.masks.setdefault(asset.lower(), set()).update(c.lower() for c in st.masks)
            if st.row_filter is not None:
                self.filtered.add(asset.lower())
        for asset, why in errors.items():
            log.info("couldn't read the masks on %s: %s", asset, why)

    def of(self, table: AssetRef) -> set[str]:
        self._look([table])
        return self.masks.get(table.asset_id.lower(), set())

    def stops(self, sql: str, names: Collection[str]) -> None:
        """Raises ``CantCompare`` when what ``sql`` gives, compared by ``names``, depends on something hidden."""
        tree = sqlglot.parse_one(sql, read="databricks")
        tables = {
            t.asset_id.lower(): t
            for x in tree.find_all(exp.Table)
            if x.db
            for t in [AssetRef(catalog=x.catalog or self.catalog, schema_=x.db, table=x.name)]
        }
        self._look(list(tables.values()))
        if rows := sorted(self.filtered & set(tables)):
            raise CantCompare(f"a row filter on {tables[rows[0]].table} hides rows from Gaia too")
        by = deciding(tree, names)
        for asset, t in sorted(tables.items()):
            if cols := sorted(self.masks.get(asset, set()) & by):
                raise CantCompare(f"{', '.join(cols)} in {t.table} is masked for Gaia too")
