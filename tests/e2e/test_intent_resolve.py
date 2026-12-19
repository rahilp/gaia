"""Object catalog and resolution on the local demo (spec 4)."""

from __future__ import annotations

import pytest

from gaia.jobs.core import job_discover, job_setup
from gaia.services.intent.catalog import build_catalog
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import resolve


@pytest.fixture()
def cat(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    return build_catalog(gaia_local)


def test_catalog_holds_names_only(cat) -> None:
    kinds = {o.kind for o in cat.objects}
    assert {"table", "schema"} <= kinds
    t = cat.get("table:gaia_demo.crm.mbr_mstr")
    assert t is not None and t.label == "crm.mbr_mstr" and t.group == "gaia_demo.crm"
    assert cat.get("schema:gaia_demo.crm") is not None
    assert "gaia_demo.crm.mbr_mstr" in cat.tables_of(cat.get("schema:gaia_demo.crm"))
    fields = {f for o in cat.objects for f in vars(o)}
    assert fields == {"kind", "id", "label", "group", "aliases", "in_scope"}


def test_tokens_names_and_plain_words(cat) -> None:
    r = resolve(parse("Build customers from @[table:gaia_demo.crm.mbr_mstr] and @erp"), cat)
    refs = {o.ref for o in r.objects}
    assert "table:gaia_demo.crm.mbr_mstr" in refs and "schema:gaia_demo.erp" in refs
    r = resolve(parse("make crm.mbr_addr complete"), cat)  # untagged schema.table
    assert [o.id for o in r.objects] == ["gaia_demo.crm.mbr_addr"]


def test_unknown_gone_and_ambiguous(cat) -> None:
    r = resolve(parse("@mbr_mstrr @[table:gaia_demo.nope.t]"), cat)
    assert r.unknown.get("mbr_mstrr")  # with suggestions
    assert r.gone == ["gaia_demo.nope.t"] and r.objects == []
    tables = [o for o in cat.objects if o.kind == "table"]
    short = {}
    for t in tables:
        short.setdefault(t.id.rsplit(".", 1)[1], []).append(t)
    dup = next((n for n, ts in short.items() if len(ts) > 1), None)
    if dup:  # the demo has the same table name in two schemas
        r = resolve(parse(f"@{dup}"), cat)
        assert dup in r.ambiguous and len(r.ambiguous[dup]) == len(short[dup]) and r.objects == []
