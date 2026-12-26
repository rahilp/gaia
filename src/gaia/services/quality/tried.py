"""When a waiting rule was tried, and on which version of its table.

What a draft found when it was written was shown as "today's data" for as long as it waited, also after the table
was loaded again and every row broke the rule. Each try now says when it was and what the table's newest version
was. The daily check tries a waiting rule again when its table has another version by then.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset
from gaia.services.quality.rules import spec_from_row

log = logging.getLogger(__name__)

TABLE = "gaia_dq_rules"
BY = "rule:tried_again"
NO_VERSION_AGAIN = timedelta(hours=20)  # a table without versions, such as a view: once a day


def version_of(g: Gaia, asset_id: str) -> str | None:
    """The newest load of a table, or None when the platform doesn't say (a view, or no access)."""
    read = getattr(g.engine, "data_version", None)
    if not callable(read):
        return None
    try:
        got = read(AssetRef.parse(asset_id))
    except Exception as e:
        log.info("no version of %s: %s", asset_id, scrub_error(e, 200))
        return None
    return str(got) if got else None


def stamp(g: Gaia, version: str | None) -> Row:
    """What to keep beside the numbers of a try. Read the version before the try: a load during it then shows."""
    got: Row = {"dryrun_at": items.now(), "dryrun_table": version}
    return items.existing(g.store, TABLE, got)


def loaded_since(row: Mapping[str, Any], version: str | None) -> bool:
    """The table was loaded again after the rule was tried."""
    was = row.get("dryrun_table")
    return bool(was and version and str(was) != version)


def _due(row: Row, version: str | None) -> bool:
    if version is not None:
        return str(row.get("dryrun_table") or "") != version
    try:
        at = datetime.fromisoformat(str(row.get("dryrun_at")).replace("Z", "+00:00"))
    except ValueError:
        return True
    return datetime.now(UTC) - (at if at.tzinfo else at.replace(tzinfo=UTC)) > NO_VERSION_AGAIN


def numbers(res: RuleResult, row: Mapping[str, Any], max_rate: float) -> Row:
    """What a try found, as a rule keeps it."""
    from gaia.services.quality.drafting import FLAG_LABEL, dryrun_evidence

    old = [
        x
        for x in items.loads(row.get("evidence_json"), []) or []
        if not str(x).startswith(("dry run:", FLAG_LABEL))
    ]
    return {
        "dryrun_rows_checked": res.rows_checked,
        "dryrun_rows_failed": res.rows_failed,
        "dryrun_fail_rate": round(res.fail_rate, 6),
        "dryrun_samples_json": items.dumps(res.samples),
        "evidence_json": items.dumps([*old, *dryrun_evidence(res, max_rate)]),
    }


def again(g: Gaia, asset_id: str, rows: list[Row], version: str | None) -> int:
    """Try these waiting rules of one table on what it holds now. No decision changes. How many found something else."""
    from gaia.services.quality.run import previous_row_count

    asset, max_rate = AssetRef.parse(asset_id), g.cfg.quality.max_dryrun_fail_rate
    runs = [RuleToRun(str(r["rule_id"]), int(r["version"]), spec_from_row(r)) for r in rows]
    count = previous_row_count(g, asset_id)
    got = evaluate_asset(g, asset, runs, with_stats=False, previous_row_count=count).results
    found = {r.rule_id: r for r in got}
    changed, passes = 0, dict[int, list[str]]()
    for r in rows:
        rid = str(r["rule_id"])
        res = found[rid]
        if not res.error and not res.rows_failed and r["dryrun_rows_failed"] == 0:
            passes.setdefault(res.rows_checked, []).append(rid)  # it passed and still does
            continue
        changed += res.rows_failed != r["dryrun_rows_failed"]
        values = numbers(res, r, max_rate) | stamp(g, version)
        items.set_fields(
            g.store, "dq_rule", r, values, actor=BY, actor_type=ActorType.SERVICE, action="test_run"
        )
    for (
        n,
        ids,
    ) in passes.items():  # one statement for all of them: most rules pass, and each takes a second or more
        g.store.update(
            TABLE,
            {"dryrun_rows_checked": n, **stamp(g, version)},
            {"rule_id": ids, "is_current": True, "status": list(items.WAITING)},
        )
    return changed


def retry_waiting(g: Gaia, asset_ids: list[str] | None = None) -> int:
    """Try the waiting rules again whose table was loaded since. How many have other numbers now."""
    if not stamp(g, None):  # the update that keeps this hasn't run
        return 0
    where: Row = {"is_current": True, "status": list(items.WAITING)}
    if asset_ids:
        where["asset_id"] = asset_ids
    tables: dict[str, list[Row]] = {}
    for r in g.store.select(TABLE, where):
        tables.setdefault(str(r["asset_id"]), []).append(r)
    changed = 0
    for aid, rows in sorted(tables.items()):
        version = version_of(g, aid)
        if not (due := [r for r in rows if _due(r, version)]):
            continue
        try:
            changed += again(g, aid, due, version)
        except Exception as e:  # its page still says when it was tried
            log.warning("waiting rules of %s were not tried again: %s", aid, scrub_error(e, 300))
    return changed
