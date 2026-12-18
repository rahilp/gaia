"""Settings managed in the review app (D-059).

``gaia.yaml`` holds the install-time defaults. Admins change settings in the app; each change is stored per
section in ``gaia_settings`` and merged over the file whenever a job or the app starts, so the file never has
to be edited after install. Where GAIA keeps its own state (catalog, schema), the adapter and the platform
can't be changed this way: settings live in that state.
"""

from __future__ import annotations

import json
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain import ActorType
from gaia.domain.config import GaiaConfig
from gaia.services import items

TABLE = "gaia_settings"

# section -> fields an admin may change in the app (None: every field of the section)
EDITABLE: dict[str, set[str] | None] = {
    "scope": None,
    "context": {"query_history_days", "lineage_hops", "query_history_table"},
    "llm": {
        "chat_endpoint",
        "embed_endpoint",
        "max_tokens_per_run",
        "max_tokens_per_month",
        "concurrency",
        "response_format",
        "cost_per_1k_input",
        "cost_per_1k_output",
    },
    "privacy": {"send_samples", "mask_pii", "max_sample_values", "honor_platform_pii_tags"},
    "review": None,
    "publish": {"mode", "comment_template", "write_tags", "governed_mode"},
    "quality": {
        "max_dryrun_fail_rate",
        "anomaly_window_runs",
        "anomaly_z",
        "notify_webhook",
        "default_freshness_hours",
        "monitor_min_history",
    },
    "mapping": {"target_schema", "write_mode", "sample_rows", "row_count_tolerance"},
    "semantics": {"metric_view_schema", "group_by", "view_name_template", "min_usage"},
    "databricks": {"notify_webhook", "app_url"},
}


def saved(store: StateStore) -> dict[str, dict[str, Any]]:
    """Section -> the values saved in the app (only the fields that were changed)."""
    if not store.table_exists(TABLE):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in store.select(TABLE):
        try:
            out[str(r["section"])] = json.loads(r["value_json"])
        except (TypeError, ValueError):
            continue
    return out


def merge(cfg: GaiaConfig, overrides: dict[str, dict[str, Any]]) -> GaiaConfig:
    raw = cfg.model_dump(by_alias=True)
    for section, values in overrides.items():
        allowed = EDITABLE.get(section, set())
        if allowed is not None and not allowed:
            continue
        for k, v in values.items():
            if allowed is None or k in allowed:
                raw.setdefault(section, {})[k] = v
    return GaiaConfig.model_validate(raw)


def effective(cfg: GaiaConfig, store: StateStore) -> GaiaConfig:
    """``cfg`` with the app's saved settings applied. A store that can't be read yet leaves ``cfg`` as is."""
    try:
        return merge(cfg, saved(store))
    except Exception:  # before setup, or unreadable: the file's settings still work
        return cfg


def save(store: StateStore, cfg: GaiaConfig, section: str, values: dict[str, Any], actor: str) -> GaiaConfig:
    """Validate and save one section. Returns the new effective config; raises ValueError if invalid."""
    if section not in EDITABLE:
        raise ValueError(f"{section} settings can't be changed in the app")
    allowed = EDITABLE[section]
    bad = set(values) - allowed if allowed is not None else set()
    if bad:
        raise ValueError(f"these {section} settings can't be changed in the app: {', '.join(sorted(bad))}")
    current = saved(store)
    before = current.get(section, {})
    after = {**before, **values}
    try:
        new_cfg = merge(cfg, {**current, section: after})
    except Exception as e:  # pydantic ValidationError -> a message the app can show
        raise ValueError(f"invalid {section} settings: {e}") from e
    store.delete(TABLE, {"section": section})
    store.insert(
        TABLE,
        [
            {
                "section": section,
                "value_json": json.dumps(after),
                "updated_by": actor,
                "updated_at": items.now(),
            }
        ],
    )
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="settings",
        entity_id=section,
        action="update",
        before=before,
        after=after,
    )
    return new_cfg


def reset(store: StateStore, section: str, actor: str, keys: list[str] | None = None) -> None:
    """Back to the install defaults in gaia.yaml: a whole section, or only ``keys`` of it."""
    before = saved(store).get(section, {})
    after = {k: v for k, v in before.items() if keys is not None and k not in keys}
    store.delete(TABLE, {"section": section})
    if after:
        store.insert(
            TABLE,
            [
                {
                    "section": section,
                    "value_json": json.dumps(after),
                    "updated_by": actor,
                    "updated_at": items.now(),
                }
            ],
        )
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="settings",
        entity_id=section,
        action="reset",
        before=before,
        after=after,
    )
