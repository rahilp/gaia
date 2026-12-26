"""Users and roles in Settings, and an admin who does everything alone (D-255)."""

from __future__ import annotations

from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor
from gaia.jobs.core import job_setup
from gaia.services import roles
from gaia.ui.model import AppModel

ADMIN = Actor(name="gaia-admin@insightglobal.example")


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _held(m: AppModel, name: str) -> set[tuple[str, str]]:
    x = next((x for x in m.users()["people"] if x["name"].lower() == name.lower()), None)
    return {(r["role"], r["scope"]) for r in x["roles"]} if x else set()


def test_everyone_is_listed_and_only_an_admin_changes_them(g) -> None:
    m = AppModel(g, ADMIN)
    assert m.users()["admins"] == [ADMIN.name]
    assert ("engineer", "*") in _held(m, ENGINEER_GROUP)
    n = m.set_roles("ana@x", [("engineer", "*"), ("owner", "main.sales.*")], "joins the team")
    assert n == 2 and _held(m, "ANA@x") == {("engineer", "*"), ("owner", "main.sales.*")}
    assert m.set_roles("ana@x", [("owner", "main.sales.*")], "moved") == 1
    assert _held(m, "ana@x") == {("owner", "main.sales.*")}
    with pytest.raises(ValueError, match="Enter a reason"):
        m.set_roles("ana@x", [], " ")
    eng = AppModel(g, Actor(name="eng@x", groups=[ENGINEER_GROUP]))
    for call in (eng.users, lambda: eng.set_roles("eng@x", [("admin", "*")], "me")):
        with pytest.raises(PermissionError):
            call()


def test_an_auditor_reads_who_has_what_and_changes_nothing(g) -> None:
    AppModel(g, ADMIN).set_roles("aud@x", [("auditor", "*")], "external audit")
    aud = AppModel(g, Actor(name="aud@x"))
    assert _held(aud, "aud@x") == {("auditor", "*")}
    with pytest.raises(PermissionError):
        aud.set_roles("aud@x", [("admin", "*")], "me")
    with pytest.raises(ValueError, match="only reads"):
        AppModel(g, ADMIN).set_roles("aud@x", [("auditor", "*"), ("engineer", "*")], "both")


def test_the_last_admin_stays_and_nothing_is_half_saved(g) -> None:
    m = AppModel(g, ADMIN)
    with pytest.raises(ValueError, match="only admin"):
        m.set_roles(ADMIN.name, [("engineer", "*")], "stepping down")
    assert _held(m, ADMIN.name) >= {("admin", "*")} and ("engineer", "*") not in _held(m, ADMIN.name)
    m.set_roles("bo@x", [("admin", "*")], "second admin")
    m.set_roles(ADMIN.name, [], "stepping down")
    assert AppModel(g, Actor(name="bo@x")).users()["admins"] == ["bo@x"]


