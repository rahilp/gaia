"""An open problem in words anyone at the company can act on: what happened, what it was and is, whom to ask and what
to do. Gaia writes them from its own counts. The model's words are used where they are plain; "0.0 baseline median
fail_rate" and "check the ETL pipeline" never reach a person, also not from problems that are already stored."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.domain.rule_words import number, said, share
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.ownership import owner_for

_ENGINEER = re.compile(
    r"fail[_ ]?rate|null_pct|baseline|median|z[- _]?score|\bmetrics?\b|\bETL\b|pipeline|upstream|downstream"
    r"|\bschema\b|anomal|lineage|\bwindow\b|\b[01]\.0\b(?!%)|\w+\.\w+\.\w+|\b[a-z0-9]+_[a-z0-9_]+\b",
    re.IGNORECASE,
)


def plain(text: Any) -> str:
    """``text`` when it is written for people, else ""."""
    t = " ".join(str(text or "").split())
    return "" if _ENGINEER.search(t) else t


def a_day(t: datetime) -> str:
    return f"{t:%b} {t.day}, {t:%H:%M} UTC"


def _time(v: Any) -> datetime | None:
    try:
        t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def newest(result: Mapping[str, Any] | None) -> datetime | None:
    """When the newest row of a table is from, as a freshness check counted it."""
    at = _time((result or {}).get("evaluated_at"))
    age = (result or {}).get("metric_value")
    if at is None or age is None:
        return None
    t = at - timedelta(hours=float(age))
    # the age was counted moments before or after ``at``: a load at midnight must not read as the day before
    near = timedelta(minutes=5)
    return datetime.fromtimestamp(round(t.timestamp() / near.total_seconds()) * near.total_seconds(), UTC)


def late(table: str, result: Mapping[str, Any] | None, when: Callable[[datetime], str] = a_day) -> str:
    """What a failing freshness rule found, with the day."""
    t, age = newest(result), (result or {}).get("metric_value")
    if t is None:
        return f"{table} holds no row with a date, so Gaia can't tell when it was last loaded"
    if float(age or 0) < 0:
        return f"The newest date in {table} is in the future: {when(t)}"
    return f"{table} has had no new data since {when(t)}"


def _age(hours: float) -> str:
    n = round(hours) if hours < 72 else round(hours / 24)
    unit = "hour" if hours < 72 else "day"
    return f"{n:,} {unit}{'' if n == 1 else 's'}"


@dataclass(frozen=True)
class Said:
    title: str
    cause: str
    todo: str
    measured: list[tuple[str, str]] = field(default_factory=list)  # what it was and is, with its unit
    over: str = ""  # the last check found it in order again


def whom(g: Gaia, asset_id: str, me: str = "") -> str:
    """Who can say more about a table: its owner by name, or how to find out."""
    own = owner_for(g, asset_id)
    person = own.owner or own.reviewer
    mail = f" ({own.owner_email})" if own.owner and own.owner_email else ""
    if me and me.lower() in {str(x).lower() for x in (own.owner, own.owner_email, own.reviewer) if x}:
        return "You are down as the owner of this table. Ask whoever loads it"
    if own.domain is None and person.lower() in {"admins", g.admin_principal().lower()}:
        return (
            "Nobody is set as the owner of this table yet. Ask whoever loads it, and set an owner under Settings, "
            "Business owners"
        )
    return f"Ask {person}{mail}, who looks after this table"


def _pct(v: Any) -> str:
    x = float(v or 0)
    return "0%" if not x else "less than 0.1%" if x < 0.001 else f"{100 * x:.1f}%".replace(".0%", "%")


def _count(v: Any) -> str:
    return "" if v is None else f"{round(float(v)):,}"


def _counted(found: Mapping[str, Any] | None) -> tuple[int, int]:
    """The rows that break a rule and the rows that were read, or 0 and 0 when the check has no count: it couldn't
    run, or this person isn't shown it. That is never "no row breaks it"."""
    r = found or {}
    samples = items.loads(r.get("samples_json"), None)
    if r.get("rows_failed") is None or (isinstance(samples, dict) and samples.get("error")):
        return 0, 0
    return int(r["rows_failed"]), int(r.get("rows_checked") or 0)


def _old_numbers(text: str, inc: Mapping[str, Any], found: Mapping[str, Any], bad: int, seen: int) -> bool:
    """Whether the words a problem was opened with give numbers that a newer check has replaced."""
    if inc.get("run_id") and inc["run_id"] == found.get("run_id"):
        return False
    numbers = set(re.findall(r"\d+(?:[.,]\d+)*", text))
    return bool(numbers) and not {f"{bad:,}", f"{seen:,}"} <= numbers


