"""Reference (code) tables (spec 10.8 #12): governed code translations used by mappings as
``CODE_MAP('<ref_table>', <column>)``. The model proposes the crosswalk from observed values, people
approve it, codegen compiles the approved version to a CASE with an explicit default, and a Quality rule
alerts when a code with no translation shows up."""

from __future__ import annotations

import re
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import CrosswalkResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.llm.gateway import Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.profiling import _q

PURPOSE = "crosswalks"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
LIVE = APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
CODE_MAP = re.compile(r"CODE_MAP\s*\(\s*'([^']+)'\s*,", re.I)
SLUG = re.compile(r"[^a-z0-9]+")
MAX_CODES = 60


class RefNotUsable(ValueError):
    pass


def ref_id(name: str) -> str:
    return SLUG.sub("-", name.lower()).strip("-")


def _lit(v: str) -> str:
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"


def refs(sql: str | None) -> list[str]:
    return list(dict.fromkeys(ref_id(m) for m in CODE_MAP.findall(sql or "")))


def values(store: StateStore, ref_table_id: str, version: int) -> list[dict[str, Any]]:
    return store.select(
        "gaia_ref_values", {"ref_table_id": ref_table_id, "ref_version": version}, order_by="source_code"
    )


def version_at(store: StateStore, ref_table_id: str, *, live: bool = False) -> dict[str, Any] | None:
    """The approved version in force (or, with ``live``, the newest one not rejected)."""
    rows = store.select("gaia_ref_tables", {"ref_table_id": ref_table_id}, order_by="version DESC")
    keep = LIVE if live else APPROVED
    return next((r for r in rows if r["status"] in keep), None)


def _split_call(sql: str, start: int) -> tuple[str, int]:
    """The column argument of the CODE_MAP call whose ``(`` ends at ``start``; returns (arg, end index)."""
    depth, i = 1, start
    while i < len(sql) and depth:
        depth += {"(": 1, ")": -1}.get(sql[i], 0)
        i += 1
    if depth:
        raise RefNotUsable("CODE_MAP(...) is missing a closing parenthesis")
    return sql[start : i - 1].strip(), i


def case_sql(store: StateStore, ref_table_id: str, column_sql: str, *, live: bool, system: str | None) -> str:
    head = version_at(store, ref_table_id, live=live)
    if head is None:
        state = version_at(store, ref_table_id, live=True)
        raise RefNotUsable(
            f"reference table {ref_table_id} isn't approved yet"
            if state
            else f"there is no reference table {ref_table_id}"
        )
    rows = [
        v
        for v in values(store, ref_table_id, int(head["version"]))
        if v.get("target_value") is not None
        and (v.get("source_system") in (None, "", system))
        and v.get("effective_to") is None
    ]
    default = _lit(head["default_value"]) if head.get("default_value") is not None else "NULL"
    if not rows:
        return default
    whens = " ".join(f"WHEN {_lit(v['source_code'])} THEN {_lit(v['target_value'])}" for v in rows)
    return f"CASE CAST({column_sql} AS STRING) {whens} ELSE {default} END"


def expand(store: StateStore, sql: str, *, live: bool = False, system: str | None = None) -> str:
    """Replace every CODE_MAP('<ref>', col) with the CASE of the approved (or live) version."""
    out, pos = [], 0
    for m in CODE_MAP.finditer(sql):
        if m.start() < pos:
            continue
        col, end = _split_call(sql, m.end())
        out.append(sql[pos : m.start()])
        out.append(f"({case_sql(store, ref_id(m.group(1)), col, live=live, system=system)})")
        pos = end
    out.append(sql[pos:])
    return "".join(out)


def observed(g: Gaia, asset_id: str, column: str) -> list[dict[str, Any]]:
    t = g.engine.table_name(AssetRef.parse(asset_id))
    return [
        {"code": str(r["v"]), "rows": int(r["n"])}
        for r in g.engine.sql(
            f"SELECT CAST({_q(column)} AS STRING) AS v, COUNT(*) AS n FROM {t} WHERE {_q(column)} IS NOT NULL "
            f"GROUP BY {_q(column)} ORDER BY n DESC LIMIT {MAX_CODES}"
        )
    ]


