"""One sensitivity check (D-118): HIPAA names, platform tags, meanings, stored flags; and prompt masking."""

from __future__ import annotations

import pytest

from gaia.domain.assets import (
    AssetRef,
    ColumnProfile,
    ColumnSchema,
    ContextPacket,
    Lineage,
    QueryUsage,
    TableProfile,
    TableSchema,
    ValueCount,
)
from gaia.domain.config import PrivacyConfig
from gaia.domain.sensitivity import classify, is_sensitive_value, name_category, normalize_name
from gaia.services.context import prompt_context
from gaia.services.masking import column_is_sensitive

P = PrivacyConfig()

HIPAA = [
    "MBR_ID",
    "member_id",
    "MemberId",
    "SUBSCRIBER_ID",
    "SBSCR_NO",
    "PATIENT_ID",
    "PAT_ID",
    "MRN",
    "MED_REC_NO",
    "CLM_NBR",
    "CLAIM_ID",
    "SSN",
    "SOC_SEC_NO",
    "PHONE_NO",
    "FAX",
    "EMAIL",
    "C_EML",
    "ADDR_LN1",
    "CTY",
    "ZIP5",
    "ZIP_CD",
    "COUNTY",
    "DOB",
    "BIRTH_DT",
    "SVC_DT",
    "DATE_OF_SERVICE",
    "ADMIT_DT",
    "DISCHARGE_DATE",
    "ACCT_NUM",
    "CUST_NO",
    "LEGACY_CUST_NO",
    "DEVICE_ID",
    "SERIAL_NO",
    "IP_ADDR",
    "CLIENT_IP",
    "LANDING_URL",
    "HICN",
    "MBI",
    "FST_NM",
    "LST_NM",
    "CUST_NAME",
    # the identifier word after a prefix
    "home_addr",
    "PATIENT_ADDRESS",
    "MBR_ADDR_LINE1",
    "SUBSCRIBER_ADDR_LINE1",
    "BILLING_STREET",
    "mbr_city",
    "MEMBER_CITY",
    "PATIENT_COUNTY",
    "patient_zip5",
    "PAT_ZIP_CD",
    "MBR_ZIP",
    "FNAME",
    "LNAME",
    "PAT_FNAME",
    "PT_LAST",
    "BRTH_DT",
    "DISCH_DT",
    "E_MAIL",
    "PH_NBR",
    "HOME_PH",
    "IPAddress",
    "REMOTE_IP",
]
PLAIN = [
    "MBR_STS_CD",
    "STATUS_CD",
    "ORDER_NO",
    "TXN_ID",
    "LOC_NO",
    "HM_LOC_NO",
    "ITEM_SKU",
    "ORDER_DT",
    "SHP_DT",
    "JN_DT",
    "DT1",
    "SERVICE_TYPE",
    "CAPACITY",
    "QTY",
    "LINE_AMT",
    "STATE",
    "ST_CD",
    "REGION",
    "IS_TEST",
    "ADDR_TYPE",
    "MBR_ADDR_TYPE",
    "IP_IND",
    "IP_ADMIT_CNT",
    "LAST_UPDATED_DT",
    "COUNTRY",
]


@pytest.mark.parametrize("name", HIPAA)
def test_hipaa_names_sensitive(name: str) -> None:
    v = classify(name, privacy=P)
    assert v.sensitive and v.reasons and v.reasons[0].startswith("name:"), name


@pytest.mark.parametrize("name", PLAIN)
def test_non_sensitive_names(name: str) -> None:
    assert not classify(name, privacy=P), (name, name_category(name))


def test_normalize() -> None:
    assert normalize_name("MemberId") == "member_id"
    assert normalize_name("IPAddress") == "ip_address"
    assert normalize_name("MBR-ID ") == "mbr_id"


def test_tags() -> None:
    for tags in ({"pii": "email"}, {"phi": "x"}, {"class.email_address": ""}, {"gaia_pii": "likely"}):
        v = classify("C1", privacy=P, tags=tags)
        assert v.sensitive and any(r.startswith("tag:") for r in v.reasons), tags
    for tags in ({"gaia_pii": "none"}, {"owner": "x"}):
        assert not classify("C1", privacy=P, tags=tags), tags


