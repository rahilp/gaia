"""The one-page brief for a KPI people calculate in several ways: what each version says, how far apart the results
are and who uses each one. People decide; the brief never does.

The numbers are worked out when somebody asks, by running every version on the table in one statement, and are kept
nowhere in Gaia's state. What can't be worked out says why instead of showing a number that would be wrong: a
condition Gaia only has with its values masked, a formula that reads a second table, a formula that fails.

Two versions that differ only by date give the same total over all rows, so versions with a date are also compared
over one month: the latest full one that every version has rows for, in that table, whenever that was.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Callable, Collection, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.semantics.discover import slug
from gaia.services.semantics.sql import read_from, variant_sql
from gaia.services.semantics.today import is_share
from gaia.services.semantics.words import is_plain, version_words

MAX_VERSIONS = 6  # what fits one page; the rest are counted, not dropped in silence
MONTHS = 60  # how far back to look for a month every version has rows in
_MASKS = ("<masked>", "<date>")  # readers.sql_mask

HIDDEN_CONDITION = (
    "Gaia only has this version with a private value hidden, so it can't work out the right number."
)
OTHER_TABLE = "It also reads another table, so Gaia can't work it out from this one alone."
NO_TABLE = "Gaia can't read this table right now."


# --- which versions fit the page -----------------------------------------------------------------------------
def shown_versions(variants: list[dict[str, Any]], recommended: str | None) -> list[dict[str, Any]]:
    """The most used versions, and always the one Gaia suggests."""
    ranked = sorted(variants, key=lambda v: -int(v.get("usage_count") or 0))
    top = ranked[:MAX_VERSIONS]
    rec = next((v for v in ranked if v.get("variant_id") == recommended), None)
    if rec is not None and rec not in top:
        top = [*top[:-1], rec]
    return top


# --- the numbers ---------------------------------------------------------------------------------------------
def _runnable(v: Mapping[str, Any], columns: set[str]) -> tuple[str | None, str | None]:
    """The version as one checked expression over ``source``, or why it can't be run."""
    sql = variant_sql(str(v.get("expression") or ""), [str(f) for f in v.get("filters") or []])
    if any(m in sql for m in _MASKS):
        return None, HIDDEN_CONDITION
    try:
        tree = sqlsafe.parse_one(sql)
        if not sqlsafe.has_aggregate(tree):
            return None, "It doesn't add up to one number."
        return qualify_expr(sql, {"source": columns})[0], None
    except (ExprError, sqlsafe.UnsafeSQL) as x:
        known = {c.lower() for c in columns}
        try:
            others = [
                c
                for c in sqlglot.parse_one(sql, dialect="databricks").find_all(exp.Column)
                if (c.table and c.name.lower() not in known) or (c.table and c.table.lower() != "source")
            ]
        except Exception:
            others = []
        return None, OTHER_TABLE if others else f"Gaia can't run it: {scrub_error(x)[:200]}"


def _run(
    g: Gaia, exprs: dict[str, str], select: Callable[[str], str]
) -> tuple[list[tuple[set[str], list[Row]]], dict[str, str]]:
    """All versions in one statement. When that fails, each on its own, so one bad version costs only itself."""

    def cols(some: dict[str, str]) -> str:
        return ", ".join(f"{sql} AS gaia_{vid}" for vid, sql in some.items())

    if not exprs:
        return [], {}
    try:
        return [(set(exprs), g.engine.sql(select(cols(exprs))))], {}
    except Exception as x:
        if len(exprs) == 1:
            return [], {next(iter(exprs)): _failed(x)}
    out, why = [], {}
    for vid, sql in exprs.items():
        try:
            out.append(({vid}, g.engine.sql(select(cols({vid: sql})))))
        except Exception as x:
            why[vid] = _failed(x)
    return out, why


def _failed(x: BaseException) -> str:
    lines = scrub_error(x).splitlines()
    return f"The calculation failed: {(lines[0] if lines else type(x).__name__)[:200]}"


