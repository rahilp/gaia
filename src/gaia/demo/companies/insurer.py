"""Harbor Mutual Health: a health insurer. Eligibility, claims and a provider directory.

What makes it hard: a composite member key (subscriber + dependent number), birth dates kept as text, an
open-ended coverage date of 9999-12-31, coded columns, repeated eligibility rows, and mostly sensitive
columns, so the model works from masked samples.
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
    person,
)
from gaia.demo.generator import STATES, Dataset

N_SUBSCRIBERS, N_PROVIDERS, N_CLAIMS = 1200, 300, 7000
OPEN_END = date(9999, 12, 31)
PLANS = [
    ("HMB1", "Harbor Bronze HMO", "BR", 6500.0, 9100.0),
    ("HMS1", "Harbor Silver HMO", "SL", 3500.0, 7900.0),
    ("HMG1", "Harbor Gold HMO", "GD", 1200.0, 5400.0),
    ("PPB2", "Harbor Bronze PPO", "BR", 7000.0, 9400.0),
    ("PPS2", "Harbor Silver PPO", "SL", 4000.0, 8200.0),
    ("PPG2", "Harbor Gold PPO", "GD", 1500.0, 5800.0),
    ("PPP2", "Harbor Platinum PPO", "PL", 250.0, 2500.0),
    ("MAD5", "Harbor Medicare Advantage", "GD", 0.0, 4900.0),
]
SPECIALTIES = ["207Q00000X", "207R00000X", "208000000X", "207X00000X", "2085R0202X", "261QM0801X"]
DIAGNOSES = ["E11.9", "I10", "J06.9", "M54.50", "Z00.00", "F41.1", "K21.9", "N39.0", "R07.9", "J45.909"]
PROCEDURES = ["99213", "99214", "99203", "80053", "85025", "71046", "93000", "36415", "90686", "97110"]


def tables(as_of: date, rng: random.Random) -> Dataset:
    ds = Dataset()
    fresh = loaded_at(as_of)

    add_rows(
        ds,
        "enr.pln_ref",
        {"PLN_CD": STR, "PLN_DESC": STR, "MTL_LVL": STR, "DED_AMT": NUM, "OOP_MAX": NUM, "LOAD_TS": TS},
        [
            {"PLN_CD": c, "PLN_DESC": d, "MTL_LVL": m, "DED_AMT": ded, "OOP_MAX": oop, "LOAD_TS": fresh}
            for c, d, m, ded, oop in PLANS
        ],
    )

    # Providers. Planted: 9-digit NPIs, and a directory that stopped loading 12 days ago.
    npis = [str(1000000000 + 7919 * (i + 1)) for i in range(N_PROVIDERS)]
    bad = Planted(rng, N_PROVIDERS)
    short_npi = bad.take(6)
    providers: list[Row] = []
    for i, npi in enumerate(npis):
        first, last = person(rng)
        clinic = rng.random() < 0.3
        providers.append(
            {
                "NPI": npi[:9] if i in short_npi else npi,
                "PRV_NM": f"{last} Family Clinic" if clinic else f"{last.upper()}, {first.upper()} MD",
                "SPC_CD": rng.choice(SPECIALTIES),
                "NTWK_IND": rng.choices("YN", weights=[85, 15])[0],
                "PRV_ST": rng.choice(STATES),
                "CRED_DT": day_between(rng, as_of, 60, 3600),
                "CLS3": rng.choices(["1", "2", "7"], weights=[60, 30, 10])[0],
                "LOAD_TS": loaded_at(as_of, days_ago=12),
            }
        )
    add_rows(
        ds,
        "prv.prov_dir",
        {
            "NPI": STR,
            "PRV_NM": STR,
            "SPC_CD": STR,
            "NTWK_IND": STR,
            "PRV_ST": STR,
            "CRED_DT": DAY,
            "CLS3": STR,
            "LOAD_TS": TS,
        },
        providers,
    )
    good_npis = [n for i, n in enumerate(npis) if i not in short_npi]

    # Eligibility: one row per person. DEP_SEQ restarts at 01 for every subscriber.
    members: list[Row] = []
    for s in range(N_SUBSCRIBERS):
        _, last = person(rng)
        plan = rng.choice(PLANS)[0]
        eff = day_between(rng, as_of, 90, 1800)
        for dep in range(1, rng.choices([1, 2, 3, 4], weights=[45, 20, 20, 15])[0] + 1):
            age = rng.randint(24, 75) if dep <= 2 else rng.randint(1, 22)
            born = as_of - timedelta(days=age * 365 + rng.randint(0, 364))
            status = rng.choices("ATC", weights=[82, 13, 5])[0]
            members.append(
                {
                    "SBSCR_ID": f"HM{4000001 + s}",
                    "DEP_SEQ": f"{dep:02d}",
                    "MBR_FST": person(rng)[0],
                    "MBR_LST": last,
                    "BRTH_DT": born.strftime("%Y%m%d"),
                    "GNDR_CD": rng.choice("MF"),
                    "REL_CD": {1: "18", 2: "01"}.get(dep, "19"),
                    "PLN_CD": plan,
                    "ELIG_STS": status,
                    "EFF_DT": eff,
                    "TERM_DT": eff + timedelta(days=rng.randint(30, 89)) if status == "T" else OPEN_END,
                    "ST_CD": rng.choice(STATES),
                    "ZIP_CD": f"{rng.randint(10000, 99999)}",
                    "UPD_TS": at_time(rng, day_between(rng, as_of, 5, 300)),
                }
            )
    bad = Planted(rng, len(members))
    for i in bad.take(26):  # typed by hand as MM/DD/YYYY
        b = members[i]["BRTH_DT"]
        members[i]["BRTH_DT"] = f"{b[4:6]}/{b[6:]}/{b[:4]}"
    for i in bad.take(15):
        members[i]["GNDR_CD"] = "9"
    for i in bad.take(18):
        members[i]["TERM_DT"] = members[i]["EFF_DT"] - timedelta(days=rng.randint(1, 20))
    for i in bad.take(24):  # a correction arrived as a second row for the same person
        members.append({**members[i], "UPD_TS": at_time(rng, day_between(rng, as_of, 1, 4))})
    add_rows(
        ds,
        "enr.mbr_elig",
        {
            "SBSCR_ID": STR,
            "DEP_SEQ": STR,
            "MBR_FST": STR,
            "MBR_LST": STR,
            "BRTH_DT": STR,
            "GNDR_CD": STR,
            "REL_CD": STR,
            "PLN_CD": STR,
            "ELIG_STS": STR,
            "EFF_DT": DAY,
            "TERM_DT": DAY,
            "ST_CD": STR,
            "ZIP_CD": STR,
            "UPD_TS": TS,
        },
        members,
    )

    # Claims. Pended claims have no paid amount or paid date yet; denied and reversed ones paid nothing net.
    claims: list[Row] = []
    for i in range(N_CLAIMS):
        m = rng.choice(members)
        service = day_between(rng, as_of, 45, 700)
        received = service + timedelta(days=rng.randint(6, 20))
        status = rng.choices("PDNV", weights=[80, 10, 6, 4])[0]
        billed = round(rng.uniform(80, 2400), 2)
        allowed = round(billed * rng.uniform(0.45, 0.85), 2)
        share = round(allowed * rng.uniform(0.05, 0.3), 2)
        claims.append(
            {
                "CLM_NBR": f"{as_of.year % 100}{70000001 + i}",
                "SBSCR_ID": m["SBSCR_ID"],
                "DEP_SEQ": m["DEP_SEQ"],
                "REND_NPI": rng.choice(good_npis),
                "SVC_FR_DT": service,
                "SVC_TO_DT": service + timedelta(days=rng.choice([0, 0, 0, 0, 1, 3, 5])),
                "RCV_DT": received,
                "PD_DT": None if status == "N" else received + timedelta(days=rng.randint(2, 24)),
                "CLM_STS": status,
                "PRIN_DX": rng.choice(DIAGNOSES),
                "BIL_AMT": billed,
                "ALW_AMT": allowed,
                "PD_AMT": {"P": round(allowed - share, 2), "V": round(allowed - share, 2), "D": 0.0}.get(
                    status
                ),
                "MBR_LIAB": 0.0 if status in "ND" else share,
                "CD7": rng.choices(["K", "M", "R"], weights=[70, 22, 8])[0],
                "LOAD_TS": fresh,
            }
        )
    bad = Planted(rng, N_CLAIMS)
    for i in bad.take(50):
        claims[i]["SVC_TO_DT"] = claims[i]["SVC_FR_DT"] - timedelta(days=rng.randint(1, 9))
    for i in bad.take(30):
        ahead = as_of + timedelta(days=rng.randint(40, 700))
        claims[i] |= {"SVC_FR_DT": ahead, "SVC_TO_DT": ahead}
    for i in bad.take(28, lambda i: claims[i]["CLM_STS"] == "P"):
        claims[i]["PD_AMT"] = round(claims[i]["ALW_AMT"] * 1.4, 2)
    for i in bad.take(70):
        claims[i]["REND_NPI"] = str(1990000000 + rng.randint(1, 40))
    for i in bad.take(25):
        claims[i]["BIL_AMT"] = -claims[i]["BIL_AMT"]
    for i in bad.take(40):
        claims[i]["PRIN_DX"] = rng.choice(["TBD", "00000", "UNK"])
    for i in bad.take(35, lambda i: claims[i]["CLM_STS"] != "N"):
        claims[i]["PD_DT"] = claims[i]["RCV_DT"] - timedelta(days=rng.randint(1, 5))
    lines = _claim_lines(rng, claims)
    claims += [dict(claims[i]) for i in bad.take(45)]  # loaded twice
    add_rows(
        ds,
        "clm.clm_hdr",
        {
            "CLM_NBR": STR,
            "SBSCR_ID": STR,
            "DEP_SEQ": STR,
            "REND_NPI": STR,
            "SVC_FR_DT": DAY,
            "SVC_TO_DT": DAY,
            "RCV_DT": DAY,
            "PD_DT": DAY,
            "CLM_STS": STR,
            "PRIN_DX": STR,
            "BIL_AMT": NUM,
            "ALW_AMT": NUM,
            "PD_AMT": NUM,
            "MBR_LIAB": NUM,
            "CD7": STR,
            "LOAD_TS": TS,
        },
        claims,
    )
    add_rows(
        ds,
        "clm.clm_ln",
        {
            "CLM_NBR": STR,
            "LN_NO": INT,
            "PROC_CD": STR,
            "UNT": INT,
            "LN_BIL": NUM,
            "DT_A": DAY,
            "DT_B": DAY,
            "LOAD_TS": TS,
        },
        lines,
    )
    return ds


def _claim_lines(rng: random.Random, claims: list[Row]) -> list[Row]:
    """DT_A is the service date and DT_B the day the line was priced: only query aliases say which."""
    out: list[Row] = []
    for c in claims:
        for ln in range(1, rng.choices([1, 2, 3], weights=[60, 25, 15])[0] + 1):
            out.append(
                {
                    "CLM_NBR": c["CLM_NBR"],
                    "LN_NO": ln,
                    "PROC_CD": rng.choice(PROCEDURES),
                    "UNT": rng.choices([1, 2, 4], weights=[85, 10, 5])[0],
                    "LN_BIL": round(rng.uniform(20, 900), 2),
                    "DT_A": c["SVC_FR_DT"],
                    "DT_B": c["RCV_DT"] + timedelta(days=rng.randint(0, 2)),
                    "LOAD_TS": c["LOAD_TS"],
                }
            )
    return out


QUERIES: list[tuple[int, str]] = [
    # Claims cost, four ways
    (
        28,
        "SELECT date_trunc('month', h.PD_DT) AS paid_month, SUM(h.PD_AMT) AS claims_cost FROM {c}.clm.clm_hdr h "
        "WHERE h.CLM_STS = 'P' AND h.PD_DT >= '{d}' GROUP BY date_trunc('month', h.PD_DT)",
    ),
    (
        18,
        "SELECT date_trunc('month', h.SVC_FR_DT) AS service_month, SUM(h.PD_AMT) AS claims_cost "
        "FROM {c}.clm.clm_hdr h WHERE h.CLM_STS = 'P' AND h.SVC_FR_DT >= '{d}' "
        "GROUP BY date_trunc('month', h.SVC_FR_DT)",
    ),
    (
        11,
        "SELECT p.SPC_CD AS specialty_code, SUM(h.PD_AMT + h.MBR_LIAB) AS total_claims_cost "
        "FROM {c}.clm.clm_hdr h JOIN {c}.prv.prov_dir p ON h.REND_NPI = p.NPI "
        "WHERE h.CLM_STS = 'P' AND h.PD_DT >= '{d}' GROUP BY p.SPC_CD",
    ),
    (
        7,
        "SELECT date_trunc('month', PD_DT) AS paid_month, SUM(PD_AMT) AS claims_cost FROM {c}.clm.clm_hdr "
        "WHERE PD_DT >= '{d}' GROUP BY date_trunc('month', PD_DT)",
    ),
    # Enrolled members, three ways
    (
        16,
        "SELECT e.PLN_CD AS plan_code, COUNT(DISTINCT CONCAT(e.SBSCR_ID, e.DEP_SEQ)) AS enrolled_members "
        "FROM {c}.enr.mbr_elig e WHERE e.ELIG_STS = 'A' GROUP BY e.PLN_CD",
    ),
    (
        9,
        "SELECT COUNT(DISTINCT CONCAT(SBSCR_ID, DEP_SEQ)) AS enrolled_members FROM {c}.enr.mbr_elig "
        "WHERE ELIG_STS IN ('A', 'C')",
    ),
    (6, "SELECT COUNT(DISTINCT SBSCR_ID) AS enrolled_members FROM {c}.enr.mbr_elig WHERE ELIG_STS = 'A'"),
    # Queries whose aliases say what a column means
    (
        12,
        "SELECT h.CLM_NBR AS claim_number, h.SVC_FR_DT AS service_from_date, h.SVC_TO_DT AS service_to_date, "
        "h.RCV_DT AS received_date, h.BIL_AMT AS billed_amount, h.ALW_AMT AS allowed_amount, "
        "h.CLM_STS AS claim_status FROM {c}.clm.clm_hdr h WHERE h.RCV_DT >= '{d}'",
    ),
    (
        10,
        "SELECT e.SBSCR_ID AS subscriber_id, e.DEP_SEQ AS dependent_number, e.EFF_DT AS coverage_start_date, "
        "e.TERM_DT AS coverage_end_date, r.PLN_DESC AS plan_name FROM {c}.enr.mbr_elig e "
        "JOIN {c}.enr.pln_ref r ON e.PLN_CD = r.PLN_CD",
    ),
    (
        10,
        "SELECT h.CLM_NBR, e.ST_CD AS member_state, h.MBR_LIAB AS member_responsibility FROM {c}.clm.clm_hdr h "
        "JOIN {c}.enr.mbr_elig e ON h.SBSCR_ID = e.SBSCR_ID AND h.DEP_SEQ = e.DEP_SEQ",
    ),
    (
        9,
        "SELECT l.CLM_NBR, l.LN_NO AS line_number, l.PROC_CD AS procedure_code, l.UNT AS units, "
        "l.DT_A AS line_service_date, l.DT_B AS line_priced_date FROM {c}.clm.clm_ln l "
        "JOIN {c}.clm.clm_hdr h ON l.CLM_NBR = h.CLM_NBR WHERE l.DT_A >= '{d}'",
    ),
    (
        6,
        "SELECT p.NPI AS provider_npi, p.PRV_NM AS provider_name, p.CRED_DT AS credentialed_date "
        "FROM {c}.prv.prov_dir p WHERE p.NTWK_IND = 'Y'",
    ),
    (5, "SELECT PRIN_DX AS primary_diagnosis, COUNT(*) FROM {c}.clm.clm_hdr GROUP BY PRIN_DX"),
    (25, "SELECT COUNT(*) FROM {c}.clm.clm_hdr WHERE LOAD_TS >= '{d}'"),
]

INSURER = Company(
    key="insurer",
    name="Harbor Mutual Health",
    industry="Health insurance",
    catalog="gaia_insurer",
    schemas=("enr", "clm", "prv"),
    tables=tables,
    query_templates=QUERIES,
    analysts=[
        "actuary1@harbormutual.example",
        "actuary2@harbormutual.example",
        "claims.analyst@harbormutual.example",
        "bi-service@harbormutual.example",
    ],
    owners={
        "enr": "enrollment-stewards@harbormutual.example",
        "clm": "claims-stewards@harbormutual.example",
        "prv": "network-stewards@harbormutual.example",
    },
    lineage={
        ("raw.enrollment_834_extract", "enr.mbr_elig"): {
            "subscriber_id": "SBSCR_ID",
            "member_first_name": "MBR_FST",
            "member_last_name": "MBR_LST",
            "birth_date": "BRTH_DT",
            "relationship_code": "REL_CD",
            "eligibility_status": "ELIG_STS",
        },
        ("raw.provider_roster", "prv.prov_dir"): {
            "npi": "NPI",
            "provider_name": "PRV_NM",
            "taxonomy_code": "SPC_CD",
            "in_network_flag": "NTWK_IND",
        },
    },
    column_comments={"enr.pln_ref.OOP_MAX": "Out-of-pocket maximum per year"},
    column_tags={"enr.mbr_elig.BRTH_DT": {"phi": "birth_date"}, "clm.clm_hdr.PRIN_DX": {"phi": "diagnosis"}},
)
