"""What the first screen reads, written down, so the first person to open the app doesn't wait for one answer
after another (D-204). After that each page's own list of reads is remembered (``gaia.services.snapshot``).

A read missing here is only slower, and one that isn't needed is only one more statement: the page itself always
decides what it shows. ``tests/e2e/test_first_screen.py`` says when this list no longer fits Home.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from gaia.adapters.base import Row
from gaia.services.items import ITEM_TYPES, QUEUE_VIEW
from gaia.services.snapshot import Read, read

NOW = {"is_current": True}
NEWEST = "started_at DESC"
OPEN = ["open", "acknowledged"]
SAID = ("gaia_column_meanings", "gaia_table_descriptions", "gaia_table_keys")  # what the catalog should say
NEWEST_RESULTS: dict[str, Any] = {"column": "evaluated_at", "newest_per": ("asset_id", "rule_id")}


def month_start() -> str:
    return datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def last_run(job: str, **where: str) -> Read:
    return read("gaia_runs", {"job": job, **where}, order_by=NEWEST, limit=20 if "status" in where else 1)


def start() -> list[Read]:
    """What starting the app reads, with the page that waits for it, which is most often Home. What is installed
    isn't known yet: a read of a table that isn't there fails, and is left out."""
    every = {t.module.value for t in ITEM_TYPES.values()}
    return [read("gaia_settings"), read("gaia_masking_windows"), *frame(), *home(every)]


def frame() -> list[Read]:
    """The menu and the account card, on every page."""
    return [
        read("gaia_roles"),
        read("gaia_install"),
        read("gaia_install", {"status": "installed"}),
        read("gaia_goals", {"status": "active"}),
        read(QUEUE_VIEW),
    ]


def home(installed: Iterable[str]) -> list[Read]:
    on = set(installed)
    out = [
        read("gaia_assets", {"in_scope": True}),
        read("gaia_assets", order_by="asset_id"),
        (
            "select_window",
            "gaia_llm_calls",
            None,
            {"column": "called_at", "since": month_start(), "until": None},
        ),
        read("gaia_runs", order_by=NEWEST, limit=10),
        last_run("gaia-core-discover"),
        last_run("gaia-core-drift"),
        read("gaia_business_rules", {**NOW, "status": ["proposed", "needs_owner"]}),
        read("gaia_drift_events", {"status": "open"}),
        read("gaia_drift_events", {"status": "open"}, order_by="detected_at DESC"),
        read("gaia_genie_spaces"),
        *(read(t.table, NOW) for t in ITEM_TYPES.values() if t.module.value in on and t.name != "pipeline"),
        *(read("gaia_install", {"module": m}) for m in sorted(on)),
    ]
    out += [read(t, {**NOW, "status": ["approved", "published"]}) for t in SAID]
    if "quality" in on:
        out += [
            read("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]}),
            read("gaia_dq_corrections", {**NOW, "status": ["proposed", "needs_owner"]}),
            read("gaia_dq_incidents", {"status": OPEN}),
            read("gaia_dq_incidents", order_by="opened_at DESC"),
            read("gaia_dq_scores", order_by="scored_at"),
            ("select_window", "gaia_dq_results", None, NEWEST_RESULTS),
            last_run("gaia-dq-draft"),
            last_run("gaia-dq-run"),
            read("gaia_dq_corrected", order_by="asset_id"),
            read("gaia_dq_corrected_use"),
        ]
    if "mapping" in on:
        out += [
            read("gaia_map_projects", order_by="created_at DESC"),
            read("gaia_map_projects", order_by="name"),
            read("gaia_match_sets", NOW, order_by="name"),
            read("gaia_match_things", order_by="name"),
            read("gaia_match_pairs"),
            last_run("gaia-map-propose"),
            last_run("gaia-map-codegen"),
        ]
    if "pipelines" in on:
        out += [
            read("gaia_pipelines", NOW),
            read("gaia_pipelines", NOW, order_by="subject_area"),
            read("gaia_pipeline_runs", {"env": "prod"}, limit=1),
            read("gaia_pipeline_requests", order_by="requested_at DESC", limit=200),
            last_run("gaia-pipe-draft"),
            read("gaia_source_systems", NOW, order_by="name"),
        ]
    if "semantics" in on:
        out += [
            read("gaia_kpis"),
            read("gaia_kpis", {"is_current": False}),
            read("gaia_kpi_publications", {"object_type": "metric_view"}),
            read("gaia_kpi_candidates", {"is_current": True, "status": "approved"}),
            last_run("gaia-kpi-discover"),
        ]
    if "governance" in on:
        out += [
            read("gaia_gov_controls", NOW, order_by="asset_id"),
            last_run("gaia-gov-scan"),
        ]
    return out


def screen(title: str, installed: Iterable[str]) -> list[Read]:
    """A page by its title in the menu. What depends on what is open there is read by the page itself."""

    lists: dict[str, list[Read]] = {
        "Meanings": [
            read("gaia_assets", {"in_scope": True}),
            read("gaia_column_meanings", NOW),
            read("gaia_drift_events", {"status": "open"}),
            read("gaia_drift_events", {"status": "open"}, order_by="detected_at DESC"),
        ],
        "To review": [
            read("gaia_assets", {"in_scope": True}),
            *(
                read(f"gaia_{t}", NOW)
                for t in ("column_meanings", "table_meanings", "table_keys", "mappings")
            ),
            read("gaia_second_opinions", {"item_type": "column_meaning"}, order_by="checked_at"),
        ],
        "Tables": [
            read("gaia_assets", {"in_scope": True}),
            *(read(f"gaia_{t}", NOW) for t in ("table_meanings", "table_descriptions")),
            read("gaia_column_meanings", NOW),
            *([read("gaia_dq_scores", order_by="scored_at")] if "quality" in installed else []),
        ],
        "Data quality": [
            read("gaia_dq_rules", NOW),
            ("select_window", "gaia_dq_results", None, NEWEST_RESULTS),
            read("gaia_dq_scores", order_by="scored_at"),
            read("gaia_dq_incidents", order_by="opened_at DESC"),
            last_run("gaia-dq-run"),
        ],
        "KPIs": [
            read("gaia_kpis", NOW, order_by="name"),
            read("gaia_kpis", NOW),
            read("gaia_kpis", {"is_current": False}),
            *(
                read("gaia_kpi_candidates", {"is_current": True, "status": s})
                for s in ("rejected", "approved", ["proposed", "needs_owner"])
            ),
            read("gaia_kpi_candidates", NOW),
            read("gaia_kpi_publications", order_by="published_at DESC"),
            read("gaia_assets", {"in_scope": True}),
        ],
        "Pipelines": [
            read("gaia_pipelines", NOW, order_by="subject_area"),
            *(read(f"gaia_pipeline_{t}", NOW) for t in ("artifacts", "expectations")),
            read("gaia_pipeline_sources", {"is_current": True, "status": ["proposed", "needs_owner"]}),
            read("gaia_pipeline_runs", {"env": "prod"}, limit=1),
            read("gaia_source_systems", NOW, order_by="name"),
            last_run("gaia-pipe-draft"),
            last_run("gaia-pipe-draft", status="succeeded"),
        ],
        "Governance": [
            read("gaia_gov_controls", NOW, order_by="asset_id"),
            read("gaia_gov_controls", NOW),
            last_run("gaia-gov-scan"),
            last_run("gaia-gov-scan", status="succeeded"),
        ],
    }
    return home(installed) if title == "Home" else lists.get(title, [])


def item(item_type: str, item_id: str) -> list[Read]:
    """An item's own page, or a decision on it: who may do what, every version of it, what happened to it."""
    t = ITEM_TYPES.get(item_type)
    if t is None:
        return []
    about = {"entity_type": item_type, "entity_id": item_id}
    return [
        read("gaia_roles"),
        read(t.table, {t.id_col: item_id}, order_by="version"),
        read("gaia_drift_events", about, order_by="detected_at DESC", limit=1),
        read("gaia_audit_log", about),
    ]


