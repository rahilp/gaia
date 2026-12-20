"""KPIs defined in BI tools (spec 11.3 step 1): measures become SQL statements for the shared KPI parser.

A measure reads BI tables; ``resolve_asset`` maps a BI table (or Tableau upstream table) to an in-scope Unity
Catalog asset: the explicit ``semantics.bi_table_map`` first, then the full name if the tool reports one,
then a unique in-scope table with the same name.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

from gaia.adapters.base import QueryRecord
from gaia.readers.formulas import Translated, Unsupported, translate_dax, translate_tableau

log = logging.getLogger(__name__)


@dataclass
class BIMeasure:
    source_type: str  # dashboard | powerbi | tableau
    source_ref: str  # where it was found, e.g. "powerbi:Sales Report/Revenue"
    name: str
    formula: str
    language: str  # sql | dax | tableau
    tables: list[str] = field(default_factory=list)  # BI table names or full UC names, if known
    owner: str | None = None


def resolve_asset(name: str, assets: Iterable[str], table_map: dict[str, str]) -> str | None:
    wanted = {a.lower(): a for a in assets}
    key = name.strip().strip("`").lower()
    for k, v in table_map.items():
        if k.lower() == key:
            return wanted.get(v.lower(), v)
    if key in wanted:
        return wanted[key]
    by_table = [a for a in wanted.values() if a.split(".")[-1].lower() == key.split(".")[-1]]
    return by_table[0] if len(by_table) == 1 else None


def translate(m: BIMeasure) -> Translated:
    if m.language == "dax":
        return translate_dax(m.formula)
    if m.language == "tableau":
        return translate_tableau(m.formula)
    raise Unsupported(f"unknown formula language {m.language}")


def alias_of(name: str) -> str:
    """The SQL alias a measure's statement uses for its name."""
    return "".join(ch if ch.isalnum() else "_" for ch in name.strip()).strip("_").lower() or "measure"


def to_statement(name: str, t: Translated, asset: str) -> str:
    where = f" WHERE {' AND '.join(f'({f})' for f in t.filters)}" if t.filters else ""
    alias = alias_of(name)
    return f"SELECT {t.expression} AS {alias} FROM {asset}{where}"


def measure_records(
    measures: Iterable[BIMeasure],
    assets: Iterable[str],
    table_map: dict[str, str],
    *,
    fallback: object = None,
) -> tuple[list[QueryRecord], list[str]]:
    """SQL statements for the measures GAIA can place on one in-scope table, and notes on the rest.

    ``fallback(measure) -> Translated | None`` translates what the rules can't (the model, validated)."""
    assets = list(assets)
    records: list[QueryRecord] = []
    notes: list[str] = []
    for m in measures:
        t: Translated | None
        try:
            t = translate(m)
        except Unsupported as e:
            t = fallback(m) if callable(fallback) else None
            if t is None:
                notes.append(f"{m.source_ref}: not translated ({e})")
                continue
        names = set(t.tables) | set(m.tables)
        resolved = {resolve_asset(n, assets, table_map) for n in names} if names else set()
        resolved.discard(None)
        if len(resolved) != 1:
            notes.append(f"{m.source_ref}: tables {sorted(names)} don't map to exactly one in-scope asset")
            continue
        asset = str(next(iter(resolved)))
        records.append(QueryRecord(to_statement(m.name, t, asset), executed_by=m.owner or m.source_ref))
    return records, notes