def _day(v: Any) -> date | None:
    if isinstance(v, str):  # Databricks' runners return dates and times as ISO text
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def _full_months(rows: list[Row]) -> dict[date, Row]:
    """The months that are over, newest first. The newest month in the data may still be loading, so it only
    counts when its last day is there."""
    out: dict[date, Row] = {}
    for i, r in enumerate(rows):
        month, last, today = _day(r["gaia_month"]), _day(r["gaia_last"]), _day(r["gaia_today"])
        if month is None or last is None or today is None or month >= today.replace(day=1):
            continue
        if i == 0 and (last + timedelta(days=1)).month == last.month:
            continue
        out[month] = r
    return out


def work_out(g: Gaia, cand: Row) -> dict[str, Any]:
    """Every version's result over all rows and over one shared month. Reads the table; stores nothing."""
    asset = str(cand["source_asset"])
    versions = shown_versions(items.loads(cand["variants_json"], []), cand.get("recommended_variant"))
    ids = [str(v["variant_id"]) for v in versions]
    out: dict[str, Any] = {
        "candidate_id": str(cand["candidate_id"]),
        "version": cand.get("version"),
        "at": items.now(),
        "all": {},
        "why": {},
        "month": None,
        "month_values": {},
        "month_why": {},
        "month_note": None,
        "rows": None,
    }
    try:
        types = {
            c.name: str(c.data_type).lower() for c in g.collector.describe(AssetRef.parse(asset)).columns
        }
    except Exception:
        types = {}
    if not types:
        out["why"] = dict.fromkeys(ids, NO_TABLE)
        return out
    exprs: dict[str, str] = {}
    for v in versions:
        sql, why = _runnable(v, set(types))
        if sql is not None:
            exprs[str(v["variant_id"])] = sql
        else:
            out["why"][str(v["variant_id"])] = why
    ref = read_from(g, asset)  # the same data as the published KPIs of this table (D-218)
    table = f"{g.engine.table_name(ref)} AS source"
    out["corrected"] = ref.asset_id.lower() != asset.lower()
    got, failed = _run(g, exprs, lambda cols: f"SELECT COUNT(*) AS gaia_rows, {cols} FROM {table}")
    out["why"].update(failed)
    for vids, rows in got:
        for vid in vids:
            out["all"][vid] = rows[0][f"gaia_{vid}"] if rows else None
        out["rows"] = int(rows[0]["gaia_rows"]) if rows else 0
    _by_month(g, out, versions, {k: x for k, x in exprs.items() if k in out["all"]}, types, table)
    return out


def _by_month(
    g: Gaia,
    out: dict[str, Any],
    versions: list[dict[str, Any]],
    exprs: dict[str, str],
    types: dict[str, str],
    table: str,
) -> None:
    real = {c.lower(): c for c in types}
    by_date: dict[str, dict[str, str]] = {}
    for v in versions:
        vid = str(v["variant_id"])
        col = real.get(str(v.get("time_column") or "").lower())
        if vid not in exprs:
            continue
        if col is None or not types[col].startswith(("date", "timestamp")):
            out["month_why"][vid] = "No date in this version."
        else:
            by_date.setdefault(col, {})[vid] = exprs[vid]
    if sum(len(x) for x in by_date.values()) < 2:
        out["month_note"] = "Fewer than two versions use a date, so there is no month to compare."
        return
    months: dict[str, dict[date, Any]] = {}
    for col, some in by_date.items():
        c = "source." + str(exp.to_identifier(col, quoted=True).sql(dialect="databricks"))

        def select(cols: str, c: str = c) -> str:
            month = f"date_trunc('MONTH', {c})"
            return (
                f"SELECT {month} AS gaia_month, MAX({c}) AS gaia_last, current_date() AS gaia_today, {cols} "
                f"FROM {table} WHERE {c} <= current_timestamp() GROUP BY {month} "
                f"ORDER BY gaia_month DESC LIMIT {MONTHS}"
            )

        got, failed = _run(g, some, select)
        out["month_why"].update(failed)
        for vids, rows in got:
            full = _full_months(rows)
            for vid in vids:
                months[vid] = {m: r[f"gaia_{vid}"] for m, r in full.items()}
    if len(months) < 2:
        out["month_note"] = "Gaia couldn't work out enough versions by month to compare them."
        return
    shared = set.intersection(*(set(x) for x in months.values()))
    if not shared:
        out["month_note"] = (
            "There is no full month in which every version has rows, so they can't be compared."
        )
        return
    month = max(shared)
    out["month"] = month.isoformat()
    out["month_values"] = {vid: x[month] for vid, x in months.items()}


