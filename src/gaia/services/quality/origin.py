"""Where bad data started (D-209), so the person who can fix it there knows.

For each failing rule Gaia follows the column back through the platform's lineage and looks, table by table, for
the same bad values. Found upstream: the problem was already there. Not found: it appeared between the two.
It also says which rows it is about, when that stands out. Everything here is a read, and what Gaia can't see
(no lineage, a table it can't read) it says instead of guessing.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from difflib import SequenceMatcher
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity
from gaia.services.ownership import owner_for
from gaia.services.profiling import _q
from gaia.services.quality.compiler import compile_rule
from gaia.services.quality.executor import RuleResult

log = logging.getLogger(__name__)

TABLE = "gaia_dq_origins"
UPSTREAM, HERE, PARTLY, UNKNOWN = "upstream", "here", "partly", "unknown"
MAX_HOPS = 4
MAX_SOURCES = 6  # upstream columns looked at per step
MAX_VALUES = 1000  # different bad values looked for upstream
MAX_GROUPS = 20
MAX_COLUMNS = 6
VALUE_RULES = ("accepted_values", "pattern", "max_length", "range", "not_future", "referential")


def ready(g: Gaia) -> bool:
    return bool(g.store.table_exists(TABLE))


# Goes up when Gaia looks for the start of a problem, or for its correction, in another way: what an earlier version
# found is then looked at again, also while the data stays the same.
METHOD = 2


def signature(res: RuleResult, done: Sequence[str], stats: Mapping[str, float]) -> str:
    text = items.dumps(
        [METHOD, res.version, res.rows_failed, res.rows_checked, stats.get("row_count"), list(done)]
    )
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def latest(g: Gaia, rule_ids: Sequence[str]) -> dict[str, Row]:
    if not rule_ids or not ready(g):
        return {}
    return {str(r["rule_id"]): r for r in g.store.select(TABLE, {"rule_id": list(rule_ids)})}


def forget(g: Gaia, rule_ids: Sequence[str]) -> None:
    if rule_ids:
        g.store.delete(TABLE, {"rule_id": list(rule_ids)})


# The trace --------------------------------------------------------------------------------------------------
def _short(asset_id: str) -> str:
    return asset_id.split(".", 1)[-1]


def _probe(
    g: Gaia, spec: RuleSpec, schema: TableSchema, here: str, up: str, col: str
) -> tuple[int, int] | None:
    """(bad values looked for, how many of them are in ``up``.``col``). None when this rule can't be traced."""
    q = _q(str(spec.column)) if spec.column else ""
    if spec.type == "unique":
        r = g.engine.sql(f"SELECT COUNT({_q(col)}) - COUNT(DISTINCT {_q(col)}) AS n FROM {up}")[0]
        return 1, int(int(r["n"] or 0) > 0)
    if spec.type == "not_null":
        blank = f" OR trim(CAST({_q(col)} AS STRING)) = ''" if spec.params.get("treat_blank_as_null") else ""
        r = g.engine.sql(f"SELECT COUNT(*) AS n FROM {up} WHERE {_q(col)} IS NULL{blank}")[0]
        return 1, int(int(r["n"] or 0) > 0)
    if spec.type not in VALUE_RULES:
        return None
    if spec.type == "referential":
        ref = g.engine.table_name(AssetRef.parse(str(spec.params["ref_asset"])))
        key = _q(str(spec.params["ref_column"]))
        bad = (
            f"SELECT DISTINCT CAST(t.{q} AS STRING) AS v FROM {here} t LEFT ANTI JOIN "
            f"(SELECT DISTINCT {key} AS k FROM {ref}) r ON t.{q} = r.k WHERE t.{q} IS NOT NULL LIMIT {MAX_VALUES}"
        )
    else:
        fail = compile_rule(spec, schema, here).fail_expr
        bad = f"SELECT DISTINCT CAST({q} AS STRING) AS v FROM {here} WHERE {fail} LIMIT {MAX_VALUES}"
    r = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(u.v) AS hit FROM ({bad}) b LEFT JOIN "
        f"(SELECT DISTINCT CAST({_q(col)} AS STRING) AS v FROM {up}) u ON b.v = u.v"
    )[0]
    return int(r["n"] or 0), int(r["hit"] or 0)


