"""Quarantine tables are PHI copies (D-126): same PII tags as their sources, restricted reads, short retention.

``governance_sql`` is generated with the pipeline's code (``governance/quarantine.sql``), reviewed, hashed and
drift-checked with it and shipped in the bundle; the pipeline doesn't build it (its libraries are
``transformations/**``). ``apply`` runs it after each update on Databricks, then deletes quarantined rows older
than the retention.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.nested import table_and_column
from gaia.domain.pipelines import PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.domain.sensitivity import CLASS_TAG_PREFIX, GAIA_PII_TAG
from gaia.services import items, snapshot
from gaia.services.container import Gaia
from gaia.services.leftout import Part
from gaia.services.mapping.project import load_project
from gaia.services.mapping.reads import row_refs
from gaia.services.platform_writes import platform_write
from gaia.services.sqlsafe import text_literal as _lit

log = logging.getLogger(__name__)


def quote_name(*parts: str) -> str:
    return ".".join("`" + p.replace("`", "``") + "`" for p in parts)


FILE = "governance/quarantine.sql"
APPROVED = ("approved", "published")


@dataclass
class QuarantineTable:
    fq_name: str  # catalog.schema.table
    of: str  # the dataset or target it holds failing rows of
    columns: dict[str, dict[str, str]] = field(default_factory=dict)  # column -> tags to set
    retention_days: int = 30
    streaming: bool = False


def _pii_tags(tags: dict[str, str], honor: set[str]) -> dict[str, str]:
    out = {}
    for k, v in tags.items():
        key = str(k).lower()
        if key == GAIA_PII_TAG or key.startswith(CLASS_TAG_PREFIX) or key in honor or str(v).lower() in honor:
            out[str(k)] = str(v)
    return out


def _project(g: Gaia, project_id: str) -> Any:
    try:
        return load_project(g, project_id)
    except KeyError:  # deleted since: what its mappings say is left
        return None


def _columns_of(g: Gaia, spec: PipelineSpec, d: Any) -> list[str]:
    if d.columns:
        return [c.name for c in d.columns]
    entity = str(d.target or "").split(".")[-1].lower()
    for name, cols in spec.outputs.items():
        if name.lower() == entity:
            return [c.name for c in cols]
    return []


def envs(g: Gaia, pid: str | None = None) -> list[str]:
    """Every environment a pipeline lands in: dev, prod when a prod schema is set, and any it is deployed to."""
    out = ["dev"]
    if g.cfg.pipelines.prod_schema:
        out.append("prod")
    if pid:
        from gaia.services.pipelines.release import deployed

        try:
            out += [e for e in deployed(g, pid) if e not in out]
        except Exception as e:
            log.warning("deployed envs of %s: %s", pid, scrub_error(e))
    return out


def quarantine_tables(
    g: Gaia,
    spec: PipelineSpec | None = None,
    env: str | None = None,
    *,
    ever: bool = False,
    sens: Any = None,
) -> list[QuarantineTable]:
    """Quarantine tables of one pipeline (or every current one), with the tags each column should carry.
    ``env=None``: every environment (dev and prod land in different schemas). ``ever``: for showing the rows that are
    there now. A column is personal when any mapping that was approved for it read a personal one: the rows can be
    from before the newest mapping, and that one can still wait for its approval."""
    from gaia.services.masking import Sensitivity

    sens = sens or Sensitivity(g)  # one for them all: they read the same tables, in dev and in production
    if spec is None or env is None:
        specs: list[PipelineSpec] = []
        now = {"is_current": True}
        wide = ("gaia_pipelines", "gaia_mappings", "gaia_column_meanings")
        snapshot.together(
            g.store, [*(snapshot.read(t, now) for t in wide), snapshot.read("gaia_map_projects")]
        )
        if spec is not None:
            specs = [spec]
        elif g.store.table_exists("gaia_pipelines"):
            for r in g.store.select("gaia_pipelines", {"is_current": True}):
                try:
                    specs.append(PipelineSpec.model_validate(json.loads(r["spec_json"])))
                except Exception as e:  # one unreadable spec never hides the others
                    log.warning("quarantine tables of %s: %s", r.get("pipeline_id"), scrub_error(e))
        out: list[QuarantineTable] = []
        seen: set[str] = set()
        for sp in specs:
            for one in [env] if env else envs(g, sp.pipeline_id):
                try:
                    for t in quarantine_tables(g, sp, one, ever=ever, sens=sens):
                        if t.fq_name.lower() not in seen:
                            seen.add(t.fq_name.lower())
                            out.append(t)
                except Exception as ex:
                    log.warning("quarantine tables of %s: %s", sp.pipeline_id, scrub_error(ex))
        return out
    from gaia.services.pipelines.release import for_env

    spec = for_env(g, spec, env)
    honor = {t.lower() for t in g.cfg.privacy.honor_platform_pii_tags}
    mappings: dict[str, list[tuple[dict[str, Any], Any]]] = {}
    for pid in spec.project_ids:
        project = _project(g, pid)
        for m in (
            g.store.select("gaia_mappings", {"project_id": pid, **({} if ever else {"is_current": True})})
            if g.store.table_exists("gaia_mappings")
            else []
        ):
            if m.get("status") in APPROVED or (
                ever and m.get("reviewed_at") and m.get("status") != Status.REJECTED.value
            ):
                mappings.setdefault(str(m["target_column"]).lower(), []).append((m, project))
    if any(e.action == "quarantine" for d in spec.datasets for e in d.expectations):
        refs = (r for ms in mappings.values() for m, project in ms for r in row_refs(m, project))
        read = {str(a) for a in (table_and_column(r)[0] for r in refs) if a}
        snapshot.together(g.store, [snapshot.read("gaia_profiles", {"asset_id": a}) for a in sorted(read)])
        sens.ahead(read)
    out = []
    for d in spec.datasets:
        if not any(e.action == "quarantine" for e in d.expectations):
            continue
        src = d.sql or (d.flows[0].sql if d.flows else "")
        cols: dict[str, dict[str, str]] = {}
        for c in _columns_of(g, spec, d):
            tags: dict[str, str] = {}
            verdict = sens.verdict(None, c)
            for m, project in mappings.get(c.lower(), []):
                for ref in row_refs(m, project):
                    asset, col = table_and_column(ref)
                    if not asset:
                        continue
                    tags.update(_pii_tags(sens.tags(asset, col) or {}, honor))
                    v = sens.for_ref(ref)
                    if v.sensitive and not (v.unchecked and verdict.sensitive):
                        verdict = v
            if verdict.sensitive:
                tags.setdefault(GAIA_PII_TAG, "possible" if verdict.unchecked else "likely")
            if tags:
                cols[c] = tags
        out.append(
            QuarantineTable(
                fq_name=f"{spec.catalog}.{spec.schema_}.{d.quarantine_name()}",
                of=d.target or d.name,
                columns=cols,
                retention_days=g.cfg.pipelines.quarantine_retention_days,
                streaming="{{stream:" in src or "STREAM(" in src.upper(),
            )
        )
    return out


AGREED = "approve:delete_quarantined"


def old_rows(g: Gaia, pid: str, table: str, before: str) -> Part:
    """The rows of a quarantine table set aside before a date, by the version of the pipeline that runs."""
    from gaia.services.pipelines.draft import running_spec
    from gaia.services.pipelines.release import deployed

    known = {
        c
        for env in deployed(g, pid)
        for t in quarantine_tables(g, running_spec(g, pid, env), env, ever=True)
        if t.fq_name.lower() == table.lower()
        for c in t.columns
    }
    day = date.fromisoformat(before).isoformat()
    return Part(
        f"Rows in {table} set aside before {day}",
        f"SELECT * FROM {quote_name(*table.split('.'))} WHERE _gaia_quarantined_at < TIMESTAMP '{day} 00:00:00'",
        personal=frozenset(c.lower() for c in known),
    )


def rows_aside(g: Gaia, t: QuarantineTable) -> Part:
    """Every row a pipeline's checks set aside in this table, with the names of the checks it failed."""
    return Part(
        f"Rows of {t.of} set aside in {t.fq_name}",
        f"SELECT * FROM {g.engine.table_name(AssetRef.parse(t.fq_name))}",
        personal=frozenset(c.lower() for c in t.columns),
    )


