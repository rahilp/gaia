"""Rule rows <-> ``RuleSpec``, rule ids, and the YAML import/export format (spec 9.4, Appendix C)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import yaml

from gaia.adapters.base import Row
from gaia.domain.contracts import RuleSpec
from gaia.services.context import APPROVED

RUNNABLE = APPROVED  # approved and published rules run; proposals only dry-run


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return s[:80] or "rule"


def default_rule_slug(rule: RuleSpec) -> str:
    p = rule.params
    if rule.type == "column_comparison":
        return slug(
            f"{p.get('left') or rule.column}_{p.get('op', '')}_{p.get('right')}".replace(">=", "gte")
            .replace("<=", "lte")
            .replace(">", "gt")
            .replace("<", "lt")
            .replace("!=", "ne")
        )
    if rule.type == "unique_combination":
        return slug("unique_" + "_".join(p.get("columns") or []))
    if rule.type == "custom_sql":
        text = str(p.get("row_condition") or p.get("dataset_sql") or "")
        return f"custom_sql_{hashlib.sha256(text.encode()).hexdigest()[:8]}"
    if rule.type == "freshness":
        return slug(f"fresh_{p.get('timestamp_column') or rule.column or ''}")
    return slug(f"{rule.type}_{rule.column or ''}")


def rule_id_for(asset_id: str, slug_: str) -> str:
    return f"{asset_id.lower()}:{slug_}"


def slug_of(rule_id: str) -> str:
    return rule_id.split(":", 1)[1] if ":" in rule_id else rule_id


def signature(rule: RuleSpec) -> str:
    """What makes two rules the same check (severity and wording don't)."""
    return json.dumps(
        {"type": rule.type, "column": (rule.column or "").lower(), "params": rule.params},
        sort_keys=True,
        default=str,
    )


def spec_from_row(row: Row) -> RuleSpec:
    params = row.get("params_json")
    return RuleSpec(
        id=slug_of(str(row["rule_id"])),
        type=row["rule_type"],
        column=row.get("column_name"),
        params=json.loads(params) if isinstance(params, str) and params else (params or {}),
        severity=row.get("severity") or "warn",
        description=row.get("description"),
    )


def runnable_rules(store: Any, asset_id: str | None = None) -> list[Row]:
    where: dict[str, Any] = {"is_current": True, "status": RUNNABLE}
    if asset_id:
        where["asset_id"] = asset_id
    return store.select("gaia_dq_rules", where, order_by="rule_id")


# --- YAML ---------------------------------------------------------------------------------------------
def to_yaml(asset_id: str, rows: list[Row]) -> str:
    rules = []
    for r in rows:
        spec = spec_from_row(r)
        d: dict[str, Any] = {"id": spec.id, "type": spec.type}
        if spec.column:
            d["column"] = spec.column
        if spec.params:
            d["params"] = spec.params
        d["severity"] = spec.severity
        if spec.description:
            d["description"] = spec.description
        rules.append(d)
    return yaml.safe_dump({"asset": asset_id, "rules": rules}, sort_keys=False, allow_unicode=True)


def from_yaml(text: str) -> tuple[str, list[RuleSpec]]:
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict) or "asset" not in data:
        raise ValueError("rule YAML needs an `asset` and a `rules` list (Appendix C)")
    specs = [RuleSpec.model_validate(r) for r in data.get("rules") or []]
    ids = [s.id for s in specs]
    if len(ids) != len(set(ids)):
        raise ValueError("rule ids must be unique within an asset")
    return str(data["asset"]), specs
