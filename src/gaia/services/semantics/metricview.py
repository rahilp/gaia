"""Publish certified KPIs as Unity Catalog metric views (spec 11.6), and catch edits made outside GAIA.

One metric view per source table (``semantics.group_by: fact_table``). Every certified KPI on that table is
a measure; dimensions are the union of the KPIs' approved dimensions. The YAML template lives only here
(``build_yaml``) so it is easy to update when the metric view specification changes (DECISIONS D-033).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Iterable
from typing import Any

import yaml

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.platform_writes import platform_write
from gaia.services.publish import PUBLISHER, PublishStats, drift_resolution, resolve_drift, text_hash
from gaia.services.semantics.sql import measure_value, read_from

SPEC_VERSION = 1.1  # metric view YAML specification version (a number in the YAML)
VIEW_COMMENT = "KPIs certified in Gaia. Change them in Gaia (KPI library), not here: edits made here are flagged for review."
GAIA_MARK = "certified in gaia"  # in the comment of every metric view Gaia makes
DRIFT = "gaia:drift"
DRIFT_QUESTION = (
    "This KPI was changed in the metric view, outside Gaia. Keep the change or restore the approved version?"
)
GONE_QUESTION = "This KPI was removed from its metric view outside Gaia. Put it back?"
STAGING_SUFFIX = "__gaia_check"  # transient view a new definition is checked on before replace (D-129)
log = logging.getLogger(__name__)
_CERT = re.compile(r"(?:\s*Unit: [^\n]{1,40}\.)?\s*Certified \d{4}-\d{2}-\d{2}\. Owner: .*$")


class NotPublishable(RuntimeError):
    pass


def measure_name(kpi_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", kpi_name.lower()).strip("_")


def view_ref(g: Gaia, source_asset: str) -> AssetRef:
    return view_refs(g, [source_asset])[source_asset]


def view_refs(g: Gaia, sources: Iterable[str]) -> dict[str, AssetRef]:
    """The metric view of each source table. The one its KPIs were published to stays, because dashboards read it
    there. Otherwise the usual name, unless another table of the same name has it or wants it too: then the name
    says which schema the table is in."""
    cfg = g.cfg.semantics
    if not cfg.metric_view_schema:
        raise NotPublishable("set semantics.metric_view_schema before publishing KPIs")
    holds, wanted = _in_use(g)
    kept = {src: name for src, name in holds.values()}  # a table's latest view comes last
    out: dict[str, AssetRef] = {}
    for source in sources:
        src = source.lower()
        if src in kept:
            out[source] = AssetRef.parse(kept[src])
            continue
        ref = AssetRef.parse(source)
        place = g.cfg.home(cfg.metric_view_schema, [source])
        longer = f"{ref.schema_}_{ref.table}"
        full = f"{ref.catalog}_{longer}"
        names = [ref.table, longer, full, f"{full}_{hashlib.sha256(src.encode()).hexdigest()[:8]}"]
        views = [AssetRef.parse(f"{place}.{cfg.view_name_template.format(table=n).lower()}") for n in names]
        if place != cfg.metric_view_schema:  # one that is in use for this table stays where it is (D-264)
            usual = AssetRef.parse(f"{cfg.metric_view_schema}.{views[0].table}")
            try:
                there = usual.asset_id.lower() not in holds and _made_for(g, usual, source)
            except Exception:
                there = False
            if there:
                out[source] = usual
                continue
        twins = {
            o for o in wanted if o != src and o.split(".")[-1] == ref.table.lower()
            and g.cfg.home(cfg.metric_view_schema, [o]) == place
        }  # fmt: skip
        free = [v for v in views if v.asset_id.lower() not in holds]
        if twins and len(free) > 1 and free[0] == views[0]:
            free = free[1:]
        out[source] = free[0] if free else views[-1]
    return out


def _in_use(g: Gaia) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """The views Gaia published to (lower case), each with the source table it was last written for and its name as
    written, and every source table that has KPIs now."""
    if not g.store.table_exists("gaia_kpis"):
        return {}, set()
    kpis = g.store.select("gaia_kpis")
    source = {(str(k["kpi_id"]), int(k["version"] or 0)): str(k["source_asset"] or "").lower() for k in kpis}
    holds: dict[str, tuple[str, str]] = {}
    pubs = g.store.select("gaia_kpi_publications", {"object_type": "metric_view"})
    for p in sorted(pubs, key=lambda r: str(r.get("published_at") or "")):
        view = str(p["object_ref"]).split("#")[0]
        if src := source.get((str(p["kpi_id"]), int(p["kpi_version"] or 0))):
            holds.pop(view.lower(), None)
            holds[view.lower()] = (src, view)
    over = (Status.REJECTED.value, Status.RETIRED.value, Status.SUPERSEDED.value)
    now = {
        str(k["source_asset"]).lower()
        for k in kpis
        if k.get("is_current") and k.get("source_asset") and k["status"] not in over
    }
    return holds, now


def _published_for(g: Gaia, view: AssetRef, source_asset: str) -> bool:
    return _in_use(g)[0].get(view.asset_id.lower(), ("", ""))[0] == source_asset.lower()


def _made_for(g: Gaia, view: AssetRef, source_asset: str) -> bool:
    """Whether the view that is there now is the one Gaia made for this table."""
    try:
        spec = yaml.safe_load(g.publisher.get_metric_view(view) or "")
    except yaml.YAMLError:
        return False
    if not isinstance(spec, dict):
        return False
    marked = GAIA_MARK in str(spec.get("comment") or "").lower()
    reads = str(spec.get("source") or "").lower() in _reads(g, source_asset)
    if _published_for(g, view, source_asset):
        return marked or reads  # people may have changed one of the two since
    return marked and reads


def _reads(g: Gaia, source_asset: str) -> set[str]:
    """What a view of this table's KPIs can be on: the table, or its corrected copy (D-218)."""
    from gaia.services.quality.correct import corrected_row

    copy = corrected_row(g, source_asset)
    return {source_asset.lower(), *([str(copy["target_object"]).lower()] if copy else [])}


