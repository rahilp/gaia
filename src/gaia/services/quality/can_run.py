"""Whether a rule can run on its table, asked before anyone's approval counts.

An approved rule that can't run checks nothing, and nobody notices. So approving is refused while the rule can't
run, whoever approves it and from wherever, and the refusal names what is wrong, such as a column that isn't there.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef, TableSchema
from gaia.domain.scrub import plain_error, scrub_error
from gaia.services.container import Gaia
from gaia.services.quality.compiler import RuleCompileError, compile_rule, no_column
from gaia.services.quality.executor import RuleResult, RuleToRun, evaluate_asset
from gaia.services.quality.rules import spec_from_row

log = logging.getLogger(__name__)


class RuleCantRun(ValueError):
    """Why a rule isn't approved. It holds the rule's own words and column names and no data, so it is shown as
    it is."""

    as_written = True


def _compiled(g: Gaia, row: Row, describe: Callable[[AssetRef], TableSchema]) -> None:
    spec, asset = spec_from_row(row), AssetRef.parse(str(row["asset_id"]))
    there = None
    if spec.type == "referential":
        try:
            ref = AssetRef.parse(str(spec.params.get("ref_asset")))
            there = g.engine.table_name(ref)
        except Exception as e:
            raise RuleCompileError("the table it points to isn't one Gaia knows") from e
        name = str(spec.params.get("ref_column") or "")
        if name and (held := describe(ref)).column(name) is None:
            raise no_column(held, name, "column")
    compile_rule(spec, describe(asset), "t", ref_table=there)


def try_rule(g: Gaia, row: Row) -> RuleResult:
    """Run the rule on today's data. Raises ``RuleCantRun`` with the reason when it can't."""
    try:
        _compiled(g, row, g.collector.describe)
        asset = AssetRef.parse(str(row["asset_id"]))
        run = RuleToRun(str(row["rule_id"]), int(row["version"]), spec_from_row(row))
        res = evaluate_asset(g, asset, [run], with_stats=False).results[0]
    except RuleCompileError as e:
        raise RuleCantRun(_sentence(str(e))) from e
    except Exception as e:  # half a value typed, or a table Gaia can't read now
        raise RuleCantRun(_sentence(plain_error(e))) from e
    if res.error:
        raise RuleCantRun(_sentence(plain_error(res.error)))
    return res


def _sentence(why: str) -> str:
    why = why.strip()
    return why[:1].upper() + why[1:] + ("" if why.endswith((".", "?", "!")) else ".")


def check(
    g: Gaia, row: Row, *, run: bool, describe: Callable[[AssetRef], TableSchema] | None = None
) -> RuleResult | None:
    """Raise ``RuleCantRun`` when this rule can't be approved. ``run``: someone changed what it checks, or its last
    try failed, so it runs on the data now, and the result is returned. Otherwise it was tried when it was drafted,
    and only what it names is looked up again."""
    if run:
        try:
            return try_rule(g, row)
        except RuleCantRun as e:
            raise RuleCantRun(f"This rule can't run, so it wasn't approved. {e}") from e
    try:
        _compiled(g, row, describe or g.collector.describe)
    except RuleCompileError as e:
        raise RuleCantRun(f"This rule can't run, so it wasn't approved. {_sentence(str(e))}") from e
    except Exception as e:  # the table can't be read at the moment: that says nothing about the rule
        log.warning("couldn't look at the table of %s: %s", row.get("rule_id"), scrub_error(e, 200))
    return None
