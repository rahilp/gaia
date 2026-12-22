"""Generate the "Crunchy Fit" demo dataset (spec Section 15).

Deterministic for a given ``--seed`` and ``--as-of`` date. Writes:

- ``<out>/<schema>/<table>.parquet`` for crm, pos, erp and erp2 tables
- ``<out>/queries.sql`` (the planted query log) and ``<out>/query_history.json`` (as if replayed)
- ``<out>/lineage.json``, ``<out>/platform_metadata.json`` (owners, existing comments, tags)

Usage: python demo/generate_demo_data.py --out demo/data [--as-of 2026-12-17] [--seed 42]
(``gaia.demo.load`` writes the same dataset to a Databricks dev workspace, on request only.)
"""

from __future__ import annotations

import argparse
import json
import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

CATALOG = "gaia_demo"
SCHEMAS = ("crm", "pos", "erp", "erp2")

FIRST = [
    "Ava",
    "Liam",
    "Mia",
    "Noah",
    "Zoe",
    "Ethan",
    "Emma",
    "Lucas",
    "Aria",
    "Mason",
    "Lily",
    "Logan",
    "Chloe",
    "Elijah",
    "Nora",
    "James",
    "Riley",
    "Aiden",
    "Layla",
    "Owen",
    "Maya",
    "Caleb",
    "Ella",
    "Ryan",
]
LAST = [
    "Smith",
    "Johnson",
    "Lee",
    "Brown",
    "Garcia",
    "Miller",
    "Davis",
    "Martinez",
    "Lopez",
    "Wilson",
    "Anderson",
    "Thomas",
    "Moore",
    "Jackson",
    "Martin",
    "Clark",
    "Lewis",
    "Walker",
    "Young",
    "King",
]
STATES = ["CA", "TX", "FL", "NY", "IL", "PA", "OH", "GA", "NC", "MI", "WA", "AZ", "CO", "MA", "TN"]
CITIES = ["Springfield", "Riverside", "Franklin", "Greenville", "Fairview", "Madison", "Georgetown", "Salem"]
REGIONS = ["NE", "SE", "MW", "SW", "W"]
SKUS = [f"SKU-{n:04d}" for n in range(1000, 1060)]

N_LOC = 25
N_MEMBERS = 2000
N_CUST = 1500
N_TXN = 8000


@dataclass
class Dataset:
    tables: dict[str, dict[str, list[Any]]] = field(default_factory=dict)
    types: dict[str, dict[str, pa.DataType]] = field(default_factory=dict)

    def add(self, name: str, columns: dict[str, tuple[pa.DataType, list[Any]]]) -> None:
        self.tables[name] = {k: v[1] for k, v in columns.items()}
        self.types[name] = {k: v[0] for k, v in columns.items()}


def _pick_rows(rng: random.Random, n: int, share: float) -> set[int]:
    k = max(1, round(n * share))
    return set(rng.sample(range(n), k))


