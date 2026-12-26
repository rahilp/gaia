"""D-188: Gaia keeps a Genie space written from approved work, and scores it by asking Genie the certified
KPIs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from gaia.domain.config import load_config
from gaia.domain.review import Actor
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_genie, job_infer, job_profile, job_setup
from gaia.services import genie, items
from gaia.services.publish import publish_pending

DEMO_CONFIG = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
ENGINEER = Actor(name="data-engineers@crunchyfit.example")
STEWARD = Actor(name="crm@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
MBR, CUST, TXN, LOC = (
    "gaia_demo.crm.mbr_mstr",
    "gaia_demo.erp.cust",
    "gaia_demo.pos.txn_hdr",
    "gaia_demo.erp.loc",
)
REVENUE_SQL = "SUM(AMT - COALESCE(RFND_AMT, 0))"


@pytest.fixture(scope="module")
def described(demo_data: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    state = tmp_path_factory.mktemp("genie") / "state.db"
    g = build_local(load_config(DEMO_CONFIG), demo_data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    return state


@pytest.fixture()
def g(cfg: Any, demo_data: Path, described: Path, tmp_path: Path) -> Any:
    for f in described.parent.iterdir():
        shutil.copy(f, tmp_path / f.name)
    return build_local(cfg, demo_data, tmp_path / "state.db")


def _approve(g: Any, table: str, **where: Any) -> list[dict[str, Any]]:
    """What a person's approval leaves behind: the current version approved."""
    rows = g.store.select(table, {"is_current": True, **where})
    for r in rows:
        key = next(k for k in r if k.endswith("_id") and k != "asset_id")
        g.store.update(
            table, {"status": "approved", "reviewer": ENGINEER.name}, {key: r[key], "version": r["version"]}
        )
    return rows


def _certify(g: Any, name: str, sql: str, asset: str, dims: list[dict[str, str]] | None = None) -> str:
    kid = items.new_id()
    g.store.insert(
        "gaia_kpis",
        [
            {
                "kpi_id": kid,
                "name": name,
                "business_definition": f"{name}, as finance counts it.",
                "expression_sql": sql,
                "source_asset": asset,
                "dimensions_json": items.dumps(dims or []),
                "status": "approved",
                "version": 1,
                "is_current": True,
                "certified_at": items.now(),
            }
        ],
    )
    return kid


def _approved_basics(g: Any) -> None:
    _approve(g, "gaia_table_descriptions", asset_id=MBR)
    _approve(g, "gaia_table_descriptions", asset_id=CUST)
    _approve(g, "gaia_column_meanings", asset_id=MBR)
    _approve(g, "gaia_table_keys", asset_id=MBR, kind="foreign")


def _space(g: Any) -> dict[str, Any]:
    (one,) = g.genie_ops.spaces.values()
    return one


def test_nothing_approved_means_no_space(g) -> None:
    assert genie.build(g) is None
    assert not genie.sync(g).any() and job_genie(g) is None
    assert g.genie_ops.spaces == {} and genie.state(g) is None


def test_the_space_holds_only_what_people_approved(g) -> None:
    _approved_basics(g)
    stats = genie.sync(g)
    assert stats.wrote == "created" and not stats.errors
    one = _space(g)
    space = one["space"]
    assert space["version"] == 2
    tables = {t["identifier"]: t for t in space["data_sources"]["tables"]}
    assert set(tables) == {MBR, CUST}  # LOC, TXN and the rest have nothing approved
    assert list(tables) == sorted(tables)
    described = g.store.select("gaia_table_descriptions", {"asset_id": MBR, "is_current": True})[0]
    assert described["description"].split()[0] in tables[MBR]["description"][0]
    approved = {
        r["column_name"]
        for r in g.store.select("gaia_column_meanings", {"asset_id": MBR, "is_current": True})
    }
    assert {c["column_name"] for c in tables[MBR]["column_configs"]} == approved
    assert "column_configs" not in tables[CUST]  # its meanings are still drafts
    (join,) = space["instructions"]["join_specs"]
    assert join["left"]["identifier"] == MBR and join["right"]["identifier"] == CUST
    assert join["sql"] == [
        "`crm_mbr_mstr`.`CUST_NO` = `erp_cust`.`CUST_NO`",
        "--rt=FROM_RELATIONSHIP_TYPE_MANY_TO_ONE--",
    ]
    assert "benchmarks" not in space and "Written by Gaia from approved work: 2 tables" in one["description"]
    row = genie.state(g)
    assert (
        row["space_id"] in g.genie_ops.spaces and row["tables"] == 2 and row["url"].endswith(row["space_id"])
    )
    # written down as a platform write, before and after
    log = g.store.select("gaia_audit_log", {"action": "platform:genie_create"}, order_by="event_at")
    assert [r["outcome"] for r in log] == ["attempt", "done"]
    assert json.loads(log[1]["after_json"])["space_id"] == row["space_id"]
    assert not g.store.select("gaia_llm_calls", {"purpose": "genie"})  # no model call of Gaia's own


