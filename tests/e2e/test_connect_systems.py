"""Connecting new systems (spec 12.5, D-208): any system, any table names, and never a login."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from gaia.domain import Actor
from gaia.domain.connect import NO_SECRETS
from gaia.services import items
from gaia.services.pipelines import connect, requests
from gaia.services.pipelines.release import ReleaseError
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

ANA = Actor(name="ana@example.com", groups=[])
BEN = Actor(name="ben@example.com", groups=[])
VIEWER = Actor(name="vic@example.com", groups=[])
ROOT = Actor(name="root@example.com", groups=[])
LANDS = "raw_zone.claims"


class NoTables:
    """An engine that knows which tables exist and nothing else."""

    def __init__(self, tables: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.tables = {t.lower() for t in tables}
        self.asked: list[str] = []

    def table_exists(self, ref) -> bool:
        return str(ref).lower() in self.tables

    def table_name(self, ref) -> str:
        return f"`{ref.catalog}`.`{ref.schema_}`.`{ref.table}`"

    def sql(self, q: str):
        self.asked.append(q)
        assert q == "SHOW TABLES IN `raw_zone`.`claims`"
        return [{"tableName": t.rsplit(".", 1)[-1]} for t in self.tables]


class Ops:
    def __init__(self) -> None:
        self.connections = {"claims_db": "ORACLE"}
        self.made: list[dict] = []

    def connection_type(self, name):
        return self.connections.get(name)

    def deploy_ingestion(self, sid, resources):
        self.made.append(resources)
        return connect.IngestRef(
            system_id=sid, pipelines=dict.fromkeys(resources["pipelines"], "p1"), job_id="7"
        )


@pytest.fixture()
def g(cfg, store):
    now = items.now()
    store.insert(
        "gaia_roles",
        [
            {
                "principal": a.name,
                "principal_type": "user",
                "role": r,
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": now,
            }
            for a, r in ((ANA, "engineer"), (BEN, "engineer"), (VIEWER, "viewer"), (ROOT, "admin"))
        ],
    )
    cfg.pipelines.promotion_second_person = True
    return SimpleNamespace(
        cfg=cfg,
        store=store,
        engine=NoTables(),
        pipeline_ops=Ops(),
        extras={},
        admin_principal=lambda: "admin@example.com",
    )


def ask(system="Oracle", tables=None, **kw):
    if tables is None:
        tables = [{"database": "ORCL", "schema": "CLM", "table": "CLAIM", "keys": "ID", "changed_by": "UPD"}]
    raw = {"name": "Claims", "system": system, "connection": "claims_db", "lands_in": LANDS, "tables": tables}
    return connect.parse({**raw, **kw})


def problems(g, req) -> str:
    with pytest.raises(connect.ConnectError) as e:
        connect.plan(g, req)
    return "\n".join(e.value.problems)


# -- which connector -----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "want", "sure"),
    [
        ("Oracle", "oracle", True),
        ("Oracle NetSuite", "netsuite", True),
        ("MS-SQL", "sqlserver", True),
        ("Epic Clarity on SQL Server", "sqlserver", False),
        ("our old postgres", "postgresql", False),
        ("Snowflake", "mounted", True),
        ("Salesforce Marketing Cloud", None, False),
        ("Oracle Fusion", None, False),
        ("SAP S/4HANA", None, False),
        ("Workday", None, False),
        ("AS/400", None, False),
        ("Nightly zip files from a vendor", None, False),
        ("顧客管理システム", None, False),
        ("", None, False),
    ],
)
def test_a_system_is_matched_by_its_name_and_never_guessed(said, want, sure) -> None:
    m = connect.match(said)
    assert (m.connector and m.connector.id, m.sure) == (want, sure)


def test_an_unsure_match_is_asked_about_not_drafted(g) -> None:
    assert "Is this SQL Server?" in problems(g, ask("Epic Clarity on SQL Server"))
    assert (
        connect.plan(g, ask("Epic Clarity on SQL Server", connector="sqlserver")).connector.id == "sqlserver"
    )


# -- logins --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "field",
    [
        {"note": "user svc, password: Hunter2!"},
        {"connection": "dapi" + "0123456789abcdef" * 2},
        {"system": "oracle://svc:Hunter2!@db.example.com/ORCL"},
        {"tables": [{"table": "https://x.example.com/r?token=Hunter2!"}]},
        {"tables": [{"schema": "a", "table": "b", "deleted_when": "x = 1 -- pwd=Hunter2!"}]},
    ],
)
def test_a_login_is_refused_and_not_repeated(field) -> None:
    with pytest.raises(connect.ConnectError) as e:
        ask(**field)
    assert e.value.problems == [NO_SECRETS]
    assert "Hunter2" not in str(e.value) and e.value.__context__ is None


@pytest.mark.parametrize("name", ["password_resets", "TOKEN", "secret_santa", "API_KEYS"])
def test_a_table_may_be_named_after_a_login(g, name) -> None:
    assert connect.plan(g, ask(tables=[{"database": "O", "schema": "S", "table": name}])).landing


# -- any names, any shape --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("source", "lands"),
    [
        ("Order Details", "order_details"),
        ("2024 Budget (final)", "t_2024_budget_final"),
        ("dbo.Weird.Name", "dbo_weird_name"),
        ("SYS_$LOG#1", "sys_log_1"),
        ("My`Table", "my_table"),
        ("Zahlungen_Übersicht", "zahlungen_bersicht"),
    ],
)
def test_a_source_name_stays_as_it_is_and_lands_under_a_plain_one(g, source, lands) -> None:
    p = connect.plan(g, ask(tables=[{"database": "O", "schema": "My Schema", "table": source}]))
    t = _load(p)["ingestion_definition"]["objects"][0]["table"]
    assert (t["source_schema"], t["source_table"], t["destination_table"]) == ("My Schema", source, lands)
    assert p.landing == [f"{LANDS}.{lands}"]


def test_a_name_with_no_plain_letters_needs_one(g) -> None:
    row = {"database": "O", "schema": "S", "table": "顧客"}
    assert "enter its name in Databricks" in problems(g, ask(tables=[row]))
    assert connect.plan(g, ask(tables=[{**row, "lands_as": "customers"}])).landing == [f"{LANDS}.customers"]


def test_every_problem_is_told_at_once(g) -> None:
    said = problems(
        g,
        ask(
            connection="",
            tables=[
                {"schema": "A", "table": "T"},
                {"database": "O", "schema": "B", "table": "t"},
                {"database": "O", "schema": "B", "table": "u", "keep": "add"},
                {"database": "O", "schema": "B", "table": "v", "deleted_when": "1=1; DROP TABLE x"},
            ],
        ),
    )
    for part in ("Enter the connection", "say which database", "both land as t", "only grows", "deleted-row"):
        assert part in said, said


def test_a_thousand_tables_are_split_and_checked_in_one_query(g) -> None:
    tables = [{"database": "O", "schema": "S", "table": f"T{i}"} for i in range(1001)]
    p = connect.plan(g, ask(tables=tables))
    pipes = _doc(p)["resources"]["pipelines"].values()
    assert [len(x["ingestion_definition"]["objects"]) for x in pipes] == [250, 250, 250, 250, 1]
    assert len(g.engine.asked) == 1
    (job,) = _doc(p)["resources"]["jobs"].values()
    assert len(job["tasks"]) == 5


def test_an_existing_table_is_never_loaded_into(g) -> None:
    g.engine = NoTables({f"{LANDS}.claim"})
    assert "already a table" in problems(g, ask())


def test_a_whole_schema_is_copied_with_a_warning(g) -> None:
    p = connect.plan(g, ask(tables=[{"database": "O", "schema": "S"}]))
    assert "schema" in _load(p)["ingestion_definition"]["objects"][0]
    assert p.landing == [] and any("personal data" in w for w in p.warnings)


# -- the draft is what Databricks takes ---------------------------------------------------------------------------
def _doc(p):
    return yaml.safe_load(p.files["databricks.yml"])


def _load(p):
    return list(_doc(p)["resources"]["pipelines"].values())[-1]


CASES = {
    "salesforce": [{"table": "Account"}, {"table": "Odd_Thing__c", "keep": "history"}],
    "dynamics365": [{"table": "account"}],
    "servicenow": [{"table": "incident"}],
    "netsuite": [{"table": "transaction"}],
    "hubspot": [{"table": "contacts"}],
    "zendesk": [{"table": "tickets"}],
    "jira": [{"table": "issues"}],
    "quickbooks": [{"table": "invoice"}],
    "workday_reports": [
        {"table": "https://x.example.com/ccx/service/r/Head%20Count?format=json", "keys": "ID"}
    ],
    "sqlserver": [{"database": "D", "schema": "dbo", "table": "T", "keys": "a, b", "changed_by": "m"}],
    "postgresql": [{"database": "D", "schema": "s", "table": "T", "deleted_when": "gone = true"}],
    "mysql": [{"schema": "s", "table": "T"}],
    "oracle": [{"database": "D", "schema": "S", "table": "T", "keep": "add", "changed_by": "ID"}],
    "teradata": [{"schema": "s", "table": "T"}],
    "mounted": [{"database": "c", "schema": "s", "table": "T", "keys": "id", "changed_by": "m"}],
}


def test_every_connector_has_a_case() -> None:
    assert set(CASES) == set(connect.connectors())


def _same(sent, understood, where="") -> None:
    """The SDK drops a field it doesn't know, so everything sent has to come back."""
    if isinstance(sent, dict):
        for k, v in sent.items():
            assert k in understood, f"{where}.{k} isn't a field Databricks knows"
            _same(v, understood[k], f"{where}.{k}")
    elif isinstance(sent, list):
        for i, v in enumerate(sent):
            _same(v, understood[i], f"{where}[{i}]")
    else:
        assert sent == understood, where


