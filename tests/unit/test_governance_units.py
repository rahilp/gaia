"""Governance (D-170): the rules and the exact SQL, without a platform."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from gaia.adapters.databricks.governance import DatabricksGovernanceOps, statements
from gaia.adapters.databricks.grants import grant_script
from gaia.domain import governance as gov
from gaia.domain.assets import AssetRef
from gaia.domain.config import GovernanceConfig, check_group
from gaia.domain.governance import Control, FilterState, Grant, MaskState, TableState

T = "main.crm.mbr_mstr"
FN = "main.policies.gaia_mask_x"


def _mask(strategy: str = "redact", **kw) -> Control:
    params = {"strategy": strategy, "clear_groups": ["hr"], "exempt": ["app-id"], "function": FN, **kw}
    return Control(kind="mask", asset_id=T, column_name="email", params=params)


def _state(dtype: str = "string", **kw) -> TableState:
    return TableState(asset_id=T, columns={"EMAIL": dtype, "REGION": "string"}, **kw)


def test_mask_is_created_then_attached() -> None:
    create, alter = statements(_mask(), _state())
    assert create.startswith(
        "CREATE OR REPLACE FUNCTION `main`.`policies`.`gaia_mask_x`(v STRING) RETURNS STRING"
    )
    assert "is_account_group_member('hr') OR session_user() IN ('app-id') THEN v" in create
    assert (
        alter
        == "ALTER TABLE `main`.`crm`.`mbr_mstr` ALTER COLUMN `EMAIL` SET MASK `main`.`policies`.`gaia_mask_x`"
    )


def test_a_person_can_see_real_values_without_a_group() -> None:
    create = statements(_mask(clear_groups=["hr", "ana@x.example"], exempt=[]), _state())[0]
    assert "is_account_group_member('hr') OR lower(session_user()) IN ('ana@x.example') THEN v" in create
    assert GovernanceConfig(clear_groups=["Ana@X.example", "hr"]).clear_groups == ["ana@x.example", "hr"]
    assert gov.summary(_mask(clear_groups=["ana@x.example"])).startswith("ana@x.example sees real values")


def test_changing_a_mask_never_takes_it_off() -> None:
    st = _state(masks={"email": MaskState(function=FN)})
    out = statements(_mask("hash"), st)
    assert len(out) == 1 and out[0].startswith("CREATE OR REPLACE FUNCTION")


def test_mask_leaves_the_table_before_its_function_is_dropped() -> None:
    st = _state(masks={"email": MaskState(function=FN)})
    drop, fn = statements(_mask().model_copy(update={"operation": "remove"}), st)
    assert drop.endswith("DROP MASK") and fn == "DROP FUNCTION IF EXISTS `main`.`policies`.`gaia_mask_x`"


def test_mask_returns_the_column_type() -> None:
    create = statements(_mask("redact"), _state("varchar(5)"))[0]
    assert "RETURNS VARCHAR(5)" in create and "CAST(left(" in create and "AS VARCHAR(5))" in create
    year = statements(_mask("year"), _state("date"))[0]
    assert "CAST(make_date(year(v), 1, 1) AS DATE)" in year
    assert "hash" not in gov.strategies_for("varchar(20)") and "hash" in gov.strategies_for("string")
    assert gov.strategies_for("decimal(10,2)") == ["null"]
    assert gov.default_strategy("email", "string") == "email_domain"
    assert gov.default_strategy("ssn", "bigint") == "null"


def test_row_filter_sql_quotes_values() -> None:
    params = {
        "column": "region",
        "rules": [{"group": "west", "values": ["W", "O'Neil"]}],
        "full_access_groups": ["hq"],
        "exempt": [],
        "function": "main.policies.gaia_filter_x",
    }
    c = Control(kind="row_filter", asset_id=T, params=params)
    create, alter = statements(c, _state())
    assert (
        "RETURNS BOOLEAN RETURN is_account_group_member('hq') OR (is_account_group_member('west')" in create
    )
    assert "'O'Neil'" not in create  # escaped
    assert alter.endswith("SET ROW FILTER `main`.`policies`.`gaia_filter_x` ON (`REGION`)")


def test_nobody_listed_means_nobody_sees() -> None:
    assert "CASE WHEN false THEN v" in statements(_mask(clear_groups=[], exempt=[]), _state())[0]


def test_group_access_owner_and_tag_sql() -> None:
    g = Control(
        kind="grant", operation="remove", asset_id=T, params={"principal": "all", "privilege": "SELECT"}
    )
    assert statements(g, _state()) == ["REVOKE SELECT ON TABLE `main`.`crm`.`mbr_mstr` FROM `all`"]
    o = Control(kind="owner", asset_id=T, params={"owner": "stewards"})
    assert statements(o, _state()) == ["ALTER TABLE `main`.`crm`.`mbr_mstr` OWNER TO `stewards`"]
    t = Control(kind="policy_tag", asset_id=T, column_name="email", params={"tag": "pii", "value": "email"})
    assert statements(t, _state())[0].endswith("ALTER COLUMN `EMAIL` SET TAGS ('pii' = 'email')")
    with pytest.raises(ValueError):
        statements(
            g.model_copy(update={"params": {"principal": "x`; DROP", "privilege": "SELECT"}}), _state()
        )


def test_groups_only() -> None:
    assert check_group(" hr ") == "hr"
    for bad in ("ana@x.example", "3f2504e0-4f89-11d3-9a0c-0305e82c3301", "a`b", ""):
        with pytest.raises(ValueError):
            check_group(bad)
    with pytest.raises(ValidationError):
        GovernanceConfig(policy_tag_key="gaia_pii")
    with pytest.raises(ValidationError):
        GovernanceConfig(policy_schema="justone")


def test_policy_schema_is_never_gaias_own(cfg) -> None:
    raw = cfg.model_dump(by_alias=True)
    raw["governance"]["policy_schema"] = f"{cfg.state.catalog}.{cfg.state.schema_}"
    with pytest.raises(ValidationError, match="can't be Gaia's own schema"):
        type(cfg).model_validate(raw)


def test_a_changed_function_body_counts_as_drift() -> None:
    st = _state(masks={"email": MaskState(function=FN, body="a")})
    assert gov.satisfied(_mask(), st, "a")
    assert not gov.satisfied(_mask(), st, "b")
    f = FilterState(function="other.x.y", columns=["region"])
    assert not gov.satisfied(_mask(), _state(row_filter=f))


def test_inherited_access_is_not_table_access() -> None:
    st = _state(grants=[Grant(principal="All", privilege="SELECT", level="SCHEMA")])
    assert st.holds("all", "select") and not st.holds("all", "select", "TABLE")


def test_grants_only_with_the_module(cfg) -> None:
    cfg.scope.exclude = []  # whole schemas
    cfg.governance.policy_schema = "main.policies"
    # Core only suggests MANAGE for keys, commented out (D-166).
    assert "\nGRANT MANAGE" not in grant_script(cfg, "sp")
    on = grant_script(cfg.model_copy(update={"modules": ["governance"]}), "sp")
    assert "\nGRANT MANAGE ON SCHEMA `gaia_demo`.`crm` TO `sp`;" in on
    assert "GRANT USE SCHEMA, CREATE FUNCTION, EXECUTE ON SCHEMA `main`.`policies` TO `sp`;" in on


class _Runner:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers, self.log = answers, []

    def query(self, sql: str, params=None):
        self.log.append(sql)
        for key, rows in self.answers.items():
            if key in sql:
                if isinstance(rows, Exception):
                    raise rows
                return rows
        return []

    def execute(self, sql: str, params=None) -> int:
        self.log.append(sql)
        return 1


def _catalog(**extra) -> dict[str, object]:
    key = {"s_": "crm", "t_": "MBR_MSTR"}
    on = {"table_catalog": "main", "table_schema": "crm", "table_name": "MBR_MSTR"}
    return {
        ".tables ": [{**key, "table_type": "MANAGED", "table_owner": "ana"}],
        ".columns ": [{**key, "column_name": "EMAIL", "full_data_type": "string"}],
        ".column_masks": [
            {**on, "column_name": "EMAIL", "mask_name": "main.policies.gaia_mask_x", "using_columns": ""},
            {**on, "table_name": "OTHER", "column_name": "EMAIL", "mask_name": "a.b.c", "using_columns": ""},
        ],
        ".routines ": [{"routine_name": "gaia_mask_x", "routine_definition": "BODY"}],
        ".column_tags ": [{**key, "column_name": "EMAIL", "tag_name": "pii", "tag_value": "email"}],
        **extra,
    }  # fmt: skip


def test_databricks_state_is_read_from_the_catalog() -> None:
    states, errors = DatabricksGovernanceOps(_Runner(_catalog())).states([AssetRef.parse(T)])
    st = states[T]
    assert not errors and st.owner == "ana" and st.columns == {"EMAIL": "string"}
    assert st.masks["email"].function == FN and st.masks["email"].body == "BODY"
    assert st.tags == {"email": {"pii": "email"}} and st.policies == []


def test_masks_and_filters_under_the_documented_names() -> None:
    """A workspace names the columns of these two views differently from the documentation; both are read."""
    on = {"catalog_name": "main", "schema_name": "crm", "table_name": "MBR_MSTR"}
    fn = {"mask_catalog": "main", "mask_schema": "policies", "mask_name": "gaia_mask_x"}
    filtered = {"filter_catalog": "main", "filter_schema": "policies", "filter_name": "f"}
    documented = {
        ".column_masks": [{**on, **fn, "column_name": "EMAIL", "mask_col_usage": "REGION"}],
        ".row_filters": [{**on, **filtered, "filter_col_usage": "REGION, `CITY`"}],
    }
    st = DatabricksGovernanceOps(_Runner(_catalog(**documented))).states([AssetRef.parse(T)])[0][T]
    assert st.masks["email"].function == FN and st.masks["email"].using == "REGION"
    assert st.row_filter and st.row_filter.function == "main.policies.f"
    assert st.row_filter.columns == ["REGION", "CITY"]
    on = {"table_catalog": "main", "table_schema": "crm", "table_name": "MBR_MSTR"}
    real = {".row_filters": [{**on, "filter_name": "main.policies.f", "target_columns": "REGION,CITY"}]}
    again = DatabricksGovernanceOps(_Runner(_catalog(**real))).states([AssetRef.parse(T)])[0][T]
    assert again.row_filter == st.row_filter and again.masks["email"].using is None


def test_unreadable_is_an_error_not_unprotected() -> None:
    boom = _Runner(_catalog(**{".column_masks": RuntimeError("no permission")}))
    states, errors = DatabricksGovernanceOps(boom).states([AssetRef.parse(T)])
    assert not states and T in errors
    ops = DatabricksGovernanceOps(_Runner(_catalog(**{"abac_policy_definitions": RuntimeError("x")})))
    assert ops.states([AssetRef.parse(T)])[0][T].policies is None


def test_grants_come_from_show_grants() -> None:
    row = {
        "Principal": "account users",
        "ActionType": "SELECT",
        "ObjectType": "SCHEMA",
        "ObjectKey": "main.crm",
    }
    r = _Runner({"SHOW GRANTS ON TABLE `main`.`crm`.`mbr_mstr`": [row]})
    assert DatabricksGovernanceOps(r).grants(AssetRef.parse(T)) == [
        Grant(principal="account users", privilege="SELECT", level="SCHEMA")
    ]


def test_an_id_that_links_tables_keeps_a_code_of_its_own() -> None:
    """Every driver "[hidden]" would join every trip to every driver (D-252)."""
    assert gov.default_strategy(None, "string", links=True) == "hash"
    assert gov.default_strategy(None, "string") == "redact"
    assert gov.default_strategy("account_number", "string", links=True) == "hash"  # a customer's number too
    assert gov.default_strategy("ssn", "string", links=True) == "redact"  # says who someone is
    assert gov.default_strategy(None, "varchar(10)", links=True) == "redact"  # no room for the code
    assert gov.default_strategy(None, "bigint", links=True) == "null"


def test_every_text_says_who_the_mask_really_shows_it_to() -> None:
    """A group of this workspace only is never recognised by a mask, and who runs Gaia's jobs always is (D-272)."""
    c = _mask(clear_groups=["admins"], exempt=["ana@x.example", "0c9f-sp"])
    masked = "People in admins see"
    said = gov.summary(c, ["admins"])
    assert said.startswith("ana@x.example sees real values. Everyone else sees") and masked in said
    real, other = gov.who_sees(c, {"type": "string"}, None, ["admins"])
    assert real["who"] == "ana@x.example sees" and masked in other["text"]
    assert gov.sees_words(["admins"], [], ["admins"]).startswith("Nobody sees real values.")
    alone = gov.who_sees(_mask(clear_groups=["admins"]), {"type": "string"}, None, ["Admins"])
    assert [x["who"] for x in alone] == ["Nobody sees", "Everyone sees"]
    # a group the mask does recognise is said as before
    assert gov.who_sees(_mask(clear_groups=["hr"]), {"type": "string"})[0]["who"] == "People in hr see"


