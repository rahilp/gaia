"""A business rule looked at again before a person decides on it: do its words and its SQL say the same, do today's
rows follow it, and does another rule say something else about the same thing. No model call."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.rule_agree import (
    disagreement,
    gap,
    line,
    only_opposite,
    subject,
    unused_columns,
    unused_values,
)
from gaia.domain.rule_words import share
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.quality.advice import too_many
from gaia.services.rule_counts import SAYS_WHICH_ROWS, Counted, count

log = logging.getLogger(__name__)

NOT_SURE = 0.6  # a rule with something to say against it is never shown as a sure one
GONE = ("rejected", "retired", "superseded", "ai_failed", "pending_ai")
_APPROVED = ("approved", "published")
_BY_PEOPLE = ("typed", "workshop_notes")


@dataclass
class Checked:
    doubts: list[str] = field(default_factory=list)  # the words and the SQL don't say the same
    broken: str = ""  # so many rows don't follow it that the rule is more likely wrong than they are
    against: list[str] = field(default_factory=list)  # another rule says something else
    keep_other: str = ""  # the rule Gaia recommends instead

    @property
    def reject(self) -> bool:
        return bool(self.keep_other or self.broken)

    @property
    def any(self) -> bool:
        return bool(self.doubts or self.broken or self.against)

    @property
    def advice(self) -> str:
        """What Gaia recommends, "" when nothing speaks against the rule."""
        if self.keep_other:
            return f"Gaia recommends rejecting this one, or changing it so that it fits “{self.keep_other}”."
        if self.broken:
            return "Gaia recommends rejecting it, or changing what it says."
        if self.doubts:
            return "Gaia recommends changing the words or the SQL before you approve it."
        return ""


def inputs_of(row: Mapping[str, object]) -> dict[str, str]:
    """Input -> the column it stands for, only inputs the SQL uses."""
    sql = str(row.get("expression_sql") or "")
    return {
        str(i["name"]): str(i.get("column") or "")
        for i in items.loads(row.get("inputs_json"), []) or []
        if "{" + str(i["name"]) + "}" in sql
    }


def _table(column: str) -> str:
    return ".".join(column.split(".")[:3]).lower()


def names_of(g: Gaia, tables: Sequence[str]) -> dict[str, str]:
    """Full column in lower case -> its business name, for the columns Gaia has described."""
    out = {}
    for t in tables:
        for r in g.store.select("gaia_column_meanings", {"asset_id": t, "is_current": True}):
            if r["status"] not in ("rejected", "retired"):
                out[f"{t}.{r['column_name']}".lower()] = str(r.get("business_name") or "")
    return out


def doubts(row: Mapping[str, object], names: Mapping[str, str]) -> list[str]:
    """What the words of a rule name and its SQL doesn't look at. ``names``: from ``names_of``."""
    sql = str(row.get("expression_sql") or "")
    if not sql or row.get("rule_type") in ("precedence", "code_map"):
        return []
    used = [c.lower() for c in inputs_of(row).values() if c.count(".") >= 3]
    tables = {_table(c) for c in used}
    mine = {k.rpartition(".")[2]: v for k, v in names.items() if _table(k) in tables}
    statement = str(row.get("statement") or "")
    out = [
        f"The words speak of {mine[c] or c}, and the SQL never looks at it."
        for c in unused_columns(
            str(row.get("name") or ""), statement, [c.rpartition(".")[2] for c in used], mine
        )
    ]
    return out + [
        f"The words say {v}, and the SQL doesn't."
        for v in unused_values(statement, sql, [*mine, *mine.values()])
    ]


def sql_doubts(statement: str, condition: str, names: Mapping[str, str]) -> list[str]:
    """The same for a quality rule with its own SQL. ``names``: column -> its business name."""
    try:
        tree = sqlglot.parse_one(condition, read="databricks")
    except sqlglot.errors.SqlglotError:
        return []
    used = [c.name for c in tree.find_all(exp.Column)]
    named = unused_columns("", statement, used, names)
    out = [f"The words speak of {names[c] or c}, and the SQL never looks at it" for c in named]
    return out + [
        f"The words say {v}, and the SQL doesn't"
        for v in unused_values(statement, condition, [*names, *names.values()])
    ]


def _score(row: Row, wrong: list[str]) -> tuple[bool, bool, bool, float, str]:
    return (
        str(row["status"]) in _APPROVED,
        not wrong,
        row.get("origin") in _BY_PEOPLE,
        float(row.get("confidence") or 0),
        str(row.get("proposed_at") or ""),
    )


_BECAUSE = (
    "it is approved already",
    "nothing else speaks against it",
    "it comes from what people said",
    "Gaia is surer of it",
    "it is the newer one",
)


def _which(a: Row, b: Row, wrong_a: list[str], wrong_b: list[str]) -> tuple[Row, str]:
    """The rule to keep and why. The same answer on both cards."""
    one, two = _score(a, wrong_a), _score(b, wrong_b)
    for x, y, why in zip(one, two, _BECAUSE, strict=True):
        if x != y:
            return (a if x > y else b), why  # type: ignore[operator]
    return min(a, b, key=lambda r: str(r["rule_id"])), "one of them has to go"


