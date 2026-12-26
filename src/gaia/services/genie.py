"""A Genie space written from approved work, and scored by asking Genie the certified KPIs (D-188).

Everything in the space is something a person approved in Gaia: the tables that have approved descriptions or
column meanings, their descriptions, declared relationships, business rules, and certified KPIs with their
formulas. Gaia writes it without a model call of its own. Each certified KPI is also a benchmark question whose
right answer is the certified formula; after the space changes, Gaia asks Genie those questions and keeps how
many it got right, with the SQL Genie wrote for each. No result value is kept.

``sync`` runs in the 15-minute publish job. It writes the space only when its content changed, starts one
benchmark run per change, and reads that run's result on a later pass, so it never waits on Genie.

There is one space for everything while it fits (questions cross schemas: sales by member). When more tables
have approved work than one space holds, each schema also gets its own space, so nothing approved is out of
reach, and the app says how many tables each space left out (D-192). Only the main space is scored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType
from gaia.domain.evidence import known_columns
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.platform_writes import platform_write

log = logging.getLogger(__name__)

TABLE = "gaia_genie_spaces"
KEY = "main"  # the space for everything: the best-described tables across every schema
AREA = "schema:"  # + catalog.schema: a space for one schema, kept when one space can't hold everything
APPROVED = ("approved", "published")
RETRY_AFTER = timedelta(hours=6)  # after a write Genie refused
CHECK_PATIENCE = timedelta(hours=2)  # a benchmark run that never finishes is given up on
MAX_KPIS, MAX_RULES, MAX_LINE = 50, 40, 400  # a space with more instructions than this answers worse
GOOD = "GOOD"
# Someone deleted the space in Databricks. Gaia doesn't make another until a person asks (``again``).
REMOVED = "removed"
NO_SUCH = re.compile(r"Principal: \w+\((.+?)\) does not exist")  # what the workspace says of an unknown name
SERVICE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass
class Built:
    title: str
    description: str
    space: dict[str, Any]
    tables: list[str]
    kpis: int
    benchmarks: int
    left_out: int = 0  # tables with approved work that didn't fit under genie.max_tables
    share_with: list[str] = field(default_factory=list)
    key: str = KEY

    @property
    def content_hash(self) -> str:
        text = json.dumps([self.title, self.description, self.space, self.share_with], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Stats:
    wrote: str | None = None  # created | updated: the main space, or else the first schema space written
    spaces: int = 0  # spaces written in this pass
    shared: int = 0  # shares done in this pass that someone asked for in the app
    check_started: bool = False
    check_done: bool = False
    correct: int | None = None
    questions: int | None = None
    errors: list[str] = field(default_factory=list)

    def any(self) -> bool:
        return bool(self.wrote or self.shared or self.check_started or self.check_done or self.errors)


def ready(g: Gaia) -> bool:
    return g.genie_ops is not None and g.store.table_exists(TABLE)


def _id(*parts: str) -> str:
    """A stable 32-hex id, so an item keeps its id when the space is written again."""
    return hashlib.md5("\x1f".join(parts).encode(), usedforsecurity=False).hexdigest()


def _name(asset_id: str) -> str:
    a = AssetRef.parse(asset_id)
    return ".".join("`" + p.replace("`", "``") + "`" for p in (a.catalog, a.schema_, a.table))


def _runs(sql: Any) -> bool:
    """``sql`` is one safe expression as it is written (services/sqlsafe). Genie runs a benchmark's SQL as
    whoever runs Gaia's jobs and an example's SQL as whoever asks, so text that was stored before Gaia
    checked what a formula may call, or changed in the table since, is left out of the space (D-194)."""
    try:
        sqlsafe.check_as_written(str(sql))
    except sqlsafe.UnsafeSQL:
        return False
    return True


def _lines(text: str) -> list[str]:
    return [line + "\n" for line in str(text).strip().splitlines() if line.strip()]


def _one_line(text: Any, limit: int = MAX_LINE) -> str:
    return " ".join(str(text or "").split())[:limit]


def _current(g: Gaia, table: str, **where: Any) -> list[Row]:
    if not g.store.table_exists(table):
        return []
    return [r for r in g.store.select(table, {"is_current": True, **where}) if r.get("status") in APPROVED]


def _measure(name: str) -> str:
    from gaia.services.semantics.metricview import measure_name

    return measure_name(name) or "value"


@dataclass
class _Approved:
    """Approved work, read once for every space built in a pass."""

    descriptions: dict[str, Row]
    names: dict[str, Row]
    meanings: dict[str, list[Row]]
    kpis: list[Row]
    keys: list[Row]
    described: set[str]  # tables in scope that approved work says something about


def _approved(g: Gaia) -> _Approved:
    s = g.store
    in_scope = {str(a["asset_id"]) for a in s.select("gaia_assets", {"in_scope": True})}
    descriptions = {str(r["asset_id"]): r for r in _current(g, "gaia_table_descriptions")}
    names = {str(r["asset_id"]): r for r in _current(g, "gaia_table_meanings")}
    meanings: dict[str, list[Row]] = {}
    for r in _current(g, "gaia_column_meanings"):
        meanings.setdefault(str(r["asset_id"]), []).append(r)
    kpis = [k for k in _current(g, "gaia_kpis") if k.get("expression_sql") and k.get("source_asset")]
    safe = [k for k in kpis if _runs(k["expression_sql"])]
    if len(safe) != len(kpis):
        unsafe = sorted(str(k["name"]) for k in kpis if k not in safe)
        log.warning("left out of the Genie space, their formulas don't pass Gaia's SQL check: %s", unsafe)
        kpis = safe
    keys = [k for k in _current(g, "gaia_table_keys", kind="foreign") if k.get("ref_asset")]
    described = (set(descriptions) | set(meanings) | {str(k["source_asset"]) for k in kpis}) & in_scope
    return _Approved(descriptions, names, meanings, kpis, keys, described)


def _schema_of(asset_id: str) -> str:
    a = AssetRef.parse(asset_id)
    return f"{a.catalog}.{a.schema_}"


def areas_ready(g: Gaia) -> bool:
    """The update that lets Gaia keep a space per schema has run (core migration 0017)."""
    types_of = getattr(g.store, "column_types", None)
    return not callable(types_of) or "left_out" in (types_of(TABLE) or {})


def plan(g: Gaia) -> list[Built]:
    """The spaces approved work calls for now: the one for everything, then one per schema when that one
    can't hold every table (or always, or never: ``genie.per_schema``). A schema's space is kept up to date
    once it exists, so a link people saved doesn't go stale when a few tables are retired."""
    cfg, ok = g.cfg.genie, _approved(g)
    if not ok.described:
        return []
    out = [_build(g, ok, ok.described, KEY, cfg.title)]
    if cfg.per_schema == "never" or not areas_ready(g):
        return out
    by_schema: dict[str, set[str]] = {}
    for a in ok.described:
        by_schema.setdefault(_schema_of(a), set()).add(a)
    kept = {str(r["space_key"]) for r in states(g)}
    split = len(by_schema) > 1 and (cfg.per_schema == "always" or len(ok.described) > cfg.max_tables)
    for schema in sorted(by_schema):
        if split or AREA + schema in kept:
            out.append(_build(g, ok, by_schema[schema], AREA + schema, f"{cfg.title}: {schema}"))
    return out


