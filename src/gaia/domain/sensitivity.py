"""One answer to "is this column sensitive?" (D-118), used by every display, storage and prompt path.

Pure: no store access. ``gaia.services.masking.Sensitivity`` gathers the tags, meanings and stored flags a
column has and calls ``classify``. Add-only: any source that says sensitive wins; nothing clears a hit.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from gaia.domain.config import PrivacyConfig

SENSITIVE_SEMANTIC_TYPES = frozenset({"name", "address", "email", "phone"})
PII_FLAGS = frozenset({"possible", "likely", "yes"})
GAIA_PII_TAG = "gaia_pii"  # written by publish when publish.write_tags is on
CLASS_TAG_PREFIX = "class."  # Databricks data classification tags
APPROVED_STATUSES = frozenset({"approved", "published"})
PENDING_STATUSES = frozenset({"proposed", "needs_owner"})
UNCHECKED = "unchecked:"  # a reason that says Gaia can't tell, not that the column is personal (D-210)

_B = r"(?:^|_)"
_E = r"(?:$|_)"
_ID = r"(?:id|no|num|nbr|number|key)"

# HIPAA safe-harbor identifiers and common names for them (164.514(b)(2)). Matched on normalize_name().
# Deliberately broad: masking too much costs a little accuracy, too little leaks data (D-007).
NAME_PATTERNS: dict[str, re.Pattern[str]] = {
    k: re.compile(v)
    for k, v in {
        "person_name": _B
        + r"(?:fst|lst|first|last|full|cust|mbr|member|person|contact|mid|middle|maiden|given|family|patient"
        r"|pat|pt|subscriber|insured|guarantor|emergency_contact|f|l|m)?_?(?:nm|name)"
        + _E
        + r"|surname|"
        + _B
        + r"(?:first|last)$",
        "mrn": _B + r"(?:mrn|med(?:ical)?_?rec(?:ord)?(?:_?(?:no|num|nbr|number|id))?)" + _E,
        "patient_id": _B + r"(?:patient|pat|pt)_?" + _ID + _E,
        "member_id": _B + r"(?:mbr|member|memb|enrollee)_?" + _ID + _E + "|" + _B + "mbrid" + _E,
        "subscriber_id": _B + r"(?:subscriber|subscr|sbscr|sub)_?(?:id|no|num|nbr|number)" + _E,
        "beneficiary_id": _B
        + r"(?:hicn|mbi)"
        + _E
        + "|"
        + _B
        + r"(?:benef|beneficiary|bene|insured|policy|pol|medicare|medicaid)_?(?:id|no|num|nbr|number)"
        + _E,
        "claim_number": _B + r"(?:clm|claim)_?" + _ID + _E + "|" + _B + "icn" + _E,
        "ssn": _B
        + r"(?:ssn\d?|soc_?sec(?:_?(?:no|num|nbr))?|social_?security(?:_?(?:no|num|nbr|number))?|tin"
        r"|taxpayer_?id)" + _E,
        "phone": r"phone|"
        + _B
        + r"(?:ph_?(?:no|nbr|num|number)|(?:home|hm|wrk|work|cell|mbl|mobile)_?ph|tel|telephone|mobile"
        r"|cell(?:_?(?:no|num|phone))?|fax)" + _E,
        "email": r"email|" + _B + r"(?:eml|e_mail)" + _E,
        # an address type or status code (ADDR_TYPE) is a code, not an address
        "address": r"^(?!.*_(?:type|typ|kind|ind|flag|flg|sts|status|cnt|count)$).*?(?:addr|street|"
        + _B
        + r"(?:cty|city|county|postal|postcode|zip\d*|zip_?(?:cd|code))"
        + _E
        + ")",
        "geo": _B + r"(?:latitude|longitude|geo_?(?:loc|point|code)?)" + _E,
        "birth_date": r"dob|birth|brth|" + _B + "bday" + _E,
        "service_date": _B
        + r"(?:dos|dod)"
        + _E
        + "|"
        + _B
        + r"(?:svc|srvc|service|admit|admission|adm|discharge|disch|dschrg|dsch|death|encounter|visit)_?"
        r"(?:dt|date|ts|from_?dt|thru_?dt)" + _E + r"|date_?of_?(?:service|death|admission|discharge)",
        "account_number": _B + r"(?:acct|account|acc|cust|customer|client|guarantor)_?" + _ID + _E,
        "license_number": _B
        + r"(?:license|licence|lic|dl|drivers?_?lic(?:ense)?|cert|certificate)_?(?:no|num|nbr|number|id)"
        + _E,
        "vehicle_id": _B + r"(?:vin|plate_?(?:no|num)|license_?plate)" + _E,
        "device_id": _B
        + r"(?:(?:device|dev)_?(?:id|no|num|nbr|number|serial)|serial_?(?:no|num|nbr|number)|udi|imei|imsi"
        r"|mac_?addr(?:ess)?)" + _E,
        # a bare ip token is usually inpatient (IP_IND, IP_ADMIT_CNT): only address-like names count
        "ip_address": r"^ip$|"
        + _B
        + r"(?:ipv4|ipv6|ip_?addr(?:ess)?|(?:client|remote|src|source|dest|dst|host|user|login)_?ip"
        r"|remote_?addr)" + _E,
        "url": _B + r"(?:url|uri|website|web_?(?:site|addr|page)|homepage)" + _E,
        "biometric": r"biometric|fingerprint|voice_?print|retina|face_?(?:id|print|image)",
        "photo": _B + r"(?:photo|headshot|portrait|selfie)" + _E,
    }.items()
}

# Values that are identifying whatever column they sit in.
SENSITIVE_VALUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "card": re.compile(r"\b(?:\d[ -]?){13,19}\b"),
    "phone": re.compile(r"(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b"),
    "ipv4": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "ipv6": re.compile(
        r"\b(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}\b|\b(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}\b"
    ),
    "url": re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE),
}


@dataclass(frozen=True)
class Verdict:
    sensitive: bool
    reasons: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.sensitive

    @property
    def unchecked(self) -> bool:
        """Hidden only because nothing shows the column isn't personal: a person has to say (D-210)."""
        return self.sensitive and bool(self.reasons) and all(r.startswith(UNCHECKED) for r in self.reasons)


