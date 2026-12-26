"""Rule drafting (spec 9.3): baseline rules in code, business rules from the model, a dry run of each,
then proposals in ``gaia_dq_rules`` for review."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, ContextPacket, TableProfile, TableSchema
from gaia.domain.contracts import DQRulesResponse, DraftedRule, RuleFromWordsResponse, RuleSpec
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import route_proposal
from gaia.domain.rule_words import rule_words
from gaia.domain.rule_words import said as rule_said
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
from gaia.services.quality.baseline import Draft, baseline_rules, past_data, whole_of
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset
from gaia.services.quality.fix import about_some
from gaia.services.quality.rules import (
    default_rule_slug,
    rule_id_for,
    signature,
    slug,
    slug_of,
    spec_from_row,
)
from gaia.services.quality.sense import Compared, compared_in, senseless
from gaia.services.quality.tried import stamp, version_of
from gaia.services.quality.unfounded import ONLY_TODAY, Said, known_about, total_in, unfounded
from gaia.services.rule_check import sql_doubts

log = logging.getLogger(__name__)

PURPOSE = "dq_rules"
PEOPLE = {"import", "manual"}  # origins whose description a person wrote
MAX_DOUBTED_CONFIDENCE = 0.6
MAX_BROKEN_CONFIDENCE = 0.85  # rows break it today, so nobody should approve it without a look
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
    dropped: int = 0  # drafts today's data already shows to be wrong: nobody is asked about them (D-222)
    withdrawn: int = 0  # the same, for a draft that was already waiting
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
        age = (
            "no data"
            if res.metric_value is None
            else "the newest value is later than now"
            if res.metric_value < 0
            else f"the newest value is {res.metric_value:,.1f} hours old"
        )
        out = [f"dry run: {'fails' if res.rows_failed else 'passes'} today ({age})"]
    else:
        out = [f"dry run: this rule would fail {res.fail_rate:.1%} of rows today ({res.rows_failed:,} rows)"]
    if res.fail_rate > max_rate:
        out.append(f"{FLAG_LABEL}: fails more than {max_rate:.0%} of rows")
    return out


AS_A_WHOLE = {"freshness", "row_count_change"}  # these pass or fail as a whole: late data is worth a rule
MOST_ROWS = 0.5  # a rule more than half the rows break isn't how the data works
# when many rows break one of these, a wider rule may be right, and Gaia offers that. For any other it could only
# recommend rejecting its own draft, so it doesn't ask
CAN_WIDEN = {"accepted_values", "range", "max_length"}


def cannot_be_right(d: Draft, res: RuleResult, max_rate: float) -> str | None:
    """Why a rule Gaia drafted isn't worth a person's time, from its own test run. A rule a person wrote is
    always shown to them, with what the test run found."""
    if d.origin not in ("baseline", "ai"):
        return None
    if res.error:
        return f"it can't run ({scrub_error(res.error, 160)})"
    as_a_whole = d.rule.type in AS_A_WHOLE or "dataset_sql" in d.rule.params
    if not as_a_whole and res.fail_rate > MOST_ROWS:
        return f"{res.fail_rate:.0%} of today's rows break it, so the rule is wrong, not the rows"
    if d.rule.type == "referential" and res.fail_rate > max_rate:
        return f"{res.fail_rate:.0%} of today's rows have no match there, so it doesn't point to that table"
    if not as_a_whole and d.rule.type not in CAN_WIDEN and res.fail_rate > max_rate:
        return f"{res.fail_rate:.0%} of today's rows break it, so this is how the data normally is"
    return None


def _withdraw(g: Gaia, cur: dict[str, Any], why: str, by: str) -> None:
    """Take back a draft that is waiting. It isn't a person's "no": the rule can be drafted again later."""
    items.set_status(
        g.store,
        "dq_rule",
        cur,
        Status.SUPERSEDED,
        actor=by,
        actor_type=ActorType.SERVICE,
        extra={"review_note": f"Gaia took this draft back: {why}."},
        check=False,
    )


def _told(rule: RuleSpec, names: dict[str, str]) -> str:
    """The same sentence about the same column is the same question to a person: ``[0-9]{5}`` and ``\\d{5}`` are
    one rule. Two columns can have one name, "Created date", and are still two questions."""
    words = None if rule.type == "accepted_values" else rule_words(rule.type, rule.column, rule.params, names)
    on = str(rule.column or rule.params.get("timestamp_column") or "").lower()
    return f"{rule.type} {on}: {words}" if words else signature(rule)


def _names(g: Gaia, asset_id: str) -> dict[str, str]:
    return {
        c: str(m["business_name"]) for c, m in current_meanings(g, asset_id).items() if m.get("business_name")
    }


def _table_names(g: Gaia, drafts: list[Draft]) -> dict[str, str]:
    refs = {str(d.rule.params.get("ref_asset") or "") for d in drafts if d.rule.type == "referential"}
    if not refs:
        return {}
    rows = g.store.select("gaia_table_meanings", {"is_current": True})
    return {
        str(r["asset_id"]).lower(): str(r["business_name"])
        for r in rows
        if r.get("business_name") and r["status"] in APPROVED
    }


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
    version = version_of(g, asset.asset_id)
    results = dry_run(g, asset, schema, drafts)
    tried = stamp(g, version)
    written = []
    # the same check under another id: decided, or already waiting
    known = {
        signature(spec_from_row(r)): r
        for r in g.store.select("gaia_dq_rules", {"asset_id": asset.asset_id, "is_current": True})
        if r["status"] != Status.SUPERSEDED.value
    }
    names = _names(g, asset.asset_id)
    for r in list(known.values()):  # one that waits to be corrected is the same question
        if better := about_some(spec := spec_from_row(r)):
            known.setdefault(signature(spec.model_copy(update={"params": better})), r)
    for r in list(known.values()):
        known.setdefault(_told(spec_from_row(r), names), r)
    tables, sens = _table_names(g, drafts), Sensitivity(g)
    rv = g.cfg.review
    there = items.get_current_many(
        g.store, "dq_rule", [rule_id_for(asset.asset_id, d.rule.id) for d in drafts]
    )
    ready: dict[str, tuple[dict[str, Any] | None, dict[str, Any], Draft, bool]] = {}
    for d in drafts:
        rid = rule_id_for(asset.asset_id, d.rule.id)
        if rid in ready:  # the same rule was drafted twice: the first one stays
            stats.unchanged += 1
            continue
        cur = there.get(rid)
        twin = known.get(signature(d.rule)) or known.get(_told(d.rule, names))
        if d.origin in ("ai", "baseline") and twin is not None and twin["rule_id"] != rid:
            stats.unchanged += twin["status"] in REPLACEABLE
            stats.kept_decided += twin["status"] not in REPLACEABLE
            continue
        if cur is not None:
            same = signature(spec_from_row(cur)) == signature(d.rule)
            if cur["status"] in DECIDED or (same and cur["status"] == Status.REJECTED.value):
                stats.kept_decided += 1
                continue
            if d.origin in ("ai", "baseline") and cur["status"] in items.WAITING and cur.get("review_note"):
                stats.unchanged += 1  # someone was asked about the one that waits
                continue
        res = results[rid]
        if why := cannot_be_right(d, res, g.cfg.quality.max_dryrun_fail_rate):
            stats.dropped += 1
            log.info("dropped draft rule %s: %s", rid, why)
            if cur is not None and same and cur["status"] in REPLACEABLE:
                _withdraw(g, cur, why, proposed_by)
                stats.withdrawn += 1
            continue
        if cur is not None and same and cur["status"] in REPLACEABLE:
            stats.unchanged += 1
            continue
        doubtful = bool(res.error) or res.fail_rate > g.cfg.quality.max_dryrun_fail_rate
        # a rule today's rows break is never "sure": a person looks at it before "approve all" can take it
        most = MAX_DOUBTED_CONFIDENCE if doubtful else MAX_BROKEN_CONFIDENCE if res.rows_failed else 1.0
        unsaid = _unsaid(d, schema, names)
        confidence = min(d.rule.confidence, most, MAX_DOUBTED_CONFIDENCE if unsaid else 1.0)
        col = schema.column(d.rule.column) if d.rule.column else None
        words = rule_words(
            d.rule.type,
            d.rule.column,
            d.rule.params,
            names,
            sensitive=bool(col is not None and sens.verdict(asset.asset_id, col).sensitive),
            tables=tables,
            usual=d.origin == "baseline",
        )
        # what a person reads is what the rule checks; someone's own words on an imported rule stay
        said = d.rule.description if d.origin in PEOPLE and d.rule.description else words
        routing = route_proposal(
            confidence,
            [],
            None,
            high_confidence=rv.high_confidence,
            owner_threshold=rv.owner_threshold,
            close_alternative_gap=rv.close_alternative_gap,
            bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
        )
        ev = [*unsaid[:2], *dryrun_evidence(res, g.cfg.quality.max_dryrun_fail_rate)]
        row: dict[str, Any] = {
            "rule_id": rid,
            "asset_id": asset.asset_id,
            "column_name": d.rule.column,
            "rule_type": d.rule.type,
            "params_json": items.dumps(d.rule.params),
            "severity": d.rule.severity,
            "description": said or d.rule.description,
            "origin": d.origin,
            "dryrun_rows_checked": res.rows_checked,
            "dryrun_rows_failed": res.rows_failed,
            "dryrun_fail_rate": round(res.fail_rate, 6),
            "dryrun_samples_json": items.dumps(res.samples),
            **tried,
            "status": routing.status.value,
            "confidence": confidence,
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
        ready[rid] = (cur, row, d, doubtful)
    for origin in dict.fromkeys(d.origin for _, _, d, _ in ready.values()):
        some = [x for x in ready.values() if x[2].origin == origin]
        saved = items.add_versions(
            g.store,
            "dq_rule",
            [(cur, row) for cur, row, _, _ in some],
            actor=proposed_by,
            actor_type=actor_type,
            action=f"propose:{origin}",
        )
        for (_, row, d, doubtful), ok in zip(some, saved, strict=True):
            if not ok and not _on_top(g, row, d, proposed_by, actor_type, stats):
                continue
            stats.flagged_high_fail += doubtful
            stats.proposed += 1
            written.append(row)
    return written


def _unsaid(d: Draft, schema: TableSchema, names: dict[str, str]) -> list[str]:
    """What the words of a rule that a model wrote name, and its own SQL doesn't look at."""
    condition = str(d.rule.params.get("row_condition") or "")
    if d.rule.type != "custom_sql" or d.origin in PEOPLE or not condition or not d.rule.description:
        return []
    called = {c.name: names.get(c.name.lower(), "") for c in schema.columns}
    return sql_doubts(d.rule.description, condition, called)


