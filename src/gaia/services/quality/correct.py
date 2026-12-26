"""Corrections for bad data (D-209): Gaia drafts one, a person approves it, and it can always be taken back.

After a check, each failing rule whose bad values have an evident right value gets a drafted correction, tried
together with every approved rule of the table. When the right value isn't evident Gaia says why and drafts
nothing: a person can still say what it should be (``propose_own``).

Nothing is written to the loaded table, or to the system it came from. An approved correction goes into a view
beside the table, in the schema an admin picked (``quality.corrected_schema``), which keeps every row's loaded
values in ``_gaia_original``. ``sync`` builds that view from what is approved now, so undoing or retiring a
correction builds it again without it.

Nothing here names a column, a code or a format of a particular company: what a value should be comes from the
rule, the other values, the other rows, or a person.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import CrosswalkResponse, RuleSpec
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.rule_words import share as part
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity, column_value
from gaia.services.platform_writes import platform_write
from gaia.services.profiling import _lit, _q
from gaia.services.quality import origin
from gaia.services.quality.advice import too_many
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.quality.correct_sql import (
    GUARDS,
    NEW,
    STEP_WORDS,
    Correction,
    NotCorrectable,
    changes,
    comparable,
    day_or_time,
    fails,
    is_scalar,
    is_text,
    preview_sql,
    problem_with,
    select_sql,
    step_words,
    tidy_sql,
)
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset
from gaia.services.quality.fix import NUMERIC, _n, _plain, _quoted

if TYPE_CHECKING:
    from gaia.llm.gateway import Gateway

log = logging.getLogger(__name__)

ITEM = "dq_correction"
TABLE = "gaia_dq_corrections"
CORRECTED = "gaia_dq_corrected"
GAIA = "gaia:dq-run"
PUBLISHER = "gaia:publisher"
MAX_VALUES = 200  # more different bad values than this and they can't be looked at one by one
MAX_ASKED = 60
MAX_FILL_COLUMNS = 8
MAX_FILL_OFFERED = 40  # columns counted in one read when a person fills blanks by hand
PREVIEW = 8
SURE_CHANCE = 10.0  # how many agreements beyond chance prove that one column decides another
APPROVED = (Status.APPROVED.value, Status.PUBLISHED.value)
OFF = (Status.REJECTED.value, Status.RETIRED.value)

NO_SCHEMA = (
    "Pick where corrected tables go first: Settings → Modules → Data quality. Gaia never changes the loaded "
    "table, so it needs a place for the corrected one."
)


@dataclass
class Draft:
    fix: Correction
    title: str
    summary: str
    rationale: str
    confidence: float
    left: str = ""  # what it leaves, and why


@dataclass
class Unsure:
    why: str
    leftover: list[dict[str, Any]] = field(default_factory=list)  # values a model may be asked about


Found = tuple[Draft | None, Unsure | None]


def ready(g: Gaia) -> bool:
    return bool(g.cfg.quality.draft_corrections) and installed(g)


def installed(g: Gaia) -> bool:
    return bool(g.store.table_exists(TABLE)) and bool(g.store.table_exists(CORRECTED))


def fix_hash(rule_id: str, c: Correction) -> str:
    """What the correction does. The usual range a swap goes by comes from today's rows and moves with each load, so
    it isn't a part of it: a person who turned the swap down turned it down for good."""
    params = {k: v for k, v in c.params.items() if (c.kind, k) != ("swap", "near")}
    text = items.dumps([rule_id, c.kind, (c.column or "").lower(), params])
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def from_row(r: Row) -> Correction:
    return Correction(r["kind"], r.get("column_name"), items.loads(r["params_json"], {}), r.get("data_type"))


def active(g: Gaia, asset_id: str) -> list[Row]:
    """The approved corrections of a table, in the order they were approved."""
    rows = g.store.select(TABLE, {"asset_id": asset_id, "is_current": True, "status": list(APPROVED)})
    return sorted(rows, key=lambda r: (str(r.get("reviewed_at") or ""), str(r["correction_id"])))


def usable(schema: TableSchema, rows: Sequence[Row]) -> tuple[list[Row], dict[str, str]]:
    """The corrections that still fit the table, and why the others don't."""
    good: list[Row] = []
    bad: dict[str, str] = {}
    for r in rows:
        try:
            select_sql(schema, "x", [from_row(r)])
            good.append(r)
        except (NotCorrectable, RuleCompileError, ValueError) as e:
            bad[str(r["correction_id"])] = str(e)
    return good, bad


# Drafting: one function per kind of rule --------------------------------------------------------------------
_JOINER = re.compile(r"(?<=[^\W\d_])[\s\-_./]+(?=\w)|(?<=\d)[\s\-_./]+(?=[^\W\d_])")
_WHOLE = re.compile(r"\d+(\.0+)?")
NOTHING = {"", "n/a", "#n/a", "null", "(null)", "<null>", "nan", "-", "--", "?", "."}


def _keys(v: str) -> tuple[str, str, str]:
    """``v`` as people write the same thing: case and spaces aside; joiners between words aside; and a whole
    number without its leading zeros. Signs, and dots between digits, always count."""
    a = " ".join(v.split()).casefold()
    b = _JOINER.sub("", a)
    c = str(int(a.split(".")[0])) if _WHOLE.fullmatch(a) and a.isascii() else b
    return a, b, c


def match(value: str, allowed: Sequence[str]) -> str | None:
    """The one allowed value ``value`` is another spelling of. None when there is none, or more than one."""
    mine = _keys(value)
    for i in range(3):
        hits = {x for x in allowed if mine[i] and _keys(x)[i] == mine[i]}
        if hits:
            return hits.pop() if len(hits) == 1 else None
    return None


def _bad_values(g: Gaia, source: str, col: str, fail: str) -> list[tuple[str, int]] | None:
    rows = g.engine.sql(
        f"SELECT CAST({_q(col)} AS STRING) AS v, COUNT(*) AS n FROM {source} WHERE {fail} "
        f"GROUP BY 1 ORDER BY n DESC, v LIMIT {MAX_VALUES + 1}"
    )
    if len(rows) > MAX_VALUES:
        return None
    return [(str(r["v"]), int(r["n"])) for r in rows if r["v"] is not None]


PERSONAL_WHY = "The column holds personal data, so Gaia doesn't look at its values one by one."
UNCHECKED_WHY = (  # D-210: nothing shows that the column isn't personal, so a person has to say
    "Gaia can't tell whether this column holds personal data, so it doesn't look at its values one by one. If it "
    "isn't personal, approve the column's meaning with personal data set to No."
)


@dataclass
class _Case:
    """One failing rule on one table, as the drafting functions see it. ``source`` already has the approved
    corrections applied, so a draft is only about what is still wrong."""

    g: Gaia
    asset: AssetRef
    schema: TableSchema
    source: str
    res: RuleResult
    stats: dict[str, float]
    sens: Sensitivity
    new_codes: frozenset[str] = frozenset()  # values Gaia also suggests the rule should accept

    @property
    def spec(self) -> RuleSpec:
        return self.res.spec

    @property
    def col(self) -> ColumnSchema:
        c = self.schema.column(str(self.spec.column))
        if c is None:
            raise NotCorrectable("The rule's column isn't in the table any more.")
        return c

    def sensitive(self, c: ColumnSchema | None = None) -> bool:
        return bool(self.sens.verdict(self.asset.asset_id, c or self.col).sensitive)

    def hidden(self) -> str:
        """Why Gaia doesn't work with this column's values, or "" when it does."""
        v = self.sens.verdict(self.asset.asset_id, self.col)
        return (UNCHECKED_WHY if v.unchecked else PERSONAL_WHY) if v.sensitive else ""

    def fix(self, kind: str, params: dict[str, Any]) -> Correction:
        return Correction(kind, self.col.name, params, self.col.data_type)

    def guard(self) -> dict[str, Any]:
        return self.spec.model_dump(exclude={"description", "severity"})


def _pairs(m: dict[str, str | None]) -> list[list[str | None]]:
    return [[a, m[a]] for a in sorted(m)]


def _replace(
    case: _Case, pairs: dict[str, str | None], counts: dict[str, int], why: str, sure: float
) -> Draft:
    col = case.col.name
    n = sum(counts[v] for v in pairs)
    # The values themselves are only in the preview, which not everyone may see
    blanks = sum(1 for b in pairs.values() if b is None)
    said = []
    if named := len(pairs) - blanks:
        said.append(f"Write {_n(named, 'value')} the way the rule expects")
    if blanks:
        said.append(
            f"{'leave' if said else 'Leave'} {_n(blanks, 'value that means', 'values that mean')} nothing blank"
        )
    return Draft(
        case.fix("replace", {"map": _pairs(pairs)}),
        f"Correct {col} in {case.asset.table}",
        f"{', and '.join(said)}. {_n(n, 'row')}.",
        why,
        sure,
    )


def _spellings(case: _Case, allowed: Sequence[str]) -> Found:
    """Bad values that are one allowed value written differently, or a word for nothing."""
    if hidden := case.hidden():
        return None, Unsure(hidden)
    vals = _bad_values(case.g, case.source, case.col.name, fails(case.spec, case.schema, case.col.name))
    return _match_all(case, vals, {v: match(v, allowed) for v, _ in vals or []})


