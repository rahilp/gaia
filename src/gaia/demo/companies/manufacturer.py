"""Ironvale Pump & Valve: a manufacturer with SAP, a machine monitoring system and a quality system.

What makes it hard: SAP's German field names, 18-character zero-padded material numbers, item texts in three
languages (joining them multiplies rows), weights in mixed units, a deletion flag that is blank or X, and an
order number that the other systems write without its leading zeros.
"""

from __future__ import annotations

import random
from datetime import date, timedelta

from gaia.demo.companies.kit import (
    DAY,
    INT,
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
)
from gaia.demo.generator import Dataset

N_MATERIALS, N_ORDERS, N_EVENTS, N_LOTS = 600, 4000, 3000, 3500
PLANTS = [
    ("1000", "Ironvale Dayton", "Dayton", "US"),
    ("1100", "Ironvale Tulsa", "Tulsa", "US"),
    ("1200", "Ironvale Erie", "Erie", "US"),
    ("2000", "Ironvale Bremen", "Bremen", "DE"),
    ("2100", "Ironvale Zaragoza", "Zaragoza", "ES"),
]
PARTS = [  # English, German, Spanish
    ("Gate Valve", "Absperrschieber", "Válvula de compuerta"),
    ("Ball Valve", "Kugelhahn", "Válvula de bola"),
    ("Pump Housing", "Pumpengehäuse", "Carcasa de bomba"),
    ("Impeller", "Laufrad", "Impulsor"),
    ("Drive Shaft", "Antriebswelle", "Eje de transmisión"),
    ("Seal Kit", "Dichtungssatz", "Juego de sellos"),
]