def test_meanings() -> None:
    for st in ("name", "address", "email", "phone"):
        v = classify("C1", privacy=P, meaning={"status": "approved", "semantic_type": st})
        assert v.sensitive and f"meaning:type={st}" in v.reasons
    for pii in ("possible", "likely"):
        assert classify("C1", privacy=P, meaning={"status": "published", "semantic_type": "code", "pii": pii})
    v = classify("C1", privacy=P, meaning={"status": "approved", "business_name": "Member ID", "pii": "none"})
    assert v.sensitive and "meaning:name=member_id" in v.reasons
    assert not classify(
        "C1", privacy=P, meaning={"status": "rejected", "semantic_type": "name", "pii": "likely"}
    )
    # a proposal counts only when it says pii is likely
    assert classify("C1", privacy=P, meaning={"status": "proposed", "pii": "likely"})
    assert not classify(
        "C1", privacy=P, meaning={"status": "proposed", "semantic_type": "name", "pii": "possible"}
    )
    # add-only: an approved pii=none never clears a name, tag or stored hit
    v = classify(
        "MBR_ID", privacy=P, meaning={"status": "approved", "pii": "none", "semantic_type": "identifier"}
    )
    assert v.sensitive and "name:member_id" in v.reasons
    assert classify("X", privacy=P, tags={"pii": "y"}, meaning={"status": "approved", "pii": "none"})
    assert classify("X", privacy=P, stored=True).reasons == ("stored",)


def test_wrapper_matches_classify() -> None:
    for name in [*HIPAA, *PLAIN]:
        col = ColumnSchema(name=name, data_type="string")
        assert column_is_sensitive(col, P) == classify(name, privacy=P).sensitive
    assert column_is_sensitive(ColumnSchema(name="X", data_type="string"), P, approved_semantic_type="email")


def test_value_patterns_ip_url() -> None:
    assert is_sensitive_value("from 10.1.2.3")
    assert is_sensitive_value("https://example.com/member/123")
    assert is_sensitive_value("www.example.com")
    assert is_sensitive_value("fe80:0:0:0:200:f8ff:fe21:67cf")
    assert not is_sensitive_value("GOLD")


def _packet(col: ColumnSchema, prof: ColumnProfile) -> ContextPacket:
    a = AssetRef.parse("c.s.t")
    return ContextPacket(
        schema_=TableSchema(asset=a, columns=[col]),
        profile=TableProfile(asset=a, row_count=10, columns=[prof]),
        lineage=Lineage(),
        usage=QueryUsage(),
        known_meanings={},
    )


def test_prompt_context_sensitive_date_has_no_min_max() -> None:
    col = ColumnSchema(name="DOB", data_type="date")
    prof = ColumnProfile(
        column_name="DOB",
        data_type="date",
        row_count=10,
        min_value="1950-01-01",
        max_value="2001-02-03",
        quantiles={"p50": 1.0},
    )
    stats = prompt_context(_packet(col, prof), P)["columns"][0]["stats"]
    assert "min" not in stats and "max" not in stats and "quantiles" not in stats
    # a plain date keeps its range (KPI windows need it)
    col2 = ColumnSchema(name="ORDER_DT", data_type="date")
    prof2 = prof.model_copy(update={"column_name": "ORDER_DT"})
    stats2 = prompt_context(_packet(col2, prof2), P)["columns"][0]["stats"]
    assert stats2["min"] == "1950-01-01" and stats2["quantiles"]


def test_prompt_context_gaia_pii_tag_masks_top_values() -> None:
    col = ColumnSchema(name="NOTE", data_type="string", tags={"gaia_pii": "likely"})
    prof = ColumnProfile(
        column_name="NOTE",
        data_type="string",
        row_count=2,
        top_values=[ValueCount(value="Jane Doe", count=2)],
    )
    entry = prompt_context(_packet(col, prof), P)["columns"][0]
    assert (
        entry["top_values"] == [{"value": "[4 letters, capitalized] [3 letters, capitalized]", "count": 2}]
        and entry["values_masked"]
    )