def build(as_of: date, seed: int = 42) -> Dataset:
    rng = random.Random(seed)
    ds = Dataset()
    now = datetime(as_of.year, as_of.month, as_of.day, 6, 0, tzinfo=UTC)
    fresh_ts = now - timedelta(hours=5)

    # ---- erp.loc (issue 10: stale, last load 10 days ago) -------------------------------------
    loc_ids = list(range(101, 101 + N_LOC))
    ds.add(
        "erp.loc",
        {
            "LOC_NO": (pa.int32(), loc_ids),
            "LOC_NM": (pa.string(), [f"Crunchy Fit {CITIES[i % len(CITIES)]} {i + 1}" for i in range(N_LOC)]),
            "REGION": (pa.string(), [REGIONS[i % len(REGIONS)] for i in range(N_LOC)]),
            "OPEN_DT": (
                pa.date32(),
                [date(2012, 1, 1) + timedelta(days=rng.randint(0, 4000)) for _ in loc_ids],
            ),
            "LOAD_TS": (pa.timestamp("us", tz="UTC"), [now - timedelta(days=10, hours=2)] * N_LOC),
        },
    )

    # ---- erp.cust (STATUS and CD2 are the planted ambiguous columns) ---------------------------
    cust_nos = [f"C{10001 + i}" for i in range(N_CUST)]
    ds.add(
        "erp.cust",
        {
            "CUST_NO": (pa.string(), cust_nos),
            "CUST_NM": (pa.string(), [f"{rng.choice(FIRST)} {rng.choice(LAST)}" for _ in cust_nos]),
            "REGION": (pa.string(), [rng.choice(REGIONS) for _ in cust_nos]),
            "OPEN_DT": (
                pa.date32(),
                [date(2015, 1, 1) + timedelta(days=rng.randint(0, 3500)) for _ in cust_nos],
            ),
            "STATUS": (pa.string(), [rng.choices("AIFP", weights=[70, 15, 10, 5])[0] for _ in cust_nos]),
            "CD2": (pa.string(), [rng.choices("RWX", weights=[80, 15, 5])[0] for _ in cust_nos]),
            "LOAD_TS": (pa.timestamp("us", tz="UTC"), [fresh_ts] * N_CUST),
        },
    )

    # ---- crm.mbr_mstr (issue 1: null MBR_ID 0.5%) ---------------------------------------------
    member_ids = [f"M{100001 + i}" for i in range(N_MEMBERS)]
    null_ids = _pick_rows(rng, N_MEMBERS, 0.005)
    first = [rng.choice(FIRST) for _ in member_ids]
    last = [rng.choice(LAST) for _ in member_ids]
    ds.add(
        "crm.mbr_mstr",
        {
            "MBR_ID": (pa.string(), [None if i in null_ids else m for i, m in enumerate(member_ids)]),
            "FST_NM": (pa.string(), first),
            "LST_NM": (pa.string(), last),
            "C_EML": (
                pa.string(),
                [
                    f"{f.lower()}.{lname.lower()}{i}@example.com"
                    for i, (f, lname) in enumerate(zip(first, last, strict=True))
                ],
            ),
            "MBR_STS_CD": (
                pa.string(),
                [rng.choices("AIFP", weights=[65, 20, 10, 5])[0] for _ in member_ids],
            ),
            "JN_DT": (pa.date32(), [as_of - timedelta(days=rng.randint(30, 3000)) for _ in member_ids]),
            "HM_LOC_NO": (pa.int32(), [rng.choice(loc_ids) for _ in member_ids]),
            "CUST_NO": (
                pa.string(),
                [rng.choice(cust_nos) if rng.random() < 0.75 else None for _ in member_ids],
            ),
            "LOAD_TS": (pa.timestamp("us", tz="UTC"), [fresh_ts] * N_MEMBERS),
        },
    )

    # ---- crm.mbr_addr (issue 5: invalid ST_CD; issue 9: 4-digit ZIP; 1% blank ZIP baseline) ----
    bad_state = _pick_rows(rng, N_MEMBERS, 0.01)
    short_zip = _pick_rows(rng, N_MEMBERS, 0.01)
    blank_zip = _pick_rows(rng, N_MEMBERS, 0.01) - short_zip
    zips: list[str | None] = []
    for i in range(N_MEMBERS):
        if i in blank_zip:
            zips.append(None)
        elif i in short_zip:
            zips.append(f"{rng.randint(1000, 9999)}")
        else:
            zips.append(f"{rng.randint(10000, 99999)}")
    ds.add(
        "crm.mbr_addr",
        {
            "MBR_ID": (pa.string(), member_ids),
            "ADDR_LN1": (
                pa.string(),
                [
                    f"{rng.randint(10, 9999)} {rng.choice(['Oak', 'Pine', 'Main', 'Elm', 'Cedar'])} {rng.choice(['St', 'Ave', 'Rd'])}"
                    for _ in member_ids
                ],
            ),
            "CTY": (pa.string(), [rng.choice(CITIES) for _ in member_ids]),
            "ST_CD": (
                pa.string(),
                [
                    rng.choice(["XX", "ZZ", "QQ"]) if i in bad_state else rng.choice(STATES)
                    for i in range(N_MEMBERS)
                ],
            ),
            "ZIP5": (pa.string(), zips),
            "LOAD_TS": (pa.timestamp("us", tz="UTC"), [fresh_ts] * N_MEMBERS),
        },
    )

    # ---- pos.txn_hdr (issues 2, 3, 4, 6, 7, 8) -----------------------------------------------
    txn_ids = [f"T{5000001 + i}" for i in range(N_TXN)]
    future = _pick_rows(rng, N_TXN, 0.005)
    ship_before = _pick_rows(rng, N_TXN, 0.01)
    negative = _pick_rows(rng, N_TXN, 0.005)
    refund_gt = _pick_rows(rng, N_TXN, 0.003)
    orphan = _pick_rows(rng, N_TXN, 0.01)
    rows: list[dict[str, Any]] = []
    for i, tid in enumerate(txn_ids):
        od = as_of - timedelta(days=rng.randint(1, 720))
        if i in future:
            od = as_of + timedelta(days=rng.randint(30, 900))
        sd = od + timedelta(days=rng.randint(0, 6))
        if i in ship_before:
            sd = od - timedelta(days=rng.randint(1, 10))
        amt = round(rng.uniform(9.99, 249.0), 2)
        if i in negative:
            amt = -amt
        tax = round(abs(amt) * 0.0725, 2)
        rfnd: float | None = None
        if rng.random() < 0.08:
            rfnd = round(abs(amt) * rng.choice([0.25, 0.5, 1.0]), 2)
        if i in refund_gt:
            rfnd = round(abs(amt) * 1.5, 2)
        rows.append(
            {
                "TXN_ID": tid,
                "MBR_ID": rng.choice(member_ids),
                "LOC_NO": rng.randint(901, 905) if i in orphan else rng.choice(loc_ids),
                "C_O_D": od,
                "SHP_DT": sd,
                "INV_DT": od + timedelta(days=rng.randint(0, 3)),
                "AMT": amt,
                "TAX_AMT": tax,
                "RFND_AMT": rfnd,
                "PMT_TYP": rng.choices(["CARD", "CASH", "ACH"], weights=[80, 10, 10])[0],
                "LOAD_TS": fresh_ts,
            }
        )
    for i in rng.sample(range(N_TXN), 40):  # issue 2: 40 duplicate TXN_IDs
        rows.append(dict(rows[i]))
    hdr_cols = list(rows[0].keys())
    hdr_types = {
        "TXN_ID": pa.string(),
        "MBR_ID": pa.string(),
        "LOC_NO": pa.int32(),
        "C_O_D": pa.date32(),
        "SHP_DT": pa.date32(),
        "INV_DT": pa.date32(),
        "AMT": pa.float64(),
        "TAX_AMT": pa.float64(),
        "RFND_AMT": pa.float64(),
        "PMT_TYP": pa.string(),
        "LOAD_TS": pa.timestamp("us", tz="UTC"),
    }
    ds.add("pos.txn_hdr", {c: (hdr_types[c], [r[c] for r in rows]) for c in hdr_cols})

    # ---- pos.txn_dtl (DT1 / DT2: line order vs ship date, resolvable only via query aliases) -----
    dtl: dict[str, list[Any]] = {
        k: [] for k in ("TXN_ID", "LN_NO", "SKU", "QTY", "UNIT_PRC", "DT1", "DT2", "LOAD_TS")
    }
    for r in rows[:N_TXN]:
        for ln in range(1, rng.randint(1, 4) + 1):
            dtl["TXN_ID"].append(r["TXN_ID"])
            dtl["LN_NO"].append(ln)
            dtl["SKU"].append(rng.choice(SKUS))
            dtl["QTY"].append(rng.randint(1, 5))
            dtl["UNIT_PRC"].append(round(rng.uniform(4.99, 89.0), 2))
            dtl["DT1"].append(r["C_O_D"])
            dtl["DT2"].append(r["SHP_DT"] + timedelta(days=rng.randint(0, 2)))
            dtl["LOAD_TS"].append(fresh_ts)
    dtl_types = {
        "TXN_ID": pa.string(),
        "LN_NO": pa.int32(),
        "SKU": pa.string(),
        "QTY": pa.int32(),
        "UNIT_PRC": pa.float64(),
        "DT1": pa.date32(),
        "DT2": pa.date32(),
        "LOAD_TS": pa.timestamp("us", tz="UTC"),
    }
    ds.add("pos.txn_dtl", {c: (dtl_types[c], v) for c, v in dtl.items()})
    build_erp2(ds, as_of, seed, erp_cust=cust_nos, erp_names=ds.tables["erp.cust"]["CUST_NM"])
    return ds