def build(g: Gaia) -> Built | None:
    """The space for everything, as approved work stands now. None when nothing approved gives Genie a table
    to read."""
    ok = _approved(g)
    return _build(g, ok, ok.described, KEY, g.cfg.genie.title) if ok.described else None


def _build(g: Gaia, ok: _Approved, pool: set[str], key: str, title: str) -> Built:
    cfg = g.cfg.genie
    descriptions, names, meanings, keys = ok.descriptions, ok.names, ok.meanings, ok.keys
    kpis = [k for k in ok.kpis if str(k["source_asset"]) in pool]
    kpi_tables = {str(k["source_asset"]) for k in kpis}
    linked = {str(k["asset_id"]) for k in keys} | {str(k["ref_asset"]) for k in keys}
    # Certified KPIs' tables first, then tables with declared relationships, then the best described.
    order = sorted(
        pool, key=lambda a: (a not in kpi_tables, a not in linked, -len(meanings.get(a, [])), a.lower())
    )
    chosen = sorted(order[: cfg.max_tables])  # Genie refuses tables and columns that aren't in byte order
    inside = set(chosen)

    tables = []
    for asset in chosen:
        entry: dict[str, Any] = {"identifier": asset}
        d = descriptions.get(asset)
        name = _one_line((names.get(asset) or {}).get("business_name"), 120)
        said = " ".join(x for x in (_one_line((d or {}).get("description"), 1000), _grain(d)) if x)
        words = f"{name}: {said}" if name and said else name or said
        if words:
            entry["description"] = [words]
        # Published meanings are already the column comments Genie reads; the rest are given here.
        unpublished = [m for m in meanings.get(asset, []) if not m.get("published_at")]
        if unpublished:
            entry["column_configs"] = [
                {
                    "column_name": str(m["column_name"]),
                    "description": [
                        _one_line(f"{m.get('business_name') or ''}: {m.get('description') or ''}")
                    ],
                }
                for m in sorted(unpublished, key=lambda m: str(m["column_name"]))
            ]
        tables.append(entry)

    kpis = sorted((k for k in kpis if str(k["source_asset"]) in inside), key=lambda k: str(k["name"]).lower())
    kpis = kpis[:MAX_KPIS]
    instructions = _instructions(g, kpis, inside)
    examples, benchmarks, samples = [], [], []
    for k in kpis:
        name, src = str(k["name"]), str(k["source_asset"])
        sql = f"SELECT {k['expression_sql']} AS `{_measure(name)}`\nFROM {_name(src)}"
        examples.append(
            {"id": _id("example", str(k["kpi_id"])), "question": [f"What is {name}?"], "sql": _lines(sql)}
        )
        samples.append({"id": _id("sample", str(k["kpi_id"])), "question": [f"What is {name}?"]})
        benchmarks.append(_benchmark(str(k["kpi_id"]), f"What is our {name.lower()}?", sql))
        dims = [d for d in items.loads(k.get("dimensions_json"), []) or [] if isinstance(d, dict)]
        for d in dims[:1]:
            if not (d.get("name") and d.get("expr") and _runs(d["expr"])):
                continue  # a name with a note, or text that isn't one safe expression
            by = (
                f"SELECT {d['expr']} AS `{_measure(str(d['name']))}`, {k['expression_sql']} AS "
                f"`{_measure(name)}`\nFROM {_name(src)}\nGROUP BY 1\nORDER BY 1"
            )
            label = str(d["name"]).replace("_", " ").lower()
            benchmarks.append(_benchmark(f"{k['kpi_id']}/{d['name']}", f"What is {name} by {label}?", by))
    benchmarks = benchmarks[: cfg.max_benchmarks]

    space: dict[str, Any] = {"version": 2, "data_sources": {"tables": tables}}
    views = _metric_views(g, kpis)
    if views:
        space["data_sources"]["metric_views"] = [{"identifier": v} for v in views]
    if samples:
        space["config"] = {"sample_questions": sorted(samples[:5], key=lambda x: x["id"])}
    ins: dict[str, Any] = {}
    if instructions:
        ins["text_instructions"] = [{"id": _id("instructions"), "content": instructions}]
    if examples:
        ins["example_question_sqls"] = sorted(examples, key=lambda x: x["id"])
    joins = _joins(keys, inside)
    if joins:
        ins["join_specs"] = joins
    if ins:
        space["instructions"] = ins
    if benchmarks:
        space["benchmarks"] = {"questions": sorted(benchmarks, key=lambda x: x["id"])}
    description = (
        f"Written by Gaia from approved work: {len(chosen)} table{'' if len(chosen) == 1 else 's'}"
        + (f" and {len(kpis)} official KPI{'' if len(kpis) == 1 else 's'}" if kpis else "")
        + ". Gaia rewrites it when approved work changes, so edits made here are replaced."
    )
    return Built(
        title,
        description,
        space,
        chosen,
        len(kpis),
        len(benchmarks),
        len(order) - len(chosen),
        sorted(cfg.share_with),
        key,
    )


