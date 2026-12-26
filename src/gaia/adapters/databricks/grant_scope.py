"""What the scope lets Gaia read, as the narrowest Unity Catalog grants that give it.

Unity Catalog passes a grant on a catalog or schema down to every table in it, and nothing below can take it away
again. So a catalog or a schema is granted whole only when the scope takes in all of it. Everything else is granted
table by table: reading for the tables Gaia knows, and through a query the admin runs, which writes the lines for the
rest. Only the query knows a table from a view, and Databricks refuses MODIFY on a view, so it writes all of those.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache

from gaia.adapters.databricks.sql import string_literal
from gaia.domain.config import GaiaConfig

_ANY = "\x00" * 24  # stands for a name nothing in a pattern was written for: only a wildcard takes it in
FINDER_COLUMN = "run_every_line_this_returns"


@cache
def _tokens(pattern: str) -> tuple[str, ...]:
    """The pattern's parts: ``*``, or one character (``?`` and ``[..]`` stand for any one)."""
    return tuple(
        "*" if t[0] == "*" else "?" if t == "?" or len(t) > 1 else t
        for t in re.findall(r"\*+|\[!?\]?[^\]]*\]|.", pattern.lower(), re.S)
    )


def overlap(a: str, b: str) -> bool:
    """Whether some name could match both patterns."""

    @cache
    def go(i: int, j: int) -> bool:
        if i == len(x) and j == len(y):
            return True
        if i < len(x) and x[i] == "*":
            return go(i + 1, j) or (j < len(y) and go(i, j + 1))
        if j < len(y) and y[j] == "*":
            return go(i, j + 1) or (i < len(x) and go(i + 1, j))
        if i == len(x) or j == len(y):
            return False
        return (x[i] == y[j] or "?" in (x[i], y[j])) and go(i + 1, j + 1)

    x, y = _tokens(a), _tokens(b)
    return go(0, 0)


def fixed(part: str) -> bool:
    return not any(ch in part for ch in "*?[")


@dataclass
class ScopePlan:
    catalogs: list[str] = field(default_factory=list)  # granted whole
    schemas: list[tuple[str, str]] = field(default_factory=list)  # granted whole
    tables: list[tuple[str, str, str]] = field(default_factory=list)  # the rest, one by one
    partly: list[str] = field(default_factory=list)  # places read in part: "fin", "hr.payroll"

    @property
    def table_schemas(self) -> list[tuple[str, str]]:
        return list(dict.fromkeys((c, s) for c, s, _ in self.tables))

    @property
    def used_catalogs(self) -> list[str]:
        """Catalogs that need USE CATALOG on their own."""
        named = [*(c for c, _ in self.schemas), *(t[0] for t in self.tables), *self.partly]
        return [c for c in dict.fromkeys(n.split(".")[0] for n in named) if c not in self.catalogs]


def left_out(cfg: GaiaConfig) -> list[str]:
    """The scope's exclusions that a grant could break. Gaia's own schema is left out of the scope only so that it
    doesn't describe itself; the audit schema stays in, because a grant above it would let Gaia change the evidence."""
    own = f"{cfg.state.catalog}.{cfg.state.schema_}.*".lower()
    out = [p for p in cfg.scope.exclude if p.lower() != own and ".information_schema." not in p.lower()]
    if cfg.audit.audit_schema and f"{cfg.audit.audit_schema}.*" not in out:
        out.append(f"{cfg.audit.audit_schema}.*")
    return out


# The names a new install leaves out in every schema: temporary tables, which nobody chose to keep closed.
TEMPORARY = ("*.tmp_*", "*._*")


def by_pattern_only(cfg: GaiaConfig, plan: ScopePlan) -> list[str]:
    """The places in ``plan.partly`` that were chosen whole, and are read in part only because names are left out."""
    include = [p.lower() for p in cfg.scope.include]
    return [
        x
        for x in plan.partly
        if any(_covers(p, f"{x}." if x.count(".") else f"{x}.{_ANY}.") for p in include)
    ]


def _covers(pattern: str, prefix: str) -> bool:
    """Whether the pattern takes in every table whose name starts with ``prefix`` ("cat.sch.")."""
    return pattern.endswith("*") and fnmatch.fnmatchcase(prefix.lower(), pattern.lower())


def scope_plan(cfg: GaiaConfig, tables: Iterable[str] = ()) -> ScopePlan:
    """``tables``: the ``catalog.schema.table`` names Gaia knows, in scope or not."""
    plan = ScopePlan()
    out = left_out(cfg)
    include = [p.lower() for p in cfg.scope.include if p.count(".") >= 2 or p.endswith("*")]
    for p in include:
        if not fixed(p.split(".")[0]):
            raise ValueError(f"scope pattern {p!r} needs a fixed catalog for grants")

    def whole(prefix: str, probe: str) -> bool:
        return any(_covers(p, probe) for p in include) and not any(overlap(e, prefix + "*") for e in out)

    for cat in dict.fromkeys(p.split(".")[0] for p in include):
        if whole(f"{cat}.", f"{cat}.{_ANY}."):
            plan.catalogs.append(cat)
    known = [tuple(t.lower().split(".", 2)) for t in dict.fromkeys(tables) if t.count(".") >= 2]
    named = [
        (p.split(".")[0], p.split(".")[1]) for p in include if p.count(".") >= 2 and fixed(p.split(".")[1])
    ]
    for cat, sch in dict.fromkeys([*named, *sorted((t[0], t[1]) for t in known)]):
        if (
            cat not in plan.catalogs
            and sch != "information_schema"
            and whole(f"{cat}.{sch}.", f"{cat}.{sch}.")
        ):
            plan.schemas.append((cat, sch))
    for p in include:
        parts = p.split(".")
        cat = parts[0]
        if cat in plan.catalogs or (len(parts) > 2 and (cat, parts[1]) in plan.schemas):
            continue
        in_schema = len(parts) > 2 and fixed(parts[1])
        place = f"{cat}.{parts[1]}" if in_schema else cat
        if place not in plan.partly:
            plan.partly.append(place)
        if in_schema and fixed(".".join(parts[2:])) and cfg.scope.matches(p):
            plan.tables.append((cat, parts[1], ".".join(parts[2:])))
    for cat, sch, tab in sorted(known):
        done = cat in plan.catalogs or (cat, sch) in plan.schemas or sch == "information_schema"
        if not done and cfg.scope.matches(f"{cat}.{sch}.{tab}") and not _blocked(out, f"{cat}.{sch}.{tab}"):
            plan.tables.append((cat, sch, tab))
    plan.tables = list(dict.fromkeys(plan.tables))
    return plan


