"""Creates the target object, only for an approved artifact (spec 10.4, acceptance 10.7 #4).

Called by the publisher when a ``map_artifact`` is approved. Afterwards the target's column meanings flow
back into Core (with lineage evidence), and, when Quality is installed, rules from the target model are
proposed for the new table.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import RuleSpec
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.nested import inside_a_column, table_and_column
from gaia.domain.scrub import scrub_error
from gaia.domain.sensitivity import name_category
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping import texts
from gaia.services.mapping.grain import rolled_up_refs
from gaia.services.mapping.project import load_project, source_meanings
from gaia.services.mapping.reads import shown_refs
from gaia.services.masking import Sensitivity
from gaia.services.platform_writes import earlier_writes, platform_write

log = logging.getLogger(__name__)
WRITER = "gaia:map-writer"
_PII_RANK = {"none": 0, "possible": 1, "likely": 2}


CHECK_FAILED = (
    "A check failed, so Gaia can't build this table. Change the mappings and generate the code again."
)


class ArtifactNotWritable(RuntimeError):
    pass


def approval_problem(row: Row) -> str | None:
    """Why this generated code can't be approved: the writer only builds code whose checks all passed, so
    approving anything else would leave an approval that never builds."""
    return None if row.get("validation_status") == "passed" else CHECK_FAILED


def register_asset(g: Gaia, target: AssetRef, owner: str) -> None:
    schema = g.collector.describe(target)
    if g.store.select("gaia_assets", {"asset_id": target.asset_id}):
        g.store.update(
            "gaia_assets",
            {"schema_hash": schema.schema_hash(), "last_seen_at": items.now(), "in_scope": True},
            {"asset_id": target.asset_id},
        )
        return
    g.store.insert(
        "gaia_assets",
        [
            {
                "asset_id": target.asset_id,
                "catalog_name": target.catalog,
                "schema_name": target.schema_,
                "table_name": target.table,
                "owner": owner,
                "in_scope": True,
                "row_count_est": None,
                "schema_hash": schema.schema_hash(),
                "last_profiled_at": None,
                "last_seen_at": items.now(),
                "meaning_signature": None,
                "profile_signature": None,
            }
        ],
    )


def _strongest_pii(
    refs: list[str], meaning: Callable[[str], dict[str, Any]], sens: Sensitivity, column: str = ""
) -> str:
    """A target column is as sensitive as the most sensitive source it is built from (``shown_refs``: what the mapping
    names and what its SQL reads). What the model called "not personal" doesn't settle it while Gaia hides the
    source, or can't tell: approved here, that would show the values in the target for good. A store's name is the exception:
    only STR_NM reads like a person's name, and the target ``column`` keeps such a name, so it stays hidden."""
    worst = "none"
    for ref in refs:
        v = sens.for_ref(ref)
        pii = "none" if sens.is_position(ref) else str(meaning(ref).get("pii") or "none")
        if v.sensitive and pii == "none":
            asset, col = table_and_column(ref)
            if name_category(column) == "person_name" and sens.name_alone(asset, col, v):
                continue
            pii = "possible" if v.unchecked else "likely"
        if _PII_RANK.get(pii, 0) > _PII_RANK[worst]:
            worst = pii
    return worst