def test_a_row_filter_says_which_groups_it_does_not_recognise() -> None:
    p = {
        "column": "SITE",
        "rules": [{"group": "local", "values": ["A"]}, {"group": "hr", "values": ["B"]}],
        "full_access_groups": ["admins"],
    }
    c = Control(kind="row_filter", asset_id="c.s.t", params=p)
    said = gov.summary(c, ["admins", "local"])
    assert said.startswith(
        "People in hr see SITE B. Everyone else sees no rows. People in admins and local see no rows too"
    )
    full, rest = gov.who_sees(c, {}, None, ["admins", "local"])
    assert full["who"] == "No group sees" and "local: A" not in rest["text"] and "hr: B" in rest["text"]


@pytest.mark.parametrize(
    ("column", "category", "dtype", "value"),
    [
        ("ST_CD", "address", "varchar(2)", "CA"),
        ("ST_CD", None, "string", "CA"),
        ("ZIP5", "address", "string", "00501"),
        ("CTY", "address", "string", "Sampletown"),
        ("ADDR_LN1", "address", "string", "12 Sample Street"),
        ("JN_DT", None, "date", "2021-04-12"),
        ("DOB", "birth_date", "date", "1988-04-12"),
        ("DOB", "birth_date", "string", "1988-04-12"),
        ("PLAN_CD", None, "string", "A1"),
        ("CUST_NO", "account_number", "string", "SAMPLE-1234"),
        ("CUST_NO", "account_number", "bigint", "12345"),
    ],
)
def test_an_example_looks_like_the_column(column, category, dtype, value) -> None:
    assert gov.sample_value(category, dtype, column) == value