def _blocked(out: list[str], name: str) -> bool:
    return any(fnmatch.fnmatchcase(name.lower(), e.lower()) for e in out)


def _regex(pattern: str) -> str:
    """The pattern for RLIKE. No backslash and no semicolon: a literal character stands in brackets."""
    out = []
    for t in re.findall(r"\*+|\[!?\]?[^\]]*\]|.", pattern.lower(), re.S):
        if t[0] == "*":
            out.append(".*")
        elif t == "?":
            out.append(".")
        elif len(t) > 1:
            out.append("[^" + t[2:] if t.startswith("[!") else t)
        else:
            out.append(t if re.fullmatch(r"\w", t) else "[" + t + "]")
    return "".join(out)


def _any_of(patterns: list[str]) -> str:
    text = "^(" + "|".join(_regex(p) for p in patterns) + ")$"
    return string_literal(text)


def finder_query(cfg: GaiaConfig, plan: ScopePlan, reads: list[str], writes: list[tuple[str, str]]) -> str:
    """One SELECT that writes the grants for every table in scope that isn't granted with its schema or catalog.
    ``reads``: the quoted principals that read. ``writes``: (privilege, quoted principal) for tables that can be
    written. It has no semicolon inside, so the installer can split the script at them."""

    def line(text_before: str, name: str, who: str) -> str:
        return f"concat({string_literal(text_before)}, {name}, {string_literal(f' TO {who}')}, char(59))"

    def q(col: str) -> str:
        return f"'`', replace({col}, '`', '``'), '`'"

    sch = f"concat({q('table_catalog')}, '.', {q('table_schema')})"
    tab = f"concat({q('table_catalog')}, '.', {q('table_schema')}, '.', {q('table_name')})"
    items = [line("GRANT USE SCHEMA ON SCHEMA ", sch, w) for w in reads]
    items += [line("GRANT SELECT ON TABLE ", tab, w) for w in reads]
    for priv, w in writes:
        text = line(f"GRANT {priv} ON TABLE ", tab, w)
        items.append(
            f"CASE WHEN table_type IN ('MANAGED', 'EXTERNAL') THEN {text} END" if "MODIFY" in priv else text
        )
    name = "lower(concat(table_catalog, '.', table_schema, '.', table_name))"
    cats = list(dict.fromkeys(p.split(".")[0] for p in plan.partly))
    where = [
        f"lower(table_catalog) IN ({', '.join(string_literal(c.lower()) for c in cats)})",
        "table_schema <> 'information_schema'",
        f"{name} RLIKE {_any_of([p for p in cfg.scope.include if p.split('.')[0].lower() in cats])}",
    ]
    if out := [*left_out(cfg), f"{cfg.state.catalog}.{cfg.state.schema_}.*"]:
        where.append(f"NOT {name} RLIKE {_any_of(out)}")
    if done := [f"{c}.{s}.*" for c, s in plan.schemas if c in cats]:
        where.append(f"NOT {name} RLIKE {_any_of(done)}")
    return (
        f"SELECT DISTINCT line AS {FINDER_COLUMN} FROM (SELECT explode(array(\n  "
        + ",\n  ".join(items)
        + "\n)) AS line FROM system.information_schema.tables WHERE "
        + "\n  AND ".join(where)
        + "\n) WHERE line IS NOT NULL ORDER BY 1;"
    )


def writes_into(cfg: GaiaConfig) -> list[str]:
    """Schemas Gaia creates tables in, where its grants cover the whole schema."""
    made = cfg.homes(cfg.mapping.target_schema)
    p = cfg.pipelines
    pipes = []
    if p.dev_schema or p.prod_schema or "pipelines" in cfg.modules:
        pipes = [*(cfg.pipeline_dev_schema(b) for b in made or [""]), *cfg.prod_schemas()]
    views = [*cfg.homes(cfg.semantics.metric_view_schema), *cfg.homes(cfg.quality.corrected_schema)]
    return [s for s in dict.fromkeys([*made, *pipes, *views]) if s]


def also_opened(cfg: GaiaConfig, tables: Iterable[str] = ()) -> list[str]:
    """Tables the scope leaves out that Gaia can read all the same, because it writes to their schema and Databricks
    has no grant for "only the tables Gaia made here". A pattern stands for those Gaia doesn't know by name."""
    out: list[str] = []
    known = list(tables)
    excluded = left_out(cfg)
    for place in writes_into(cfg):
        for e in excluded:
            if not overlap(e, f"{place}.*"):
                continue
            hits = [t for t in known if t.lower().startswith(f"{place.lower()}.") and _blocked([e], t)]
            out += hits or [f"any table in {place} that matches {e}"]
    return list(dict.fromkeys(out))