def rows_back(g: Gaia, running: PipelineSpec, new: PipelineSpec) -> list[tuple[QuarantineTable, Part]]:
    """The rows that production (``running``) keeps aside now and that pass the checks of ``new``. A table that
    ``new`` doesn't have isn't loaded at all, so nothing comes back into it. Where the table is ``streaming`` they
    don't load by themselves: a stream reads each row once, so they stay aside until the table is rebuilt."""
    from gaia.services.pipelines.change import OUT, condition
    from gaia.services.pipelines.release import for_env
    from gaia.services.sqlsafe import parse_one, render

    after = {d.name: d for d in new.datasets}
    aside = {t.fq_name: t for t in quarantine_tables(g, running, "prod", ever=True)}
    out = []
    prod = for_env(g, running, "prod")
    for d in prod.datasets:
        t = aside.get(f"{prod.catalog}.{prod.schema_}.{d.quarantine_name()}")
        if t is None or d.name not in after:
            continue
        was = {condition(e.expr) for e in d.expectations if e.action == "quarantine"}
        tests = {(e.name, e.expr) for e in after[d.name].expectations if e.action in OUT}
        if was <= {condition(x) for _, x in tests}:
            continue
        passes = " AND ".join(f"({render(parse_one(x))})" for _, x in sorted(tests)) or "TRUE"
        whole = rows_aside(g, t)
        out.append(
            (
                t,
                Part(
                    f"Rows of {t.of} that production keeps aside now and "
                    + (
                        "that pass the checks of this version. They stay aside until the table is rebuilt"
                        if t.streaming
                        else "this version would load"
                    ),
                    f"{whole.sql} WHERE {passes}",
                    personal=whole.personal,
                ),
            )
        )
    return out