NOT_SENSITIVE = Verdict(False)


def normalize_name(name: str) -> str:
    """``MemberId`` / ``MBR-ID`` / ``mbr id`` -> ``member_id`` / ``mbr_id``."""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", str(name or ""))
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s)
    s = re.sub(r"[^0-9a-zA-Z]+", "_", s).lower()
    return re.sub(r"_+", "_", s).strip("_")


def name_category(name: str) -> str | None:
    n = normalize_name(name)
    if not n:
        return None
    for cat, pat in NAME_PATTERNS.items():
        if pat.search(n):
            return cat
    return None


_PLACE = re.compile(r"(?:^|_)(?:city|cty|town|county|state|province|region|country)(?:_|$)")
_OWN_NAME = re.compile(r"(?:^|_)(?:fst|first|lst|last|given|maiden|middle|surname)(?:_|$)|surname")
# Only a person has one of these, so a table with one describes people
_ONLY_PEOPLE = {"birth_date", "ssn", "mrn", "patient_id", "member_id", "biometric", "photo"}


def place_or_vehicle(name: str) -> bool:
    """A city, a position on the map or a truck's number: personal only when it is somebody's. Never a street, which
    can be somebody's home (D-258)."""
    about = name_category(name)
    return about in ("geo", "vehicle_id") or (
        about == "address" and bool(_PLACE.search(normalize_name(name)))
    )


def only_people_have(name: str) -> bool:
    """A first or last name, a birth date, a patient's number: the table that has this column describes people."""
    about = name_category(name)
    return about in _ONLY_PEOPLE or (about == "person_name" and bool(_OWN_NAME.search(normalize_name(name))))


def says_not_personal(meaning: Mapping[str, Any] | None) -> bool:
    """A person approved this column's meaning with personal data set to none."""
    return bool(
        meaning
        and str(meaning.get("status") or "").lower() in APPROVED_STATUSES
        and str(meaning.get("pii") or "").lower() == "none"
    )


def is_sensitive_value(value: str) -> bool:
    return any(p.search(value) for p in SENSITIVE_VALUE_PATTERNS.values())


def tag_reasons(tags: Mapping[str, Any] | None, privacy: PrivacyConfig) -> list[str]:
    honor = {t.lower() for t in privacy.honor_platform_pii_tags}
    out: list[str] = []
    for k, v in (tags or {}).items():
        key, val = str(k).lower(), str(v if v is not None else "").lower()
        if key == GAIA_PII_TAG:
            if val in PII_FLAGS:
                out.append(f"tag:{key}={val}")
        elif key.startswith(CLASS_TAG_PREFIX) or key in honor or val in honor:
            out.append(f"tag:{key}")
    return out


def meaning_reasons(meaning: Mapping[str, Any] | None) -> list[str]:
    if not meaning:
        return []
    status = str(meaning.get("status") or "").lower()
    pii = str(meaning.get("pii") or "").lower()
    if status in PENDING_STATUSES:
        return ["meaning:proposed_pii=likely"] if pii == "likely" else []
    if status not in APPROVED_STATUSES:
        return []
    out: list[str] = []
    st = str(meaning.get("semantic_type") or "").lower()
    if st in SENSITIVE_SEMANTIC_TYPES:
        out.append(f"meaning:type={st}")
    if pii in PII_FLAGS:
        out.append(f"meaning:pii={pii}")
    cat = name_category(str(meaning.get("business_name") or ""))
    if cat:
        out.append(f"meaning:name={cat}")
    return out


def classify(
    column: str,
    *,
    privacy: PrivacyConfig,
    tags: Mapping[str, Any] | None = None,
    meaning: Mapping[str, Any] | None = None,
    stored: bool | None = None,
    data_type: str | None = None,
    unchecked: str | None = None,
) -> Verdict:
    """Sensitive when any source says so: platform tags, the column's meaning, its name, the names of the fields
    inside it, or the flag stored with its profile at write time. An approved ``pii=none`` doesn't clear a name,
    tag or stored hit. ``unchecked``: why Gaia can't tell (``gaia.domain.unfamiliar``), which hides it too."""
    from gaia.domain.unfamiliar import field_category

    reasons = [*tag_reasons(tags, privacy), *meaning_reasons(meaning)]
    cat = name_category(column)
    if cat:
        reasons.append(f"name:{cat}")
    inside = field_category(data_type) if data_type else None
    if inside:
        reasons.append(f"field:{inside}")
    if stored:
        reasons.append("stored")
    if unchecked:
        reasons.append(unchecked)
    return Verdict(bool(reasons), tuple(reasons))