def _grain(d: Row | None) -> str:
    grain = _one_line((d or {}).get("grain"), 300).rstrip(".")
    if not grain or grain.lower() in _one_line((d or {}).get("description"), 1000).lower():
        return ""  # nothing to add, or the description already says it
    return f"Grain: {grain}."


def _benchmark(key: str, question: str, sql: str) -> dict[str, Any]:
    return {
        "id": _id("benchmark", key),
        "question": [question],
        "answer": [{"format": "SQL", "content": _lines(sql)}],
    }


def _instructions(g: Gaia, kpis: list[Row], inside: set[str]) -> list[str]:
    out: list[str] = []
    if kpis:
        out.append(
            "* Use the certified KPI formulas below exactly as written. Do not make up another formula.\n"
        )
    for k in kpis:
        out.append(
            f"* {k['name']}: {_one_line(k.get('business_definition'))} "
            f"Formula: {_one_line(k['expression_sql'])} on {k['source_asset']}.\n"
        )
    rules = [
        r
        for r in _current(g, "gaia_business_rules")
        if r.get("statement") and (not r.get("asset_id") or str(r["asset_id"]) in inside)
    ]
    for r in sorted(rules, key=lambda r: str(r.get("name") or r["rule_id"]).lower())[:MAX_RULES]:
        where = f" (applies to {r['asset_id']})" if r.get("asset_id") else ""
        out.append(f"* {_one_line(r['statement'])}{where}\n")
    return out