def aside_by_check(g: Gaia, t: QuarantineTable) -> dict[str, int]:
    """Name of a check -> how many of these rows failed it. A row can fail more than one."""
    out: dict[str, int] = {}
    for r in g.engine.sql(
        f"SELECT _gaia_failed_rules AS failed, COUNT(*) AS n FROM {g.engine.table_name(AssetRef.parse(t.fq_name))} "
        "GROUP BY _gaia_failed_rules"
    ):
        for name in filter(None, str(r["failed"] or "").split(",")):
            out[name] = out.get(name, 0) + int(r["n"])
    return out


def agree_to_delete(g: Gaia, table: str, before: str, actor: str) -> None:
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="quarantine_table",
        entity_id=table.lower(),
        action=AGREED,
        after={"before": date.fromisoformat(before).isoformat()},
    )


def agreed(g: Gaia, table: str) -> str | None:
    """The date up to which a person looked at this table's rows and agreed to delete them (D-254)."""
    rows = g.store.select(
        "gaia_audit_log", {"entity_type": "quarantine_table", "entity_id": table.lower(), "action": AGREED}
    )
    days = [str((items.loads(r.get("after_json"), {}) or {}).get("before") or "") for r in rows]
    return max(filter(None, days), default=None)


def statements(t: QuarantineTable) -> list[str]:
    fq = quote_name(*t.fq_name.split("."))
    out = [f"ALTER TABLE {fq} SET TAGS ('gaia_sensitive' = 'true', 'gaia_quarantine_of' = {_lit(t.of)});"]
    for c, tags in sorted(t.columns.items()):
        pairs = ", ".join(f"{_lit(k)} = {_lit(v)}" for k, v in sorted(tags.items()))
        out.append(f"ALTER TABLE {fq} ALTER COLUMN `{c.replace('`', '')}` SET TAGS ({pairs});")
    return out