def _match_all(case: _Case, vals: list[tuple[str, int]] | None, to: dict[str, str | None]) -> Found:
    if vals is None:
        return None, Unsure(
            f"More than {MAX_VALUES} different values fail, so this looks like a problem in how the column is "
            "loaded and not like single mistakes."
        )
    if not _plain(case.g, [v for v, _ in vals]):
        return None, Unsure("Some of the values look like personal data, so Gaia doesn't work with them.")
    counts = dict(vals)
    pairs: dict[str, str | None] = {v: t for v, t in to.items() if t is not None}
    pairs |= {v: None for v in counts if v not in pairs and v.strip().casefold() in NOTHING}
    rest: list[dict[str, Any]] = [{"value": v, "rows": n} for v, n in vals if v not in pairs]
    why = None
    if rest:
        names = _quoted([str(r["value"]) for r in rest])
        one = len(rest) == 1
        why = (
            f"Gaia can't tell what {names} should be: {'it isn' if one else 'they aren'}'t another way to write "
            "a value the rule accepts."
        )
        if case.new_codes & {str(r["value"]) for r in rest}:
            why += " Common ones may be new codes, which is Gaia's other suggestion for this rule."
    left = Unsure(why, rest) if why else None
    if not pairs:
        return None, left
    reason = (
        "Each of these is the same as exactly one accepted value once capitals, spaces, dashes and leading zeros "
        "are set aside."
        if any(t for t in pairs.values())
        else "These are ways to write that nothing is known."
    )
    return _replace(case, pairs, counts, reason, 0.95), left


def _accepted_values(case: _Case) -> Found:
    return _spellings(case, [str(v) for v in case.spec.params.get("values") or []])


def _referential(case: _Case) -> Found:
    if hidden := case.hidden():
        return None, Unsure(hidden)
    p, g = case.spec.params, case.g
    ref = AssetRef.parse(str(p["ref_asset"]))
    there, key, col = g.engine.table_name(ref), _q(str(p["ref_column"])), _q(case.col.name)

    def norm(x: str) -> str:  # the same idea as ``_keys``, where a table too big to read can be matched
        t = f"lower(trim({x}))"
        whole = f"regexp_replace(regexp_replace({t}, '[.]0+$', ''), '^0+(?=[0-9])', '')"
        return f"(CASE WHEN {t} RLIKE '^[0-9]+([.]0+)?$' THEN {whole} ELSE {t} END)"

    rows = g.engine.sql(
        f"SELECT f.v, MAX(f.n) AS n, COUNT(DISTINCT r.k) AS hits, MIN(r.k) AS k FROM ("
        f"SELECT CAST(t.{col} AS STRING) AS v, COUNT(*) AS n FROM {case.source} t LEFT ANTI JOIN "
        f"(SELECT DISTINCT {key} AS k FROM {there}) x ON t.{col} = x.k WHERE t.{col} IS NOT NULL "
        f"GROUP BY 1 ORDER BY n DESC LIMIT {MAX_VALUES + 1}) f LEFT JOIN "
        f"(SELECT DISTINCT CAST({key} AS STRING) AS k FROM {there}) r ON {norm('f.v')} = {norm('r.k')} "
        "GROUP BY f.v ORDER BY n DESC, f.v"
    )
    vals = None if len(rows) > MAX_VALUES else [(str(r["v"]), int(r["n"])) for r in rows]
    to = {str(r["v"]): (str(r["k"]) if int(r["hits"]) == 1 else None) for r in rows}
    if vals and not any(to.values()) and not any(v.strip().casefold() in NOTHING for v, _ in vals):
        return None, Unsure(
            f"{_n(len(vals), 'value')} in {case.col.name} {'is' if len(vals) == 1 else 'are'} missing from "
            f"{ref.table}. Either the rows there are missing or these values are wrong, and the data doesn't say which."
        )
    return _match_all(case, vals, to)


_PIPES: tuple[tuple[str, ...], ...] = (
    ("trim",),
    ("trim", "single_spaces"),
    ("trim", "upper"),
    ("trim", "lower"),
    ("trim", "single_spaces", "upper"),
    ("trim", "single_spaces", "lower"),
    ("trim", "strip_separators"),
    ("trim", "strip_separators", "upper"),
    ("trim", "strip_separators", "lower"),
)


def _tidy_words(steps: Sequence[str]) -> str:
    said = [step_words(s) for s in steps]
    if len(said) > 1 and steps[0] == "trim" and steps[1] == "strip_separators":
        said = said[1:]
    out = said[0] if len(said) == 1 else ", ".join(said[:-1]) + " and " + said[-1]
    return out[:1].upper() + out[1:]


def _date_shape(rule: str) -> str | None:
    """How a pattern wants a date, when it takes one that starts with the year."""
    try:
        rx = re.compile(rule)
    except re.error:
        return None
    if rx.search("2024-03-25") and not rx.search("20240325") and not rx.search("25/03/2024"):
        return "iso"
    if rx.search("20240325") and not rx.search("2024-03-25") and not rx.search("98765432x"):
        return "compact" if not rx.search("99999999") or _whole_date(rule) else None
    return None


def _whole_date(rule: str) -> bool:
    return bool(re.search(r"\(\?:?19\|20|20\\d", rule))


def _pattern(case: _Case) -> Found:
    if not is_text(case.col.data_type):
        return None, Unsure(
            f"{case.col.name} isn't a text column, so there is no other way to write the values."
        )
    g, text = case.g, f"CAST({_q(case.col.name)} AS STRING)"
    bad = fails(case.spec, case.schema, case.col.name)
    pipes = [list(p) for p in _PIPES]
    orders: list[str] = []
    shape = _date_shape(str(case.spec.params.get("regex") or "")) if case.spec.type == "pattern" else None
    if shape:
        pipes += [["trim", f"date:{o}:{shape}"] for o in ("ymd", "mdy", "dmy")]
    made = [f"{tidy_sql(text, p)} AS `{NEW}{i}`" for i, p in enumerate(pipes)]
    fixed = [
        f"SUM(CASE WHEN `{NEW}{i}` IS NOT NULL AND NOT {fails(case.spec, case.schema, f'{NEW}{i}')} THEN 1 ELSE 0 END) AS f{i}"
        for i in range(len(pipes))
    ]
    # Which part of 03/04/2024 is the month shows only in values where one part is over 12, anywhere in the column
    two = r"^\s*(\d{1,2})[-/.](\d{1,2})[-/.]\d{4}"
    first, second = (f"try_cast(regexp_extract({text}, {_lit(two)}, {i}) AS INT)" for i in (1, 2))
    got = g.engine.sql(
        f"SELECT {', '.join(fixed)} FROM (SELECT {', '.join(made)} FROM {case.source} WHERE {bad})"
    )[0]
    done = [int(got[f"f{i}"] or 0) for i in range(len(pipes))]
    if shape:
        r = g.engine.sql(
            f"SELECT MAX(CASE WHEN {first} > 12 THEN 1 ELSE 0 END) AS a, MAX(CASE WHEN {second} > 12 THEN 1 ELSE 0 END) AS b "
            f"FROM {case.source}"
        )[0]
        day_first, month_first = bool(r["a"]), bool(r["b"])
        orders = (
            ["ymd"]
            + (["dmy"] if day_first and not month_first else [])
            + (["mdy"] if month_first and not day_first else [])
        )
    allowed = [
        i for i, p in enumerate(pipes) if not p[-1].startswith("date:") or p[-1].split(":")[1] in orders
    ]
    best = sorted(allowed, key=lambda k: -done[k])[0]  # the simplest of the best
    total = case.res.rows_failed
    why = _pattern_why(case, pipes, done, orders, total - done[best])
    if not done[best]:
        return None, Unsure(why)
    steps, words = pipes[best], _tidy_words(pipes[best])
    draft = Draft(
        case.fix("tidy", {"steps": steps, "guard": case.guard()}),
        f"Correct {case.col.name} in {case.asset.table}",
        f"{words} in values that break the rule. {_n(done[best], 'row')}.",
        "Only the way the value is written changes. Gaia keeps the change where the result obeys the rule, and "
        "leaves every other value as it was loaded.",
        0.95 if not steps[-1].startswith("date:") or steps[-1].startswith("date:ymd") else 0.85,
    )
    return draft, Unsure(why) if total > done[best] else None


def _pattern_why(case: _Case, pipes: list[list[str]], done: list[int], orders: list[str], left: int) -> str:
    dates = [n for p, n in zip(pipes, done, strict=True) if p[-1].startswith(("date:mdy", "date:dmy"))]
    if any(dates) and len(orders) < 2:
        return (
            "Some values are dates like 03/04/2024, and nothing in the column shows whether the day or the month "
            "comes first."
        )
    width = fixed_width(case.spec)
    if width:  # a count, which shows no value
        short = case.g.engine.sql(
            f"SELECT COUNT(*) AS n FROM {case.source} WHERE {fails(case.spec, case.schema, case.col.name)} AND "
            f"trim(CAST({_q(case.col.name)} AS STRING)) RLIKE '^[0-9]{{1,{width - 1}}}$'"
        )[0]["n"]
        if short:
            return (
                f"{_n(int(short), 'row has', 'rows have')} fewer than {width} digits. Zeros in front may have been "
                "lost when the data was loaded, or digits may be missing. If it is the zeros, use Correct it yourself."
            )
    return f"{_n(left, 'row holds a value', 'rows hold values')} that writing differently doesn't make right."