def _stands(cur: dict[str, Any], rule: RuleSpec) -> str | None:
    """Why a draft isn't put on top of the rule that is there: it is decided, or the same check already
    waits. None when the draft is still wanted."""
    same = signature(spec_from_row(cur)) == signature(rule)
    if cur["status"] in DECIDED or (same and cur["status"] == Status.REJECTED.value):
        return "decided"
    return "unchanged" if same and cur["status"] in REPLACEABLE else None


def _on_top(
    g: Gaia, row: dict[str, Any], d: Draft, by: str, actor_type: ActorType, stats: DraftStats
) -> bool:
    """Another job saved this rule in the same moment (D-242). False when this draft adds nothing to it.

    The job that builds a mapping's table proposes the rules of the target model, and the drafting job
    starts on the new table as soon as it is described: both found no ``not_null_store_id`` and both saved
    version 1. The store now lets one in. The other looks at what is there, as it would have a moment later:
    the same check, or one that is decided, stays as it is, and a different check that still waits gets this
    one on top."""
    rid = str(row["rule_id"])
    cur = items.get_current(g.store, "dq_rule", rid)
    # no current version: the other job is between two versions, and the next run looks again
    stands = _stands(cur, d.rule) if cur is not None else "unchanged"
    if stands is None:
        try:
            items.add_version(
                g.store, "dq_rule", cur, row, actor=by, actor_type=actor_type, action=f"propose:{d.origin}"
            )
            return True
        except items.ChangedMeanwhile:
            stands = "unchanged"
    log.info("%s was saved by another job in the same moment; this draft is left out", rid)
    stats.kept_decided += stands == "decided"
    stats.unchanged += stands != "decided"
    return False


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