def governance_sql(g: Gaia, spec: PipelineSpec) -> str:
    """Tags for each quarantine table, one section per environment (empty when the pipeline has none)."""
    sections: list[str] = []
    for env in envs(g):
        tables = quarantine_tables(g, spec, env)
        if tables:
            sections += ["", f"-- {env}"]
            for t in tables:
                sections += [*statements(t)]
    if not sections:
        return ""
    lines = [
        "-- Quarantine tables hold whole failing rows, which can include personal or sensitive data. GAIA applies",
        "-- these tags after each update,",
        "-- in every environment the pipeline is deployed to. The grant script (section 8) grants reads to the",
        "-- data viewer group. Rows older than "
        f"{g.cfg.pipelines.quarantine_retention_days} days can be deleted on the Pipelines page, after a look.",
    ]
    return "\n".join(lines + sections) + "\n"


def apply(g: Gaia, spec: PipelineSpec, update_id: str, env: str | None = None) -> list[str]:
    """Best effort after an update (Databricks only): tags, then the retention purge, in ``env`` or (default)
    every environment the pipeline lands in. Idempotent, so running it for an env that didn't update is safe.
    Returns outcomes."""
    if g.cfg.adapter != "databricks":
        return []
    outcomes: list[str] = []
    for t in quarantine_tables(g, spec, env):
        stmts = statements(t)
        # a materialized view is rebuilt from the source; a streaming table keeps rows until someone who has seen
        # them agrees to delete them (D-254)
        if t.streaming and (day := agreed(g, t.fq_name)):
            stmts.append(
                f"DELETE FROM {quote_name(*t.fq_name.split('.'))} WHERE _gaia_quarantined_at < "
                f"TIMESTAMP '{date.fromisoformat(day).isoformat()} 00:00:00';"
            )
        tag_sql = [x for x in stmts if not x.startswith("DELETE")]
        purge_sql = [x for x in stmts if x.startswith("DELETE")]
        for op, group in (("set_quarantine_tags", tag_sql), ("purge_quarantine", purge_sql)):
            if not group:
                continue
            try:
                with platform_write(
                    g.store,
                    actor="gaia:pipelines",
                    entity_type="pipeline",
                    entity_id=spec.pipeline_id,
                    op=op,
                    target={"object": t.fq_name, "kind": "quarantine_table", "env": env},
                    intended={"statements": len(group), "update_id": update_id},
                ) as w:
                    failed = 0
                    for sql in group:
                        try:
                            res = g.engine.sql(sql.rstrip(";"))
                            outcomes.append(f"ok: {sql[:120]}")
                            if op == "purge_quarantine" and res:
                                w.note(num_affected_rows=res[0].get("num_affected_rows"))
                        except Exception as e:
                            failed += 1
                            outcomes.append(f"failed: {sql[:120]}: {scrub_error(e, 200)}")
                    w.note(statements=len(group), failed=failed)
                    if failed:
                        raise RuntimeError(f"{failed} of {len(group)} statements failed on {t.fq_name}")
            except Exception as e:  # best effort: the failed row is written, other tables still run
                log.warning("quarantine governance on %s: %s", t.fq_name, scrub_error(e))
    if outcomes:
        try:
            items.audit(
                g.store,
                actor="gaia:pipelines",
                actor_type=ActorType.SERVICE,
                entity_type="pipeline",
                entity_id=spec.pipeline_id,
                action="quarantine_governance",
                after={"update_id": update_id, "outcomes": outcomes[:50]},
            )
        except Exception as e:
            log.warning("couldn't audit quarantine governance: %s", scrub_error(e))
    return outcomes
