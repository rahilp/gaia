"""The text of a new table's column after its source changed.

``sale_date`` was described as "the invoice date". A person then filled it from the order date, and the table and the
catalog went on saying invoice date. The edit now keeps which source the text was written for. As long as nobody writes
another text, a plain copy of a column with an approved meaning takes that meaning's text, and any other goes to
review."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from gaia.domain.enums import Status
from gaia.domain.nested import inside_a_column, parts_of, table_and_column
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.mapping.reads import COPIES

KEPT = "text_for"
LIVE = (Status.APPROVED.value, Status.PUBLISHED.value)


@dataclass(frozen=True)
class Moved:
    column: str
    was: str  # the text, written for the old source
    wrote_for: list[str]
    reads: list[str]
    now: str | None  # the approved text of the new source, or None when a person has to write one

    def question(self) -> str:
        return (
            f"{self.column} is filled from {_said(self.reads)} now. Its text, “{self.was}”, was written for "
            f"{_said(self.wrote_for)}. Does it still fit?"
        )


def _said(refs: Iterable[str]) -> str:
    return " and ".join(".".join(parts_of(r)[2:]) for r in refs) or "nothing"


def _refs(row: dict[str, Any]) -> list[str]:
    return [str(r) for r in items.loads(row.get("source_refs_json"), []) or []]


def keep(project: Project, row: dict[str, Any], out: dict[str, Any]) -> dict[str, Any]:
    """What an edit (``out``, on ``row``) adds to its check results: the text that was written for the source before."""
    column = project.model.column(str(row["target_column"]))
    if column is None or not column.description or not (was := _refs(row)):
        return {}
    had = (items.loads(row.get("validation_json"), {}) or {}).get(KEPT) or {}
    if had.get("description") != column.description:
        had = {"description": column.description, "refs": was}
    now = {r.lower() for r in _refs({**row, **out})}
    return {KEPT: had} if now and now != {str(r).lower() for r in had["refs"]} else {}


def moved(g: Gaia, project: Project) -> dict[str, Moved]:
    """Target column (lower case) -> its text that was written for a source it no longer reads."""
    of_column: dict[str, list[dict[str, Any]]] = {}
    for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True}):
        if m["status"] in LIVE:
            of_column.setdefault(str(m["target_column"]).lower(), []).append(m)
    out = {}
    for c in project.model.columns:
        ms = of_column.get(c.name.lower(), [])
        for m in ms:
            had = (items.loads(m.get("validation_json"), {}) or {}).get(KEPT) or {}
            if not had or had.get("description") != c.description:
                continue  # its text was written again since
            refs = _refs(m)
            # several systems fill one column: the text of one source isn't true of all
            new = (
                _meaning(g, project, refs[0])
                if len(ms) == len(refs) == 1 and m["transform_type"] in COPIES
                else None
            )
            out[c.name.lower()] = Moved(c.name, str(c.description), list(had["refs"]), refs, new)
    return out


def _meaning(g: Gaia, project: Project, ref: str) -> str | None:
    if inside_a_column(ref):
        return None
    asset, column = table_and_column(ref)
    asset = next((a for a in project.sources if a.lower() == asset.lower()), asset)
    m = source_meanings(g, asset).get(column.lower()) or {}
    return str(m["description"]) if m.get("status") in LIVE and m.get("description") else None
