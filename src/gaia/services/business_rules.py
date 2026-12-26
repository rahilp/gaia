"""Business rules library (spec 10.9, D-076).

A rule is a plain-English statement (approved by the business owner) plus SQL (approved by an engineer).
Mappings, row filters, precedence rules, reference tables, KPIs and quality checks use it by reference
(``RULE('<rule_id>')`` in their SQL) and pin the rule version they were approved with in
``gaia_rule_usage``. When a new version of a rule is fully approved, every use is put back in review; code
that expands the rule only changes once that use is approved again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain.business_rules import BusinessRule, expand
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.review import Actor, OnBehalf
from gaia.services import items

RULE_REF = re.compile(r"RULE\(\s*'([^']+)'\s*\)", re.IGNORECASE)
APPROVED = (Status.APPROVED.value, Status.PUBLISHED.value)
SERVICE = "gaia:business-rules"

# consumer type -> (item type, module, label)
CONSUMERS: dict[str, tuple[str, str, str]] = {
    "mapping": ("mapping", "mapping", "Column mapping"),
    "map_filter": ("map_filter", "mapping", "Row filter"),
    "map_precedence": ("map_precedence", "mapping", "Precedence rule"),
    "map_aggregation": ("map_aggregation", "mapping", "Aggregation"),
    "ref_table": ("ref_table", "mapping", "Reference table"),
    "kpi": ("kpi", "semantics", "KPI"),
    "dq_rule": ("dq_rule", "quality", "Quality check"),
}


class RuleNotUsable(ValueError):
    """The rule isn't approved, or its SQL can't be expanded here."""


def refs(sql: str | None) -> list[str]:
    return list(dict.fromkeys(RULE_REF.findall(sql or "")))


def _model(row: Row) -> BusinessRule:
    return BusinessRule(
        name=str(row["name"]),
        statement=str(row.get("statement") or ""),
        rule_type=row["rule_type"],
        expression_sql=row.get("expression_sql"),
        inputs=items.loads(row.get("inputs_json"), []),
        owner=row.get("owner"),
        origin=row.get("origin") or "typed",
        origin_ref=row.get("origin_ref"),
    )


def rule_id_for(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or items.new_id()


def rule_asset(rule: BusinessRule) -> str | None:
    """The table a rule is about: the table of its first input column."""
    col = next((i.column for i in rule.inputs if i.column), None)
    return ".".join(col.split(".")[:3]) if col and col.count(".") >= 3 else None


# --- proposing and approving ---------------------------------------------------------------------------
def propose_rule(
    store: StateStore,
    rule: BusinessRule,
    *,
    actor: str,
    actor_type: ActorType | str = ActorType.USER,
    asset_id: str | None = None,
    confidence: float = 0.8,
    evidence: list[str] | None = None,
    rationale: str | None = None,
    rule_id: str | None = None,
    assigned_to: str | None = None,
) -> Row:
    """A new rule (or a new version of one that isn't approved yet), waiting for both approvals.
    ``assigned_to`` names the owner who reviews it; set on the first version, not patched in after (D-136)."""
    problems = rule.problems()
    if problems:
        raise ValueError("; ".join(problems))
    rid = rule_id or rule_id_for(rule.name)
    cur = items.get_current(store, "business_rule", rid)
    if cur is not None and cur["status"] in APPROVED:
        raise ValueError(f"rule {rule.name} already exists; change it instead")
    if asset_id is None:
        asset_id = rule_asset(rule)
    row = {
        "rule_id": rid,
        "name": rule.name,
        "statement": rule.statement,
        "rule_type": rule.rule_type,
        "expression_sql": rule.expression_sql,
        "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
        "asset_id": asset_id,
        "owner": rule.owner,
        "effective_from": None,
        "effective_to": None,
        "origin": rule.origin,
        "origin_ref": rule.origin_ref,
        **_fresh_review(store, assigned_to or rule.owner, asset_id),
        "confidence": confidence,
        "evidence_json": items.dumps(evidence or [f"origin: {rule.origin.replace('_', ' ')}"]),
        "rationale": rationale or rule.statement,
        "proposed_by": f"user:{actor}" if ActorType(actor_type) == ActorType.USER else actor,
        "proposed_at": items.now(),
    }
    return items.add_version(
        store, "business_rule", cur, row, actor=actor, actor_type=actor_type, action="propose"
    )


def _fresh_review(store: StateStore, owner: str | None, asset_id: str | None) -> Row:
    """Both halves open; the business owner goes first (the statement), then an engineer (the SQL)."""
    return {
        "statement_approved_by": None,
        "statement_approved_at": None,
        "sql_approved_by": None,
        "sql_approved_at": None,
        "status": Status.NEEDS_OWNER.value,
        "assigned_role": Role.OWNER.value,
        "assigned_to": owner,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }


fresh_review = _fresh_review


def pending_half(row: Row) -> str | None:
    """``statement``, ``sql`` or None when both are approved."""
    if not row.get("statement_approved_by"):
        return "statement"
    if not row.get("sql_approved_by") and row.get("rule_type") != "precedence":
        return "sql"
    return None


def _statement_acting_for(store: StateStore, row: Row) -> str | None:
    """Whom the standing statement approval was given for (on-behalf), from its latest audit row. An edit of only
    the SQL keeps the approval in a new version, so the version isn't compared."""
    if not row.get("statement_approved_by"):
        return None
    best: Row | None = None
    for r in store.select("gaia_audit_log", {"entity_type": "business_rule", "entity_id": row["rule_id"]}):
        if r.get("approval_kind") != "rule_statement":
            continue
        if best is None or str(r.get("event_at")) > str(best.get("event_at")):
            best = r
    return str(best["acting_for"]) if best and best.get("acting_for") else None


def approve_half(
    store: StateStore,
    row: Row,
    actor: str | Actor,
    roles: set[Role],
    note: str | None,
    *,
    on_behalf: OnBehalf | None = None,
    alone: bool = False,
) -> Row:
    """One approval: the owner's for the statement, then an engineer's for the SQL. Admins can give either,
    but never both for one rule (D-134 amends D-078); an admin giving the statement without the owner role is a
    flagged override. Returns the updated row; its status is ``approved`` once both halves are in."""
    from gaia.services import access, separation

    who_acts = actor if isinstance(actor, Actor) else Actor(name=str(actor))
    actor = who_acts.name
    half = pending_half(row)
    if half is None:
        raise ValueError("both halves of this rule are already approved")
    if not _gives(half, roles):
        who = "the business owner (or a steward)" if half == "statement" else "an engineer"
        raise access.deny(
            store,
            who_acts,
            action=f"approve_rule_{half}",
            required=who,
            message=f"the {half} of this rule needs {who} to approve it",
            entity_type="business_rule",
            entity_id=str(row.get("rule_id") or ""),
        )
    flags: tuple[str, ...] = ()
    if half == "sql":
        flags = separation.second_person(
            store,
            who_acts,
            {row.get("statement_approved_by"), _statement_acting_for(store, row)},
            action="approve_rule_sql_same_person",
            entity_type="business_rule",
            entity_id=str(row.get("rule_id") or ""),
            what="this business rule (its statement)",
            alone=alone,
        )
    approval = separation.override_for(
        f"rule_{half}", roles, Role.OWNER if half == "statement" else Role.ENGINEER, row, on_behalf, flags
    )
    stamp = {f"{half}_approved_by": actor, f"{half}_approved_at": items.now()}
    done = pending_half({**row, **stamp}) is None
    extra: Row = {**stamp, "review_note": note}
    if done:
        extra.update(reviewer=actor, reviewed_at=items.now())
        return items.set_status(
            store, "business_rule", row, Status.APPROVED, actor=actor, extra=extra, approval=approval
        )
    extra.update(assigned_role=Role.ENGINEER.value, assigned_to=None)
    return items.set_status(
        store, "business_rule", row, Status.PROPOSED, actor=actor, extra=extra, check=False, approval=approval
    )


def _gives(half: str | None, roles: set[Role]) -> bool:
    return bool(roles & {Role.ADMIN, Role.OWNER if half == "statement" else Role.ENGINEER})


def edit_waiting(
    store: StateStore,
    row: Row,
    edits: Row,
    actor: Actor,
    roles: set[Role],
    note: str | None,
    *,
    on_behalf: OnBehalf | None = None,
    alone: bool = False,
) -> Row:
    """Edit a rule that still waits, and approve what the person was asked to approve, as they changed it. New
    words need the statement's approval again; a change to only the SQL keeps the one it has."""
    from gaia.services import separation

    looked = "expression_sql" in edits
    edits = {k: v for k, v in edits.items() if v != row.get(k)}
    if not edits:
        raise ValueError("Nothing changed.")
    half = pending_half(row)
    if not _gives(half, roles):  # refuses, and records it
        return approve_half(store, row, actor, roles, note, on_behalf=on_behalf, alone=alone)
    new = {**row, **edits}
    if problems := _model(new).problems():
        raise ValueError("; ".join(problems))
    if half == "sql" and set(edits) == {"expression_sql"}:
        separation.second_person(  # before anything is saved; approve_half records the exception
            store,
            actor,
            {row.get("statement_approved_by"), _statement_acting_for(store, row)},
            action="approve_rule_sql_same_person",
            entity_type="business_rule",
            entity_id=str(row.get("rule_id") or ""),
            what="this business rule (its statement)",
            alone=alone,
        )
    else:
        new.update(_fresh_review(store, row.get("owner"), row.get("asset_id")))
    new.update(
        proposed_by=f"user:{actor.name}",
        proposed_at=items.now(),
        review_note=note,
        evidence_json=items.dumps(_changed(row, edits, actor.name, looked)),
        rationale=None if "statement" in edits else row.get("rationale"),
    )
    row = items.add_version(
        store, "business_rule", row, new, actor=actor.name, actor_type=ActorType.USER, action="change"
    )
    if not _gives(pending_half(row), roles):  # an engineer changed the words: the business owner goes first
        return row
    return approve_half(store, row, actor, roles, note, on_behalf=on_behalf, alone=alone)


def change_rule(store: StateStore, rule_id: str, edits: Row, actor: str, note: str | None = None) -> Row:
    """A new version of an approved rule: both approvals start over; uses are re-reviewed after it's approved."""
    row = items.get_current(store, "business_rule", rule_id)
    if row is None:
        raise KeyError(f"no business rule {rule_id}")
    if row["status"] not in APPROVED:
        raise ValueError("Only an approved rule can be changed. Review this one instead.")
    looked = "expression_sql" in edits
    edits = {k: v for k, v in edits.items() if v != row.get(k)}
    if not edits:
        raise ValueError("Nothing changed.")
    new = {**row, **edits}
    problems = _model(new).problems()
    if problems:
        raise ValueError("; ".join(problems))
    new.update(_fresh_review(store, row.get("owner"), row.get("asset_id")))
    new.update(
        proposed_by=f"user:{actor}",
        proposed_at=items.now(),
        review_note=note,
        evidence_json=items.dumps(_changed({**row, "evidence_json": "[]"}, edits, actor, looked)),
        rationale=None if "statement" in edits else row.get("rationale"),
    )
    return items.add_version(
        store, "business_rule", row, new, actor=actor, actor_type=ActorType.USER, action="change"
    )


def take_formula(store: StateStore, row: Row, better: Row, actor: str, why: str) -> Row:
    """A waiting rule with the formula Gaia recommended, chosen by a person. Its words didn't change, so an approval
    of them stays; the formula still has to be approved."""
    if row["status"] not in items.WAITING:
        raise ValueError("Someone decided this rule meanwhile. Open it again.")
    new = {**row, **{k: better[k] for k in ("expression_sql", "inputs_json")}}
    if problems := _model(new).problems():
        raise ValueError("; ".join(problems))
    old = [str(x) for x in items.loads(row.get("evidence_json"), []) or []]
    new["evidence_json"] = items.dumps(
        list(dict.fromkeys([why, *old, f"{_WAS['expression_sql']}: {row['expression_sql']}"]))[:8]
    )
    return items.add_version(
        store, "business_rule", row, new, actor=actor, actor_type=ActorType.USER, action="change"
    )


SQL_BEHIND = "The words changed and the SQL didn't, so they may no longer say the same. Compare them before you approve the SQL"
_WAS = {"name": "The name was", "statement": "The words were", "expression_sql": "The SQL was"}


def _changed(row: Row, edits: Row, who: str, looked: bool) -> list[str]:
    """The evidence after a change. ``looked``: the SQL was given with the new words, changed or not, so the two
    belong together."""
    from gaia.domain import own_words
    from gaia.domain.business_rules import HOLDS_ELSEWHERE
    from gaia.services.rule_drafting import OTHER_ROWS

    old = [str(x) for x in items.loads(row.get("evidence_json"), []) or []]
    wrote = own_words.WROTE.format(who=who)
    if "statement" in edits:
        out = [wrote]  # what led to the old words says nothing about these
        if own_words.TYPED in old and "inputs_json" not in edits:  # the SQL is still theirs
            out.append(own_words.TYPED)
    else:
        out = [x for x in old if x != SQL_BEHIND or "expression_sql" not in edits]
        out += [f"{who} changed this"]
    if "expression_sql" in edits:
        out = [x for x in out if x != OTHER_ROWS]
        if row.get("rule_type") == "validation" and HOLDS_ELSEWHERE.fullmatch(str(edits["expression_sql"])):
            out.append(OTHER_ROWS)
    if "statement" in edits and row.get("expression_sql") and not looked:
        out.append(SQL_BEHIND)
    out += [f"{_WAS[k]}: {row[k]}" for k in _WAS if k in edits and row.get(k)]
    return list(dict.fromkeys(out))[:8]


def sql_behind(row: Row) -> bool:
    """The rule's words were changed after its SQL was written, and nobody has approved that SQL since."""
    if row.get("sql_behind"):  # said by the page's own copy of the row, which has no evidence
        return True
    return pending_half(row) is not None and SQL_BEHIND in (items.loads(row.get("evidence_json"), []) or [])


# --- reading -------------------------------------------------------------------------------------------
def rule_at(store: StateStore, rule_id: str, version: int | None = None) -> Row:
    """The given version, else the latest approved one. Retiring a rule stops every use of it: nothing from
    before the retirement is usable, until the rule is reopened and both halves are approved again."""
    hist = items.history(store, "business_rule", rule_id)
    retired = max((i for i, r in enumerate(hist) if r["status"] == Status.RETIRED.value), default=-1)
    live = hist[retired + 1 :]
    if version is not None:
        hit = [r for r in live if int(r["version"]) == int(version)]
    else:
        hit = [r for r in live if r["status"] in APPROVED][-1:]
    if not hit:
        if retired < 0:
            raise RuleNotUsable(f"business rule {rule_id} has no approved version")
        if not live:
            raise RuleNotUsable(f"business rule {rule_id} is retired")
        if version is not None and any(r["status"] in APPROVED for r in live):
            # approved again since: what uses it was sent back to review and takes the new version there
            raise RuleNotUsable(
                f"business rule {rule_id} was retired after version {version}; approve what uses it again"
            )
        raise RuleNotUsable(f"business rule {rule_id} was retired and isn't approved again yet")
    return hit[0]


def library(store: StateStore) -> list[Row]:
    rows = store.select("gaia_business_rules", {"is_current": True}, order_by="name")
    counts: dict[str, int] = {}
    for u in store.select("gaia_rule_usage"):
        if u.get("state") != "removed":
            counts[str(u["rule_id"])] = counts.get(str(u["rule_id"]), 0) + 1
    return [{**r, "uses": counts.get(str(r["rule_id"]), 0), "pending": pending_half(r)} for r in rows]


def _read(sql: str) -> Any:
    """SQL as a tree in which a condition is written one way: without the table's name, the column first, and ``IN``
    with one value as ``=``. None when it can't be read."""
    import sqlglot
    from sqlglot import exp

    def plain(n: Any) -> Any:
        if isinstance(n, exp.Paren):
            return n.this
        if isinstance(n, exp.Column):
            return exp.column(n.name.lower())
        if isinstance(n, exp.In) and len(n.expressions) == 1:
            return exp.EQ(this=n.this, expression=n.expressions[0])
        if isinstance(n, exp.In) and n.expressions:
            return exp.In(this=n.this, expressions=sorted(n.expressions, key=lambda x: x.sql()))
        if isinstance(n, exp.EQ | exp.NEQ) and isinstance(n.this, exp.Literal):
            return type(n)(this=n.expression, expression=n.this)
        return n

    try:
        tree: Any = sqlglot.parse_one(sql, dialect="databricks")
    except Exception:
        return None
    for n in reversed(list(tree.walk())):  # what is inside comes before what holds it
        new = plain(n)
        if new is not n and n is tree:
            tree = new
        elif new is not n:
            n.replace(new)
    return tree


def _parts(condition: Any) -> frozenset[str]:
    """What has to hold together, however it is ordered."""
    from sqlglot import exp

    return frozenset(
        x.sql() for x in (condition.flatten() if isinstance(condition, exp.And) else [condition])
    )


def _conditions(sql: str) -> list[frozenset[str]]:
    """What the rows have to meet to be counted, for each FILTER, CASE and COUNT_IF of a formula."""
    from sqlglot import exp

    tree = _read(sql)
    if tree is None:
        return []
    return [_parts(x.this) for x in tree.find_all(exp.Where, exp.If, exp.CountIf)]


def same_condition(store: StateStore, rules: list[Row]) -> dict[str, list[str]]:
    """Rule -> the official KPIs of its table whose own formula has the rule's condition written out. They don't use
    the rule, so a change to it doesn't reach them, and a reader has to know both."""
    if not store.table_exists("gaia_kpis"):
        return {}
    kpis: dict[str, list[tuple[str, list[frozenset[str]]]]] = {}
    for now in store.select("gaia_kpis", {"is_current": True}):
        # with a change that waits, the certified version is still the one in use
        k = now if now["status"] in APPROVED else items.standing_version(store, "kpi", now)
        if k is not None and not refs(str(k["expression_sql"])):
            table = str(k["source_asset"]).lower()
            kpis.setdefault(table, []).append((str(k["name"]), _conditions(str(k["expression_sql"]))))
    out: dict[str, list[str]] = {}
    for r in rules:
        model = _model(r)
        columns = {i.name: i.column for i in model.inputs if i.column}
        tables = {c.rsplit(".", 1)[0].lower() for c in columns.values()}
        if r["status"] not in APPROVED or not model.expression_sql or len(tables) != 1:
            continue
        mine = kpis.get(tables.pop(), [])
        if not mine or len(columns) != len(model.inputs):
            continue
        try:
            sql = expand(model.expression_sql, {n: _bare(c) for n, c in columns.items()})
        except ValueError:
            continue
        if (tree := _read(sql)) is None:
            continue
        whole = _parts(tree)
        if names := sorted(n for n, has in mine if any(whole <= x for x in has)):
            out[str(r["rule_id"])] = names
    return out


# --- using rules ---------------------------------------------------------------------------------------
def expand_refs(store: StateStore, sql: str, bind: Any, pins: dict[str, int] | None = None) -> str:
    """Replace every ``RULE('id')`` with the rule's SQL. ``bind(column_ref)`` turns an input's
    ``catalog.schema.table.column`` into SQL valid where the rule is used; ``pins`` fixes versions."""

    def sub(m: re.Match[str]) -> str:
        rid = m.group(1)
        row = rule_at(store, rid, (pins or {}).get(rid))
        model = _model(row)
        if not model.expression_sql:
            raise RuleNotUsable(f"business rule {model.name} has no SQL")
        bindings = {}
        for i in model.inputs:
            if not i.column:
                raise RuleNotUsable(f"input {{{i.name}}} of rule {model.name} has no column")
            bindings[i.name] = bind(i.column)
        return f"({expand(model.expression_sql, bindings)})"

    return RULE_REF.sub(sub, sql)


def link(
    store: StateStore,
    rule_id: str,
    used_by_type: str,
    used_by_id: str,
    *,
    actor: str,
    template_sql: str | None = None,
    version: int | None = None,
) -> Row:
    """Record that something uses a rule, pinned to the rule's latest approved version (or ``version``: the
    one that was expanded)."""
    if used_by_type not in CONSUMERS:
        raise ValueError(f"unknown rule consumer {used_by_type}")
    row = rule_at(store, rule_id, version)
    existing = store.select(
        "gaia_rule_usage", {"rule_id": rule_id, "used_by_type": used_by_type, "used_by_id": used_by_id}
    )
    values = {
        "rule_version": int(row["version"]),
        "state": "active",
        "template_sql": template_sql,
        "changed_at": items.now(),
    }
    if existing:
        store.update("gaia_rule_usage", values, {"usage_id": existing[0]["usage_id"]})
        usage = {**existing[0], **values}
    else:
        usage = {
            "usage_id": items.new_id(),
            "rule_id": rule_id,
            "used_by_type": used_by_type,
            "used_by_id": used_by_id,
            "module": CONSUMERS[used_by_type][1],
            "added_by": actor,
            "added_at": items.now(),
            **values,
        }
        store.insert("gaia_rule_usage", [usage])
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.USER if not actor.startswith(("gaia:", "rule:", "ai:")) else ActorType.SERVICE,
        entity_type="business_rule",
        entity_id=rule_id,
        action="use",
        after={"used_by": f"{used_by_type}:{used_by_id}", "version": values["rule_version"]},
    )
    return usage