def test_a_code_is_shown_by_its_start() -> None:
    whole = gov.masked_sample("hash", "SAMPLE-1234", "string")
    assert len(whole) == 64
    assert gov.short_sample("hash", "SAMPLE-1234", "string") == whole[:10] + "…"
    assert gov.short_sample("last4", "SAMPLE-1234", "string") == "****1234"
    shown = gov.who_sees(_mask(strategy="hash"), {"type": "string"})[1]["value"]
    assert len(shown) == 11 and shown.endswith("…")


# -- a change to a mask that is in place ------------------------------------------------------------------
def _hides(strategy: str, groups: list[str], **params) -> Control:
    return Control(
        kind="mask",
        asset_id=T,
        column_name="email",
        params={"strategy": strategy, "clear_groups": groups, "exempt": [], **params},
    )


@pytest.mark.parametrize(
    ("old", "new", "has"),
    [
        (
            _hides("redact", ["hr"]),
            _hides("redact", ["hr", "sales"]),
            "People in sales will see real values too.",
        ),
        (
            _hides("redact", ["hr"]),
            _hides("email_domain", ["hr"]),
            "Everyone else will see only the part after the @. Today they see [hidden].",
        ),
        (_hides("hash", []), _hides("last4", []), "Everyone will see only the last 4 characters."),
        (_hides("last4", []), _hides("email_domain", []), "only the part after the @"),
        (_hides("redact", ["hr", "sales"]), _hides("redact", ["HR"]), ""),
        (_hides("email_domain", ["hr"]), _hides("redact", ["hr"]), ""),
        (_hides("last4", ["hr"]), _hides("hash", ["hr"]), ""),
        (_hides("null", ["hr"]), _hides("redact", ["hr"]), ""),
    ],
)
def test_a_mask_that_shows_more_says_so(old: Control, new: Control, has: str) -> None:
    said = gov.shows_more(old, new)
    assert (
        (has in said and said.startswith("This mask will show more than it does now.")) if has else not said
    )