# ---------------------------------------------------------------------------------------------------
# Query log
# ---------------------------------------------------------------------------------------------------
QUERY_TEMPLATES: list[tuple[int, str]] = [
    # Revenue variant 1: gross, by order date
    (
        30,
        "SELECT date_trunc('month', h.C_O_D) AS order_month, SUM(h.AMT) AS revenue FROM {c}.pos.txn_hdr h "
        "WHERE h.C_O_D >= '{d}' GROUP BY date_trunc('month', h.C_O_D)",
    ),
    # Revenue variant 2: net of refunds
    (
        20,
        "SELECT h.LOC_NO AS location_id, SUM(h.AMT - COALESCE(h.RFND_AMT, 0)) AS net_revenue "
        "FROM {c}.pos.txn_hdr h WHERE h.C_O_D >= '{d}' GROUP BY h.LOC_NO",
    ),
    # Revenue variant 3: excluding tax
    (
        12,
        "SELECT l.REGION AS region, SUM(h.AMT - h.TAX_AMT) AS revenue FROM {c}.pos.txn_hdr h "
        "JOIN {c}.erp.loc l ON h.LOC_NO = l.LOC_NO WHERE h.C_O_D >= '{d}' GROUP BY l.REGION",
    ),
    # Revenue variant 4: gross, by invoice date
    (
        8,
        "SELECT date_trunc('month', INV_DT) AS invoice_month, SUM(AMT) AS revenue FROM {c}.pos.txn_hdr "
        "WHERE INV_DT >= '{d}' GROUP BY date_trunc('month', INV_DT)",
    ),
    # Active members variant 1: status A only
    (15, "SELECT COUNT(DISTINCT MBR_ID) AS active_members FROM {c}.crm.mbr_mstr WHERE MBR_STS_CD = 'A'"),
    # Active members variant 2: status A or F (frozen counted as active)
    (
        8,
        "SELECT m.HM_LOC_NO AS home_location, COUNT(DISTINCT m.MBR_ID) AS active_members "
        "FROM {c}.crm.mbr_mstr m WHERE m.MBR_STS_CD IN ('A', 'F') GROUP BY m.HM_LOC_NO",
    ),
    # Alias-revealing queries
    (
        15,
        "SELECT TXN_ID AS transaction_id, C_O_D AS order_date, SHP_DT AS ship_date, AMT AS amount "
        "FROM {c}.pos.txn_hdr WHERE C_O_D >= '{d}'",
    ),
    (
        10,
        "SELECT m.MBR_ID AS member_id, m.FST_NM AS first_name, m.LST_NM AS last_name, m.JN_DT AS join_date, "
        "m.MBR_STS_CD AS member_status, a.ST_CD AS state, a.ZIP5 AS zip_code FROM {c}.crm.mbr_mstr m "
        "JOIN {c}.crm.mbr_addr a ON m.MBR_ID = a.MBR_ID",
    ),
    (
        10,
        "SELECT d.TXN_ID, d.LN_NO AS line_number, d.SKU AS product_sku, d.QTY AS quantity, "
        "d.UNIT_PRC AS unit_price, d.DT1 AS line_order_date, d.DT2 AS line_ship_date FROM {c}.pos.txn_dtl d "
        "WHERE d.DT2 >= '{d}'",
    ),
    (
        8,
        "SELECT h.TXN_ID AS transaction_id, h.RFND_AMT AS refund_amount, h.TAX_AMT AS tax_amount, "
        "h.PMT_TYP AS payment_type FROM {c}.pos.txn_hdr h WHERE h.RFND_AMT > 0",
    ),
    (
        10,
        "SELECT c.CUST_NO AS customer_number, c.CUST_NM AS customer_name, c.REGION, "
        "c.OPEN_DT AS account_open_date FROM {c}.erp.cust c JOIN {c}.crm.mbr_mstr m ON c.CUST_NO = m.CUST_NO",
    ),
    (
        6,
        "SELECT l.LOC_NO AS location_id, l.LOC_NM AS location_name, l.REGION AS region, "
        "l.OPEN_DT AS opened_on FROM {c}.erp.loc l",
    ),
    (
        8,
        "SELECT h.TXN_ID, h.INV_DT AS invoice_date, h.C_O_D FROM {c}.pos.txn_hdr h "
        "JOIN {c}.crm.mbr_mstr m ON h.MBR_ID = m.MBR_ID WHERE m.MBR_STS_CD = 'A'",
    ),
    (6, "SELECT C_EML AS email FROM {c}.crm.mbr_mstr WHERE MBR_STS_CD = 'A'"),
    (4, "SELECT a.CTY AS city, a.ADDR_LN1 AS street_address FROM {c}.crm.mbr_addr a WHERE a.ST_CD = 'CA'"),
    # Housekeeping
    (30, "SELECT COUNT(*) FROM {c}.pos.txn_hdr WHERE LOAD_TS >= '{d}'"),
]

