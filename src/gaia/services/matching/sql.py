"""The statements that match records: one record per key, who shares what, and which groups that makes.

Everything runs where the data is, as one SELECT without temporary tables, because nothing may be created
before the rules are approved. A group is found by passing the smallest record id along shared values; each
round uses the round before it once, so more rounds cost more time but not more reads.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource
from gaia.services.matching import normal
from gaia.services.matching.normal import lit
from gaia.services.matching.paths import BadPath, Step, dotted, resolve

MAX_VALUES = 20  # values of one field kept per record
STRONG = ("id", "name", "email", "phone")  # what says who or what a record is; a country doesn't
SIMILAR = 0.8


@dataclass
class Limits:
    shared: int = 50  # a value more records than this share identifies nothing
    repeated: int = 5  # the same, inside one table


@dataclass
class Matcher:
    """The SQL for one plan. ``tables`` is each asset's SQL name, ``columns`` its column types; ``same`` and
    ``apart`` are the pairs people decided."""

    set_id: str
    plan: MatchPlan
    tables: Mapping[str, str]
    columns: Mapping[str, Mapping[str, str]]
    same: Sequence[tuple[str, str]] = ()
    apart: Sequence[tuple[str, str]] = ()
    limits: Limits = field(default_factory=Limits)

    # -- one record per key ------------------------------------------------------------------------------
    def _key_steps(self, s: MatchSource) -> list[Step]:
        return [resolve(self.columns[s.asset], k) for k in s.key]

    def _items(self, s: MatchSource) -> tuple[str, ...] | None:
        """The list whose elements are the records, when the key is inside one."""
        inside = {k.row for k in self._key_steps(s) if k.listed}
        if len(inside) > 1:
            raise BadPath(f"the key of {s.asset} reads two different lists")
        return next(iter(inside), None)

    def rows_from(self, s: MatchSource) -> str:
        at = self._items(s)
        view = f" LATERAL VIEW explode({dotted('t', at)}) x AS e" if at else ""
        return f"{self.tables[s.asset]} t{view}"

    def _one(self, step: Step, at: tuple[str, ...] | None) -> str | None:
        """The value itself, or None when ``step`` holds several."""
        if not step.listed:
            return dotted("t", step.row)
        return dotted("e", step.item) if step.row == at else None

    def key_sql(self, s: MatchSource) -> list[str]:
        at, out = self._items(s), []
        for name, step in zip(s.key, self._key_steps(s), strict=True):
            one = self._one(step, at)
            if one is None:
                raise BadPath(f"{name} in {s.asset} holds several values, so it can't be a key")
            out.append(f"nullif(trim({normal.as_text(one, step.kind, 'id')}), '')")
        return out

    def record_id(self, s: MatchSource, parts: Sequence[str]) -> str:
        """A hash of the set, the table and the key. It doesn't show the key, but someone who knows the set and
        can guess keys can check a guess, so it is a stand-in for the key and not anonymous."""
        sized = ", ".join(f"length({p}), ':', {p}" for p in parts)
        return f"sha2(concat({lit(f'{self.set_id}|{s.asset.lower()}|')}, {sized}), 256)"

    def values_sql(self, s: MatchSource, f: MatchField, *, raw: bool = False, both: bool = False) -> str:
        """The field's values in one row, as a list of text (``raw``: as they are, for a person to read;
        ``both``: the comparable form, then the exact spelling)."""
        cols, at = f.columns.get(s.asset) or [], self._items(s)
        if not cols:
            return "CAST(array() AS ARRAY<STRING>)"
        steps = [resolve(self.columns[s.asset], c) for c in cols]
        single = [self._one(k, at) for k in steps]
        if len(steps) > 1:
            if any(x is None for x in single):
                raise BadPath(f"{f.name}: a list can't be joined with other columns")
            texts = [normal.as_text(str(x), k.kind, f.kind) for x, k in zip(single, steps, strict=True)]
            found = f"array(concat_ws(' ', {', '.join(texts)}))"
        elif single[0] is not None:
            found = f"array({normal.as_text(single[0], steps[0].kind, f.kind)})"
        else:
            step = steps[0]
            value = normal.as_text(dotted("v", step.item), step.kind, f.kind)
            found = f"transform(coalesce({dotted('t', step.row)}, array()), v -> {value})"
        if raw:
            return found
        blank = "v IS NOT NULL AND v <> ''"
        own_key = {c.lower() for c in cols} <= {k.lower() for k in s.key}
        if self.plan.ignore and not own_key:
            words = {w for p in self.plan.ignore for w in _spellings(p)}
            blank += f" AND v NOT IN ({', '.join(lit(w) for w in sorted(words))})" if words else ""
        if both:
            found = f"transform({found}, w -> named_struct('v', {normal.normal('w', f.kind)}, 'x', {normal.exact('w')}))"
            blank = blank.replace("v ", "b.v ")
            return f"transform(filter({found}, b -> {blank}), b -> concat(b.v, {normal.BOTH}, b.x))"
        return f"filter(transform({found}, v -> {normal.normal('v', f.kind)}), v -> {blank})"

    def _source(self, i: int, s: MatchSource) -> str:
        keys = self.key_sql(s)
        cols = [f"{k} AS k{j}" for j, k in enumerate(keys)]
        cols += [
            f"{self.values_sql(s, f, both=f.kind == 'id')} AS f{j}" for j, f in enumerate(self.plan.fields)
        ]
        names = [f"k{j}" for j in range(len(keys))]
        shown = (
            names[0]
            if len(names) == 1
            else f"to_json(struct({', '.join(f'k{j} AS {_q(k)}' for j, k in enumerate(s.key))}))"
        )
        several = "slice(array_sort(array_distinct(flatten(collect_set({c})))), 1, {n})"
        fields = []
        for j, f in enumerate(self.plan.fields):
            got = several.format(c=f"f{j}", n=MAX_VALUES)
            if f.kind == "id":
                fields.append(f"{got} AS e{j}")
                got = f"array_distinct(transform({got}, v -> {_loose('v')}))"
            fields.append(f"{got} AS f{j}")
        return (
            f"SELECT {i} AS src, {self.record_id(s, names)} AS rid, {shown} AS source_key, {', '.join(fields)} "
            f"FROM (SELECT {', '.join(cols)} FROM {self.rows_from(s)}) "
            f"WHERE {' AND '.join(f'{n} IS NOT NULL' for n in names)} GROUP BY {', '.join(names)}"
        )

    def records(self) -> str:
        return " UNION ALL ".join(f"({self._source(i, s)})" for i, s in enumerate(self.plan.sources))

    # -- who shares what ---------------------------------------------------------------------------------
    def _tokens(self, rule: MatchRule) -> str:
        """A list with one entry per combination of the rule's values: ``t`` what is compared, and ``r`` the same
        with identifiers as they are spelled."""
        parts = sorted(rule.parts, key=lambda p: p.how == "similar")  # the similar one, if any, goes last
        names = [f.name for f in self.plan.fields]
        ids = [f.kind == "id" for f in self.plan.fields]
        lists: list[str] = []
        compared: list[str] = []
        spelled: list[str] = []
        seen_similar = False
        for p in parts:
            j = names.index(p.field)
            col, v = f"f{j}", f"v{len(lists)}"
            if p.how == "exact":
                lists.append(f"e{j}" if ids[j] else col)
                compared.append(_loose(v) if ids[j] else v)
                spelled.append(v)
            elif not seen_similar:
                compared.append(v)
                spelled.append(v)
                seen_similar = True
                lists.append(f"flatten(transform({col}, v -> {normal.blocks('v')}))")
        t, r = (", '|', ".join(f"length({x}), ':', {x}" for x in xs) for xs in (compared, spelled))
        out = f"named_struct('t', concat({t}), 'r', concat({r}))"
        for i in reversed(range(len(lists))):
            out = f"transform({lists[i]}, v{i} -> {out})"
            if i < len(lists) - 1:
                out = f"flatten({out})"
        return out

    def shares(self, outcome: str) -> str:
        """(src, rid, rule, tok, n, most, spelled): every value a rule looks at, with how many records share it
        in all and in the table that repeats it most.

        Identifiers are compared without case, punctuation and leading zeros. Where one table itself tells two
        records apart by just that (1.5 and 15, or ids whose case matters), a rule that joins without asking
        compares the exact spelling instead (``spelled``)."""
        wanted = [(i, r) for i, r in enumerate(self.plan.rules) if r.outcome == outcome]
        if not wanted:
            return "SELECT 0 AS src, '' AS rid, 0 AS rule, '' AS tok, 0 AS n, 0 AS most, false AS spelled WHERE false"
        arrays = ", ".join(
            f"transform({self._tokens(r)}, x -> named_struct('rule', {i}, 't', x.t, 'r', x.r))"
            for i, r in wanted
        )
        per = ", ".join(
            f"sum(CASE WHEN src = {i} THEN 1 ELSE 0 END) OVER w" for i in range(len(self.plan.sources))
        )
        used = {p.field for _, r in wanted for p in r.parts if p.how == "exact"}
        seen = f"SELECT src, rid, explode(concat({arrays})) AS x FROM recs"
        if outcome == "same" and any(f.kind == "id" and f.name in used for f in self.plan.fields):
            rows = (
                "SELECT DISTINCT src, rid, rule, CASE WHEN spelled THEN concat(t, '=', r) ELSE t END AS tok, spelled "
                "FROM (SELECT *, max(two) OVER (PARTITION BY rule, t) AS spelled FROM ("
                "SELECT *, min(rid) OVER v <> max(rid) OVER v AND min(r) OVER v <> max(r) OVER v AS two FROM ("
                f"SELECT DISTINCT src, rid, x.rule AS rule, x.t AS t, x.r AS r FROM ({seen})) "
                "WINDOW v AS (PARTITION BY rule, t, src)))"
            )
        else:
            rows = f"SELECT DISTINCT src, rid, x.rule AS rule, x.t AS tok, false AS spelled FROM ({seen})"
        return (
            f"SELECT src, rid, rule, tok, count(*) OVER w AS n, greatest({per}) AS most, spelled FROM ({rows}) "
            "WINDOW w AS (PARTITION BY rule, tok)"
        )

    def _links(self) -> str:
        """(rid, tok, rule): records that share a value under a rule for the same thing, and the pairs people
        said are the same (rule -1)."""
        lim = self.limits
        sql = (
            f"SELECT rid, concat(rule, '#', tok) AS tok, rule FROM ({self.shares('same')}) "
            f"WHERE n BETWEEN 2 AND {lim.shared} AND most <= {lim.repeated}"
        )
        if self.same:
            pairs = ", ".join(f"({lit(r)}, {lit(f'p#{a}{b}')})" for a, b in self.same for r in (a, b))
            sql += (
                f" UNION ALL SELECT p.rid, p.tok, -1 AS rule FROM VALUES {pairs} AS p(rid, tok) "
                "LEFT SEMI JOIN recs r ON r.rid = p.rid"
            )
        return sql

    def _spread(self, rounds: int) -> str:
        """(rid, tok, rule, lbl) after ``rounds`` of passing the smallest record id along shared values."""
        sql = "SELECT rid, tok, rule, rid AS lbl FROM links"
        for _ in range(rounds):
            sql = (
                "SELECT rid, tok, rule, min(near) OVER (PARTITION BY rid) AS lbl FROM "
                f"(SELECT rid, tok, rule, min(lbl) OVER (PARTITION BY tok) AS near FROM ({sql}))"
            )
        return sql

    def base(self, rounds: int, overrides: Mapping[str, str] | None = None) -> str:
        """``recs``, ``links``, ``spread`` and ``lab`` (rid -> group) as the start of a statement."""
        lab = "SELECT rid, min(lbl) AS lbl FROM spread GROUP BY rid"
        joins, label = f" LEFT JOIN ({lab}) g ON g.rid = r.rid", "coalesce(g.lbl, r.rid)"
        if overrides:
            vals = ", ".join(f"({lit(a)}, {lit(b)})" for a, b in sorted(overrides.items()))
            joins += f" LEFT JOIN (SELECT * FROM VALUES {vals} AS v(rid, lbl)) o ON o.rid = r.rid"
            label = "coalesce(o.lbl, g.lbl, r.rid)"
        return (
            f"WITH recs AS ({self.records()}), links AS ({self._links()}), spread AS ({self._spread(rounds)}), "
            f"lab AS (SELECT r.src, r.rid, r.source_key, {label} AS lbl FROM recs r{joins})"
        )

    # -- questions about the result ----------------------------------------------------------------------
    def count_sources(self, s: MatchSource) -> str:
        keys = self.key_sql(s)
        blank = " OR ".join(f"{k} IS NULL" for k in keys)
        return (
            f"SELECT count(*) AS n, sum(CASE WHEN {blank} THEN 1 ELSE 0 END) AS blank, "
            f"count(DISTINCT {', '.join(keys)}) AS records FROM {self.rows_from(s)}"
        )

    def filled(self) -> str:
        cols = ", ".join(
            f"sum(CASE WHEN size(f{j}) > 0 THEN 1 ELSE 0 END) AS f{j}, "
            f"avg(CASE WHEN size(f{j}) > 0 THEN size(f{j}) END) AS s{j}"
            for j in range(len(self.plan.fields))
        )
        return f"WITH recs AS ({self.records()}) SELECT src, count(*) AS n, {cols} FROM recs GROUP BY src"

    def unsettled(self, rounds: int) -> str:
        return (
            f"{self.base(rounds)} SELECT count(*) AS n FROM "
            "(SELECT tok FROM spread GROUP BY tok HAVING min(lbl) <> max(lbl))"
        )

    def group_counts(self, rounds: int, overrides: Mapping[str, str] | None) -> str:
        return (
            f"{self.base(rounds, overrides)} SELECT count(*) AS things, max(n) AS largest, "
            "sum(CASE WHEN srcs > 1 THEN 1 ELSE 0 END) AS across, "
            "sum(CASE WHEN srcs > 1 THEN n ELSE 0 END) AS records_across, "
            "sum(n - srcs) AS repeats FROM "
            "(SELECT lbl, count(*) AS n, count(DISTINCT src) AS srcs FROM lab GROUP BY lbl)"
        )

    def rule_counts(self) -> str:
        """What each rule for the same thing finds, and how many values were too common to use."""
        lim = self.limits
        ok = f"n BETWEEN 2 AND {lim.shared} AND most <= {lim.repeated}"
        return (
            f"WITH recs AS ({self.records()}) SELECT rule, "
            f"count(DISTINCT CASE WHEN {ok} AND n > most THEN rid END) AS records, "
            f"count(DISTINCT CASE WHEN NOT ({ok}) AND n > 1 THEN tok END) AS too_common, "
            "count(DISTINCT CASE WHEN spelled THEN tok END) AS spelled "
            f"FROM ({self.shares('same')}) GROUP BY rule"
        )

    def _used(self) -> str:
        """(rule, rid, lbl, two, across): the links that hold in the groups as they end up, so without the pairs that
        are kept apart. ``across``: the value is shared with a record of another table in the same group."""
        return (
            "SELECT k.rule, k.rid, l.lbl, min(l.rid) OVER w <> max(l.rid) OVER w AS two, "
            "min(l.src) OVER w <> max(l.src) OVER w AS across FROM links k JOIN lab l ON l.rid = k.rid "
            "WINDOW w AS (PARTITION BY k.tok, l.lbl)"
        )

    def rule_records(self, rounds: int, overrides: Mapping[str, str] | None) -> str:
        """How many records each rule matches in another table once the pairs kept apart are apart."""
        return (
            f"{self.base(rounds, overrides)} SELECT rule, count(DISTINCT rid) AS n FROM ({self._used()}) "
            "WHERE across GROUP BY rule"
        )

    def groups(self, rounds: int, overrides: Mapping[str, str] | None, most: int, skip: int) -> str:
        """One row per record of every group of two or more, ``most`` groups after ``skip``: the largest first, and of
        those the ones whose records differ most.
        For each field ``v`` says whether all records of the group that have a value share one. No value is read."""
        n = len(self.plan.fields)
        lists = "".join(
            f", collect_list(CASE WHEN size(r.f{j}) > 0 THEN r.f{j} END) AS c{j}" for j in range(n)
        )
        said = "".join(
            f", CASE WHEN size(c{j}) < 2 THEN 'missing' WHEN exists(flatten(c{j}), v -> "
            f"forall(c{j}, x -> array_contains(x, v))) THEN 'same' ELSE 'different' END AS v{j}"
            for j in range(n)
        )
        off = " + ".join(f"CASE WHEN v{j} = 'different' THEN 1 ELSE 0 END" for j in range(n)) or "0"
        return (
            f"{self.base(rounds, overrides)}, "
            f"agree AS (SELECT lbl, n{said} FROM (SELECT l.lbl, count(*) AS n{lists} FROM lab l "
            "JOIN recs r ON r.rid = l.rid GROUP BY l.lbl HAVING count(*) > 1)), "
            "page AS (SELECT * FROM (SELECT *, count(*) OVER () AS total, "
            f"row_number() OVER (ORDER BY n DESC, {off} DESC, lbl) AS at FROM agree) "
            f"WHERE at > {skip} AND at <= {skip + most}), "
            "why AS (SELECT lbl, array_join(array_sort(collect_set(CAST(rule AS STRING))), ',') AS rules FROM "
            f"({self._used()}) WHERE two GROUP BY lbl) "
            f"SELECT p.at, p.total, l.src, l.rid, w.rules{''.join(f', p.v{j}' for j in range(n))} FROM page p "
            "JOIN lab l ON l.lbl = p.lbl LEFT JOIN why w ON w.lbl = p.lbl "
            "ORDER BY p.at, l.src, l.source_key, l.rid"
        )

    def _alike(self, j: int) -> str:
        f = self.plan.fields[j]
        if f.kind not in ("name", "text"):
            return "0"
        both = f"flatten(transform(slice(a.f{j}, 1, 5), x -> transform(slice(b.f{j}, 1, 5), y -> {normal.similarity('x', 'y')})))"  # fmt: skip
        return f"coalesce(array_max({both}), 0)"

    def _verdict(self, j: int) -> str:
        return (
            f"CASE WHEN size(a.f{j}) = 0 OR size(b.f{j}) = 0 THEN 'missing' "
            f"WHEN arrays_overlap(a.f{j}, b.f{j}) THEN 'same' WHEN {self._alike(j)} >= {SIMILAR} THEN 'similar' "
            "ELSE 'different' END"
        )

    def joined(self, sample: int) -> str:
        """Pairs a rule joins across tables (up to ``sample`` for each rule) and how every field compares."""
        lim = self.limits
        verdicts = ", ".join(self._verdict(j) for j in range(len(self.plan.fields)))
        return (
            f"WITH recs AS ({self.records()}), s AS (SELECT * FROM ({self.shares('same')}) "
            f"WHERE n BETWEEN 2 AND {lim.shared} AND most <= {lim.repeated}), "
            "p AS (SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY rule ORDER BY l, r) AS k FROM "
            "(SELECT DISTINCT x.rule, x.src AS ls, y.src AS rs, x.rid AS l, y.rid AS r FROM s x JOIN s y "
            f"ON x.rule = y.rule AND x.tok = y.tok AND x.src < y.src)) WHERE k <= {sample}) "
            f"SELECT p.rule, p.ls, p.rs, p.l, p.r, array({verdicts}) AS v "
            "FROM p JOIN recs a ON a.rid = p.l JOIN recs b ON b.rid = p.r"
        )

    def contradicted(
        self,
        rules: Mapping[int, tuple[Sequence[int], Sequence[int], int]],
        mute: Collection[tuple[int, int, int]],
        most: int,
    ) -> str:
        """Pairs that share a number and nothing else. ``rules``: rule -> (its other fields, those of them that say
        who it is, how many have to differ). None of the others agrees, and one of the second kind differs.
        ``mute``: (field, table, table) that says nothing about these two tables."""

        def off(j: int) -> str:
            quiet = [f" AND NOT (ls = {a} AND rs = {b})" for f, a, b in sorted(mute) if f == j]
            return f"(v[{j}] = 'different'{''.join(quiet)})"

        def none(other: Sequence[int]) -> str:
            return " AND ".join(f"v[{j}] IN ('missing', 'different')" for j in other)

        wanted = " OR ".join(
            f"(rule = {i} AND {none(other)} AND ({' OR '.join(off(j) for j in who)}) "
            f"AND {' + '.join(f'CASE WHEN {off(j)} THEN 1 ELSE 0 END' for j in other)} >= {need})"
            for i, (other, who, need) in rules.items()
        )
        lim = self.limits
        verdicts = ", ".join(self._verdict(j) for j in range(len(self.plan.fields)))
        return (
            f"WITH recs AS ({self.records()}), s AS (SELECT * FROM ({self.shares('same')}) "
            f"WHERE n BETWEEN 2 AND {lim.shared} AND most <= {lim.repeated}), "
            "p AS (SELECT DISTINCT x.rule, x.src AS ls, y.src AS rs, x.rid AS l, y.rid AS r FROM s x JOIN s y "
            "ON x.rule = y.rule AND x.tok = y.tok AND x.src < y.src) "
            f"SELECT * FROM (SELECT p.rule, p.ls, p.rs, p.l, p.r, array({verdicts}) AS v "
            f"FROM p JOIN recs a ON a.rid = p.l JOIN recs b ON b.rid = p.r) WHERE {wanted} "
            f"ORDER BY rule, l, r LIMIT {most}"
        )

    def torn(self, rounds: int) -> str:
        """The links of every group that holds two records a person said are different."""
        vals = ", ".join(f"({lit(a)}, {lit(b)})" for a, b in self.apart)
        return (
            f"{self.base(rounds)}, bad AS (SELECT DISTINCT a.lbl FROM VALUES {vals} AS d(l, r) "
            "JOIN lab a ON a.rid = d.l JOIN lab b ON b.rid = d.r WHERE a.lbl = b.lbl) "
            "SELECT DISTINCT s.lbl, s.rid, s.tok, s.rule FROM spread s JOIN bad ON bad.lbl = s.lbl"
        )

    def loose(self, rounds: int) -> str:
        """The links of every group that ``rounds`` didn't settle: a long chain of records."""
        return (
            f"{self.base(rounds)}, far AS (SELECT tok FROM spread GROUP BY tok HAVING min(lbl) <> max(lbl)), "
            "bad AS (SELECT DISTINCT s.lbl FROM spread s JOIN far ON far.tok = s.tok) "
            "SELECT DISTINCT s.lbl, s.rid, s.tok, s.rule FROM spread s JOIN bad ON bad.lbl = s.lbl"
        )

    def lost(self) -> str:
        """How many answers are about records that aren't there any more."""
        pairs = ", ".join(f"({lit(a)}, {lit(b)})" for a, b in (*self.same, *self.apart))
        return (
            f"WITH recs AS ({self.records()}) SELECT count(*) AS n FROM VALUES {pairs} AS p(l, r) "
            "LEFT JOIN (SELECT rid FROM recs) a ON a.rid = p.l LEFT JOIN (SELECT rid FROM recs) b ON b.rid = p.r "
            "WHERE a.rid IS NULL OR b.rid IS NULL"
        )

    def unclear(self, rounds: int, overrides: Mapping[str, str] | None, keep: int) -> str:
        """The pairs a person has to decide, the likeliest first, one for each two groups."""
        lim, names = self.limits, [f.name for f in self.plan.fields]
        hits = []
        for i, r in enumerate(self.plan.rules):
            if r.outcome != "ask":
                continue
            ok = [
                f"alike[{names.index(p.field)}] >= {SIMILAR}" if p.how == "similar" else
                f"v[{names.index(p.field)}] = 'same'"
                for p in r.parts
            ]  # fmt: skip
            hits.append(f"(rule = {i} AND {' AND '.join(ok)})")
        n = len(names)
        verdicts = ", ".join(self._verdict(j) for j in range(n))
        alike = ", ".join(
            f"CASE WHEN arrays_overlap(a.f{j}, b.f{j}) THEN 1.0D ELSE CAST({self._alike(j)} AS DOUBLE) END"
            for j in range(n)
        )
        closest = [j for j in range(n) if self.plan.fields[j].kind in ("name", "text")]
        top = "greatest(0.0D, " + ", ".join(f"alike[{j}]" for j in closest or [0]) + ")"
        more = " + ".join(
            f"CASE v[{j}] WHEN 'same' THEN 0.05 WHEN 'different' THEN "
            f"{-0.15 if f.kind in ('id', 'email', 'phone') else -0.03} ELSE 0 END"
            for j, f in enumerate(self.plan.fields)
        )
        apart = ""
        if self.apart:
            vals = ", ".join(f"({lit(a)}, {lit(b)})" for a, b in self.apart)
            apart = (
                " LEFT ANTI JOIN (SELECT least(a.lbl, b.lbl) AS x, greatest(a.lbl, b.lbl) AS y FROM VALUES "
                f"{vals} AS d(l, r) JOIN lab a ON a.rid = d.l JOIN lab b ON b.rid = d.r) d "
                "ON d.x = least(q.gl, q.gr) AND d.y = greatest(q.gl, q.gr)"
            )
        return (
            f"{self.base(rounds, overrides)}, s AS (SELECT * FROM ({self.shares('ask')}) "
            f"WHERE n BETWEEN 2 AND {lim.shared}), "
            "p AS (SELECT DISTINCT x.rule, x.src AS ls, y.src AS rs, x.rid AS l, y.rid AS r FROM s x JOIN s y "
            "ON x.rule = y.rule AND x.tok = y.tok AND x.src < y.src), "
            "q AS (SELECT p.*, g.lbl AS gl, h.lbl AS gr FROM p JOIN lab g ON g.rid = p.l JOIN lab h ON h.rid = p.r "
            "WHERE g.lbl <> h.lbl), "
            f"c AS (SELECT q.rule, q.ls, q.rs, q.l, q.r, q.gl, q.gr, array({verdicts}) AS v, "
            f"array({alike}) AS alike FROM q JOIN recs a ON a.rid = q.l JOIN recs b ON b.rid = q.r{apart}), "
            f"d AS (SELECT *, least(0.99, greatest(0.01, {top} * 0.9 + {more})) AS score FROM c "
            f"WHERE {' OR '.join(hits) or 'false'}), "
            "e AS (SELECT *, row_number() OVER (PARTITION BY least(gl, gr), greatest(gl, gr) "
            "ORDER BY score DESC, l, r, rule) AS k FROM d) "
            "SELECT rule, ls, rs, l, r, v, CAST(score AS DOUBLE) AS score, count(*) OVER () AS total "
            f"FROM e WHERE k = 1 ORDER BY score DESC, l, r LIMIT {keep}"
        )

    # -- the table ---------------------------------------------------------------------------------------
    def result(
        self, rounds: int, overrides: Mapping[str, str] | None, batch: str, previous: str | None
    ) -> str:
        """One row per record. A group keeps the match id most of its records had before, so ids that people
        and reports already use don't change when a record is added."""
        srcs = ", ".join(
            f"({i}, {lit(s.asset)}, {lit(s.system or s.asset)})" for i, s in enumerate(self.plan.sources)
        )
        rules = ", ".join(f"({i}, {lit(r.label())})" for i, r in enumerate(self.plan.rules))
        rules += f", (-1, {lit('decided by a person')})"
        keep, old = "", "CAST(NULL AS STRING)"
        if previous:
            old = "k.match_id"
            keep = (
                ", votes AS (SELECT lab.lbl, o.match_id, count(*) AS n FROM lab "
                f"JOIN {previous} o ON o.record_id = lab.rid GROUP BY lab.lbl, o.match_id), "
                "best AS (SELECT *, row_number() OVER (PARTITION BY lbl ORDER BY n DESC, match_id) AS a FROM votes), "
                "kept AS (SELECT lbl, match_id FROM (SELECT *, row_number() OVER (PARTITION BY match_id "
                "ORDER BY n DESC, lbl) AS b FROM best WHERE a = 1) WHERE b = 1)"
            )
        return (
            f"{self.base(rounds, overrides)}{keep}, "
            f"why AS (SELECT l.rid, array_join(array_sort(collect_set(n.label)), '; ') AS label FROM links l "
            f"JOIN VALUES {rules} AS n(rule, label) ON n.rule = l.rule GROUP BY l.rid) "
            f"SELECT coalesce({old}, left(sha2(concat(lab.lbl, {lit(batch)}), 256), 32)) AS match_id, "
            "t.system AS source_system, t.asset AS source_table, lab.source_key, "
            "count(*) OVER (PARTITION BY lab.lbl) AS records_matched, "
            "CASE WHEN count(*) OVER (PARTITION BY lab.lbl) > 1 THEN w.label END AS matched_by, "
            "lab.rid AS record_id, current_timestamp() AS updated_at "
            f"FROM lab JOIN VALUES {srcs} AS t(src, asset, system) ON t.src = lab.src "
            f"LEFT JOIN why w ON w.rid = lab.rid{' LEFT JOIN kept k ON k.lbl = lab.lbl' if previous else ''}"
        )

    def show(self, s: MatchSource, rid: str, more: Sequence[str] = ()) -> str:
        """One record's values as they are in the table, for the person who decides. ``more``: columns the rules
        don't use, which help to recognize it."""
        fields = [*self.plan.fields, *(MatchField(name=c, columns={s.asset: [c]}) for c in more)]
        keys = self.key_sql(s)
        cols = [f"{k} AS k{j}" for j, k in enumerate(keys)]
        cols += [f"{self.values_sql(s, f, raw=True)} AS f{j}" for j, f in enumerate(fields)]
        got = ", ".join(
            f"slice(array_distinct(flatten(collect_set(f{j}))), 1, 5) AS f{j}" for j in range(len(fields))
        )
        names = [f"k{j}" for j in range(len(keys))]
        return (
            f"SELECT {', '.join(f'max({n}) AS {n}' for n in names)}, count(*) AS n, {got} "
            f"FROM (SELECT {', '.join(cols)} FROM {self.rows_from(s)}) "
            f"WHERE {self.record_id(s, names)} = {lit(rid)}"
        )

    def labels(self, s: MatchSource, rids: Sequence[str]) -> str:
        """The keys of several records, to tell them apart in a list."""
        keys = self.key_sql(s)
        names = [f"k{j}" for j in range(len(keys))]
        return (
            f"SELECT DISTINCT {self.record_id(s, names)} AS rid, {', '.join(names)} "
            f"FROM (SELECT {', '.join(f'{k} AS {n}' for k, n in zip(keys, names, strict=True))} "
            f"FROM {self.rows_from(s)}) WHERE {self.record_id(s, names)} IN ({', '.join(lit(r) for r in rids)})"
        )

    def facts(self) -> str:
        """For each field in each table: how many records and values it has, and whether its numbers could be
        ones a system hands out by counting (``ints`` of the values, from ``lo`` to ``hi``)."""
        arrays = ", ".join(
            f"transform(f{j}, x -> named_struct('f', {j}, 'x', x))" for j in range(len(self.plan.fields))
        )
        return (
            f"WITH recs AS ({self.records()}) SELECT f, src, count(DISTINCT rid) AS n, {counting('x')} "
            f"FROM (SELECT src, rid, x.f AS f, x.x AS x FROM (SELECT src, rid, explode(concat({arrays})) AS x "
            "FROM recs)) GROUP BY f, src"
        )

    def overlaps(self) -> str:
        """How many keys each two tables share, by the fields that hold their keys."""
        names = [f"f{j}" for j in range(len(self.plan.fields))]
        arrays = ", ".join(
            f"transform({c}, x -> named_struct('f', {j}, 'x', x))" for j, c in enumerate(names)
        )
        return (
            f"WITH recs AS ({self.records()}), d AS (SELECT src, x.f AS f, x.x AS x, count(DISTINCT rid) AS n "
            f"FROM (SELECT src, rid, explode(concat({arrays})) AS x FROM recs) GROUP BY src, x.f, x.x) "
            "SELECT a.f, a.src AS l, b.src AS r, sum(a.n) AS ln, sum(b.n) AS rn FROM d a JOIN d b "
            "ON a.f = b.f AND a.x = b.x AND a.src < b.src GROUP BY a.f, a.src, b.src"
        )


