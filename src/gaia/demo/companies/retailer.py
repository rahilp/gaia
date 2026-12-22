"""Fern & Field Home: a home goods retailer with a web shop and stores, on systems that don't agree.

What makes it hard: the web shop keeps money in cents and the stores in dollars, item numbers are
zero-padded text on the web and plain numbers in merchandising, web columns are lower case with short
generic names, test orders sit among real ones, and one shopper can have two accounts.
"""

from __future__ import annotations

import random
from datetime import date, timedelta

from gaia.demo.companies.kit import (
    BOOL,
    DAY,
    INT,
    LONG,
    NUM,
    STR,
    TS,
    Company,
    Planted,
    Row,
    add_rows,
    at_time,
    day_between,
    loaded_at,
    person,
)
from gaia.demo.generator import CITIES, Dataset

N_CUSTOMERS, N_ORDERS, N_TICKETS, N_STORES = 1800, 5000, 6000, 30
DEPARTMENTS = {
    10: ("Kitchen", ["Skillet", "Mixing Bowl", "Knife Set", "Kettle"]),
    20: ("Bedding", ["Duvet Cover", "Pillow", "Sheet Set", "Throw"]),
    30: ("Garden", ["Planter", "Trowel", "Watering Can", "Lantern"]),
    40: ("Lighting", ["Table Lamp", "Floor Lamp", "Pendant", "String Lights"]),
    50: ("Storage", ["Basket", "Shelf", "Bin", "Hook Rail"]),
}
FINISHES = ["Oak", "Slate", "Ivory", "Fern", "Copper", "Charcoal", "Sand"]


def _items(rng: random.Random, as_of: date) -> list[Row]:
    out: list[Row] = []
    for i in range(400):
        dept = rng.choice(list(DEPARTMENTS))
        name, kinds = DEPARTMENTS[dept]
        price = round(rng.uniform(8, 260), 2)
        out.append(
            {
                "ITM_NO": 20417 + 13 * i,
                "ITM_DSC": f"{rng.choice(FINISHES)} {rng.choice(kinds)}",
                "DPT_NO": dept,
                "DPT_NM": name,
                "UNT_CST": round(price * rng.uniform(0.35, 0.65), 2),
                "RTL_PRC": price,
                "UPC": f"0{rng.randint(10**10, 10**11 - 1)}",
                "ITM_STS": rng.choices("ADS", weights=[80, 12, 8])[0],
                "LOAD_TS": loaded_at(as_of, days_ago=6),  # planted: the item file stopped loading
            }
        )
    bad = Planted(rng, len(out))
    for i in bad.take(8):
        out[i]["UNT_CST"] = round(out[i]["RTL_PRC"] * rng.uniform(1.2, 2), 2)
    for i in bad.take(10):  # a spreadsheet ate the leading zero
        out[i]["UPC"] = out[i]["UPC"][1:]
    return out