@pytest.mark.parametrize("cid", [*CASES, "sqlserver change log"])
def test_the_draft_uses_only_fields_databricks_knows(g, cid) -> None:
    from databricks.sdk.service.jobs import JobSettings
    from databricks.sdk.service.pipelines import PipelineSpec

    cid, _, log = cid.partition(" ")
    req = ask(
        "",
        CASES[cid],
        connector=cid,
        jar_path="/Volumes/a/b/c/NQjc.jar",
        method="change_log" if log else "schedule",
    )
    p = connect.plan(g, req)
    r = _doc(p)["resources"]
    for body in r["pipelines"].values():
        _same(body, PipelineSpec.from_dict(body).as_dict())
    for body in r["jobs"].values():
        _same(body, JobSettings.from_dict(body).as_dict())
    assert p.files["README.md"] and p.steps
    if cid != "mounted":
        assert any("The login stays in Databricks" in s["what"] for s in p.steps)
    if log:
        gateway, load = r["pipelines"].values()
        assert gateway["gateway_definition"]["connection_name"] == "claims_db"
        assert "connection_name" not in load["ingestion_definition"]


# -- the team --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", ["Mainframe VSAM", "Google Analytics", "SAP ECC", "An app Bob wrote"])
def test_a_system_without_a_connector_goes_to_the_team_and_says_so(g, said) -> None:
    row = connect.draft(g, ask(said, [{"table": "CUST|MAST"}], connection=""), ANA)
    assert row["connector"] == connect.TEAM
    files = json.loads(row["files_json"])
    assert (
        list(files) == ["HANDOFF.md"] and said in files["HANDOFF.md"] and "CUST\\|MAST" in files["HANDOFF.md"]
    )
    ReviewService(g.store).approve("source_system", row["system_id"], BEN)
    with pytest.raises(ReleaseError, match="nothing to create here"):
        requests.request(g, row["system_id"], "connect", ANA)