def taken(g: Gaia, view: AssetRef, source_asset: str) -> str | None:
    """Why Gaia can't write this view: something is there that it didn't make for this table."""
    there = g.publisher.get_metric_view(view) is not None or (
        g.engine is not None and g.engine.table_exists(view)
    )
    if not there or _made_for(g, view, source_asset):
        return None
    what = "Rename or remove it"
    # A view that is in use keeps its name whatever the setting says.
    if not _published_for(g, view, source_asset):
        what += ", or change Metric view name in Settings, Modules, KPIs"
    return (
        f"{view.asset_id} already exists, and Gaia didn't make it for {source_asset}, so Gaia left it as it is. "
        f"{what}. Gaia then publishes this KPI on its next run"
    )


def measure_comment(kpi: Row) -> str:
    certified = str(kpi.get("certified_at") or items.now())[:10]
    unit = f" Unit: {kpi['unit']}." if kpi.get("unit") else ""
    return f"{kpi['business_definition']}{unit} Certified {certified}. Owner: {kpi['owner']}."


def measure_entry(kpi: Row) -> dict[str, str]:
    return {
        "name": measure_name(str(kpi["name"])),
        "expr": str(kpi["expression_sql"]),
        "comment": measure_comment(kpi),
    }


def entry_hash(entry: dict[str, Any] | None) -> str | None:
    if entry is None:
        return None
    keep = {k: str(entry.get(k) or "") for k in ("name", "expr", "comment")}
    return text_hash(json.dumps(keep, sort_keys=True))


def live_version(g: Gaia, current: Row) -> Row | None:
    """The published version of a KPI whose current version waits for a decision: a formula a person changed
    (D-198), or one a changed business rule sent back to review. Its measure stays in the metric view until the
    decision, so a waiting change takes nothing away from the people who use the number. None when the KPI
    was never published, or was retired, rejected or changed outside Gaia since."""
    if current["status"] not in items.WAITING:
        return None
    hist = {int(h["version"]): h for h in items.history(g.store, "kpi", str(current["kpi_id"]))}
    v = int(current["version"]) - 1
    while v in hist:
        status = hist[v]["status"]
        if status == Status.PUBLISHED.value:
            return hist[v]
        if status not in (*items.WAITING, Status.APPROVED.value):
            return None
        v -= 1
    return None