def unlink(store: StateStore, used_by_type: str, used_by_id: str, keep: set[str]) -> None:
    for u in store.select("gaia_rule_usage", {"used_by_type": used_by_type, "used_by_id": used_by_id}):
        if u["rule_id"] not in keep and u.get("state") != "removed":
            store.update(
                "gaia_rule_usage",
                {"state": "removed", "changed_at": items.now()},
                {"usage_id": u["usage_id"]},
            )


def pins(store: StateStore, used_by_type: str, used_by_id: str) -> dict[str, int]:
    return {
        str(u["rule_id"]): int(u["rule_version"])
        for u in store.select("gaia_rule_usage", {"used_by_type": used_by_type, "used_by_id": used_by_id})
        if u.get("state") != "removed"
    }


@dataclass
class Use:
    usage: Row
    item: Row | None
    label: str
    title: str
    status: str


def impact(store: StateStore, rule_id: str) -> list[Use]:
    """Every mapping, KPI, quality check (and the rest) that uses the rule (spec 10.9)."""
    out = []
    for u in store.select("gaia_rule_usage", {"rule_id": rule_id}, order_by="used_by_type"):
        if u.get("state") == "removed":
            continue
        item_type, _, label = CONSUMERS[str(u["used_by_type"])]
        t = items.ITEM_TYPES[item_type]
        item = (
            items.get_current(store, item_type, str(u["used_by_id"])) if store.table_exists(t.table) else None
        )
        title = str(u["used_by_id"])
        if item is not None:
            title = str(
                item.get("name")
                or item.get("kpi_name")
                or (
                    f"{item.get('target_entity')}.{item.get('target_column')}"
                    if item.get("target_column")
                    else None
                )
                or item.get("description")
                or title
            )
        out.append(Use(u, item, label, title, str(item["status"]) if item else "missing"))
    return out