NOT_ONE_COLUMN = (
    "This kind of rule isn't about one column's values, so there is no single place it went "
    "wrong. Fix the failing rows in the source."
)


def trace(g: Gaia, asset: AssetRef, schema: TableSchema, spec: RuleSpec) -> dict[str, Any]:
    """``verdict``, the table and column it was last seen in, and each step looked at."""
    aid = asset.asset_id
    out: dict[str, Any] = {
        "verdict": UNKNOWN,
        "asset": aid,
        "column": spec.column,
        "steps": [],
        "unread": [],
        "why": "",
    }
    if not spec.column or spec.type not in (*VALUE_RULES, "unique", "not_null"):
        return {
            **out,
            "why": NOT_ONE_COLUMN,
            "column": None,
        }
    here = g.engine.table_name(asset)
    known = {str(a["asset_id"]).lower() for a in g.store.select("gaia_assets", {"in_scope": True})}
    at, column, seen, unread = aid, spec.column, {aid.lower()}, []
    for _ in range(MAX_HOPS):
        try:
            lineage = g.collector.lineage(AssetRef.parse(at))
            edges, out["no_lineage"] = lineage.upstream_of(at, column), lineage.unread
        except Exception as e:
            log.info("no lineage for %s: %s", at, scrub_error(e, 200))
            edges, out["no_lineage"] = [], True
        edges = [e for e in edges if e.source_asset.lower() not in seen]
        # lineage also lists the columns a load sorts or joins by; the one with a name like this one is its source
        edges.sort(key=lambda e: -SequenceMatcher(None, e.source_column.lower(), column.lower()).ratio())
        if not edges:
            break
        found, looked = None, 0
        for edge in edges[:MAX_SOURCES]:
            seen.add(edge.source_asset.lower())
            if edge.source_asset.lower() not in known:
                unread.append(edge.source_asset)
                continue
            try:
                got = _probe(
                    g,
                    spec,
                    schema,
                    here,
                    g.engine.table_name(AssetRef.parse(edge.source_asset)),
                    edge.source_column,
                )
            except Exception as err:
                log.info("couldn't look in %s: %s", edge.source_asset, scrub_error(err, 200))
                unread.append(edge.source_asset)
                continue
            if got is None or not got[0]:
                continue
            looked += 1
            share = got[1] / got[0]
            out["steps"].append(
                {"asset": edge.source_asset, "column": edge.source_column, "found": round(share, 3)}
            )
            if share > 0 and (found is None or share > found[0]):
                found = (share, edge.source_asset, edge.source_column)
        if found is None:
            if looked and not unread and looked == len(edges):  # it isn't there only when all were looked at
                out["verdict"] = HERE if at == aid else UPSTREAM
                out["before"] = out["steps"][-1]["asset"]
            break
        at, column = found[1], found[2]
        out |= {"verdict": UPSTREAM if found[0] >= 0.999 else PARTLY, "asset": at, "column": column}
        if found[0] < 0.999:
            break
    out["unread"] = list(dict.fromkeys(unread))
    return out


