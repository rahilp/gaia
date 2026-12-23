"""Rule drafting (spec 9.3): baseline rules in code, business rules from the model, a dry run of each,
then proposals in ``gaia_dq_rules`` for review."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, ContextPacket, TableSchema
from gaia.domain.contracts import DQRulesResponse, DraftedRule, RuleFromWordsResponse, RuleSpec
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import route_proposal
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED, SchemaCache, build_packet, prompt_context
from gaia.services.history import profile_evidence
from gaia.services.masking import Sensitivity, mask_rule_params
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import profile_from_rows
from gaia.services.quality.baseline import Draft, baseline_rules
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset
from gaia.services.quality.rules import default_rule_slug, rule_id_for, signature, slug, spec_from_row

log = logging.getLogger(__name__)

PURPOSE = "dq_rules"
FLAG_LABEL = "likely data issue or wrong rule"
# Re-drafting never replaces a rule people already decided on with the same check.
DECIDED = {Status.APPROVED.value, Status.PUBLISHED.value, Status.RETIRED.value}  # never redrafted
REPLACEABLE = {
    Status.PROPOSED.value,
    Status.NEEDS_OWNER.value,
    Status.AI_FAILED.value,
    Status.PENDING_AI.value,
}


@dataclass
class DraftStats:
    tables: int = 0
    baseline: int = 0
    ai: int = 0
    replaced_baseline: int = 0
    invalid: int = 0
    proposed: int = 0
    unchanged: int = 0
    kept_decided: int = 0
    flagged_high_fail: int = 0
    llm_calls: int = 0
    budget_exhausted: bool = False
    errors: list[str] = field(default_factory=list)


def current_meanings(g: Gaia, asset_id: str) -> dict[str, dict[str, Any]]:
    """Approved meanings, else the current proposal (so drafting can start before every meaning is
    reviewed; DECISIONS D-013). Each row keeps its status so the model and reviewers can see it."""
    out: dict[str, dict[str, Any]] = {}
    for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True}):
        if r["status"] in APPROVED or r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value):
            out[str(r["column_name"]).lower()] = r
    return out


def _key(rule: RuleSpec) -> tuple[str, str]:
    col = rule.column or str(rule.params.get("timestamp_column") or rule.params.get("left") or "")
    return rule.type, col.lower()


def _masked_params(g: Gaia, schema: TableSchema, rule: RuleSpec) -> dict[str, Any]:
    col = schema.column(rule.column) if rule.column else None
    return mask_rule_params(Sensitivity(g), schema.asset.asset_id, col, rule.params)


def model_context(
    g: Gaia,
    asset: AssetRef,
    schemas: SchemaCache,
    meanings: dict[str, dict[str, Any]],
    baseline: list[Draft],
    columns: list[str] | None = None,
    packet: ContextPacket | None = None,
) -> dict[str, Any]:
    """``columns``: only these, of a table too wide for one question; the others are named."""
    packet = packet or build_packet(g, asset, schemas)
    approved_types = {k: str(m["semantic_type"]) for k, m in meanings.items() if m["status"] in APPROVED}
    ctx = prompt_context(
        packet, g.cfg.privacy, columns, approved_types, Sensitivity(g).for_schema(packet.schema_)
    )
    for entry in ctx["columns"]:
        m = meanings.get(entry["name"].lower())
        entry["meaning"] = (
            {
                "business_name": m["business_name"],
                "description": m["description"],
                "semantic_type": m["semantic_type"],
                "status": m["status"],
            }
            if m
            else None
        )
    ctx["baseline_rules"] = [
        {"type": d.rule.type, "column": d.rule.column, "params": _masked_params(g, packet.schema_, d.rule)}
        for d in baseline
        if columns is None or d.rule.column is None or d.rule.column in columns
    ]
    if columns is not None:
        ctx["other_columns"] = [c.name for c in packet.schema_.columns if c.name not in columns]
    return ctx


def dry_run(g: Gaia, asset: AssetRef, schema: TableSchema, drafts: list[Draft]) -> dict[str, RuleResult]:
    runs = [RuleToRun(rule_id_for(asset.asset_id, d.rule.id), 0, d.rule) for d in drafts]
    ev = evaluate_asset(g, asset, runs, schema=schema, with_stats=False)
    return {r.rule_id: r for r in ev.results}


def dryrun_evidence(res: RuleResult, max_rate: float) -> list[str]:
    if res.error:
        return [f"dry run: could not run ({res.error})"]
    if res.spec.type == "freshness":
        age = "no data" if res.metric_value is None else f"latest value {res.metric_value:.1f} hours old"
        out = [f"dry run: {'fails' if res.rows_failed else 'passes'} today ({age})"]
    else:
        out = [f"dry run: this rule would fail {res.fail_rate:.1%} of rows today ({res.rows_failed:,} rows)"]
    if res.fail_rate > max_rate:
        out.append(f"{FLAG_LABEL}: fails more than {max_rate:.0%} of rows")
    return out


def propose(
    g: Gaia,
    asset: AssetRef,
    schema: TableSchema,
    drafts: list[Draft],
    *,
    proposed_by: str,
    owner: str,
    stats: DraftStats,
    actor_type: ActorType = ActorType.SERVICE,
) -> list[dict[str, Any]]:
    """Dry-run ``drafts`` together and write them as proposals. Returns the rows written."""
    if not drafts:
        return []
    results = dry_run(g, asset, schema, drafts)
    written = []
    rv = g.cfg.review
    for d in drafts:
        rid = rule_id_for(asset.asset_id, d.rule.id)
        cur = items.get_current(g.store, "dq_rule", rid)
        if cur is not None:
            same = signature(spec_from_row(cur)) == signature(d.rule)
            if cur["status"] in DECIDED or (same and cur["status"] == Status.REJECTED.value):
                stats.kept_decided += 1
                continue
            if same and cur["status"] in REPLACEABLE:
                stats.unchanged += 1
                continue
        res = results[rid]
        routing = route_proposal(
            d.rule.confidence,
            [],
            None,
            high_confidence=rv.high_confidence,
            owner_threshold=rv.owner_threshold,
            close_alternative_gap=rv.close_alternative_gap,
            bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
        )
        ev = dryrun_evidence(res, g.cfg.quality.max_dryrun_fail_rate)
        if res.fail_rate > g.cfg.quality.max_dryrun_fail_rate:
            stats.flagged_high_fail += 1
        row: dict[str, Any] = {
            "rule_id": rid,
            "asset_id": asset.asset_id,
            "column_name": d.rule.column,
            "rule_type": d.rule.type,
            "params_json": items.dumps(d.rule.params),
            "severity": d.rule.severity,
            "description": d.rule.description,
            "origin": d.origin,
            "dryrun_rows_checked": res.rows_checked,
            "dryrun_rows_failed": res.rows_failed,
            "dryrun_fail_rate": round(res.fail_rate, 6),
            "dryrun_samples_json": items.dumps(res.samples),
            "status": routing.status.value,
            "confidence": d.rule.confidence,
            "evidence_json": items.dumps(d.evidence[: 5 - len(ev)] + ev),
            "rationale": d.rule.rationale,
            "proposed_by": proposed_by,
            "proposed_at": items.now(),
            "assigned_role": routing.assigned_role.value,
            "assigned_to": owner if routing.assigned_role == Role.OWNER else None,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        }
        items.add_version(
            g.store,
            "dq_rule",
            cur,
            row,
            actor=proposed_by,
            actor_type=actor_type,
            action=f"propose:{d.origin}",
        )
        stats.proposed += 1
        written.append(row)
    return written


def _valid(rule: RuleSpec, schema: TableSchema, g: Gaia) -> str | None:
    ref = None
    if rule.type == "referential":
        try:
            ref = g.engine.table_name(AssetRef.parse(str(rule.params.get("ref_asset"))))
        except Exception as e:
            return f"bad ref_asset: {e}"
    try:
        compile_rule(rule, schema, "t", ref_table=ref)
    except RuleCompileError as e:
        return str(e)
    return None


def draft_table(
    g: Gaia, gateway: Gateway, asset_row: dict[str, Any], *, schemas: SchemaCache, stats: DraftStats
) -> None:
    asset = AssetRef.parse(asset_row["asset_id"])
    schema = schemas.get(asset.asset_id) or g.collector.describe(asset)
    profile = profile_from_rows(asset, g.store.select("gaia_profiles", {"asset_id": asset.asset_id}))
    meanings = current_meanings(g, asset.asset_id)
    baseline = baseline_rules(
        schema,
        profile,
        meanings,
        freshness_hours=g.cfg.quality.default_freshness_hours,
        verdicts=Sensitivity(g).for_schema(schema),
    )
    stats.tables += 1
    ai: list[Draft] = []
    by_call: dict[int, Any] = {}  # a draft's id() -> the model call that wrote it (D-132)
    packet = build_packet(g, asset, schemas)
    for part in _parts(schema, max(1, g.cfg.llm.max_columns_per_call)):
        if stats.budget_exhausted:
            break
        ctx = model_context(g, asset, schemas, meanings, baseline, part, packet)
        prompt = render(PURPOSE, ctx, manifest_extra=profile_evidence(g, [asset.asset_id]))
        try:
            resp = gateway.complete_json(PURPOSE, prompt, DQRulesResponse)
            stats.llm_calls += 1
            if dropped := getattr(gateway, "last_dropped", 0):
                stats.invalid += dropped
                stats.errors.append(f"{asset.asset_id}: dropped {dropped} AI rules that were incomplete")
            for r in resp.rules:
                r.id = slug(r.id) if r.id and r.id != "x" else default_rule_slug(r)
                err = _valid(r, schema, g)
                if err:
                    stats.invalid += 1
                    stats.errors.append(f"{asset.asset_id}: dropped AI rule {r.id}: {err}")
                    continue
                ai.append(Draft(r, [f"model: {r.rationale}"], "ai"))
                by_call[id(ai[-1])] = getattr(gateway, "last_call", None)
        except BudgetExceeded as e:
            stats.budget_exhausted = True
            stats.errors.append(f"{asset.asset_id}: {e}; baseline rules only")
        except AIFailed as e:
            stats.errors.append(f"{asset.asset_id}: {e}; baseline rules only")
    # an AI rule of the same type on the same column replaces the baseline one
    ai_keys = {_key(d.rule) for d in ai}
    kept = []
    for d in baseline:
        if _key(d.rule) in ai_keys:
            stats.replaced_baseline += 1
        else:
            kept.append(d)
    drafts, seen = [], set()
    for d in kept + ai:
        sig = signature(d.rule)
        if sig in seen:
            continue
        seen.add(sig)
        drafts.append(d)
    ids: dict[str, int] = {}
    for d in drafts:  # unique slugs within the asset
        n = ids.get(d.rule.id, 0)
        ids[d.rule.id] = n + 1
        if n:
            d.rule.id = f"{d.rule.id}_{n + 1}"
    stats.baseline += len(kept)
    stats.ai += len(ai)
    owner = reviewer_for(g, asset.asset_id)
    proposed_by = f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}" if ai else "rule:baseline"
    # baseline and AI rules are written with their own proposer
    propose(g, asset, schema, kept, proposed_by="rule:baseline", owner=owner, stats=stats)
    calls = list({id(c): c for c in by_call.values()}.values())
    for call in calls:
        with ai_lineage.drafted_by(call):
            propose(
                g,
                asset,
                schema,
                [d for d in ai if by_call[id(d)] is call],
                proposed_by=proposed_by,
                owner=owner,
                stats=stats,
                actor_type=ActorType.AI,
            )


def _parts(schema: TableSchema, size: int) -> list[list[str] | None]:
    """The columns for each question to the model: all at once, or in parts for a wide table (D-214)."""
    names = [c.name for c in schema.columns]
    if len(names) <= size:
        return [None]
    return [names[i : i + size] for i in range(0, len(names), size)]


def draft_rules(g: Gaia, asset_ids: list[str] | None = None, *, run_id: str | None = None) -> DraftStats:
    gateway = g.gateway(run_id=run_id, module="quality")
    stats = DraftStats()
    schemas = SchemaCache(g)
    where: dict[str, Any] = {"in_scope": True}
    if asset_ids:
        where["asset_id"] = asset_ids
    for row in g.store.select("gaia_assets", where, order_by="asset_id"):
        try:
            draft_table(g, gateway, row, schemas=schemas, stats=stats)
        except Exception as e:  # one bad table must not stop the run
            log.exception("drafting failed for %s", row["asset_id"])
            stats.errors.append(f"{row['asset_id']}: {e}")
    return stats


def manual_drafts(specs: list[RuleSpec], origin: str, why: str, confidence: float = 1.0) -> list[Draft]:
    out = []
    for s in specs:
        r = DraftedRule(**s.model_dump(), rationale=why, confidence=confidence)
        out.append(Draft(r, [why], origin))
    return out


FROM_WORDS = "dq_rule_draft"
MAX_TRIES = 3
MAX_WORDS_CONFIDENCE = 0.85  # a person reads it before it counts: never in "approve all" by default


def rule_from_words(g: Gaia, gateway: Gateway, asset_id: str, words: str) -> dict[str, Any]:
    """A person says what must be true; the model writes one rule, it is test-run on today's data, then it
    waits for review like any other (D-178). A rule that can't run goes back to the model."""
    rows = g.store.select("gaia_assets", {"asset_id": asset_id, "in_scope": True})
    if not rows:
        raise ValueError(f"{asset_id} isn't a table Gaia has found.")
    asset, schemas = AssetRef.parse(asset_id), SchemaCache(g)
    schema = schemas.get(asset_id) or g.collector.describe(asset)
    current = g.store.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True})
    known = manual_drafts([spec_from_row(r) for r in current if r["status"] != "rejected"], "manual", "")
    ctx = model_context(g, asset, schemas, current_meanings(g, asset_id), known)
    taken = {str(r["rule_id"]) for r in current}
    tried: list[dict[str, str]] = []
    for _ in range(MAX_TRIES):
        prompt = render(FROM_WORDS, {**ctx, "request": words, "already_tried": tried})
        resp = gateway.complete_json(FROM_WORDS, prompt, RuleFromWordsResponse)
        rule = resp.rule
        if rule is None:
            raise ValueError(
                f"Gaia couldn't turn that into a rule. {resp.question or 'Say which column it is about.'}"
            )
        err = _valid(rule, schema, g)
        if err is None:
            for d in known:
                if signature(d.rule) == signature(rule):
                    raise ValueError(f"This table already has that rule: {d.rule.description or d.rule.id}")
            rule.id = base = slug(rule.id) if rule.id and rule.id != "x" else default_rule_slug(rule)
            n = 1
            while rule_id_for(asset_id, rule.id) in taken:
                n += 1
                rule.id = f"{base}_{n}"
            rule.confidence = min(rule.confidence, MAX_WORDS_CONFIDENCE)
            draft = Draft(rule, [f"asked for: {words}"], "words")
            err = next(iter(dry_run(g, asset, schema, [draft]).values())).error
        if err is not None:
            tried.append(
                {
                    "rule": f"{rule.type} {rule.column or ''} {items.dumps(rule.params)}",
                    "result": scrub_error(err, 200),
                }
            )
            continue
        with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):
            return propose(
                g,
                asset,
                schema,
                [draft],
                proposed_by=f"ai:{g.llm_backend.name}:{versioned(FROM_WORDS)}",
                owner=reviewer_for(g, asset_id),
                stats=DraftStats(),
                actor_type=ActorType.AI,
            )[0]
    raise ValueError(f"Gaia tried {len(tried)} rules and none could run. The last one: {tried[-1]['result']}")