def tables(as_of: date, rng: random.Random) -> Dataset:
    ds = Dataset()
    fresh = loaded_at(as_of)
    add_rows(
        ds,
        "sap.t001w",
        {"WERKS": STR, "NAME1": STR, "ORT01": STR, "LAND1": STR, "LOAD_TS": TS},
        [{"WERKS": w, "NAME1": n, "ORT01": o, "LAND1": c, "LOAD_TS": fresh} for w, n, o, c in PLANTS],
    )

    materials: list[Row] = []
    texts: list[Row] = []
    for i in range(N_MATERIALS):
        kind = rng.choices(["FERT", "HALB", "ROH", "HIBE"], weights=[35, 30, 25, 10])[0]
        grams = rng.random() < 0.2
        kg = round(rng.uniform(0.2, 90), 3)
        number = f"{10200450 + 7 * i:018d}"
        materials.append(
            {
                "MATNR": number,
                "MTART": kind,
                "MATKL": f"{rng.randint(1, 12):03d}00",
                "MEINS": rng.choices(["EA", "KG", "M"], weights=[85, 9, 6])[0],
                "BRGEW": round(kg * 1000, 1) if grams else kg,
                "GEWEI": "G" if grams else "KG",
                "ERSDA": day_between(rng, as_of, 800, 5000),
                "LVORM": "X" if rng.random() < 0.05 else "",
                "ZZKL2": rng.choices(["01", "02", "05"], weights=[55, 35, 10])[0],
                "LOAD_TS": fresh,
            }
        )
        size = rng.choice(["DN25", "DN40", "DN50", "DN80", "DN100"])
        for lang, text in zip("EDS", rng.choice(PARTS), strict=True):
            if lang == "E" and i % 40 == 7:
                continue  # 15 materials have no English text
            texts.append({"MATNR": number, "SPRAS": lang, "MAKTX": f"{text} {size}"})
    bad = Planted(rng, N_MATERIALS)
    for i in bad.take(6):
        materials[i]["BRGEW"] = -materials[i]["BRGEW"]
    for i in bad.take(8):
        materials[i]["MEINS"] = "XX"
    add_rows(
        ds,
        "sap.mara",
        {
            "MATNR": STR,
            "MTART": STR,
            "MATKL": STR,
            "MEINS": STR,
            "BRGEW": NUM,
            "GEWEI": STR,
            "ERSDA": DAY,
            "LVORM": STR,
            "ZZKL2": STR,
            "LOAD_TS": TS,
        },
        materials,
    )
    add_rows(ds, "sap.makt", {"MATNR": STR, "SPRAS": STR, "MAKTX": STR}, texts)

    made = [m["MATNR"] for m in materials if m["MTART"] in ("FERT", "HALB")]
    orders: list[Row] = []
    for i in range(N_ORDERS):
        status = rng.choices(["CRTD", "REL", "CNF", "TECO"], weights=[6, 10, 24, 60])[0]
        done = status in ("CNF", "TECO")
        start = day_between(rng, as_of, 45, 720) if done else day_between(rng, as_of, 0, 25)
        finish = start + timedelta(days=rng.randint(2, 14))
        planned = rng.randrange(20, 2000, 10)
        scrap = round(planned * rng.choice([0, 0, 0.01, 0.02, 0.05])) if done else 0
        orders.append(
            {
                "AUFNR": f"{1000400 + i:012d}",
                "MATNR": rng.choice(made),
                "WERKS": rng.choice(PLANTS)[0],
                "GAMNG": planned,
                "IGMNG": planned - scrap if done else 0,
                "IASMG": scrap,
                "GSTRP": start,
                "GLTRP": finish,
                "GLTRI": finish + timedelta(days=rng.choice([-1, 0, 0, 0, 1, 3, 9])) if done else None,
                "STTXT": status,
                "LOAD_TS": fresh,
            }
        )
    bad = Planted(rng, N_ORDERS)
    for i in bad.take(35):
        orders[i]["GLTRP"] = orders[i]["GSTRP"] - timedelta(days=rng.randint(1, 6))
    for i in bad.take(40):
        orders[i]["WERKS"] = "9999"
    for i in bad.take(20):
        orders[i]["IASMG"] = -rng.randint(1, 30)
    numbers = [o["AUFNR"] for o in orders]
    orders += [dict(orders[i]) for i in bad.take(28)]  # extracted twice
    add_rows(
        ds,
        "sap.afko",
        {
            "AUFNR": STR,
            "MATNR": STR,
            "WERKS": STR,
            "GAMNG": INT,
            "IGMNG": INT,
            "IASMG": INT,
            "GSTRP": DAY,
            "GLTRP": DAY,
            "GLTRI": DAY,
            "STTXT": STR,
            "LOAD_TS": TS,
        },
        orders,
    )

    # Machine stops. The monitoring system's feed stopped four days ago.
    events: list[Row] = []
    for i in range(N_EVENTS):
        begin = at_time(rng, day_between(rng, as_of, 6, 365))
        minutes = rng.choices([rng.randint(3, 20), rng.randint(21, 240)], weights=[60, 40])[0]
        planned_stop = rng.random() < 0.35
        events.append(
            {
                "EVT_ID": 910001 + i,
                "MCH_ID": f"CNC-{rng.randint(1, 24):02d}",
                "ORD_REF": rng.choice(numbers).lstrip("0"),
                "T_ON": begin,
                "T_OFF": begin + timedelta(minutes=minutes),
                "DUR_MIN": minutes,
                "RSN_GRP": "P" if planned_stop else "U",
                "RSN_CD": rng.choice(
                    ["SETUP", "PM", "CLEAN"] if planned_stop else ["JAM", "TOOL", "NOMAT", "ELEC"]
                ),
                "LOAD_TS": loaded_at(as_of, days_ago=4),
            }
        )
    bad = Planted(rng, N_EVENTS)
    for i in bad.take(24):
        events[i]["T_OFF"] = events[i]["T_ON"] - timedelta(minutes=rng.randint(5, 90))
    for i in bad.take(18):
        events[i]["MCH_ID"] = None
    add_rows(
        ds,
        "mes.mch_evt",
        {
            "EVT_ID": INT,
            "MCH_ID": STR,
            "ORD_REF": STR,
            "T_ON": TS,
            "T_OFF": TS,
            "DUR_MIN": INT,
            "RSN_GRP": STR,
            "RSN_CD": STR,
            "LOAD_TS": TS,
        },
        events,
    )

    lots: list[Row] = []
    for i in range(N_LOTS):
        opened = day_between(rng, as_of, 20, 700)
        inspected = opened + timedelta(days=rng.randint(0, 4))
        sample = rng.choice([5, 8, 13, 20, 32, 50])
        defects = rng.choices([0, 1, 2, 4], weights=[78, 12, 7, 3])[0]
        verdict = "R" if defects >= 4 else rng.choices("AC", weights=[95, 5])[0]
        lots.append(
            {
                "LOT_ID": f"QL{60001 + i}",
                "MATNR": rng.choice(made),
                "SMP_QTY": sample,
                "DEF_QTY": defects,
                "UD_CD": verdict,
                "X1_DT": opened,
                "X2_DT": inspected,
                "X3_DT": inspected + timedelta(days=rng.randint(0, 5)),
                "LOAD_TS": fresh,
            }
        )
    bad = Planted(rng, N_LOTS)
    for i in bad.take(22):
        lots[i]["DEF_QTY"] = lots[i]["SMP_QTY"] + rng.randint(1, 9)
    for i in bad.take(26):
        lots[i]["X2_DT"] = as_of + timedelta(days=rng.randint(60, 800))
    for i in bad.take(32):  # typed without the zeros
        lots[i]["MATNR"] = lots[i]["MATNR"].lstrip("0")
    add_rows(
        ds,
        "qms.insp_lot",
        {
            "LOT_ID": STR,
            "MATNR": STR,
            "SMP_QTY": INT,
            "DEF_QTY": INT,
            "UD_CD": STR,
            "X1_DT": DAY,
            "X2_DT": DAY,
            "X3_DT": DAY,
            "LOAD_TS": TS,
        },
        lots,
    )
    return ds