def _words(g: Gaia, asset: AssetRef, t: dict[str, Any]) -> str:
    at, here = _short(str(t["asset"])), _short(asset.asset_id)
    if t["verdict"] == HERE:
        return (
            f"The bad values aren't in {_short(t['before'])}, so they appear when {here} is loaded from it."
        )
    if t["verdict"] == UPSTREAM:
        out = f"The same problem is already in {at}.{t['column']}"
        if t.get("before"):
            return f"{out} and not in {_short(t['before'])}, so it starts when {at} is loaded."
        if t["unread"]:
            return f"{out}. It may start earlier, in {_short(t['unread'][0])}, which Gaia can't read."
        return f"{out}, the first table Gaia can read."
    if t["verdict"] == PARTLY:
        return f"Some of the bad values are already in {at}.{t['column']}. The others appear after it."
    if t["unread"]:
        return (
            f"{here} is loaded from {_short(t['unread'][0])}, which Gaia can't read, so the origin is "
            "unknown."
        )
    if t["why"]:
        return str(t["why"])
    if t.get("no_lineage"):
        return (
            f"Gaia has no permission to read what loads {here}, so the origin is unknown. An admin "
            "finds the script that gives access in Settings, Grants."
        )
    return f"Databricks has no record of what {here}.{t['column']} is loaded from, so the origin is unknown."


# Which rows -------------------------------------------------------------------------------------------------
def _stands_out(
    g: Gaia,
    asset: AssetRef,
    schema: TableSchema,
    res: RuleResult,
    stats: Mapping[str, float],
    sens: Sensitivity,
) -> list[str]:
    """Groups that hold nearly all of the failing rows though not most of the table, and the days they span."""
    here = g.engine.table_name(asset)
    c = compile_rule(res.spec, schema, here, ref_table="x")
    if c.kind != "row" or not c.fail_expr or res.rows_failed < 5:
        return []

    def open_(col: ColumnSchema) -> bool:
        return not sens.verdict(asset.asset_id, col).sensitive

    from gaia.services.quality.fix import _plain

    out: list[str] = []
    bad = f"SUM(CASE WHEN {c.fail_expr} THEN 1 ELSE 0 END)"
    skip = {x.lower() for x in c.columns}
    from gaia.services.quality.drafting import _names

    names = _names(g, asset.asset_id)

    def called(col: ColumnSchema) -> str:
        return names.get(col.name.lower()) or names.get(col.name) or col.name

    groups = [
        x
        for x in schema.columns
        if x.name.lower() not in skip and 2 <= stats.get(f"distinct:{x.name}", 0) <= MAX_GROUPS and open_(x)
    ]
    for x in groups[:MAX_COLUMNS]:
        r = g.engine.sql(
            f"SELECT CAST({_q(x.name)} AS STRING) AS v, COUNT(*) AS n, {bad} AS f FROM {here} "
            f"GROUP BY 1 ORDER BY f DESC, v LIMIT 1"
        )[0]
        f, n = int(r["f"] or 0), int(r["n"] or 0)
        if f >= 0.9 * res.rows_failed and n <= 0.6 * max(res.rows_checked, 1):
            v = "blank" if r["v"] is None else str(r["v"])
            if _plain(g, [v]):
                all_ = "All" if f >= res.rows_failed else f"{f / res.rows_failed:.0%}"
                out.append(f"{all_} of the failing rows have {called(x)} {v if v == 'blank' else repr(v)}.")
    days = [x for x in schema.columns if x.data_type.lower().startswith(("date", "timestamp")) and open_(x)]
    for x in [d for d in days if d.name.lower() not in skip][:2]:
        d = f"CAST({_q(x.name)} AS DATE)"
        when = f"CASE WHEN {c.fail_expr} THEN {d} END"
        r = g.engine.sql(
            f"SELECT CAST(MIN({when}) AS STRING) AS a, CAST(MAX({when}) AS STRING) AS b, "
            f"DATEDIFF(MAX({when}), MIN({when})) AS span, DATEDIFF(MAX({d}), MIN({d})) AS whole FROM {here}"
        )[0]
        if not (r["a"] and r["whole"] and int(r["span"] or 0) <= 0.5 * int(r["whole"])):
            continue
        # one date far in the past makes the whole period long: the days must also hold only some of the rows
        n = g.engine.sql(
            f"SELECT COUNT(*) AS n FROM {here} WHERE {d} BETWEEN DATE'{r['a']}' AND DATE'{r['b']}'"
        )[0]["n"]
        if int(n or 0) <= 0.6 * max(res.rows_checked, 1):
            out.append(f"The failing rows have {called(x)} from {r['a']} to {r['b']}.")
    return out