MEASURES = {"amount", "quantity", "percentage"}
NATURAL = {0.0, 1.0, 100.0}  # bounds a meaning gives: not negative, at least one, at most 100%


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


ONE_VALUE = "every row has the same value today, which doesn't say that another one is wrong"
_ALWAYS = re.compile(r"\s*`?(\w+)`?\s*=\s*(?:'[^']*'|[-+]?[\d.]+)\s*")


_SHARE_NAME = re.compile(r"(^|_)(pct|percent|percentage|rate|ratio|share)($|_)", re.IGNORECASE)


def follow_scale(
    rule: DraftedRule, profile: TableProfile | None, meanings: dict[str, dict[str, Any]]
) -> str | None:
    """A share is written as 0.93 in one table and as 93 in another, and a model guesses which. The values decide:
    corrects the rule, and returns why it changed."""
    p = profile.column(rule.column) if profile and rule.type == "range" and rule.column else None
    if p is None or _num(rule.params.get("min")) not in (None, 0.0):
        return None
    kind = str((meanings.get(p.column_name.lower()) or {}).get("semantic_type") or "")
    top, whole = _num(rule.params.get("max")), whole_of(p)
    if whole is None or top not in (1.0, 100.0) or top == whole:
        return None
    if kind != "percentage" and not _SHARE_NAME.search(p.column_name):
        return None
    rule.params = {**rule.params, "max": whole}
    rule.rationale = f"Every value today is between 0 and {whole}, so here {whole} stands for the whole."
    return f"its values run from 0 to {whole}, not to {top:g}"


