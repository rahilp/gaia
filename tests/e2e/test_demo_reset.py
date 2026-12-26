"""Starting the demo over from the app (D-195): it clears GAIA's work and what GAIA made, and it can't run on
anything but the demo. The workspace is a fake that keeps real lists of what exists; GAIA's own tables are real."""

from __future__ import annotations

import inspect
import re
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from gaia.demo import reset
from gaia.demo.load import CONFIRM_LOAD, MARKER, DemoRefused, load
from gaia.domain import Actor, audit_context, load_config
from gaia.domain.pipelines import DeployedRef
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_setup, run_job
from gaia.services import items
from gaia.services.platform_writes import platform_write
from gaia.ui.model import AppModel

ROOT = Path(__file__).resolve().parents[2]
ADMIN = "gaia-admin@insightglobal.example"
SPACE_WORDS = "Written by Gaia from approved work: 3 tables."


class Workspace:
    """The SQL side of a Databricks workspace, as far as the reset uses it."""

    def __init__(self) -> None:
        self.comments = {"gaia_demo": MARKER, "main": "the customer's catalog"}
        self.objects: dict[str, str] = {f"gaia_demo.{t}": "MANAGED" for t in reset.DEMO_TABLES}
        self.properties = {"gaia.env": "dev"}
        self.needs: dict[str, str] = {}  # table -> the table whose foreign key points at it
        self.statements: list[str] = []
        self.break_on: str | None = None
        self.store: Any = None

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.statements.append(sql)
        if self.break_on and self.break_on in sql:
            raise RuntimeError("the warehouse stopped")
        if sql.startswith("SHOW CATALOGS LIKE"):
            name = sql.split("'")[1]
            return [{"catalog": name}] if name in self.comments else []
        if sql.startswith("DESCRIBE CATALOG"):
            return [{"v": self.comments[sql.split("`")[1]]}]
        if sql.startswith("DESCRIBE SCHEMA"):
            return [{"v": "(" + ", ".join(f"({k},{v})" for k, v in self.properties.items()) + ")"}]
        if sql.startswith("ALTER SCHEMA"):
            k, v = re.findall(r"'([^']*)'", sql)
            self.properties[k] = v
            return []
        if "information_schema.volumes" in sql:
            return []
        if "information_schema.schemata" in sql:
            return [{"schema_name": s} for s in {n.split(".")[1] for n in self.objects}]
        if "information_schema.tables" in sql:
            if "`gaia_demo`" in sql:
                return [
                    {"table_schema": n.split(".")[1], "table_name": n.split(".")[2], "table_type": k}
                    for n, k in self.objects.items()
                ]
            rows = self.store._conn.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite%'"
            )
            return [
                {
                    "table_schema": "gaia",
                    "table_name": r[0],
                    "table_type": "VIEW" if r[1] == "view" else "MANAGED",
                }
                for r in rows
            ]
        if m := re.match(r"DROP (?:TABLE|VIEW|MATERIALIZED VIEW) IF EXISTS (.*)", sql):
            name = m.group(1).replace("`", "")
            if self.needs.get(name) in self.objects:
                raise RuntimeError(f"{name} is referenced by a foreign key")
            self.objects.pop(name, None)
            return []
        raise AssertionError(f"the reset ran SQL this test doesn't know: {sql}")

    def execute(self, sql: str, params: Any = None) -> int:
        self.query(sql)
        return -1

    def drops(self) -> list[str]:
        return [s for s in self.statements if s.startswith("DROP")]


class LoadTarget:
    def __init__(self, ws: Workspace) -> None:
        self.ws = ws

    def sql(self, statement: str) -> list[dict[str, Any]]:
        if statement.startswith(("SHOW CATALOGS", "DESCRIBE CATALOG")):
            return self.ws.query(statement)
        if m := re.match(r"CREATE (?:OR REPLACE )?TABLE (\S+)", statement):
            self.ws.objects[m.group(1).replace("`", "")] = "MANAGED"
        return []

    def write_table(self, full_name: str, table: Any) -> None:
        self.ws.objects[full_name] = "MANAGED"

    def write_file(self, path: str, text: str) -> None:
        pass