def test_published_meanings_are_left_to_the_catalog_comments(g) -> None:
    _approved_basics(g)
    publish_pending(g)
    genie.sync(g)
    (mbr,) = [t for t in _space(g)["space"]["data_sources"]["tables"] if t["identifier"] == MBR]
    assert "column_configs" not in mbr and mbr["description"]


def test_it_is_written_again_only_when_approved_work_changed(g) -> None:
    _approved_basics(g)
    genie.sync(g)
    sid = genie.state(g)["space_id"]
    assert not genie.sync(g).any() and job_genie(g) is None and g.genie_ops.writes == 1
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    did = job_genie(g)
    assert did and did["wrote"] == "updated" and g.genie_ops.writes == 2
    assert genie.state(g)["space_id"] == sid and genie.state(g)["tables"] == 3
    assert [r["outcome"] for r in g.store.select("gaia_audit_log", {"action": "platform:genie_update"})] == [
        "attempt",
        "done",
    ]


def test_certified_kpis_become_instructions_examples_and_benchmark_questions(g) -> None:
    _approved_basics(g)
    _certify(g, "Revenue", REVENUE_SQL, TXN, [{"name": "store", "expr": "LOC_NO"}])
    genie.sync(g)
    space = _space(g)["space"]
    assert TXN in {t["identifier"] for t in space["data_sources"]["tables"]}  # a KPI's table is always in
    (text,) = space["instructions"]["text_instructions"]
    said = "".join(text["content"])
    assert "certified KPI formulas" in said and REVENUE_SQL in said and "as finance counts it" in said
    (example,) = space["instructions"]["example_question_sqls"]
    assert example["question"] == ["What is Revenue?"] and REVENUE_SQL in "".join(example["sql"])
    asked = {b["question"][0]: "".join(b["answer"][0]["content"]) for b in space["benchmarks"]["questions"]}
    assert set(asked) == {"What is our revenue?", "What is Revenue by store?"}
    assert (
        asked["What is our revenue?"]
        == f"SELECT {REVENUE_SQL} AS `revenue`\nFROM `gaia_demo`.`pos`.`txn_hdr`\n"
    )
    assert "GROUP BY 1" in asked["What is Revenue by store?"]
    assert all(len(x["id"]) == 32 for x in space["benchmarks"]["questions"])
    assert space["config"]["sample_questions"][0]["question"] == ["What is Revenue?"]


def test_genie_is_asked_the_certified_kpis_and_the_score_is_kept_without_values(g) -> None:
    _approved_basics(g)
    _certify(g, "Revenue", REVENUE_SQL, TXN, [{"name": "store", "expr": "LOC_NO"}])
    g.genie_ops.wrong = {"What is Revenue by store?"}
    g.genie_ops.pending = True
    first = genie.sync(g)
    assert first.wrote == "created" and first.check_started and not first.check_done
    assert genie.summary(g)["check"]["status"] == "running"
    assert not genie.sync(g).any()  # still answering: nothing to say, and no second run
    g.genie_ops.pending = False
    done = genie.sync(g)
    assert done.check_done and (done.correct, done.questions) == (1, 2)
    ck = genie.summary(g)["check"]
    assert ck["status"] == "done" and ck["current"] and (ck["correct"], ck["questions"]) == (1, 2)
    (wrong,) = ck["wrong"]
    assert wrong["question"] == "What is Revenue by store?" and "SELECT" in wrong["sql"]
    assert set(wrong) == {"question", "verdict", "sql"}  # Genie's query, never the rows it returned
    (noted,) = g.store.select("gaia_audit_log", {"action": "genie_check"})
    assert json.loads(noted["after_json"])["correct"] == 1
    assert len(g.genie_ops.runs) == 1 and not genie.sync(g).any()