# --- YAML import/export (Appendix C) -----------------------------------------------------------------
def export_yaml(g: Gaia, asset_id: str, *, include_proposed: bool = False) -> str:
    from gaia.services.quality.rules import runnable_rules, to_yaml

    if include_proposed:
        rows = [
            r
            for r in g.store.select(
                "gaia_dq_rules", {"asset_id": asset_id, "is_current": True}, order_by="rule_id"
            )
            if r["status"] in APPROVED or r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
        ]
    else:
        rows = runnable_rules(g.store, asset_id)
    return to_yaml(asset_id, rows)


def import_yaml(g: Gaia, text: str, actor: str) -> DraftStats:
    """Imported rules are human-authored proposals: they get a dry run and still go through review."""
    from gaia.services.quality.rules import from_yaml

    asset_id, specs = from_yaml(text)
    asset = AssetRef.parse(asset_id)
    schema = g.collector.describe(asset)
    stats = DraftStats(tables=1)
    drafts = []
    for d in manual_drafts(specs, "import", f"imported from YAML by {actor}"):
        err = _valid(d.rule, schema, g)
        if err:
            stats.invalid += 1
            stats.errors.append(f"{d.rule.id}: {err}")
            continue
        drafts.append(d)
    owner = reviewer_for(g, asset.asset_id)
    propose(
        g,
        asset,
        schema,
        drafts,
        proposed_by=f"user:{actor}",
        owner=owner,
        stats=stats,
        actor_type=ActorType.USER,
    )
    return stats