def counting(v: str) -> str:
    """The columns ``running`` judges, for the values ``v`` of a group."""
    digits = f"regexp_replace({v}, '[^0-9]', '')"
    n = f"CASE WHEN length({digits}) BETWEEN 1 AND 18 THEN CAST({digits} AS BIGINT) END"
    return (
        f"count(DISTINCT {v}) AS vals, count(DISTINCT {n}) AS ints, min({n}) AS lo, max({n}) AS hi, "
        f"avg(length({_loose(v)})) AS size, "
        f"avg(CASE WHEN {_loose(v)} RLIKE '[^0-9]' THEN 1.0 ELSE 0.0 END) AS lettered"
    )


def running(r: Mapping[str, Any], share: int = 1) -> bool:
    """Whether the values look handed out one after the other (1, 2, 3 or S-001, S-002). Two systems that both
    count share such values by chance; they don't share scattered ones."""
    if not r["ints"] or int(r["ints"]) < 0.9 * int(r["vals"]):
        return False
    return int(r["hi"]) - int(r["lo"]) < 3 * int(r["ints"]) * share + 100


def _loose(v: str) -> str:
    return f"substring_index({v}, {normal.BOTH}, 1)"


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _spellings(word: str) -> set[str]:
    """How a placeholder may read once it is an identifier or a name."""
    plain = "".join(c if c.isalnum() else " " for c in word.lower()).split()
    return {word.strip().lower(), "".join(plain), " ".join(plain), " ".join(sorted(plain))} - {""}