# -- draft, approve, create ----------------------------------------------------------------------------------------
def test_only_an_engineer_drafts_and_the_same_draft_changes_nothing(g) -> None:
    with pytest.raises(PermissionError):
        connect.draft(g, ask(), VIEWER)
    a = connect.draft(g, ask(), ANA)
    assert (a["status"], a["version"]) == ("proposed", 1)
    assert connect.draft(g, ask(), ANA)["version"] == 1
    assert connect.draft(g, ask(schedule="0 0 6 * * ?"), ANA)["version"] == 2


def test_two_systems_cant_land_the_same_table(g) -> None:
    connect.draft(g, ask(), ANA)
    assert "Claims already lands claim" in problems(g, ask(name="Other claims"))


def test_it_is_created_after_approval_by_a_second_engineer_once_the_connection_is_there(g) -> None:
    sid = connect.draft(g, ask(), ANA)["system_id"]
    with pytest.raises(ReleaseError, match="approves the setup"):
        requests.request(g, sid, "connect", ANA)
    ReviewService(g.store).approve("source_system", sid, BEN)
    with pytest.raises(PermissionError):
        requests.request(g, sid, "connect", BEN)  # approved it
    g.pipeline_ops.connections = {}
    requests.request(g, sid, "connect", ANA)
    requests.carry_out(g, sid)
    assert not g.pipeline_ops.made
    m = AppModel(g, ANA)
    (r,) = m.systems()
    assert (
        r["state"][0] == "Couldn't be created"
        and r["can_create"]
        and "no connection claims_db that Gaia can use" in r["problem"]
    )

    g.pipeline_ops.connections = {"claims_db": "SQLSERVER"}
    with pytest.raises(ReleaseError, match="is for SQLSERVER, not Oracle"):
        connect.create(g, sid, ANA)
    g.pipeline_ops.connections = {"claims_db": "ORACLE"}
    requests.request(g, sid, "connect", ANA)
    assert m.systems()[0]["state"][0] == "Being created"
    requests.carry_out(g, sid)
    assert len(g.pipeline_ops.made) == 1
    (r,) = m.systems()
    assert r["state"][0] == "Set up" and r["arrived"] == (0, 1) and not r.get("problem")
    g.engine = NoTables({f"{LANDS}.claim"})
    assert m.systems()[0]["arrived"] == (1, 1)

    # a change is a new version that has to be approved again; the connection can't change
    with pytest.raises(connect.ConnectError, match="can't be changed"):
        connect.draft(g, ask(connection="other"), ANA)
    more = [
        *ask().model_dump(by_alias=True)["tables"],
        {"database": "ORCL", "schema": "CLM", "table": "PAYER"},
    ]
    assert connect.draft(g, ask(tables=more), ANA)["status"] == "proposed"
    with pytest.raises(ReleaseError, match="approves the setup"):
        connect.create(g, sid, ANA)