def flow_back_meanings(
    g: Gaia, project_id: str, target: AssetRef, approver: str, artifact: Row | None = None
) -> list[Row]:
    """Approved mappings + the target model become approved meanings of the target's columns. They are derived
    items (D-132): reviewed by the writer service, naming the artifact approval they follow."""
    src = (
        ai_lineage.ref("map_artifact", str(artifact["artifact_id"]), artifact["version"])
        if artifact is not None
        else None
    )
    follows = (
        f"follows map artifact {artifact['artifact_id']} v{artifact['version']} approved by {approver}"
        if artifact is not None
        else f"approved with the mapping artifact by {approver}"
    )
    project = load_project(g, project_id)
    # one mapping for each system the table is made from, in a steady order
    maps: dict[str, list[Row]] = {}
    for m in g.store.select("gaia_mappings", {"project_id": project_id, "is_current": True}):
        maps.setdefault(str(m["target_column"]).lower(), []).append(m)
    for of_column in maps.values():
        of_column.sort(key=lambda m: str(m.get("branch_id") or ""))
    written = []
    known: dict[str, dict[str, dict[str, Any]]] = {}  # asset (lower case) -> its columns' meanings
    by_lower = {a.lower(): a for a in project.sources}

    def meanings(asset: str) -> dict[str, dict[str, Any]]:
        if asset not in known:
            known[asset] = source_meanings(g, by_lower.get(asset, asset))
        return known[asset]

    def meaning(ref: str) -> dict[str, Any]:
        asset, col = table_and_column(ref.lower())
        return meanings(asset).get(col) or {}

    sens = Sensitivity(g)
    moved = texts.moved(g, project)
    for c in project.model.columns:
        ms = maps.get(c.name.lower(), [])
        filled = [m for m in ms if items.loads(m["source_refs_json"], [])]
        sources: list[dict[str, Any]] = []
        for m in filled:
            first = items.loads(m["source_refs_json"], [])[0]
            # the column's meaning isn't the meaning of a part of it
            sources.append({} if inside_a_column(first) else meaning(first))
        # with several systems, only what their columns agree on is true of the target (D-241)
        src_meaning: dict[str, Any] = {
            k: sources[0].get(k)
            for k in ("business_name", "semantic_type", "unit", "description")
            if sources and len({str(x.get(k) or "").strip().lower() for x in sources}) == 1
        }
        shown = [*(r for m in ms for r in shown_refs(m, project)), *rolled_up_refs(g, project, c.name)]
        pii = _strongest_pii(shown, meaning, sens, c.name)
        direct = bool(filled) and all(
            m["transform_type"] in ("direct", "cast", "rename", "default") for m in filled
        )
        own = c.name.replace("_", " ").title()
        bname = str((src_meaning.get("business_name") if direct else None) or own)
        # The name and the text come from one source: this column's own description isn't put under the name of the
        # column it is filled from ("Updated Timestamp", when the row was loaded).
        if c.description and c.description != src_meaning.get("description") and bname.lower() != own.lower():
            bname = own
        stype = (
            src_meaning.get("semantic_type")
            if direct
            else ("category" if c.listed_values() else src_meaning.get("semantic_type"))
        )
        if c.business_key:
            stype = "identifier"
        ev = [f"target model {project.name}: {c.description or c.name}"]
        for m in ms:
            refs = items.loads(m["source_refs_json"], [])
            ev.append(
                f"mapped from {', '.join(refs) or 'nothing'} via {m['transform_type']}"
                + (f" ({m['transform_expr']})" if m["transform_expr"] else "")
                + f", mapping approved by {m['reviewer']}"
            )
        if not ms:
            ev.append("no mapping: written as NULL")
        stale = moved.get(c.name.lower())
        ask = stale is not None and stale.now is None
        cur = next(
            (
                r
                for r in g.store.select(
                    "gaia_column_meanings", {"asset_id": target.asset_id, "is_current": True}
                )
                if str(r["column_name"]).lower() == c.name.lower()
            ),
            None,
        )
        row = {
            "asset_id": target.asset_id,
            "column_name": c.name,
            "data_type": c.type,
            "business_name": bname,
            "description": (stale.now if stale else None)
            or c.description
            or src_meaning.get("description")
            or bname,
            "semantic_type": stype or "other",
            "unit": src_meaning.get("unit"),
            "pii": pii,
            "alternatives_json": "[]",
            "question_for_owner": stale.question() if stale and ask else None,
            "status": Status.PROPOSED.value if ask else Status.APPROVED.value,
            "confidence": 0.4 if ask else 1.0,
            "evidence_json": items.dumps(ev),
            "rationale": "From the approved mapping and target model.",
            "proposed_by": f"mapping:{project.name}",
            "proposed_at": items.now(),
            "assigned_role": Role.ENGINEER.value,
            "assigned_to": None,
            "reviewer": None if ask else WRITER,
            "reviewed_at": None if ask else items.now(),
            "review_note": None if ask else follows,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        }
        if (
            cur is not None
            and cur["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)
            and not str(cur.get("proposed_by") or "").startswith("mapping:")
            and (stale is None or cur["description"] != stale.was)
        ):
            continue  # a person approved this text, and building the table again doesn't change it
        if (
            cur is not None
            and cur["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)
            and cur["business_name"] == row["business_name"]
            and cur["description"] == row["description"]
            and cur["pii"] == row["pii"]
            and not ask
        ):
            continue
        if ask and cur is not None and cur["question_for_owner"] == row["question_for_owner"]:
            continue  # asked already, by the build before this one
        written.append(
            items.add_version(
                g.store,
                "column_meaning",
                cur,
                row,
                actor=WRITER,
                actor_type=ActorType.SERVICE,
                action="propose:mapping",
                lineage=ai_lineage.Lineage(None, src),
            )
        )
    return written


def target_rules(project_model: Any) -> list[RuleSpec]:
    """Quality rules the target model implies: required -> not null, business key -> unique, listed values."""
    out = []
    keys = [c.name for c in project_model.columns if c.business_key]
    if len(keys) > 1:  # each one alone repeats: only together do they tell the rows apart (D-229)
        out.append(
            RuleSpec(
                id="unique_" + "_".join(k.lower() for k in keys),
                type="unique_combination",
                params={"columns": keys},
                severity="error",
                description=f"{' and '.join(keys)} together are the business key: one row for each combination.",
            )
        )
    for c in project_model.columns:
        if c.required:
            out.append(
                RuleSpec(
                    id=f"not_null_{c.name.lower()}",
                    type="not_null",
                    column=c.name,
                    severity="error",
                    description=f"{c.name} is required by the target model.",
                )
            )
        if keys == [c.name]:
            out.append(
                RuleSpec(
                    id=f"unique_{c.name.lower()}",
                    type="unique",
                    column=c.name,
                    severity="error",
                    description=f"{c.name} is the business key: one row each.",
                )
            )
        if c.listed_values():
            out.append(
                RuleSpec(
                    id=f"accepted_values_{c.name.lower()}",
                    type="accepted_values",
                    column=c.name,
                    params={"values": c.listed_values()},
                    severity="warn",
                    description=f"{c.name} is one of: {', '.join(c.listed_values())}.",
                )
            )
    return out


def propose_target_rules(g: Gaia, project_id: str, target: AssetRef, owner: str) -> int:
    from gaia.services.quality.drafting import DraftStats, manual_drafts, propose

    project = load_project(g, project_id)
    stats = DraftStats()
    drafts = manual_drafts(
        target_rules(project.model), "target_model", f"from target model {project.name}", 0.9
    )
    version = next(
        (r.get("version") for r in g.store.select("gaia_map_projects", {"project_id": project_id})), None
    )
    with ai_lineage.derived_from(f"map_project:{project_id}:v{version or 1}"):
        propose(
            g,
            target,
            g.collector.describe(target),
            drafts,
            proposed_by=f"mapping:{project.name}",
            owner=owner,
            stats=stats,
        )
    return stats.proposed


def _sha(text: str | None) -> str | None:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


def _same_as_checked(row: Row, report: dict[str, Any]) -> None:
    """The SQL was validated for one target and one write mode (``codegen.inputs_hash``). A row that says
    anything else is not what was reviewed, and writing it could replace a table nobody agreed to replace."""
    now = hashlib.sha256(
        json.dumps([report.get("select_sql"), row["write_mode"], row["target_object"]]).encode()
    ).hexdigest()
    if now != report.get("inputs_hash"):
        raise ArtifactNotWritable(
            f"artifact {row['artifact_id']} no longer matches the code that was checked (its target, write "
            "mode or SQL changed); generate the code again"
        )


def _loaded_before(g: Gaia, row: Row, target: AssetRef) -> tuple[str | None, bool]:
    """The batch of an append that was tried before for this version, and whether its rows are in the table. A job
    can stop after the rows are in and before Gaia records it, and adding them again would put them in twice."""
    tries = [
        w
        for w in earlier_writes(g.store, "write_target", "map_artifact", target.asset_id)
        if w["entity_id"] == str(row["artifact_id"])
        and str(w["target"].get("version")) == str(row["version"])
        and w["intended"].get("batch_id")
    ]
    for w in tries:
        batch = str(w["intended"]["batch_id"])
        if w["outcome"] == "done" or g.engine.load_finished(target, batch, {**w["before"], "at": w["at"]}):
            return batch, True
    return (str(tries[-1]["intended"]["batch_id"]) if tries else None), False


def _write(
    g: Gaia, row: Row, report: dict[str, Any], target: AssetRef, mode: str, batch: str, before: Row
) -> None:
    from gaia.services.mapping.target import BATCH

    with platform_write(
        g.store,
        actor=WRITER,
        entity_type="map_artifact",
        entity_id=str(row["artifact_id"]),
        op="write_target",
        target={"object": target.asset_id, "kind": "table", "mode": mode, "version": row["version"]},
        before=before,
        intended={"mode": mode, "batch_id": batch, "inputs_hash": report.get("inputs_hash")},
    ) as w:
        w.note(mode=mode, batch_id=batch)
        res = g.engine.write_target(
            target,
            str(report["select_sql"]).replace(BATCH, batch),
            mode,
            list(report.get("business_keys") or []),
            columns=list(report.get("columns") or []) or None,
            create_columns=list(report.get("create_columns") or []) or None,
            batch=batch if mode == "append" else None,
        )
        if res is not None:
            d = res.as_dict()
            w.note(
                **{k: v for k, v in d.items() if k not in ("mode", "version_after")},
                table_version_after=d.get("version_after"),
            )


def publish_artifact(g: Gaia, row: Row, stats: Any = None) -> Row:
    if row["status"] != Status.APPROVED.value:
        raise ArtifactNotWritable(f"artifact {row['artifact_id']} is {row['status']}, not approved")
    report = items.loads(row["validation_report_json"], {})
    if approval_problem(row):
        # Approved before approving it was refused, or changed outside Gaia. Nothing is written; the item
        # says why (once: unchanged fields aren't logged again), and the sweep carries on.
        row = items.set_fields(
            g.store,
            "map_artifact",
            row,
            {"publish_error": CHECK_FAILED},
            actor=WRITER,
            action="publish_error",
        )
        if stats is not None:
            stats.failed += 1
            stats.errors.append(f"{row['target_object']}: {CHECK_FAILED}")
        return row
    target = AssetRef.parse(str(row["target_object"]))
    from gaia.services.mapping.target import not_ours

    batch = str(uuid.uuid4())
    mode = str(row["write_mode"])
    try:
        _same_as_checked(row, report)
        exists = g.engine.table_exists(target)
        before: Row = {"exists": exists}
        loaded = False
        if exists:
            chosen = load_project(g, str(row["project_id"])).model.existing_table or ""
            if chosen.lower() != target.asset_id.lower() and (  # put there since the code was checked
                taken := not_ours(g, target.asset_id, mode, str(row["project_id"]))
            ):
                raise ArtifactNotWritable(f"{taken}.")
            if mode == "append":
                tried, loaded = _loaded_before(g, row, target)
                batch = tried or batch
                before |= g.engine.load_started(target)
        if not loaded and not items.unchanged(g.store, "map_artifact", row):
            return row  # changed or decided since this run read it: nothing is built (D-283)
        if loaded:
            items.audit(
                g.store,
                actor=WRITER,
                actor_type=ActorType.SERVICE,
                entity_type="map_artifact",
                entity_id=str(row["artifact_id"]),
                action="publish:already_loaded",
                after={"target": target.asset_id, "batch_id": batch, "version": row["version"]},
            )
        else:
            _write(g, row, report, target, mode, batch, before)
        project = load_project(g, str(row["project_id"]))
        if project.model.description and not project.model.existing_table:  # never retitle a customer table
            live = g.publisher.get_table_comment(target)
            with platform_write(
                g.store,
                actor=WRITER,
                entity_type="map_artifact",
                entity_id=str(row["artifact_id"]),
                op="set_table_comment",
                target={"object": target.asset_id, "kind": "table_comment"},
                before={"comment": live},
                intended={"comment_sha256": _sha(project.model.description)},
            ) as cw:
                g.publisher.set_table_comment(target, project.model.description)
                cw.note(comment_sha256=_sha(project.model.description))
    except Exception as e:
        items.set_fields(
            g.store,
            "map_artifact",
            row,
            {"publish_error": scrub_error(e, 1000)},
            actor=WRITER,
            action="publish_error",
        )
        if stats is not None:
            stats.failed += 1
            stats.errors.append(f"{row['target_object']}: {scrub_error(e, 500)}")
        return row
    owner = next(
        (
            str(a["owner"])
            for a in g.store.select("gaia_assets", {"asset_id": report.get("driving_source")})
            if a.get("owner")
        ),
        g.admin_principal(),
    )
    register_asset(g, target, owner)
    from gaia.services.publish import publish_item, put_back_texts

    for m in flow_back_meanings(g, str(row["project_id"]), target, str(row.get("reviewer") or WRITER), row):
        publish_item(g, "column_meaning", m)
    try:
        put_back_texts(g, target.asset_id)  # building it again took the approved texts off
    except Exception as e:  # the table is built; the check for outside changes puts back what is missing
        log.warning("texts of %s not put back: %s", target.asset_id, scrub_error(e))
    if "quality" in items.installed_modules(g.store):
        propose_target_rules(g, str(row["project_id"]), target, owner)
    for h in items.history(g.store, "map_artifact", row["artifact_id"]):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(
                g.store, "map_artifact", h, Status.SUPERSEDED, actor=WRITER, actor_type=ActorType.SERVICE
            )
    if stats is not None:
        stats.published += 1
    return items.set_published(
        g.store,
        "map_artifact",
        row,
        actor=WRITER,
        extra={
            "published_at": items.now(),
            "published_hash": report.get("inputs_hash"),
            "publish_error": None,
        },
    )