@ai_lineage.scoped
def ensure_ref_table(
    g: Gaia,
    gateway: Gateway,
    name: str,
    asset_id: str,
    column: str,
    target: dict[str, Any],
    owner: str,
    system: str | None = None,
) -> dict[str, Any] | None:
    """Propose a reference table from the codes observed in ``asset_id.column``, or a new version adding
    codes the current one doesn't have. Returns the live row, or None for a sensitive column (add it by hand)."""
    from gaia.services.masking import Sensitivity

    if Sensitivity(g).verdict(asset_id, column).sensitive:
        # A crosswalk keeps raw codes and sends them to the model: never for a sensitive column (D-119).
        return None
    rid = ref_id(name)
    head = version_at(g.store, rid, live=True)
    seen = observed(g, asset_id, column)
    known = {str(v["source_code"]) for v in values(g.store, rid, int(head["version"]))} if head else set()
    new_codes = [o for o in seen if o["code"] not in known]
    if head is not None and not new_codes:
        return head
    ctx = {
        "reference_table": rid,
        "source": f"{asset_id}.{column}",
        "observed": new_codes,
        "target_column": target,
        "existing": [
            {"source_code": v["source_code"], "target_value": v["target_value"]}
            for v in (values(g.store, rid, int(head["version"])) if head else [])
        ],
    }
    sent = {  # raw codes go to the model: name the column and count them (D-133)
        "tables": [asset_id],
        "columns": [f"{asset_id}.{column}"],
        "sample_values_sent": len(ctx["observed"]) + len(ctx["existing"]),
    }
    resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx, manifest_extra=sent), CrosswalkResponse)
    ai_lineage.adopt(getattr(gateway, "last_call", None))
    rows_of = {o["code"]: o["rows"] for o in seen}
    proposed = {v.source_code: v for v in resp.values if v.source_code in rows_of}
    unmapped = [
        c for c in rows_of if c not in known and (c not in proposed or proposed[c].target_value is None)
    ]
    total = sum(rows_of.values()) or 1
    ev = [
        f"{len(seen)} codes seen in {AssetRef.parse(asset_id).table}.{column}",
        *(
            f"{c} ({rows_of[c] / total:.1%} of rows) has no translation: it becomes '{resp.default_value}'"
            for c in unmapped
        ),
    ]
    if head is not None:
        ev.insert(0, f"new codes since version {head['version']}: {', '.join(o['code'] for o in new_codes)}")
    row = {
        **(head or {}),
        "ref_table_id": rid,
        "name": name,
        "description": resp.description,
        "source_asset": asset_id,
        "source_column": column,
        "default_value": head["default_value"] if head and head.get("default_value") else resp.default_value,
        "owner": owner,
        "dq_rule_id": head.get("dq_rule_id") if head else None,
        "status": Status.NEEDS_OWNER.value,
        "confidence": round(min((v.confidence for v in proposed.values()), default=0.5), 2),
        "evidence_json": items.dumps(ev),
        "rationale": "Translations proposed from the codes in the data; the default covers anything else.",
        "proposed_by": f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
        "proposed_at": items.now(),
        "assigned_role": Role.OWNER.value,
        "assigned_to": owner,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    cur = items.get_current(g.store, "ref_table", rid)
    new = items.add_version(
        g.store,
        "ref_table",
        cur,
        row,
        actor=str(row["proposed_by"]),
        actor_type=ActorType.AI,
        action="propose:crosswalk",
    )
    keep = values(g.store, rid, int(head["version"])) if head else []
    vals = [{**v, "ref_version": new["version"]} for v in keep] + [
        {
            "ref_table_id": rid,
            "ref_version": new["version"],
            "source_system": system,
            "source_code": c,
            "target_value": proposed[c].target_value if c in proposed else None,
            "effective_from": items.now(),
            "effective_to": None,
            "observed_count": rows_of[c],
            "origin": "ai",
        }
        for c in [o["code"] for o in new_codes]
    ]
    if vals:
        g.store.insert("gaia_ref_values", vals)
    return new


def save_values(
    store: StateStore, ref_table_id: str, rows: list[dict[str, Any]], default_value: str | None, actor: str
) -> dict[str, Any]:
    """A person's edit of the translations: a new version for review."""
    cur = items.get_current(store, "ref_table", ref_table_id)
    if cur is None:
        raise ValueError(f"No reference table {ref_table_id}.")
    clean: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for r in rows:
        code = str(r.get("source_code") or "").strip()
        if not code:
            continue
        if code in seen:
            raise ValueError(f"Code {code} is listed twice.")
        seen.add(code)
        tv = r.get("target_value")
        clean.append(
            {
                "code": code,
                "value": None if tv in (None, "") else str(tv),
                "system": r.get("source_system") or None,
            }
        )
    if not clean:
        raise ValueError("A reference table needs at least one code.")
    new = items.add_version(
        store,
        "ref_table",
        cur,
        {
            **cur,
            "default_value": default_value if default_value is not None else cur.get("default_value"),
            "status": Status.PROPOSED.value,
            "proposed_by": f"user:{actor}",
            "proposed_at": items.now(),
            "assigned_role": Role.OWNER.value,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
        },
        actor=actor,
        actor_type=ActorType.USER,
        action="edit:ref-values",
    )
    old = {str(v["source_code"]): v for v in values(store, ref_table_id, int(cur["version"]))}
    store.insert(
        "gaia_ref_values",
        [
            {
                "ref_table_id": ref_table_id,
                "ref_version": new["version"],
                "source_system": c["system"],
                "source_code": c["code"],
                "target_value": c["value"],
                "effective_from": items.now(),
                "effective_to": None,
                "observed_count": (old.get(str(c["code"])) or {}).get("observed_count"),
                "origin": _origin(old.get(str(c["code"])), c["value"]),
            }
            for c in clean
        ],
    )
    return new


def carry_values(store: StateStore, row: dict[str, Any]) -> None:
    """A version made by editing only the table's fields keeps the previous version's translations."""
    rid, ver = str(row["ref_table_id"]), int(row["version"])
    if ver <= 1 or values(store, rid, ver):
        return
    prev = next((v for v in range(ver - 1, 0, -1) if values(store, rid, v)), None)
    if prev is not None:
        store.insert("gaia_ref_values", [{**v, "ref_version": ver} for v in values(store, rid, prev)])


def _origin(old: dict[str, Any] | None, value: str | None) -> str:
    return "person" if old is None or old.get("target_value") != value else str(old.get("origin") or "person")


def after_approved(store: StateStore, row: dict[str, Any]) -> None:
    """An approved reference table guards its source column: an ``accepted_values`` Quality rule (warn)
    over its codes, so a new code with no translation raises an alert instead of silently becoming the
    default."""
    carry_values(store, row)
    if "quality" not in items.installed_modules(store) or not row.get("source_asset"):
        return
    codes = sorted(
        str(v["source_code"])
        for v in values(store, str(row["ref_table_id"]), int(row["version"]))
        if v.get("target_value") is not None
    )
    rid = f"ref-{row['ref_table_id']}"
    cur = items.get_current(store, "dq_rule", rid)
    params = items.dumps({"values": codes})
    if cur is not None and cur["params_json"] == params and cur["status"] in APPROVED:
        return
    new = {
        **(cur or {}),
        "rule_id": rid,
        "asset_id": row["source_asset"],
        "column_name": row["source_column"],
        "rule_type": "accepted_values",
        "params_json": params,
        "severity": "warn",
        "description": f"Every {row['source_column']} code has a translation in reference table {row['name']}",
        "origin": "reference_table",
        "status": Status.APPROVED.value,
        "confidence": 1.0,
        "evidence_json": items.dumps(
            [f"reference table {row['name']} version {row['version']} was approved"]
        ),
        "rationale": f"Codes outside the table become '{row.get('default_value')}'; this alerts when one shows up.",
        "proposed_by": "rule:reference-table",
        "proposed_at": items.now(),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": "rule:reference-table",  # derived (D-132): the person approved the table, not this rule
        "reviewed_at": items.now(),
        "review_note": f"Follows reference table {row['name']} v{row['version']} approved by {row.get('reviewer')}.",
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    items.add_version(
        store,
        "dq_rule",
        cur,
        new,
        actor="rule:reference-table",
        actor_type=ActorType.SERVICE,
        action="derive:ref-alert",
        lineage=ai_lineage.Lineage(
            None, ai_lineage.ref("ref_table", str(row["ref_table_id"]), row["version"])
        ),
    )
    if row.get("dq_rule_id") != rid:
        items.set_fields(
            store, "ref_table", row, {"dq_rule_id": rid}, actor="rule:reference-table", action="link_dq_rule"
        )
