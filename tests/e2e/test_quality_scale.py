"""Quality 9.9 #3: a 10-million-row table with 30 rules is checked with one scan for the row rules."""

from __future__ import annotations

import os
import time

import pytest

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services.quality.executor import ROW_PASS_TAG, RuleToRun, evaluate_asset

pytestmark = pytest.mark.spark
ROWS = int(os.environ.get("GAIA_SCALE_ROWS", "10000000"))


class CountingEngine:
    def __init__(self, inner):
        self.inner, self.queries = inner, []

    def table_name(self, asset):
        return self.inner.table_name(asset)

    def sql(self, q):
        self.queries.append(q)
        return self.inner.sql(q)


def test_thirty_rules_one_scan(gaia_local) -> None:
    spark = gaia_local.engine.spark
    spark.sql(
        f"""CREATE OR REPLACE TEMP VIEW gaia_scale AS SELECT id, id % 1000 AS store, CAST(id % 97 AS DOUBLE) AS amt,
        CASE WHEN id % 100 = 0 THEN NULL ELSE concat('C', lpad(CAST(id % 100000 AS STRING), 5, '0')) END AS code,
        date_add(DATE'2024-01-01', CAST(id % 365 AS INT)) AS d1,
        date_add(DATE'2024-01-01', CAST(id % 365 AS INT) + 2) AS d2 FROM range({ROWS})"""
    )
    cols = [
        ("id", "bigint"),
        ("store", "bigint"),
        ("amt", "double"),
        ("code", "string"),
        ("d1", "date"),
        ("d2", "date"),
    ]
    schema = TableSchema(
        asset=AssetRef.parse("x.y.scale"), columns=[ColumnSchema(name=n, data_type=t) for n, t in cols]
    )
    specs = []
    for c, _ in cols:
        specs.append(RuleSpec(id=f"nn_{c}", type="not_null", column=c))
    for i in range(10):
        specs.append(RuleSpec(id=f"rng_{i}", type="range", column="amt", params={"min": 0, "max": 90 + i}))
    for i in range(5):
        specs.append(RuleSpec(id=f"pat_{i}", type="pattern", column="code", params={"regex": "^C[0-9]{5}$"}))
    specs += [
        RuleSpec(id="nf_d1", type="not_future", column="d1"),
        RuleSpec(id="cmp", type="column_comparison", params={"left": "d2", "op": ">=", "right": "d1"}),
        RuleSpec(
            id="av", type="accepted_values", column="store", params={"values": [str(i) for i in range(990)]}
        ),
        RuleSpec(id="len", type="max_length", column="code", params={"max": 6}),
    ]
    specs += [
        RuleSpec(id=f"cs_{i}", type="custom_sql", params={"row_condition": f"amt <= {50 + i} OR store > 0"})
        for i in range(5)
    ]
    assert len(specs) == 30
    eng = CountingEngine(gaia_local.engine)
    gaia_local.engine = eng
    t = time.monotonic()
    ev = evaluate_asset(
        gaia_local,
        schema.asset,
        [RuleToRun(s.id, 1, s) for s in specs],
        schema=schema,
        table="gaia_scale",
        with_samples=False,
    )
    elapsed = time.monotonic() - t
    assert ev.row_count == ROWS and all(r.error is None for r in ev.results)
    scans = [q for q in eng.queries if "gaia_scale" in q]
    assert len(scans) == 1 and ROW_PASS_TAG in scans[0]  # every rule and stat in one pass
    failing = {r.rule_id for r in ev.results if not r.passed}
    assert "nn_code" in failing and "av" in failing and "nn_id" not in failing
    print(f"\n{ROWS:,} rows, 30 rules, 1 scan: {elapsed:.1f}s")