def test_a_changed_file_isnt_what_was_approved(g) -> None:
    sid = connect.draft(g, ask(), ANA)["system_id"]
    ReviewService(g.store).approve("source_system", sid, BEN)
    g.store.update("gaia_source_systems", {"files_json": '{"databricks.yml": "x"}'}, {"system_id": sid})
    with pytest.raises(ReleaseError, match="isn't the one that was approved"):
        connect.create(g, sid, ANA)


def test_with_cicd_it_opens_a_pull_request_and_creates_nothing(g) -> None:
    sent = []

    class Git:
        def open_pull_request(self, branch, base, files, title, body):
            sent.append((branch, sorted(files)))
            return "https://git.example.com/pr/1"

    g.extras["git_ops"] = Git()
    g.cfg.pipelines.git_remote = "https://git.example.com/x"
    sid = connect.draft(g, ask(), ANA)["system_id"]
    ReviewService(g.store).approve("source_system", sid, BEN)
    assert connect.create(g, sid, ANA) == "https://git.example.com/pr/1"
    assert sent == [("gaia/connect_claims/v1", ["connect/claims/README.md", "connect/claims/databricks.yml"])]
    assert not g.pipeline_ops.made
    assert AppModel(g, ANA).systems()[0]["state"][0] == "Sent to Git"


def _grants(p) -> str:
    return "\n".join(s["sql"] for s in p.steps)


def test_an_admin_drafts_approves_and_creates_alone_and_it_is_marked(g) -> None:
    g.cfg.review.two_people = False
    sid = connect.draft(g, ask(), ROOT)["system_id"]
    m = AppModel(g, ROOT)
    row = m.item("source_system", sid)["row"]
    assert m.review.may(ROOT, row, "source_system", "approve")
    assert "you have Gaia create the load yourself" in m.after_system(row)
    assert "second engineer" not in m.after_system(row)
    assert "second engineer" in AppModel(g, ANA).after_system(row)
    ReviewService(g.store).approve("source_system", sid, ROOT)
    requests.request(g, sid, "connect", ROOT)
    requests.carry_out(g, sid)
    assert len(g.pipeline_ops.made) == 1
    (made,) = g.store.select("gaia_audit_log", {"entity_id": sid, "action": "created"})
    assert made["sod_exception"] == "self_promotion"

    g.cfg.review.two_people = True  # a company that wants two people still gets them
    assert "second engineer" in m.after_system(row)
    with pytest.raises(PermissionError):
        connect.create(g, sid, ROOT)


