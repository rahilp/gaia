"""The mapping document (spec 10.8 #16): a standard source-to-target spec for customer sign-off and audits,
as an Excel workbook or markdown. One row per target column, plus joins, filters, precedence, aggregation,
reference tables, business rules and the last validation. Reads GAIA state only."""

from __future__ import annotations

import io
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.nested import parts_of
from gaia.services import business_rules, items
from gaia.services.container import Gaia
from gaia.services.mapping.copies import is_copies
from gaia.services.mapping.filters import no_match, only_blanks
from gaia.services.mapping.project import load_project
from gaia.services.mapping.target import target_object, write_mode

COLUMNS = [
    "Target column",
    "Type",
    "Required",
    "Business key",
    "Description",
    "Source tables",
    "Source columns",
    "Transform",
    "In plain English",
    "SQL",
    "Business rules",
    "Default",
    "Null policy",
    "Owner",
    "Status",
    "Approved by",
]
PRECEDENCE = {
    "system_of_record": "System of record first; others fill gaps",
    "most_recent": "Most recently changed value",
    "most_complete": "First system with a value",
}


def _plain(m: dict[str, Any], refs: list[str]) -> str:
    src = ", ".join(".".join(parts_of(r)[2:]) for r in refs) or "no source"
    t = str(m.get("transform_type") or "")
    if t == "unmapped":
        return "Not mapped: no source column fits."
    if t in ("direct", "rename"):
        return f"Copied from {src}."
    if t == "cast":
        return f"{src}, converted to the target type."
    if t == "default":
        return f"{src}; a default fills missing values."
    if t == "code_map":
        return f"{src}, translated through reference table {m.get('ref_table_id')}."
    return str(m.get("rationale") or f"Built from {src}.")


