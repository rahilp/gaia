"""The mention editor: Python wrapper state, and the JS helpers (token grammar shared with parse())."""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from gaia.domain.intent import ObjRef
from gaia.services.intent.catalog import Catalog
from gaia.services.intent.parse import parse
from gaia.ui import mention_input


def _cat() -> Catalog:
    return Catalog(
        [
            ObjRef("table", "gaia_demo.crm.mbr_mstr", "crm.mbr_mstr", "gaia_demo.crm"),
            ObjRef("schema", "gaia_demo.crm", "crm"),
            ObjRef("table", "gaia_demo.x.hidden", "x.hidden", "gaia_demo.x", in_scope=False),
        ]
    )


def test_wrapper_returns_the_submitted_text_once(monkeypatch) -> None:
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return SimpleNamespace(submit="/describe @[schema:gaia_demo.crm]")

    monkeypatch.setattr(mention_input, "_component", lambda: fake)
    text = mention_input.mention_input(_cat(), initial="", seq=0, placeholder="", key="k")
    assert parse(text).slash.value == "describe" and parse(text).mentions == [("schema", "gaia_demo.crm")]
    assert [r[1] for r in seen["data"]["index"]] == ["gaia_demo.crm.mbr_mstr", "gaia_demo.crm"]


def test_switch_off(monkeypatch) -> None:
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")
    assert not mention_input.enabled()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_helpers_emit_tokens_the_parser_reads(tmp_path) -> None:
    mod = tmp_path / "m.mjs"
    mod.write_text(mention_input.JS)
    script = tmp_path / "t.mjs"
    script.write_text(
        "import {rank, serialize, query} from './m.mjs';\n"
        "const items=[{kind:'table',id:'a.crm.mbr_addr',label:'crm.mbr_addr'},"
        "{kind:'schema',id:'a.crm',label:'crm'},{kind:'table',id:'a.erp.cust',label:'erp.cust'}];\n"
        "console.log(JSON.stringify({"
        "rank: rank(items,'crm').map(i=>i.id),"
        "ser: serialize('/build from @crm.mbr_addr and @crm', {'crm.mbr_addr':'table:a.crm.mbr_addr','crm':'schema:a.crm'}),"
        "q1: query('/bu'), q2: query('see @crm.mb'), q3: query('email a@b')}));\n"
    )
    out = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    assert out["rank"][0] == "a.crm"  # prefix first
    p = parse(out["ser"])
    assert p.slash.value == "build" and p.mentions == [("table", "a.crm.mbr_addr"), ("schema", "a.crm")]
    assert out["q1"]["type"] == "slash" and out["q2"] == {"type": "mention", "q": "crm.mb", "len": 7}
    assert out["q3"] is None
