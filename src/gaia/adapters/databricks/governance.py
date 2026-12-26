"""Masks, row filters, table grants, owners and policy tags in Unity Catalog (D-170).

State comes from each catalog's ``information_schema`` in a few statements per catalog. Grants come from ``SHOW
GRANTS``: with MANAGE alone, ``information_schema`` lists only the reader's own grants. ``statements`` is pure
and is also what the local adapter shows.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from gaia.adapters.databricks.sql import SqlRunner, quote_name, string_literal
from gaia.domain.assets import AssetRef
from gaia.domain.governance import (
    PIPELINE_TYPES,
    Control,
    FilterState,
    Grant,
    MaskState,
    Policy,
    TableState,
    base_type,
    text_length,
)
from gaia.domain.scrub import scrub_error

log = logging.getLogger(__name__)


def _principal(name: str) -> str:
    if not name or "`" in name:
        raise ValueError(f"bad principal {name!r}")
    return f"`{name}`"


def _table(asset_id: str) -> str:
    a = AssetRef.parse(asset_id)
    return quote_name(a.catalog, a.schema_, a.table)


def _function(r: dict[str, Any], what: str) -> str:
    """catalog.schema.function, from one full name or from its three parts."""
    name = str(r[f"{what}_name"]).replace("`", "")
    if name.count(".") < 2:
        name = f"{r[f'{what}_catalog']}.{r[f'{what}_schema']}.{name}"
    return name.lower()


def _sees(groups: Any, exempt: Any) -> str:
    """True for a member of ``groups``, a person named in them by email (D-272), or one of GAIA's own principals;
    no group at all sees nothing."""
    named = [str(g) for g in groups or []]
    parts = [f"is_account_group_member({string_literal(g)})" for g in named if "@" not in g]
    if people := [string_literal(g.lower()) for g in named if "@" in g]:
        parts.append(f"lower(session_user()) IN ({', '.join(people)})")
    who = [string_literal(str(p)) for p in exempt or []]
    if who:
        parts.append(f"session_user() IN ({', '.join(who)})")
    return " OR ".join(parts) or "false"


def masked_value(strategy: str, data_type: str) -> str:
    t = base_type(data_type)
    if strategy == "null":
        return f"CAST(NULL AS {data_type})"
    if strategy == "year":
        if t not in ("date", "timestamp", "timestamp_ntz"):
            raise ValueError("Only dates can be cut to the year.")
        return f"CAST(make_date(year(v), 1, 1) AS {data_type})"
    if t not in ("string", "varchar", "char"):
        raise ValueError(f"{strategy} masks work on text columns only.")
    hidden = "CASE WHEN v IS NULL THEN NULL {} ELSE '[hidden]' END"
    if strategy == "redact":
        return hidden.format("").replace("  ", " ")
    if strategy == "last4":  # a short value would be shown whole, so it's hidden
        return hidden.format("WHEN length(v) > 8 THEN concat('****', right(v, 4))")
    if strategy == "email_domain":
        return hidden.format("WHEN instr(v, '@') > 0 THEN concat('***@', substring_index(v, '@', -1))")
    if strategy == "hash":
        return "sha2(v, 256)"
    raise ValueError(f"unknown mask {strategy!r}")


def mask_function(control: Control, data_type: str) -> str:
    p, t = control.params, data_type.upper()  # the same type as the column: a mismatch can fail queries
    masked = masked_value(str(p["strategy"]), t)
    if (n := text_length(data_type)) is not None and p["strategy"] != "null":
        masked = f"CAST(left({masked}, {n}) AS {t})"  # a mask longer than the column would fail every query
    return (
        f"CREATE OR REPLACE FUNCTION {quote_name(*control.function.split('.'))}(v {t}) RETURNS {t} "
        f"RETURN CASE WHEN {_sees(p.get('clear_groups'), p.get('exempt'))} THEN v "
        f"ELSE {masked} END"
    )


def filter_function(control: Control, data_type: str) -> str:
    p = control.params
    parts = [_sees(p.get("full_access_groups"), p.get("exempt"))]
    for r in p.get("rules") or []:
        vals = ", ".join(string_literal(str(v)) for v in r["values"])
        parts.append(
            f"(is_account_group_member({string_literal(str(r['group']))}) AND CAST(v AS STRING) IN ({vals}))"
        )
    cond = " OR ".join(x for x in parts if x != "false") or "false"
    return (
        f"CREATE OR REPLACE FUNCTION {quote_name(*control.function.split('.'))}(v {data_type.upper()}) "
        f"RETURNS BOOLEAN RETURN {cond}"
    )


def statements(control: Control, state: TableState) -> list[str]:
    """The SQL for ``control``. A mask or filter leaves the table before its function is dropped: a table whose
    function is gone can't be read."""
    tbl, p, removing = _table(control.asset_id), control.params, control.operation == "remove"
    # pipeline tables have statements of their own
    kind = state.table_type.upper()
    what = kind.replace("_", " ") if kind in PIPELINE_TYPES else "TABLE"
    if control.kind in ("mask", "row_filter"):
        fn = quote_name(*control.function.split("."))
        if control.kind == "mask":
            col = quote_name(str(state.column(control.column_name) or control.column_name))
            live = state.masks.get(str(control.column_name).lower())
            attached = live is not None and live.function == control.function
            alter = f"ALTER {what} {tbl} ALTER COLUMN {col}"
            if removing:
                return [*([f"{alter} DROP MASK"] if attached else []), f"DROP FUNCTION IF EXISTS {fn}"]
            create = mask_function(control, state.column_type(control.column_name))
            return [create, *([] if attached else [f"{alter} SET MASK {fn}"])]
        f = state.row_filter
        attached = f is not None and f.function == control.function
        if removing:
            return [
                *([f"ALTER TABLE {tbl} DROP ROW FILTER"] if attached else []),
                f"DROP FUNCTION IF EXISTS {fn}",
            ]
        create = filter_function(control, state.column_type(p["column"]))
        on = quote_name(str(state.column(p["column"]) or p["column"]))
        return [create, *([] if attached else [f"ALTER TABLE {tbl} SET ROW FILTER {fn} ON ({on})"])]
    if control.kind == "grant":
        verb, prep = ("REVOKE", "FROM") if removing else ("GRANT", "TO")
        priv = str(p["privilege"]).upper()
        if priv not in ("SELECT", "MODIFY", "ALL PRIVILEGES"):
            raise ValueError(f"bad privilege {priv!r}")
        return [f"{verb} {priv} ON TABLE {tbl} {prep} {_principal(str(p['principal']))}"]
    if control.kind == "owner":
        return [f"ALTER TABLE {tbl} OWNER TO {_principal(str(p['owner']))}"]
    col = quote_name(str(state.column(control.column_name) or control.column_name))
    tag = string_literal(str(p["tag"]))
    if removing:
        return [f"ALTER TABLE {tbl} ALTER COLUMN {col} UNSET TAGS ({tag})"]
    return [
        f"ALTER TABLE {tbl} ALTER COLUMN {col} SET TAGS ({tag} = {string_literal(str(p.get('value') or ''))})"
    ]


