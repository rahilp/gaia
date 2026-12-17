"""Optional export of approved rules as Databricks Labs DQX checks (spec 9, "optional DQX export").

Row rules become ``sql_expression`` checks (the same condition GAIA's executor uses), uniqueness becomes
``is_unique``. Dataset-level rules (row counts, freshness, referential, custom dataset SQL) stay in GAIA's
own run and are listed as comments, so the export never silently drops a rule.
"""

from __future__ import annotations

from typing import Any

import yaml

from gaia.domain.assets import AssetRef
from gaia.services.container import Gaia
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.quality.rules import runnable_rules, spec_from_row


def export_dqx(g: Gaia, asset_id: str) -> str:
    asset = AssetRef.parse(asset_id)
    schema = g.collector.describe(asset)
    table = g.engine.table_name(asset)
    checks: list[dict[str, Any]] = []
    skipped: list[str] = []
    for row in runnable_rules(g.store, asset_id):
        spec = spec_from_row(row)
        criticality = "error" if spec.severity == "error" else "warn"
        if spec.type in ("unique", "unique_combination"):
            cols = (
                [str(spec.column)]
                if spec.type == "unique"
                else [str(c) for c in spec.params.get("columns") or []]
            )
            checks.append(
                {
                    "name": spec.id,
                    "criticality": criticality,
                    "check": {"function": "is_unique", "arguments": {"columns": cols}},
                }
            )
            continue
        try:
            compiled = compile_rule(spec, schema, table)
        except RuleCompileError as e:
            skipped.append(f"{spec.id}: {e}")
            continue
        if compiled.kind != "row" or not compiled.fail_expr:
            skipped.append(f"{spec.id}: {spec.type} is a dataset-level rule; it runs in gaia-dq-run")
            continue
        checks.append(
            {
                "name": spec.id,
                "criticality": criticality,
                "check": {
                    "function": "sql_expression",
                    "arguments": {
                        "expression": f"NOT coalesce({compiled.fail_expr}, false)",
                        "msg": spec.description or spec.id,
                        "columns": [c for c in compiled.columns if c],
                    },
                },
            }
        )
    header = [f"# DQX checks exported by GAIA for {asset_id}. Approved rules only; edit them in GAIA."]
    header += [f"# not exported: {s}" for s in skipped]
    body = yaml.safe_dump(checks, sort_keys=False, allow_unicode=True) if checks else "[]\n"
    return "\n".join(header) + "\n" + body