# --- what to say about them ----------------------------------------------------------------------------------
def _number(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float | Decimal):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def say(v: Any) -> str:
    """A result as text. The unit is the KPI's own, which Gaia doesn't know, so none is made up."""
    if v is None:
        return "No result"
    n = _number(v)
    if n is None:
        if isinstance(v, float | Decimal):
            return "Not a number"
        if isinstance(v, datetime):
            return v.strftime("%Y-%m-%d %H:%M")
        return str(v)[:80]
    if isinstance(v, int) or n == int(n):
        return f"{int(v):,}"
    return f"{n:,.2f}" if abs(n) >= 1 else f"{n:.3g}"


def _same(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


def _percent(v: float, base: float) -> str | None:
    if base == 0:
        return None
    p = (v - base) / abs(base) * 100
    return f"{p:+,.1f}%" if abs(p) >= 0.05 else ("under +0.1%" if p > 0 else "under -0.1%")


def _difference(v: Any, base: Any, percent_only: bool, share: bool = False) -> str:
    if v is None or base is None:
        return "Same" if v is None and base is None else "Can't compare"
    a, b = _number(v), _number(base)
    if a is None or b is None:
        return "Same" if v == base else "Different"
    if _same(a, b):
        return "Same"
    pct = _percent(a, b)
    if percent_only:
        return pct or "Different"
    if share:  # "+3.1%" of a percentage reads two ways
        return f"{(a - b) * 100:+,.1f} points"
    d = v - base if type(v) is type(base) else a - b
    return f"{'+' if a > b else ''}{say(d)}" + (f" ({pct})" if pct else "")


def _column_of_numbers(
    ids: list[str],
    values: Mapping[str, Any],
    why: Mapping[str, str],
    percent_only: bool,
    shares: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """Each version's cell, compared with the most used version that has a result. ``shares``: the versions whose
    number is a part of the rows, said as a percentage."""
    base = next((i for i in ids if values.get(i) is not None), None)
    out: dict[str, dict[str, Any]] = {}
    for i in ids:
        if i not in values:
            out[i] = {"why": why.get(i) or "Not worked out."}
            continue
        n = _number(values[i])
        both = i in shares and base in shares
        out[i] = {
            "value": None
            if percent_only
            else f"{n:.1%}"
            if i in shares and n is not None and 0 <= n <= 1
            else say(values[i]),
            "base": i == base,
            "diff": None
            if i == base or base is None
            else _difference(values[i], values[base], percent_only, both),
        }
    return out


def value_columns(expression: str) -> set[str] | None:
    """Columns whose values show in the result: those read by anything but a count. None: can't tell."""
    try:
        tree = sqlglot.parse_one(expression, dialect="databricks")
    except Exception:
        return None
    counted: set[int] = set()
    for c in tree.find_all(exp.Count, exp.CountIf, exp.ApproxDistinct):
        counted |= {id(x) for x in c.find_all(exp.Column)}
    return {x.name for x in tree.find_all(exp.Column) if id(x) not in counted}


KINDS = {
    "person": ("person", "people"),
    "app": ("app or job", "apps or jobs"),
    "dashboard": ("dashboard", "dashboards"),
    "report": ("report", "reports"),
    "metric_view": ("metric view", "metric views"),
}
NAMED = 3


def who_uses(v: Mapping[str, Any]) -> str:
    """ "3 people (ana@x, bo@x and 1 more), 1 dashboard (Weekly sales)"."""
    counts = v.get("used_by_counts")
    if counts is None:  # found before Gaia kept this
        n = int(v.get("users") or 0)
        return f"{n:,} {'person' if n == 1 else 'people'}" if n else "Gaia couldn't see who."
    out = []
    for kind, (one, many) in KINDS.items():
        n = int(counts.get(kind) or 0)
        if not n:
            continue
        names = [str(x["name"]) for x in v.get("used_by") or [] if x.get("kind") == kind and x.get("name")]
        if kind == "app":  # an application id tells nobody anything
            names = []
        shown = names[:NAMED]
        more = f" and {n - len(shown):,} more" if n > len(shown) else ""
        out.append(f"{n:,} {one if n == 1 else many}" + (f" ({', '.join(shown)}{more})" if shown else ""))
    return ", ".join(out) or "Gaia couldn't see who."


def build(
    cand: Row,
    variants: list[dict[str, Any]],
    names: Mapping[str, str],
    numbers: dict[str, Any] | None,
    *,
    hidden_columns: list[str] | None = None,
    no_numbers: str | None = None,
) -> dict[str, Any]:
    """The brief's content. ``variants``: as this person may see them. ``hidden_columns``: private columns whose
    values the results would show, so only percentages are said, for every version: one version's number and a
    percentage give the other's. ``no_numbers``: why there are none."""
    rec = str(cand.get("recommended_variant") or "")
    shown = shown_versions(variants, rec)
    ids = [str(v["variant_id"]) for v in shown]
    total = sum(int(v.get("usage_count") or 0) for v in variants)
    all_rows: dict[str, dict[str, Any]] = {}
    month: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    if numbers is not None:
        pct = bool(hidden_columns)
        if numbers.get("corrected"):
            notes.append("Worked out on the corrected data, like this table's other KPIs.")
        shares = {i for i, v in zip(ids, shown, strict=True) if is_share(str(v.get("expression") or ""))}
        all_rows = _column_of_numbers(ids, numbers["all"], numbers["why"], pct, shares)
        if numbers.get("month"):
            why = {**numbers["month_why"], **numbers["why"]}
            month = _column_of_numbers(ids, numbers["month_values"], why, pct, shares)
        if hidden_columns:
            notes.append(
                f"Only the percentage differences are shown, because {_listed(hidden_columns)} "
                f"{'is' if len(hidden_columns) == 1 else 'are'} marked as private."
            )
        if numbers.get("rows") == 0:
            notes.append("The table has no rows right now.")
        got = [numbers["all"][i] for i in ids if i in numbers["all"]]
        if len(got) == len(ids) > 1 and all(_difference(x, got[0], False) == "Same" for x in got[1:]):
            later = " by month" if any(c.get("diff") not in (None, "Same") for c in month.values()) else ""
            notes.append(
                f"Over all rows every version gives the same result today. They differ{later}."
                if later
                else "Every version gives the same result today. That can change as the data does."
            )
        if numbers.get("month_note"):
            notes.append(str(numbers["month_note"]))
        notes.append(
            f"Each result is the version's formula run on {AssetRef.parse(str(cand['source_asset'])).table} "
            "alone. A report that joins other tables or covers other dates can show another number."
        )
    elif no_numbers:
        notes.append(no_numbers)
    left = [v for v in variants if v not in shown]
    if left:
        uses = sum(int(v.get("usage_count") or 0) for v in left)
        notes.append(
            f"{len(left)} less used version{'s are' if len(left) > 1 else ' is'} left out here "
            f"({uses:,} use{'' if uses == 1 else 's'})."
        )
    if any(v.get("used_by_counts") is None for v in shown):
        notes.append("Names of who uses each version show after the next time Gaia looks for KPIs.")
    return {
        "kpi": str(cand["kpi_name"]),
        "asset": str(cand["source_asset"]),
        "owner": cand.get("assigned_to"),
        "count": len(variants),
        "summary": without_ids(cand.get("diff_summary")),
        "why_suggested": without_ids(cand.get("rationale")),
        "at": numbers["at"] if numbers else None,
        "month": numbers.get("month") if numbers else None,
        "has_values": numbers is not None,
        "versions": [
            {
                "id": i,
                "label": version_name(i),
                "words": version_words(v, names),
                "sql": str(v.get("sql") or v.get("expression") or "") if is_plain(v) else "",
                "uses": int(v.get("usage_count") or 0),
                "share": round(100 * int(v.get("usage_count") or 0) / total) if total else None,
                "who": who_uses(v),
                "suggested": i == rec,
                "all": all_rows.get(i),
                "month": month.get(i),
            }
            for i, v in zip(ids, shown, strict=True)
        ],
        "notes": notes,
    }


def version_name(vid: str) -> str:
    return f"Version {vid[1:]}" if re.fullmatch(r"v\d+", vid) else vid


def without_ids(text: Any) -> str | None:
    """The model writes "v2" for what this page calls Version 2."""
    if not text:
        return None
    said = re.sub(r"\b(?:(?:version|variant)\s+)?v(\d+)\b", r"version \1", str(text), flags=re.IGNORECASE)
    return re.sub(r"(^|[.;] )version (\d)", r"\1Version \2", said[:1].upper() + said[1:])


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def month_name(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%B %Y")


def cell(c: dict[str, Any] | None) -> tuple[str, str]:
    """A result and what to say under it."""
    if c is None:
        return "", ""
    if c.get("why"):
        return "Not known", str(c["why"])
    under = "Others are compared with this" if c.get("base") else str(c.get("diff") or "")
    if c.get("value") is None:
        return ("Compared with this", "") if c.get("base") else (under, "")
    return str(c["value"]), under


_CSS = """
@page { size: A4; margin: 12mm }
body { font: 13px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; color: #17142A; max-width: 1060px;
  margin: 28px auto; padding: 0 20px }
h1 { font-size: 24px; margin: 0 0 4px } h2 { font-size: 14px; margin: 20px 0 6px } p { margin: 0 0 6px }
.quiet { color: #5C5870 } table { width: 100%; border-collapse: collapse; margin: 16px 0 }
th { text-align: left; font-weight: 500; color: #5C5870; font-size: 12px }
th, td { border-top: 1px solid #DDDCE6; padding: 9px 10px 9px 0; vertical-align: top; overflow-wrap: anywhere }
td small { display: block; color: #5C5870 } code { display: block; font-size: 11px; color: #5C5870 }
.line { border-bottom: 1px solid #8A879B; height: 24px } tr { break-inside: avoid }
@media print { body { margin: 0; padding: 0; max-width: none; font-size: 11px } h1 { font-size: 20px }
  h2 { margin: 12px 0 4px } table { margin: 10px 0 } th, td { padding: 6px 10px 6px 0 } code, small { font-size: 10px } }
"""


def file_name(b: dict[str, Any]) -> str:
    return f"{slug(b['kpi'])}_brief.html"


def to_html(b: dict[str, Any], when: str = "") -> str:
    """The brief as one page to send or print. Everything in it is escaped: names and formulas are the
    customer's."""
    e = html.escape
    numbers = b["has_values"]
    head = ["Version", "Who uses it"]
    if numbers:
        head.append("Result over all rows")
        if b["month"]:
            head.append(f"Result for {month_name(b['month'])}")
    rows = []
    for v in b["versions"]:
        uses = f"{v['uses']:,} use{'' if v['uses'] == 1 else 's'}"
        share = f", {v['share']}% of all" if v["share"] is not None else ""
        cells = [
            f"<small>{e(v['label'])}{', suggested by Gaia' if v['suggested'] else ''}</small>"
            f"<b>{e(v['words'])}</b>" + (f"<code>{e(v['sql'])}</code>" if v["sql"] else ""),
            f"{uses}{share}<small>{e(v['who'])}</small>",
        ]
        for c in [v["all"], *([v["month"]] if b["month"] else [])] if numbers else []:
            top, under = cell(c)
            cells.append(f"<b>{e(top)}</b><small>{e(under)}</small>")
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    parts = [
        f"<h1>Which {e(b['kpi'])} should be the official one?</h1>",
        f'<p class="quiet">{e(b["asset"])}, calculated {b["count"]} ways'
        + (f". Results worked out {e(when)}" if when else "")
        + ".</p>",
    ]
    if b["summary"]:
        parts.append(f"<h2>How they differ</h2><p>{e(str(b['summary']))}</p>")
    parts.append(
        "<table><thead><tr>"
        + "".join(f"<th>{e(h)}</th>" for h in head)
        + f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    if b["why_suggested"]:
        parts.append(f"<h2>Why Gaia suggests its version</h2><p>{e(str(b['why_suggested']))}</p>")
    if b["notes"]:
        parts.append("<h2>Good to know</h2>" + "".join(f"<p>{e(n)}</p>" for n in b["notes"]))
    owner = f" ({e(str(b['owner']))} decides)" if b["owner"] else ""
    parts.append(f'<h2>Decision{owner}</h2><div class="line"></div>')
    title = e(f"{b['kpi']} brief")
    return (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>'
        f"<style>{_CSS}</style></head><body>{''.join(parts)}</body></html>"
    )