class DatabricksGovernanceOps:
    def __init__(self, runner: SqlRunner) -> None:
        self.runner = runner

    def statements(self, control: Control, state: TableState) -> list[str]:
        return statements(control, state)

    def apply(self, control: Control, statements: list[str]) -> None:
        for s in statements:
            self.runner.execute(s)

    def grants(self, asset: AssetRef) -> list[Grant]:
        name = quote_name(asset.catalog, asset.schema_, asset.table)
        out = []
        for raw in self.runner.query(f"SHOW GRANTS ON TABLE {name}"):
            r = {str(k).lower().replace("_", ""): v for k, v in raw.items()}
            out.append(
                Grant(
                    principal=str(r.get("principal") or ""),
                    privilege=str(r.get("actiontype") or "").upper().replace("_", " "),
                    level=str(r.get("objecttype") or "TABLE").upper(),
                )
            )
        return out

    def states(self, assets: list[AssetRef]) -> tuple[dict[str, TableState], dict[str, str]]:
        out: dict[str, TableState] = {}
        errors: dict[str, str] = {}
        by_catalog: dict[str, list[AssetRef]] = defaultdict(list)
        for a in assets:
            by_catalog[a.catalog.lower()].append(a)
        for group in by_catalog.values():
            try:
                found = self._catalog(group[0].catalog, group)
            except Exception as e:  # a table is never reported unprotected because a read failed
                why = scrub_error(e)
                errors |= {a.asset_id.lower(): why for a in group}
                continue
            for a in group:
                st = found.get(a.asset_id.lower())
                if st is None:
                    errors[a.asset_id.lower()] = "Unity Catalog doesn't list this table for Gaia"
                else:
                    out[a.asset_id.lower()] = st
        return out, errors

    def _catalog(self, catalog: str, assets: list[AssetRef]) -> dict[str, TableState]:
        info = f"{quote_name(catalog)}.information_schema"
        schemas = ", ".join(string_literal(s) for s in sorted({a.schema_.lower() for a in assets}))
        only = {(a.schema_.lower(), a.table.lower()): a for a in assets}
        one = f" AND lower({{t}}) = {string_literal(assets[0].table.lower())}" if len(assets) == 1 else ""

        def rows(cols: str, view: str, s: str, t: str, tail: str = "") -> list[tuple[str, dict[str, Any]]]:
            got = self.runner.query(
                f"SELECT {cols}, {s} AS s_, {t} AS t_ FROM {info}.{view} "
                f"WHERE lower({s}) IN ({schemas}){one.format(t=t)}{tail}"
            )
            found = [(only.get((str(r["s_"]).lower(), str(r["t_"]).lower())), r) for r in got]
            return [(a.asset_id.lower(), r) for a, r in found if a is not None]

        out: dict[str, TableState] = {}
        ids = {a.asset_id.lower(): a.asset_id for a in assets}
        for aid, r in rows("table_type, table_owner", "tables", "table_schema", "table_name"):
            out[aid] = TableState(
                asset_id=ids[aid], table_type=str(r["table_type"] or ""), owner=r.get("table_owner")
            )
        for aid, r in rows(
            "column_name, full_data_type",
            "columns",
            "table_schema",
            "table_name",
            " ORDER BY ordinal_position",
        ):
            if aid in out:
                out[aid].columns[str(r["column_name"])] = str(r["full_data_type"])
        fns: set[str] = set()
        for aid, r in self._attached(info, "column_masks", only):
            fn = _function(r, "mask")
            fns.add(fn)
            if aid in out:
                using = r.get("using_columns") or r.get("mask_col_usage")
                out[aid].masks[str(r["column_name"]).lower()] = MaskState(function=fn, using=using or None)
        for aid, r in self._attached(info, "row_filters", only):
            fn = _function(r, "filter")
            fns.add(fn)
            on = str(r.get("target_columns") or r.get("filter_col_usage") or "")
            cols = [c.strip().strip("`") for c in on.split(",") if c.strip()]
            if aid in out:
                out[aid].row_filter = FilterState(function=fn, columns=cols)
        for aid, r in rows("column_name, tag_name, tag_value", "column_tags", "schema_name", "table_name"):
            if aid in out:
                out[aid].tags.setdefault(str(r["column_name"]).lower(), {})[str(r["tag_name"])] = str(
                    r["tag_value"] or ""
                )
        self._bodies(out, fns)
        self._policies(info, catalog, out)
        return out

    def _attached(
        self, info: str, view: str, only: dict[tuple[str, str], AssetRef]
    ) -> list[tuple[str, dict[str, Any]]]:
        """The masks or filters on these tables. Databricks documents one set of column names for the two views
        (``schema_name``, ``mask_catalog``) and workspaces have another (``table_schema``, one full
        ``mask_name``), so all columns are read and either set is understood (D-228)."""
        out = []
        for raw in self.runner.query(f"SELECT * FROM {info}.{view}"):
            r = {str(k).lower(): v for k, v in raw.items()}
            schema = r["table_schema"] if "table_schema" in r else r["schema_name"]
            if a := only.get((str(schema).lower(), str(r["table_name"]).lower())):
                out.append((a.asset_id.lower(), r))
        return out

    def _bodies(self, states: dict[str, TableState], fns: set[str]) -> None:
        homes: dict[tuple[str, str], set[str]] = defaultdict(set)
        for f in fns:
            cat, sch, name = f.split(".", 2)
            homes[(cat, sch)].add(name)
        body: dict[str, str] = {}
        for (cat, sch), names in homes.items():
            try:
                got = self.runner.query(
                    f"SELECT routine_name, routine_definition FROM {quote_name(cat)}.information_schema.routines "
                    f"WHERE lower(routine_schema) = {string_literal(sch)} AND lower(routine_name) IN "
                    f"({', '.join(string_literal(n) for n in sorted(names))})"
                )
            except Exception as e:  # someone else's functions; GAIA can read its own
                log.warning("couldn't read the functions in %s.%s: %s", cat, sch, scrub_error(e))
                continue
            for r in got:
                body[f"{cat}.{sch}.{r['routine_name']}".lower()] = str(r["routine_definition"] or "")
        for st in states.values():
            for m in st.masks.values():
                m.body = body.get(m.function)
            if st.row_filter:
                st.row_filter.body = body.get(st.row_filter.function)

    def _policies(self, info: str, catalog: str, states: dict[str, TableState]) -> None:
        """Tag-based policies on the table, its schema or its catalog. None (unknown) when unreadable."""
        try:
            got = self.runner.query(
                "SELECT policy_name, policy_type, on_securable_type, securable_name, catalog_name, schema_name "
                f"FROM {info}.abac_policy_definitions"
            )
        except Exception as e:
            log.info("couldn't read the access policies of %s: %s", catalog, scrub_error(e))
            return
        for st in states.values():
            a = AssetRef.parse(st.asset_id)
            st.policies = []
            for r in got:
                kind = str(r.get("policy_type") or "").upper().replace(" ", "_").removeprefix("POLICY_TYPE_")
                level = str(r.get("on_securable_type") or "").upper()
                if kind not in ("COLUMN_MASK", "ROW_FILTER"):
                    continue
                if level != "CATALOG" and str(r.get("schema_name") or "").lower() not in (
                    "",
                    a.schema_.lower(),
                ):
                    continue
                name = str(r.get("securable_name") or "").split(".")[-1].lower()
                if level == "TABLE" and name != a.table.lower():
                    continue
                if level == "SCHEMA" and name != a.schema_.lower():
                    continue
                st.policies.append(Policy(name=str(r["policy_name"]), kind=kind, on=level))