def _joins(keys: list[Row], inside: set[str]) -> list[dict[str, Any]]:
    """Declared relationships between tables in the space, child on the left."""
    out = []
    for k in keys:
        child, parent = str(k["asset_id"]), str(k["ref_asset"])
        cols = items.loads(k.get("columns_json"), []) or []
        refs = items.loads(k.get("ref_columns_json"), []) or []
        if (
            child not in inside
            or parent not in inside
            or not cols
            or len(cols) != len(refs)
            or child == parent
        ):
            continue
        a, b = (AssetRef.parse(x) for x in (child, parent))
        left, right = (f"{x.schema_}_{x.table}".lower() for x in (a, b))
        on = " AND ".join(f"`{left}`.`{c}` = `{right}`.`{r}`" for c, r in zip(cols, refs, strict=True))
        out.append(
            {
                "id": _id("join", str(k["key_id"])),
                "left": {"identifier": child, "alias": left},
                "right": {"identifier": parent, "alias": right},
                "sql": [on, "--rt=FROM_RELATIONSHIP_TYPE_MANY_TO_ONE--"],
            }
        )
    return sorted(out, key=lambda x: x["id"])


def _metric_views(g: Gaia, kpis: list[Row]) -> list[str]:
    """The metric views Gaia published these KPIs to."""
    if not kpis or not g.store.table_exists("gaia_kpi_publications"):
        return []
    live = {str(k["kpi_id"]) for k in kpis if k.get("status") == "published"}
    rows = g.store.select("gaia_kpi_publications", {"object_type": "metric_view"})
    return sorted({str(r["object_ref"]).split("#")[0] for r in rows if str(r["kpi_id"]) in live})