def decision(item_type: str, item_id: str) -> list[Read]:
    """What deciding on an item reads before it writes, and the shape of the tables it writes to."""
    t = ITEM_TYPES.get(item_type)
    if t is None:
        return []
    return [
        read("gaia_roles"),
        read(t.table, {t.id_col: item_id}, order_by="version"),
        ("column_types", "gaia_audit_log", None, {}),
    ]


def table(asset_id: str, installed: Iterable[str]) -> list[Read]:
    """One table on Tables: what is known about it, what waits on it and how its checks went."""
    of = {"asset_id": asset_id}
    out = [
        read("gaia_assets", of),
        *(read(f"gaia_{t}", {**of, **NOW}) for t in ("column_meanings", "table_keys")),
        read("gaia_table_descriptions", of),
    ]
    if "quality" in installed:
        out += [
            read("gaia_dq_rules", {**of, **NOW}),
            read("gaia_dq_incidents", of, order_by="opened_at DESC"),
            read("gaia_dq_results", of, order_by="evaluated_at DESC", limit=2000),
        ]
    return out


def saving(action: str) -> list[Read]:
    """What saving settings reads before it writes; the business owners also look at what waits for someone."""
    return [
        read("gaia_roles"),
        read("gaia_settings"),
        ("column_types", "gaia_settings", None, {}),
        ("column_types", "gaia_audit_log", None, {}),
        *([read(QUEUE_VIEW)] if action == "save_ownership" else []),
    ]


def around(item_type: str, row: Row, call_id: str | None) -> list[Read]:
    """What an item's page reads once it knows the item: its table, its column, the AI call that drafted it."""
    asset = str(row.get("asset_id") or row.get("source_asset") or "")
    out = [read("gaia_roles", {"role": "owner"})]
    if asset:
        out.append(read("gaia_column_meanings", {"asset_id": asset, "is_current": True}))
    if item_type == "column_meaning":
        out.append(read("gaia_profiles", {"asset_id": asset, "column_name": str(row["column_name"])}))
        out.append(read("gaia_profiles", {"asset_id": asset}))
    if call_id:
        out.append(read("gaia_llm_calls", {"call_id": call_id}, limit=1))
    return out


def autopilot(installed: Iterable[str]) -> list[Read]:
    """What Gaia looks at to find the next job to start, once Home is drawn."""
    on = set(installed)
    out = [
        *(read("gaia_audit_log", {"entity_type": "job", "action": a}) for a in ("auto_start", "auto_waited")),
        read("gaia_audit_log", {"entity_type": "job", "action": ["auto_retry", "auto_gave_up"]}),
        read("gaia_assets", {"in_scope": True}),
        read("gaia_settings"),
        read("gaia_second_opinions", {"item_type": "column_meaning"}, order_by="checked_at"),
        read(
            "gaia_column_meanings",
            {"is_current": True, "status": "proposed"},
            order_by="asset_id, column_name",
        ),
        read("gaia_column_meanings", NOW),
        read("gaia_runs", order_by=NEWEST),
    ]
    if "quality" in on:
        out += [
            read("gaia_dq_rules"),
            read("gaia_dq_rules", {"is_current": True, "status": ["approved", "published"]}),
        ]
    if "mapping" in on:
        out.append(read("gaia_map_projects"))
    return out