def _since(g: Gaia, rule_id: str, run_id: str) -> str:
    """When the rule began to fail, if it passed before."""
    began = None
    for r in g.store.select("gaia_dq_results", {"rule_id": rule_id}, order_by="evaluated_at DESC", limit=400):
        if str(r["run_id"]).startswith("check:"):
            continue
        if r["passed"]:
            return f"It passed until the check of {str(r['evaluated_at'])[:10]}." if began else ""
        began = r
    return ""


def _source_system(g: Gaia, asset_id: str) -> str:
    if not g.store.table_exists("gaia_table_descriptions"):
        return ""
    rows = g.store.select("gaia_table_descriptions", {"asset_id": asset_id, "is_current": True})
    got = str(rows[0].get("source_system") or "").strip() if rows else ""
    return "" if got.lower() in ("unknown", "none", "n/a") else got


def save(
    g: Gaia,
    asset: AssetRef,
    schema: TableSchema,
    res: RuleResult,
    run_id: str,
    sign: str,
    stats: Mapping[str, float],
    sens: Sensitivity,
    why: str,
    leftover: list[dict[str, Any]],
    left: int | None = None,
) -> None:
    """The origin of one failing rule, replacing the last one. ``left``: rows that still fail in the corrected
    copy, when the table has corrections."""
    try:
        t = trace(g, asset, schema, res.spec)
    except Exception as e:
        log.warning("couldn't trace %s: %s", res.rule_id, scrub_error(e, 300))
        t = {
            "verdict": UNKNOWN,
            "asset": asset.asset_id,
            "column": res.spec.column,
            "steps": [],
            "unread": [],
        }
        t["why"] = "This column couldn't be traced back this time."
    facts: list[str] = []
    try:
        facts = _stands_out(g, asset, schema, res, stats, sens)
        if since := _since(g, res.rule_id, run_id):
            facts.append(since)
    except Exception as e:
        log.info("nothing more about %s: %s", res.rule_id, scrub_error(e, 200))
    at = str(t["asset"])
    detail = {
        "facts": facts,
        "steps": t["steps"],
        "owner": owner_for(g, at).reviewer,
        "source_system": _source_system(g, at),
        "leftover": leftover,
        "asked": False,
        **({"left": left} if left is not None else {}),
    }
    g.store.delete(TABLE, {"rule_id": res.rule_id})
    g.store.insert(
        TABLE,
        [
            {
                "rule_id": res.rule_id,
                "rule_version": res.version,
                "asset_id": asset.asset_id,
                "run_id": run_id,
                "rows_failed": res.rows_failed,
                "signature": sign,
                "verdict": t["verdict"],
                "started_at_asset": at,
                "started_at_column": t["column"],
                "summary": _words(g, asset, t),
                "detail_json": items.dumps(detail),
                "no_draft_reason": why or None,
                "created_at": items.now(),
            }
        ],
    )


# What the model was asked -----------------------------------------------------------------------------------
def unasked(g: Gaia) -> list[Row]:
    out = []
    for r in g.store.select(TABLE, order_by="created_at") if ready(g) else []:
        d = items.loads(r["detail_json"], {})
        if d.get("leftover") and not d.get("asked"):
            out.append(r)
    return out


def _detail(g: Gaia, row: Row, d: dict[str, Any]) -> None:
    g.store.update(TABLE, {"detail_json": items.dumps(d)}, {"rule_id": row["rule_id"]})


def asked(g: Gaia, row: Row, d: dict[str, Any]) -> None:
    d["asked"] = True
    _detail(g, row, d)


