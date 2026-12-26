"""Change classes (spec 12.9): a redraft is *compatible* (regenerate, approve, redeploy) or *breaking* (needs a
migration plan and approvals by the technical owner and the business owner)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from gaia.domain.pipelines import ColumnDef, Dataset, Expectation, PipelineSpec
from gaia.services.mapping import sqlchange

# Wider types to the right; moving left within a family narrows the column.
_FAMILIES = [
    ["tinyint", "smallint", "int", "bigint", "decimal", "float", "double"],
    ["date", "timestamp_ntz", "timestamp"],
]


@dataclass
class Change:
    change_class: str  # new | unchanged | compatible | breaking
    reasons: list[str] = field(default_factory=list)
    breaking: list[str] = field(default_factory=list)
    migration: list[str] = field(default_factory=list)

    def approvals(self) -> list[str]:
        return ["owner", "engineer"] if self.change_class == "breaking" else ["engineer"]


def _base(t: str) -> str:
    t = t.lower().strip()
    return {"integer": "int", "long": "bigint", "short": "smallint", "byte": "tinyint"}.get(
        t, re.sub(r"\(.*", "", t)
    )


def _decimal(t: str) -> tuple[int, int] | None:
    m = re.match(r"decimal\((\d+)\s*,\s*(\d+)\)", t.lower().replace(" ", ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def narrows(old: str, new: str) -> bool:
    if old.lower() == new.lower():
        return False
    a, b = _base(old), _base(new)
    if a == b == "decimal":
        o, n = _decimal(old), _decimal(new)
        return bool(o and n and (n[0] - n[1] < o[0] - o[1] or n[1] < o[1]))
    if b == "string":
        return False
    for fam in _FAMILIES:
        if a in fam and b in fam:
            return fam.index(b) < fam.index(a)
    return a != b  # a different family: values may not convert


def _history(d: Dataset) -> str:
    return "every version of a row is kept" if d.scd_type == 2 else "only the latest version of a row is kept"


def _when(spec: PipelineSpec) -> str:
    return f"{spec.schedule or 'none'} ({spec.timezone})" if spec.timezone else str(spec.schedule or "none")


def _targets(spec: PipelineSpec) -> dict[str, Dataset]:
    return {d.name: d for d in spec.published() if d.layer not in ("validation", "quarantine")}


def _fills(spec: PipelineSpec, name: str) -> dict[str, str]:
    """The SQL of every dataset that leads to this table, its own included."""
    by = {d.name: d for d in spec.datasets}
    out: dict[str, str] = {}
    todo = [name]
    while todo:
        d = by.get(todo.pop())
        if d is None or d.name in out:
            continue
        out[d.name] = "\nUNION ALL\n".join(x for x in [d.sql, *(f.sql for f in d.flows)] if x)
        todo += d.upstreams()
    return out


def _formulas(old: PipelineSpec, new: PipelineSpec, name: str) -> list[str]:
    """How the table is filled now and wasn't before, in words."""
    a, b = _fills(old, name), _fills(new, name)
    said = [w for n in b if n in a for w in sqlchange.in_words(a[n], b[n])]
    if set(a) != set(b):
        said.append("it is loaded in other steps")
    return list(dict.fromkeys(said))


OUT = {"quarantine": "kept aside", "drop": "left out", "fail": "a reason to stop the load"}


def _tests(spec: PipelineSpec, name: str) -> dict[str, Expectation]:
    """The checks on the rows of a table, by name. A table kept by its key is checked on the step before it."""
    return {e.name: e for d in spec.datasets if d.name in (name, f"stg_{name}") for e in d.expectations}


def _said(e: Expectation) -> str:
    return f'"{(e.description or e.name.replace("_", " ").capitalize()).rstrip(". ")}"'


_ALONE = (exp.Column, exp.Literal, exp.Coalesce, exp.Is, exp.Paren)  # mean the same without brackets


def condition(sql: str) -> str:
    """What a check tests, however it is written: ``NOT COALESCE((x IS NULL), FALSE)`` is ``x IS NOT NULL``. A check
    that Gaia writes again can get another name and another spelling, and it is still the same check."""

    def plain(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Paren) and (
            node.parent is None or isinstance(node.parent, exp.Coalesce) or isinstance(node.this, _ALONE)
        ):
            return node.this
        if isinstance(node, exp.Not) and isinstance(node.this, exp.Not):
            return node.this.this
        if (  # a test for blanks is never blank itself
            isinstance(node, exp.Coalesce)
            and [x for x in node.expressions if isinstance(x, exp.Boolean)] == node.expressions
            and isinstance(node.this.unnest(), exp.Is)
        ):
            return node.this
        if isinstance(node, exp.Identifier):
            return exp.Identifier(this=str(node.this).lower(), quoted=False)
        return node

    try:
        was, tree = "", sqlglot.parse_one(sql, dialect="databricks")
        while (now := tree.sql(dialect="databricks", comments=False)) != was:
            was, tree = now, tree.transform(plain)
    except (SqlglotError, AttributeError):  # SQL the reader doesn't know
        return sql
    return was