class Pipelines:
    def __init__(self) -> None:
        self.there = {"p-1"}

    def remove(self, ref: DeployedRef, catalog: str) -> str:
        if ref.platform_id not in self.there:
            return "gone"
        self.there.discard(ref.platform_id)
        return "removed"


class Demo:
    """One install on the demo: what the app and the job each build."""

    def __init__(self, cfg: Any, data: Path, state: Path) -> None:
        self.cfg, self.data, self.state = cfg, data, state
        self.ws, self.pipes = Workspace(), Pipelines()
        self.genie: Any = None
        self.jobs = {"1": "gaia-core-discover", "2": reset.JOB}
        self.running = {"gaia-core-discover": 1}
        self.g = self.connect(self.build())

    def build(self) -> Any:
        g = build_local(self.cfg, self.data, self.state)
        self.genie = self.genie or g.genie_ops
        return g

    def connect(self, g: Any) -> Any:
        """Make a local GAIA answer as one on Databricks."""
        g.cfg = g.cfg.model_copy(update={"adapter": "databricks"})
        g.extras.update(runner=self.ws, file_cfg=self.cfg.model_copy(update={"adapter": "databricks"}))
        g.genie_ops, g.pipeline_ops, self.ws.store = self.genie, self.pipes, g.store
        real = type(g.store).execute_script

        def script(sql: str) -> None:
            real(g.store, re.sub(r"`local`\.`gaia`\.", "", sql) if sql.startswith("DROP") else sql)

        g.store.execute_script = script

        def cancel(name: str) -> int | None:
            return self.running.pop(name, 0)

        g.runtime.gaia_jobs = lambda: dict(self.jobs)
        g.runtime.cancel_job = cancel
        return g

    def app(self, who: str = ADMIN) -> AppModel:
        return AppModel(self.g, Actor(name=who))

    def request(self) -> dict[str, str]:
        self.app().reset_demo("reset demo", "a new audience")
        return self.g.runtime.lineage[-1]

    def run(self, asked: dict[str, str] | None, platform_run_id: str | None = None) -> Any:
        """The job, as ``demo_reset`` runs it."""
        ctx = audit_context.AuditContext(
            channel="job",
            principal="deployer@insightglobal.example",
            requested_by=(asked or {}).get("requested_by"),
            correlation_id=(asked or {}).get("correlation_id"),
            platform_run_id=platform_run_id,
        )

        def body(rid: str) -> Any:
            return reset.run(
                self.g, rid, target=LoadTarget(self.ws), rebuild=self.rebuild, as_of=date(2026, 12, 17)
            )

        with audit_context.bind(ctx):
            return run_job(self.g, "demo", reset.JOB, body)

    def rebuild(self) -> Any:
        return self.connect(self.build())


@pytest.fixture(scope="module")
def installed(demo_data, tmp_path_factory) -> Path:
    """GAIA set up over the demo, once; each test works on its own copy."""
    state = tmp_path_factory.mktemp("installed") / "state.db"
    g = build_local(load_config(ROOT / "demo" / "gaia.local.yaml"), demo_data, state)
    for m in ("core", "quality", "mapping", "pipelines"):
        job_setup(g, m)
    job_discover(g)
    g.store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return state


@pytest.fixture()
def demo(cfg, demo_data, installed, tmp_path, monkeypatch) -> Demo:
    monkeypatch.setattr(reset.time, "sleep", lambda _s: None)
    shutil.copy(installed, tmp_path / "state.db")
    d = Demo(cfg, demo_data, tmp_path / "state.db")
    _use(d)
    return d


def _write(d: Demo, name: str, *, exists: bool, op: str = "write_target", kind: str = "table") -> None:
    with platform_write(
        d.g.store, actor="gaia", entity_type="mapping", entity_id=name, op=op,
        target={"object": name, "kind": kind}, before={"exists": exists},
    ):  # fmt: skip
        d.ws.objects.setdefault(name, "MANAGED")


