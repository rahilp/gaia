"""Privacy controls applied before any model call (spec 13.2)."""

from __future__ import annotations

import re
from typing import Any

from gaia.domain.assets import ColumnSchema
from gaia.domain.config import PrivacyConfig
from gaia.services.profiling import pattern_shape

SENSITIVE_VALUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "card": re.compile(r"\b(?:\d[ -]?){13,19}\b"),
    "phone": re.compile(r"(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b"),
}
# Semantic types whose values are always masked (names, addresses, contact details).
SENSITIVE_SEMANTIC_TYPES = {"name", "address", "email", "phone"}
# Name hints used before a meaning is approved. Deliberately broad: masking too much costs a little
# accuracy, masking too little leaks data (DECISIONS D-007).
_SENSITIVE_NAME = re.compile(
    r"(^|_)(fst|lst|first|last|full|cust|mbr|member|person|contact)?_?(nm|name)($|_)|addr|street|(^|_)(cty|city|zip\d*|postal|postcode)($|_)|email|eml|"
    r"phone|ph_?no|tel|ssn|dob|birth",
    re.IGNORECASE,
)


def is_sensitive_value(value: str) -> bool:
    return any(p.search(value) for p in SENSITIVE_VALUE_PATTERNS.values())


def column_is_sensitive(
    col: ColumnSchema, privacy: PrivacyConfig, approved_semantic_type: str | None = None
) -> bool:
    honor = {t.lower() for t in privacy.honor_platform_pii_tags}
    for k, v in col.tags.items():
        if k.lower() in honor or str(v).lower() in honor:
            return True
    if approved_semantic_type in SENSITIVE_SEMANTIC_TYPES:
        return True
    return bool(_SENSITIVE_NAME.search(col.name))


def mask_value(value: str | None, *, sensitive_column: bool, privacy: PrivacyConfig) -> str | None:
    if value is None:
        return None
    v = value[: privacy.max_value_chars]
    if privacy.mask_pii and (sensitive_column or is_sensitive_value(v)):
        return pattern_shape(v, max_len=privacy.max_value_chars)
    return v


def mask_top_values(
    values: list[dict[str, Any]], *, sensitive_column: bool, privacy: PrivacyConfig
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in values[: privacy.max_sample_values]:
        masked = mask_value(item.get("value"), sensitive_column=sensitive_column, privacy=privacy)
        key = str(masked)
        if key in seen:  # masking can collapse values into the same shape
            out[seen[key]]["count"] += item.get("count", 0)
            continue
        seen[key] = len(out)
        out.append({"value": masked, "count": item.get("count", 0)})
    return out
