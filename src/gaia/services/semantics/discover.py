"""KPI discovery (spec 11.3): collect observations, group them into candidates, explain the variants.

1. Collect: named aggregates from query history (``readers.kpi_sql``) and measures of metric views that
   GAIA didn't create, into ``gaia_kpi_observations``.
2. Group: observations on the same table with the same core name (after synonyms and modifiers such as
   "net"), or close names with the same aggregation, are one KPI; distinct logic makes a variant.
3. Explain: the model writes the difference summary, a definition and a recommendation (D.4).
4. Write ``gaia_kpi_candidates``: always ``needs_owner``, assigned to the table's business owner.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import yaml

from gaia.adapters.base import QueryRecord, Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import KPIDifferencesResponse, KPIFormulaResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.llm.gateway import AIFailed, BudgetExceeded, embed_logged
from gaia.llm.templates import render, versioned
from gaia.readers.kpi_sql import KPIObservation, extract_observations
from gaia.readers.sql_mask import mask_sql_literals
from gaia.services import history as obs_history
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, history
from gaia.services.mapping.candidates import cosine, dice, tokens
from gaia.services.masking import Sensitivity
from gaia.services.ownership import reviewer_for
from gaia.services.semantics.sql import SQLCheckError, check_measure, variant_sql

PURPOSE = "kpi_differences"
GAIA_MARK = "certified in gaia"  # matched case-insensitively: older views say "Certified in GAIA"


@dataclass
class DiscoverStats:
    statements: int = 0
    observations: int = 0
    metric_view_measures: int = 0
    candidates: int = 0
    kept: int = 0
    below_min_usage: list[str] = field(default_factory=list)
    llm_calls: int = 0
    ai_failed: int = 0
    pending_ai: int = 0
    invalid_sql: int = 0
    bi_observations: dict[str, int] = field(default_factory=dict)
    bi_notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class Variant:
    variant_id: str
    base_asset: str
    expression: str
    filters: list[str]
    time_column: str | None
    usage_count: int
    names: dict[str, int]
    grain: dict[str, int]
    users: int
    sources: dict[str, int]
    examples: list[str]
    ai_calls: list[str] = field(default_factory=list)  # AI calls that translated its BI measures (D-132)
    used_by: list[dict[str, Any]] = field(
        default_factory=list
    )  # who, most uses first: names, for people only
    used_by_counts: dict[str, int] = field(default_factory=dict)

    @property
    def sql(self) -> str:
        return variant_sql(self.expression, self.filters)

    def as_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "expression": self.expression,
            "filters": self.filters,
            "time_column": self.time_column,
            "usage_count": self.usage_count,
            "names": self.names,
            "grain": self.grain,
            "users": self.users,
            "sources": self.sources,
            "examples": self.examples,
            "sql": self.sql,
            "used_by": self.used_by,
            "used_by_counts": self.used_by_counts,
            **({"translated_by_ai_calls": self.ai_calls} if self.ai_calls else {}),
        }


@dataclass
class Cluster:
    base_asset: str
    name: str
    variants: list[Variant]

    @property
    def usage(self) -> int:
        return sum(v.usage_count for v in self.variants)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "kpi"


def display_name(name: str) -> str:
    return " ".join(w.capitalize() for w in re.split(r"[_\s]+", name) if w)


def candidate_id(base_asset: str, kpi_name: str) -> str:
    return f"{base_asset}:{slug(kpi_name)}"


# --- 1. collect ----------------------------------------------------------------------------------------
def _in_scope_assets(g: Gaia) -> list[str]:
    return [str(r["asset_id"]) for r in g.store.select("gaia_assets") if r.get("in_scope")]


def collect_query_history(
    g: Gaia, assets: list[str], schemas: SchemaCache
) -> tuple[int, list[KPIObservation]]:
    seen: set[tuple[str, str | None, str | None]] = set()
    records: list[QueryRecord] = []
    sens = Sensitivity(g)
    for aid in assets:
        for rec in history(g, AssetRef.parse(aid), sens):
            key = (rec.statement_text, rec.start_time, rec.executed_by)
            if key not in seen:
                seen.add(key)
                records.append(rec)

    def lookup(aid: str) -> dict[str, str] | None:
        s = schemas.get(aid)
        return {c.name: c.data_type for c in s.columns} if s else None

    catalogs = Counter(AssetRef.parse(a).catalog for a in assets)
    default_catalog = catalogs.most_common(1)[0][0] if catalogs else None
    obs = extract_observations(records, lookup, default_catalog=default_catalog)
    wanted = {a.lower() for a in assets}
    return len(records), [o for o in obs if o.base_asset.lower() in wanted]


def collect_metric_views(g: Gaia, assets: list[str], schemas: SchemaCache) -> list[KPIObservation]:
    """Measures already defined in metric views (not GAIA's own) are KPI observations too."""
    out: list[KPIObservation] = []
    wanted = {a.lower(): a for a in assets}
    try:
        views = g.publisher.list_metric_views()
    except Exception:  # a platform without metric views
        return out
    for view in views:
        if view.asset_id.lower().endswith("__gaia_check"):  # GAIA's transient staging view (D-129)
            continue
        text = g.publisher.get_metric_view(view) or ""
        try:
            spec = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            continue
        if GAIA_MARK in str(spec.get("comment") or "").lower():
            continue
        source = wanted.get(str(spec.get("source") or "").lower())
        if not source:
            continue
        schema = schemas.get(source)
        real = {c.name.lower(): c.name for c in schema.columns} if schema else {}
        filters = [str(spec["filter"])] if spec.get("filter") else []
        for m in spec.get("measures") or []:
            expr = str(m.get("expr") or "")
            if not expr or "MEASURE(" in expr.upper():
                continue
            cols = sorted({real[w.lower()] for w in re.findall(r"[A-Za-z_]\w*", expr) if w.lower() in real})
            out.append(
                KPIObservation(
                    name=str(m.get("name")),
                    expression=expr,
                    aggregation=expr.split("(", 1)[0].strip().upper(),
                    base_asset=source,
                    base_columns=cols,
                    filters=filters,
                    statement=f"metric view {view.asset_id}",
                    source="metric_view",
                )
            )
    return out


def collect_bi(
    g: Gaia, assets: list[str], schemas: SchemaCache, gateway: Any, stats: DiscoverStats
) -> dict[str, list[KPIObservation]]:
    """KPIs in BI tools (``g.extras["bi_sources"]``): dashboards' SQL, and Power BI / Tableau measures turned
    into SQL. A formula the rules can't translate goes to the model once; its answer is parsed like any SQL."""
    from gaia.readers.bi import alias_of, measure_records, resolve_asset
    from gaia.readers.formulas import Translated

    sources = g.extras.get("bi_sources") or []

    def lookup(aid: str) -> dict[str, str] | None:
        s = schemas.get(aid)
        return {c.name: c.data_type for c in s.columns} if s else None

    calls: dict[str, str] = {}  # measure name -> the AI call that translated it

    def fallback(m: Any) -> Translated | None:
        cols: list[str] = []
        sent: dict[str, list[str]] = {"tables": [], "columns": []}
        for t in m.tables:
            aid = resolve_asset(t, assets, g.cfg.semantics.bi_table_map)
            sch = schemas.get(aid) if aid else None
            cols += [c.name for c in sch.columns] if sch else []
            if aid and sch:
                sent["tables"].append(aid)
                sent["columns"] += [f"{aid}.{c.name}" for c in sch.columns]
        ctx = {
            "name": m.name,
            "formula": m.formula,
            "language": m.language,
            "tables": m.tables,
            "columns": cols,
        }
        try:
            resp = gateway.complete_json(
                "kpi_formula", render("kpi_formula", ctx, manifest_extra=sent), KPIFormulaResponse
            )
        except (AIFailed, BudgetExceeded) as e:
            stats.errors.append(f"{m.source_ref}: {e}")
            return None
        stats.llm_calls += 1
        call = getattr(gateway, "last_call", None)
        if call is not None and getattr(call, "call_id", None):
            calls[alias_of(str(m.name))] = str(call.call_id)
        if not resp.supported or not resp.sql_expression:
            return None
        return Translated(resp.sql_expression, set(resp.tables), list(resp.filters))

    catalogs = Counter(AssetRef.parse(a).catalog for a in assets)
    default_catalog = catalogs.most_common(1)[0][0] if catalogs else None
    wanted = {a.lower() for a in assets}
    out: dict[str, list[KPIObservation]] = defaultdict(list)
    for source_type, fetch in sources:  # type: ignore[attr-defined]
        calls.clear()
        try:
            records, measures = fetch()
        except Exception as e:  # one unreachable BI tool never stops discovery
            stats.errors.append(f"{source_type}: {e}")
            continue
        more, notes = measure_records(measures, assets, g.cfg.semantics.bi_table_map, fallback=fallback)
        stats.bi_notes += notes
        bi = [
            dataclasses.replace(x, statement_text=mask_sql_literals(x.statement_text))
            for x in [*records, *more]
        ]
        obs = extract_observations(bi, lookup, default_catalog=default_catalog)
        for o in obs:
            o.source = source_type
            o.ai_call_id = calls.get(alias_of(o.name))
        out[source_type] += [o for o in obs if o.base_asset.lower() in wanted]
    for k, v in out.items():
        stats.bi_observations[k] = len(v)
    return dict(out)


def write_observations(
    g: Gaia,
    obs: list[KPIObservation],
    source_type: str,
    *,
    run_id: str | None = None,
    snapshot_id: str | None = None,
) -> int:
    """``gaia_kpi_observations`` is what was seen last: replaced on every run. Each run's rows are also appended to
    ``gaia_kpi_observation_history`` under one snapshot id, so a candidate can name what it was built from."""
    g.store.delete("gaia_kpi_observations", {"source_type": source_type})
    snapshot_id = snapshot_id or items.new_id()
    taken_at = items.now()
    groups: dict[tuple[str, tuple[str, str, tuple[str, ...], str]], list[KPIObservation]] = defaultdict(list)
    for o in obs:
        groups[(o.name.lower(), o.logic_key)].append(o)
    rows = []
    for (name, key), group in groups.items():
        first = group[0]
        times = sorted(t for t in (o.start_time for o in group) if t)
        rows.append(
            {
                "obs_id": hashlib.sha256(json.dumps([source_type, name, key]).encode()).hexdigest()[:24],
                "source_type": source_type,
                "source_ref": mask_sql_literals(first.statement)[:500],
                "raw_name": first.name,
                "raw_expression": first.expression,
                "normalized_json": items.dumps(
                    {
                        "expression": first.expression,
                        "aggregation": first.aggregation,
                        "base_asset": first.base_asset,
                        "time_column": first.time_column,
                    }
                ),
                "base_columns_json": items.dumps(first.base_columns),
                "filters_json": items.dumps(first.filters),
                "grain_json": items.dumps(dict(Counter(gr for o in group for gr in o.grain))),
                "usage_count": len(group),
                "first_seen": times[0] if times else None,
                "last_seen": times[-1] if times else None,
                "snapshot_id": snapshot_id,
                "run_id": run_id,
                "taken_at": taken_at,
                "ai_call_id": next((o.ai_call_id for o in group if o.ai_call_id), None),
            }
        )
    if rows:
        g.store.insert(
            "gaia_kpi_observations", [items.existing(g.store, "gaia_kpi_observations", r) for r in rows]
        )
        obs_history.append_observations(g, rows)
    return len(rows)


# --- 2. group --------------------------------------------------------------------------------------------
def core_tokens(name: str, cfg: Any) -> frozenset[str]:
    syn = {next(iter(tokens(k)), k): next(iter(tokens(v)), v) for k, v in cfg.synonyms.items()}
    mods = {t for m in cfg.modifiers for t in tokens(m)} | set(cfg.modifiers)
    toks = {syn.get(t, t) for t in tokens(name)} - mods
    return frozenset(toks or tokens(name))


_APP_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
MAX_NAMED = 10


def _user_of(o: KPIObservation) -> tuple[str, str] | None:
    """Who or what an observation came from: a person, an app (Databricks names it by its id), a dashboard, a BI
    report or a metric view."""
    if o.source == "metric_view":
        return "metric_view", o.statement.removeprefix("metric view ")
    name = str(o.executed_by or "").strip()
    if not name:
        return None
    if o.source == "query_history":
        return ("app" if _APP_ID.fullmatch(name) else "person"), name
    if o.source == "dashboard":
        return "dashboard", name.removeprefix("dashboard:")
    return "report", name.split(":", 1)[-1]


def used_by(obs: list[KPIObservation]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    uses = Counter(u for o in obs if (u := _user_of(o)))
    named = [{"kind": k, "name": n, "uses": c} for (k, n), c in uses.most_common(MAX_NAMED)]
    return named, dict(Counter(k for k, _ in uses))


def group_observations(g: Gaia, obs: list[KPIObservation], gateway: Any = None) -> list[Cluster]:
    cfg = g.cfg.semantics
    names = sorted({(o.base_asset, o.name.lower(), o.aggregation) for o in obs})
    cores = {n: core_tokens(n[1], cfg) for n in names}
    vecs: dict[tuple[str, str, str], list[float]] = {}
    if gateway is not None and names:
        try:
            texts = [n[1].replace("_", " ") for n in names]
            embedded = embed_logged(
                gateway, texts, purpose="kpi_grouping", manifest={"kpi_names": len(texts)}
            )
            for n, v in zip(names, embedded, strict=True):
                vecs[n] = v
        except Exception:
            vecs = {}
    parent = {n: n for n in names}

    def find(n: tuple[str, str, str]) -> tuple[str, str, str]:
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if a[0] != b[0]:
                continue
            same = cores[a] == cores[b]
            close = a[2] == b[2] and dice(set(cores[a]), set(cores[b])) >= 0.5
            near = (
                a[2] == b[2] and a in vecs and b in vecs and cosine(vecs[a], vecs[b]) >= cfg.embedding_merge
            )
            if same or close or near:
                parent[find(a)] = find(b)

    members: dict[tuple[str, str, str], list[KPIObservation]] = defaultdict(list)
    for o in obs:
        members[find((o.base_asset, o.name.lower(), o.aggregation))].append(o)

    clusters: list[Cluster] = []
    for group in members.values():
        by_logic: dict[tuple[str, str, tuple[str, ...], str], list[KPIObservation]] = defaultdict(list)
        for o in group:
            by_logic[o.logic_key].append(o)
        ranked = sorted(by_logic.values(), key=lambda v: (-len(v), v[0].expression))
        variants = []
        for i, vo in enumerate(ranked, 1):
            first = vo[0]
            named, kinds = used_by(vo)
            variants.append(
                Variant(
                    variant_id=f"v{i}",
                    base_asset=first.base_asset,
                    expression=first.expression,
                    filters=list(first.filters),
                    time_column=first.time_column,
                    usage_count=len(vo),
                    names=dict(Counter(o.name for o in vo).most_common()),
                    grain=dict(Counter(gr for o in vo for gr in o.grain).most_common()),
                    users=kinds.get("person", 0),
                    sources=dict(Counter(o.source for o in vo)),
                    examples=list(dict.fromkeys(o.statement for o in vo))[:2],
                    ai_calls=sorted({o.ai_call_id for o in vo if o.ai_call_id}),
                    used_by=named,
                    used_by_counts=kinds,
                )
            )
        # the KPI's name: the most used name whose words are just the core (revenue over net_revenue)
        core_counts: Counter[frozenset[str]] = Counter()
        for o in group:
            core_counts[core_tokens(o.name, cfg)] += 1
        core = core_counts.most_common(1)[0][0]
        name_counts = Counter(o.name.lower() for o in group)
        plain = [n for n, _ in name_counts.most_common() if tokens(n) == set(core)]
        name = plain[0] if plain else name_counts.most_common(1)[0][0]
        clusters.append(Cluster(group[0].base_asset, display_name(name), variants))
    return sorted(clusters, key=lambda c: (-c.usage, c.name))


# --- 3. explain ------------------------------------------------------------------------------------------
def _meanings(g: Gaia, asset: str) -> dict[str, Row]:
    rows = [
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        if r["status"] not in (Status.REJECTED.value, Status.AI_FAILED.value, Status.PENDING_AI.value)
    ]
    return {str(r["column_name"]).lower(): r for r in rows}


# kept with a version and never sent to the model: people's names say nothing about the KPI
_NOT_SENT = frozenset({"translated_by_ai_calls", "used_by", "used_by_counts"})


def model_context(g: Gaia, c: Cluster) -> dict[str, Any]:
    meanings = _meanings(g, c.base_asset)
    used: set[str] = set()
    for v in c.variants:
        text = " ".join([v.expression, *v.filters, v.time_column or "", *v.grain])
        used |= {w.lower() for w in re.findall(r"[A-Za-z_]\w*", text)}
    columns = {
        str(m["column_name"]): {
            "business_name": m["business_name"],
            "description": m["description"],
            "semantic_type": m["semantic_type"],
            "status": m["status"],
        }
        for k, m in meanings.items()
        if k in used
    }
    return {
        "kpi_name": c.name,
        "source_asset": c.base_asset,
        "columns": columns,
        "variants": [
            {
                **{k: x for k, x in v.as_dict().items() if k not in _NOT_SENT},
                "examples": [mask_sql_literals(e)[:300] for e in v.examples],
            }
            for v in c.variants
        ],
    }


def _owner(g: Gaia, asset: str) -> str:
    return reviewer_for(g, asset)


def _variants_hash(variants: list[dict[str, Any]]) -> str:
    logic = sorted((v["expression"], tuple(v["filters"]), v.get("time_column") or "") for v in variants)
    return hashlib.sha256(json.dumps(logic).encode()).hexdigest()


def write_candidate(
    g: Gaia,
    c: Cluster,
    resp: KPIDifferencesResponse | None,
    status: Status,
    stats: DiscoverStats,
) -> Row | None:
    cid = candidate_id(c.base_asset, c.name)
    variants = [v.as_dict() for v in c.variants]
    current = items.get_current(g.store, "kpi_candidate", cid)
    if current is not None:
        same_logic = _variants_hash(items.loads(current["variants_json"], [])) == _variants_hash(variants)
        if (
            current["status"] in (Status.APPROVED.value, Status.PUBLISHED.value, Status.REJECTED.value)
            and same_logic
        ):
            stats.kept += 1
            return current
    total = c.usage
    evidence = [
        f"{total} uses across {len(c.variants)} version{'' if len(c.variants) == 1 else 's'} on {AssetRef.parse(c.base_asset).table}",
        "usage by version: " + ", ".join(f"{v.variant_id} {v.usage_count}" for v in c.variants),
    ]
    row: Row = {
        "candidate_id": cid,
        "kpi_name": c.name,
        "source_asset": c.base_asset,
        "variants_json": items.dumps(variants),
        "diff_summary": None,
        "proposed_definition": None,
        "proposed_sql": None,
        "proposed_dimensions_json": items.dumps([]),
        "recommended_variant": c.variants[0].variant_id,
        "status": status.value,
        "confidence": 0.0,
        "evidence_json": items.dumps(evidence),
        "rationale": None,
        "proposed_by": f"ai:{versioned(PURPOSE)}",
        "proposed_at": items.now(),
        "assigned_role": Role.OWNER.value,
        "assigned_to": _owner(g, c.base_asset),
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    if resp is not None:
        ids = {v.variant_id for v in c.variants}
        rec = resp.recommended_variant if resp.recommended_variant in ids else c.variants[0].variant_id
        rec_variant = next(v for v in c.variants if v.variant_id == rec)
        sql, conf = resp.proposed_sql, resp.confidence
        try:
            sql = check_measure(g, c.base_asset, sql)
        except SQLCheckError as e:
            stats.invalid_sql += 1
            evidence.append(f"the model's SQL didn't run ({e}); showing {rec}'s logic instead")
            sql, conf = rec_variant.sql, min(conf, 0.5)
        if current is not None and current["status"] in (Status.APPROVED.value, Status.PUBLISHED.value):
            evidence.append("new versions appeared since this KPI was certified")
        row.update(
            diff_summary=resp.diff_summary,
            proposed_definition=resp.proposed_definition,
            proposed_sql=sql,
            proposed_dimensions_json=items.dumps(resp.proposed_dimensions),
            recommended_variant=rec,
            confidence=conf,
            rationale=resp.rationale,
            evidence_json=items.dumps(evidence),
        )
    # KPI definitions always go to a business owner (11.3 step 5)
    with items.decision_stands(f"KPI {c.name}"):
        return items.add_version(
            g.store,
            "kpi_candidate",
            current,
            row,
            actor=f"ai:{PURPOSE}",
            actor_type=ActorType.AI,
            action="propose",
        )
    return items.get_current(g.store, "kpi_candidate", str(row["candidate_id"])) or row


def discover(g: Gaia, *, run_id: str | None = None) -> DiscoverStats:
    stats = DiscoverStats()
    assets = _in_scope_assets(g)
    schemas = SchemaCache(g)
    stats.statements, qh = collect_query_history(g, assets, schemas)
    mv = collect_metric_views(g, assets, schemas)
    snap = items.new_id()
    stats.observations = write_observations(g, qh, "query_history", run_id=run_id, snapshot_id=snap)
    stats.metric_view_measures = write_observations(g, mv, "metric_view", run_id=run_id, snapshot_id=snap)
    gateway = g.gateway(run_id=run_id, module="semantics")
    bi = collect_bi(g, assets, schemas, gateway, stats)
    for source_type, obs in bi.items():
        write_observations(g, obs, source_type, run_id=run_id, snapshot_id=snap)
    clusters = group_observations(g, qh + mv + [o for obs in bi.values() for o in obs], gateway)
    budget_out = False
    for c in clusters:
        if c.usage < g.cfg.semantics.min_usage:
            stats.below_min_usage.append(f"{c.name} ({c.base_asset}, {c.usage})")
            continue
        stats.candidates += 1
        if budget_out:
            write_candidate(g, c, None, Status.PENDING_AI, stats)
            stats.pending_ai += 1
            continue
        try:
            evidence: dict[str, Any] = {
                "kpi_observations": {"snapshot_id": snap, "variants": len(c.variants), "usage": c.usage}
            }
            if translated := sorted({x for v in c.variants for x in v.ai_calls}):
                evidence["translated_by_ai_calls"] = translated  # BI measures the model turned into SQL
            ctx = model_context(g, c)
            evidence |= {
                "tables": [c.base_asset],
                "columns": [f"{c.base_asset}.{col}" for col in ctx["columns"]],
            }
            resp = gateway.complete_json(
                PURPOSE, render(PURPOSE, ctx, manifest_extra=evidence), KPIDifferencesResponse
            )
            stats.llm_calls += 1
            with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):
                write_candidate(g, c, resp, Status.NEEDS_OWNER, stats)
        except BudgetExceeded:
            budget_out = True
            write_candidate(g, c, None, Status.PENDING_AI, stats)
            stats.pending_ai += 1
        except AIFailed as e:
            stats.llm_calls += 1
            stats.ai_failed += 1
            stats.errors.append(f"{c.name}: {e}")
            write_candidate(g, c, None, Status.AI_FAILED, stats)
    return stats