def test_a_space_that_changes_all_day_is_scored_once_a_day(g) -> None:
    _approved_basics(g)
    _certify(g, "Revenue", REVENUE_SQL, TXN)
    genie.sync(g)
    genie.sync(g)
    assert len(g.genie_ops.runs) == 1
    _certify(g, "Refunds", "SUM(RFND_AMT)", TXN)
    assert genie.sync(g).wrote == "updated"
    assert len(g.genie_ops.runs) == 1
    assert genie.summary(g)["check"]["current"] is False  # the score shown is from before the change
    g.store.update(
        genie.TABLE, {"checked_at": items.now() - genie.timedelta(hours=25)}, {"space_key": genie.KEY}
    )
    assert genie.sync(g).check_started and len(g.genie_ops.runs) == 2


def test_no_scoring_when_it_is_switched_off(g) -> None:
    g.cfg.genie.check = False
    _approved_basics(g)
    _certify(g, "Revenue", REVENUE_SQL, TXN)
    assert genie.sync(g).wrote == "created" and not g.genie_ops.runs
    assert genie.summary(g)["check"] is None


def test_a_space_someone_deleted_is_not_made_again_until_a_person_asks(g) -> None:
    from gaia.ui.model import AppModel

    _approved_basics(g)
    genie.sync(g)
    old = genie.state(g)["space_id"]
    g.genie_ops.trashed.add(old)
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    assert genie.sync(g).wrote is None
    assert genie.summary(g)["removed"] and not genie.summary(g)["url"]
    assert not genie.sync(g).any() and len(g.genie_ops.spaces) == 1
    with pytest.raises(PermissionError):
        AppModel(g, STEWARD).genie_again()
    assert AppModel(g, ENGINEER).genie_again() is True
    assert g.store.select("gaia_audit_log", {"action": "genie_again"})[0]["actor"] == ENGINEER.name
    assert genie.sync(g).wrote == "created"
    assert genie.state(g)["space_id"] != old and not genie.summary(g)["removed"]


def test_a_refused_write_is_said_and_not_sent_again_until_something_changes(g, monkeypatch) -> None:
    _approved_basics(g)
    tries = []

    def refuse(**kw: Any) -> str:
        tries.append(kw["title"])
        raise RuntimeError("Unknown field in serialized_space near 'SENTINEL_VALUE'")

    real = g.genie_ops.create
    monkeypatch.setattr(g.genie_ops, "create", refuse)
    stats = genie.sync(g)
    assert stats.errors and stats.wrote is None
    sp = genie.summary(g)
    assert "Unknown field" in sp["error"] and "SENTINEL" not in sp["error"] and not sp["url"]
    assert [r["outcome"] for r in g.store.select("gaia_audit_log", {"action": "platform:genie_create"})] == [
        "attempt",
        "failed",
    ]
    assert not genie.sync(g).any() and len(tries) == 1  # the same content isn't sent again right away
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    genie.sync(g)
    assert len(tries) == 2  # different content is
    monkeypatch.setattr(g.genie_ops, "create", real)
    assert genie.again(g, actor=ENGINEER.name) is True
    assert genie.sync(g).wrote == "created" and genie.summary(g)["error"] is None


def test_it_is_shared_with_the_groups_in_settings_and_nobody_else(g) -> None:
    _approved_basics(g)
    genie.sync(g)
    sid = genie.state(g)["space_id"]
    assert g.genie_ops.shared == {}
    g.cfg.genie.share_with = ["analysts"]
    assert genie.sync(g).wrote == "updated"  # a change of who can ask is applied on the next pass
    assert g.genie_ops.shared == {sid: {"analysts"}} and genie.summary(g)["shared_with"] == ["analysts"]
    with pytest.raises(ValueError):
        type(g.cfg.genie)(share_with=["someone@example.com"])  # groups only, like every grant Gaia makes