def _apart(a: Row, b: Row, names: Mapping[str, str]) -> tuple[str, bool]:
    """What two rules say differently about one thing, and whether that is only a gap between two opposites, which can
    be meant."""
    if a.get("rule_type") not in SAYS_WHICH_ROWS or b.get("rule_type") not in SAYS_WHICH_ROWS:
        return "", False
    sql_a, sql_b = str(a.get("expression_sql") or ""), str(b.get("expression_sql") or "")
    opposite = only_opposite(str(a["name"]), str(b["name"]))
    if not opposite and subject(str(a["name"])) != subject(str(b["name"])):
        return "", False
    one, two = line(sql_a, inputs_of(a)), line(sql_b, inputs_of(b))
    if not one or not two:
        return "", False
    return disagreement(one, two, opposite, names), opposite and gap(one, two)


def _broken(g: Gaia, row: Row, got: Counted | None) -> str:
    if row.get("rule_type") != "validation" or not got or not got.rows or got.problem:
        return ""
    bad = got.rows - got.matching
    if not too_many(bad, got.rows, g.cfg.quality.max_dryrun_fail_rate):
        return ""
    return (
        f"{bad:,} of {got.rows:,} rows ({share(bad, got.rows)}) don't follow it today. So many rows are rarely "
        "all wrong, so the rule probably doesn't say what was meant."
    )


def check(g: Gaia, row: Row, counts: Callable[[Row], Counted | None] | None = None) -> Checked:
    """``counts``: how many rows a rule matches, when someone keeps that."""
    counts = counts or (lambda r: count(g, r))
    every = g.store.select("gaia_business_rules", {"is_current": True})
    tables = {_table(c) for c in inputs_of(row).values() if c.count(".") >= 3}
    names = names_of(g, sorted(tables))
    out = Checked(doubts=doubts(row, names), broken=_broken(g, row, counts(row)))
    wrong = [*out.doubts, *([out.broken] if out.broken else [])]
    for r in every:
        if r["rule_id"] == row["rule_id"] or r["status"] in GONE:
            continue
        if not tables & {_table(c) for c in inputs_of(r).values() if c.count(".") >= 3}:
            continue
        said, between = _apart(row, r, names)
        if not said:
            continue
        if between:
            out.against.append(f"“{r['name']}” is about the opposite. {said} Check that this is meant.")
            continue
        its = [*doubts(r, names), _broken(g, r, counts(r))]
        keep, why = _which(row, r, wrong, [x for x in its if x])
        mine = keep["rule_id"] == row["rule_id"]
        kept = "this one" if mine else f"“{r['name']}”"
        out.against.append(
            f"“{r['name']}” says something else about the same thing. {said} Gaia recommends keeping {kept}, "
            f"because {why}."
        )
        if not mine:
            out.keep_other = out.keep_other or str(r["name"])
    return out


def with_flag(g: Gaia, row: Row) -> tuple[str, dict[str, str]] | None:
    """A check that names a yes or no column and never reads it, written as "the column says whether": the SQL and
    the input to add. Only when more of today's rows follow it, and few break it. Else None."""
    sql, used = str(row.get("expression_sql") or ""), inputs_of(row)
    tables = {_table(c) for c in used.values() if c.count(".") >= 3}
    if row.get("rule_type") != "validation" or len(tables) != 1 or line(sql, used) is None:
        return None
    if re.search(r"(?<![<>!])=", sql):  # it compares with a column already
        return None
    table = next(iter(tables))
    mine = {k.rpartition(".")[2]: v for k, v in names_of(g, [table]).items()}
    named = unused_columns(
        str(row["name"]), str(row["statement"]), [c.rpartition(".")[2] for c in used.values()], mine
    )
    asset = AssetRef.parse(".".join(next(iter(used.values())).split(".")[:3]))
    types = {c.name.lower(): c for c in g.collector.describe(asset).columns}
    flags = [types[c] for c in named if c in types and types[c].data_type.lower().startswith("bool")]
    if len(named) != 1 or len(flags) != 1 or flags[0].name in used:
        return None
    flag = flags[0].name
    name = flag if flag.isidentifier() and flag.isascii() else "flag"
    if name in used:
        return None
    new = {"name": name, "term": mine[flag.lower()] or flag, "column": f"{asset.asset_id}.{flag}"}
    better = f"{{{name}}} = ({sql})"
    old_inputs = items.loads(row.get("inputs_json"), []) or []
    before = count(g, row)
    after = count(g, {**row, "expression_sql": better, "inputs_json": items.dumps([*old_inputs, new])})
    if not before or not after or before.problem or after.problem or after.matching <= before.matching:
        return None
    if too_many(after.rows - after.matching, after.rows, g.cfg.quality.max_dryrun_fail_rate):
        return None
    return better, new
