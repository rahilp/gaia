"""``gaia audit export|pack|archive|archive-verify`` (D-146): auditors and admins, files with a manifest."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import evidence
from gaia.jobs.core import job_setup
from gaia.services import items, roles

ADMIN = "gaia-admin@insightglobal.example"


@pytest.fixture()
def g(store, monkeypatch: pytest.MonkeyPatch) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    roles.grant(gg.store, "aud@x", "auditor", "*", actor=ADMIN, reason="external audit")
    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: gg)
    return gg


def _cli(*args: str) -> int:
    import conftest
    from gaia import cli

    return cli.main(["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:", *args])


def test_export_writes_files_and_manifest(g, tmp_path: Path) -> None:
    items.audit(g.store, actor="ana@x", actor_type="user", entity_type="t", entity_id="1", action="edit")
    assert _cli("audit", "export", "--out", str(tmp_path), "--as", "aud@x") == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["format"] == "gaia-audit-export/1" and manifest["values_included"] is False
    assert manifest["generated_by"]["actor"] == "aud@x"
    names = {f["file"] for f in manifest["files"]}
    assert {"gaia_audit_changes.jsonl", "gaia_audit_integrity.json"} <= names
    for f in manifest["files"]:
        assert evidence.sha256((tmp_path / f["file"]).read_bytes()) == f["sha256"]
    exports = g.store.select("gaia_export_log")
    assert {r["actor"] for r in exports} == {"aud@x"} and all(r["includes_values"] == 0 for r in exports)


def test_export_one_source_as_csv_with_filters(g, tmp_path: Path) -> None:
    items.audit(g.store, actor="ana@x", actor_type="user", entity_type="t", entity_id="1", action="edit")
    items.audit(g.store, actor="bob@x", actor_type="user", entity_type="t", entity_id="2", action="edit")
    rc = _cli(
        "audit", "export", "--source", "changes", "--actor", "bob", "--format", "csv",
        "--out", str(tmp_path), "--as", "aud@x",
    )  # fmt: skip
    assert rc == 0
    lines = (tmp_path / "gaia_audit_changes.csv").read_text().splitlines()
    assert len(lines) == 2 and "bob@x" in lines[1]


def test_export_refused_without_role(g, tmp_path: Path) -> None:
    rc = _cli("audit", "export", "--out", str(tmp_path), "--as", "eng@x", "--groups", ENGINEER_GROUP)
    assert rc != 0
    assert g.store.select("gaia_audit_log", {"action": "denied:audit_export"})
    assert not (tmp_path / "manifest.json").exists()


def test_auditor_refused_other_commands(g) -> None:
    assert _cli("dq-export", "gaia_demo.crm.mbr_mstr", "--as", "aud@x") != 0
    assert g.store.select("gaia_audit_log", {"action": "denied:dq-export"})


def test_pack_and_archive(g, tmp_path: Path) -> None:
    m = proposed_meaning(g.store, col="ZIP")
    out = tmp_path / "pack.zip"
    assert _cli("audit", "pack", "column_meaning", m["meaning_id"], "--out", str(out), "--as", "aud@x") == 0
    assert out.exists() and g.store.select("gaia_export_log", {"what": "evidence_pack"})
    assert _cli("audit", "archive", "--as", "aud@x") != 0  # admins only
    assert g.store.select("gaia_audit_log", {"action": "denied:audit_archive"})
    assert _cli("audit", "archive-verify", str(tmp_path / "none"), "--as", "aud@x") == 1


def test_pack_prints_sha_of_manifest_in_zip(g, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import zipfile

    m = proposed_meaning(g.store, col="ZIP")
    out = tmp_path / "pack.zip"
    capsys.readouterr()
    assert _cli("audit", "pack", "column_meaning", m["meaning_id"], "--out", str(out), "--as", "aud@x") == 0
    printed = json.loads(capsys.readouterr().out)
    with zipfile.ZipFile(out) as z:
        name = next(n for n in z.namelist() if n.endswith("/manifest.json"))
        assert evidence.sha256(z.read(name)) == printed["manifest_sha256"]


def test_auditor_refused_commands_that_print_code(g) -> None:
    from gaia import cli

    assert _cli("map-show", "x", "--as", "aud@x") != 0
    assert g.store.select("gaia_audit_log", {"action": "denied:map-show"})
    # SQL, code and summaries can carry literals (code lists): none of these is open to an auditor
    assert not {"map-show", "kpi-show", "kpi-list", "queue", "glossary", "dq-incidents"} & cli.AUDITOR_CLI_OK