ANALYSTS = [
    "fin.analyst1@crunchyfit.example",
    "fin.analyst2@crunchyfit.example",
    "ops.analyst@crunchyfit.example",
    "bi-service@crunchyfit.example",
]


# Second ERP (Mapping v1.1, spec 10.11). Its own random stream, so the v1 tables above don't change.
ERP2_COMPANIES = ("US01", "CA01")
N_ERP2_US, N_ERP2_CA = 500, 300
ERP2_STATUS = {"A": 70, "I": 15, "F": 8, "P": 5, "X": 2}  # X: a code the reference table doesn't know


def build_erp2(ds: Dataset, as_of: date, seed: int, *, erp_cust: list[str], erp_names: list[str]) -> None:
    """Planted cases: composite key (COMPANY_CODE + CUST_NO) that collides across companies, 300 US01
    customers also in erp.cust (LEGACY_CUST_NO), name/region conflicts with erp, test customers, a status
    code missing from the reference table, a two-address join that fans out, and order lines."""
    rng = random.Random(seed + 2002)
    now = datetime(as_of.year, as_of.month, as_of.day, 6, 0, tzinfo=UTC)
    name_of = dict(zip(erp_cust, erp_names, strict=True))
    legacy = rng.sample(erp_cust, 300)
    rows: list[dict[str, Any]] = []
    for co, n in (("US01", N_ERP2_US), ("CA01", N_ERP2_CA)):
        for i in range(n):
            leg = legacy[i] if co == "US01" and i < len(legacy) else None
            name = name_of[leg] if leg else f"{rng.choice(FIRST)} {rng.choice(LAST)}"
            if leg and rng.random() < 0.2:  # conflicting spelling vs erp.cust
                name = name.upper()
            test = rng.random() < 0.03
            rows.append(
                {
                    "COMPANY_CODE": co,
                    "CUST_NO": f"K{1 + i:05d}",  # same numbers in both companies: only the pair is unique
                    "LEGACY_CUST_NO": leg,
                    "CUST_NAME": "TEST CUSTOMER" if test else name,
                    "EMAIL": None if rng.random() < 0.1 else f"k{i}.{co.lower()}@example.com",
                    "REGION": rng.choice(REGIONS),
                    "STATUS_CD": rng.choices(list(ERP2_STATUS), weights=list(ERP2_STATUS.values()))[0],
                    "IS_TEST": "Y" if test else "N",
                    "IS_DELETED": "N",  # soft delete flag (Pipelines spec 12.17 #4)
                    "UPDATED_TS": now - timedelta(days=rng.randint(0, 60), hours=rng.randint(0, 23)),
                }
            )
    ts = pa.timestamp("us", tz="UTC")
    types = {
        "COMPANY_CODE": pa.string(),
        "CUST_NO": pa.string(),
        "LEGACY_CUST_NO": pa.string(),
        "CUST_NAME": pa.string(),
        "EMAIL": pa.string(),
        "REGION": pa.string(),
        "STATUS_CD": pa.string(),
        "IS_TEST": pa.string(),
        "IS_DELETED": pa.string(),
        "UPDATED_TS": ts,
    }
    ds.add("erp2.cust_hdr", {c: (t, [r[c] for r in rows]) for c, t in types.items()})

    addr: list[dict[str, Any]] = []
    for r in rows:
        kinds = ["PRI", "BIL"] if rng.random() < 0.6 else ["PRI"]  # 60% have two: joins fan out
        for k in kinds:
            addr.append(
                {
                    "COMPANY_CODE": r["COMPANY_CODE"],
                    "CUST_NO": r["CUST_NO"],
                    "ADDR_TYPE": k,
                    "ADDR_LINE1": f"{rng.randint(10, 9999)} {rng.choice(['Oak', 'Pine', 'Main'])} St",
                    "CITY": rng.choice(CITIES),
                    "STATE": rng.choice(STATES),
                }
            )
    ds.add(
        "erp2.cust_addr",
        {c: (pa.string(), [a[c] for a in addr]) for c in addr[0]},
    )

    lines: list[dict[str, Any]] = []
    for o in range(1500):
        cust = rng.choice(rows)
        od = as_of - timedelta(days=rng.randint(1, 365))
        for ln in range(1, rng.randint(1, 4) + 1):
            qty = rng.randint(1, 5)
            lines.append(
                {
                    "COMPANY_CODE": cust["COMPANY_CODE"],
                    "ORDER_NO": f"SO{700001 + o}",
                    "LINE_NO": ln,
                    "CUST_NO": cust["CUST_NO"],
                    "ORDER_DT": od,
                    "ITEM_SKU": rng.choice(SKUS),
                    "QTY": qty,
                    "LINE_AMT": round(qty * rng.uniform(5.0, 80.0), 2),
                    "LOADED_TS": datetime(od.year, od.month, od.day, 23, 0, tzinfo=UTC),
                }
            )
    ltypes = {
        "COMPANY_CODE": pa.string(),
        "ORDER_NO": pa.string(),
        "LINE_NO": pa.int32(),
        "CUST_NO": pa.string(),
        "ORDER_DT": pa.date32(),
        "ITEM_SKU": pa.string(),
        "QTY": pa.int32(),
        "LINE_AMT": pa.float64(),
        "LOADED_TS": ts,
    }
    ds.add("erp2.ord_line", {c: (t, [x[c] for x in lines]) for c, t in ltypes.items()})