def todays_extremes(
    rule: DraftedRule, profile: TableProfile | None, meanings: dict[str, dict[str, Any]]
) -> str | None:
    """Drops from the model's rule a bound that only repeats today's smallest or largest value: tomorrow's
    first new store or longer name would break it. Returns why the whole rule goes, when nothing is left."""
    if (
        rule.type == "custom_sql"
        and profile
        and (m := _ALWAYS.fullmatch(str(rule.params.get("row_condition"))))
    ):
        only = profile.column(m.group(1))
        return ONE_VALUE if only is not None and only.distinct_count == 1 else None
    p = profile.column(rule.column) if profile and rule.column else None
    if p is None:
        return None
    kind = str((meanings.get(p.column_name.lower()) or {}).get("semantic_type") or "")
    if rule.type == "max_length":
        return "nothing in the evidence gives a longest length"
    if rule.type == "accepted_values" and kind in MEASURES:
        return "a number people measure has no list of allowed values"
    if rule.type == "accepted_values":
        listed = {str(v) for v in rule.params.get("values") or []}
        if len(listed) == 1 and p.distinct_count == 1:
            return ONE_VALUE
        seen = [v for v in p.top_values if v.value is not None]
        if p.distinct_count > len(seen) and len(listed) <= p.distinct_count:
            # the model is shown the most frequent values: the rest of such a list is made up (D-248)
            return f"Gaia showed the model {len(seen)} of {p.distinct_count:,} values, so its list is a guess"
        return None
    if rule.type != "range":
        return None
    gone = []
    lo, hi = _num(p.min_value), _num(p.max_value)
    b, top = _num(rule.params.get("min")), _num(rule.params.get("max"))
    if b is not None and b == lo and b not in NATURAL:
        gone.append("min")
    if top is not None and hi is not None and hi <= top <= hi + abs(hi) * 0.25 and top not in NATURAL:
        gone.append("max")  # 90 for a highest price of 89 is today's highest price too
    if not gone:
        return None
    left = {k: v for k, v in rule.params.items() if k not in gone and v is not None}
    if not left or kind not in MEASURES:
        return "its bounds only repeat the smallest and largest value today"
    rule.params = left
    rule.id = default_rule_slug(rule)
    return None


@dataclass
class Keys:
    """What Gaia worked out about the keys around one table; nothing a person turned down."""

    own: list[str]  # this table's primary key
    links: dict[str, tuple[str, str]]  # its column -> (table, column) it points to
    of: dict[str, list[str]]  # table -> its primary key