def test_the_grants_name_who_the_jobs_run_as_when_gaia_knows(g, monkeypatch) -> None:
    monkeypatch.delenv("GAIA_JOB_PRINCIPAL", raising=False)
    assert "<service principal that runs Gaia's jobs>" in _grants(connect.plan(g, ask()))
    g.runtime = SimpleNamespace(job_run_as=lambda job: "gaia-jobs")
    said = _grants(connect.plan(g, ask()))
    assert "ON SCHEMA `raw_zone`.`claims` TO `gaia-jobs`;" in said and "<service principal" not in said


def test_a_schema_that_isnt_there_is_a_step_and_one_that_is_isnt(g) -> None:
    assert "CREATE SCHEMA" not in _grants(connect.plan(g, ask()))

    class Missing(NoTables):
        def __init__(self, error: str) -> None:
            super().__init__()
            self.error = error

        def sql(self, q: str):
            raise RuntimeError(self.error)

    g.engine = Missing("[SCHEMA_NOT_FOUND] The schema `raw_zone`.`claims` cannot be found.")
    p = connect.plan(g, ask())
    said = _grants(p)
    assert said.index("CREATE SCHEMA IF NOT EXISTS `raw_zone`.`claims`;") < said.index("GRANT USE SCHEMA")
    assert "CREATE CATALOG" not in said
    assert "Create the schema the tables land in" in p.files["README.md"]
    g.engine = Missing("[INSUFFICIENT_PERMISSIONS] no USE SCHEMA")  # Gaia can't tell, so it doesn't claim it
    assert "CREATE SCHEMA" not in _grants(connect.plan(g, ask()))


def test_a_whole_schema_is_called_every_table_in_it(g) -> None:
    p = connect.plan(
        g,
        ask(
            "PostgreSQL",
            tables=[
                {"database": "dispatch", "schema": "public"},
                {"database": "dispatch", "schema": "hr", "table": "people"},
            ],
        ),
    )
    said = p.files["README.md"] + "\n".join(p.warnings)
    assert "Copies 1 table and every table in dispatch.public from PostgreSQL" in said
    assert "Every table in dispatch.public is copied" in said and "(every table)" not in said
    assert "List at least one table" in problems(g, ask(tables=[]))
    assert connect.WHOLE_SCHEMA in problems(g, ask(tables=[]))


def test_the_form_suggests_where_a_system_lands(g) -> None:
    got = AppModel(g, ANA).suggest_landing("Dispatch system")
    assert got["connection"] == "dispatch_system" and got["lands_in"].endswith(".dispatch_system_raw")
    assert AppModel(g, ANA).suggest_landing("") == {"lands_in": "", "connection": ""}


# -- Databricks -------------------------------------------------------------------------------------------------
class Workspace:
    """Just enough of the REST API to see what is sent."""

    def __init__(self) -> None:
        self.pipes: dict[str, dict] = {}
        self.jobs_: dict[int, dict] = {}
        self.api_client = SimpleNamespace(do=self.do)
        self.pipelines = SimpleNamespace(
            list_pipelines=lambda filter: [
                SimpleNamespace(name=b["name"], pipeline_id=i) for i, b in self.pipes.items()
            ],
            delete=lambda i: self.pipes.pop(i),
        )
        self.jobs = SimpleNamespace(
            list=lambda name: [SimpleNamespace(job_id=i) for i, b in self.jobs_.items() if b["name"] == name],
            get=lambda i: SimpleNamespace(settings=SimpleNamespace(tags=self.jobs_[i]["tags"])),
            delete=lambda i: self.jobs_.pop(i),
        )

    def do(self, method, path, body=None, query=None):
        from databricks.sdk.errors import NotFound

        if path.startswith("/api/2.1/unity-catalog/connections/"):
            name = path.rsplit("/", 1)[-1]
            if name != "claims_db":
                raise NotFound(f"Connection '{name}' does not exist.")  # its real wording
            return {"name": name, "connection_type": "SQLSERVER", "options": {"host": "h", "user": "u"}}
        if (method, path) == ("POST", "/api/2.0/pipelines"):
            pid = f"id{len(self.pipes) + 1}"
            self.pipes[pid] = body
            return {"pipeline_id": pid}
        if path.startswith("/api/2.0/pipelines/"):
            pid = path.rsplit("/", 1)[-1]
            if method == "PUT":
                self.pipes[pid] = body
                return {}
            return {"spec": self.pipes[pid]}
        if path == "/api/2.2/jobs/create":
            self.jobs_[70] = body
            return {"job_id": 70}
        if path == "/api/2.2/jobs/get":
            return {"settings": self.jobs_[query["job_id"]]}
        if path == "/api/2.2/jobs/reset":
            self.jobs_[body["job_id"]] = body["new_settings"]
            return {}
        raise AssertionError((method, path))