def apply_rule_change(store: StateStore, rule: Row, actor: str) -> list[Use]:
    """After a new version is fully approved: every use goes back to review with the new SQL."""
    uses = impact(store, str(rule["rule_id"]))
    note = f"Business rule '{rule['name']}' changed to version {rule['version']}: {rule['statement']}"
    for use in uses:
        if use.item is None:
            continue
        item_type = CONSUMERS[str(use.usage["used_by_type"])][0]
        values: Row = {}
        template = use.usage.get("template_sql")
        if template:
            sql = expand_refs(store, template, _bare, {str(rule["rule_id"]): int(rule["version"])})
            if item_type == "kpi":
                values["expression_sql"] = sql
            elif item_type == "dq_rule":
                params = items.loads(use.item.get("params_json"), {}) or {}
                params["row_condition"] = sql
                values["params_json"] = items.dumps(params)
        status = Status.NEEDS_OWNER if use.item.get("assigned_role") == Role.OWNER.value else Status.PROPOSED
        new = {
            **use.item,
            **values,
            "status": status.value,
            "proposed_by": SERVICE,
            "proposed_at": items.now(),
            "reviewer": None,
            "reviewed_at": None,
            "review_note": note,
            "evidence_json": items.dumps([note, *items.loads(use.item.get("evidence_json"), [])[:3]]),
            "published_at": use.item.get("published_at") if item_type == "kpi" else None,
            "published_hash": use.item.get("published_hash"),
            "publish_error": None,
        }
        items.add_version(
            store,
            item_type,
            use.item,
            new,
            actor=SERVICE,
            actor_type=ActorType.SERVICE,
            action=f"rule_changed:{rule['rule_id']}",
        )
        store.update(
            "gaia_rule_usage",
            {"state": "needs_review", "changed_at": items.now()},
            {"usage_id": use.usage["usage_id"]},
        )
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="business_rule",
        entity_id=str(rule["rule_id"]),
        action="impact",
        after={"version": rule["version"], "uses_reopened": len(uses)},
    )
    return uses