def _keys(g: Gaia, asset_id: str) -> Keys:
    from gaia.domain.keys import columns_of
    from gaia.services import table_keys as tk

    out = Keys([], {}, {})
    if not tk.installed(g):
        return out
    gone = (Status.REJECTED.value, Status.RETIRED.value, Status.SUPERSEDED.value)
    rows = g.store.select(tk.TABLE, {"is_current": True})
    for r in sorted(rows, key=lambda r: r["status"] in APPROVED):  # what people approved counts over the rest
        if r["status"] in gone or (r.get("rationale") and r["status"] not in APPROVED):
            continue  # turned down, or the data speaks against it
        mine, cols = str(r["asset_id"]).lower(), [c.lower() for c in columns_of(r)]
        if r["kind"] == tk.PRIMARY:
            out.of[mine] = cols
            if mine == asset_id.lower():
                out.own = cols
        elif mine == asset_id.lower() and len(cols) == 1:
            there = items.loads(r.get("ref_columns_json"), []) or []
            if len(there) == 1:
                out.links[cols[0]] = (str(r["ref_asset"]), str(there[0]))
    own = _built_key(g, asset_id)
    if own:  # what people approved for the table Gaia built counts before what the data looks like
        out.own = out.of[asset_id.lower()] = own
    return out


def _built_key(g: Gaia, asset_id: str) -> list[str]:
    """What identifies a row of a table that Gaia built, as its mapping project says."""
    if not g.store.table_exists("gaia_map_artifacts"):
        return []
    for a in g.store.select("gaia_map_artifacts", {"is_current": True}):
        if str(a.get("target_object") or "").lower() == asset_id.lower() and a["status"] in APPROVED:
            cols = g.store.select("gaia_map_target_columns", {"project_id": a["project_id"]})
            return [str(c["target_column"]).lower() for c in cols if c.get("is_business_key")]
    return []


def part_of_the_key(rule: RuleSpec, keys: Keys) -> str | None:
    """Two columns together identify a row, so one of them repeats, and that is right."""
    if rule.type == "unique" and len(keys.own) > 1 and str(rule.column or "").lower() in keys.own:
        return f"{' and '.join(keys.own)} together identify a row, so one of them may repeat"
    return None


def points_elsewhere(rule: DraftedRule, keys: Keys) -> str | None:
    """A model takes any table that has the same column for the one it points to: an incident's truck "in Trips"
    and not in Trucks, or every driver "in Trips" (D-248). Gaia has counted the links, so the rule is about the
    table it found. Returns why the rule goes, when it isn't about a link at all."""
    if rule.type != "referential" or not rule.column:
        return None
    col = rule.column.lower()
    if link := keys.links.get(col):
        rule.params = {**rule.params, "ref_asset": link[0], "ref_column": link[1]}
        rule.id = default_rule_slug(rule)
        return None
    there = keys.of.get(str(rule.params.get("ref_asset") or "").lower())
    if keys.own == [col] and not there:  # a driver without a trip is no error: trips point to drivers
        return "it is this table's own key, so the other table points here and not the other way round"
    if there and there != [str(rule.params.get("ref_column") or "").lower()]:
        if keys.own == [col]:
            return "it is this table's own key, so the other table points here and not the other way round"
        return "it doesn't point at the other table's key"
    return None


SHAPE = ("pattern", "range", "max_length")