def test_an_engineer_shares_the_space_with_a_group_and_a_person(g) -> None:
    from gaia.ui.model import AppModel

    with pytest.raises(ValueError, match="no Genie space to share yet"):
        AppModel(g, ENGINEER).genie_share("analysts")
    _approved_basics(g)
    genie.sync(g)
    sid = genie.state(g)["space_id"]
    with pytest.raises(PermissionError):
        AppModel(g, STEWARD).genie_share("analysts")
    assert AppModel(g, ENGINEER).genie_share("analysts, ada@crunchyfit.example") == [
        "ada@crunchyfit.example",
        "analysts",
    ]
    assert g.genie_ops.shared[sid] == {"analysts", "ada@crunchyfit.example"}
    got = genie.summary(g)
    assert got["shared_with"] == ["ada@crunchyfit.example", "analysts"] and not got["share_pending"]
    (asked,) = g.store.select("gaia_audit_log", {"action": "genie_share"})  # who asked, and for whom
    assert asked["actor"] == ENGINEER.name and "ada@crunchyfit.example" in json.dumps(asked, default=str)
    done = g.store.select("gaia_audit_log", {"action": "platform:genie_share", "outcome": "done"})
    assert len(done) == 2  # one write to Databricks per name
    # Sharing changes who can ask, not what the space says: nothing is written again, nobody is added twice,
    # and nothing is lost when the space is next written.
    assert not genie.sync(g).any()
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    assert genie.sync(g).wrote == "updated"
    assert genie.summary(g)["shared_with"] == ["ada@crunchyfit.example", "analysts"]


def test_the_app_only_asks_and_the_publish_job_does_the_share(g) -> None:
    _approved_basics(g)
    genie.sync(g)
    assert genie.share(g, ["analysts"], actor=ENGINEER.name) == ["analysts"]
    assert not g.genie_ops.shared  # the app has no rights on the space: nothing is done yet
    got = genie.summary(g)
    assert got["shared_with"] == ["analysts"] and got["share_pending"] == ["analysts"]
    stats = job_genie(g)
    assert stats and stats["shared"] == 1 and g.genie_ops.shared[genie.state(g)["space_id"]] == {"analysts"}
    assert not genie.summary(g)["share_pending"] and job_genie(g) is None


def test_an_engineer_for_some_tables_only_cannot_share_the_space_for_every_schema(g) -> None:
    """The main space describes every schema: a role given for one schema doesn't share the others' names."""
    from gaia.services.access import PermissionDenied
    from gaia.ui.model import AppModel

    _approved_basics(g)
    genie.sync(g)
    some = Actor(name="sales-engineers@crunchyfit.example")
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": some.name,
                "principal_type": "user",
                "role": "engineer",
                "scope_pattern": "gaia_demo.erp.*",
                "created_by": "test",
                "created_at": items.now(),
            }
        ],
    )
    m = AppModel(g, some)
    assert m.can_run_jobs() and not m.can_share_genie()
    with pytest.raises(PermissionDenied):
        m.genie_share("users")
    assert genie.asked(g) == []


def test_a_space_whose_first_share_is_refused_is_kept_and_not_made_twice(g) -> None:
    _approved_basics(g)
    g.cfg.genie.share_with, g.genie_ops.unknown = ["ghosts"], {"ghosts"}
    genie.sync(g)
    row = genie.state(g)
    assert row["space_id"] and "ghosts" in row["error"] and len(g.genie_ops.spaces) == 1
    g.genie_ops.unknown = set()
    assert genie.again(g, actor=ENGINEER.name)
    genie.sync(g)
    after = genie.state(g)
    assert after["space_id"] == row["space_id"] and not after["error"] and len(g.genie_ops.spaces) == 1
    assert g.genie_ops.shared[row["space_id"]] == {"ghosts"}


def test_a_share_nobody_is_on_record_for_is_not_kept(g, monkeypatch) -> None:
    """The publish job shares with whatever names are kept, so a name is never kept without its audit row."""
    from gaia.services import items

    _approved_basics(g)
    genie.sync(g)

    def no_audit(*_a: object, **_k: object) -> None:
        raise RuntimeError("audit log unreachable")

    monkeypatch.setattr(items, "audit", no_audit)
    with pytest.raises(RuntimeError):
        genie.share(g, ["analysts"], actor=ENGINEER.name)
    assert genie.asked(g) == [] and job_genie(g) is None and not g.genie_ops.shared