def _use(d: Demo) -> None:
    """Work GAIA did on the demo, and things it didn't make."""
    _write(d, "gaia_demo.curated.member", exists=False)
    d.ws.objects["gaia_demo.curated.already_there"] = "MANAGED"
    _write(d, "gaia_demo.curated.already_there", exists=True)
    d.ws.objects["gaia_demo.scratch.someones_notes"] = "MANAGED"
    d.ws.objects["main.sales.orders"] = "MANAGED"
    d.ws.needs["gaia_demo.crm.mbr_mstr"] = "gaia_demo.crm.mbr_addr"
    for n, words in ((1, SPACE_WORDS), (3, SPACE_WORDS), (2, "Someone else's space")):
        sid = d.genie.create(title=f"Space {n}", description=words, space={})
        d.g.store.insert(
            "gaia_genie_spaces",
            [
                items.existing(
                    d.g.store,
                    "gaia_genie_spaces",
                    {"space_key": f"s{n}", "space_id": sid, "title": f"Space {n}"},
                )
            ],
        )
    for title, table in (("Unrecorded", "gaia_demo.crm.mbr_mstr"), ("Another install", "main.sales.orders")):
        reads = {"data_sources": {"tables": [{"identifier": table}]}}
        d.genie.create(title=title, description=SPACE_WORDS, space=reads)
    AppModel(d.g, Actor(name=ADMIN)).save_settings("review", {"high_confidence": 0.93}, note="mine")


# ---- a whole reset ---------------------------------------------------------------------------------


def test_a_reset_leaves_fresh_demo_data_and_a_new_gaia(demo: Demo) -> None:
    before = len(demo.g.store.select("gaia_audit_log"))
    asked = demo.request()
    res = demo.run(asked)
    left = set(demo.ws.objects)
    assert left == {f"gaia_demo.{t}" for t in reset.DEMO_TABLES} | {
        "gaia_demo.curated.already_there",
        "gaia_demo.scratch.someones_notes",
        "main.sales.orders",
    }
    assert "gaia_demo.curated.member" in res.dropped and "gaia_demo.crm.mbr_mstr" in res.dropped
    assert {
        "gaia_demo.scratch.someones_notes",
        "Genie space Space 2",
        "Genie space Another install",
    } <= set(res.left_alone)
    assert sorted(res.genie_spaces) == ["Space 1", "Space 3", "Unrecorded"] and len(demo.genie.trashed) == 3
    assert not any("main" in s for s in demo.ws.drops())
    assert demo.running == {}  # the other job was stopped first

    store = demo.g.store
    assert store.select("gaia_assets") == [] and store.select("gaia_settings") == []
    assert {"core", "quality", "mapping", "pipelines"} == set(items.installed_modules(store))
    log = store.select("gaia_audit_log", order_by="event_at")
    assert log[0]["action"] == "platform:demo_reset" and log[0]["actor"] == ADMIN
    row = next(r for r in log if r["action"] == "demo_reset")
    told = items.loads(row["after_json"], {})
    assert told["requested_by"] == ADMIN and told["old_audit_rows"] >= before
    run = store.select("gaia_runs", {"job": reset.JOB})
    assert [r["status"] for r in run] == ["succeeded"]
    assert demo.ws.properties["gaia.reset"] == "done" and reset.unfinished(demo.g) is None

    demo.g = demo.rebuild()
    state = demo.app().demo_reset()
    assert state["run"] is None and state["last"]["requested_by"] == ADMIN

    drops = len(demo.ws.drops())
    with pytest.raises(DemoRefused, match="No admin asked"):  # the same request can't be used twice
        demo.run(asked)
    assert len(demo.ws.drops()) == drops


class SystemTables:
    """Databricks' own list of job runs, on top of the workspace the reset ran in."""

    def __init__(self, ws: Workspace, runs: list[dict[str, Any]]) -> None:
        self.ws, self.runs = ws, runs

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "system.access.audit" in sql:
            return self.runs if "service_name = 'jobs'" in sql else []
        return self.ws.query(sql, params)