def _now(tests: dict[str, Expectation], e: Expectation) -> Expectation | None:
    """The check among ``tests`` that does what ``e`` does: the one with its name, or, when that one is gone or tests
    something else, one with the same condition."""
    named = tests.get(e.name)
    want = condition(e.expr)
    if named is not None and condition(named.expr) == want:
        return named
    same = [n for n in tests.values() if condition(n.expr) == want]
    return next((n for n in same if n.action in OUT), same[0] if same else named)


def _alike(
    before: dict[str, Expectation], after: dict[str, Expectation], e: Expectation
) -> tuple[str, str, str]:
    """An old check as the new version would name it, when it has the same one under a name that is new."""
    n, want = _now(after, e), condition(e.expr)
    renamed = n is not None and e.name not in after and n.name not in before and condition(n.expr) == want
    return (n.name if n is not None and renamed else e.name, want, e.action)


def let_in(old: PipelineSpec, new: PipelineSpec, name: str) -> list[Expectation]:
    """The checks that keep rows out of this table in the old version, and in the new one don't, or test another
    thing. Rows that are kept aside today can come back into the table."""
    now = _tests(new, name)
    return [
        e
        for e in _tests(old, name).values()
        if e.action in OUT
        and ((n := _now(now, e)) is None or n.action not in OUT or condition(n.expr) != condition(e.expr))
    ]


def _once(d: Dataset) -> bool:
    """The table is filled from a stream, which reads each row of its source once. A change to its code only reaches
    the rows that come after it, until a full refresh (Databricks: "Without a full refresh, a streaming table only
    sees each row once")."""
    return d.kind in ("streaming_table", "auto_cdc")


REBUILT = "until the table is rebuilt"


def _checks(old: PipelineSpec, new: PipelineSpec, name: str) -> list[str]:
    """What the changed checks do to the rows of the table, for each one that keeps rows out before or after."""
    was, now = _tests(old, name), _tests(new, name)
    said = []
    for e in let_in(old, new, name):
        n = _now(now, e)
        if _once(new.dataset(name)) and e.action != "fail":  # a load that stopped reads its rows again
            what = f"the check {_said(e)} is gone" if n is None else f"the check {_said(n)} changed"
            said.append(
                f"{what}, so new rows that it keeps out today can load. Rows that are {OUT[e.action]} already stay "
                f"that way {REBUILT}"
            )
        elif n is None:
            said.append(
                f"the check {_said(e)} is gone. Rows that fail it are {OUT[e.action]} today, and will load"
            )
        elif n.action not in OUT:
            said.append(f"rows that fail {_said(n)} are {OUT[e.action]} today, and will load")
        else:
            said.append(f"{_said(n)} tests something else than before, so rows it keeps out today can load")
    kept_out = {e.name for e in was.values() if e.action in OUT}
    kept_out |= {n.name for e in was.values() if e.action in OUT and (n := _now(now, e))}
    said += [
        f"rows that fail {_said(n)} will be {OUT[n.action]}"
        for n in now.values()
        if n.action in OUT and n.name not in kept_out
    ]
    return said