def test_a_group_a_mask_cannot_recognise_does_not_see_more() -> None:
    assert not gov.shows_more(_hides("redact", ["hr"]), _hides("redact", ["hr", "local"]), ["local"])


def test_a_general_choice_never_loosens_a_mask_that_is_in_place() -> None:
    """Somebody hid this column completely. The admin's later choice for e-mail is for new masks; the new viewers are
    proposed, and the proposal says that they see more."""
    from slice2_fakes import gaia

    from gaia.adapters.databricks.governance import statements
    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.domain import Actor
    from gaia.jobs.core import job_setup
    from gaia.services import governance as svc
    from gaia.ui.model import AppModel

    table = "acme.crm.people"

    class Ops:
        def __init__(self) -> None:
            self.masks: dict[str, MaskState] = {}

        def statements(self, c, s):
            return statements(c, s)

        def apply(self, c, ss):
            body = next(s.partition(" RETURN ")[2] for s in ss if s.startswith("CREATE"))
            self.masks[c.column_name.lower()] = MaskState(function=c.function, body=body)

        def grants(self, asset):
            return []

        def states(self, assets):
            cols = {"id": "string", "email": "string"}
            return {
                a.asset_id.lower(): TableState(
                    asset_id=a.asset_id, columns=cols, masks=dict(self.masks), policies=[]
                )
                for a in assets
            }, {}

    g = gaia(SQLiteStateStore(":memory:"))
    job_setup(g, "core")
    job_setup(g, "governance")
    g.governance_ops = Ops()
    g.extras["gov_job_principal"] = "gaia-sp"
    g.cfg.governance.policy_schema, g.cfg.governance.clear_groups = "acme.policies", ["hr"]
    g.store.insert("gaia_assets", [{"asset_id": table, "in_scope": True}])
    admin = Actor(name=g.admin_principal())
    m = AppModel(g, admin)

    def now():
        return next(r for r in svc.controls(g) if r["kind"] == "mask")

    svc.propose(g, svc.mask(g, table, "email", "redact"), admin, reason="nobody needs the domain")
    first = now()["control_id"]
    assert not any("more than it does now" in w for w in m.controls_to_approve()[0]["warnings"])
    m.approve("gov_control", first)
    svc.apply_approved(g)

    g.cfg.governance.mask_styles = {"email": "email_domain"}
    g.cfg.governance.clear_groups = ["hr", "sales"]
    svc.scan(g)
    row = now()
    assert row["status"] == "proposed" and not svc.behind(g, row) and not svc.follow_choices(g, admin.name)
    more = "This mask will show more than it does now. People in sales will see real values too."
    assert m.controls_to_approve()[0]["warnings"][0] == more
    assert m._control_detail(row)["impact"]["warnings"][0] == more
    m.approve("gov_control", first)
    svc.apply_approved(g)
    row = now()
    assert (row["status"], svc.control_of(row).params["strategy"]) == ("published", "redact")
    assert more not in m._control_detail(row)["impact"]["warnings"]  # in place now: nothing changes any more
    assert "[hidden]" in g.governance_ops.masks["email"].body