def test_the_nightly_check_after_a_reset_reports_only_what_ran_afterwards(demo: Demo) -> None:
    """D-223, from the live workspace: the night after a reset the audit check failed with 39 problems, one for
    every run Databricks still lists from before the reset and one for a job that failed while it ran."""
    from gaia.services import platform_audit

    demo.run(demo.request(), platform_run_id="900")
    g = demo.rebuild()
    log = g.store.select("gaia_audit_log", order_by="event_at")
    asked_at = datetime.fromisoformat(log[0]["event_at"])
    closed_at = datetime.fromisoformat(next(r["event_at"] for r in log if r["action"] == reset.CLOSED))
    assert asked_at < closed_at
    runs = [
        ("500", "1", "runSucceeded", asked_at - timedelta(hours=5)),  # before the reset, its record cleared
        ("501", "1", "runFailed", asked_at + (closed_at - asked_at) / 2),  # the job the reset stopped
        ("900", "2", "runSucceeded", closed_at + timedelta(seconds=1)),  # the reset itself
        ("951", "1", "runSucceeded", closed_at + timedelta(minutes=10)),  # afterwards, and Gaia has no record
    ]
    listed = [{"run_id": r, "job_id": j, "action": a, "at": t} for r, j, a, t in runs]
    g.extras["runner"] = SystemTables(demo.ws, listed)
    night = closed_at + timedelta(hours=12)
    with audit_context.bind(channel="job"):
        res = platform_audit.check(g, now=night)
        assert [f.subject for f in res.findings] == ["gaia-core-discover:951"]
        (note,) = res.notices
        assert note.kind == "platform_runs_before_records" and "2 runs (gaia-core-discover)" in note.detail
        assert "The demo was started over then" in note.detail

        # the same records on an install that isn't marked dev: the reset doesn't count, the gap is reported
        demo.ws.properties.pop("gaia.env")
        res = platform_audit.check(g, now=night)
        assert [f.subject for f in res.findings] == ["gaia-core-discover:501", "gaia-core-discover:951"]


# ---- never on anything else ------------------------------------------------------------------------


def _unmarked(d: Demo) -> None:
    d.ws.comments["gaia_demo"] = "our own data"


def _not_dev(d: Demo) -> None:
    d.ws.properties.clear()


def _scope(d: Demo) -> None:
    d.g.cfg = d.g.cfg.model_copy(
        update={"scope": d.g.cfg.scope.model_copy(update={"include": ["gaia_demo.crm.*", "main.sales.*"]})}
    )


def _file_scope(d: Demo) -> None:
    scope = d.cfg.scope.model_copy(update={"include": ["main.*"]})
    d.g.extras["file_cfg"] = d.cfg.model_copy(update={"scope": scope})


def _everything(d: Demo) -> None:
    d.g.cfg = d.g.cfg.model_copy(update={"scope": d.g.cfg.scope.model_copy(update={"include": []})})


def _read_elsewhere(d: Demo) -> None:
    row = d.g.store.select("gaia_assets", limit=1)[0]
    d.g.store.insert("gaia_assets", [{**row, "asset_id": "main.sales.orders", "in_scope": False}])


def _wrote_elsewhere(d: Demo) -> None:
    _write(d, "main.sales.gaia_output", exists=False)


def _strange_table(d: Demo) -> None:
    row = d.g.store.select("gaia_assets", limit=1)[0]
    d.g.store.insert("gaia_assets", [{**row, "asset_id": "gaia_demo.crm.real_customers", "in_scope": True}])


def _hold(d: Demo) -> None:
    d.app().save_settings("audit", {"legal_hold": True}, note="a dispute")


def _audit_elsewhere(d: Demo) -> None:
    d.g.cfg = d.g.cfg.model_copy(
        update={"audit": d.g.cfg.audit.model_copy(update={"audit_schema": "main.evidence"})}
    )


def _target_elsewhere(d: Demo) -> None:
    d.g.cfg = d.g.cfg.model_copy(
        update={"mapping": d.g.cfg.mapping.model_copy(update={"target_schema": "main.curated"})}
    )


def _unreadable(d: Demo) -> None:
    d.ws.break_on = "DESCRIBE CATALOG"