def test_databricks_gets_the_approved_setup_and_a_second_time_updates_it(g) -> None:
    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps

    w = Workspace()
    ops = DatabricksPipelineOps(w, "/Shared/gaia")
    assert ops.connection_type("claims_db") == "SQLSERVER" and ops.connection_type("nope") is None
    req = ask("SQL Server", method="change_log")
    res = _doc(connect.plan(g, req))["resources"]
    ref = ops.deploy_ingestion("src:claims", res)
    gateway, load = ref.pipelines.values()
    assert w.pipes[load]["ingestion_definition"]["ingestion_gateway_id"] == gateway
    assert w.jobs_[70]["tasks"][0]["pipeline_task"]["pipeline_id"] == load
    assert ops.deploy_ingestion("src:claims", res).pipelines == ref.pipelines and len(w.pipes) == 2

    assert ops.remove_ingestion(ref, "someone_elses") == "not_ours" and len(w.pipes) == 2
    assert ops.remove_ingestion(ref, "raw_zone") == "removed" and not w.pipes and not w.jobs_


def test_a_customers_own_pipeline_with_that_name_is_left_alone(g) -> None:
    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps

    w = Workspace()
    w.pipes["theirs"] = {"name": "gaia_claims_load", "tags": {}}
    before = json.dumps(w.pipes)
    res = _doc(connect.plan(g, ask("SQL Server", method="change_log")))["resources"]
    with pytest.raises(ValueError, match="Gaia did not make"):
        DatabricksPipelineOps(w, "/Shared/gaia").deploy_ingestion("src:claims", res)
    assert json.dumps(w.pipes) == before and not w.jobs_


# -- the screens -------------------------------------------------------------------------------------------------
def _screen(what: str) -> None:
    import streamlit as st

    from gaia.ui import connect as page
    from gaia.ui import screens
    from gaia.ui.model import AppModel

    m = AppModel(st.session_state["g"], st.session_state["who"])
    if what == "panel":
        page.panel(m)
    else:
        screens._review_item(m, False, ("source_system", "src:claims"))


def _at(g, who, what):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=(what,), default_timeout=60)
    at.session_state["g"], at.session_state["who"] = g, who
    at.run()
    assert not at.exception, at.exception
    return at


def test_the_form_says_what_it_knows_and_keeps_what_was_typed(g) -> None:
    at = _at(g, ANA, "panel")
    at.button("sys_new").click().run()
    assert not at.exception, at.exception
    at.text_input("sf_system").input("Mainframe").run()
    assert any("No Databricks connector is known" in i.value for i in at.info)
    at.text_input("sf_system").input("Salesforce").run()
    assert any("Databricks has a connector for Salesforce" in i.value for i in at.info)
    at.text_input("sf_name").input("CRM").run()
    at.button("sf_go").click().run()
    assert any("List at least one table" in x.value for x in at.error), [x.value for x in at.error]
    assert at.text_input("sf_name").value == "CRM"
    assert not any(b.key == "sys_new" for b in _at(g, VIEWER, "panel").button)