def state(g: Gaia, key: str = KEY) -> Row | None:
    if not g.store.table_exists(TABLE):
        return None
    rows = g.store.select(TABLE, {"space_key": key})
    return rows[0] if rows else None


def states(g: Gaia) -> list[Row]:
    """Every space Gaia keeps: the one for everything first, then the schemas' by name."""
    if not g.store.table_exists(TABLE):
        return []
    rows = g.store.select(TABLE)
    return sorted(rows, key=lambda r: (str(r["space_key"]) != KEY, str(r["space_key"]).lower()))


def _save(g: Gaia, row: Row | None, values: Row, key: str = KEY) -> Row:
    values = known_columns(g.store, TABLE, values)
    if row is None:
        new = {"space_key": key, "created_at": items.now(), **values}
        g.store.insert(TABLE, [new])
        return new
    key = str(row["space_key"])
    g.store.update(TABLE, values, {"space_key": key})
    return {**row, **values}


def _recent(row: Row | None, col: str, within: timedelta) -> bool:
    from gaia.services.autopilot import _when

    at = _when((row or {}).get(col))
    return at is not None and items.now() - at < within


def sync(g: Gaia, *, actor: str = "gaia-job") -> Stats:
    """One pass over every space: write it if approved work changed, and for the main one read a finished
    check or start one that is due. Never raises: what went wrong is kept on the space's row and said in
    the app."""
    stats = Stats()
    if not (g.cfg.genie.enabled and ready(g)):
        return stats
    ops = g.genie_ops
    assert ops is not None
    try:
        spaces = plan(g)
    except Exception as e:
        log.warning("the Genie space wasn't brought up to date: %s", scrub_error(e, 300))
        stats.errors.append(scrub_error(e, 300))
        return stats
    rows = {str(r["space_key"]): r for r in states(g)}
    for built in spaces:
        _sync_one(g, ops, rows.get(built.key), built, actor, stats)
    try:
        _share_all(g, ops, actor, stats)
    except Exception as e:
        log.warning("the Genie spaces weren't shared: %s", scrub_error(e, 300))
        stats.errors.append(scrub_error(e, 300))
    return stats


def _share_all(g: Gaia, ops: Any, actor: str, stats: Stats) -> None:
    """Do the shares people asked for in the app, on every space. A name that can't be added is taken off
    the list and said in the app, so it is tried once, not every fifteen minutes."""
    want = asked(g)
    if not want:
        return
    refused: dict[str, str] = {}
    for row in states(g):
        added, got = _share_asked(g, ops, row, [n for n in want if n not in refused], actor)
        stats.shared += added
        refused |= got
    if refused:
        said = "; ".join(f"{n}: {why}" for n, why in sorted(refused.items()))
        _save(
            g,
            state(g),
            {
                "share_asked_json": items.dumps([n for n in want if n not in refused]),
                "share_error": f"Gaia couldn't share with {said}."[:1000],
            },
        )


def _sync_one(g: Gaia, ops: Any, row: Row | None, built: Built, actor: str, stats: Stats) -> None:
    if row and row.get("error") == REMOVED:
        return
    tried = built.content_hash
    try:
        changed = row is None or row.get("content_hash") != tried or not row.get("space_id")
        refused = bool(
            row
            and row.get("error")
            and row.get("tried_hash") == tried
            and _recent(row, "updated_at", RETRY_AFTER)
        )
        if changed and not refused:
            row = _write(g, ops, row, built, actor, stats)
        # Only the space for everything is scored: each question is an answer Genie is asked for.
        if built.key == KEY and row and row.get("space_id") and not row.get("error"):
            try:
                _check(g, ops, row, built, stats)
            except Exception as e:  # the space is right; only its score is missing
                log.warning("the Genie space wasn't checked: %s", scrub_error(e, 300))
                stats.errors.append(scrub_error(e, 300))
                _save(g, row, {"check_status": "failed", "checked_at": items.now()})
    except Exception as e:
        log.warning("the Genie space %s wasn't brought up to date: %s", built.key, scrub_error(e, 300))
        stats.errors.append(scrub_error(e, 300))
        try:
            _save(
                g,
                state(g, built.key),
                {"error": scrub_error(e, 500), "tried_hash": tried, "updated_at": items.now()},
                built.key,
            )
        except Exception:
            log.exception("couldn't record why the Genie space wasn't updated")