REFUSALS = [
    (_unmarked, "isn't the Gaia demo data"),
    (_not_dev, "aren't marked as a demo install"),
    (_scope, "tables outside the demo"),
    (_file_scope, "tables outside the demo"),
    (_everything, "tables outside the demo"),
    (_read_elsewhere, "main.sales.orders"),
    (_wrote_elsewhere, "main.sales.gaia_output"),
    (_strange_table, "gaia_demo.crm.real_customers"),
    (_hold, "legal hold"),
    (_audit_elsewhere, "audit log is also kept outside"),
    (_target_elsewhere, "main.curated"),
    (_unreadable, "couldn't check that this is the demo"),
]


@pytest.mark.parametrize(("change", "says"), REFUSALS, ids=[f.__name__ for f, _ in REFUSALS])
def test_nothing_is_deleted_unless_it_is_all_the_demo(demo: Demo, change: Any, says: str) -> None:
    asked = demo.request()  # asked while all was well: the job must find out by itself
    change(demo)
    objects, rows = dict(demo.ws.objects), len(demo.g.store.select("gaia_assets"))
    with pytest.raises(DemoRefused, match=re.escape(reset._plain(says))):
        demo.run(asked)
    assert demo.ws.objects == objects and demo.ws.drops() == [] and demo.genie.trashed == set()
    assert len(demo.g.store.select("gaia_assets")) == rows and demo.running  # no job was stopped either

    state = demo.app().demo_reset()
    assert any(says in p for p in state["problems"])
    assert state["run"]["state"] == "failed" and reset._plain(says) in state["run"]["detail"]
    started = len(demo.g.runtime.triggered)
    with pytest.raises(ValueError, match="can't be reset"):
        demo.app().reset_demo("reset demo")
    assert len(demo.g.runtime.triggered) == started


def test_only_an_admins_own_recent_request_starts_it(demo: Demo) -> None:
    asked = demo.request()
    for bad in (
        None,
        {**asked, "requested_by": "eng@crunchyfit.example"},
        {**asked, "correlation_id": "made-up"},
    ):
        with pytest.raises(DemoRefused, match="No admin asked"):
            demo.run(bad)
    assert demo.ws.drops() == []


def test_an_old_request_does_not_count(demo: Demo, monkeypatch) -> None:
    asked = demo.request()
    monkeypatch.setattr(reset, "REQUEST_VALID", timedelta(seconds=-1))
    with pytest.raises(DemoRefused, match="No admin asked"):
        demo.run(asked)


def test_only_admins_who_type_the_words(demo: Demo) -> None:
    before = len(demo.g.runtime.triggered)
    for who in ("priya.shah@crunchyfit.example", "nobody@crunchyfit.example"):
        with pytest.raises(PermissionError):
            demo.app(who).reset_demo("reset demo")
        with pytest.raises(PermissionError):
            demo.app(who).demo_reset()
    for typed in ("", "reset", "yes"):
        with pytest.raises(ValueError, match="Type"):
            demo.app().reset_demo(typed)
    assert len(demo.g.runtime.triggered) == before


def test_a_job_it_cannot_tell_apart_stops_the_reset(demo: Demo) -> None:
    demo.g.runtime.cancel_job = lambda name: None
    with pytest.raises(RuntimeError, match="which gaia-core-discover job"):
        demo.run(demo.request())
    assert demo.ws.drops() == []