def test_a_name_databricks_does_not_have_is_tried_once_and_said(g) -> None:
    from gaia.ui.model import AppModel

    _approved_basics(g)
    genie.sync(g)
    g.genie_ops.unknown = {"analysts-typo"}
    AppModel(g, ENGINEER).genie_share("analysts-typo, finance")
    got = genie.summary(g)
    assert got["shared_with"] == ["finance"] and not got["share_pending"]
    assert got["share_error"] == (
        "Gaia couldn't share with analysts-typo: Databricks has no group or person by that name."
    )
    genie.sync(g)
    genie.sync(g)
    failed = g.store.select("gaia_audit_log", {"action": "platform:genie_share", "outcome": "failed"})
    assert len(failed) == 1  # not every fifteen minutes
    AppModel(g, ENGINEER).genie_share("analysts")  # the next share clears what was said
    assert genie.summary(g)["share_error"] is None
    for bad in ("a`b", "not an@email", "0f8fad5b-d9cb-469f-a165-70867728950e"):
        with pytest.raises(ValueError):
            genie.share_name(bad)


def test_sharing_reaches_every_schema_space_and_the_ones_made_later(g) -> None:
    from gaia.ui.model import AppModel

    for asset in (MBR, CUST):
        _approve(g, "gaia_table_descriptions", asset_id=asset)
    g.cfg.genie.max_tables, g.cfg.genie.share_with = 1, ["everyone"]
    genie.sync(g)  # the one for everything, crm and erp
    AppModel(g, ENGINEER).genie_share("finance")
    assert len(g.genie_ops.shared) == 3
    assert all(v == {"everyone", "finance"} for v in g.genie_ops.shared.values())
    _certify(g, "Revenue", REVENUE_SQL, TXN)
    genie.sync(g)  # pos gets a space now
    pos = genie.state(g, "schema:gaia_demo.pos")["space_id"]
    assert g.genie_ops.shared[pos] == {"everyone", "finance"}


def test_switched_off_it_does_nothing(g) -> None:
    from gaia.ui.model import AppModel

    g.cfg.genie.enabled = False
    _approved_basics(g)
    assert not genie.sync(g).any() and g.genie_ops.spaces == {}
    assert AppModel(g, ENGINEER).genie_space() is None


def test_kpi_tables_come_first_when_there_are_more_tables_than_fit(g) -> None:
    for asset in (MBR, CUST, LOC):
        _approve(g, "gaia_table_descriptions", asset_id=asset)
    _certify(g, "Revenue", REVENUE_SQL, TXN)
    g.cfg.genie.max_tables = 2
    built = genie.build(g)
    assert built and TXN in built.tables and len(built.tables) == 2 and built.left_out == 2


def _four_tables_two_fit(g: Any) -> None:
    for asset in (MBR, CUST, LOC):
        _approve(g, "gaia_table_descriptions", asset_id=asset)
    _certify(g, "Revenue", REVENUE_SQL, TXN, [{"name": "store", "expr": "LOC_NO"}])
    g.cfg.genie.max_tables = 2


def test_more_tables_than_one_space_holds_gives_each_schema_its_own(g) -> None:
    _four_tables_two_fit(g)
    stats = genie.sync(g)
    assert stats.wrote == "created" and stats.spaces == 4
    by_title = {v["title"]: v for v in g.genie_ops.spaces.values()}
    assert set(by_title) == {
        "Gaia: approved data",
        "Gaia: approved data: gaia_demo.crm",
        "Gaia: approved data: gaia_demo.erp",
        "Gaia: approved data: gaia_demo.pos",
    }

    def tables(title: str) -> set[str]:
        return {t["identifier"] for t in by_title[title]["space"]["data_sources"]["tables"]}

    assert TXN in tables("Gaia: approved data") and len(tables("Gaia: approved data")) == 2
    assert tables("Gaia: approved data: gaia_demo.erp") == {CUST, LOC}  # nothing approved is out of reach
    assert tables("Gaia: approved data: gaia_demo.crm") == {MBR}
    # A KPI goes with its table, and a rule or relationship only where both ends are in the space.
    pos = by_title["Gaia: approved data: gaia_demo.pos"]["space"]
    assert "Revenue" in json.dumps(pos["instructions"]) and "benchmarks" in pos
    assert "instructions" not in by_title["Gaia: approved data: gaia_demo.crm"]["space"]

    got = genie.summary(g)
    assert got["left_out"] == 2 and [a["schema"] for a in got["areas"]] == [
        "gaia_demo.crm",
        "gaia_demo.erp",
        "gaia_demo.pos",
    ]
    assert all(a["url"] and a["left_out"] == 0 for a in got["areas"])
    # Only the space for everything is scored: each question is an answer Genie is asked for.
    assert set(g.genie_ops.runs.values()) == {genie.state(g)["space_id"]}
    assert not genie.sync(g).spaces  # nothing changed, so nothing is written again
    rows = g.store.select("gaia_audit_log", {"action": "platform:genie_create", "outcome": "done"})
    assert {r["entity_id"] for r in rows} == {
        "main",
        *(f"schema:gaia_demo.{x}" for x in ("crm", "erp", "pos")),
    }