def _same_ground(drafts: list[Draft]) -> list[Draft]:
    """One question per column about what its values look like: an allowed list already says the shape, the
    length and the range."""
    listed = {str(d.rule.column).lower() for d in drafts if d.rule.type == "accepted_values"}
    return [d for d in drafts if d.rule.type not in SHAPE or str(d.rule.column).lower() not in listed]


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
    take_back(g, asset, schema, profile, meanings, stats)
    keys, said = _keys(g, asset.asset_id), compared_in(g, asset.asset_id)
    stated = known_about(g, asset.asset_id, schema)
    names = [c.name for c in schema.columns]
    baseline = [
        d
        for d in baseline
        if not part_of_the_key(d.rule, keys) and not senseless(d.rule, asset.table, names, said)
    ]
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
            stated.sums += [total for r in resp.rules if (total := total_in(r))]
            for r in resp.rules:
                # never the model's own id: it numbers its rules, so another run's "r2" would be another rule
                r.id = default_rule_slug(r)
                if some := about_some(r):
                    r.params = some
                    r.id = default_rule_slug(r)
                err = _valid(r, schema, g)
                if err:
                    stats.invalid += 1
                    stats.errors.append(f"{asset.asset_id}: dropped AI rule {r.id}: {err}")
                    continue
                follow_scale(r, profile, meanings)
                if why := (
                    todays_extremes(r, profile, meanings)
                    or points_elsewhere(r, keys)
                    or part_of_the_key(r, keys)
                    or senseless(r, asset.table, names, said)
                    or unfounded(r, meanings, stated, keys.own, keys.links)
                ):
                    stats.dropped += 1
                    log.info("%s: dropped AI rule %s: %s", asset.asset_id, r.id, why)
                    continue
                ai.append(Draft(r, [], "ai"))
                by_call[id(ai[-1])] = getattr(gateway, "last_call", None)
        except BudgetExceeded as e:
            stats.budget_exhausted = True
            stats.errors.append(f"{asset.asset_id}: {e}; baseline rules only")
        except AIFailed as e:
            stats.errors.append(f"{asset.asset_id}: {e}; baseline rules only")
    # an AI rule of the same type on the same column replaces the baseline one
    ours = {_key(d.rule) for d in baseline}
    shaped = {str(d.rule.column).lower() for d in baseline if d.rule.type in SHAPE}
    if contested := [
        d
        for d in ai
        if _key(d.rule) in ours
        or (d.rule.type == "accepted_values" and str(d.rule.column).lower() in shaped)  # see _same_ground
    ]:
        # only when it holds: a wrong guess from the model must not cost the table a good baseline rule
        tried = dry_run(g, asset, schema, contested)
        wrong = {
            id(d)
            for d in contested
            if cannot_be_right(
                d, tried[rule_id_for(asset.asset_id, d.rule.id)], g.cfg.quality.max_dryrun_fail_rate
            )
        }
        ai = [d for d in ai if id(d) not in wrong]
        stats.dropped += len(wrong)
    ai_keys = {_key(d.rule) for d in ai}
    kept = []
    for d in baseline:
        if _key(d.rule) in ai_keys:
            stats.replaced_baseline += 1
        else:
            kept.append(d)
    drafts, seen = [], set()
    before = len(kept) + len(ai)
    together = _same_ground(kept + ai)
    stats.dropped += before - len(together)
    kept, ai = [d for d in together if d.origin != "ai"], [d for d in together if d.origin == "ai"]
    for d in together:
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


def _still_ours(r: dict[str, Any]) -> bool:
    """A draft of Gaia's that nobody has decided on yet, or asked anyone about: a question stays until it is
    answered."""
    return (
        r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
        and r["origin"] in ("ai", "baseline")
        and not str(r.get("proposed_by") or "").startswith("user:")  # someone put it back to decide on it
        and not r.get("review_note")
    )


def no_longer_asked(
    rule: DraftedRule, table: str, profile: TableProfile | None, keys: Keys, said: list[Compared]
) -> str | None:
    """Why Gaia would not draft this rule today, from what it knows without reading the table."""
    if rule.type == "freshness" and profile is not None:
        newest = past_data(profile, str(rule.params.get("timestamp_column") or ""))
        if newest:
            return f"the newest value is {newest}, so this is past data that nobody adds to"
    pointed = points_elsewhere(
        there := rule.model_copy(deep=True), keys
    )  # it can change the rule it is given
    if there.params != rule.params:
        pointed = f"{rule.column} points to {there.params['ref_asset']}, and this rule looks in another table"
    return part_of_the_key(rule, keys) or pointed or senseless(rule, table, (), said)


def _known(g: Gaia, asset: AssetRef) -> tuple[TableProfile | None, Keys, list[Compared]]:
    rows = g.store.select("gaia_profiles", {"asset_id": asset.asset_id})
    profile = profile_from_rows(asset, rows) if rows else None
    return profile, _keys(g, asset.asset_id), compared_in(g, asset.asset_id)


def _no_reason(
    rule: DraftedRule, meanings: dict[str, dict[str, Any]], stated: Said, keys: Keys
) -> str | None:
    """Why a waiting rule of the model has no reason but today's rows, also when only one of its limits hasn't."""
    changed = unfounded(there := rule.model_copy(deep=True), meanings, stated, keys.own, keys.links)
    return changed or (ONLY_TODAY if there.params != rule.params else None)


def _as_drafted(r: dict[str, Any]) -> DraftedRule:
    return DraftedRule(**spec_from_row(r).model_dump(), rationale="", confidence=0.0)


def speaks_against(g: Gaia, row: dict[str, Any]) -> str | None:
    """Why a waiting rule should be rejected whatever its rows say. None when nothing speaks against it."""
    asset, rule = AssetRef.parse(str(row["asset_id"])), _as_drafted(row)
    return no_longer_asked(rule, asset.table, *_known(g, asset)) or against_ai(g, row, rule)