def answered(g: Gaia, row: Row, rest: list[dict[str, Any]]) -> None:
    """A correction now covers some of the values; what is still unclear is said about the others only."""
    from gaia.services.quality.fix import _quoted

    d = items.loads(row["detail_json"], {}) | {"asked": True, "leftover": rest}
    names = _quoted([str(v["value"]) for v in rest])
    why = f"Neither Gaia nor its model could tell what {names} should be." if rest else None
    g.store.update(
        TABLE, {"detail_json": items.dumps(d), "no_draft_reason": why}, {"rule_id": row["rule_id"]}
    )


# For the person who can fix it ------------------------------------------------------------------------------
# whoever copies the message may not see the rows, the owner of the data may
SEE_THEM = "The rows are in Gaia, under Data quality, Fix what fails."


def with_rows(
    note: str,
    rows: Sequence[Mapping[str, Any]],
    failing: int,
    *,
    hidden: Sequence[str] = (),
    query: str = "",
) -> str:
    """``note`` with some failing rows as this person sees them, so the owner finds them. ``hidden``: the columns
    that are left out of those rows; ``query``: what finds every row, for the owner to run with their own access."""
    out = [note]
    if rows:
        head = "Some of the rows:" if len(rows) < failing else "The rows:" if failing > 1 else "The row:"
        lines = [
            "- " + ", ".join(f"{k}: {'(blank)' if v is None else v}" for k, v in r.items()) for r in rows
        ]
        out += ["", head, *lines]
    if hidden:
        one = len(hidden) == 1
        out += [
            "",
            (
                f"{' and '.join(hidden)} {'is' if one else 'are'} left out here, because the values are "
                "hidden. "
            )
            + (
                "To see every row, run this in Databricks with your own access:"
                if query
                else "To see the rows, open this rule in Gaia under Data quality, Fix what fails."
            ),
        ]
        if query:
            out += ["", query]
    return "\n".join(out)


def note(
    row: Row,
    rule: str,
    values: Sequence[Mapping[str, Any]] = (),
    advice: str = "",
    *,
    table: str = "",
    late: str = "",
    expected: str = "",
) -> str:
    """A message to copy and send to whoever owns the place where it started. Gaia sends nothing. ``advice``: what
    Gaia would look at first. ``table``: its name for people. ``late``: what a freshness rule found, in words."""
    if late:
        out = ["Hi,", "", f"{late}. {expected}".strip(), "", f"The table is {row['asset_id']}."]
        return "\n".join(
            [*out, "", "Could you check whether its last load ran, and tell me when new data is in?"]
        )
    d = items.loads(row["detail_json"], {})
    n = int(row["rows_failed"] or 0)
    where = f"{row['started_at_asset']}" + (
        f".{row['started_at_column']}" if row["started_at_column"] else ""
    )
    system = f" ({d['source_system']})" if d.get("source_system") else ""
    out = [
        "Hi,",
        "",
        f"{n:,} {'row' if n == 1 else 'rows'} in {table or row['asset_id']} {'breaks' if n == 1 else 'break'} this rule: {rule}",
        "",
        # that Gaia can't look further back is no help to them
        *([] if row.get("verdict") == UNKNOWN else [str(row["summary"])]),
        *([advice] if advice else []),
        *d.get("facts", []),
    ]
    out += [
        *([] if out[-1] == "" else [""]),
        f"Could you correct it where the data comes from: {where}{system}?",
    ]
    shown: dict[tuple[Any, Any], int] = {}  # hidden digits make many values look the same: one line for them
    for v in values:
        if v.get("was") is not None:
            shown[v["was"], v["now"]] = shown.get((v["was"], v["now"]), 0) + int(v["rows"])
    if shown:
        out += ["", "For example:"]
        out += [
            f"- '{was}' should be {'blank' if now is None else repr(now)} ({k:,} {'row' if k == 1 else 'rows'})"
            for (was, now), k in shown.items()
        ]
    return "\n".join(out)
