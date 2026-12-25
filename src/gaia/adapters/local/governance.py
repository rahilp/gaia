"""Governance on the local stand-in for Unity Catalog. It shows the SQL Databricks would run and records the
result; local queries are not masked or filtered."""

from __future__ import annotations

import json

from gaia.adapters.databricks.governance import statements as databricks_statements
from gaia.adapters.local.engine import LocalSparkEngine
from gaia.adapters.local.platform import LocalPlatform
from gaia.domain.assets import AssetRef
from gaia.domain.governance import Control, FilterState, Grant, MaskState, TableState
from gaia.domain.pipelines import PipelineSpec
from gaia.domain.scrub import scrub_error

PRINCIPAL = "gaia-local-sp"


class LocalGovernanceOps:
    def __init__(self, platform: LocalPlatform, engine: LocalSparkEngine) -> None:
        self.platform = platform
        self.engine = engine

    def statements(self, control: Control, state: TableState) -> list[str]:
        return databricks_statements(control, state)

    def states(self, assets: list[AssetRef]) -> tuple[dict[str, TableState], dict[str, str]]:
        out: dict[str, TableState] = {}
        errors: dict[str, str] = {}
        built = self._built()
        for a in assets:
            key = a.asset_id.lower()
            try:
                cols = {n: t for n, t, _ in self.engine.columns(a)}
            except Exception as e:
                errors[key] = scrub_error(e)
                continue
            live = self.platform.governance(key)
            kind, coded = built.get(f"{a.schema_}.{a.table}".lower(), ("MANAGED", {}))
            filt = live.get("row_filter")
            st = TableState(
                asset_id=a.asset_id,
                table_type=kind,
                owner=live.get("owner") or self.platform.owner_of(a.asset_id),
                columns=cols,
                tags={c.lower(): self.platform.get_tags(f"{a.asset_id}.{c}") for c in cols},
                policies=[],
            )
            for c, fn in coded.items():
                st.masks[c.lower()] = MaskState(function=fn, body=self.platform.governance(fn).get("body"))
            for c, m in (live.get("masks") or {}).items():
                st.masks[c] = MaskState(**m)
            st.row_filter = FilterState(**filt) if filt else None
            out[key] = st
        return out, errors

    def _built(self) -> dict[str, tuple[str, dict[str, str]]]:
        """schema.table -> its type and the masks in its code, for what the local pipelines build."""
        out: dict[str, tuple[str, dict[str, str]]] = {}
        for f in sorted((self.engine.data_dir / "_pipelines").glob("*/spec.json")):
            spec = PipelineSpec.model_validate_json(f.read_text())
            if spec.style != "sdp":
                continue
            for d in spec.datasets:
                if d.kind != "temp_view":
                    kind = "MATERIALIZED_VIEW" if d.kind == "materialized_view" else "STREAMING_TABLE"
                    out[f"{spec.schema_}.{d.name}".lower()] = (kind, d.masks)
                if any(e.action == "quarantine" for e in d.expectations):
                    stream = any("{{stream:" in x for x in [d.sql or "", *(w.sql for w in d.flows)])
                    kind = "STREAMING_TABLE" if stream else "MATERIALIZED_VIEW"
                    out[f"{spec.schema_}.{d.quarantine_name()}".lower()] = (kind, d.masks)
        return out

    def grants(self, asset: AssetRef) -> list[Grant]:
        return [Grant(**g) for g in self.platform.governance(asset.asset_id).get("grants") or []]

    def apply(self, control: Control, statements: list[str]) -> None:
        key = control.asset_id.lower()
        live = json.loads(json.dumps(self.platform.governance(key)))
        p, col, removing = (
            control.params,
            str(control.column_name or "").lower(),
            control.operation == "remove",
        )
        body = next((s.split(" RETURN ", 1)[1] for s in statements if s.startswith("CREATE")), None)
        if control.function and body is not None:
            self.platform.set_governance(control.function, {"body": body}, actor=PRINCIPAL)
        if control.kind == "mask":
            masks = live.setdefault("masks", {})
            if removing:
                masks.pop(col, None)
            else:
                masks[col] = {
                    "function": control.function,
                    "body": body or self.platform.governance(control.function).get("body"),
                }
        elif control.kind == "row_filter":
            live["row_filter"] = (
                None if removing else {"function": control.function, "columns": [p["column"]], "body": body}
            )
        elif control.kind == "grant":
            who, priv = str(p["principal"]), str(p["privilege"])
            grants = [
                g
                for g in live.get("grants") or []
                if (g["principal"].lower(), g["privilege"], g.get("level", "TABLE"))
                != (who.lower(), priv, "TABLE")
            ]
            live["grants"] = [*grants, *([] if removing else [{"principal": who, "privilege": priv}])]
        elif control.kind == "owner":
            live["owner"] = p["owner"]
        else:
            obj = f"{control.asset_id}.{control.column_name}"
            if removing:
                self.platform.unset_tag(obj, str(p["tag"]), actor=PRINCIPAL)
            else:
                self.platform.set_tag(obj, str(p["tag"]), str(p.get("value") or ""), actor=PRINCIPAL)
            return
        self.platform.set_governance(key, live, actor=PRINCIPAL)