def test_mask_functions_go_with_their_tables_only(demo: Demo) -> None:
    ran: list[str] = []
    rows = [
        ("main.sales.orders", "gaia_demo.policies.gaia_mask_orders_6"),  # the demo can't tell if it's in use
        ("gaia_demo.crm.mbr_mstr", "gaia_demo.policies.gaia_mask_mbr_1"),
        ("gaia_demo.curated.already_there", "gaia_demo.policies.gaia_mask_there_2"),
        (
            "gaia_demo.curated.went_last_time",
            "gaia_demo.policies.gaia_mask_went_5",
        ),  # an earlier try dropped it
        ("gaia_demo.crm.mbr_mstr", "gaia_demo.policies.someones_mask"),
        ("gaia_demo.crm.mbr_mstr", "main.policies.gaia_mask_mbr_3"),
        ("gaia_demo.crm.mbr_mstr", "gaia_demo.governance.gaia_mask_mbr_4"),  # drafted: no such schema yet
    ]

    def execute(sql: str) -> None:
        if "`governance`" in sql:  # IF EXISTS covers the function, not its schema
            raise RuntimeError("[SCHEMA_NOT_FOUND] The schema `gaia_demo`.`governance` cannot be found.")
        ran.append(sql)

    def query(sql: str) -> list[dict[str, str]]:
        if "schemata" in sql:
            return [{"schema_name": "policies"}]
        return [{"table_schema": "curated", "table_name": "already_there", "table_type": "MANAGED"}]

    g = SimpleNamespace(
        store=SimpleNamespace(
            table_exists=lambda t: True,
            select=lambda t, w=None, **kw: [
                {"asset_id": a, "params_json": items.dumps({"function": f})} for a, f in rows
            ],
        ),
        extras={
            "runner": SimpleNamespace(execute=execute, query=query),
        },
    )
    res = reset.ResetResult()
    reset.drop_functions(g, res, "gaia_demo")  # type: ignore[arg-type]
    assert ran == [
        "DROP FUNCTION IF EXISTS `gaia_demo`.`policies`.`gaia_mask_mbr_1`",
        "DROP FUNCTION IF EXISTS `gaia_demo`.`policies`.`gaia_mask_went_5`",
    ]
    assert res.left_alone == [
        "function gaia_demo.policies.gaia_mask_orders_6",
        "function gaia_demo.policies.gaia_mask_there_2",
    ]


# ---- stopping halfway ------------------------------------------------------------------------------


def test_a_reset_that_stops_early_can_be_started_again(demo: Demo) -> None:
    demo.ws.break_on = "DROP TABLE IF EXISTS `gaia_demo`.`pos`"
    with pytest.raises(RuntimeError):
        demo.run(demo.request())
    assert demo.app().setup_done() and reset.unfinished(demo.g) is None
    assert demo.app().demo_reset()["run"]["state"] == "failed"
    demo.ws.break_on = None
    demo.run(demo.request())
    assert "gaia_demo.curated.member" not in demo.ws.objects
    assert {n.removeprefix("gaia_demo.") for n in demo.ws.objects} >= reset.DEMO_TABLES


def test_a_reset_that_stops_while_replacing_gaias_tables_is_continued(demo: Demo, monkeypatch) -> None:
    def stop() -> Any:
        raise RuntimeError("compute went away")

    asked = demo.request()
    with monkeypatch.context() as mp, pytest.raises(Exception):  # noqa: B017
        mp.setattr(demo, "rebuild", stop)
        demo.run(asked)
    demo.g = demo.rebuild()
    app = demo.app()
    assert not app.setup_done() and app.demo_reset_unfinished() is not None
    # setup must not run beside the reset: both make the same tables
    demo.g.runtime.last_run = lambda job: {"run_id": "9", "state": "running"}
    assert app.setup_state()["what"] == "reset" and app.setup_state()["state"] == "running"
    with pytest.raises(ValueError, match="being reset"):
        app.finish_setup()
    with pytest.raises(ValueError, match="still running"):
        app.continue_demo_reset()
    demo.g.runtime.last_run = lambda job: {"run_id": "9", "state": "failed", "detail": "compute went away"}
    assert app.setup_state()["state"] == "failed"
    # the app was open all along, and its store remembers the tables that are gone
    with monkeypatch.context() as mp:
        mp.setattr(demo.g.store, "table_exists", lambda name: True)
        assert not app.setup_done() and app.demo_reset_unfinished() is not None
    with pytest.raises(PermissionError):
        demo.app("priya.shah@crunchyfit.example").continue_demo_reset()
    assert app.continue_demo_reset()
    state = reset.unfinished(demo.g)
    assert state is not None and state.old_audit_rows > 0
    with audit_context.bind(
        audit_context.AuditContext(channel="job", principal="deployer@insightglobal.example")
    ):
        reset.resume(demo.g, state, rebuild=demo.rebuild, who=ADMIN)
    assert set(items.installed_modules(demo.g.store)) == set(state.modules)
    row = next(r for r in demo.g.store.select("gaia_audit_log") if r["action"] == "demo_reset")
    assert items.loads(row["after_json"], {})["old_audit_rows"] == state.old_audit_rows
    assert demo.app().demo_reset_unfinished() is None