def _write(g: Gaia, ops: Any, row: Row | None, built: Built, actor: str, stats: Stats) -> Row:
    space_id = str((row or {}).get("space_id") or "")
    target = {"genie_space": space_id or "new", "title": built.title, "tables": built.tables}
    facts = {"tables": len(built.tables), "kpis": built.kpis, "benchmarks": built.benchmarks}
    with platform_write(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="genie_space",
        entity_id=built.key,
        op="genie_update" if space_id else "genie_create",
        target=target,
        before={"content_hash": (row or {}).get("content_hash")},
        intended={"content_hash": built.content_hash, **facts, "share_with": built.share_with},
    ) as w:
        kw = {"title": built.title, "description": built.description, "space": built.space}
        if not space_id:
            space_id, did = ops.create(parent_path=g.cfg.genie.parent_path, **kw), "created"
            # Kept at once: if the share below is refused, the next try updates this space and doesn't
            # make a second one.
            w.note(space_id=space_id)
            row = _save(
                g,
                row,
                {
                    "space_id": space_id,
                    "title": built.title,
                    "url": ops.url(space_id),
                    "updated_at": items.now(),
                },
                built.key,
            )
        elif ops.update(space_id, **kw):
            did = "updated"
        else:
            did = "gone"
        if did != "gone" and built.share_with:
            ops.share(space_id, built.share_with)
        w.note(space_id=space_id, did=did)
    if did == "gone":  # deleted in Databricks: that was someone's decision, so no new one is made
        return _save(g, row, {"space_id": None, "url": None, "error": REMOVED, "updated_at": items.now()})
    stats.spaces += 1
    if built.key == KEY or stats.wrote is None:
        stats.wrote = did
    return _save(
        g,
        row,
        {
            "space_id": space_id,
            "title": built.title,
            "url": ops.url(space_id),
            "content_hash": built.content_hash,
            **facts,
            "left_out": built.left_out,
            "shared_json": items.dumps(built.share_with),
            "updated_at": items.now(),
            "tried_hash": None,
            "error": None,
        },
        built.key,
    )


def asked(g: Gaia) -> list[str]:
    """Who people asked to share the spaces with from the app, on top of the groups in settings. Kept on
    the main space's row; the job gives every space Gaia keeps to each of them."""
    return [str(x) for x in items.loads((state(g) or {}).get("share_asked_json"), []) or []]


def _split(names: list[str]) -> tuple[list[str], list[str]]:
    """Groups, then people: a person is named by the address they sign in with."""
    names = sorted(set(names))
    return [n for n in names if "@" not in n], [n for n in names if "@" in n]


def share_name(name: str) -> str:
    """A group's name or a person's sign-in address, as someone typed it."""
    v = str(name or "").strip()
    if not v or len(v) > 200 or any(c in v for c in "`\n\r,;\"'"):
        raise ValueError("Enter one group name or one email address.")
    if SERVICE.fullmatch(v):
        raise ValueError("Share with a group or a person. Service principals aren't supported.")
    if "@" in v and (" " in v or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v)):
        raise ValueError(f"{v} doesn't look like an email address.")
    return v