def tables(as_of: date, rng: random.Random) -> Dataset:
    ds = Dataset()
    fresh = loaded_at(as_of)
    items = _items(rng, as_of)
    add_rows(
        ds,
        "merch.itm_mstr",
        {
            "ITM_NO": LONG,
            "ITM_DSC": STR,
            "DPT_NO": INT,
            "DPT_NM": STR,
            "UNT_CST": NUM,
            "RTL_PRC": NUM,
            "UPC": STR,
            "ITM_STS": STR,
            "LOAD_TS": TS,
        },
        items,
    )

    customers: list[Row] = []
    for i in range(N_CUSTOMERS):
        first, last = person(rng)
        customers.append(
            {
                "id": 880001 + i,
                "email": f"{first.lower()}.{last.lower()}{i}@example.com",
                "full_name": f"{first} {last}",
                "created_at": at_time(rng, day_between(rng, as_of, 720, 2200)),
                "loyalty_no": f"FF{500000 + i}" if rng.random() < 0.6 else None,
                "mkt_ok": rng.random() < 0.55,
                "seg": rng.choices(["1", "2", "3", "9"], weights=[50, 30, 15, 5])[0],
                "_synced_at": fresh,
            }
        )
    bad = Planted(rng, N_CUSTOMERS)
    originals = bad.take(30)
    for i, twin in zip(originals, bad.take(30), strict=True):  # one shopper, two accounts
        customers[twin] |= {k: customers[i][k] for k in ("email", "full_name")}
    add_rows(
        ds,
        "web.customers",
        {
            "id": LONG,
            "email": STR,
            "full_name": STR,
            "created_at": TS,
            "loyalty_no": STR,
            "mkt_ok": BOOL,
            "seg": STR,
            "_synced_at": TS,
        },
        customers,
    )

    orders: list[Row] = []
    lines: list[Row] = []
    for o in range(N_ORDERS):
        oid = f"W-{300001 + o}"
        placed = at_time(rng, day_between(rng, as_of, 10, 700))
        state = rng.choices(["placed", "paid", "shipped", "cancelled", "returned"], weights=[4, 8, 74, 8, 6])[
            0
        ]
        shipped = placed + timedelta(days=rng.randint(1, 6), hours=rng.randint(0, 12))
        subtotal = 0
        for pos in range(1, rng.choices([1, 2, 3, 4], weights=[45, 30, 15, 10])[0] + 1):
            item = rng.choice(items)
            qty = rng.choices([1, 2, 3, 6], weights=[70, 20, 7, 3])[0]
            cents = round(item["RTL_PRC"] * 100)
            subtotal += qty * cents
            lines.append(
                {
                    "order_id": oid,
                    "pos": pos,
                    "sku": f"{item['ITM_NO']:08d}",
                    "qty": qty,
                    "unit_cents": cents,
                    "d1": placed.date() + timedelta(days=rng.randint(3, 8)),
                    "d2": placed.date() + timedelta(days=rng.randint(2, 14)),
                    "_synced_at": fresh,
                }
            )
        orders.append(
            {
                "order_id": oid,
                "cust_ref": 880001 + rng.randrange(N_CUSTOMERS),
                "placed_at": placed,
                "shipped_at": shipped if state in ("shipped", "returned") else None,
                "state": state,
                "subtotal_cents": subtotal,
                "discount_cents": round(subtotal * rng.choice([0.1, 0.15, 0.2]))
                if rng.random() < 0.3
                else None,
                "ship_cents": 0 if subtotal >= 10000 else 895,
                "tax_cents": round(subtotal * 0.07),
                "is_test": rng.random() < 0.02,
                "_synced_at": fresh,
            }
        )
    bad = Planted(rng, N_ORDERS)
    for i in bad.take(40, lambda i: orders[i]["shipped_at"] is not None):
        orders[i]["shipped_at"] = orders[i]["placed_at"] - timedelta(days=rng.randint(1, 5))
    for i in bad.take(25):
        orders[i]["discount_cents"] = round(orders[i]["subtotal_cents"] * 1.5)
    for i in bad.take(60):  # the customer was deleted, the order stayed
        orders[i]["cust_ref"] = rng.randint(100, 999)
    orders += [dict(orders[i]) for i in bad.take(35)]  # synced twice
    bad = Planted(rng, len(lines))
    for i in bad.take(90):
        lines[i]["sku"] = f"{99000000 + rng.randint(1, 20)}"
    for i in bad.take(30):
        lines[i]["qty"] = rng.choice([0, -1])
    add_rows(
        ds,
        "web.orders",
        {
            "order_id": STR,
            "cust_ref": LONG,
            "placed_at": TS,
            "shipped_at": TS,
            "state": STR,
            "subtotal_cents": LONG,
            "discount_cents": LONG,
            "ship_cents": LONG,
            "tax_cents": LONG,
            "is_test": BOOL,
            "_synced_at": TS,
        },
        orders,
    )
    add_rows(
        ds,
        "web.order_items",
        {
            "order_id": STR,
            "pos": INT,
            "sku": STR,
            "qty": INT,
            "unit_cents": LONG,
            "d1": DAY,
            "d2": DAY,
            "_synced_at": TS,
        },
        lines,
    )

    stores = list(range(1, N_STORES + 1))
    add_rows(
        ds,
        "stores.str_dim",
        {"STR_NO": INT, "STR_NM": STR, "DIST_CD": STR, "SQ_FT": INT, "OPN_DT": DAY, "LOAD_TS": TS},
        [
            {
                "STR_NO": s,
                "STR_NM": f"Fern & Field {CITIES[s % len(CITIES)]} #{s:02d}",
                "DIST_CD": f"D{1 + s % 5}",
                "SQ_FT": rng.randrange(8000, 32000, 500),
                "OPN_DT": day_between(rng, as_of, 800, 7000),
                "LOAD_TS": fresh,
            }
            for s in stores
        ],
    )
    loyalty = [c["loyalty_no"] for c in customers if c["loyalty_no"]]
    tickets: list[Row] = []
    for i in range(N_TICKETS):
        amount = round(rng.uniform(6, 420), 2)
        tickets.append(
            {
                "TKT_NO": f"{rng.choice(stores):03d}-{7000001 + i}",
                "STR_NO": 0,
                "REG_NO": rng.randint(1, 6),
                "BUS_DT": day_between(rng, as_of, 1, 700),
                "SLS_AMT": amount,
                "DSC_AMT": round(amount * rng.choice([0.1, 0.25]), 2) if rng.random() < 0.2 else 0.0,
                "RTN_AMT": round(amount * rng.choice([0.5, 1]), 2) if rng.random() < 0.06 else 0.0,
                "TNDR_CD": rng.choices(["CC", "CA", "GC", "MO"], weights=[66, 18, 6, 10])[0],
                "LYLTY_NO": rng.choice(loyalty) if rng.random() < 0.4 else None,
                "LOAD_TS": fresh,
            }
        )
        tickets[i]["STR_NO"] = int(tickets[i]["TKT_NO"][:3])
    bad = Planted(rng, N_TICKETS)
    for i in bad.take(35):  # a register clock set 40 years ahead
        tickets[i]["BUS_DT"] += timedelta(days=365 * 40)
    for i in bad.take(55):
        tickets[i]["STR_NO"] = rng.choice([88, 97])
    for i in bad.take(30):
        tickets[i]["TNDR_CD"] = rng.choice(["??", "ZZ"])
    for i in bad.take(25):
        tickets[i]["SLS_AMT"] = -tickets[i]["SLS_AMT"]
    add_rows(
        ds,
        "stores.sls_tkt",
        {
            "TKT_NO": STR,
            "STR_NO": INT,
            "REG_NO": INT,
            "BUS_DT": DAY,
            "SLS_AMT": NUM,
            "DSC_AMT": NUM,
            "RTN_AMT": NUM,
            "TNDR_CD": STR,
            "LYLTY_NO": STR,
            "LOAD_TS": TS,
        },
        tickets,
    )
    return ds