def planted_queries(
    templates: list[tuple[int, str]], analysts: list[str], as_of: date, seed: int, catalog: str
) -> list[dict[str, str]]:
    """Each template, run as often as it says, by random analysts over the last 60 days."""
    rng = random.Random(seed + 1)
    out = []
    for count, tpl in templates:
        for _ in range(count):
            d = (as_of - timedelta(days=rng.randint(30, 365))).isoformat()
            ts = datetime(as_of.year, as_of.month, as_of.day, tzinfo=UTC) - timedelta(
                days=rng.randint(0, 60), minutes=rng.randint(0, 1440)
            )
            out.append(
                {
                    "statement_text": tpl.format(c=catalog, d=d),
                    "executed_by": rng.choice(analysts),
                    "start_time": ts.isoformat(),
                }
            )
    out.sort(key=lambda q: q["start_time"])
    return out


def build_queries(as_of: date, seed: int = 42, catalog: str = CATALOG) -> list[dict[str, str]]:
    return planted_queries(QUERY_TEMPLATES, ANALYSTS, as_of, seed, catalog)


def build_lineage(catalog: str = CATALOG) -> dict[str, Any]:
    def edges(src: str, dst: str, pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
        return [
            {
                "source_asset": f"{catalog}.{src}",
                "source_column": a,
                "target_asset": f"{catalog}.{dst}",
                "target_column": b,
            }
            for a, b in pairs
        ]

    col_edges = edges(
        "raw.crm_member_extract",
        "crm.mbr_mstr",
        [
            ("member_id", "MBR_ID"),
            ("first_name", "FST_NM"),
            ("last_name", "LST_NM"),
            ("email_address", "C_EML"),
            ("member_status_code", "MBR_STS_CD"),
            ("join_date", "JN_DT"),
            ("home_club_id", "HM_LOC_NO"),
            ("erp_customer_number", "CUST_NO"),
        ],
    )
    col_edges += edges("raw.erp_store_extract", "erp.loc", [("store_id", "LOC_NO"), ("store_name", "LOC_NM")])
    table_edges = sorted({(e["source_asset"], e["target_asset"]) for e in col_edges})
    return {"table_edges": [{"source": s, "target": t} for s, t in table_edges], "column_edges": col_edges}


def build_platform_metadata(catalog: str = CATALOG) -> dict[str, Any]:
    owners = {
        "crm": "crm-stewards@crunchyfit.example",
        "pos": "finance-stewards@crunchyfit.example",
        "erp": "ops-stewards@crunchyfit.example",
        "erp2": "ops-stewards@crunchyfit.example",
    }
    return {
        "owners": {f"{catalog}.{s}.*": o for s, o in owners.items()},
        "column_comments": {f"{catalog}.erp.loc.LOC_NM": "Store name"},
        "column_tags": {f"{catalog}.crm.mbr_mstr.C_EML": {"pii": "email"}},
    }


def write(ds: Dataset, out: Path, as_of: date, seed: int) -> None:
    for name, cols in ds.tables.items():
        schema, table = name.split(".")
        path = out / schema / f"{table}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        arrow = pa.table({c: pa.array(v, type=ds.types[name][c]) for c, v in cols.items()})
        pq.write_table(arrow, path)
    from gaia.demo.changes import write_partner_drop

    write_partner_drop(out, as_of, seed)  # Auto Loader source for the Pipelines module
    queries = build_queries(as_of, seed)
    (out / "queries.sql").write_text(";\n".join(q["statement_text"] for q in queries) + ";\n")
    (out / "query_history.json").write_text(json.dumps(queries, indent=1))
    (out / "lineage.json").write_text(json.dumps(build_lineage(), indent=1))
    (out / "platform_metadata.json").write_text(json.dumps(build_platform_metadata(), indent=1))
    from gaia.demo.load import MARKER  # the local stand-in for the demo catalog's comment (D-153)

    (out / "manifest.json").write_text(
        json.dumps(
            {
                "marker": MARKER,
                "catalog": CATALOG,
                "as_of": as_of.isoformat(),
                "seed": seed,
                "tables": {n: len(next(iter(c.values()))) for n, c in ds.tables.items()},
            },
            indent=1,
        )
    )


def set_zip_blank_rate(out: Path, rate: float, seed: int = 7) -> int:
    """Anomaly injection for Quality acceptance 9.9 #4: blank out ZIP5 for ``rate`` of members."""
    path = out / "crm" / "mbr_addr.parquet"
    tbl = pq.read_table(path)
    zips = tbl.column("ZIP5").to_pylist()
    rng = random.Random(seed)
    target = round(len(zips) * rate)
    blanks = [i for i, z in enumerate(zips) if z is None]
    candidates = [i for i, z in enumerate(zips) if z is not None]
    for i in rng.sample(candidates, max(0, target - len(blanks))):
        zips[i] = None
    tbl = tbl.set_column(tbl.schema.get_field_index("ZIP5"), "ZIP5", pa.array(zips, type=pa.string()))
    pq.write_table(tbl, path)
    return sum(z is None for z in zips)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="demo/data")
    ap.add_argument("--as-of", default=date.today().isoformat())
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--company", default="", help="insurer, retailer or manufacturer instead of Crunchy Fit")
    args = ap.parse_args()
    as_of = date.fromisoformat(args.as_of)
    out = Path(args.out)
    if args.company:
        from gaia.demo.companies import company

        c = company(args.company)
        print(f"wrote {len(c.write(out, as_of, args.seed).tables)} {c.name} tables to {out} (as of {as_of})")
        return
    ds = build(as_of, args.seed)
    write(ds, out, as_of, args.seed)
    print(f"wrote {len(ds.tables)} tables to {out} (as of {as_of})")


if __name__ == "__main__":
    main()
