"""AI first draft of a target table from its sources and the goal (D-098). Returns builder rows; saves nothing."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import TargetColumn, TargetDraftResponse, TargetModel
from gaia.services.profiling import profile_from_rows

log = logging.getLogger(__name__)
MAX_COLUMNS_PER_SOURCE = 80
APPROVED = ("approved", "published")


def context(
    g: Any, sources: list[str], goal: str, *, table: str = "", one_row_is: str = ""
) -> dict[str, Any]:
    """Column names and types; business names and meanings only once people approved them (D-094 #4). ``table``
    and ``one_row_is`` are what the person already decided: the draft is for that table (D-222)."""
    rows = [
        r for r in g.store.select("gaia_column_meanings", {"is_current": True}) if r["asset_id"] in sources
    ]
    out = []
    for a in sources:
        cols = []
        for r in [r for r in rows if r["asset_id"] == a][:MAX_COLUMNS_PER_SOURCE]:
            c = {"column": r["column_name"], "type": r.get("data_type") or "string"}
            if r.get("status") in APPROVED:
                c["business_name"] = r.get("business_name") or ""
                c["meaning"] = r.get("description") or ""
            cols.append(c)
        out.append({"table": a, "columns": cols})
    said = {"table": table.strip()[:200], "one_row_is": one_row_is.strip()[:300]}
    return {"goal": goal[:500], **{k: v for k, v in said.items() if v}, "sources": out}


def draft_target(g: Any, sources: list[str], goal: str) -> TargetModel:
    """Ask the model for a draft and check it like a typed target. Raises on AI failure or an unusable draft."""
    return draft_target_call(g, sources, goal)[0]


def draft_target_call(
    g: Any, sources: list[str], goal: str, *, table: str = "", one_row_is: str = ""
) -> tuple[TargetModel, str | None, list[str]]:
    """``draft_target`` plus the id of the AI call that drafted it, for the project's lineage (D-132), and what
    counting the data changed in it, in words."""
    from gaia.llm import templates

    ctx = context(g, sources, goal, table=table, one_row_is=one_row_is)
    if not any(s["columns"] for s in ctx["sources"]):
        raise ValueError("Gaia hasn't described these tables' columns yet. Run Meanings first.")
    gateway = g.gateway(run_id=None, module="mapping")
    out: TargetDraftResponse = gateway.complete_json(
        "target_draft", templates.render("target_draft", ctx), TargetDraftResponse, max_tokens=3000
    )
    call = getattr(gateway, "last_call", None)
    known = {  # catalog.schema.table.column, schema.table.column or table.column
        ".".join([*s["table"].split(".")[-n:], c["column"]]).lower(): (s["table"], c["column"])
        for s in ctx["sources"]
        for c in s["columns"]
        for n in (1, 2, 3)
    }
    cols: list[dict[str, Any]] = []
    seen: set[str] = set()
    read: dict[str, list[tuple[str, str]]] = {}
    for c in out.columns:
        name = _ident(c.name)
        if not name or name in seen or not any(f.lower() in known for f in c.from_columns):
            continue  # unnamed, repeated, or not traceable to a source column
        seen.add(name)
        read[name] = list(dict.fromkeys(known[f.lower()] for f in c.from_columns if f.lower() in known))
        cols.append(
            {
                "name": name,
                "type": _type(c.type),
                "required": c.required or c.business_key,
                "business_key": c.business_key,
                "description": c.description,
            }
        )
    if not cols:
        raise ValueError("Gaia's draft had no columns it could trace to these sources. Add them by hand.")
    notes, added = measured(g, sources, cols, read)
    model = TargetModel.model_validate(
        {
            "target": _ident(out.target) or "new_table",
            "description": one_row(out.grain or out.description, cols, added),
            "columns": cols,
        }
    )
    return model, (call.call_id if call else None), notes


def one_row(grain: str, cols: list[dict[str, Any]], added: Sequence[str] = ()) -> str:
    """What one row is as one short sentence: "One row for each customer." A model's description of the table says
    what is in it instead, and the engineer had to read past that."""
    said = re.sub(r"\s+", " ", grain).strip().rstrip(".")
    m = re.fullmatch(
        r"(?:one|a|each) row (?:per|for each|for every|is one|is a|is an|represents an?|=) (.+)", said, re.I
    )
    thing = m.group(1) if m else ""
    if thing and len(thing) <= 60:
        return f"One row for each {' and '.join([thing, *(a.replace('_', ' ') for a in added)])}."
    if not added and said and len(said) <= 60 and re.match(r"(one|each|a|an) ", said, re.I):
        return said[:1].upper() + said[1:] + "."
    keys = [str(c["name"]).replace("_", " ") for c in cols if c["business_key"]]
    return f"One row for each {' and '.join(keys)}." if keys else "One row for each row of the source."


def measured(
    g: Any, sources: Sequence[str], cols: list[dict[str, Any]], read: dict[str, list[tuple[str, str]]]
) -> tuple[list[str], list[str]]:
    """Correct the drafted key and the required columns by what the data says. Returns what was changed, in words, and
    the columns that joined the key. A table that can't be read here stays as it was drafted: the proposal counts it again."""
    from gaia.services.mapping import keygap
    from gaia.services.mapping.grain import adds_up, unique_keys

    notes: list[str] = []
    added: list[str] = []
    keys = [c for c in cols if c["business_key"]]
    # the table the rows come from: it has every part of the key
    homes = [a for a in sources if keys and all(any(t == a for t, _ in read[c["name"]]) for c in keys)]
    main = homes[0] if homes else None
    gap = None
    for a in homes:
        part = [next(col for t, col in read[c["name"]] if t == a) for c in keys]
        if any(
            adds_up(TargetColumn(name=c["name"], description=c["description"]))
            and any(t == a for t, _ in read[c["name"]])
            for c in cols
        ):
            continue  # a summary of this table: its rows are meant to repeat the key
        try:
            gap = keygap.find(g, a, part)
            if gap is None and len(homes) > 1:
                have = {k.lower() for k in unique_keys(g, a)}
                if have and have <= {p.lower() for p in part}:
                    main = a
                    break
        except Exception as e:  # the app may read less than Gaia's jobs do
            log.info("couldn't count the drafted key in %s: %s", a, type(e).__name__)
            continue
        if gap:
            main = a
            break
    for column in gap.missing if gap else []:
        assert gap is not None
        own = next((c for c in cols if (gap.asset_id, column) in read[c["name"]]), None)
        if own is not None:
            own |= {"required": True, "business_key": True}
        else:
            own = keygap.column_for(g, gap.asset_id, column, [c["name"] for c in cols])
            cols.insert(1 + max(i for i, c in enumerate(cols) if c["business_key"]), own)
            read[own["name"]] = [(gap.asset_id, column)]
        added.append(own["name"])
        notes.append(f"{gap.words()} So Gaia added {own['name']} to what identifies a row.")
    blank = set()
    for a in sources:
        prof = profile_from_rows(AssetRef.parse(a), g.store.select("gaia_profiles", {"asset_id": a}))
        blank |= {(a, c.column_name) for c in prof.columns if c.null_count} if prof else set()
    loose = []
    for c in cols:
        if not c["required"] or c["business_key"]:
            continue
        at = read[c["name"]]
        # a joined table may have no row for some of them
        if any(x in blank for x in at) or (main and all(t != main for t, _ in at)):
            c["required"] = False
            loose.append(c["name"])
    if loose:
        one = len(loose) == 1
        notes.append(
            f"{', '.join(loose)} {'is' if one else 'are'} not marked as required, because a row can have no value "
            f"{'for it' if one else 'for them'} in the source."
        )
    return notes, added


SAME_TYPE = {
    "varchar": "string", "char": "string", "text": "string", "integer": "int", "long": "bigint",
    "tinyint": "smallint", "real": "float", "numeric": "decimal", "number": "decimal", "datetime": "timestamp",
    "timestamp_ntz": "timestamp", "bool": "boolean",
}  # fmt: skip


def _type(s: str | None) -> str:
    """The drafted type as one a target can have; a type Gaia doesn't know becomes text, for a person to set."""
    m = re.fullmatch(r"([a-z_]+)\s*(\(\s*\d+\s*(?:,\s*\d+\s*)?\))?.*", (s or "").strip().lower())
    base = SAME_TYPE.get(m.group(1), m.group(1)) if m else "string"
    size = (m.group(2) or "").replace(" ", "") if m and base in ("string", "decimal") else ""
    try:
        return TargetColumn(name="x", type=base + size).type
    except ValueError:
        return "string"


def _ident(s: str) -> str:
    v = re.sub(r"[^a-z0-9_]+", "_", s.strip().lower()).strip("_")
    return ("c_" + v) if v[:1].isdigit() else v