def _bare(column_ref: str) -> str:
    """Where SQL runs over a single table (KPIs, quality checks): just the column name."""
    return column_ref.split(".")[-1]


def bare(column_ref: str) -> str:
    return _bare(column_ref)


def compile_validation(store: StateStore, rule: Row, actor: str) -> Row | None:
    """A validation rule becomes a Quality check on its table, proposed for an engineer (one definition)."""
    if rule.get("rule_type") != "validation" or not rule.get("asset_id"):
        return None
    if not store.table_exists("gaia_dq_rules"):
        return None  # Quality isn't installed
    dq_id = f"br-{rule['rule_id']}"
    if items.get_current(store, "dq_rule", dq_id) is not None:
        return None  # an existing check is re-proposed by apply_rule_change
    template = f"RULE('{rule['rule_id']}')"
    cond = expand_refs(store, template, _bare, {str(rule["rule_id"]): int(rule["version"])})
    row = {
        "rule_id": dq_id,
        "asset_id": rule["asset_id"],
        "column_name": None,
        "rule_type": "custom_sql",
        "params_json": items.dumps({"row_condition": cond}),
        "severity": "warn",
        "description": rule["statement"],
        "origin": "business_rule",
        "dryrun_rows_checked": None,
        "dryrun_rows_failed": None,
        "dryrun_fail_rate": None,
        "dryrun_samples_json": None,
        "status": Status.PROPOSED.value,
        "confidence": 0.95,
        "evidence_json": items.dumps(
            [f"compiled from business rule '{rule['name']}' (version {rule['version']})", cond]
        ),
        "rationale": "Validation rules in the business rules library run as Quality checks.",
        "proposed_by": SERVICE,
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
    items.add_version(
        store,
        "dq_rule",
        None,
        row,
        actor=SERVICE,
        actor_type=ActorType.SERVICE,
        action="compile:business_rule",
    )
    link(store, str(rule["rule_id"]), "dq_rule", dq_id, actor=SERVICE, template_sql=template)
    return row


# where a consumer keeps its SQL; KPIs and quality checks store the expanded SQL (one table, bare columns)
TEMPLATE_FIELD = {
    "mapping": "transform_expr",
    "map_filter": "filter_sql",
    "map_aggregation": "aggregates_json",
    "kpi": "expression_sql",
    "dq_rule": "params_json",
}
EXPAND_IN_PLACE = {"kpi", "dq_rule"}


def _template(item_type: str, row: Row) -> str:
    field_ = TEMPLATE_FIELD.get(item_type)
    if not field_:
        return ""
    if item_type == "dq_rule":
        return str((items.loads(row.get("params_json"), {}) or {}).get("row_condition") or "")
    return str(row.get(field_) or "")


def uses_rules(item_type: str, row: Row) -> bool:
    """Whether an item's SQL refers to business rules."""
    return bool(refs(_template(item_type, row)))


def items_with_rules(store: StateStore, item_type: str, ids: list[str]) -> set[str]:
    """Which of these items are recorded as using a business rule."""
    used_by = next((k for k, v in CONSUMERS.items() if v[0] == item_type), None)
    if used_by is None or not ids or not store.table_exists("gaia_rule_usage"):
        return set()
    rows = store.select("gaia_rule_usage", {"used_by_type": used_by, "used_by_id": ids})
    return {str(r["used_by_id"]) for r in rows if r.get("state") != "removed"}


def check_usable(store: StateStore, item_type: str, row: Row) -> None:
    """Before approving something that refers to rules: every rule must exist and be approved."""
    for rid in refs(_template(item_type, row)):
        rule_at(store, rid)


def after_item_approved(store: StateStore, item_type: str, row: Row) -> None:
    """Record the rules an approved item uses and pin it to their latest approved versions."""
    used_by = next((k for k, v in CONSUMERS.items() if v[0] == item_type), None)
    if used_by is None or not store.table_exists("gaia_rule_usage"):
        return
    t = items.ITEM_TYPES[item_type]
    item_id = str(row[t.id_col])
    text = _template(item_type, row)
    ids = refs(text)
    template = None
    pinned: dict[str, int] = {}
    if ids and item_type in EXPAND_IN_PLACE:
        template = text
        pinned = {rid: int(rule_at(store, rid)["version"]) for rid in ids}
        expanded = expand_refs(store, text, _bare, pinned)
        if item_type == "kpi":
            values: Row = {"expression_sql": expanded}
        else:
            params = items.loads(row.get("params_json"), {}) or {}
            values = {"params_json": items.dumps({**params, "row_condition": expanded})}
        key = {t.id_col: item_id, "version": row["version"]}
        items.logged_change(  # rewrites the approved version in place, so it is logged with it (D-116)
            store,
            lambda: store.update(t.table, values, key),
            actor=SERVICE,
            actor_type=ActorType.SERVICE,
            entity_type=item_type,
            entity_id=item_id,
            action="expand_rules",
            before={"version": row["version"], "template": text},
            after={"version": row["version"], **values, "rule_versions": pinned},  # D-138
        )
    for rid in ids:
        link(store, rid, used_by, item_id, actor=SERVICE, template_sql=template, version=pinned.get(rid))
    if ids and item_type not in EXPAND_IN_PLACE:
        unlink(store, used_by, item_id, set(ids))
    for u in store.select("gaia_rule_usage", {"used_by_type": used_by, "used_by_id": item_id}):
        if u.get("state") == "removed" or u["rule_id"] in ids:
            continue
        try:
            latest = rule_at(store, str(u["rule_id"]))
        except RuleNotUsable:
            continue
        store.update(
            "gaia_rule_usage",
            {"rule_version": int(latest["version"]), "state": "active", "changed_at": items.now()},
            {"usage_id": u["usage_id"]},
        )


def names_for(store: StateStore, used_by_type: str, used_by_id: str) -> list[str]:
    out = []
    for rid in pins(store, used_by_type, used_by_id):
        cur = items.get_current(store, "business_rule", rid)
        if cur is not None:
            out.append(str(cur["name"]))
    return out
