"""Gaia repairs generated code that fails its checks before a person sees it (D-165).

The code comes from approved mappings, so the repair changes those: the columns behind a failed check go to the
model with what was measured, each answer is put in the code (nothing is stored), and every check runs again. A
repair that passes more checks and breaks none becomes new mapping versions for approval; the code is then
generated again from them. An answer that would only hide the problem (cut a value short, round it, fill in a
made-up default) is refused, because that is a business choice."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, get_args

import sqlglot
from sqlglot import exp

from gaia.domain import ai_lineage
from gaia.domain.contracts import MappingDecisionV2, MappingsResponseV2, TransformType
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import business_rules, items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.mapping import refdata
from gaia.services.mapping.candidates import SourceColumn, load_sources
from gaia.services.mapping.joins import current_joins
from gaia.services.mapping.project import Project
from gaia.services.mapping.reads import canonical

if TYPE_CHECKING:
    from gaia.services.mapping.codegen import CodegenStats, Plan

log = logging.getLogger(__name__)
PURPOSE = "code_fix"
MAX_ROUNDS = 3
MADE_UP = "it fills in a made-up value"
MAX_CONFIDENCE = 0.85  # it replaces something a person approved: never in "approve all confident"
_LOSSY = (exp.Left, exp.Right, exp.Substring, exp.Round, exp.Floor, exp.Ceil, exp.Trunc)
_LOSSY_NAMES = {"BROUND", "TRUNCATE", "OVERLAY", "TRY_TO_NUMBER"}


@dataclass
class _Unit:
    """One branch of the target (the whole project when it isn't a union)."""

    project: Project
    driving: str
    sources: list[SourceColumn]
    joins: list[dict[str, Any]]


@dataclass
class _Broken:
    unit: _Unit
    mapping: dict[str, Any]
    problems: list[str]
    tried: list[dict[str, str]]

    @property
    def column(self) -> str:
        return str(self.mapping["target_column"])


def problems(report: dict[str, Any], keys: list[str]) -> dict[str, list[str]]:
    """Target column (lower case) -> what its failed checks measured, in words."""
    out: dict[str, list[str]] = {}
    checks = report.get("checks") or {}

    def add(col: str, text: str) -> None:
        out.setdefault(col.lower(), []).append(text)

    for col, n in ((checks.get("required_not_null") or {}).get("nulls") or {}).items():
        add(col, f"required, but NULL in {n:,} rows")
    fit = checks.get("values_fit") or {}
    for col, n in (fit.get("truncated") or {}).items():
        add(col, f"{n:,} values are longer than the target type allows")
    for col, n in (fit.get("precision_lost") or {}).items():
        add(col, f"{n:,} values don't fit the target's precision")
    for col, t in ((checks.get("types") or {}).get("mismatches") or {}).items():
        add(col, f"is {t['got']}, not {t['expected']}")
    unique = checks.get("business_key_unique") or {}
    if unique and not unique.get("ok"):
        for k in keys:
            add(
                k,
                f"the business key repeats: {unique['distinct_keys']:,} different keys in {unique['rows']:,} rows",
            )
    rows = checks.get("row_count") or {}
    if rows and not rows.get("ok") and rows["target_rows"] < rows["driving_rows"]:
        for k in keys:
            add(
                k,
                f"rows without a business key are left out: {rows['target_rows']:,} of {rows['driving_rows']:,} "
                "source rows reach the target",
            )
    return out


def failing(report: dict[str, Any]) -> set[str]:
    return {k for k, v in (report.get("checks") or {}).items() if not v.get("ok")}


def _defaults(tree: exp.Expr) -> set[str]:
    """Constants an expression can return in place of a value: COALESCE/NVL fallbacks, CASE and IF results."""
    out: list[Any] = []
    for n in tree.walk():
        if isinstance(n, exp.Coalesce):
            out += list(n.expressions)
        elif isinstance(n, exp.Case):
            out += [n.args.get("default"), *(i.args.get("true") for i in n.args.get("ifs") or [])]
        elif isinstance(n, exp.If | exp.Nvl2):
            out += [n.args.get("true"), n.args.get("false")]
    return {
        x.sql(dialect="spark")
        for x in out
        if x is not None and not isinstance(x, exp.Null) and not list(x.find_all(exp.Column))
    }


def _lossy(tree: exp.Expr) -> set[str]:
    names = {type(n).__name__ for n in tree.find_all(*_LOSSY)}
    return names | {
        str(n.name).upper() for n in tree.find_all(exp.Anonymous) if str(n.name).upper() in _LOSSY_NAMES
    }


def hides(old: str, new: str) -> str | None:
    """Why the new expression only hides the problem, or None."""
    try:
        a, b = sqlglot.parse_one(old, read="spark"), sqlglot.parse_one(new, read="spark")
    except sqlglot.errors.SqlglotError as e:
        return f"doesn't parse: {str(e).splitlines()[0]}"
    if not list(b.find_all(exp.Column)):
        return "it doesn't read any source column"
    if _lossy(b) - _lossy(a):
        return "it cuts or rounds the values, which loses data; that is the owner's choice"
    if _defaults(b) - _defaults(a):
        return f"{MADE_UP}; that is the owner's choice"
    if set(business_rules.refs(old)) - set(business_rules.refs(new)):
        return "it drops an approved business rule"
    if set(refdata.refs(old)) != set(refdata.refs(new)):
        return "it changes which code table is used"
    return None


def _units(g: Gaia, project: Project, plan: Plan) -> list[_Unit]:
    from gaia.services.mapping.union import union_branches

    if plan.branch_plans:
        pairs = [(b, p.driving) for b, p in zip(union_branches(g, project), plan.branch_plans, strict=True)]
    else:
        pairs = [(project, plan.driving)]
    return [
        _Unit(p, drv, load_sources(g, p), [j for j in current_joins(g, p) if j["status"] in APPROVED])
        for p, drv in pairs
    ]


def _broken(g: Gaia, units: list[_Unit], found: dict[str, list[str]]) -> dict[str, _Broken]:
    from gaia.services.mapping.codegen import _branch_rows

    out: dict[str, _Broken] = {}
    for u in units:
        for m in _branch_rows(g, "gaia_mappings", u.project):
            col = str(m["target_column"]).lower()
            if col in found and m["status"] in APPROVED and m.get("transform_expr"):
                expr = str(m["transform_expr"])
                tried = [{"transform_expr": expr, "error": "; ".join(found[col])}]
                tried += _rejected(g, str(m["mapping_id"]))
                out[str(m["mapping_id"])] = _Broken(u, m, found[col], tried)
    return out


def _rejected(g: Gaia, mapping_id: str) -> list[dict[str, str]]:
    """Changes a person already turned down, so they aren't proposed again."""
    return [
        {
            "transform_expr": str(h["transform_expr"]),
            "error": f"a reviewer rejected it: {h.get('review_note') or 'no reason given'}",
        }
        for h in items.history(g.store, "mapping", mapping_id)
        if h["status"] == Status.REJECTED.value and f":{PURPOSE}." in str(h.get("proposed_by") or "")
    ]


def _context(project: Project, todo: dict[str, _Broken]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Column names, types and meanings only: no values from the data."""
    units = list({id(b.unit): b.unit for b in todo.values()}.values())
    targets = {c.name.lower(): c for c in project.model.columns}
    cols: list[dict[str, Any]] = []
    for u in units:
        near = {".".join(str(r).split(".")[:3]) for b in todo.values() for r in _refs(b.mapping)} | {
            u.driving
        }
        for s in u.sources:
            if s.asset_id not in near:
                continue
            m, p = s.meaning or {}, s.profile
            cols.append(
                {
                    "ref": s.ref,
                    "alias_ref": s.alias_ref,
                    "data_type": s.data_type,
                    "business_name": m.get("business_name"),
                    "description": m.get("description"),
                    "null_pct": p.null_pct if p else None,
                }
            )
    failed = []
    for mid, b in todo.items():
        t = targets[b.column.lower()]
        failed.append(
            {
                "target_column": mid,
                "name": t.name,
                "data_type": t.type,
                "max_length": t.max_length,
                "description": t.description,
                "required": t.required,
                "business_key": t.business_key,
                "source_refs": _refs(b.mapping),
                "transform_type": b.mapping["transform_type"],
                "tried": b.tried,
            }
        )
    ctx = {
        "target_entity": project.entity,
        "description": project.model.description,
        "transform_types": list(get_args(TransformType)),
        "source_columns": cols,
        "failed": failed,
    }
    sent = {
        "tables": sorted({".".join(str(c["ref"]).split(".")[:3]) for c in cols}),
        "columns": [c["ref"] for c in cols],
    }
    return ctx, sent


def _refs(mapping: dict[str, Any]) -> list[str]:
    return [str(r) for r in items.loads(mapping.get("source_refs_json"), []) or []]


def _try(g: Gaia, b: _Broken, d: MappingDecisionV2) -> tuple[dict[str, Any] | None, str | None]:
    """The fields the answer would change on the mapping, or why it can't be used."""
    from gaia.services.mapping.propose import settled, validate_sample

    expr = d.transform_expr or ""
    refs, unknown = canonical(d.source_refs, {s.ref for s in b.unit.sources})
    d = d.model_copy(update={"source_refs": refs}) if not unknown else d
    if unknown or not d.source_refs:
        return None, f"unknown source columns {unknown}"
    if reason := hides(str(b.mapping["transform_expr"]), expr):
        return None, reason
    target = next(c for c in b.unit.project.model.columns if c.name.lower() == b.column.lower())
    u = b.unit
    val = validate_sample(g, u.project, u.driving, u.joins, u.sources, target, expr)
    if not val.get("compiled"):
        return None, str(val.get("error") or "it doesn't run")
    if str(val.get("expr") or expr) in {t["transform_expr"] for t in b.tried if "rejected it" in t["error"]}:
        return None, "a reviewer already rejected this expression"
    d = settled(d, val, u.sources)
    if off := val.get("not_read"):
        return None, f"it names {off['named']} as its source and reads {off['read']}"
    return {
        "transform_expr": val.get("expr") or expr,
        "transform_type": d.transform_type,
        "source_refs_json": items.dumps(d.source_refs),
        "sample_null_rate": val.get("null_rate"),
        "sample_type_ok": val.get("type_ok"),
        "validation_json": items.dumps({**val, "blocker": False}),
    }, None


def repair_code(
    g: Gaia, gateway: Gateway, project: Project, plan: Plan, report: dict[str, Any], stats: CodegenStats
) -> dict[str, Any]:
    """Try to make the failed checks pass. ``changed`` names the target columns that got a new mapping to
    approve; otherwise ``tried`` and ``question`` say what a person has to decide."""
    from gaia.services.mapping.codegen import build_plan, validate

    before = failing(report)
    todo = _broken(g, _units(g, project, plan), problems(report, plan.business_keys))
    from gaia.services.mapping import keygap

    if any("key" in x.lower() for x in before) and keygap.waiting_gap(g, project):
        return {}  # the key misses a column: that is offered as a button, and no expression can put it right
    if not todo:  # nothing a column expression can change (say, the target table is missing a column)
        return {}
    best: tuple[set[str], dict[str, dict[str, Any]], dict[str, MappingDecisionV2], Any] | None = None
    question: str | None = None
    for _ in range(MAX_ROUNDS):
        ctx, sent = _context(project, todo)
        try:
            resp = gateway.complete_json(
                PURPOSE, render(PURPOSE, ctx, manifest_extra=sent), MappingsResponseV2
            )
        except (AIFailed, BudgetExceeded) as e:
            log.info("code repair stopped: %s", scrub_error(str(e)))
            break
        stats.llm_calls += 1
        answers = {d.target_column: d for d in resp.mappings}
        overrides: dict[str, dict[str, Any]] = {}
        used: dict[str, MappingDecisionV2] = {}
        for mid, b in todo.items():
            d = answers.get(mid)
            if d is None:
                continue
            if d.transform_type == "unmapped":
                question = question or d.question_for_owner or d.rationale
                continue
            fields, error = _try(g, b, d)
            if fields is None:
                b.tried.append({"transform_expr": d.transform_expr or "", "error": str(error)})
            elif fields["transform_expr"] != b.mapping["transform_expr"]:
                overrides[mid], used[mid] = fields, d
        if not overrides:
            if not any(d.transform_type != "unmapped" for d in answers.values()):
                break  # it asks the owner: more rounds won't help
            continue
        new = build_plan(g, project, overrides)
        if isinstance(new, list):
            for mid, f in overrides.items():
                todo[mid].tried.append({"transform_expr": f["transform_expr"], "error": "; ".join(new)[:300]})
            continue
        after_report = validate(g, new)
        after = failing(after_report)
        if after < before and (best is None or len(after) < len(best[0])):
            best = (after, overrides, used, getattr(gateway, "last_call", None))
        if not after:
            break
        still = problems(after_report, new.business_keys)
        for mid, f in overrides.items():
            left = still.get(todo[mid].column.lower())
            todo[mid].tried.append(
                {
                    "transform_expr": f["transform_expr"],
                    "error": "; ".join(left)
                    if left
                    else f"other checks still fail: {', '.join(sorted(after))}",
                }
            )
    if best is None:
        n = sum(len(b.tried) - 1 for b in todo.values())
        filled = next((t for b in todo.values() for t in b.tried if MADE_UP in t["error"]), None)
        if filled and not question:
            question = (
                "The only fix it found puts a fixed value where the data is blank: "
                f"{filled['transform_expr']}. If that is right, change the mapping to it under Review mappings."
            )
        return {
            "tried": {b.column: b.tried for b in todo.values()},
            "question": question
            or (f"Gaia tried {n} other expressions and none passed every check." if n else None),
        }
    after, overrides, used, call = best
    by = f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}"
    changed = []
    with ai_lineage.drafted_by(call):
        for mid, fields in overrides.items():
            b = todo[mid]
            _propose(g, b, fields, used[mid], by, sorted(before - after))
            changed.append(b.column)
    stats.repaired += [f"{project.name}.{c}" for c in changed]
    return {"changed": sorted(set(changed)), "still_failing": sorted(after)}


CHECK_WORDS = {
    "required_not_null": "required columns filled",
    "values_fit": "values fit the target type",
    "types": "column types",
    "business_key_unique": "one row per business key",
    "row_count": "row count",
    "reconciliation": "totals match the source",
    "quality_rules": "data quality rules",
    "existing_table": "matches the existing table",
}


def _propose(
    g: Gaia, b: _Broken, fields: dict[str, Any], d: MappingDecisionV2, by: str, fixed: list[str]
) -> None:
    """A new version of an approved mapping, waiting for approval."""
    cur = b.mapping
    row = {
        **cur,
        **fields,
        "question_for_owner": None,
        "status": Status.PROPOSED.value,
        "confidence": round(min(d.confidence, MAX_CONFIDENCE), 3),
        "evidence_json": items.dumps(
            [
                f"The generated code failed a check: {b.problems[0]}",
                f"Was: {cur['transform_expr']}",
                "With this change these checks pass: " + ", ".join(CHECK_WORDS.get(c, c) for c in fixed),
            ]
        ),
        "rationale": d.rationale,
        "proposed_by": by,
        "proposed_at": items.now(),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    items.add_version(g.store, "mapping", cur, row, actor=by, actor_type=ActorType.AI, action="propose:ai")