def fixed_width(spec: RuleSpec) -> int | None:
    """N when the pattern takes N digits and no other number of digits."""
    if spec.type != "pattern":
        return None
    try:
        rx = re.compile(str(spec.params.get("regex") or ""))
    except re.error:
        return None
    takes = [n for n in range(1, 25) if rx.search("0" + "1" * (n - 1))]
    return takes[0] if len(takes) == 1 and takes[0] > 1 else None


def _max_length(case: _Case) -> Found:
    found, _ = _pattern(case) if is_text(case.col.data_type) else (None, None)
    if found is not None and set(found.fix.params["steps"]) <= {"trim", "single_spaces"}:
        return found, None
    return None, Unsure("The values are too long, and cutting them off would lose what they say.")


def _not_null(case: _Case) -> Found:
    """A blank is filled only from a column that always goes with the same value, beyond what chance explains."""
    g, col = case.g, case.col
    nothing = Unsure(
        f"Nothing else in the table shows what {col.name} should be in these rows. Whoever loads the table can "
        "say whether the value was lost on the way or never entered."
    )
    if not is_scalar(col.data_type) or col.data_type.lower().startswith(("float", "double")):
        return None, nothing
    blank = bool(case.spec.params.get("treat_blank_as_null"))
    text = f"trim(CAST({_q(col.name)} AS STRING))"
    v = f"(CASE WHEN {text} = '' THEN NULL ELSE {_q(col.name)} END)" if blank else _q(col.name)
    s = g.engine.sql(
        f"SELECT SUM(n) AS n, SUM(CAST(n AS DOUBLE) * n) AS nn, COUNT(*) AS d FROM (SELECT COUNT(*) AS n "
        f"FROM {case.source} WHERE {v} IS NOT NULL GROUP BY {v})"
    )[0]
    if not s["n"] or int(s["d"]) < 2:
        return None, nothing
    same_by_chance = float(s["nn"]) / float(s["n"]) ** 2
    rows = max(case.stats.get("row_count", 0.0), 1.0)

    def distinct(c: ColumnSchema) -> float:
        return case.stats.get(f"distinct:{c.name}", 0.0)

    others = [
        c
        for c in case.schema.columns
        if c.name != col.name
        and is_scalar(c.data_type)
        and not c.data_type.lower().startswith(("float", "double", "boolean", "timestamp"))
        and 2 <= distinct(c) <= rows / 2
    ]
    best: tuple[int, ColumnSchema, int] | None = None
    for c in sorted(others, key=distinct, reverse=True)[:MAX_FILL_COLUMNS]:
        r = g.engine.sql(
            f"SELECT MAX(d) AS most, SUM(CASE WHEN k >= 2 THEN k - 1 ELSE 0 END) AS repeats, "
            f"SUM(CASE WHEN k >= 2 THEN blanks ELSE 0 END) AS fills FROM (SELECT COUNT(DISTINCT {v}) AS d, "
            f"COUNT({v}) AS k, SUM(CASE WHEN {v} IS NULL THEN 1 ELSE 0 END) AS blanks FROM {case.source} "
            f"WHERE {_q(c.name)} IS NOT NULL GROUP BY {_q(c.name)})"
        )[0]
        fills = int(r["fills"] or 0)
        agree = int(r["repeats"] or 0)
        proven = int(r["most"] or 0) == 1 and agree * (1 - same_by_chance) >= SURE_CHANCE
        if proven and fills > (best[0] if best else 0):
            best = (fills, c, agree)
    if best is None:
        return None, nothing
    fills, c, agree = best
    left = case.res.rows_failed - fills
    return Draft(
        case.fix("fill", {"from": c.name, "blank_text": blank}),
        f"Fill in {col.name} in {case.asset.table}",
        f"Fill blanks in {col.name} from other rows with the same {c.name}. {_n(fills, 'row')}.",
        f"Rows with the same {c.name} always have the same {col.name}, with no exception in the table "
        f"({_n(agree, 'repeat')}). A blank whose {c.name} has no such row, or more than one answer, stays blank.",
        0.85,
    ), (
        Unsure(f"{_n(left, 'more blank')} in {col.name} can't be worked out from the other rows.")
        if left > 0
        else None
    )


def _unique(case: _Case) -> Found:
    p = case.spec.params
    keys = [str(case.spec.column)] if case.spec.type == "unique" else [str(c) for c in p.get("columns") or []]
    named = ", ".join(keys)
    if not comparable(case.schema):
        return None, Unsure(f"Rows share the same {named}, and the table has columns that can't be compared.")
    cols = ", ".join(_q(c.name) for c in case.schema.columns)
    there = " AND ".join(f"{_q(k)} IS NOT NULL" for k in keys)
    copies = int(
        case.g.engine.sql(
            f"SELECT COALESCE(SUM(n - 1), 0) AS copies FROM (SELECT COUNT(*) AS n FROM {case.source} "
            f"WHERE {there} GROUP BY {cols})"
        )[0]["copies"]
    )
    left = case.res.rows_failed - copies
    why = (
        Unsure(
            f"{_n(left, 'row repeats', 'rows repeat')} a {named} with different values in other columns, and "
            "nothing in the table shows which one is right."
        )
        if left > 0
        else None
    )
    if copies <= 0:
        return None, why
    return Draft(
        Correction("drop_copies", None, {"key": keys}),
        f"Drop exact copies in {case.asset.table}",
        f"Keep one of rows that are the same in every column. {_n(copies, 'copy', 'copies')} dropped.",
        f"These rows share the same {named} and nothing in them differs, so no information is lost.",
        0.95,
    ), why


TYPICAL = (
    1 / 3
)  # of the failing rows, turned round, this many must be in the middle half: a real swap brings half there
OPPOSITE = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}


def _as_number(c: ColumnSchema) -> str | None:
    """A date, a time or a number as one a usual range can be worked out for. None for anything else."""
    number = f"CAST({_q(c.name)} AS DOUBLE)" if c.data_type.lower().startswith(NUMERIC) else None
    return day_or_time(c) or number