# ---- lists that must stay in step ------------------------------------------------------------------


def test_the_list_of_demo_tables_is_what_the_loader_writes() -> None:
    ws = Workspace()
    ws.objects.clear()
    load(LoadTarget(ws), catalog="gaia_demo", confirm=CONFIRM_LOAD, as_of=date(2026, 12, 17))
    assert {n.removeprefix("gaia_demo.") for n in ws.objects} == reset.DEMO_TABLES


def test_the_words_that_mark_gaias_genie_spaces_are_the_ones_it_writes() -> None:
    from gaia.services import genie

    assert reset.GENIE_WORDS in inspect.getsource(genie)


def test_the_job_is_dev_only_unscheduled_and_in_no_install() -> None:
    dbx = ROOT / "platforms" / "databricks"
    doc = yaml.safe_load((dbx / "demo_reset" / "databricks.yml").read_text())
    assert set(doc["targets"]) == {"dev"} and doc["targets"]["dev"]["mode"] == "development"
    (job,) = doc["resources"]["jobs"].values()
    assert job["name"] == reset.JOB and "schedule" not in job and "trigger" not in job
    assert job["timeout_seconds"] == reset.TIMEOUT.total_seconds()  # the audit check counts on it (D-223)
    assert {"name": "confirm", "default": ""} in job["parameters"]
    assert {p["name"] for p in job["parameters"]} == {"confirm", "requested_by", "correlation_id"}
    for bundle in ("core", "quality", "mapping", "semantics", "pipelines", "governance"):
        assert "demo_reset" not in (dbx / bundle / "databricks.yml").read_text(), bundle


# ---- the adapters ----------------------------------------------------------------------------------


def test_genie_trashes_only_a_space_gaia_wrote() -> None:
    from gaia.adapters.databricks.genie import DatabricksGenieOps

    calls: list[str] = []

    def ops(got: Any) -> DatabricksGenieOps:
        def do(method: str, path: str, body: Any = None) -> Any:
            calls.append(f"{method} {path}")
            if isinstance(got, Exception):
                raise got
            return got

        return DatabricksGenieOps(SimpleNamespace(api_client=SimpleNamespace(do=do)), "wh")

    words = reset.GENIE_WORDS
    assert ops({"description": SPACE_WORDS}).trash("abc", written_by=words) == "trashed"
    assert calls.pop() == "DELETE /api/2.0/genie/spaces/abc"
    calls.clear()
    assert ops({"description": "Sales questions"}).trash("abc", written_by=words) == "not_ours"
    assert ops(RuntimeError("Space with id abc not found")).trash("abc", written_by=words) == "gone"
    assert not any(c.startswith("DELETE") for c in calls)
    with pytest.raises(RuntimeError):
        ops(RuntimeError("no permission")).trash("abc", written_by=words)


def test_genie_finds_every_space_gaia_wrote_on_every_page() -> None:
    from gaia.adapters.databricks.genie import DatabricksGenieOps

    ours = {"space_id": "a", "title": "A", "description": SPACE_WORDS}
    other = {"space_id": "b", "title": "B", "description": "Ask about sales"}
    sources = {
        "tables": [{"identifier": "gaia_demo.crm.mbr_mstr"}],
        "metric_views": [{"identifier": "gaia_demo.metrics.revenue"}],
    }

    def do(method: str, path: str, body: Any = None, query: Any = None) -> Any:
        if path == "/api/2.0/genie/spaces":
            return (
                {"spaces": [ours]} if query.get("page_token") else {"spaces": [other], "next_page_token": "2"}
            )
        assert path == "/api/2.0/genie/spaces/a"
        return {**ours, "serialized_space": items.dumps({"data_sources": sources})}

    got = DatabricksGenieOps(SimpleNamespace(api_client=SimpleNamespace(do=do)), "wh").find_written(
        reset.GENIE_WORDS
    )
    want = ["gaia_demo.crm.mbr_mstr", "gaia_demo.metrics.revenue"]
    assert got == [{"space_id": "a", "title": "A", "tables": want}]