def classify(
    old: PipelineSpec | None,
    new: PipelineSpec,
    *,
    code_changed: bool = True,
    why_gone: dict[str, str] | None = None,
) -> Change:
    """``why_gone``: table -> why it isn't built any more, where that is known."""
    if old is None:
        return Change("new", ["first version"])
    out = Change("compatible")
    was, now = _targets(old), _targets(new)
    for name in sorted(set(was) - set(now)):
        why = f". {why_gone[name]}" if why_gone and name in why_gone else ""
        out.breaking.append(f"{name} is no longer built (its table stays, but stops loading){why}")
    for name in sorted(set(now) - set(was)):
        out.reasons.append(f"new table {name}")
    for name in sorted(set(was) & set(now)):
        o, n = was[name], now[name]
        if o.keys != n.keys:
            out.breaking.append(
                f"{name}: the columns that identify a row change from {', '.join(o.keys) or 'none'} "
                f"to {', '.join(n.keys) or 'none'}"
            )
        if o.kind != n.kind:
            out.breaking.append(f"{name}: load changes from {o.kind} to {n.kind} (grain or load pattern)")
        if o.scd_type != n.scd_type:
            out.breaking.append(f"{name}: until now {_history(o)}, from now on {_history(n)}")
        if (o.sequence_by or "") != (n.sequence_by or ""):
            out.breaking.append(
                f"{name}: the column that says which row is newer changes from {o.sequence_by or 'none'} "
                f"to {n.sequence_by or 'none'}"
            )
        formulas = _formulas(old, new, name)
        out.reasons += [f"{name}: {x}" for x in formulas]
        if formulas and _once(n):
            out.reasons.append(
                f"{name}: only rows that arrive from now on are filled this way. The rows that are there stay as they "
                f"are {REBUILT}"
            )
        oc = {c.name.lower(): c for c in old.outputs.get(name, [])}
        nc = {c.name.lower(): c for c in new.outputs.get(name, [])}
        if oc and nc:
            for c in sorted(set(oc) - set(nc)):
                out.breaking.append(f"{name}: column {oc[c].name} removed (readers of this table may use it)")
            for c in sorted(set(nc) - set(oc)):
                out.reasons.append(f"{name}: new column {nc[c].name}")
            for c in sorted(set(oc) & set(nc)):
                if narrows(oc[c].type, nc[c].type):
                    out.breaking.append(
                        f"{name}: column {oc[c].name} narrows from {oc[c].type} to {nc[c].type}"
                    )
                elif oc[c].type.lower() != nc[c].type.lower():
                    out.reasons.append(
                        f"{name}: column {oc[c].name} widens from {oc[c].type} to {nc[c].type}"
                    )
                elif oc[c].comment != nc[c].comment:
                    out.reasons.append(f"{name}: the description of {oc[c].name} changed")
        before, after = _tests(old, name), _tests(new, name)
        # the same check under a new name or in another spelling is no change
        oe = {_alike(before, after, e) for e in before.values()}
        ne = {(e.name, condition(e.expr), e.action) for e in after.values()}
        if oe != ne:
            # by name: an edited check is one change, not one added and one removed
            put, gone = {x[0] for x in ne - oe}, {x[0] for x in oe - ne}
            parts = [
                f"{len(names)} {'check' if len(names) == 1 else 'checks'} {what}"
                for names, what in ((put - gone, "added"), (put & gone, "changed"), (gone - put, "removed"))
                if names
            ]
            out.reasons.append(f"{name}: {', '.join(parts)}")
            out.reasons += [f"{name}: {x}" for x in _checks(old, new, name)]
        for c in sorted(set(n.masks) - set(o.masks)):
            out.reasons.append(f"{name}: {c} is masked, as approved in Governance")
        for c in sorted(set(o.masks) - set(n.masks)):
            out.reasons.append(f"{name}: the mask on {c} is taken off, as approved in Governance")
        if o.comment != n.comment:
            out.reasons.append(f"{name}: the description of the table changed")
    if old.schedule != new.schedule or old.timezone != new.timezone:
        out.reasons.append(f"the schedule changes from {_when(old)} to {_when(new)}")
    if out.breaking:
        out.change_class = "breaking"
        out.migration = migration_plan(old, new, out.breaking)
    elif not out.reasons:
        out.change_class = "compatible" if code_changed else "unchanged"
        if code_changed:
            out.reasons.append("the same tables and columns, loaded with changed code")
    return out


def migration_plan(old: PipelineSpec, new: PipelineSpec, breaking: list[str]) -> list[str]:
    """What a person approves with a breaking change: how existing rows move, and what history is lost."""
    plan: list[str] = []
    was, now = _targets(old), _targets(new)
    for name in sorted({b.split(":", 1)[0].split(" ", 1)[0] for b in breaking}):
        o, n = was.get(name), now.get(name)
        if n is None:
            plan.append(
                f"{name}: leave the table as it is (no more loads) or drop it after its readers move."
            )
            continue
        if o is not None and o.scd_type == 2 and not o.resettable():
            plan.append(
                f"{name}: keeps SCD type 2 history. A full refresh would rebuild it from what the sources hold "
                "today and lose older versions; backfill from a copy of the table instead, then approve the "
                "full refresh explicitly (two approvals)."
            )
        else:
            plan.append(f"{name}: full refresh after deploy (rebuilds the table from its sources).")
    return plan


def outputs(columns: list[tuple[str, str, str | None]]) -> list[ColumnDef]:
    return [ColumnDef(name=n, type=t, comment=d or "") for n, t, d in columns]