def _comparison(case: _Case) -> Found:
    """Which of two columns that contradict each other is more likely wrong, or that the rule itself is. Two dates
    that were entered the wrong way round are swapped. For the rest Gaia says what it would look at first and why:
    the data doesn't show the right value. Only counts are read, never a value, so it works for hidden columns too."""
    p, n = case.spec.params, case.res.rows_failed
    left = case.schema.column(str(p.get("left") or case.spec.column))
    right = case.schema.column(str(p.get("right")))
    op = str(p.get("op", ">="))
    if left is None or right is None or not n:
        return None, Unsure(_CANT["column_comparison"])
    share = n / max(case.res.rows_checked, 1)
    wrong = too_many(n, case.res.rows_checked, case.g.cfg.quality.max_dryrun_fail_rate)
    good = part(case.res.rows_checked - n, case.res.rows_checked)
    holds = f"The rule holds in {good} of the rows, so it looks right and the rows look wrong."
    many = (
        f"{share:.0%} of the rows break this rule, too many to be mistakes, so the rule itself is probably wrong. "
        "Look at some rows, then change or retire the rule."
    )
    a, b = _as_number(left), _as_number(right)
    if a is None or b is None:
        return None, Unsure(many if wrong else _CANT["column_comparison"])
    q = lambda x: f"percentile_approx(CASE WHEN ok THEN {x} END, array(0.01, 0.99))"  # noqa: E731
    out = lambda x: f"SUM(CASE WHEN NOT ok AND ({x} < u.q{x}[0] OR {x} > u.q{x}[1]) THEN 1 ELSE 0 END)"  # noqa: E731
    rows = (
        f"SELECT a, b, a - b AS d, l {'<>' if op == '!=' else op} r AS ok, l = r AS same FROM "
        f"(SELECT {_q(left.name)} AS l, {_q(right.name)} AS r, {a} AS a, {b} AS b FROM {case.source}) "
        "WHERE a IS NOT NULL AND b IS NOT NULL"
    )
    r = case.g.engine.sql(
        f"WITH t AS ({rows}), u AS (SELECT {q('a')} AS qa, {q('b')} AS qb, {q('d')} AS qd, "
        "percentile_approx(CASE WHEN ok THEN d END, array(0.25, 0.75)) AS mid FROM t) "
        f"SELECT SUM(CASE WHEN NOT ok THEN 1 ELSE 0 END) AS f, {out('a')} AS a, {out('b')} AS b, "
        "SUM(CASE WHEN NOT ok AND same THEN 1 ELSE 0 END) AS same, "
        "SUM(CASE WHEN NOT ok AND -d BETWEEN u.qd[0] AND u.qd[1] THEN 1 ELSE 0 END) AS swapped, "
        "SUM(CASE WHEN NOT ok AND -d BETWEEN u.mid[0] AND u.mid[1] THEN 1 ELSE 0 END) AS typical, "
        "MIN(u.qd[0]) AS lo, MIN(u.qd[1]) AS hi FROM t CROSS JOIN u"
    )[0]
    f, off_a, off_b = (int(r[k] or 0) for k in ("f", "a", "b"))
    if not f:  # only blanks fail it
        return None, Unsure("One of the two columns is blank in these rows, so there is nothing to compare.")
    if op in (">", "<") and int(r["same"] or 0) >= 0.9 * f:
        return None, Unsure(
            f"{left.name} and {right.name} are equal in {_all(int(r['same']), f)}, so the rule is probably too "
            "strict: it should allow equal values."
        )
    if wrong:
        return None, Unsure(many)
    if times := _times(case, left, right, op, f):
        return None, Unsure(f"{times} {holds}")
    for col, other, mine, theirs in ((left, right, off_a, off_b), (right, left, off_b, off_a)):
        if mine >= 0.5 * f and mine >= 2 * theirs:
            return None, Unsure(
                f"{col.name} is more likely wrong than {other.name}: it is outside its usual range in "
                f"{_all(mine, f)}. {holds} Correct {col.name} where it is loaded."
            )
    # Where the difference is usually anything from an hour to two days, almost any two values look usual the other way
    # round. Swapped ones also lie where most differences are, not only somewhere in that range.
    if op in OPPOSITE and int(r["swapped"] or 0) >= 0.8 * f and int(r["typical"] or 0) >= max(1, TYPICAL * f):
        s = int(r["swapped"])
        seen = (
            f"The other way round, the difference between {left.name} and {right.name} is a usual one in {_all(s, f)}. "
            f"{holds}"
        )
        if not (cant := _no_swap(case, left, right)):
            near = {"with": right.name, "op": op, "near": [float(r["lo"]), float(r["hi"])]}
            rest = (
                f"In {_n(f - s, 'other row')} swapping them doesn't give a usual result, so Gaia can't tell which date "
                "is wrong. Ask whoever enters these dates."
                if f > s
                else ""
            )
            return Draft(
                Correction("swap", left.name, near, left.data_type),
                f"Swap {left.name} and {right.name} where they are the wrong way round",
                f"Swap {left.name} and {right.name} in {_n(s, 'row')} where the two look entered the wrong way round.",
                seen,
                0.85,
                rest,
            ), Unsure(rest) if rest else None
        return None, Unsure(
            f"{left.name} and {right.name} are probably swapped in these rows. {seen} {cant} Correct them where they "
            "are loaded."
        )
    if op in OPPOSITE and (s := int(r["swapped"] or 0)) >= 0.5 * f:
        holds += (
            f" In {_all(s, f)} the two could be entered the wrong way round, "
            + (
                "and that is too few"
                if s < 0.8 * f
                else "but the differences that gives aren't typical enough"
            )
            + " to say that this is what happened, so Gaia doesn't swap them."
        )
    first, second = (right, left) if off_b > off_a else (left, right)
    return None, Unsure(
        f"{holds} "
        + (
            f"{first.name} is a little more likely wrong than {second.name}: it is outside its usual range more often."
            if off_a != off_b
            else f"Each value is a usual one, so nothing singles out one column. Check {first.name} first, because the "
            f"rule is about {first.name}."
        )
    )


def _no_swap(case: _Case, left: ColumnSchema, right: ColumnSchema) -> str:
    """Why Gaia doesn't draft the swap of two columns itself, or ""."""
    if day_or_time(left) is None or left.data_type.lower() != right.data_type.lower():
        return "Gaia swaps only two dates of the same kind by itself."
    if case.sensitive(left) or case.sensitive(right):
        return "One of the two is hidden as personal data, so Gaia doesn't change them by itself."
    return ""


def swapped(row: Row) -> list[str]:
    """The two columns a swap changes, else []."""
    other = items.loads(row.get("params_json"), {}).get("with") if row.get("kind") == "swap" else None
    return [str(row["column_name"]), str(other)] if other else []


SAME_TIMES = 0.6  # of the failing rows: that many with one and the same factor is a calculation, not mistakes


def _times(case: _Case, left: ColumnSchema, right: ColumnSchema, op: str, failing: int) -> str:
    """The bigger of two amounts that is always the same number of times the other: whatever works it out does that,
    and the two aren't swapped. "" when there is no such factor."""
    if failing < 3 or not all(c.data_type.lower().startswith(NUMERIC) for c in (left, right)):
        return ""
    a, b = (f"CAST({_q(c.name)} AS DOUBLE)" for c in (left, right))
    big, small, x, y = (left, right, a, b) if op in ("<", "<=") else (right, left, b, a)
    rows = case.g.engine.sql(
        f"SELECT ROUND({x} / {y}, 3) AS k, COUNT(*) AS n FROM {case.source} "
        f"WHERE NOT ({_q(left.name)} {op} {_q(right.name)}) AND {y} <> 0 GROUP BY 1 ORDER BY n DESC, k LIMIT 1"
    )
    if not rows or rows[0]["k"] is None or int(rows[0]["n"]) < SAME_TIMES * failing:
        return ""
    k = float(rows[0]["k"])
    if k <= 1:
        return ""
    hidden = any(case.sens.verdict(case.asset.asset_id, c).sensitive for c in (left, right))
    how = "the same number of" if hidden else f"{k:g}"
    return (
        f"{big.name} is {how} times {small.name} in {_all(int(rows[0]['n']), failing)}, so it is worked out wrong "
        f"where it is loaded. Look at that calculation first."
    )


def _all(n: int, of: int) -> str:
    return (
        ("the failing row" if of == 1 else f"all {of:,} failing rows")
        if n >= of
        else f"{n:,} of the {of:,} failing rows"
    )


_BY_TYPE: dict[str, Callable[[_Case], Found]] = {
    "accepted_values": _accepted_values,
    "referential": _referential,
    "pattern": _pattern,
    "max_length": _max_length,
    "not_null": _not_null,
    "unique": _unique,
    "unique_combination": _unique,
    "column_comparison": _comparison,
}
_CANT = {
    "range": "The values are outside the range, and the data doesn't show what they should have been.",
    "not_future": "The dates are in the future, and the data doesn't show what they should have been.",
    "column_comparison": "Two columns contradict each other, and the data doesn't show which one is wrong.",
    "freshness": "The table hasn't been loaded recently enough. That is fixed where it is loaded, not in its values.",
    "row_count_change": "The number of rows changed a lot. That is fixed where the table is loaded, not in its values.",
    "custom_sql": "This rule has its own SQL, so Gaia can't tell which value is wrong.",
}


def still_failing(failed: int, used: Sequence[Row], o: Row | None) -> int:
    """Of the ``failed`` rows of the loaded table, those the approved corrections ``used`` leave wrong. The last
    check counted them in the corrected copy; until it has, each correction's own try says what it settled."""
    since = str((o or {}).get("created_at") or "")
    counted = items.loads(o["detail_json"], {}).get("left") if o else None
    new = [c for c in used if counted is None or str(c.get("reviewed_at") or "") > since]
    start = failed if counted is None else int(counted)
    settled = sum(max(0, int(c["before_failed"] or 0) - int(c["after_failed"] or 0)) for c in new)
    return min(failed, max(0, start - settled))


# Trying a draft ---------------------------------------------------------------------------------------------
def _to_run(results: Sequence[RuleResult]) -> list[RuleToRun]:
    return [RuleToRun(r.rule_id, r.version, r.spec) for r in results]


def corrected_from(schema: TableSchema, table: str, fixes: Sequence[Correction]) -> str:
    return f"({select_sql(schema, table, fixes)})" if fixes else table


def copies_dropped(g: Gaia, row: Row) -> str:
    """The query for the copies a ``drop_copies`` correction takes out, as the table's other corrections leave it."""
    asset = AssetRef.parse(str(row["asset_id"]))
    schema = g.collector.describe(asset)
    good, _ = usable(schema, active(g, asset.asset_id))
    done = [from_row(r) for r in good if r["correction_id"] != row["correction_id"]]
    source = corrected_from(schema, g.engine.table_name(asset), done)
    names = [_q(c.name) for c in schema.columns]
    keys = [_q(str(k)) for k in from_row(row).params.get("key") or []]
    cols, there = ", ".join(names), " AND ".join(f"{k} IS NOT NULL" for k in keys)
    return (
        f"SELECT {cols} FROM (SELECT {cols}, ROW_NUMBER() OVER (PARTITION BY {cols} ORDER BY {keys[0]}) AS _gaia_rn "
        f"FROM {source}) WHERE _gaia_rn > 1 AND {there}"
    )


def rows_of(g: Gaia, row: Row) -> tuple[list[dict[str, Any]], int]:
    """Some of the rows a waiting correction changes, and how many it changes, as the table's other corrections leave them. Empty for one that
    takes whole rows out."""
    from gaia.services.quality.executor import rows_changed

    fix = from_row(row)
    if not fix.column:
        return [], 0
    asset = AssetRef.parse(str(row["asset_id"]))
    schema = g.collector.describe(asset)
    good, _ = usable(schema, active(g, asset.asset_id))
    done = [from_row(r) for r in good if r["correction_id"] != row["correction_id"]]
    inner, new = changes(schema, corrected_from(schema, g.engine.table_name(asset), done), fix)
    return rows_changed(g, schema, asset, inner, new)


