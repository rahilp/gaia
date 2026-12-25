"""Demo data that changes between pipeline runs (Pipelines spec 12.17). Dev only, like the rest of
``gaia.demo`` (D-054).

- ``write_partner_drop``: a CSV partner feed in a volume folder (Auto Loader source).
- ``apply_change_batch``: the second ERP changes in place: address and email updates, soft deletes,
  new and late-arriving order lines.
- ``inject_bad_rows``: order lines with a null key and a future date, for quarantine checks.
"""

from __future__ import annotations

import csv
import io
import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

PARTNER_DIR = ("_volumes", "landing", "partner_feed")  # /Volumes/<catalog>/landing/partner_feed
PARTNER_COLS = ["PARTNER_CODE", "MBR_ID", "LOC_NO", "VISIT_TS", "FEE_AMT"]


def partner_dir(data_dir: Path) -> Path:
    return data_dir.joinpath(*PARTNER_DIR)


def write_partner_drop(
    data_dir: Path, as_of: date, seed: int = 42, *, batch: int = 0, rows: int = 200
) -> Path:
    """``partner_file`` in the local stand-in for the volume."""
    members = pq.read_table(data_dir / "crm" / "mbr_mstr.parquet", columns=["MBR_ID"]).column(0).to_pylist()
    name, text = partner_file(members, as_of, seed, batch=batch, rows=rows)
    out = partner_dir(data_dir) / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, newline="")
    return out


def partner_file(
    members: Sequence[str | None], as_of: date, seed: int = 42, *, batch: int = 0, rows: int = 200
) -> tuple[str, str]:
    """One CSV file of partner gym visits (ClassPass-style) for members of the demo CRM: its name and text."""
    rng = random.Random(seed + 3003 + batch)
    known = [m for m in members if m]
    day = as_of + timedelta(days=batch)
    fh = io.StringIO(newline="")
    w = csv.writer(fh)
    w.writerow(PARTNER_COLS)
    for _ in range(rows):
        ts = datetime(day.year, day.month, day.day, tzinfo=UTC) - timedelta(minutes=rng.randint(0, 1439))
        w.writerow(
            [
                rng.choice(["CPASS", "GYMPASS"]),
                rng.choice(known),
                rng.choice([101, 102, 103, 104, 105]),
                ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                f"{rng.choice([4.5, 6.0, 7.25]):.2f}",
            ]
        )
    return f"partner_visits_{day.isoformat()}.csv", fh.getvalue()


def _rewrite(path: Path, rows: list[dict[str, Any]], schema: pa.Schema) -> None:
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)


def apply_change_batch(
    data_dir: Path, batch: int = 1, seed: int = 42, *, now: datetime | None = None
) -> dict[str, Any]:
    """Change erp2 in place, as a source ERP does between loads. Returns what changed (for tests)."""
    rng = random.Random(seed + 4004 + batch)
    now = now or datetime.now(UTC).replace(microsecond=0)
    hdr_path = data_dir / "erp2" / "cust_hdr.parquet"
    hdr = pq.read_table(hdr_path)
    rows = hdr.to_pylist()
    live = [i for i, r in enumerate(rows) if r["IS_DELETED"] == "N" and r["IS_TEST"] == "N"]
    picked = rng.sample(live, 25)
    moved, deleted = picked[:20], picked[20:]
    for i in moved:
        rows[i]["REGION"] = rng.choice(["West", "East", "Central", "South"])
        rows[i]["EMAIL"] = f"moved{batch}.{rows[i]['CUST_NO'].lower()}@example.com"
        rows[i]["UPDATED_TS"] = now
    for i in deleted:
        rows[i]["IS_DELETED"] = "Y"
        rows[i]["UPDATED_TS"] = now
    _rewrite(hdr_path, rows, hdr.schema)

    addr_path = data_dir / "erp2" / "cust_addr.parquet"
    addr = pq.read_table(addr_path)
    arows = addr.to_pylist()
    keys = {(rows[i]["COMPANY_CODE"], rows[i]["CUST_NO"]) for i in moved}
    for a in arows:
        if (a["COMPANY_CODE"], a["CUST_NO"]) in keys and a["ADDR_TYPE"] == "PRI":
            a["ADDR_LINE1"] = f"{rng.randint(10, 9999)} Elm St"
    _rewrite(addr_path, arows, addr.schema)

    line_path = data_dir / "erp2" / "ord_line.parquet"
    lines = pq.read_table(line_path)
    lrows = lines.to_pylist()
    top = max(int(r["ORDER_NO"][2:]) for r in lrows)
    new: list[dict[str, Any]] = []
    for o in range(40):
        cust = rows[rng.choice(live)]
        late = o >= 35  # the last five are orders from weeks ago that only arrive now
        od = (now - timedelta(days=rng.randint(30, 60) if late else rng.randint(0, 1))).date()
        qty = rng.randint(1, 5)
        new.append(
            {
                "COMPANY_CODE": cust["COMPANY_CODE"],
                "ORDER_NO": f"SO{top + 1 + o}",
                "LINE_NO": 1,
                "CUST_NO": cust["CUST_NO"],
                "ORDER_DT": od,
                "ITEM_SKU": lrows[0]["ITEM_SKU"],
                "QTY": qty,
                "LINE_AMT": round(qty * rng.uniform(5.0, 80.0), 2),
                "LOADED_TS": now,
            }
        )
    _rewrite(line_path, lrows + new, lines.schema)
    return {
        "moved": sorted(keys),
        "deleted": sorted((rows[i]["COMPANY_CODE"], rows[i]["CUST_NO"]) for i in deleted),
        "new_lines": [r["ORDER_NO"] for r in new],
        "late_lines": [r["ORDER_NO"] for r in new[35:]],
    }


def inject_bad_rows(data_dir: Path, *, now: datetime | None = None) -> list[str]:
    """Two bad order lines: one with no order number (null key), one dated a year ahead."""
    now = now or datetime.now(UTC).replace(microsecond=0)
    path = data_dir / "erp2" / "ord_line.parquet"
    t = pq.read_table(path)
    rows = t.to_pylist()
    base = dict(rows[0])
    bad = [
        {**base, "ORDER_NO": None, "LINE_NO": 1, "LOADED_TS": now},
        {
            **base,
            "ORDER_NO": "SO999999",
            "LINE_NO": 1,
            "ORDER_DT": (now + timedelta(days=365)).date(),
            "LOADED_TS": now,
        },
    ]
    _rewrite(path, rows + bad, t.schema)
    return ["<null>", "SO999999"]
