"""The quality rules a target model implies."""

from __future__ import annotations

from types import SimpleNamespace

from gaia.services.mapping.writer import target_rules


def _model(*keys: str) -> SimpleNamespace:
    cols = [
        SimpleNamespace(name=n, required=False, business_key=n in keys, listed_values=list)
        for n in ("site_id", "day", "total")
    ]
    return SimpleNamespace(columns=cols)


def test_one_key_is_unique_by_itself() -> None:
    assert [(r.type, r.column) for r in target_rules(_model("site_id"))] == [("unique", "site_id")]


def test_several_keys_are_unique_only_together() -> None:
    (r,) = target_rules(_model("site_id", "day"))
    assert r.type == "unique_combination" and r.params == {"columns": ["site_id", "day"]} and not r.column