@dataclass
class Trial:
    before: int
    after: int
    preview: list[dict[str, Any]]
    changed: int
    not_tried: int


def try_out(
    g: Gaia,
    asset: AssetRef,
    schema: TableSchema,
    table: str,
    done: Sequence[Correction],
    fix: Correction,
    now: Sequence[RuleResult],
    rule_id: str,
) -> Trial:
    """The table with the approved corrections and this one, held against every approved rule. Raises
    ``NotCorrectable`` when it helps nothing or makes another rule worse."""
    source = corrected_from(schema, table, [*done, fix])
    ev = evaluate_asset(
        g, asset, _to_run(now), schema=schema, table=source, with_stats=False, with_samples=False
    )
    was, new = {r.rule_id: r for r in now}, {r.rule_id: r for r in ev.results}
    compared = [r for r in was if not was[r].error and not new[r].error]
    if rule_id not in compared:
        raise NotCorrectable("Gaia couldn't check the rule on the corrected table.")
    a, b = was[rule_id].rows_failed, new[rule_id].rows_failed
    for r in compared:
        if (
            r != rule_id
            and new[r].rows_failed > was[r].rows_failed
            and was[r].spec.type != "row_count_change"
        ):
            what = was[r].spec.description or r.split(":", 1)[-1].replace("_", " ")
            raise NotCorrectable(f"It would break another rule: {what}")
    if b >= a:
        raise NotCorrectable("It wouldn't make any failing row right.")
    preview: list[dict[str, Any]] = []
    changed = a - b
    if fix.column:
        rows = g.engine.sql(preview_sql(schema, corrected_from(schema, table, done), fix, PREVIEW))
        changed = int(rows[0]["total"]) if rows else 0
        sens = Sensitivity(g)
        seen = [
            sens.verdict(asset.asset_id, schema.column(x) or x)
            for x in (fix.column, fix.params.get("with"))
            if x
        ]
        hide = next((v for v in seen if v.sensitive), seen[0])

        def show(v: Any) -> str | None:
            return column_value(None if v is None else str(v), str(fix.column), hide, g.cfg.privacy)

        preview = [{"was": show(r["was"]), "now": show(r["now"]), "rows": int(r["n"])} for r in rows]
    return Trial(a, b, preview, changed, sum(1 for r in was if new[r].error and not was[r].error))