QUERIES: list[tuple[int, str]] = [
    # Store sales, three ways ("revenue" and "sales" are the same KPI to GAIA)
    (
        26,
        "SELECT date_trunc('month', t.BUS_DT) AS sales_month, SUM(t.SLS_AMT) AS store_sales "
        "FROM {c}.stores.sls_tkt t WHERE t.BUS_DT >= '{d}' GROUP BY date_trunc('month', t.BUS_DT)",
    ),
    (
        17,
        "SELECT s.DIST_CD AS district, SUM(t.SLS_AMT - t.RTN_AMT) AS net_store_sales FROM {c}.stores.sls_tkt t "
        "JOIN {c}.stores.str_dim s ON t.STR_NO = s.STR_NO WHERE t.BUS_DT >= '{d}' GROUP BY s.DIST_CD",
    ),
    (
        9,
        "SELECT t.STR_NO AS store_number, SUM(t.SLS_AMT - t.DSC_AMT - t.RTN_AMT) AS net_store_sales "
        "FROM {c}.stores.sls_tkt t WHERE t.BUS_DT >= '{d}' GROUP BY t.STR_NO",
    ),
    # Web sales, four ways
    (
        22,
        "SELECT date_trunc('month', o.placed_at) AS order_month, SUM(o.subtotal_cents) / 100 AS web_sales "
        "FROM {c}.web.orders o WHERE o.is_test = false AND o.placed_at >= '{d}' "
        "GROUP BY date_trunc('month', o.placed_at)",
    ),
    (
        13,
        "SELECT date_trunc('month', o.shipped_at) AS ship_month, SUM(o.subtotal_cents) / 100 AS web_sales "
        "FROM {c}.web.orders o WHERE o.is_test = false AND o.shipped_at >= '{d}' "
        "GROUP BY date_trunc('month', o.shipped_at)",
    ),
    (
        8,
        "SELECT SUM(o.subtotal_cents - COALESCE(o.discount_cents, 0)) / 100 AS net_web_sales "
        "FROM {c}.web.orders o WHERE o.is_test = false AND o.state <> 'cancelled' AND o.placed_at >= '{d}'",
    ),
    (5, "SELECT SUM(subtotal_cents) / 100 AS web_sales FROM {c}.web.orders WHERE placed_at >= '{d}'"),
    # Queries whose aliases say what a column means
    (
        12,
        "SELECT o.order_id, c.full_name AS customer_name, o.placed_at AS order_placed_time, "
        "o.shipped_at AS shipped_time, o.state AS order_status, o.ship_cents AS shipping_charge_cents "
        "FROM {c}.web.orders o JOIN {c}.web.customers c ON o.cust_ref = c.id WHERE o.is_test = false",
    ),
    (
        11,
        "SELECT i.order_id, i.pos AS line_number, m.ITM_DSC AS item_description, m.DPT_NM AS department_name, "
        "i.d1 AS promised_delivery_date, i.d2 AS actual_delivery_date FROM {c}.web.order_items i "
        "JOIN {c}.merch.itm_mstr m ON i.sku = m.ITM_NO WHERE i.d2 >= '{d}'",
    ),
    (
        8,
        "SELECT i.order_id, o.placed_at FROM {c}.web.order_items i JOIN {c}.web.orders o ON i.order_id = o.order_id",
    ),
    (
        8,
        "SELECT t.TKT_NO AS ticket_number, t.REG_NO AS register_number, t.BUS_DT AS business_date, "
        "t.TNDR_CD AS tender_type, t.LYLTY_NO AS loyalty_number FROM {c}.stores.sls_tkt t WHERE t.RTN_AMT > 0",
    ),
    (
        6,
        "SELECT ITM_NO AS item_number, UNT_CST AS unit_cost, RTL_PRC AS retail_price FROM {c}.merch.itm_mstr "
        "WHERE ITM_STS = 'A'",
    ),
    (4, "SELECT email, mkt_ok AS marketing_opt_in FROM {c}.web.customers WHERE mkt_ok = true"),
    (25, "SELECT COUNT(*) FROM {c}.web.orders WHERE _synced_at >= '{d}'"),
]