def against_ai(g: Gaia, row: dict[str, Any], rule: DraftedRule) -> str | None:
    """Why a rule the model drafted has no reason but today's rows. What a person wrote needs none."""
    if row.get("origin") != "ai":
        return None
    aid = str(row["asset_id"])
    try:
        schema = g.collector.describe(AssetRef.parse(aid))
    except Exception as e:  # a table that is gone has its own problem
        log.info("nothing said against %s: %s", row["rule_id"], scrub_error(e, 160))
        return None
    return _no_reason(rule, current_meanings(g, aid), known_about(g, aid, schema), _keys(g, aid))


def tidy_waiting(g: Gaia) -> int:
    """With each check, takes back the drafts Gaia would not make today: what it knows about a table grows after the
    rules were drafted, such as a business rule that says the opposite. It reads no table and asks no model."""
    gone = 0
    known: dict[str, Any] = {}
    for r in g.store.select("gaia_dq_rules", {"is_current": True, "status": list(items.WAITING)}):
        if not _still_ours(r):
            continue
        asset, rule = AssetRef.parse(str(r["asset_id"])), _as_drafted(r)
        if asset.asset_id not in known:
            known[asset.asset_id] = _known(g, asset)
        why = no_longer_asked(rule, asset.table, *known[asset.asset_id]) or against_ai(g, r, rule)
        seen, bad = int(r.get("dryrun_rows_checked") or 0), int(r.get("dryrun_rows_failed") or 0)
        if why is None and seen:
            tried = RuleResult(str(r["rule_id"]), int(r["version"]), rule, seen, bad, bad / seen)
            draft = Draft(rule, [], str(r["origin"]))
            why = cannot_be_right(draft, tried, g.cfg.quality.max_dryrun_fail_rate)
        if why:
            _withdraw(g, r, why, "rule:baseline")
            gone += 1
    return gone


def take_back(
    g: Gaia,
    asset: AssetRef,
    schema: TableSchema,
    profile: TableProfile | None,
    meanings: dict[str, dict[str, Any]],
    stats: DraftStats,
) -> None:
    """Drafts still waiting from an earlier run go through the same checks as new ones, so nobody is left with
    a question Gaia would no longer ask."""
    waiting = [
        r
        for r in g.store.select("gaia_dq_rules", {"asset_id": asset.asset_id, "is_current": True})
        if _still_ours(r)
    ]
    drafts: dict[str, Draft] = {}
    keys, said = _keys(g, asset.asset_id), compared_in(g, asset.asset_id)
    stated = known_about(g, asset.asset_id, schema)
    for r in waiting:
        rule = DraftedRule(**spec_from_row(r).model_dump(), rationale="", confidence=0.0)
        before = dict(rule.params)
        why = None
        if r["origin"] == "ai":
            why = follow_scale(rule, profile, meanings) or todays_extremes(rule, profile, meanings)
            why = why or _no_reason(rule, meanings, stated, keys)
        why = why or no_longer_asked(rule, asset.table, profile, keys, said)
        if why is None and rule.params != before:
            why = "one of its bounds only repeats the smallest or largest value today"
        if why is None and _valid(rule, schema, g):
            why = "the table changed and the rule can't run on it"
        if why:
            _withdraw(g, r, why, "rule:baseline")
            stats.withdrawn += 1
            continue
        rule.id = slug_of(str(r["rule_id"]))
        drafts[str(r["rule_id"])] = Draft(rule, [], str(r["origin"]))
    results = dry_run(g, asset, schema, list(drafts.values())) if drafts else {}
    for r in waiting:
        rid = str(r["rule_id"])
        if rid in results and (
            why := cannot_be_right(drafts[rid], results[rid], g.cfg.quality.max_dryrun_fail_rate)
        ):
            _withdraw(g, r, why, "rule:baseline")
            stats.withdrawn += 1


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


def _own_words(said: str, words: str, schema: TableSchema) -> str:
    """The model's answer with the names this person typed, and the table's columns, still readable: quoted, they
    look like data values, which errors never show."""
    known = {w.lower() for w in re.findall(r"\w+", words)} | {c.name.lower() for c in schema.columns}

    def keep(m: re.Match[str]) -> str:
        return f"“{m[2]}”" if {w.lower() for w in re.findall(r"\w+", m[2])} <= known else m[0]

    return re.sub(r"(['\"`])([\w .]+)\1", keep, said)