@pytest.mark.parametrize(
    ("tag", "job_tag", "catalog", "root", "want"),
    [
        ("pl:x", "pl:x", "gaia_demo", "/Shared/gaia/x/dev", "removed"),
        ("pl:x", "pl:x", "gaia_demo", "/Users/someone/work", "removed"),  # but its folder stays
        ("other", "pl:x", "gaia_demo", "/Shared/gaia/x/dev", "not_ours"),
        ("pl:x", "other", "gaia_demo", "/Shared/gaia/x/dev", "not_ours"),
        ("pl:x", "pl:x", "main", "/Shared/gaia/x/dev", "not_ours"),
    ],
)
def test_pipelines_are_removed_only_with_gaias_tag_in_the_demo(
    tag: str, job_tag: str, catalog: str, root: str, want: str
) -> None:
    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps

    gone: list[str] = []
    spec = {"tags": {"gaia_pipeline": tag}, "catalog": catalog, "root_path": root}
    w = SimpleNamespace(
        api_client=SimpleNamespace(do=lambda method, path, body=None: {"spec": spec}),
        jobs=SimpleNamespace(
            get=lambda i: SimpleNamespace(
                settings=SimpleNamespace(tags={"gaia_pipeline": job_tag}, tasks=[])
            ),
            delete=lambda i: gone.append(f"job {i}"),
        ),
        pipelines=SimpleNamespace(delete=lambda i: gone.append(f"pipeline {i}")),
        workspace=SimpleNamespace(delete=lambda p, recursive: gone.append(p)),
    )
    ref = DeployedRef(pipeline_id="pl:x", env="dev", platform_id="abc", job_id="7")
    assert DatabricksPipelineOps(w, "/Shared/gaia").remove(ref, "gaia_demo") == want
    expect = ["job 7", "pipeline abc", *([root] if root.startswith("/Shared/gaia/") else [])]
    assert gone == (expect if want == "removed" else [])


# ---- the pages -------------------------------------------------------------------------------------


def _demo_page(kind: str) -> None:
    from types import SimpleNamespace

    from gaia.ui import entry, settings_page

    if kind in ("resetting", "stopped"):
        state = "running" if kind == "resetting" else "failed"
        m = SimpleNamespace(
            can_finish_setup=lambda: True,
            continue_demo_reset=lambda: "9",
            setup_done=lambda: False,
            no_answer="",
            job_busy=lambda job: state == "running",
            setup_state=lambda: {"what": "reset", "state": state, "job": "gaia-demo-reset", "detail": "gone"},
        )
        entry.not_ready(m)
        return
    problems = ["gaia_demo isn't the Gaia demo data."] if kind == "refused" else []
    run = {"state": "running", "at": None} if kind == "running" else None
    last = {"at": "2026-12-22T10:00:00", "requested_by": "ana@example.com", "left_alone": ["gaia_demo.x.y"]}
    m = SimpleNamespace(
        demo_selected=lambda: kind != "elsewhere",
        demo_reset=lambda: {"problems": problems, "phrase": "reset demo", "run": run, "last": last},
        reset_demo=lambda typed, note: "9",
    )
    settings_page._demo(m, {}, None)


@pytest.mark.parametrize("kind", ["ready", "refused", "running", "elsewhere", "resetting", "stopped"])
def test_the_pages_draw_and_the_button_waits_for_the_words(kind: str) -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_demo_page, args=(kind,), default_timeout=60).run()
    assert not at.exception, at.exception
    keys = {b.key for b in at.button}
    assert ("demo_reset_go" in keys) == (kind == "ready")
    assert ("continue_reset" in keys) == (kind == "stopped")
    assert any("9 minutes in total" in i.value for i in at.info) == (kind == "resetting")
    if kind == "ready":
        assert at.button(key="demo_reset_go").disabled
        at.text_input(key="demo_confirm").input("reset demo").run()
        assert not at.button(key="demo_reset_go").disabled
