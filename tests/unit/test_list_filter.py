"""Picking a whole catalog or schema in a list of drafts (D-250)."""

from gaia.ui.workbench import _groups, _in, _picked_name


def test_catalogs_and_schemas_can_be_picked_as_a_whole() -> None:
    tables = ["a.crm.x", "a.crm.y", "a.pos.t", "b.crm.x", "b.crm.z"]
    assert _groups(tables) == ["a.*", "b.*", "a.crm.*", "b.crm.*"]  # one table in a.pos: pick the table
    assert _groups(["a.crm.x", "a.crm.y"]) == []  # that is all of them
    assert [t for t in tables if _in({"asset_id": t}, "a.*")] == tables[:3]
    assert [t for t in tables if _in({"asset_id": t}, "b.crm.x")] == ["b.crm.x"]
    assert not _in({"asset_id": "ab.crm.x"}, "a.*")
    assert _in({}, "") and not _in({}, "a.*")
    assert _picked_name("a.crm.*") == "all of a.crm"