@pytest.mark.parametrize("later", [False, True], ids=["read by the app", "read by the job"])
def test_a_mask_that_waits_names_the_people_chosen_last(later) -> None:
    """Who sees real values is changed twice before anybody decides, and then back to what is on the table."""
    import json
    from types import SimpleNamespace

    import slice2_fakes

    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.domain import Actor, audit_context
    from gaia.domain.governance import Control
    from gaia.jobs.core import job_setup
    from gaia.services import governance as svc
    from gaia.services import items
    from gaia.ui.model import AppModel

    g = slice2_fakes.gaia(SQLiteStateStore(":memory:"))
    job_setup(g, "core")
    job_setup(g, "governance")
    g.cfg.governance.policy_schema, g.cfg.governance.clear_groups = "acme.policies", ["ann@x"]
    params = {"strategy": "redact", "clear_groups": ["ann@x"], "groups_from": "settings"}
    c = Control(
        kind="mask", asset_id="acme.crm.t", column_name="NM", params={**params, "function": "acme.policies.m"}
    )
    admin = Actor(name=g.admin_principal())
    m = AppModel(g, admin)

    def now():
        return items.get_current(g.store, "gov_control", c.control_id())

    def choose(who: str):
        g.cfg.governance.clear_groups = [who]
        svc.follow_choices(g, admin.name)
        svc.follow_in_place(g, admin.name)
        return now()

    g.store.insert("gaia_assets", [{"asset_id": c.asset_id, "in_scope": True}])
    g.governance_ops = SimpleNamespace(statements=lambda c, st: [f"MASK FOR {c.params}"])
    st = svc.TableState(asset_id=c.asset_id, table_type="MANAGED")
    st.columns = {"NM": "string"}
    wrote = {"actor": "s", "actor_type": "service", "proposed_by": svc.SCANNER, "rationale": "r"}
    wrote |= {"evidence": [], "confidence": 0.9, "action": "p", "previous": None}
    with pytest.MonkeyPatch.context() as mp, audit_context.bind(audit_context.AuditContext(channel="app")):
        mp.setattr(svc, "deferred", lambda g: later)
        mp.setattr(svc, "placed", lambda g, c: (c, st, []))
        mp.setattr(svc, "_problem_anywhere", lambda *a: None)
        svc._write(g, c, st, **wrote)
        for status in (svc.Status.APPROVED, svc.Status.PUBLISHED):
            items.set_status(g.store, "gov_control", now(), status, actor="s", actor_type="service")
        choose("ben@x")
        row = choose("cat@x")
        said = " ".join(json.loads(row["evidence_json"]))
        assert row["status"] == "proposed" and svc.unchecked(row) == later
        assert "ann@x still sees" in said and "cat@x sees them after it" in said and "ben@x" not in said
        assert [x["waits"] for x in m.still_sees()["old"]] == [True]

        row = choose("ann@x")  # nothing is left to decide
        assert row["status"] == "published" and json.loads(row["params_json"])["clear_groups"] == ["ann@x"]
        assert not m.still_sees()["old"]

        # a change that waits and doesn't end it isn't said to
        g.cfg.governance.clear_groups = ["cat@x"]
        svc.propose_removal(g, c.control_id(), admin, reason="not needed")
        assert [x["waits"] for x in m.still_sees()["old"]] == [False]