def say(
    g: Gaia,
    inc: Mapping[str, Any],
    *,
    table: str,
    rule: Mapping[str, Any] | None = None,
    found: Mapping[str, Any] | None = None,
    column: str = "",
    when: Callable[[datetime], str] = a_day,
    me: str = "",
) -> Said:
    """``table`` and ``column``: their names for people. ``found``: the newest result of the check behind it."""
    kind = str(inc.get("kind") or "").split(":")[-1]
    was, now = inc.get("baseline_value"), inc.get("detected_value")
    ask = whom(g, str(inc["asset_id"]), me)
    summary, cause, todo = (plain(inc.get(k)) for k in ("summary", "likely_cause", "suggested_action"))
    type_ = str((rule or {}).get("rule_type") or "")
    over = "The last check found it in order again." if found and found.get("passed") in (True, 1) else ""
    if type_ == "freshness":
        hours = float((items.loads((rule or {}).get("params_json"), {}) or {}).get("max_age_hours") or 0)
        t, age = newest(found), (found or {}).get("metric_value")
        title = late(table, found, when)
        if over:
            title = f"New data arrived late in {table}"
        return Said(
            title,
            "The job that loads this table didn't run, or it ran and found no new rows.",
            f"{ask}, and ask whether the last load ran. Once new data is in, run the checks again. If nobody loads "
            "this table any more, retire the rule.",
            [
                ("New data is expected", f"every {_age(hours)}" if hours else ""),
                ("Newest data", when(t) if t else "No date found"),
                ("Age at the last check", _age(float(age)) if age is not None and float(age) >= 0 else ""),
            ],
            over,
        )
    if rule and type_ == "row_count_change":
        return Said(
            f"The number of rows in {table} changed more than usual",
            cause or "The last load brought only part of the rows, or brought some of them twice.",
            f"{ask}, and ask whether the last load was complete.",
            [("What the rule says", said(rule))],
            over,
        )
    if rule:
        bad, seen = _counted(found)
        title = (
            f"{said(rule).rstrip('.')}: rows in {table} {'broke' if over and not bad else 'break'} this rule"
        )
        if bad and seen:
            title = f"{bad:,} of {seen:,} rows in {table} break a rule: {said(rule).rstrip('.')}"
        if summary and not (seen and _old_numbers(summary, inc, found or {}, bad, seen)):
            title = summary
        return Said(
            title,
            cause or "Something changed in how the rows are entered or loaded, or the rule no longer fits.",
            todo
            or f"Look at the rows below, under See rows. {ask}. If the rows are fine, open the rule and change it.",
            [
                ("Rows that broke it before", _pct(was)),
                (
                    "Rows that break it now",
                    f"{bad:,} of {seen:,} ({share(bad, seen)})" if seen else _pct(now),
                ),
            ],
            over,
        )
    col = column or "A column"
    shown: dict[str, tuple[str, list[tuple[str, str]]]] = {
        "null_pct": (
            f"{col} is blank in {_pct(now)} of the rows in {table}. It used to be {_pct(was)}",
            [("Blank before", f"{_pct(was)} of the rows"), ("Blank now", f"{_pct(now)} of the rows")],
        ),
        "distinct": (
            f"{col} in {table} has {_count(now)} different values. It used to have {_count(was)}",
            [("Different values before", _count(was)), ("Different values now", _count(now))],
        ),
        "row_count": (
            f"{table} has {_count(now)} rows. It usually has {_count(was)}",
            [("Rows before", _count(was)), ("Rows now", _count(now))],
        ),
    }
    title, measured = shown.get(kind, (f"Something changed in {table}", []))
    if kind == "schema_change":
        title = str(inc.get("summary") or "").replace(str(inc["asset_id"]), table) or title
    return Said(
        summary or title,
        cause or "Something changed in how this table is loaded, or in the system it comes from.",
        todo or f"{ask}, and ask what changed in the last load.",
        measured,
        over,
    )


def expected(rule: Mapping[str, Any] | None) -> str:
    """How often a table should get new data, as its rule says, for a message."""
    hours = (items.loads((rule or {}).get("params_json"), {}) or {}).get("max_age_hours")
    return f"New data should arrive at least every {number(hours)} hours." if hours else ""