def test_the_form_starts_in_the_readers_time_zone_and_a_change_stays_on_its_page(g, monkeypatch) -> None:
    from zoneinfo import ZoneInfo

    from gaia.ui import job_status

    monkeypatch.setattr(job_status, "zone", lambda: ZoneInfo("America/New_York"))
    at = _at(g, ANA, "panel")
    at.button("sys_new").click().run()
    at.text_input("sf_system").input("Salesforce").run()
    assert at.selectbox("sf_tz").value == "America/New_York"
    connect.draft(g, ask(), ANA)
    at = _at(g, ANA, "item")
    at.session_state["item_from"] = "Pipelines"
    at.button("sys_change").click().run()
    assert at.selectbox("sf_tz").value == "UTC"  # what was approved stays
    at.text_input("sf_conn").input("claims_two").run()
    at.button("sf_go").click().run()
    assert not at.exception, at.exception
    assert at.session_state["item_from"] == "Pipelines"
    assert "claims_two" in g.store.select("gaia_source_systems", {"is_current": True})[0]["request_json"]


def test_a_connection_that_isnt_there_is_said_before_a_job_waits(g, monkeypatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(
        AppModel, "request_pipeline_action", lambda self, pid, kind, params: asked.append(kind) or ""
    )
    sid = connect.draft(g, ask(), ANA)["system_id"]
    ReviewService(g.store).approve("source_system", sid, BEN)
    g.pipeline_ops.connections = {}
    at = _at(g, ANA, "panel")
    at.button(f"sysgo_{sid}").click().run()
    assert not asked and any("was not found in Databricks" in w.value for w in at.warning)
    at.button(f"sysany_{sid}").click().run()
    assert asked == ["connect"]
    g.pipeline_ops.connections = {"claims_db": "ORACLE"}
    at.button(f"sysgo_{sid}").click().run()
    assert asked == ["connect", "connect"] and not at.exception


@pytest.mark.parametrize("system", ["Oracle", "Mainframe"])
def test_the_review_page_shows_the_steps_the_tables_and_the_files(g, system) -> None:
    connect.draft(g, ask(system), ANA)
    at = _at(g, BEN, "item")
    shown = " ".join([*(x.value for x in at.markdown), *(x.value for x in at.code)])
    assert "What each person does" in shown and "Claims" in shown
    assert ("GRANT USE CONNECTION" in shown) == (system == "Oracle")
    panel = _at(g, BEN, "panel")
    assert any(b.key == "sys_src:claims" for b in panel.button)


def test_typing_on_fast_does_not_lose_the_suggestion(g) -> None:
    """The browser sends the box as it was before Gaia filled it in, so an empty or older one isn't a choice."""
    at = _at(g, ANA, "panel")
    at.button("sys_new").click().run()
    at.text_input("sf_name").input("Parcel desk").run()
    lands = at.text_input("sf_lands").value
    assert lands.endswith(".parcel_desk_raw")
    at.text_input("sf_lands").input("")  # what the browser still had
    at.text_input("sf_system").input("SQL Server").run()
    assert at.text_input("sf_lands").value == lands and at.text_input("sf_conn").value == "parcel_desk"
    at.text_input("sf_name").input("Parcel desk two").run()
    at.text_input("sf_lands").input(lands).run()  # the older suggestion
    assert at.text_input("sf_lands").value.endswith(".parcel_desk_two_raw")
    at.text_input("sf_lands").input("mine.raw_parcels").run()
    at.text_input("sf_name").input("Another").run()
    assert at.text_input("sf_lands").value == "mine.raw_parcels"


def test_choosing_tables_says_which_systems_are_being_connected(g) -> None:
    from streamlit.testing.v1 import AppTest

    def page() -> None:
        import streamlit as st

        from gaia.ui import journey

        journey.not_here(st.session_state["m"])

    def said() -> str:
        at = AppTest.from_function(page, default_timeout=60)
        at.session_state["m"] = AppModel(g, ANA)
        at.run()
        assert not at.exception, at.exception
        return " ".join(str(x.value) for x in at.markdown)

    assert "Being connected" not in said()
    sid = connect.draft(g, ask(), ANA)["system_id"]
    assert "(waiting)" in said()
    ReviewService(g.store).approve("source_system", sid, BEN)
    assert "Being connected" in said() and "(ready to create)" in said()