def view_kpis(g: Gaia, source_asset: str, including: Row | None = None) -> list[Row]:
    """Certified KPIs that belong in the view: current and approved or published (plus the one publishing),
    and the published version of each KPI whose change is waiting (``live_version``)."""
    current = g.store.select("gaia_kpis", {"source_asset": source_asset, "is_current": True})
    rows = [r for r in current if r["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)]
    rows += [k for r in current if (k := live_version(g, r)) is not None]
    if including is not None:
        rows = [r for r in rows if r["kpi_id"] != including["kpi_id"]] + [including]
    return sorted(rows, key=lambda r: measure_name(str(r["name"])))


def build_yaml(source_asset: str, kpis: list[Row]) -> str:
    dims: dict[str, dict[str, str]] = {}
    for k in kpis:
        for d in items.loads(k.get("dimensions_json"), []) or []:
            if isinstance(d, dict) and d.get("name") and d.get("expr"):
                dims.setdefault(
                    str(d["name"]), {k2: str(v) for k2, v in d.items() if k2 in ("name", "expr", "comment")}
                )
    owners = sorted({str(k["owner"]) for k in kpis if k.get("owner")})
    spec: dict[str, Any] = {
        "version": SPEC_VERSION,
        "comment": VIEW_COMMENT + (f" Owners: {', '.join(owners)}." if owners else ""),
        "source": source_asset,
        "dimensions": list(dims.values()),
        "measures": [measure_entry(k) for k in kpis],
    }
    text = str(yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=1000))
    if "$$" not in text:
        return text
    # The statement that creates the view wraps this YAML in $$ ... $$, so the YAML may not hold "$$" itself.
    # One KPI described as "total $$ billed" used to stop every KPI on its table from publishing, with an
    # error that named neither (D-199). Text with "$$" goes in double quotes, where the second "$" can be
    # written as the escape \x24: it reads back as the same text.
    return str(yaml.dump(spec, Dumper=_DollarSafe, sort_keys=False, allow_unicode=True, width=1000)).replace(
        "$$", "$\\x24"
    )


class _DollarSafe(yaml.SafeDumper):
    """Writes text that holds "$$" in double quotes; everything else as ``yaml.safe_dump`` does."""


def _dollar_text(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"' if "$$" in data else None)


_DollarSafe.add_representer(str, _dollar_text)


def create_statement(view: AssetRef, yaml_text: str) -> str:
    """The Databricks statement; the Databricks publisher runs this (spec 11.6, Appendix E.2)."""
    return f"CREATE OR REPLACE VIEW {view.asset_id}\nWITH METRICS\nLANGUAGE YAML\nAS $$\n{yaml_text}$$"


def live_measures(g: Gaia, view: AssetRef) -> dict[str, dict[str, Any]] | None:
    text = g.publisher.get_metric_view(view)
    if text is None:
        return None
    try:
        spec = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    if not isinstance(spec, dict):  # an ordinary view
        return {}
    return {str(m.get("name")): m for m in spec.get("measures") or [] if isinstance(m, dict)}


def _close(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is b
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-6)
    except (TypeError, ValueError):
        return bool(a == b)


# --- drift -------------------------------------------------------------------------------------------------
def detect_kpi_drift(g: Gaia, row: Row, live: dict[str, Any] | None) -> Row:
    """Record a drift event and propose the platform's version for the owner (spec 8.9 applied to KPIs)."""
    view = view_ref(g, str(row["source_asset"]))
    live_text = json.dumps(live, sort_keys=True, default=str) if live is not None else None
    from gaia.services.drift import attribute

    att = attribute(g, view, None, "metric_view", row.get("published_at"))  # only changes since our publish
    g.store.insert(
        "gaia_drift_events",
        [
            items.existing(
                g.store,
                "gaia_drift_events",
                {
                    "drift_id": items.new_id(),
                    "entity_type": "kpi",
                    "entity_id": row["kpi_id"],
                    "platform_value": live_text,
                    "gaia_value": json.dumps(measure_entry(row), sort_keys=True),
                    "detected_at": items.now(),
                    "status": "open",
                    "drift_kind": "metric_view",
                    **att,
                },
            )
        ],
    )
    if row["status"] == Status.PUBLISHED.value:
        items.set_status(g.store, "kpi", row, Status.DRIFTED, actor=DRIFT, actor_type=ActorType.SERVICE)
    who = att["changed_by"] or "unknown"
    proposal = dict(row)
    if live is not None:
        proposal.update(
            expression_sql=str(live.get("expr") or row["expression_sql"]),
            business_definition=_CERT.sub("", str(live.get("comment") or "")).strip()
            or row["business_definition"],
        )
    ask = GONE_QUESTION if live is None else DRIFT_QUESTION
    current = items.get_current(g.store, "kpi", row["kpi_id"])
    aside = (  # the published version drifted while a change to it was waiting: this question comes first
        current is not None
        and int(current["version"]) != int(row["version"])
        and current["status"] in items.WAITING
    )
    proposal.update(
        status=Status.PROPOSED.value,
        confidence=1.0,
        evidence_json=items.dumps(
            [
                ask,
                f"in the metric view now: {live.get('expr')!r}" if live else "the measure was removed",
                f"certified: {row['expression_sql']!r}",
                f"changed by: {who}",
                *(
                    [
                        "a change that was waiting for review was put aside (version "
                        f"{current['version']}): make it again once this is decided"
                    ]
                    if aside and current is not None
                    else []
                ),
            ]
        ),
        rationale=ask,
        proposed_by=f"drift:{who}",
        proposed_at=items.now(),
        assigned_role=Role.OWNER.value,
        assigned_to=row["owner"],
        reviewer=None,
        reviewed_at=None,
        review_note=None,
        published_at=None,
        published_hash=None,
        publish_error=None,
        **items.existing(g.store, "gaia_kpis", {"publish_fix_json": None}),
    )
    return items.add_version(
        g.store, "kpi", current, proposal, actor=DRIFT, actor_type=ActorType.SERVICE, action="drift_proposal"
    )


def published_kpis(g: Gaia) -> list[Row]:
    """Every KPI version that is in a metric view now: current and published, or kept there while a change to
    it waits (``live_version``)."""
    rows = g.store.select("gaia_kpis", {"is_current": True, "status": Status.PUBLISHED.value})
    for r in g.store.select("gaia_kpis", {"is_current": True, "status": list(items.WAITING)}):
        if (k := live_version(g, r)) is not None:
            rows.append(k)
    return rows


def detect_drift(g: Gaia) -> list[str]:
    """Every published KPI whose measure in its metric view no longer matches what GAIA published."""
    events: list[str] = []
    rows = published_kpis(g)
    views: dict[str, dict[str, dict[str, Any]] | None] = {}
    refs = view_refs(g, {str(r["source_asset"]) for r in rows})
    for row in rows:
        view = refs[str(row["source_asset"])]
        if view.asset_id not in views:
            views[view.asset_id] = live_measures(g, view)
        live = (views[view.asset_id] or {}).get(measure_name(str(row["name"])))
        if entry_hash(live) == row["published_hash"]:
            continue
        detect_kpi_drift(g, row, live)
        events.append(f"{view.asset_id}#{measure_name(str(row['name']))}")
    return events


# --- publish -----------------------------------------------------------------------------------------------
def _reviewed(g: Gaia, kpi_id: str, live: dict[str, Any] | None) -> bool:
    live_text = json.dumps(live, sort_keys=True, default=str) if live is not None else None
    return any(
        e["platform_value"] == live_text and e["status"] in ("open", "resolved")
        for e in g.store.select("gaia_drift_events", {"entity_id": kpi_id})
    )


def publish_kpi(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    stats = stats or PublishStats()
    try:
        view = view_ref(g, str(row["source_asset"]))
        problem = taken(g, view, str(row["source_asset"]))
    except NotPublishable as e:
        return _fail(g, row, stats, str(e))
    except Exception as e:  # Gaia can't see what is there, so it writes nothing
        return _fail(g, row, stats, scrub_error(e))
    if problem:
        return _fail(g, row, stats, f"{problem}.")
    # Rewriting the view must not overwrite anyone's unreviewed edit, to this KPI or another on the view.
    pending = [
        r
        for r in g.store.select("gaia_kpis", {"source_asset": row["source_asset"], "is_current": True})
        if r["kpi_id"] != row["kpi_id"]
        and str(r.get("proposed_by") or "").startswith("drift:")
        and r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
    ]
    if pending:
        stats.blocked_by_drift += 1
        return _fail(
            g, row, stats, f"waiting for the owner to review an outside edit to {pending[0]['name']}"
        )
    kpis = view_kpis(g, str(row["source_asset"]), including=row)
    live = live_measures(g, view) or {}
    for k in kpis:
        hist = items.history(g.store, "kpi", k["kpi_id"])
        published = [h for h in hist if h.get("published_hash")]
        if not published:
            continue
        # its measure has the name of the version that was written, and the KPI may have a new one since
        # (a name it had before can be another KPI's by now, and then that measure isn't its own)
        others = {
            measure_name(str(o["name"]))
            for o in kpis
            if o["kpi_id"] != k["kpi_id"] and o["status"] == Status.PUBLISHED.value
        }
        names = [measure_name(str(x["name"])) for x in (published[-1], k)]
        mine = next((live[n] for n in names if n in live and n not in others), None)
        # Retired since it was last written: Gaia took it out itself, and now it is wanted again (D-261). The
        # retired version is a later one when the KPI was retired while Gaia was still writing it (D-283).
        # A reopened version has the hash of the one before it and was never written itself, so what counts is the
        # version that was.
        wrote = [
            int(p["kpi_version"]) for p in g.store.select("gaia_kpi_publications", {"kpi_id": k["kpi_id"]})
        ]
        last = max(wrote, default=int(published[-1]["version"]))
        if mine is None and any(
            h["status"] == Status.RETIRED.value and int(h["version"]) >= last for h in hist
        ):
            continue
        if entry_hash(mine) == published[-1]["published_hash"] or _reviewed(g, str(k["kpi_id"]), mine):
            continue
        if entry_hash(mine) == entry_hash(measure_entry(k)):
            continue  # it says what this version says: a write of Gaia's own that it couldn't record (D-283)
        stats.blocked_by_drift += 1
        current = items.get_current(g.store, "kpi", k["kpi_id"]) or k
        # A version kept in the view while its change waits is the one that drifted, not the waiting change.
        kept = current["status"] in items.WAITING and int(current["version"]) != int(k["version"])
        detect_kpi_drift(g, k if kept else current, mine)
        return row
    from gaia.services.semantics.decide import clean_dimensions

    asset = str(row["source_asset"])
    kpis = [  # stored dimensions Databricks can't build (older model output) are left out, not fatal
        {
            **k,
            "dimensions_json": items.dumps(
                clean_dimensions(g, asset, items.loads(k.get("dimensions_json"), []))
            ),
        }
        for k in kpis
    ]
    text = build_yaml(read_from(g, asset).asset_id, kpis)
    mname = measure_name(str(row["name"]))
    try:
        for (
            k
        ) in kpis:  # every measure goes into the one statement as it is written, so none goes in unchecked
            try:
                sqlsafe.check_as_written(str(k["expression_sql"]))
            except sqlsafe.UnsafeSQL as e:
                raise ValueError(f"the formula of {k['name']} can't be used: {e}") from e
        want = measure_value(g, str(row["source_asset"]), str(row["expression_sql"]))
        _verify_on_staging(g, row, view, text, mname, want)
    except Exception as e:
        return _fail(g, row, stats, scrub_error(e))
    if not items.unchanged(g.store, "kpi", row):
        return row  # retired, changed or decided since this run read it: nothing is written (D-283)
    try:
        _replace(g, row, view, text, mname, want)
    except Exception as e:
        return _fail(g, row, stats, scrub_error(e))
    entry = measure_entry(row)
    resolve_drift(g, str(row["kpi_id"]), PUBLISHER, resolution=drift_resolution(row))
    for h in items.history(g.store, "kpi", row["kpi_id"]):
        if h["status"] in (Status.PUBLISHED.value, Status.DRIFTED.value) and int(h["version"]) != int(
            row["version"]
        ):
            items.set_status(
                g.store,
                "kpi",
                h,
                Status.SUPERSEDED,
                actor=PUBLISHER,
                actor_type=ActorType.SERVICE,
                check=False,
            )
    g.store.insert(
        "gaia_kpi_publications",
        [
            {
                "kpi_id": row["kpi_id"],
                "kpi_version": row["version"],
                "platform": g.cfg.platform,
                "object_type": "metric_view",
                "object_ref": f"{view.asset_id}#{entry['name']}",
                "published_hash": entry_hash(entry),
                "published_at": items.now(),
            }
        ],
    )
    stats.published += 1
    return items.set_published(
        g.store,
        "kpi",
        row,
        actor=PUBLISHER,
        extra={"published_at": items.now(), "published_hash": entry_hash(entry), "publish_error": None},
    )


def staging_ref(view: AssetRef) -> AssetRef:
    return AssetRef(catalog=view.catalog, schema_=view.schema_, table=view.table + STAGING_SUFFIX)


def is_staging(view: AssetRef | str) -> bool:
    name = view.asset_id if isinstance(view, AssetRef) else str(view)
    return name.lower().endswith(STAGING_SUFFIX)


def _yaml_sha(text: str | None) -> str | None:
    return text_hash(text) if text is not None else None


class MeasureMismatch(RuntimeError):
    pass


def _verify_on_staging(g: Gaia, row: Row, view: AssetRef, text: str, mname: str, want: Any) -> None:
    """Build the new YAML as a staging view and check the measure there first (D-129): the live view is only
    replaced once its new definition returns what the certified SQL returns."""
    stage = staging_ref(view)
    with platform_write(
        g.store,
        actor=PUBLISHER,
        entity_type="kpi",
        entity_id=str(row["kpi_id"]),
        op="verify_metric_view",
        target={"object": stage.asset_id, "kind": "metric_view_staging", "view": view.asset_id},
        intended={"yaml_sha256": _yaml_sha(text), "measure": mname},
    ) as w:
        w.note(staging=stage.asset_id)
        try:
            g.publisher.drop_metric_view(stage)
            g.publisher.create_metric_view(stage, text)
            got = g.publisher.measure_value(stage, mname)
        finally:
            try:
                g.publisher.drop_metric_view(stage)
            except Exception as e:  # dropped again on the next publish
                log.warning("couldn't drop %s: %s", stage.asset_id, scrub_error(e))
        ok = _close(got, want)
        w.note(got=got, want=want, ok=ok)
        if not ok:
            raise MeasureMismatch(f"metric view returns {got}, the certified SQL returns {want}")


def _replace(g: Gaia, row: Row, view: AssetRef, text: str, mname: str, want: Any) -> None:
    """Replace the live view, check it again, and put the old one back if that check fails."""
    old = g.publisher.get_metric_view(view)
    old_measures = sorted((live_measures(g, view) or {}).keys()) if old is not None else []
    with platform_write(
        g.store,
        actor=PUBLISHER,
        entity_type="kpi",
        entity_id=str(row["kpi_id"]),
        op="replace_metric_view",
        target={"object": view.asset_id, "kind": "metric_view", "version": row["version"]},
        before={"yaml_sha256": _yaml_sha(old), "measures": old_measures},
        intended={"yaml_sha256": _yaml_sha(text)},
    ) as w:
        g.publisher.create_metric_view(view, text)
        w.note(yaml_sha256=_yaml_sha(text))
        err: Exception | None
        try:
            got = g.publisher.measure_value(view, mname)
        except Exception as e:
            got, err = None, e
        else:
            err = None
        w.note(measure_value_live=got)
        if err is not None or not _close(got, want):
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type="kpi",
                entity_id=str(row["kpi_id"]),
                op="restore_metric_view",
                target={"object": view.asset_id, "kind": "metric_view"},
                intended={"yaml_sha256": _yaml_sha(old), "drop": old is None},
            ) as rw:
                if old is None:
                    g.publisher.drop_metric_view(view)
                    rw.note(dropped=True)
                else:
                    g.publisher.create_metric_view(view, old)
                    rw.note(yaml_sha256=_yaml_sha(old))
            if err is not None:
                raise err
            raise MeasureMismatch(f"metric view returns {got}, the certified SQL returns {want}")


def _fail(g: Gaia, row: Row, stats: PublishStats, error: str) -> Row:
    out = items.set_fields(
        g.store, "kpi", row, {"publish_error": error[:1000]}, actor=PUBLISHER, action="publish_error"
    )
    stats.failed += 1
    stats.errors.append(f"{row['name']}: {error}")
    return out


def _names_written(g: Gaia, row: Row) -> set[str]:
    """The measures of a KPI that can still be in its view: a KPI renamed and then retired is there by its old name."""
    hist = items.history(g.store, "kpi", str(row["kpi_id"]))
    return {measure_name(str(h["name"])) for h in [row, *hist] if h is row or h.get("published_hash")}


def withdraw_kpis(g: Gaia, stats: Any) -> None:
    """Rebuild each metric view that still has a retired KPI's measure; drop it if none are left."""
    from gaia.services.semantics.decide import clean_dimensions

    retired = g.store.select("gaia_kpis", {"is_current": True, "status": Status.RETIRED.value})
    assets = sorted({str(r["source_asset"]) for r in retired})
    try:
        refs = view_refs(g, assets) if assets else {}
    except NotPublishable:
        return
    for asset in assets:
        view = refs[asset]
        live = live_measures(g, view)
        keep = view_kpis(g, asset)
        gone = {n for r in retired if r["source_asset"] == asset for n in _names_written(g, r)}
        gone -= {measure_name(str(k["name"])) for k in keep}
        if not live or not gone & set(live) or not _made_for(g, view, asset):
            continue
        rid = next(str(r["kpi_id"]) for r in retired if r["source_asset"] == asset)
        old = g.publisher.get_metric_view(view)
        try:
            if keep:
                kpis = [
                    {
                        **k,
                        "dimensions_json": items.dumps(
                            clean_dimensions(g, asset, items.loads(k.get("dimensions_json"), []))
                        ),
                    }
                    for k in keep
                ]
                text = build_yaml(read_from(g, asset).asset_id, kpis)
                with platform_write(
                    g.store,
                    actor=PUBLISHER,
                    entity_type="kpi",
                    entity_id=rid,
                    op="rebuild_metric_view",
                    target={"object": view.asset_id, "kind": "metric_view"},
                    before={"yaml_sha256": _yaml_sha(old), "measures_removed": sorted(gone & set(live))},
                    intended={"yaml_sha256": _yaml_sha(text)},
                ) as w:
                    g.publisher.create_metric_view(view, text)
                    w.note(yaml_sha256=_yaml_sha(text))
            else:
                with platform_write(
                    g.store,
                    actor=PUBLISHER,
                    entity_type="kpi",
                    entity_id=rid,
                    op="drop_metric_view",
                    target={"object": view.asset_id, "kind": "metric_view"},
                    before={"yaml_sha256": _yaml_sha(old), "measures_removed": sorted(gone & set(live))},
                ) as w:
                    g.publisher.drop_metric_view(view)
                    w.note(dropped=True)
            stats.withdrawn += 1
        except Exception as e:
            stats.errors.append(f"{view.asset_id}: {scrub_error(e)}")