def test_one_space_while_everything_fits_or_when_settings_say_one_only(g) -> None:
    _four_tables_two_fit(g)
    g.cfg.genie.per_schema = "never"
    assert genie.sync(g).spaces == 1 and genie.summary(g)["left_out"] == 2 and not genie.summary(g)["areas"]
    g.cfg.genie.per_schema, g.cfg.genie.max_tables = "auto", 25
    assert genie.sync(g).spaces == 1 and len(g.genie_ops.spaces) == 1  # it fits: the one space, rewritten
    assert genie.summary(g)["left_out"] == 0
    g.cfg.genie.per_schema = "always"
    assert genie.sync(g).spaces == 3 and len(genie.summary(g)["areas"]) == 3


def test_a_schema_space_stays_up_to_date_once_it_exists(g) -> None:
    _four_tables_two_fit(g)
    genie.sync(g)
    g.cfg.genie.max_tables = 25  # everything fits again: the schemas' spaces are people's saved links by now
    _approve(g, "gaia_column_meanings", asset_id=MBR)
    genie.sync(g)
    crm = next(v for v in g.genie_ops.spaces.values() if v["title"].endswith("gaia_demo.crm"))
    assert "column_configs" in crm["space"]["data_sources"]["tables"][0] and len(g.genie_ops.spaces) == 4


def test_a_deleted_schema_space_is_left_alone_and_the_rest_carry_on(g) -> None:
    from gaia.ui.model import AppModel

    _four_tables_two_fit(g)
    genie.sync(g)
    erp = genie.state(g, "schema:gaia_demo.erp")
    g.genie_ops.trashed.add(erp["space_id"])
    _approve(g, "gaia_column_meanings", asset_id=CUST)
    assert genie.sync(g).spaces == 1  # the main space takes the change; the deleted one isn't remade
    area = next(a for a in genie.summary(g)["areas"] if a["schema"] == "gaia_demo.erp")
    assert area["removed"] and not area["url"] and genie.summary(g)["url"]
    assert AppModel(g, ENGINEER).genie_again() is True
    assert genie.sync(g).spaces == 1 and genie.state(g, "schema:gaia_demo.erp")["url"]


def test_before_the_update_that_adds_schema_spaces_there_is_only_the_one(g, monkeypatch) -> None:
    _four_tables_two_fit(g)
    monkeypatch.setattr(genie, "areas_ready", lambda g: False)
    assert genie.sync(g).spaces == 1 and len(g.genie_ops.spaces) == 1


def test_a_table_out_of_scope_or_a_retired_kpi_leaves_the_space(g) -> None:
    _approved_basics(g)
    kid = _certify(g, "Revenue", REVENUE_SQL, TXN)
    genie.sync(g)
    g.store.update("gaia_kpis", {"status": "retired"}, {"kpi_id": kid})
    g.store.update("gaia_assets", {"in_scope": False}, {"asset_id": CUST})
    assert genie.sync(g).wrote == "updated"
    space = _space(g)["space"]
    assert {t["identifier"] for t in space["data_sources"]["tables"]} == {MBR}
    assert "benchmarks" not in space and "join_specs" not in space.get("instructions", {})


# -- In the app ---------------------------------------------------------------------------------------------
def _publish_screen() -> None:
    from gaia.ui import screens, steps

    steps.meanings_publish(screens._model())


def _home_screen() -> None:
    from gaia.ui import screens

    screens.home()


def _app(g: Any, monkeypatch: Any, who: Actor = ENGINEER, screen: Any = _publish_screen) -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get() -> Any:
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(screen, default_timeout=180)
    at.session_state["act_as"] = who.name
    at.run()
    assert not at.exception, at.exception
    return at


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in at.markdown)