def document(g: Gaia, project_name: str) -> dict[str, list[dict[str, Any]]]:
    """The mapping document as sheets of rows."""
    p = load_project(g, project_name)
    pid = p.project_id

    def cur(table: str) -> list[dict[str, Any]]:
        return g.store.select(table, {"project_id": pid, "is_current": True})

    maps = {str(m["target_column"]).lower(): m for m in cur("gaia_mappings") if not m.get("branch_id")}
    branched = [m for m in cur("gaia_mappings") if m.get("branch_id")]
    rules: dict[str, dict[str, Any]] = {}
    uses: dict[str, list[str]] = {}

    def rules_of(kind: str, item_id: str, where: str) -> str:
        names = []
        for rid in business_rules.pins(g.store, kind, item_id):
            r = items.get_current(g.store, "business_rule", rid)
            if r is not None:
                rules[rid] = r
                uses.setdefault(rid, []).append(where)
                names.append(str(r["name"]))
        return ", ".join(names)

    def col_row(c: Any, m: dict[str, Any] | None, label: str) -> dict[str, Any]:
        refs = items.loads(m["source_refs_json"], []) if m else []
        return {
            "Target column": label,
            "Type": c.type,
            "Required": "yes" if c.required else "",
            "Business key": "yes" if c.business_key else "",
            "Description": c.description or "",
            "Source tables": ", ".join(sorted({".".join(r.split(".")[:3]) for r in refs})),
            "Source columns": ", ".join(".".join(parts_of(r)[3:]) for r in refs),
            "Transform": (m or {}).get("transform_type") or "not proposed",
            "In plain English": _plain(m, refs) if m else "",
            "SQL": (m or {}).get("transform_expr") or "",
            "Business rules": rules_of("mapping", str(m["mapping_id"]), f"mapping {label}") if m else "",
            "Default": c.default or "",
            "Null policy": c.effective_null_policy() or "keep",
            "Owner": (m or {}).get("assigned_to") or "",
            "Status": (m or {}).get("status") or "",
            "Approved by": (m or {}).get("reviewer") or "",
        }

    sheet_cols = []
    for c in p.model.columns:
        sheet_cols.append(col_row(c, maps.get(c.name.lower()), c.name))
        for m in branched:
            if str(m["target_column"]).lower() == c.name.lower():
                sheet_cols.append(col_row(c, m, f"{c.name} ({str(m['branch_id']).split(':')[-1]})"))
    joins = [
        {
            "Left table": j["left_asset"],
            "Right table": j["right_asset"],
            "Condition": j["condition_sql"],
            "Join type": j["join_type"],
            "Row filter on right": j.get("join_filter_sql") or "",
            "Match rate": f"{float(j['expected_match_rate'] or 0):.1%}",
            "Cardinality": j.get("cardinality") or "",
            "Multiplies rows": "yes" if j.get("fan_out") else "",
            "Status": j["status"],
            "Approved by": j.get("reviewer") or "",
        }
        for j in cur("gaia_map_joins")
    ]
    filters = [
        {
            "Table": f["asset_id"],
            "Keeps rows where": "one of each exact copy" if is_copies(f) else f["filter_sql"],
            "What it does": f"Every row of {AssetRef.parse(main).table} stays; the joined values are left blank"
            if (main := only_blanks(g, p, f))
            else f"Leaves the rows out; {rest[0]}"
            if (rest := no_match(f))
            else "Leaves the rows out",
            "Why": f.get("description") or "",
            "Rows left out": f.get("rows_removed"),
            "Of rows": f.get("rows_total"),
            "Business rules": rules_of("map_filter", str(f["filter_id"]), f"filter on {f['asset_id']}"),
            "Status": f["status"],
            "Approved by": f.get("reviewer") or "",
        }
        for f in cur("gaia_map_filters")
    ]
    precedence = [
        {
            "Target column": r["target_column"],
            "Rule": PRECEDENCE.get(str(r["strategy"]), str(r["strategy"])),
            "System order": " > ".join(items.loads(r["system_order_json"], []) or []),
            "Keys compared": r.get("keys_compared"),
            "Keys that disagree": r.get("conflicts"),
            "Status": r["status"],
            "Approved by": r.get("reviewer") or "",
        }
        for r in cur("gaia_map_precedence")
    ]
    aggregation = [
        {
            "Target column": a["target_column"],
            "Expression": a["expr"],
            "Group by": ", ".join(items.loads(r["group_by_json"], []) or []),
            "Source grain": r.get("source_grain") or "",
            "Status": r["status"],
        }
        for r in cur("gaia_map_aggregations")
        for a in items.loads(r["aggregates_json"], []) or []
    ]
    from gaia.services.mapping.refdata import values, version_at

    refs = []
    for rid in sorted({str(m["ref_table_id"]) for m in [*maps.values(), *branched] if m.get("ref_table_id")}):
        head = version_at(g.store, rid, live=True)
        if head is None:
            continue
        for v in values(g.store, rid, int(head["version"])):
            refs.append(
                {
                    "Reference table": rid,
                    "Version": head["version"],
                    "Status": head["status"],
                    "Source code": v["source_code"],
                    "Translates to": v["target_value"]
                    if v["target_value"] is not None
                    else f"(default: {head['default_value']})",
                    "Only for system": v.get("source_system") or "",
                    "Rows seen": v.get("observed_count"),
                }
            )
    brules = [
        {
            "Rule": r["name"],
            "Statement": r["statement"],
            "Type": r["rule_type"],
            "SQL": r["expression_sql"],
            "Owner": r.get("owner") or "",
            "Effective from": str(r.get("effective_from") or "")[:10],
            "Effective to": str(r.get("effective_to") or "")[:10],
            "Version": r["version"],
            "Status": r["status"],
            "Used in": "; ".join(uses.get(rid, [])),
        }
        for rid, r in rules.items()
    ]
    art = items.get_current(g.store, "map_artifact", f"{pid}:{p.entity.lower()}")
    report = items.loads(art["validation_report_json"], {}) if art else {}
    summary = [
        {"Item": "Project", "Value": p.name},
        {"Item": "Target", "Value": target_object(g, p)},
        {"Item": "Description", "Value": p.model.description or ""},
        {"Item": "Grain", "Value": p.model.grain_text},
        {"Item": "Sources", "Value": ", ".join(p.sources)},
        {
            "Item": "Load",
            "Value": f"{write_mode(g, p.model)}; {p.model.load.mode}, SCD type {p.model.load.scd_type}",
        },
        {"Item": "Code status", "Value": (art or {}).get("status") or "not generated"},
        {"Item": "Validation", "Value": report.get("status") or "not run"},
    ]
    validation = []
    for name, chk in (report.get("checks") or {}).items():
        validation.append({"Check": name, "Passed": "yes" if chk.get("ok") else "NO", "Detail": _detail(chk)})
    for r in (report.get("checks") or {}).get("reconciliation", {}).get("amounts", []):
        validation.append(
            {
                "Check": f"sum of {r['column']}, {r['period']}",
                "Passed": "yes" if r["ok"] else "NO",
                "Detail": f"source {r['source']:,} · target {r['target']:,} · {r['diff_pct']}%",
            }
        )
    return {
        "Summary": summary,
        "Columns": sheet_cols,
        "Joins": joins,
        "Filters": filters,
        "Precedence": precedence,
        "Aggregation": aggregation,
        "Reference tables": refs,
        "Business rules": brules,
        "Validation": validation,
    }