class Asks(ValueError):
    """Gaia needs an answer before it can write the rule. ``question``: what it asks."""

    def __init__(self, question: str) -> None:
        super().__init__(f"Gaia couldn't turn that into a rule. {question}")
        self.question = question


class AlreadyThere(ValueError):
    """The rule somebody asked for exists. ``rule_id`` leads to it."""

    def __init__(self, rule_id: str, said: str) -> None:
        super().__init__(f"This table already has that rule: {said}")
        self.rule_id = rule_id


def _no_such_thing(words: str, rule: DraftedRule, labels: dict[str, str]) -> str:
    """What to ask when the sentence is about somebody the table has no column for, and the rule took the column with
    the nearest name: a dispatch date doesn't say who the dispatcher is. ``labels``: column -> its name for people."""
    from gaia.domain.unfamiliar import words as split

    used = [c for c in (rule.column, rule.params.get("left"), rule.params.get("right")) if c]
    asked, there = split(words), {w for c, name in labels.items() for w in split(f"{c} {name}")}
    for w in dict.fromkeys(asked):
        one = w[:-1] if w.endswith("s") else w
        if len(one) < 6 or not one.endswith(("er", "or")) or {one, f"{one}s"} & there:
            continue
        does = {
            one[:-2],
            one[:-1],
            one[:-2] + "e",
            one[:-3],
        }  # dispatcher: dispatch, driver: drive, planner: plan
        for c in used:
            name = labels.get(str(c).lower()) or str(c)
            own = split(name)
            if does & set(own) and not set(own) <= set(asked):  # an answer that names the column settles it
                return (
                    f"No column of this table has the {one} in its name. The nearest is {name}, and that says "
                    f"something else. Which column holds the {one}?"
                )
    return ""


def rule_from_words(g: Gaia, gateway: Gateway, asset_id: str, words: str) -> dict[str, Any]:
    """A person says what must be true; the model writes one rule, it is test-run on today's data, then it
    waits for review like any other (D-178). A rule that can't run goes back to the model."""
    rows = g.store.select("gaia_assets", {"asset_id": asset_id, "in_scope": True})
    if not rows:
        raise ValueError(f"{asset_id} isn't a table Gaia has found.")
    asset, schemas = AssetRef.parse(asset_id), SchemaCache(g)
    schema = schemas.get(asset_id) or g.collector.describe(asset)
    current = g.store.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True})
    there = [r for r in current if r["status"] != "rejected"]
    known = manual_drafts([spec_from_row(r) for r in there], "manual", "")
    ctx = model_context(g, asset, schemas, current_meanings(g, asset_id), known)
    names = _names(g, asset_id)
    labels = {c.name.lower(): names.get(c.name.lower()) or c.name for c in schema.columns}
    taken = {str(r["rule_id"]) for r in current}
    tried: list[dict[str, str]] = []
    for _ in range(MAX_TRIES):
        prompt = render(FROM_WORDS, {**ctx, "request": words, "already_tried": tried})
        resp = gateway.complete_json(FROM_WORDS, prompt, RuleFromWordsResponse)
        rule = resp.rule
        if rule is None:
            said = _own_words(resp.question or "Say which column it is about.", words, schema)
            raise Asks(said.replace(asset_id, "this").replace("the this table", "this table"))
        rule.params = about_some(rule) or rule.params
        err = _valid(rule, schema, g)
        if err is None:
            if ask := _no_such_thing(words, rule, labels):
                raise Asks(ask)
            for r, d in zip(there, known, strict=True):
                if signature(d.rule) == signature(rule):
                    raise AlreadyThere(str(r["rule_id"]), rule_said(r))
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


def import_yaml(g: Gaia, text: str, actor: str, *, why: str | None = None) -> DraftStats:
    """Imported rules are human-authored proposals: they get a dry run and still go through review."""
    from gaia.services.quality.rules import from_yaml

    asset_id, specs = from_yaml(text)
    asset = AssetRef.parse(asset_id)
    schema = g.collector.describe(asset)
    stats = DraftStats(tables=1)
    drafts = []
    for d in manual_drafts(specs, "import", why or f"imported from YAML by {actor}"):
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
