"""Privacy controls applied before any value is shown, stored or sent to a model (spec 13.2, D-118, D-119).

``gaia.domain.sensitivity.classify`` decides whether a column is sensitive; ``Sensitivity`` gathers what it
needs (platform tags, the column's current meaning, the flag stored with its profile) once per asset.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.config import PrivacyConfig
from gaia.domain.sensitivity import (
    NOT_SENSITIVE,
    SENSITIVE_SEMANTIC_TYPES,
    SENSITIVE_VALUE_PATTERNS,
    Verdict,
    classify,
    is_sensitive_value,
    name_category,
)
from gaia.services.profiling import pattern_shape

if TYPE_CHECKING:
    from gaia.services.container import Gaia

__all__ = [
    "SENSITIVE_SEMANTIC_TYPES",
    "SENSITIVE_VALUE_PATTERNS",
    "Sensitivity",
    "Verdict",
    "column_is_sensitive",
    "is_sensitive_value",
    "mask_profile",
    "mask_rows",
    "mask_top_values",
    "mask_value",
    "remask_all_profiles",
    "remask_profile_column",
]
_RANK = {"approved": 0, "published": 0, "needs_owner": 1, "proposed": 1}


def column_is_sensitive(
    col: ColumnSchema, privacy: PrivacyConfig, approved_semantic_type: str | None = None
) -> bool:
    meaning = (
        {"status": "approved", "semantic_type": approved_semantic_type} if approved_semantic_type else None
    )
    return classify(col.name, privacy=privacy, tags=col.tags, meaning=meaning).sensitive


def _split_ref(ref: str) -> tuple[str | None, str]:
    parts = str(ref).split(".")
    if len(parts) >= 4:
        return ".".join(parts[:3]), parts[-1]
    return None, parts[-1]


class Sensitivity:
    """Verdicts for one job run or app rerun; reads each asset's meanings, stored flags and tags once.

    ``describe=False`` (the app): no DESCRIBE; tags come from the ``ColumnSchema`` passed in or the flag stored
    with the profile at write time."""

    def __init__(self, g: Gaia, *, describe: bool = True) -> None:
        self.g = g
        self.privacy = g.cfg.privacy
        self.describe = describe
        self._meanings: dict[str, dict[str, dict[str, Any]]] = {}
        self._stored: dict[str, dict[str, bool]] = {}
        self._schemas: dict[str, TableSchema | None] = {}

    def _rows(self, table: str, where: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows that say what is sensitive. A table that isn't there says nothing: its module isn't
        installed, or nothing was profiled yet. A table that is there and can't be read stops the work. It was
        read as no rows before, so a column a person had marked as personal was shown, stored and sent to a
        model as if nobody had (D-196)."""
        try:
            return self.g.store.select(table, where)
        except Exception:
            if self.g.store.table_exists(table):
                raise
            return []

    def _meaning(self, asset_id: str, column: str) -> dict[str, Any] | None:
        key = asset_id.lower()
        if key not in self._meanings:
            by_col: dict[str, dict[str, Any]] = {}
            rows = self._rows("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
            for r in rows:
                c = str(r.get("column_name") or "").lower()
                prev = by_col.get(c)
                if prev is None or _RANK.get(str(r.get("status")), 9) < _RANK.get(str(prev.get("status")), 9):
                    by_col[c] = r
            self._meanings[key] = by_col
        return self._meanings[key].get(column.lower())

    def stored(self, asset_id: str, column: str) -> bool | None:
        key = asset_id.lower()
        if key not in self._stored:
            flags: dict[str, bool] = {}
            rows = self._rows("gaia_profiles", {"asset_id": asset_id})
            for r in rows:
                try:
                    data = json.loads(r.get("profile_json") or "{}")
                except ValueError:
                    continue
                if data.get("sensitive") is not None:
                    flags[str(r.get("column_name") or "").lower()] = bool(data["sensitive"])
            self._stored[key] = flags
        return self._stored[key].get(column.lower())

    def tags(self, asset_id: str, column: str) -> dict[str, str] | None:
        if not self.describe or self.g.collector is None:
            return None
        key = asset_id.lower()
        if key not in self._schemas:
            try:
                self._schemas[key] = self.g.collector.describe(AssetRef.parse(asset_id))
            except Exception:
                self._schemas[key] = None
        s = self._schemas[key]
        c = s.column(column) if s else None
        return dict(c.tags) if c else None

    def known(self, asset_id: str | None, column: str) -> bool:
        """Whether tags were readable or a flag was stored: the app fails closed on columns it can't judge."""
        if asset_id is None:
            return False
        return self.stored(asset_id, column) is not None or self.tags(asset_id, column) is not None

    def verdict(
        self,
        asset_id: str | None,
        column: str | ColumnSchema,
        *,
        tags: Mapping[str, str] | None = None,
        stored: bool | None = None,
    ) -> Verdict:
        name = column.name if isinstance(column, ColumnSchema) else str(column)
        if isinstance(column, ColumnSchema) and tags is None:
            tags = column.tags
        if asset_id is None:
            return classify(name, privacy=self.privacy, tags=tags, stored=stored)
        if tags is None:
            tags = self.tags(asset_id, name)
        if stored is None:
            stored = self.stored(asset_id, name)
        return classify(
            name, privacy=self.privacy, tags=tags, meaning=self._meaning(asset_id, name), stored=stored
        )

    def for_schema(self, schema: TableSchema) -> dict[str, Verdict]:
        aid = schema.asset.asset_id
        return {c.name.lower(): self.verdict(aid, c) for c in schema.columns}

    def for_ref(self, ref: str) -> Verdict:
        asset, col = _split_ref(ref)
        return self.verdict(asset, col)

    def target(self, project: Any, column: str) -> Verdict:
        """A target column: its own name, plus every source column its current mappings read."""
        reasons = list(classify(column, privacy=self.privacy).reasons)
        mine = {"project_id": project.project_id, "is_current": True}
        rows = self._rows("gaia_mappings", {**mine, "target_column": column})
        if not rows:  # stores without case-insensitive matching
            rows = [
                r
                for r in self._rows("gaia_mappings", mine)
                if str(r.get("target_column") or "").lower() == column.lower()
            ]
        for r in rows:
            try:
                refs = json.loads(r.get("source_refs_json") or "[]") or []
            except ValueError:
                refs = []
            for ref in refs:
                v = self.for_ref(str(ref))
                reasons.extend(f"source:{x}" for x in v.reasons)
        return Verdict(bool(reasons), tuple(dict.fromkeys(reasons)))

    def sql_predicate(self, asset_ids: Iterable[str]) -> Callable[[str], bool]:
        """Column name -> sensitive, over the given assets (names, tags, meanings, stored flags)."""
        ids = [a for a in asset_ids if a]

        def check(name: str) -> bool:
            n = str(name).strip('`"').split(".")[-1]
            if name_category(n):
                return True
            return any(self.verdict(a, n).sensitive for a in ids)

        return check


def mask_value(value: str | None, *, sensitive_column: bool, privacy: PrivacyConfig) -> str | None:
    if value is None:
        return None
    v = value[: privacy.max_value_chars]
    if privacy.mask_pii and (sensitive_column or is_sensitive_value(v)):
        return pattern_shape(v, max_len=privacy.max_value_chars)
    return v


def mask_rule_params(
    sens: Sensitivity, asset_id: str | None, column: str | ColumnSchema | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Rule params for a prompt: accepted values of a sensitive column masked (D-119)."""
    out = dict(params or {})
    if (
        column is not None
        and isinstance(out.get("values"), list)
        and sens.verdict(asset_id, column).sensitive
    ):
        out["values"] = [
            mask_value(str(v), sensitive_column=True, privacy=sens.privacy) if v is not None else None
            for v in out["values"]
        ]
    return out


def mask_top_values(
    values: list[dict[str, Any]], *, sensitive_column: bool, privacy: PrivacyConfig
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in values[: privacy.max_sample_values]:
        masked = mask_value(item.get("value"), sensitive_column=sensitive_column, privacy=privacy)
        key = str(masked)
        if key in seen:  # masking can collapse values into the same shape
            out[seen[key]]["count"] += item.get("count", 0)
            continue
        seen[key] = len(out)
        out.append({"value": masked, "count": item.get("count", 0)})
    return out


def mask_column_profile(c: ColumnProfile, verdict: Verdict, privacy: PrivacyConfig) -> ColumnProfile:
    """The copy GAIA keeps (D-119): sensitive columns shaped, merged and without quantiles; others masked
    value by value where a value itself looks identifying. Flags record what was done."""
    sensitive = verdict.sensitive
    if not privacy.mask_pii:
        return c.model_copy(
            update={"sensitive": sensitive, "sensitivity": list(verdict.reasons), "values_masked": False}
        )
    tops: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for tv in c.top_values:
        m = (
            mask_value(tv.value, sensitive_column=sensitive, privacy=privacy)
            if tv.value is not None
            else None
        )
        key = str(m)
        if key in seen:
            tops[seen[key]]["count"] += tv.count
            continue
        seen[key] = len(tops)
        tops.append({"value": m, "count": tv.count})

    def one(v: str | None) -> str | None:
        return mask_value(v, sensitive_column=sensitive, privacy=privacy) if v is not None else None

    return c.model_copy(
        update={
            "top_values": [ValueCount(**t) for t in tops],
            "min_value": one(c.min_value),
            "max_value": one(c.max_value),
            "quantiles": {} if sensitive else c.quantiles,
            "sensitive": sensitive,
            "sensitivity": list(verdict.reasons),
            "values_masked": True,
        }
    )


def mask_profile(
    profile: TableProfile, verdicts: Mapping[str, Verdict], privacy: PrivacyConfig
) -> TableProfile:
    cols = [
        mask_column_profile(
            c, verdicts.get(c.column_name.lower()) or classify(c.column_name, privacy=privacy), privacy
        )
        for c in profile.columns
    ]
    return profile.model_copy(update={"columns": cols})


def mask_rows(
    rows: Iterable[Mapping[str, Any]], verdicts: Mapping[str, Verdict], privacy: PrivacyConfig
) -> list[dict[str, Any]]:
    """Mask sample rows; a column with no verdict is treated as sensitive (failing-row samples carry extra
    columns such as the expression's result)."""
    out = []
    for r in rows:
        row: dict[str, Any] = {}
        for k, v in r.items():
            sensitive = verdicts.get(str(k).lower(), Verdict(True, ("unknown",))).sensitive
            row[k] = None if v is None else mask_value(str(v), sensitive_column=sensitive, privacy=privacy)
        out.append(row)
    return out


def remask_profile_column(g: Gaia, asset_id: str, column: str) -> bool:
    """Re-mask one stored profile column now that it is known to be sensitive (an approval). True if changed."""
    if not g.cfg.privacy.mask_pii:
        return False
    rows = [
        r
        for r in g.store.select("gaia_profiles", {"asset_id": asset_id})
        if str(r.get("column_name") or "").lower() == column.lower()
    ]
    changed = False
    sens = Sensitivity(g, describe=False)
    for r in rows:
        data = json.loads(r.get("profile_json") or "{}")
        verdict = sens.verdict(asset_id, column)
        if not verdict.sensitive or (data.get("sensitive") and data.get("values_masked")):
            continue
        extra = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
        prof = mask_column_profile(ColumnProfile.model_validate(data), verdict, g.cfg.privacy)
        g.store.update(
            "gaia_profiles",
            {"profile_json": json.dumps({**prof.model_dump(mode="json"), **extra})},
            {"asset_id": r["asset_id"], "column_name": r["column_name"]},
        )
        changed = True
    v = sens.verdict(asset_id, column)
    if v.sensitive:
        n = remask_history(g, asset_id, column, v)
        if n:
            _audit_remask(g, {f"{asset_id}.{column}": n})
    return changed


def remask_history(g: Gaia, asset_id: str, column: str, verdict: Any) -> int:
    """Mask the column in every stored history snapshot too (D-138). Returns rows changed."""
    from gaia.services import items

    if not g.store.table_exists("gaia_profile_history"):
        return 0
    n = 0
    for r in g.store.select("gaia_profile_history", {"asset_id": asset_id}):
        if str(r.get("column_name") or "").lower() != column.lower():
            continue
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        if data.get("sensitive") and data.get("values_masked"):
            continue
        extra = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
        try:
            prof = mask_column_profile(ColumnProfile.model_validate(data), verdict, g.cfg.privacy)
        except Exception:
            continue
        g.store.update(
            "gaia_profile_history",
            {
                "profile_json": json.dumps({**prof.model_dump(mode="json"), **extra}),
                "remasked_at": items.now(),
            },
            {"snapshot_id": r["snapshot_id"], "asset_id": asset_id, "column_name": r["column_name"]},
        )
        n += 1
    return n


def _audit_remask(g: Gaia, counts: dict[str, int]) -> None:
    from gaia.domain.enums import ActorType
    from gaia.services import items

    items.audit(
        g.store,
        actor="gaia:masking",
        actor_type=ActorType.SERVICE,
        entity_type="profile_history",
        entity_id="remask",
        action="profile_history:remask",
        after={"rows": sum(counts.values()), "columns": sorted(counts)[:50]},
    )


def remask_all_profiles(g: Gaia) -> int:
    """Mask stored profiles written before masking at write time (D-119); run by core setup. Returns columns
    changed. Name, meaning and stored-tag checks only: no DESCRIBE during setup. History snapshots are swept
    on their own: an older unmasked snapshot stays to be masked even when the current profile already is."""
    if not g.store.table_exists("gaia_profiles"):
        return 0
    if not g.cfg.privacy.mask_pii:
        return 0
    sens = Sensitivity(g, describe=False)
    n = 0
    for r in g.store.select("gaia_profiles"):
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        if data.get("values_masked"):
            continue
        extra = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
        try:
            cp = ColumnProfile.model_validate(data)
        except Exception:
            continue
        verdict = sens.verdict(str(r["asset_id"]), str(r["column_name"]))
        prof = mask_column_profile(cp, verdict, g.cfg.privacy)
        g.store.update(
            "gaia_profiles",
            {"profile_json": json.dumps({**prof.model_dump(mode="json"), **extra})},
            {"asset_id": r["asset_id"], "column_name": r["column_name"]},
        )
        n += 1
    hist = _sweep_history(g, sens)
    if hist:
        _audit_remask(g, hist)
    return n


def _sweep_history(g: Gaia, sens: Sensitivity) -> dict[str, int]:
    """Mask every unmasked history row of a sensitive column (D-138). Counts per column."""
    if not g.store.table_exists("gaia_profile_history"):
        return {}
    seen: dict[tuple[str, str], Any] = {}
    out: dict[str, int] = {}
    for r in g.store.select("gaia_profile_history"):
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        if data.get("values_masked"):
            continue
        key = (str(r["asset_id"]), str(r["column_name"]).lower())
        if key not in seen:
            seen[key] = sens.verdict(key[0], str(r["column_name"]))
        if not seen[key].sensitive:
            continue
        h = remask_history(g, key[0], str(r["column_name"]), seen[key])
        if h:
            out[f"{key[0]}.{r['column_name']}"] = h
        seen[key] = NOT_SENSITIVE  # that column's history is done
    return out


__all__ += ["NOT_SENSITIVE", "mask_column_profile"]