def _detail(chk: dict[str, Any]) -> str:
    keep = {k: v for k, v in chk.items() if k not in ("ok", "amounts") and v not in ({}, [], None)}
    return "; ".join(f"{k}: {v}" for k, v in keep.items())[:500]


def to_xlsx(doc: dict[str, list[dict[str, Any]]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    head = PatternFill("solid", fgColor="E8EEF4")
    for name, rows in doc.items():
        ws = wb.create_sheet(name[:31])
        cols = list(rows[0]) if rows else (COLUMNS if name == "Columns" else ["(none)"])
        ws.append(cols)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True), head
        for r in rows:
            ws.append(["" if r.get(k) is None else r.get(k) for k in cols])
        ws.freeze_panes = "A2"
        for i, k in enumerate(cols, 1):
            width = max([len(str(k))] + [len(str(r.get(k) or "")) for r in rows[:200]])
            ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
            for cell in ws[get_column_letter(i)][1:]:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _md_cell(v: Any) -> str:
    return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")


def to_markdown(doc: dict[str, list[dict[str, Any]]]) -> str:
    title = next((r["Value"] for r in doc["Summary"] if r["Item"] == "Project"), "Mapping")
    out = [f"# Mapping document: {title}", ""]
    for name, rows in doc.items():
        out += [f"## {name}", ""]
        if not rows:
            out += ["None.", ""]
            continue
        cols = list(rows[0])
        out.append("| " + " | ".join(cols) + " |")
        out.append("|" + "---|" * len(cols))
        out += ["| " + " | ".join(_md_cell(r.get(k)) for k in cols) + " |" for r in rows]
        out.append("")
    return "\n".join(out)


_DOC_TABLES = (
    ("mapping", "gaia_mappings", "mapping_id"),
    ("map_join", "gaia_map_joins", "join_id"),
    ("map_filter", "gaia_map_filters", "filter_id"),
    ("map_precedence", "gaia_map_precedence", "precedence_id"),
    ("map_artifact", "gaia_map_artifacts", "artifact_id"),
)


def document_items(g: Gaia, project_name: str) -> list[dict[str, Any]]:
    """The project and every current item the document is built from, with versions (export log, D-124)."""
    p = load_project(g, project_name)
    pid = p.project_id
    out: list[dict[str, Any]] = [{"type": "map_project", "id": pid, "name": p.name}]
    for kind, table, id_col in _DOC_TABLES:
        if not g.store.table_exists(table):
            continue
        for r in g.store.select(table, {"project_id": pid, "is_current": True}):
            out.append(
                {"type": kind, "id": r.get(id_col), "version": r.get("version"), "status": r.get("status")}
            )
    ref_ids = {
        str(m["ref_table_id"])
        for m in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
        if m.get("ref_table_id")
    }
    for rid in sorted(ref_ids):
        ref = items.get_current(g.store, "ref_table", rid)
        if ref is not None:
            out.append(
                {"type": "ref_table", "id": rid, "version": ref.get("version"), "status": ref.get("status")}
            )
    return out