def share(
    g: Gaia, names: list[str], *, actor: str, actor_type: ActorType | str = ActorType.USER
) -> list[str]:
    """Someone asks for these groups or people to be able to open the spaces and ask (D-193). It is kept and
    audited here; the publish job does it, because the app has no rights on the spaces (D-046). It adds to
    who can ask, takes nobody's access away, and gives no access to any table. Returns the names asked for.
    Raises ValueError when there is no space yet or a name isn't one."""
    names = sorted({share_name(n) for n in names if str(n).strip()})
    if not names:
        raise ValueError("Enter a group name or an email address.")
    main = state(g)
    if not main or not main.get("space_id") or main.get("error") == REMOVED:
        raise ValueError("There is no Genie space to share yet.")
    if not areas_ready(g):
        raise ValueError("Apply the latest Gaia update first: Settings, Updates.")
    before = asked(g)
    after = sorted({*before, *names})
    was = {"share_asked_json": main.get("share_asked_json"), "share_error": main.get("share_error")}
    # The record of who asked goes in before the names do (D-116): the publish job shares with whatever is
    # kept here, so a name must never be kept without it.
    items.logged_change(
        g.store,
        lambda: _save(g, main, {"share_asked_json": items.dumps(after), "share_error": None}),
        actor=actor,
        actor_type=actor_type,
        entity_type="genie_space",
        entity_id=KEY,
        action="genie_share",
        before={"share_with": before},
        after={"share_with": after},
        undo=lambda: _save(g, main, was),
    )
    return names


def _share_asked(g: Gaia, ops: Any, row: Row, want: list[str], actor: str) -> tuple[int, dict[str, str]]:
    """Give one space to whoever was asked for and doesn't have it yet, one audited write per name. Returns
    how many it added, and the names it couldn't add, each with why."""
    have = {str(x) for x in items.loads(row.get("also_shared_json"), []) or []}
    todo = sorted(set(want) - have)
    if not todo or not row.get("space_id") or row.get("error"):
        return 0, {}
    space_id = str(row["space_id"])
    refused: dict[str, str] = {}
    for name in todo:
        groups, users = _split([name])
        try:
            with platform_write(
                g.store,
                actor=actor,
                actor_type=ActorType.SERVICE,
                entity_type="genie_space",
                entity_id=str(row["space_key"]),
                op="genie_share",
                target={"genie_space": space_id, "share_with": name},
                before={"shared_with": sorted(have)},
                intended={"shared_with": sorted({*have, name})},
            ):
                ops.share(space_id, groups, users)
            have.add(name)
        except Exception as e:
            unknown = NO_SUCH.search(str(e))
            refused[name] = (
                "Databricks has no group or person by that name" if unknown else scrub_error(e, 200)
            )
    _save(g, row, {"also_shared_json": items.dumps(sorted(have))})
    return len(todo) - len(refused), refused


def again(g: Gaia, *, actor: str, actor_type: ActorType | str = ActorType.USER) -> bool:
    """A person asks for the spaces again after one was deleted or a write was refused: the next pass starts
    fresh for each. True when there was something to clear."""
    cleared = False
    for row in states(g):
        if not row.get("error"):
            continue
        key = str(row["space_key"])
        if row.get("space_id"):  # a refused update: keep the space, try the write again
            g.store.update(TABLE, {"error": None, "tried_hash": None}, {"space_key": key})
        else:
            g.store.delete(TABLE, {"space_key": key})
        items.audit(
            g.store,
            actor=actor,
            actor_type=actor_type,
            entity_type="genie_space",
            entity_id=key,
            action="genie_again",
            before={"error": row.get("error")},
        )
        cleared = True
    return cleared


