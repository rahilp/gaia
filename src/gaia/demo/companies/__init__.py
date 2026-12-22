"""Practice companies: made-up, messy businesses to test and demo GAIA on, next to Crunchy Fit.

Dev and demo only, like the rest of ``gaia.demo``. The answer keys are in ``demo/companies/<key>/golden``.
"""

from __future__ import annotations

from gaia.demo.companies.insurer import INSURER
from gaia.demo.companies.kit import Company
from gaia.demo.companies.manufacturer import MANUFACTURER
from gaia.demo.companies.retailer import RETAILER

COMPANIES: dict[str, Company] = {c.key: c for c in (INSURER, RETAILER, MANUFACTURER)}


def company(key: str) -> Company:
    try:
        return COMPANIES[key.strip().lower()]
    except KeyError:
        raise SystemExit(
            f"There's no practice company {key!r}. Pick one of: {', '.join(COMPANIES)}."
        ) from None


__all__ = ["COMPANIES", "Company", "company"]