RETAILER = Company(
    key="retailer",
    name="Fern & Field Home",
    industry="Retail",
    catalog="gaia_retail",
    schemas=("web", "stores", "merch"),
    tables=tables,
    query_templates=QUERIES,
    analysts=[
        "web.analyst@fernandfield.example",
        "store.ops@fernandfield.example",
        "fp.and.a@fernandfield.example",
        "bi-service@fernandfield.example",
    ],
    owners={
        "web": "ecommerce-stewards@fernandfield.example",
        "stores": "store-stewards@fernandfield.example",
        "merch": "merch-stewards@fernandfield.example",
    },
    lineage={
        ("raw.pos_ticket_export", "stores.sls_tkt"): {
            "ticket_number": "TKT_NO",
            "store_number": "STR_NO",
            "sales_amount": "SLS_AMT",
            "discount_amount": "DSC_AMT",
            "return_amount": "RTN_AMT",
        },
        ("raw.store_list", "stores.str_dim"): {
            "store_number": "STR_NO",
            "store_name": "STR_NM",
            "district_code": "DIST_CD",
            "square_feet": "SQ_FT",
            "open_date": "OPN_DT",
        },
    },
    column_comments={"merch.itm_mstr.RTL_PRC": "Current list price in US dollars"},
    column_tags={"web.customers.email": {"pii": "email"}},
)