def _row(case_asset: AssetRef, res: RuleResult, d: Draft, t: Trial, *, by: str) -> Row:
    left = "The rule passes with it." if not t.after else f"{_n(t.after, 'row')} would still fail."
    ev = [
        f"{t.before:,} {'row fails' if t.before == 1 else 'rows fail'} the rule now. "
        + (f"With this correction {t.after:,} still would" if t.after else "With this correction none would"),
        "Every other rule still does as well as before",
    ]
    if t.not_tried:
        ev.append(f"{_n(t.not_tried, 'rule')} with its own SQL couldn't be tried on the corrected table")
    return {
        "asset_id": case_asset.asset_id,
        "column_name": d.fix.column,
        "data_type": d.fix.data_type,
        "rule_id": res.rule_id,
        "rule_version": res.version,
        "kind": d.fix.kind,
        "title": d.title,
        "summary": f"{d.summary} {left}",
        "params_json": items.dumps(d.fix.params),
        "preview_json": items.dumps(t.preview),
        "rows_checked": res.rows_checked,
        "before_failed": t.before,
        "after_failed": t.after,
        "fix_hash": fix_hash(res.rule_id, d.fix),
        "status": Status.PROPOSED.value,
        "confidence": d.confidence,
        "evidence_json": items.dumps(ev),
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


def _for_rule(g: Gaia, rule_id: str, status: Sequence[str]) -> list[Row]:
    return g.store.select(TABLE, {"rule_id": rule_id, "is_current": True, "status": list(status)})


def _by_person(r: Row) -> bool:
    return str(r.get("proposed_by") or "").startswith("user:")


def _propose(g: Gaia, row: Row, *, actor: str, actor_type: ActorType) -> bool:
    """Queue it. The same correction isn't drafted twice, one a person turned down isn't drafted again, and a
    waiting one a person wrote is never replaced."""
    waiting = _for_rule(g, row["rule_id"], items.WAITING)
    if any(_by_person(r) for r in waiting) and not _by_person(row):
        return False

    def alike(r: Row) -> bool:  # worked out again: an earlier version made the stored hash in another way
        return bool(fix_hash(str(r["rule_id"]), from_row(r)) == row["fix_hash"])

    if same := next((r for r in waiting if alike(r)), None):
        keep = ["before_failed", "after_failed", "rows_checked", "summary", "preview_json", "evidence_json"]
        keep += ["params_json", "fix_hash"]  # the usual range these numbers were counted with
        g.store.update(  # today's numbers for the same draft: no decision changes
            TABLE,
            {k: row[k] for k in keep},
            {"correction_id": same["correction_id"], "version": same["version"], "status": same["status"]},
        )
        return False
    if not _by_person(row) and any(alike(r) for r in _for_rule(g, row["rule_id"], OFF)):
        return False
    prev = waiting[0] if waiting else None
    try:
        items.add_version(
            g.store, ITEM, prev, row, actor=actor, actor_type=actor_type, action="propose:correction"
        )
    except items.ChangedMeanwhile:
        if _by_person(row):  # they are told
            raise
        return False  # decided while Gaia worked on it: that stands
    return True


def _drop_stale(g: Gaia, rule_ids: Sequence[str]) -> None:
    """Gaia's own waiting drafts for rules that don't need them any more."""
    for rid in rule_ids:
        for r in _for_rule(g, rid, items.WAITING):
            if not _by_person(r):
                items.set_status(
                    g.store,
                    ITEM,
                    r,
                    Status.SUPERSEDED,
                    actor=GAIA,
                    actor_type=ActorType.SERVICE,
                    check=False,
                    extra={"review_note": "Not needed any more"},
                )


# After a check run ------------------------------------------------------------------------------------------
def _current(
    g: Gaia, asset: AssetRef, results: Sequence[RuleResult]
) -> tuple[TableSchema, str, list[Correction], list[RuleResult]]:
    """The table as its approved corrections leave it: what is still wrong there."""
    schema = g.collector.describe(asset)
    table = g.engine.table_name(asset)
    good, _ = usable(schema, active(g, asset.asset_id))
    done = [from_row(r) for r in good]
    if not done:
        return schema, table, done, list(results)
    ev = evaluate_asset(
        g,
        asset,
        _to_run(results),
        schema=schema,
        table=corrected_from(schema, table, done),
        with_stats=False,
        with_samples=False,
    )
    return schema, table, done, ev.results


def record(
    g: Gaia, asset: AssetRef, results: Sequence[RuleResult], run_id: str, *, stats: dict[str, float]
) -> int:
    """Drafts and origins for what fails on ``asset`` now. Never fails the check run."""
    if not ready(g) or not results:
        return 0
    try:
        return _record(g, asset, results, run_id, stats)
    except Exception as e:
        log.warning("corrections skipped for %s: %s", asset.asset_id, scrub_error(e, 300))
        return 0


def _record(
    g: Gaia, asset: AssetRef, results: Sequence[RuleResult], run_id: str, stats: dict[str, float]
) -> int:
    ids = [r.rule_id for r in results]
    failing = [r for r in results if not r.passed and not r.error]
    old = origin.latest(g, ids)
    if not failing:
        _drop_stale(g, ids)
        origin.forget(g, [i for i in ids if i in old])
        return 0
    schema, table, done, now = _current(g, asset, results)
    source = corrected_from(schema, table, done)
    after = {r.rule_id: r for r in now}
    sens = Sensitivity(g)
    cant = problem_with(schema)
    made, unneeded = 0, [r.rule_id for r in results if r.passed]
    from gaia.services.quality import fix as rule_fix

    suggested = rule_fix.open_for(g, [r.rule_id for r in failing])
    codes = {
        rid: frozenset(str(d["value"]) for f in fs for d in items.loads(f["detail_json"], []) if "value" in d)
        for rid, fs in suggested.items()
    }
    for res in failing:
        left = after[res.rule_id]
        # The same rule failing on as many rows, with the same corrections approved, needs the same answer
        # and as long as the column's values may be used, or not, as before
        c = schema.column(str(res.spec.column)) if res.spec.column else None
        shown = str(c is None or not sens.verdict(asset.asset_id, c).sensitive)
        judged = ["swap"] if res.spec.type == "column_comparison" else []  # what was said before is old
        sign = origin.signature(res, [shown, *judged, *(fix_hash("", x) for x in done)], stats)
        if (o := old.get(res.rule_id)) and o["signature"] == sign:
            continue
        case = _Case(g, asset, schema, source, left, stats, sens, codes.get(res.rule_id, frozenset()))
        why, leftover = "", []
        if left.passed:
            unneeded.append(res.rule_id)
        elif cant:
            why = cant
        else:
            try:
                draft, unsure = draft_for(case)
                if draft is not None:
                    trial = _tried_or_less(case, table, done, draft, now)
                    row = _row(asset, left, draft, trial, by=GAIA)
                    made += _propose(g, row, actor=GAIA, actor_type=ActorType.SERVICE)
                else:
                    unneeded.append(res.rule_id)
                if unsure is not None:
                    why, leftover = unsure.why, unsure.leftover
            except (NotCorrectable, RuleCompileError) as e:
                why = str(e)
                unneeded.append(res.rule_id)
            except Exception as e:
                log.warning("no correction for %s: %s", res.rule_id, scrub_error(e, 300))
                why = "Gaia couldn't work out a correction this time. It tries again with the next check."
                sign = ""
        try:  # where one rule's problem began must not cost the other rules their corrections (D-222)
            count = left.rows_failed if done and not left.error else None
            origin.save(g, asset, schema, res, run_id, sign, stats, sens, why, leftover, count)
        except Exception as e:
            log.warning("no origin for %s: %s", res.rule_id, scrub_error(e, 300))
    _drop_stale(g, unneeded)
    origin.forget(
        g, [i for i in ids if i in old and after[i].passed and i not in {r.rule_id for r in failing}]
    )
    return made


def draft_for(case: _Case) -> Found:
    how = _BY_TYPE.get(case.spec.type)
    if how is None:
        return None, Unsure(_CANT.get(case.spec.type, "Gaia can't tell what the values should be."))
    return how(case)


def _tried_or_less(
    case: _Case, table: str, done: Sequence[Correction], d: Draft, now: Sequence[RuleResult]
) -> Trial:
    """Try the draft; when leaving values blank breaks another rule, try it without those."""
    args = (case.g, case.asset, case.schema, table, done)
    try:
        return try_out(*args, d.fix, now, case.res.rule_id)
    except NotCorrectable:
        pairs = {a: b for a, b in d.fix.params.get("map") or [] if b is not None}
        if d.fix.kind != "replace" or not pairs or len(pairs) == len(d.fix.params["map"]):
            raise
    counts = dict(_bad_values(case.g, case.source, case.col.name, _fail_of(case)) or [])
    less = _replace(case, pairs, {v: counts.get(v, 0) for v in pairs}, d.rationale, d.confidence)
    d.fix, d.summary = less.fix, less.summary
    return try_out(*args, d.fix, now, case.res.rule_id)


def _fail_of(case: _Case) -> str:
    return "true" if case.spec.type == "referential" else fails(case.spec, case.schema, case.col.name)


# With a model, for what the values alone don't show ---------------------------------------------------------
@ai_lineage.scoped
def ask_about(g: Gaia, gateway: Gateway, run_id: str | None = None) -> int:
    """For accepted-value rules with values Gaia couldn't match, ask the model which accepted value each one
    means. It may only pick from the accepted values, or say it doesn't know. A person approves it either way."""
    from gaia.llm.templates import render, versioned

    if not ready(g) or not g.cfg.privacy.send_samples:
        return 0
    made = 0
    for o in origin.unasked(g):
        rid, asset = str(o["rule_id"]), AssetRef.parse(str(o["asset_id"]))
        detail = items.loads(o["detail_json"], {})
        try:
            rows = g.store.select(
                "gaia_dq_rules", {"rule_id": rid, "is_current": True, "status": list(APPROVED)}
            )
            waiting = _for_rule(g, rid, items.WAITING)
            if not rows or rows[0]["rule_type"] != "accepted_values" or any(_by_person(w) for w in waiting):
                origin.asked(g, o, detail)
                continue
            from gaia.services.quality.rules import runnable_rules, spec_from_row

            specs = [
                RuleResult(str(r["rule_id"]), int(r["version"]), spec_from_row(r))
                for r in runnable_rules(g.store, asset.asset_id)
            ]
            schema = g.collector.describe(asset)
            table = g.engine.table_name(asset)
            good, _ = usable(schema, active(g, asset.asset_id))
            done = [from_row(r) for r in good]
            source = corrected_from(schema, table, done)
            now = evaluate_asset(
                g, asset, _to_run(specs), schema=schema, table=source, with_stats=False, with_samples=False
            ).results
            res = next(r for r in now if r.rule_id == rid)
            case = _Case(g, asset, schema, source, res, {}, Sensitivity(g))
            if case.sensitive():
                origin.asked(g, o, detail)
                continue
            accepted = [str(v) for v in res.spec.params.get("values") or []]
            left = detail["leftover"][:MAX_ASKED]
            ctx = {
                "reference_table": f"accepted values of {case.col.name}",
                "source": f"{asset.asset_id}.{case.col.name}",
                "observed": [{"code": v["value"], "rows": v["rows"]} for v in left],
                "target_column": {
                    "name": case.col.name,
                    "description": ", ".join(accepted),
                    "accepted_values": accepted,  # a value may hold a comma itself
                    "rule": res.spec.description,
                },
                "existing": [],
            }
            sent = {
                "tables": [asset.asset_id],
                "columns": [f"{asset.asset_id}.{case.col.name}"],
                "sample_values_sent": len(left) + len(accepted),
            }
            resp = gateway.complete_json(
                "crosswalks", render("crosswalks", ctx, manifest_extra=sent), CrosswalkResponse
            )
            call = getattr(gateway, "last_call", None)
            origin.asked(g, o, detail)
            counts = {str(v["value"]): int(v["rows"]) for v in left}
            picked = {
                v.source_code: v.target_value
                for v in resp.values
                if v.source_code in counts and v.target_value in accepted and v.confidence >= 0.6
            }
            if not picked:
                continue
            sure = min(v.confidence for v in resp.values if v.source_code in picked)
            pairs: dict[str, str | None] = dict(picked)
            for w in waiting:  # one correction for the rule: what was matched, and what the model read
                if w["kind"] == "replace":
                    pairs |= {a: b for a, b in items.loads(w["params_json"], {}).get("map") or []}
            vals = dict(_bad_values(g, source, case.col.name, _fail_of(case)) or [])
            pairs = {a: b for a, b in pairs.items() if a in vals}
            words = "A model read these values and picked from the accepted ones."
            d = _replace(case, pairs, vals, words, sure)
            trial = try_out(g, asset, schema, table, done, d.fix, now, rid)
            by = f"ai:{g.llm_backend.name}:{versioned('crosswalks')}"
            row = _row(asset, res, d, trial, by=by)
            reasons = [f"'{v.source_code}': {v.rationale}" for v in resp.values if v.source_code in picked]
            row["evidence_json"] = items.dumps([*items.loads(row["evidence_json"], []), *reasons[:20]])
            with ai_lineage.drafted_by(call):
                made += _propose(g, row, actor=by, actor_type=ActorType.AI)
            rest = [v for v in detail["leftover"] if v["value"] not in picked]
            origin.answered(g, o, rest)
        except NotCorrectable as e:
            log.info("the model's correction for %s wasn't used: %s", rid, e)
        except Exception as e:
            log.warning("couldn't ask about the values of %s: %s", rid, scrub_error(e, 300))
    return made


# A person's own correction ----------------------------------------------------------------------------------
def by_hand(rule: dict[str, Any]) -> bool:
    """Whether a failing rule's values can be corrected by a person here. An old load or two columns that disagree
    can only be put right where the table is loaded, so no button promises it."""
    return bool(rule.get("column_name")) and rule.get("rule_type") in (*GUARDS, "referential", "not_null")


def _fills(g: Gaia, schema: TableSchema, source: str, col: ColumnSchema, blank_text: bool) -> dict[str, int]:
    """Column -> how many blanks of ``col`` it would fill, most first. A column that would fill none isn't there: rows
    never share the value of a table's own number."""
    v = f"(CASE WHEN trim(CAST({_q(col.name)} AS STRING)) = '' THEN NULL ELSE {_q(col.name)} END)"
    v = v if blank_text else _q(col.name)
    others = [c for c in schema.columns if c.name != col.name and is_scalar(c.data_type)]
    out: dict[str, int] = {}
    # one read of the table for many columns: one read each kept a person waiting for a minute on a wide table
    for at in range(0, len(others), MAX_FILL_OFFERED):
        some = others[at : at + MAX_FILL_OFFERED]
        pairs = ", ".join(f"{i}, CAST({_q(c.name)} AS STRING)" for i, c in enumerate(some))
        rows = g.engine.sql(
            f"SELECT c, SUM(b) AS n FROM (SELECT c, SUM(CASE WHEN v IS NULL THEN 1 ELSE 0 END) AS b FROM "
            f"(SELECT {v} AS v, stack({len(some)}, {pairs}) AS (c, k) FROM {source}) WHERE k IS NOT NULL "
            f"GROUP BY c, k HAVING COUNT(v) >= 2 AND MIN(v) = MAX(v)) GROUP BY c"
        )
        out |= {some[int(r["c"])].name: int(r["n"] or 0) for r in rows}
    return dict(sorted(((k, n) for k, n in out.items() if n), key=lambda x: -x[1]))


def options_for(g: Gaia, rule_id: str) -> dict[str, Any]:
    """What a person can do about a failing rule by hand: the bad values with their rows (never for personal
    data), the steps that fit, and the columns a blank could be filled from."""
    from gaia.services.quality.rules import spec_from_row

    rows = g.store.select("gaia_dq_rules", {"rule_id": rule_id, "is_current": True})
    if not rows:
        raise KeyError(f"no rule {rule_id}")
    spec, asset = spec_from_row(rows[0]), AssetRef.parse(str(rows[0]["asset_id"]))
    out: dict[str, Any] = {
        "asset": asset.asset_id,
        "column": spec.column,
        "kinds": [],
        "values": [],
        "why": "",
    }
    schema = g.collector.describe(asset)
    if why := problem_with(schema):
        return {**out, "why": why}
    col = schema.column(str(spec.column)) if spec.column else None
    if col is None or spec.type not in (*GUARDS, "referential", "not_null"):
        why = _CANT.get(spec.type) or "Which row is right can only be said where the table is loaded."
        return {**out, "why": why}
    good, _ = usable(schema, active(g, asset.asset_id))
    source = corrected_from(schema, g.engine.table_name(asset), [from_row(r) for r in good])
    if spec.type == "not_null":
        fills = _fills(g, schema, source, col, bool(spec.params.get("treat_blank_as_null")))
        if not fills:
            return {
                **out,
                "why": f"No other column shows what a blank {col.name} should be: no blank row shares a value with "
                "rows that all agree. Use Message for the owner to ask the people who load the table.",
            }
        return {**out, "kinds": ["fill"], "columns": list(fills), "fills": fills}
    hidden = Sensitivity(g).verdict(asset.asset_id, col).sensitive
    kinds = ["blank"] if spec.type in GUARDS else []
    if is_text(col.data_type) and spec.type in GUARDS:
        kinds.insert(0, "tidy")
    if not hidden:
        if spec.type == "referential":
            c = compile_rule(
                spec,
                schema,
                source,
                ref_table=g.engine.table_name(AssetRef.parse(str(spec.params["ref_asset"]))),
            )
            got = g.engine.sql(str(c.sample_sql).format(limit=5000))
            seen: dict[str, int] = {}
            for r in got:
                v = str(next(iter(r.values())))
                seen[v] = seen.get(v, 0) + 1
            vals: list[tuple[str, int]] | None = sorted(seen.items(), key=lambda p: -p[1])[:MAX_VALUES]
        else:
            vals = _bad_values(g, source, col.name, fails(spec, schema, col.name))
        if vals and _plain(g, [v for v, _ in vals]):
            out["values"] = [{"value": v, "rows": n} for v, n in vals]
            kinds.insert(0, "replace")
    width = fixed_width(spec)
    steps = {s: STEP_WORDS[s] for s in STEP_WORDS}
    if width:
        steps[f"pad_zeros:{width}"] = step_words(f"pad_zeros:{width}")
    if spec.type == "pattern" and (shape := _date_shape(str(spec.params.get("regex") or ""))):
        steps |= {f"date:{o}:{shape}": step_words(f"date:{o}:{shape}") for o in ("ymd", "mdy", "dmy")}
    accepted = valid_values(g, spec) if "replace" in kinds else []
    # a blank here would only break the rule that says the column is always filled in
    needed = not col.nullable or any(
        r["rule_type"] == "not_null" and str(r["column_name"]).lower() == col.name.lower()
        for r in g.store.select(
            "gaia_dq_rules", {"asset_id": asset.asset_id, "is_current": True, "status": list(APPROVED)}
        )
    )
    if needed and "blank" in kinds:
        kinds.remove("blank")
    if not kinds:
        why = (
            "These values are personal data, so Gaia doesn't show them here and they can't be corrected by hand. "
            if hidden
            else "There is no way to correct these values here. "
        )
        ask = "Use Message for the owner to ask the people who load the table to fix them."
        return {**out, "why": why + ask}
    return {**out, "kinds": kinds, "steps": steps, "accepted": accepted, "needed": needed}


class TypedWrong(NotCorrectable):
    """What is wrong with a value this person typed a moment ago. It names it, so it is shown as it is."""

    as_written = True


MAX_CHOICES = 200  # valid values offered as a list; with more, a person types one


def valid_values(g: Gaia, spec: RuleSpec) -> list[str]:
    """The values the rule accepts, when they are a short list. [] when they aren't, or may not be shown."""
    if spec.type == "accepted_values":
        return [str(v) for v in spec.params.get("values") or []]
    if spec.type != "referential":
        return []
    ref = AssetRef.parse(str(spec.params["ref_asset"]))
    key = str(spec.params["ref_column"])
    there = g.collector.describe(ref).column(key)
    if there is None or Sensitivity(g).verdict(ref.asset_id, there).sensitive:
        return []
    q = _q(there.name)
    rows = g.engine.sql(
        f"SELECT CAST(k AS STRING) AS v FROM (SELECT DISTINCT {q} AS k FROM {g.engine.table_name(ref)} "
        f"WHERE {q} IS NOT NULL ORDER BY k LIMIT {MAX_CHOICES + 1})"
    )
    vals = [str(r["v"]) for r in rows]
    return vals if len(vals) <= MAX_CHOICES and _plain(g, vals) else []


def _table_said(g: Gaia, ref: AssetRef) -> str:
    rows = g.store.select(
        "gaia_table_meanings", {"asset_id": ref.asset_id, "is_current": True, "status": list(APPROVED)}
    )
    return str((rows[0].get("business_name") if rows else "") or ref.table)


def not_right(case: _Case, typed: Sequence[str]) -> str:
    """Why a typed value can't be right in this column, or "". Said before the table is tried: afterwards a word in
    a number column only looks like a blank, and an unknown code like a correction that does nothing."""
    typed, col, spec = list(dict.fromkeys(typed)), case.col, case.spec
    if not typed:
        return ""
    t = col.data_type.lower()
    # `s` is what was typed and `v` the same as the column holds it: NULL when it doesn't fit there
    held = "CAST(s AS STRING)" if is_text(t) else f"try_cast(trim(s) AS {col.data_type})"
    rows = f"(SELECT i, s, {held} AS v FROM VALUES {', '.join(f'({i}, {_lit(x)})' for i, x in enumerate(typed))} AS x(i, s))"
    fit = {int(r["i"]) for r in case.g.engine.sql(f"SELECT i FROM {rows} WHERE v IS NOT NULL")}
    for i, x in enumerate(typed):
        if i in fit:
            continue
        if t.startswith("date"):
            return f"{x} isn't a date. Write it like 2026-03-25."
        if t.startswith("timestamp"):
            return f"{x} isn't a date and time. Write it like 2026-03-25 14:30:00."
        if t.startswith("boolean"):
            return f"{x} isn't true or false, and {col.name} holds nothing else."
        if t.startswith(("tinyint", "smallint", "int", "bigint", "long")):
            if re.fullmatch(r"[+-]?\d+([.]\d+)?", x.strip()):
                return f"{x} doesn't fit in {col.name}, which holds whole numbers{'' if '.' in x else ' that are smaller'}."
            return f"{x} isn't a number, and {col.name} holds numbers."
        if re.fullmatch(r"[+-]?\d+([.]\d+)?", x.strip()):
            return f"{x} is too large for {col.name}."
        return f"{x} isn't a number, and {col.name} holds numbers."
    if spec.type == "referential":
        ref = AssetRef.parse(str(spec.params["ref_asset"]))
        key, there = _q(str(spec.params["ref_column"])), case.g.engine.table_name(ref)
        got = case.g.engine.sql(
            f"SELECT s FROM {rows} t LEFT ANTI JOIN (SELECT DISTINCT {key} AS k FROM {there}) r ON t.v = r.k "
            "ORDER BY i LIMIT 1"
        )
        if got:
            return f"{got[0]['s']} isn't in {_table_said(case.g, ref)}. Choose a value that is there."
    elif spec.type in GUARDS:
        held_as = case.schema.model_copy(
            update={"columns": [ColumnSchema(name="v", data_type=col.data_type)]}
        )
        bad = compile_rule(spec.model_copy(update={"column": "v"}), held_as, "x").fail_expr
        got = case.g.engine.sql(f"SELECT s FROM {rows} WHERE {bad} ORDER BY i LIMIT 1")
        if got:
            return f"{got[0]['s']} breaks this rule too. {spec.description or ''}".strip()
    return ""


def propose_own(g: Gaia, rule_id: str, kind: str, params: dict[str, Any], actor: str) -> Row:
    """A correction a person wrote, tried like Gaia's own. It waits for approval like any other."""
    from gaia.services.quality.rules import runnable_rules, spec_from_row

    rows = g.store.select("gaia_dq_rules", {"rule_id": rule_id, "is_current": True, "status": list(APPROVED)})
    if not rows:
        raise ValueError("The rule isn't approved any more.")
    asset = AssetRef.parse(str(rows[0]["asset_id"]))
    specs = [
        RuleResult(str(r["rule_id"]), int(r["version"]), spec_from_row(r))
        for r in runnable_rules(g.store, asset.asset_id)
    ]
    schema, table, done, now = _current(g, asset, specs)
    if not done:
        now = evaluate_asset(
            g, asset, _to_run(specs), schema=schema, with_stats=False, with_samples=False
        ).results
    res = next(r for r in now if r.rule_id == rule_id)
    case = _Case(g, asset, schema, corrected_from(schema, table, done), res, {}, Sensitivity(g))
    col = case.col
    if kind == "replace":
        pairs = {str(a): (None if b is None else str(b)) for a, b in (params.get("map") or {}).items()}
        if case.sensitive() or not _plain(g, [*pairs, *(b for b in pairs.values() if b)]):
            raise ValueError("These look like personal data, so Gaia doesn't keep them in a correction.")
        if wrong := not_right(case, [b for b in pairs.values() if b is not None]):
            raise TypedWrong(wrong)
        fix = case.fix("replace", {"map": _pairs(pairs)})
        what = f"Replace {_n(len(pairs), 'value')} in {col.name}."
    elif kind == "tidy":
        steps = [str(s) for s in params.get("steps") or []]
        fix = case.fix("tidy", {"steps": steps, "guard": case.guard()})
        what = f"{_tidy_words(steps)} in values that break the rule." if steps else ""
    elif kind == "blank":
        fix, what = (
            case.fix("blank", {"guard": case.guard()}),
            f"Leave {col.name} blank where it breaks the rule.",
        )
    elif kind == "fill":
        other = str(params.get("from") or "")
        blank = bool(case.spec.params.get("treat_blank_as_null"))
        fix = case.fix("fill", {"from": other, "blank_text": blank})
        what = f"Fill blanks in {col.name} from other rows with the same {other}, where they all agree."
    else:
        raise ValueError(f"unknown correction {kind}")
    changes(schema, "x", fix)  # says what is missing before anything runs
    try:
        t = try_out(g, asset, schema, table, done, fix, now, rule_id)
    except (NotCorrectable, RuleCompileError):
        raise
    except Exception as e:
        raise NotCorrectable(f"The table can't be corrected this way: {scrub_error(e, 200)}") from e
    d = Draft(fix, f"Correct {col.name} in {asset.table}", f"{what} {_n(t.changed, 'row')}.", "", 1.0)
    row = _row(asset, res, d, t, by=f"user:{actor}")
    row["rationale"] = f"Written by {actor}."
    _propose(g, row, actor=actor, actor_type=ActorType.USER)
    return next(r for r in _for_rule(g, rule_id, items.WAITING) if r["fix_hash"] == row["fix_hash"])


# The corrected view -----------------------------------------------------------------------------------------
def corrected_row(g: Gaia, asset_id: str) -> Row | None:
    rows = g.store.select(CORRECTED, {"asset_id": asset_id}) if installed(g) else []
    return rows[0] if rows else None


def made_views(g: Gaia) -> set[str]:
    """The views Gaia keeps for corrected tables (lower case): never tables to work on themselves."""
    return {str(r["target_object"]).lower() for r in g.store.select(CORRECTED)} if installed(g) else set()


def _safe_name(*parts: str) -> str:
    return re.sub(r"\W+", "_", "_".join(parts), flags=re.ASCII).strip("_").lower()[:200] or "corrected"


def target_for(g: Gaia, asset: AssetRef) -> AssetRef:
    """The view's name: the one it has, else the first free one. Gaia never takes over an object it didn't make."""
    if row := corrected_row(g, asset.asset_id):
        return AssetRef.parse(str(row["target_object"]))
    if not g.cfg.quality.corrected_schema:
        raise NotCorrectable(NO_SCHEMA)
    cat, sch = g.cfg.home(g.cfg.quality.corrected_schema, [asset.asset_id]).split(".")
    taken = made_views(g)
    base = _safe_name(asset.schema_, asset.table)
    for name in (base, _safe_name(asset.catalog, base), f"{base}_corrected"):
        t = AssetRef(catalog=cat, schema_=sch, table=name)
        if t.asset_id.lower() not in taken and not g.engine.table_exists(t):
            return t
    raise NotCorrectable(f"{cat}.{sch} already has a table named {base} that Gaia didn't make.")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _set_error(g: Gaia, rows: Sequence[Row], why: str) -> None:
    for r in rows:
        items.set_fields(g.store, ITEM, r, {"publish_error": why}, actor=PUBLISHER, action="publish_error")


def sync(g: Gaia, asset_id: str) -> bool:
    """Make the corrected view what the approved corrections say. True when it was written. With none left the
    view shows the table as it was loaded, so whatever reads it keeps working. Raises when it can't be written."""
    rows = active(g, asset_id)
    have = corrected_row(g, asset_id)
    if not rows and have is None:
        return False
    asset = AssetRef.parse(asset_id)
    schema = g.collector.describe(asset)
    good, bad = usable(schema, rows)
    for r in rows:
        if why := bad.get(str(r["correction_id"])):
            _set_error(g, [r], why)
    if not good and have is None:
        return False
    target = target_for(g, asset)
    sql = select_sql(schema, g.engine.table_name(asset), [from_row(r) for r in good])
    ids = [f"{r['correction_id']}:{r['version']}" for r in good]
    wrote = False
    if have is None or have["definition_hash"] != _hash(sql) or not g.engine.table_exists(target):
        with platform_write(
            g.store,
            actor=PUBLISHER,
            entity_type="asset",
            entity_id=asset_id,
            op="write_corrected_view",
            target={"object": target.asset_id, "kind": "view"},
            before={"definition_hash": have["definition_hash"]} if have else None,
            intended={"corrections": ids},
        ) as w:
            note = (
                f"{asset_id} with the corrections people approved in Gaia. {len(schema.columns)} columns as loaded, "
                "and _gaia_original with the loaded value of each one that was corrected."
            )
            w.note(created=g.engine.write_view(target, sql, comment=note), definition_hash=_hash(sql))
        wrote = True
    values = {
        "target_object": target.asset_id,
        "definition_sql": sql,
        "definition_hash": _hash(sql),
        "schema_hash": schema.schema_hash(),
        "corrections_json": items.dumps(ids),
    }
    if have is None:
        g.store.insert(CORRECTED, [{"asset_id": asset_id, **values, "written_at": items.now()}])
    elif wrote or any(have.get(k) != v for k, v in values.items()):
        g.store.update(
            CORRECTED, {**values, **({"written_at": items.now()} if wrote else {})}, {"asset_id": asset_id}
        )
    for r in good:
        if r["status"] == Status.APPROVED.value:
            items.set_published(
                g.store,
                ITEM,
                r,
                actor=PUBLISHER,
                extra={"published_at": items.now(), "published_hash": r["fix_hash"], "publish_error": None},
            )
        elif r.get("publish_error"):
            _set_error(g, [r], "")
    if wrote and _ids(active(g, asset_id)) != _ids(
        rows
    ):  # decided meanwhile, and another run may have written it
        return sync(g, asset_id) or wrote
    return wrote


def _ids(rows: Sequence[Row]) -> list[str]:
    return [f"{r['correction_id']}:{r['version']}" for r in rows]


def still_in(g: Gaia, home: Row) -> list[Row]:
    """The corrections that a corrected copy (``home``: its row) still holds though someone took them back."""
    now = {f"{r['correction_id']}:{r['version']}" for r in active(g, str(home["asset_id"]))}
    gone = [x for x in items.loads(home["corrections_json"], []) if x not in now]
    out: list[Row] = []
    for x in gone:
        cid, _, version = str(x).rpartition(":")
        out += g.store.select(TABLE, {"correction_id": cid, "version": int(version)})
    return out


def publish_correction(g: Gaia, row: Row, stats: Any = None) -> Row:
    """An approved correction goes into the table's corrected view."""
    try:
        sync(g, str(row["asset_id"]))
    except Exception as e:
        why = str(e) if isinstance(e, NotCorrectable) else scrub_error(e, 1000)
        _set_error(g, [row], why)
        if stats is not None:
            stats.failed += 1
            stats.errors.append(f"{row['title']}: {why}")
        return items.get_current(g.store, ITEM, str(row["correction_id"])) or row
    now = items.get_current(g.store, ITEM, str(row["correction_id"])) or row
    if stats is not None:
        done = now["status"] == Status.PUBLISHED.value
        stats.published += done
        # undone or replaced while the view was written is no failure: ``sync`` has taken it out again (D-283)
        same = int(now["version"]) == int(row["version"])
        stats.failed += not done and same
        stats.withdrawn += not done and not same
    return now


def sync_changed(g: Gaia, stats: Any) -> None:
    """The sweep: views whose corrections were undone or retired, or whose table has changed columns."""
    if not installed(g):
        return
    seen = {str(a["asset_id"]): a.get("schema_hash") for a in g.store.select("gaia_assets")}
    for row in g.store.select(CORRECTED):
        aid = str(row["asset_id"])
        now = [f"{r['correction_id']}:{r['version']}" for r in active(g, aid)]
        # a correction that no longer fits its table is left out, and says so on itself
        was = set(items.loads(row["corrections_json"], []))
        gone, moved = was - set(now), seen.get(aid) not in (None, row["schema_hash"])
        if not gone and not moved:
            continue
        try:
            stats.withdrawn += bool(sync(g, aid)) and bool(gone)
        except Exception as e:
            stats.failed += 1
            stats.errors.append(f"{aid} corrected table: {scrub_error(e)}")


def approval_problem(g: Gaia, row: Row) -> str | None:
    """Why it can't be approved now. Asked before the decision, so no approval waits for a setting."""
    if corrected_row(g, str(row["asset_id"])) is None and not g.cfg.quality.corrected_schema:
        return NO_SCHEMA
    return None