def test_the_publish_step_shows_the_space_and_how_genie_did(g, monkeypatch) -> None:
    from gaia.ui.model import AppModel

    first = _app(g, monkeypatch)  # before there is a space it says what it waits for, with nothing to press
    assert "Ask in Genie" in _words(first) and "a Genie space built from approved work" in _words(first)
    assert not first.get("link_button") and AppModel(g, ENGINEER).genie_space() == {"pending": True}
    _approved_basics(g)
    _certify(g, "Revenue", REVENUE_SQL, TXN, [{"name": "store", "expr": "LOC_NO"}])
    g.genie_ops.wrong = {"What is Revenue by store?"}
    genie.sync(g)
    genie.sync(g)
    at = _app(g, monkeypatch)
    words = _words(at)
    assert "Ask in Genie" in words
    assert "The Genie space covers 3 approved tables and 1 official KPI." in words
    assert "Genie was tested with 2 questions about the official KPIs: 1 answered correctly" in words
    assert "What is Revenue by store?" in words
    (link,) = [b for b in at.get("link_button") if b.proto.label == "Open in Genie"]
    assert link.proto.url == genie.state(g)["url"]


def test_home_links_to_the_space_once_there_is_one(g, monkeypatch) -> None:
    def asks(at: Any) -> list[str]:
        return [b.proto.url for b in at.get("link_button") if b.proto.label == "Ask in Genie"]

    assert asks(_app(g, monkeypatch, screen=_home_screen)) == []  # nothing to open yet
    _approved_basics(g)
    genie.sync(g)
    for who in (ENGINEER, STEWARD):
        assert asks(_app(g, monkeypatch, who, screen=_home_screen)) == [genie.state(g)["url"]]
    g.genie_ops.trashed.add(genie.state(g)["space_id"])
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    genie.sync(g)
    assert asks(_app(g, monkeypatch, screen=_home_screen)) == []  # deleted in Databricks: no dead link


def test_the_box_says_what_was_left_out_and_lists_each_schema_space(g, monkeypatch) -> None:
    _four_tables_two_fit(g)
    g.cfg.genie.per_schema = "never"
    genie.sync(g)
    words = _words(_app(g, monkeypatch))
    assert "2 more approved tables didn't fit in this space." in words and "One space per schema" not in words
    assert "Tables used by official KPIs come first, then those with the best descriptions." in words
    g.cfg.genie.per_schema = "auto"
    genie.sync(g)
    words = _words(_app(g, monkeypatch))
    assert "Each schema's own space has them." in words and "One space per schema:" in words
    for schema in ("crm", "erp", "pos"):
        url = genie.state(g, f"schema:gaia_demo.{schema}")["url"]
        assert f'<a href="{url}"' in words and f">gaia_demo.{schema}</a>" in words
    assert "2 tables" in words and "1 table<" in words.replace("1 table\n", "1 table<")


def test_the_box_has_a_share_button_that_says_it_gives_no_access_to_data(g, monkeypatch) -> None:
    _approved_basics(g)
    genie.sync(g)
    at = _app(g, monkeypatch)
    words = _words(at)
    assert "Not shared yet." in words and "Sharing here gives no access to data." in words
    assert genie.state(g)["url"] in [c.value for c in at.code]  # the link to send
    at.text_input(key="genie_share_who").set_value("analysts").run()
    at.button(key="genie_share").click().run()
    assert not at.exception, at.exception
    assert g.genie_ops.shared[genie.state(g)["space_id"]] == {"analysts"}
    assert "Shared with analysts." in _words(_app(g, monkeypatch))
    owner = _app(g, monkeypatch, STEWARD)  # reads who can ask; adding is for engineers and admins
    assert "An engineer or admin can add people." in _words(owner)
    assert not [b for b in owner.button if b.key == "genie_share"]


def test_a_deleted_space_offers_to_make_it_again(g, monkeypatch) -> None:
    _approved_basics(g)
    genie.sync(g)
    g.genie_ops.trashed.add(genie.state(g)["space_id"])
    _approve(g, "gaia_table_descriptions", asset_id=LOC)
    genie.sync(g)
    at = _app(g, monkeypatch)
    assert "The Genie space was deleted in Databricks and is no longer updated." in _words(at)
    next(b for b in at.button if b.key == "genie_again").click().run()
    assert not at.exception, at.exception
    assert genie.state(g) is None and genie.sync(g).wrote == "created"