def _check(g: Gaia, ops: Any, row: Row, built: Built, stats: Stats) -> Row:
    space_id = str(row["space_id"])
    if row.get("check_run_id") and row.get("check_status") == "running":
        got = ops.check(space_id, str(row["check_run_id"]))
        if got["done"]:
            stats.check_done, stats.correct, stats.questions = True, got["correct"], got["questions"]
            results = [
                {"question": _one_line(r["question"]), "verdict": r["verdict"], "sql": str(r["sql"])[:4000]}
                for r in got["results"]
            ]
            row = _save(
                g,
                row,
                {
                    "check_status": "done" if got["status"] == "DONE" else "failed",
                    "checked_at": items.now(),
                    "check_questions": got["questions"],
                    "check_correct": got["correct"],
                    "check_needs_review": got["needs_review"],
                    "check_results_json": items.dumps(results),
                },
            )
            items.audit(
                g.store,
                actor="gaia:genie",
                actor_type=ActorType.SERVICE,
                entity_type="genie_space",
                entity_id=KEY,
                action="genie_check",
                after={
                    "space_id": space_id,
                    "status": got["status"],
                    "questions": got["questions"],
                    "correct": got["correct"],
                    "needs_review": got["needs_review"],
                },
            )
        elif not _recent(row, "checked_at", CHECK_PATIENCE):
            row = _save(g, row, {"check_status": "failed", "checked_at": items.now()})
        return row
    cfg = g.cfg.genie
    due = cfg.check and built.benchmarks and row.get("check_hash") != row.get("content_hash")
    # Each question is one Genie answer, so a space that changes all day is still checked once a day.
    if due and not _recent(row, "checked_at", timedelta(hours=cfg.check_hours)):
        run_id = ops.start_check(space_id)
        stats.check_started = True
        row = _save(
            g,
            row,
            {
                "check_run_id": run_id,
                "check_status": "running",
                "check_hash": row.get("content_hash"),
                "checked_at": items.now(),  # when it was started, until it is done
            },
        )
    return row


def summary(g: Gaia) -> dict[str, Any] | None:
    """What the app says about the space: where it is, what is in it and how Genie did on the benchmarks."""
    rows = states(g)
    row = next((r for r in rows if str(r["space_key"]) == KEY), None)
    if not row or not (row.get("space_id") or row.get("error")):
        return None
    results = items.loads(row.get("check_results_json"), []) or []
    current = row.get("check_hash") == row.get("content_hash")
    settings = items.loads(row.get("shared_json"), []) or []
    added = items.loads(row.get("also_shared_json"), []) or []
    want = items.loads(row.get("share_asked_json"), []) or []
    return {
        "url": row.get("url"),
        "title": row.get("title"),
        "tables": int(row.get("tables") or 0),
        "kpis": int(row.get("kpis") or 0),
        "benchmarks": int(row.get("benchmarks") or 0),
        "left_out": int(row.get("left_out") or 0),  # approved tables this space had no room for
        "areas": [_area(r) for r in rows if str(r["space_key"]) != KEY],
        "updated_at": row.get("updated_at"),
        "removed": row.get("error") == REMOVED,
        "error": None if row.get("error") == REMOVED else row.get("error"),
        "shared_with": sorted({str(x) for x in [*settings, *added, *want]}),
        # asked for in the app and not done yet: the publish job does it
        "share_pending": sorted(set(want) - set(added)),
        "share_error": row.get("share_error"),
        "check": {
            "status": row.get("check_status"),
            "current": current,  # the last check was of the space as it is now
            "questions": int(row.get("check_questions") or 0),
            "correct": int(row.get("check_correct") or 0),
            "needs_review": int(row.get("check_needs_review") or 0),
            "at": row.get("checked_at"),
            "wrong": [r for r in results if r.get("verdict") != GOOD],
        }
        if row.get("check_run_id")
        else None,
    }


def _area(row: Row) -> dict[str, Any]:
    """One schema's space, as the app lists it under the main one."""
    return {
        "schema": str(row["space_key"]).removeprefix(AREA),
        "url": row.get("url"),
        "tables": int(row.get("tables") or 0),
        "left_out": int(row.get("left_out") or 0),
        "removed": row.get("error") == REMOVED,
        "error": None if row.get("error") == REMOVED else row.get("error"),
    }