QUERIES: list[tuple[int, str]] = [
    # Machine downtime, three ways
    (
        24,
        "SELECT e.MCH_ID AS machine_id, SUM(e.DUR_MIN) AS downtime_minutes FROM {c}.mes.mch_evt e "
        "WHERE e.T_ON >= '{d}' GROUP BY e.MCH_ID",
    ),
    (
        15,
        "SELECT date_trunc('week', e.T_ON) AS stop_week, SUM(e.DUR_MIN) AS downtime_minutes "
        "FROM {c}.mes.mch_evt e WHERE e.RSN_GRP = 'U' AND e.T_ON >= '{d}' GROUP BY date_trunc('week', e.T_ON)",
    ),
    (
        7,
        "SELECT RSN_CD AS stop_reason, SUM(DUR_MIN) AS downtime_minutes FROM {c}.mes.mch_evt "
        "WHERE DUR_MIN > 5 AND T_ON >= '{d}' GROUP BY RSN_CD",
    ),
    # Yield, three ways
    (
        19,
        "SELECT w.NAME1 AS plant_name, SUM(o.IGMNG) / SUM(o.GAMNG) AS production_yield FROM {c}.sap.afko o "
        "JOIN {c}.sap.t001w w ON o.WERKS = w.WERKS WHERE o.STTXT IN ('CNF', 'TECO') AND o.GLTRI >= '{d}' "
        "GROUP BY w.NAME1",
    ),
    (
        11,
        "SELECT date_trunc('month', GLTRI) AS finish_month, SUM(IGMNG) / SUM(IGMNG + IASMG) AS production_yield "
        "FROM {c}.sap.afko WHERE STTXT IN ('CNF', 'TECO') AND GLTRI >= '{d}' GROUP BY date_trunc('month', GLTRI)",
    ),
    (6, "SELECT SUM(IGMNG) / SUM(GAMNG) AS production_yield FROM {c}.sap.afko WHERE GSTRP >= '{d}'"),
    # Queries whose aliases say what a column means
    (
        13,
        "SELECT o.AUFNR AS production_order_number, t.MAKTX AS material_description, "
        "o.GAMNG AS planned_quantity, o.IGMNG AS good_quantity, o.IASMG AS scrap_quantity, "
        "o.GSTRP AS planned_start_date, o.GLTRP AS planned_finish_date, o.GLTRI AS actual_finish_date "
        "FROM {c}.sap.afko o JOIN {c}.sap.makt t ON o.MATNR = t.MATNR AND t.SPRAS = 'E' WHERE o.GSTRP >= '{d}'",
    ),
    (
        10,
        "SELECT m.MATNR AS material_number, m.MTART AS material_type, m.MATKL AS material_group, "
        "m.MEINS AS base_unit, m.BRGEW AS gross_weight FROM {c}.sap.mara m "
        "JOIN {c}.sap.afko o ON o.MATNR = m.MATNR WHERE m.LVORM <> 'X'",
    ),
    (
        10,
        "SELECT q.LOT_ID AS inspection_lot, q.X1_DT AS lot_created_date, q.X2_DT AS inspection_date, "
        "q.X3_DT AS release_date, q.DEF_QTY AS defect_quantity, q.SMP_QTY AS sample_size, "
        "q.UD_CD AS usage_decision FROM {c}.qms.insp_lot q JOIN {c}.sap.mara m ON q.MATNR = m.MATNR "
        "WHERE q.X2_DT >= '{d}'",
    ),
    (
        6,
        "SELECT EVT_ID AS stop_id, T_ON AS stop_start_time, T_OFF AS stop_end_time, ORD_REF AS "
        "production_order_number FROM {c}.mes.mch_evt WHERE RSN_GRP = 'U'",
    ),
    (4, "SELECT WERKS AS plant_code, ORT01 AS plant_city, LAND1 AS country_code FROM {c}.sap.t001w"),
    (25, "SELECT COUNT(*) FROM {c}.sap.afko WHERE LOAD_TS >= '{d}'"),
]

MANUFACTURER = Company(
    key="manufacturer",
    name="Ironvale Pump & Valve",
    industry="Manufacturing",
    catalog="gaia_mfg",
    schemas=("sap", "mes", "qms"),
    tables=tables,
    query_templates=QUERIES,
    analysts=[
        "plant.controller@ironvale.example",
        "ops.excellence@ironvale.example",
        "quality.engineer@ironvale.example",
        "bi-service@ironvale.example",
    ],
    owners={
        "sap": "erp-stewards@ironvale.example",
        "mes": "operations-stewards@ironvale.example",
        "qms": "quality-stewards@ironvale.example",
    },
    lineage={
        ("raw.sap_mara", "sap.mara"): {
            "MATERIAL_NUMBER": "MATNR",
            "MATERIAL_TYPE": "MTART",
            "MATERIAL_GROUP": "MATKL",
            "CREATED_ON": "ERSDA",
            "WEIGHT_UNIT": "GEWEI",
            "DELETION_FLAG": "LVORM",
        },
        ("raw.mes_stop_events", "mes.mch_evt"): {
            "event_id": "EVT_ID",
            "machine_id": "MCH_ID",
            "reason_group": "RSN_GRP",
            "reason_code": "RSN_CD",
        },
    },
    column_comments={"sap.t001w.WERKS": "Plant"},
    column_tags={},
)