class _Names:
    """Who Databricks knows. ``None``: it can't be asked."""

    def __init__(self, names: set[str] | None, off: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.names, self.off = names, off

    def list(self, *, filter: str, attributes: str) -> list[Any]:
        from types import SimpleNamespace

        if self.names is None:
            raise PermissionError("not now")
        return [SimpleNamespace(active=n not in self.off) for n in self.names if f'"{n}"' in filter]


def test_a_name_databricks_does_not_know_is_no_admin(g) -> None:
    """Admin for a misspelt name let the only real admin be removed, and then nobody could get in."""
    from types import SimpleNamespace

    def ask(users: set[str] | None, groups: set[str], off: set[str] = frozenset()) -> AppModel:  # type: ignore[assignment]
        g.extras.pop("known_principals", None)
        g.extras["workspace"] = SimpleNamespace(users=_Names(users, off), groups=_Names(groups))
        return AppModel(g, ADMIN)

    m = ask({ADMIN.name}, set())
    m.set_roles("gaia-admn@x", [("admin", "*")], "a typing mistake")
    with pytest.raises(ValueError, match=r"only admin who can sign in\. No one in Databricks"):
        m.set_roles(ADMIN.name, [], "stepping down")
    with pytest.raises(ValueError, match="only admin who can sign in"):
        m.remove_role(ADMIN.name, "admin", "*", "stepping down")
    assert "gaia-admn@x" in m.last_admin(ADMIN.name) and m.last_admin("nobody@x") == ""
    assert _held(m, ADMIN.name) >= {("admin", "*")}
    # the misspelt one can go, and so can it while Databricks is silent: whoever asks is an admin and is here
    assert m.last_admin("gaia-admn@x") == ""
    assert ask(None, set()).last_admin("gaia-admn@x") == ""
    # Databricks can't be asked, or says that person may not sign in any more: Gaia keeps the admin
    assert "Databricks couldn't confirm" in ask(None, set()).last_admin(ADMIN.name)
    assert "only admin who can sign in" in ask({"gaia-admn@x"}, set(), {"gaia-admn@x"}).last_admin(ADMIN.name)
    # a real second one
    ask({"gaia-admn@x"}, set()).set_roles(ADMIN.name, [], "stepping down")
    assert ("admin", "*") not in _held(AppModel(g, Actor(name="gaia-admn@x")), ADMIN.name)


def test_a_role_from_the_install_file_taken_away_here_stays_away(g) -> None:
    m = AppModel(g, ADMIN)
    m.set_roles(ENGINEER_GROUP, [], "not our engineers any more")
    job_setup(g, "core")
    assert _held(m, ENGINEER_GROUP) == set()
    m.set_roles(ENGINEER_GROUP, [("engineer", "*")], "they are after all")
    job_setup(g, "core")
    assert _held(m, ENGINEER_GROUP) == {("engineer", "*")}


def test_an_admin_gives_themselves_a_role_and_it_is_marked(g) -> None:
    m = AppModel(g, ADMIN)
    m.set_roles(ADMIN.name, [("admin", "*"), ("security", "*")], "small team")
    assert ("security", "*") in _held(m, ADMIN.name)
    (a,) = [r for r in g.store.select("gaia_audit_log", {"action": "grant"}) if r["actor"] == ADMIN.name]
    assert a["sod_exception"]
    g.cfg.review.two_people = True
    with pytest.raises(PermissionError):
        m.set_roles(ADMIN.name, [("admin", "*"), ("security", "*"), ("engineer", "*")], "more")
    assert roles.history(g.store, ADMIN.name)


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        ("how do I add a colleague", "How do I…"),
        ("limit spending", "How do I…"),
        ("take back a decision", "How do I…"),
        ("two people", "Reviewing one item"),
    ],
)
def test_the_guide_is_found_by_any_words(asked: str, found: str) -> None:
    import re

    from gaia.ui import screens

    parts = re.split(r"^## ", screens._guide(), flags=re.M)[1:]
    got = [p.partition("\n")[0].strip() for p in screens._in_guide(parts, asked.lower())]
    assert found in got and screens._in_guide(parts, "zebra crossing") == []


def test_a_name_databricks_does_not_know_is_said(g) -> None:
    """D-262: a role for "finnance-taem" gave nobody anything, and nothing said so."""

    class Known:
        def __init__(self, names: set[str]) -> None:
            self.names, self.asked = names, 0

        def list(self, *, filter: str, attributes: str) -> list[str]:
            self.asked += 1
            return [n for n in self.names if f'"{n}"' in filter]

    m = AppModel(g, ADMIN)
    assert m.not_in_databricks(["finnance-taem"]) == []  # nothing to ask here

    class W:
        groups, users = Known({"finance-team"}), Known({"kim@crunchyfit.example"})

    g.extras["workspace"] = W
    names = ["finance-team", "finnance-taem", "kim@crunchyfit.example", "kmi@crunchyfit.example"]
    assert m.not_in_databricks(names) == ["finnance-taem", "kmi@crunchyfit.example"]
    m.not_in_databricks(names)
    assert W.groups.asked == W.users.asked == 2  # remembered


def test_a_group_databricks_wont_open_still_shows_the_admin_who_is_in_it(g) -> None:
    """The app's account may see a group and not who is in it: that isn't an empty group (D-269)."""
    from types import SimpleNamespace

    found = [SimpleNamespace(display_name="admins", members=None)]
    g.extras["workspace"] = SimpleNamespace(groups=SimpleNamespace(list=lambda **_: found))
    AppModel(g, ADMIN).set_roles("admins", [("admin", "*")], "the data team")
    m = AppModel(g, Actor(name="ria@x", groups=["admins"]))
    people = {x["name"]: x for x in m.users()["people"]}
    assert people["admins"]["members"] is None
    assert {"role": "admin", "from": "admins"} in people["ria@x"]["via"]
