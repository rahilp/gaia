"""The steps of Mapping and KPIs around their review lists (D-176)."""

from __future__ import annotations

import hashlib
import html
import re
import time
from collections.abc import Sequence
from functools import partial
from typing import Any

import pandas as pd
import streamlit as st

from gaia.domain.pipelines import area_name
from gaia.services.mapping.checkwords import NAMES as CHECK_NAMES
from gaia.services.mapping.checkwords import why as why_failed
from gaia.services.semantics import units
from gaia.services.semantics.brief import version_name, without_ids
from gaia.services.semantics.today import say
from gaia.services.semantics.words import version_words
from gaia.ui import asks, desk, handoff, job_status, leaving, need, redraw
from gaia.ui import screens as ui
from gaia.ui.browse import _counted, _filter, _segments, chip, mono, panel_head, status_chip
from gaia.ui.browse import html_table as table
from gaia.ui.layout import bring_into_view
from gaia.ui.model import DONE, PUBLISH_JOB, WAITING, AppModel
from gaia.ui.steps import (
    genie_card,
    in_catalog,
    job_and_numbers,
    job_panel,
    lines,
    loads,
    meta,
    nothing,
    numbers,
    side_job,
    text,
    title,
    totals,
)

e = html.escape


def strip(key: str, words: str, kind: str = "warnstrip") -> Any:
    """One line across the page: ``warnstrip`` for what needs doing first, ``notestrip`` for good to know."""
    row = st.container(key=f"{kind}_{key}", horizontal=True, vertical_alignment="center")
    icon = "warning" if kind == "warnstrip" else "info"
    row.markdown(
        f'<span class="gmi" aria-hidden="true">{icon}</span>&ensp;{words}',
        unsafe_allow_html=True,
        width="stretch",
    )
    return row


def still_open(m: AppModel, pid: str, key: str, waiting: int = 0) -> None:
    """What step 3 still asks, said where the code is written and the table is built: both go on without it."""
    words = [str(x["words"]) for x in m.open_conditions(pid)]
    if not words and not waiting:
        return
    said = []
    if words:
        n = len(words)
        said.append(
            (f"The purpose sets {'a condition' if n == 1 else f'{n} conditions'} that no filter does yet: ")
            + "; ".join(f"“{e(x)}”" for x in words)
            + "."
        )
    if waiting:
        said.append(
            f"{waiting} {'choice is' if waiting == 1 else 'choices are'} still waiting in Review mappings."
        )
    one = len(words) + waiting == 1
    bar = strip(f"open_{key}", " ".join(said) + f" The table is made without {'it' if one else 'them'}.")
    if bar.button(
        "Decide these first" if not one else "Decide this first", key=f"open_go_{key}", type="tertiary"
    ):
        st.session_state["wizard_mapping"] = 2
        st.rerun()


def breaks(html: str) -> str:
    """A long name goes on in the next line after a dot or an underscore, not in the middle of a word."""
    cut = re.sub(r"([._])(?=[^<>]*(<|$))", r"\1<wbr>", html)  # not inside a tag
    return f'<span style="overflow-wrap:break-word">{cut}</span>'


def none_yet(key: str, head: str, says: str) -> None:
    with st.container(key=f"panel_none_{key}"):
        title(head)
        text(says)


def refresh() -> None:
    ui._shut()
    ui._run().clear()
    st.rerun()


# Mapping: the target ----------------------------------------------------------------------------------------
HOW = ["Build it here", "Load an existing table", "Upload a file"]


def mapping_target(m: AppModel, pid: str | None, projects: list[dict[str, Any]]) -> None:
    """The table people need: its name, columns and sources. Saved, it's proposed for (D-063)."""
    ss = st.session_state
    if not m.can_create_mapping_project():
        with st.container(key="panel_target_ro"):
            title("The table you need")
            text(
                "Projects: " + ", ".join(e(p["name"]) for p in projects)
                if projects
                else "An engineer or admin describes the first table."
            )
        return
    new = bool(ss.get("np_open")) or not pid
    if not new and (ss.get("np_loaded") != pid or "np_name" not in ss):
        ui._load_project_form(m, str(pid))
        ss["np_loaded"] = pid
    if new and (was := ss.pop("np_loaded", None)):
        # the form still holds the project that was open here (D-257); a goal that brought its own name keeps it
        names = {str(p["project_id"]): p["name"] for p in m.mapping_projects()}
        if ss.get("np_name") == names.get(str(was)):
            ui._clear_project_form()
            ss.update({k: "" for k in ("np_name", "np_target", "np_desc", "np_goal")})
    if ss.pop("np_back", False):
        ss["np_how"] = HOW[0]
    row = st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute")
    how = _segments(row, HOW, "np_how")
    more = row.container(horizontal=True, width="content")
    if not new:
        if more.button("New project", key="np_new", icon=":material/add:"):
            ui._clear_project_form(blank=True)
            ss["np_open"] = True
            st.rerun()
        with more.popover("Archive"):
            text(
                "Its waiting proposals are turned down (you can reopen them) and jobs skip it. Tables "
                "already created stay."
            )
            if (pipe := m.loads_until_released(str(pid))) is not None:
                live = "prod" in loads(pipe.get("deployed_json"), {})
                text(
                    (
                        f"<b>The pipeline {e(area_name(pipe))} loads this project's table.</b> The next draft of "
                        "the pipeline, which can start automatically, leaves the table out. "
                    )
                    + (
                        (
                            "Until you release that version, production keeps loading it. After that the table stays "
                            "and gets no new rows. "
                        )
                        if live
                        else ""
                    )
                    + "To keep it in the pipeline, restore the project."
                )
            if (
                st.button("Archive this project", key="np_archive")
                and ui._guard(m.set_project_archived, str(pid), True) is not None
            ):
                ss.pop("np_loaded", None)
                ui._run().clear()
                name = next(
                    (str(p["name"]) for p in projects if str(p["project_id"]) == str(pid)), "The project"
                )
                # another project opens in its place, with the same buttons
                ui._done(
                    f"{name} is archived. You can restore it under Archived projects, below the form in step 1."
                )
    elif projects and more.button("Cancel", key="np_cancel"):
        ss["np_open"] = False
        ui._clear_project_form(blank=True)
        st.rerun()
    if how == HOW[1]:
        _from_table(m)
    elif how == HOW[2]:
        _from_file()
    _target_form(m, editing=not new)
    ui._archived_projects(m)


def _take(model: Any) -> None:
    """Fill the form from a target model: an imported table, a file or AI's draft."""
    from gaia.ui.target_form import rows_from_model

    ss = st.session_state
    ss["np_rows"] = rows_from_model(model)
    ss["np_target"] = model.target
    ss["np_desc"] = model.description or ""
    ss["np_list"] = model.one_row_per
    ss["np_grid"] = ss.get("np_grid", 0) + 1


def _take_draft(got: tuple[Any, Any, dict[str, Any]]) -> None:
    """AI's draft, with what it was drafted from: leaving the page empties the fields. What the person wrote stays:
    the table's name, what one row means, and each column they added or changed (D-222)."""
    from gaia.ui.target_form import rows_from_model

    model, call_id, asked = got[:3]
    ss = st.session_state
    named = ss.get("np_named") or {}
    said = {
        k: ss.get(k) or asked[k]
        for k in ("np_target", "np_desc", "np_list", "np_sources", "np_goal")
        # what Gaia filled in itself makes way for the better words of the draft
        if k in ("np_list", "np_sources", "np_goal") or (ss.get(k) or asked[k]) != named.get(k)
    }
    drafted = rows_from_model(model)
    own = asked["rows"]
    names = {str(r["name"]).strip().lower() for r in own}
    _take(model)
    ss["np_rows"] = [*own, *(r for r in drafted if str(r["name"]).lower() not in names)]
    ss["np_drafted"] = drafted
    ss["np_ai_call"] = call_id
    ss["np_notes"] = list(asked.get("notes") or [])
    for k, v in said.items():
        if v:
            ss[k] = v


def _own_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The named columns the person added or changed: all but those still as AI drafted them."""

    def key(r: dict[str, Any]) -> tuple[Any, ...]:
        return (
            *(str(r.get(k) or "").strip() for k in ("name", "type", "description")),
            r.get("required") is True,
            r.get("business_key") is True,
        )

    drafted = {key(r) for r in st.session_state.get("np_drafted") or []}
    return [r for r in rows if key(r) not in drafted]


def _from_table(m: AppModel) -> None:
    from gaia.ui.target_form import check_target

    ss = st.session_state
    with st.container(key="panel_np_existing"):
        title("Load an existing table")
        text("Copies its columns, types, comments and key. The approved code then loads into that table.")
        row = st.container(horizontal=True, vertical_alignment="bottom")
        tbl = row.selectbox(
            "Table",
            m.existing_tables(),
            index=None,
            key="np_existing_in",
            placeholder="Choose a table, or type part of its name",
            accept_new_options=True,
            width=420,
        )
        if need.button(
            "Load its columns", key="np_import", needs=tbl, say="Enter the name of the table first.", on=row
        ):
            res = ui._guard(m.import_target_yaml, tbl)
            model = check_target(res).model if res else None
            if model is not None:
                _take(model)
                ss["np_existing"], ss["np_audit"] = model.existing_table, model.audit_columns
                ss["np_notes"] = m.about_existing(str(model.existing_table))
                ss["np_back"] = True
                st.rerun()


def _from_file() -> None:
    from gaia.ui.target_form import check_target

    ss = st.session_state
    with st.container(key="panel_np_file"):
        title("Upload a file")
        text("Use the same YAML as the mapping export. It fills in the form below.")
        a, b = st.columns(2)
        up = a.file_uploader("Target file (.yaml)", type=["yaml", "yml"], key="np_upload")
        pasted = b.text_area(
            "Or paste it here",
            key="np_paste",
            height=150,
            placeholder="target: customer\ndescription: One row per customer\ncolumns:\n"
            "  - { name: customer_id, type: string, required: true, business_key: true }",
        )
        source = up.getvalue().decode("utf-8", "replace") if up is not None else pasted
        if need.button("Use this file", key="np_load", needs=source, say="Choose a file or paste it first."):
            chk = check_target(source)
            if chk.model is not None and chk.ok:
                _take(chk.model)
                ss["np_existing"], ss["np_audit"] = chk.model.existing_table, chk.model.audit_columns
                ss["np_home"] = chk.model.target_schema
                if chk.model.purpose:
                    ss["np_goal"] = chk.model.purpose
                ss["np_back"] = True
                st.rerun()
            ui._issues([i.message for i in chk.errors])


def _name_it(m: AppModel) -> None:
    """Draft the project's name, the table's name, what one row is and what it is for from the picked tables, in every
    field that is empty or still as Gaia filled it in."""
    ss = st.session_state
    made = m.name_from_sources(list(ss.get("np_sources") or []))
    before = ss.get("np_named") or {}
    for k, v in made.items():
        if not str(ss.get(k) or "").strip() or ss.get(k) == before.get(k):
            ss[k] = v
    ss["np_named"] = made


def _table_from_name() -> None:
    """The new table is called what the person calls the project, until they name the table themselves. AI's draft
    keeps a name that follows theirs."""
    ss = st.session_state
    name = str(ss.get("np_name") or "").strip()
    now = str(ss.get("np_target") or "").strip()
    if not name or now not in ("", ss.get("np_slug"), (ss.get("np_named") or {}).get("np_target")):
        return
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if slug:
        ss["np_target"] = ss["np_slug"] = f"t_{slug}" if slug[0].isdigit() else slug


def _suggested(m: AppModel) -> None:
    """A start to correct instead of an empty form: the things Gaia found in several tables (D-268)."""
    found = m.suggest_targets()
    if not found:
        return

    def use(x: dict[str, Any]) -> None:
        taken = [str(p["name"]) for p in m.mapping_projects()]
        name = ui._free_name(x["name"], taken)
        st.session_state.update(
            np_suggested=name,
            np_name=name,
            np_target=x["target"],
            np_desc=x["one"],
            np_goal=x["for"],
            np_sources=x["sources"],
        )

    with st.container(key="panel_np_suggest"):
        title("Start from a suggestion")
        text("Found in more than one of your tables. Choose one to fill in the form, then edit it.")
        row = st.container(horizontal=True, key="np_suggest_row")
        for i, x in enumerate(found):
            row.button(
                f"{x['name']}, from {len(x['sources'])} tables",
                key=f"np_suggest_{i}",
                on_click=use,
                args=(x,),
                help=", ".join(ui._short(s) for s in x["sources"]),
            )


def _target_form(m: AppModel, *, editing: bool) -> None:
    from gaia.ui.target_form import COLUMNS, TARGET_TYPES, check_target, tidy, unfinished, yaml_from_rows

    ss = st.session_state
    ss.setdefault(
        "np_rows",
        [{"name": "", "type": "string", "required": False, "business_key": False, "description": ""}],
    )
    ss.setdefault("np_grid", 0)
    if not editing and "np_name" not in ss and (kept := ss.get("np_kept")):
        # opening another page drops the fields' state: what was typed comes back (D-228)
        ss.update(kept)
        ss["np_grid"] += 1
    # before the fields are drawn: a drawn field can't be filled in
    desk.take(m, "draft_target", _take_draft)
    # after picking one the others stay, until the person writes a name of their own
    picked = ss.get("np_suggested") and ss.get("np_suggested") == ss.get("np_name")
    if not editing and (picked or not any(ss.get(k) for k in ("np_name", "np_target", "np_sources"))):
        _suggested(m)
    left, right = st.columns([2, 1], gap="medium")
    with left, st.container(key="panel_np_need"):
        title("The table you need")
        a, b = st.columns(2)
        name = a.text_input(
            "Project name",
            key="np_name",
            placeholder="Customer 360",
            disabled=editing,
            on_change=_table_from_name,
            help="Project names can't be changed. Start a new project for a different name."
            if editing
            else None,
        )
        target = b.text_input("Name of the new table", key="np_target", placeholder="customer")
        slot_target = st.container()
        desc = st.text_input("What one row means", key="np_desc", placeholder="One customer")
        purpose = st.text_area(
            "What it is for",
            key="np_goal",
            height=80,
            placeholder="Every customer with their main address, for the sales team.",
        )
    opts = {o["asset_id"]: o for o in m.mapping_source_options()}
    with right, st.container(key="panel_side"):
        title("Fill it from")
        sources = st.multiselect(
            "Source tables",
            list(opts),
            format_func=lambda a: (
                f"{ui._short(a)} (built by Gaia)" if opts.get(a, {}).get("built_by_gaia") else ui._short(a)
            ),
            key="np_sources",
            select_all=False,  # it would come first, and Enter would pick every match (live round 3)
            on_change=None if editing else lambda: _name_it(m),
            placeholder="Find a table",
            help=(
                "Quality is the latest data quality score. Meanings shows how many columns have an "
                "approved meaning. More approved meanings give better proposals."
            ),
        )
        for a in sources:
            if a in opts and (known := ui._source_label(opts[a]).partition(" · ")[2]):
                meta(f"{mono(ui._short(a))}<br>{e(known)}")
        meta(
            "Joins between these tables are found automatically."
            if opts
            else "No tables found yet. Run Meanings, Find and describe first."
        )
        if (found := m.matches_of(sources)) is not None and found[1] in opts:
            what, table_ = found
            text(
                f"Match records already identifies which <b>{e(what)}</b> in these tables are the same. "
                "Without it, one that is in two tables gets two rows."
            )
            st.button(
                "Use the matches",
                key="np_matched",
                icon=":material/join_inner:",
                on_click=lambda: ss.update(np_sources=[*sources, table_]),
            )
        lists = [x for a in sources for x in m.lists_in(a)]
        if ss.get("np_list") and ss["np_list"] not in lists:
            lists.append(ss["np_list"])
        if lists:
            st.selectbox(
                "One row for each item in",
                lists,
                index=None,
                key="np_list",
                format_func=lambda x: ".".join(str(x).split(".")[2:]) if str(x).count(".") > 2 else str(x),
                placeholder="No list: one row for each source row",
                help=(
                    "For a list inside a column, such as order lines. The new table gets a row for each "
                    "item, and none for an empty list."
                ),
            )
        slot_where = st.container()
    with st.container(key="panel_rows_np_cols"):
        slot_head = st.container()
        grid = st.data_editor(
            pd.DataFrame(ss["np_rows"], columns=COLUMNS),
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key=f"np_cols_{ss['np_grid']}",
            column_config={
                # not required=True: the grid then keeps an unfinished row to itself, and nobody hears of it
                "name": st.column_config.TextColumn("Name"),
                "type": st.column_config.SelectboxColumn(
                    "Type",
                    options=TARGET_TYPES
                    + sorted({str(r["type"]) for r in ss["np_rows"] if r.get("type")} - set(TARGET_TYPES)),
                    default="string",
                ),
                "required": st.column_config.CheckboxColumn("Required"),
                "business_key": st.column_config.CheckboxColumn("Identifies a row"),
                "description": st.column_config.TextColumn("What it means", width="large"),
            },
        )
        rows = [tidy(r) for r in grid.to_dict("records")]
        unsaid = unfinished(rows)
        named = [r for r in rows if str(r.get("name") or "").strip()]
        if not editing:
            ss["np_kept"] = {
                **{
                    k: ss[k]
                    for k in ("np_name", "np_target", "np_desc", "np_goal", "np_sources", "np_home")
                    if k in ss
                },
                **({"np_list": ss["np_list"]} if ss.get("np_list") else {}),
                "np_rows": named or ss["np_rows"],
            }
        with slot_where:
            place = _where_created(m, target.strip(), sources, editing=editing)
        yaml = yaml_from_rows(
            target,
            desc,
            rows,
            {
                "purpose": str(purpose or "").strip(),
                "existing_table": ss.get("np_existing"),
                "target_schema": m.said_place(place, sources),
                "audit_columns": ss.get("np_audit"),
                "one_row_per": ss.get("np_list"),
            },
        )
        chk = check_target(yaml)
        with slot_head:
            head = panel_head("np_cols", f"{len(named)} column{'' if len(named) == 1 else 's'}")
        if sources and head.button(
            "Draft the columns with AI",
            key="np_ai",
            icon=":material/auto_awesome:",
            disabled=desk.going(m, "draft_target"),
        ):
            asked: dict[str, Any] = {
                "np_sources": list(sources),
                "np_goal": str(purpose or ""),
                "np_target": target.strip(),
                "np_desc": desc.strip(),
                "np_list": ss.get("np_list"),
                "rows": _own_rows(named),
            }
            goal = str(purpose or name or "")
            gaias = ss.get("np_named") or {}  # not the person's decision, so the draft may choose better ones
            table, one = ("" if asked[k] == gaias.get(k) else asked[k] for k in ("np_target", "np_desc"))

            def draft(_: Any) -> Any:
                model = m.draft_target(asked["np_sources"], goal, table, one)
                asked["notes"] = list(getattr(m, "last_draft_notes", ()))
                return model, getattr(m, "last_draft_call_id", None), asked

            desk.start(m, "draft_target", ui.BUSY["draft_target"], draft)
        with st.container(key="pad_small_np_issues"):
            for says in unsaid:
                st.warning(says, icon=":material/edit:")
            for says in ss.get("np_notes") or []:
                st.info(says, icon=":material/key:" if "identif" in says else ":material/info:")
            by = (
                m.fills_table(str(ss["np_existing"]), str(ss.get("np_loaded") or ""))
                if ss.get("np_existing")
                else None
            )
            if by and st.button(f"Open the project {by['name']}", key="np_open_other", type="primary"):
                ui._clear_project_form(blank=True)
                ss["np_open"], ss["np_made"] = False, by["project_id"]
                ss.pop("np_loaded", None)
                st.rerun()
            for says in m.texts_to_check(str(ss["np_loaded"])) if editing and ss.get("np_loaded") else []:
                st.info(says, icon=":material/edit_note:")
            desk.show(
                m, "draft_target", taken=True
            )  # under the button, not at the top, which is out of sight from here
            if desk.going(m, "draft_target"):
                pass
            elif not named:  # nothing wrong yet: they haven't started on the columns
                meta(
                    "Enter the columns in the table above, or draft them with AI from your source tables."
                    if sources
                    else "Enter the columns in the table above, or choose source tables and draft them with AI."
                )
            else:
                with slot_target:
                    if target.strip():  # an empty name is listed below as still needed
                        ui._issues(chk.at("target"))
                ui._issues(chk.at("columns") + chk.at("column"))
                for w in chk.warnings:
                    st.warning(w.message, icon=":material/key:")
        missing = [
            w
            for w, ok in (
                ("a project name", bool(name.strip())),
                ("at least one source table", bool(sources)),
                (
                    "a name for the new table that Databricks accepts",
                    not (target.strip() and chk.at("target")),
                ),
                (
                    "a name for every column"
                    if named and unsaid
                    else "a name for the new table"
                    if named and not target.strip()
                    else "the columns of the new table",
                    (chk.ok or bool(target.strip() and chk.at("target"))) and not unsaid,
                ),
            )
            if not ok
        ]
        keys = [str(r["name"]) for r in named if r.get("business_key") is True]
        with st.container(
            key="tfoot_np",
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
        ):
            st.markdown(
                '<div class="gaia-meta">'
                + (
                    f"Still needed: {e(', '.join(missing))}."
                    if missing
                    else e(shares)
                    if (
                        shares := m.key_shares(str(ss.get("np_loaded") or ""), tuple(keys)) if editing else ""
                    )
                    else f"{e(' and '.join(keys))} {'together identify' if len(keys) > 1 else 'identifies'} one row."
                    if keys
                    else ""
                )
                + "</div>",
                unsafe_allow_html=True,
                width="content",
            )
            bar = st.container(horizontal=True, width="content")
            ui._download(
                bar,
                "Download YAML",
                lambda: m.download_text("target_yaml", "yaml", f"{target or 'target'}.yaml", yaml),
                f"{target or 'target'}.yaml",
                "text/yaml",
                key="np_dl",
            )
            go = bar.button(
                "Save and propose mappings",
                type="primary",
                key="np_create",
                disabled=bool(missing) or place is None,
            )
    if not go:
        return
    res = ui._guard(m.create_mapping_project, name, yaml, sources, ai_call_id=ss.get("np_ai_call"))
    if not res:
        return
    ui._clear_project_form(blank=True)
    # the picker at the top already drew this run: the new project is picked on the next one
    ss["np_made"], ss["np_open"] = res["project_id"], False
    ss.pop("np_loaded", None)
    ss["wizard_mapping"] = 1  # on to "Propose mappings", where its progress shows
    if res["run_id"]:
        st.toast(f"Saved {res['name']}. Mappings are being proposed.", icon=":material/check_circle:")
    else:
        ss["np_not_deployed"] = True
    st.rerun()


def _where_created(m: AppModel, target: str, sources: Sequence[str], *, editing: bool) -> str | None:
    """Shows where the table goes, and lets people change it. Returns the catalog and schema, "" for an existing
    table, None when there is no place yet."""
    ss = st.session_state
    if ss.get("np_existing"):
        lines([("Loads into", mono(ss["np_existing"]))])
        meta("An existing table. It is loaded only after you approve the code.")
        if st.button("Create a new table instead", key="np_existing_clear", type="tertiary"):
            ss.pop("np_existing", None)
            ss.pop("np_audit", None)
            st.rerun()
        return ""
    try:
        usual = m.target_location("x", sources).removesuffix(".x")
        kept = str(ss.get("np_home") or "")
        # its own key for each suggestion, so other source tables bring their own place
        chosen = ui._pick("Where the table goes", "schemas", kept or usual, f"np_place_{kept or usual}")
        place = m.target_location(target, sources, chosen)
    except ValueError as x:
        st.error(ui._err(x), icon=":material/block:")
        return None
    schema = chosen or usual
    ss["np_home"] = schema if schema != usual else None
    if target:
        lines([("Creates", breaks(mono(place)))])
        if taken := m.name_taken(place, str(ss.get("np_loaded") or "") if editing else ""):
            st.warning(taken, icon=":material/table:")
        for old in m.built_elsewhere(str(ss.get("np_loaded") or ""), place) if editing else []:
            st.warning(
                f"This project built {old} before. That table keeps its rows but is no longer updated.",
                icon=":material/table:",
            )
    meta("Nothing is created until you approve the code. The schema has to exist by then.")
    return schema


# Mapping: propose, code, build ------------------------------------------------------------------------------
PROPOSE_STATE = {
    "queued": ("Waiting to start", "mid"),
    "running": ("Running", "mid"),
    "done": ("Finished", "hi"),
    "failed": ("Failed", "lo"),
    "not_deployed": ("Couldn't start", "lo"),
}


def not_all(m: AppModel, problems: Sequence[str], some: bool) -> None:
    """What the last proposal couldn't do for this table, and what to do about it."""
    text(
        "<b>Gaia couldn't do all of this.</b> "
        + (
            "The columns below are drafted, and what is missing is here."
            if some
            else "No column is matched yet, and nothing you approved was changed."
        )
    )
    for x in problems[:5]:
        meta(e(ui._err(x)))
    meta(
        "Choose Propose mappings again to try once more. If it stops in the same place, show this to the engineer who "
        "looks after Gaia."
        if m.can_run_jobs()
        else "An engineer or admin can propose the mappings again."
    )


def mapping_propose(m: AppModel, pid: str | None) -> None:
    if not pid:
        none_yet("propose", "No project yet", "Describe the table you need first.")
        return
    ui._impact(m, pid)
    w = m.mapping_workbench(pid)
    maps, joins = [[r for r in w[k] if r["status"] != "rejected"] for k in ("mappings", "joins")]
    state = m.propose_status(pid)
    left, right = job_and_numbers()
    with left, st.container(key="panel_job_propose"):
        title("Propose mappings")
        text(
            "Matches each column to a source column, using approved meanings and real values, and "
            "works out the joins."
        )
        params: job_status.Params = {"project": pid}
        now = job_status.state(m, "gaia-map-propose", params)
        if state["state"] in ("queued", "running") and now.state == job_status.FAILED:
            state = {**state, "state": "failed", "detail": now.detail}  # as the Jobs page says it
        live = state["state"] in ("queued", "running") or now.busy
        row = st.container(horizontal=True, vertical_alignment="center", key="jobrow_propose")
        if (
            m.can_run_jobs()
            and row.button(
                "Propose mappings again" if maps else "Propose mappings",
                key=f"repropose_{pid}",
                type="primary",
                icon=":material/play_circle:",
                disabled=live,
            )
            and ui._guard(m.propose_project, pid) is not None
        ):
            st.rerun()
        word, cls = PROPOSE_STATE.get(state["state"], ("", ""))
        problems = [] if live else state.get("problems") or []
        if problems and state["state"] == "done":
            word, cls = ("Finished in part", "mid") if maps else ("Couldn't finish", "lo")
        waits = live and (now.waits or state["state"] == "queued")
        if waits:
            word, cls = PROPOSE_STATE["queued"]
        # when it ended, which can be many minutes after somebody asked for it
        at = now.at if not live and now.at and state["state"] in ("done", "failed") else None
        row.markdown(
            f'<div class="gaia-meta">{"" if live else "Last run: "}{chip(word, cls)} '
            f"{'' if not live else 'asked ' if waits else 'started '}"
            f"{e(ui._near(at or (now.began if live and not waits else None) or state.get('requested_at')))}</div>"
            if word
            else "",
            unsafe_allow_html=True,
            width="content",
        )
        if state["state"] == "not_deployed":
            st.warning(str(state.get("detail") or ""))
        elif state["state"] == "failed" and state.get("detail"):
            with st.expander("What went wrong"):
                st.code(ui._err(str(state["detail"])), language=None, wrap_lines=True)
        if problems:
            not_all(m, problems, bool(maps))
        if now.busy:
            job_status.busy_note(now)
        job_status.watch(m, {"gaia-map-propose": params})
        st.markdown(
            '<div class="panel-foot"><span>Approved work stays. You are asked again only when a new '
            "join changes what it counts.</span></div>",
            unsafe_allow_html=True,
        )
    every = [*maps, *joins]
    with right:
        numbers(
            "propose",
            "Results so far",
            [
                ("Columns to fill", len(w["targets"])),
                ("Matched", len([r for r in maps if r.get("transform_type") != "unmapped"])),
                ("Joins found", len(joins)),
                ("Mappings and joins approved", len([r for r in every if r["status"] in DONE])),
                # the same number as the next step: row filters and the like wait there too
                ("Waiting in the next step", m.mapping_waiting(pid)),
            ]
            if every
            else [],
        )


# the checks every table gets; the others are listed when they ran
ALWAYS = ("compiles", "row_count", "required_not_null", "types", "business_key_unique", "reconciliation")
CHECKS = list(CHECK_NAMES.items())


def _report(art: dict[str, Any] | None) -> dict[str, Any]:
    return loads((art or {}).get("validation_report_json"), {})


def fix_key(m: AppModel, pid: str, key: str) -> None:
    """The key that was saved doesn't identify one row, and Gaia knows which column is missing: said where the person
    is, with one button."""
    gap = m.key_gap(pid)
    if gap is None:
        return
    what = " and ".join(gap.missing)
    bar = strip(
        f"key_{key}",
        f"{e(' and '.join(gap.key))} doesn't uniquely identify rows of "
        f"{e(ui._short(gap.asset_id))}: the same value covers several rows. Together with "
        f"{e(what)}, each row is unique. Gaia recommends adding it to what identifies a row.",
    )
    if not m.can_create_mapping_project() or m.read_only():
        return
    # the same answers as on the card about the table's rows, which isn't shown beside this (``key_card``)
    if (
        (card := m.key_card(pid))
        and bar.button("Keep the key as it is", key=f"key_keep_{key}", type="tertiary")
        and ui._guard(m.reject, "map_branch", card, "The key stays as it is.") is not None
    ):
        ui._run().clear()
        ui._done("The key stays as it is.")
    if (
        bar.button(f"Add {what}", key=f"key_fix_{key}", type="tertiary")
        and ui._guard(m.fix_target, pid, key=True) is not None
    ):
        ui._run().clear()
        ui._done(f"{what} is now part of what identifies a row. Mappings are being proposed again.")


def mapping_code(m: AppModel, pid: str | None) -> None:
    if not pid:
        none_yet("code", "No project yet", "Describe the table you need first.")
        return
    w = m.mapping_workbench(pid)
    fix_key(m, pid, "code")
    waiting = [r for r in [*w["mappings"], *w["joins"]] if r["status"] in WAITING]
    held = len(waiting) + m.mapping_choices_waiting(pid)
    fixes = m.code_fixes(pid)
    if fixes:
        n = len(fixes)
        strip(
            "codefix",
            f"Gaia changed {n} mapping{'' if n == 1 else 's'} so the code passes its checks. Approve "
            f"{'it' if n == 1 else 'them'}, then the code is written again.",
        )
        ids = {str(r["mapping_id"]) for r in fixes}
        ui._review_list(m, ["mapping"], "wiz_codefix", keep=lambda r: str(r["item_id"]) in ids)
    elif n := held:
        what = "mapping" if len(waiting) == n else "choice about this table"
        many = "mappings" if len(waiting) == n else "choices about this table"
        bar = strip(
            "codewait",
            (
                f"{n} {f'{what} is' if n == 1 else f'{many} are'} still waiting. The code is written once "
                f"{'it is' if n == 1 else 'they are'} decided."
            )
            + (
                (
                    f" {codes} code list{' waits' if codes == 1 else 's wait'} there too. The code needs the "
                    "ones its mappings use."
                )
                if (codes := m.code_lists_waiting(pid))
                else ""
            ),
        )
        if bar.button("Review them first", key="code_review", type="tertiary"):
            st.session_state["wizard_mapping"] = 2
            st.rerun()
    still_open(m, pid, "code")
    art = next(iter(w["artifacts"]), None)
    old = bool(art) and m.code_behind(pid)
    if old:
        _old_code(m, pid, here=True)
    checks = _report(art).get("checks") or {}
    left, right = st.columns([2, 1], gap="medium")
    with left, st.container(key="panel_rows_code"):
        head = panel_head("code", "The code before your change" if old else "The code that will run")
        if art:
            with st.container(key="pad_code"):
                _code(m, art, pid, head)
        else:
            nothing("code", "No code yet. It is written from the approved mappings and joins.")
    with right, st.container(key="panel_side"):
        title("Checks of the code before your change" if old else "Checks before the table is built")
        lines((label, _checked(checks.get(k))) for k, label in CHECKS if k in (checks if art else ALWAYS))
        going = job_status.state(m, "gaia-map-codegen", {"project": pid}).busy
        failed = [why_failed(k, c) for k, c in checks.items() if not c.get("ok")]
        if failed and not going:  # a new try is on its way: the last one's reason would read as its result
            st.markdown(
                '<div class="gaia-why-failed"><b>Why it failed</b><br>'
                + "<br>".join(e(x) for x in failed if x)
                + "</div>",
                unsafe_allow_html=True,
            )
            blank = m.blank_required(pid)
            if blank and m.can_create_mapping_project() and not m.read_only():
                them = "it" if len(blank) == 1 else "them"
                text(
                    f"Gaia recommends: {e(', '.join(blank))} can be empty in the source, so don't make {them} "
                    "required. The rows then stay, with a blank value."
                )
                if (
                    st.button(
                        f"Make {them} optional",
                        key="map_optional",
                        type="primary",
                        width="stretch",
                    )
                    and ui._guard(m.fix_target, pid, optional=blank) is not None
                ):
                    ui._run().clear()
                    ui._done(f"{', '.join(blank)} can now be empty. The code is being rewritten and checked.")
            elif m.key_gap(pid) is None:
                meta(
                    "Change the mapping it names under Review mappings, or the column in step 1. The code is "
                    "then rewritten and checked."
                )
        if m.can_run_jobs():
            job, params = "gaia-map-codegen", {"project": pid}
            if (
                job_status.button(
                    m,
                    job,
                    "Generate and check",
                    key="map_generate",
                    params=params,
                    type="primary",
                    width="stretch",
                    disabled=held > 0,
                    help="Decide the waiting items first." if held else None,
                )
                and (run := ui._guard(m.generate_code, pid)) is not None
            ):
                job_status.started(run, "generating and checking the code")
            now = job_status.line(m, job, params=params)
            job_status.busy_note(now)
            job_status.went_wrong(m, now)
            job_status.watch(m, {job: params})
            why = (m.last_stats("gaia-map-codegen").get("waiting") or {}).get(str(m.project(pid)["name"]))
            if why and not now.busy and (old or not art) and not waiting:
                fix = m.grouping_fix(pid) if any("aggregation:" in str(x) for x in why) else None
                if fix is not None:
                    leaving.regroup_words(fix)
                    if st.button(
                        "Change the grouping", key="map_regroup", type="primary", width="stretch"
                    ) and (ui._guard(m.fix_grouping, pid) is not None):
                        ui._done("Grouping changed. The code is being rewritten.")
                for x in why if fix is None else []:
                    meta(e(str(x)))
        meta("Checks only read your data. No table is created.")


def _old_code(m: AppModel, pid: str, here: bool = False) -> None:
    """A mapping changed after this code was written: what is on the page is about the old one (D-263)."""
    going = job_status.state(m, "gaia-map-codegen", {"project": pid}).busy
    strip(
        "code_old",
        ("A mapping was changed after this code was written, so the code and its checks are out of date. ")
        + (
            "It is being rewritten. You approve the new version in the next step."
            if going
            else "Choose <b>Generate and check</b> to write it again."
            if here
            else "Choose <b>Generate and check</b> in the step Generate code to write it again."
        ),
    )


def _checked(c: dict[str, Any] | None) -> str:
    return (
        '<span class="gaia-meta">Not run</span>'
        if c is None
        else chip("Passed", "hi")
        if c.get("ok")
        else chip("Failed", "lo")
    )


def _code(m: AppModel, art: dict[str, Any], pid: str, where: Any = None) -> None:
    """The generated code as this person may see it (values in it are hidden without the right to see them)."""
    d = m.item("map_artifact", str(art["artifact_id"]))
    code = str(d["row"].get("code") or "")
    if d.get("code_withheld"):
        st.info(d["code_withheld"], icon=":material/visibility_off:")
    if where is not None:
        name = f"{art['target_entity']}.py"
        ui._download(
            where,
            "Download",
            lambda: m.download_mapping_code(str(art["artifact_id"])),
            name,
            "text/x-python",
            key=f"code_dl_{pid}",
            icon=":material/download:",
        )
    st.code(code, language="python", height=460)


def _compared(checks: dict[str, Any], grouped: bool = False) -> list[tuple[str, str, str, str]]:
    """The source's numbers beside the new table's. ``reconciliation`` adds up each amount by month. ``grouped``:
    several source rows become one, so the row counts are of the groups."""
    out = []
    rows = checks.get("row_count") or {}
    if rows.get("driving_rows") is not None:
        a, b = int(rows["driving_rows"]), int(rows.get("target_rows") or 0)
        word = "Same" if a == b else f"{abs(a - b):,} {'fewer' if b < a else 'more'}"
        if rows.get("source_rows") is not None:
            out.append(("Rows before grouping", f"{int(rows['source_rows']):,}", "", ""))
        out.append(
            (
                "Rows after grouping" if grouped or rows.get("source_rows") is not None else "Rows",
                f"{a:,}",
                f"{b:,}",
                chip(word, "hi" if rows.get("ok") else "lo"),
            )
        )
        if left_out := int(rows.get("left_out_by_joins") or 0):
            # an inner join someone approved leaves out the rows without a match: meant, so not a difference
            by = " and ".join(str(x) for x in rows.get("left_out_by") or []) or "an approved join"
            out.append(
                (
                    f"Left out by {e(by)}",
                    f"{left_out:,} of {int(rows.get('main_rows') or 0):,}",
                    "",
                    chip("As approved", "hi"),
                )
            )
    out += _copies_compared(checks)
    rec = checks.get("reconciliation") or {}
    if k := rec.get("distinct_keys"):
        a, b = int(k["source"]), int(k["target"])
        left = int(k.get("left_out_by_null_policy") or 0)
        word = "Same" if a == b else f"{left:,} without a key" if a - left == b else "Different"
        out.append(("Different keys", f"{a:,}", f"{b:,}", chip(word, "hi" if a - left == b else "lo")))
    sums: dict[str, list[Any]] = {}
    for r in rec.get("amounts") or []:
        s = sums.setdefault(str(r["column"]), [0.0, 0.0, True])
        s[0] += float(r["source"] or 0)
        s[1] += float(r["target"] or 0)
        s[2] = s[2] and bool(r["ok"])
    for col, (a, b, ok) in sums.items():
        word = "Same" if round(a, 2) == round(b, 2) else "Close enough" if ok else "Different"
        out.append((_total_name(col), f"{a:,.2f}", f"{b:,.2f}", chip(word, "hi" if ok else "lo")))
    for r in rec.get("raw") or []:
        was, now = float(r["source"]), float(r["target"])
        if round(was, 2) != round(now, 2):
            word = f"The formula {'adds' if now > was else 'takes off'} {abs(now - was):,.2f}"
            name = f"{_total_name(str(r['column']))}, before its formula"
            out.append((e(name), f"{was:,.2f}", f"{now:,.2f}", chip(word, "mid")))
    return out


def _copies_compared(checks: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Exact copies in the source: whether the new table counts them, and each total without them."""
    out = []
    for t in (checks.get("copies") or {}).get("tables") or []:
        name, n, gone = str(t["asset"]).split(".")[-1], int(t["copies"]), bool(t["left_out"])
        said = chip("Left out, as decided", "hi") if gone else chip("Counted, as decided", "mid")
        out.append((f"Exact copies of rows in {e(name)}", f"{n:,} of {int(t['rows']):,}", "", said))
        for a in t.get("amounts") or []:
            more = float(a["with_copies"]) - float(a["without_copies"])
            if round(more, 2):
                now = "" if gone else f"{a['with_copies']:,.2f}"
                word = f"The copies {'would add' if gone else 'add'} {more:,.2f}"
                out.append(
                    (
                        f"{_total_name(str(a['column']))} without the copies",
                        f"{a['without_copies']:,.2f}",
                        now,
                        chip(word, "hi" if gone else "mid"),
                    )
                )
    return out


def _not_added(checks: dict[str, Any]) -> str:
    """Why an amount of a summary has no total above: it stands once for several source rows."""
    cols = [str(c) for c in (checks.get("reconciliation") or {}).get("not_added") or []]
    if not cols:
        return ""
    many = len(cols) > 1
    return (
        f"{', '.join(cols)} {'have' if many else 'has'} no total here. One row of the new table takes "
        f"{'them' if many else 'it'} from several source rows, so the source's total would count "
        f"{'them' if many else 'it'} more than once. Gaia compared {'them' if many else 'it'} row by row instead."
    )


def _total_name(col: str) -> str:
    """ "Total discount amount" for ``discount_amount``, and for ``total_discount_amount``."""
    words = col.replace("_", " ")
    said = words.lower().startswith("total ") or words.lower().endswith(" total")
    return words.capitalize() if said else f"Total {words}"


MANY_BLANKS = 0.2  # of a column's rows: worth a look before anyone builds the table


def _blanks(rep: dict[str, Any], least: float = 0.0) -> list[tuple[str, float]]:
    """The columns of the new table with rows that have no value, and the share of them; most first."""
    rates = rep.get("column_null_rates") or {}
    got = [(str(c), float(x)) for c, x in rates.items() if float(x) > 0 and float(x) >= least]
    return sorted(got, key=lambda x: -x[1])


def blanks_first(rep: dict[str, Any]) -> str:
    """Said before anyone approves: "total_refund_amount is blank in 44% of rows". A blank total often means none,
    and the table would leave each reader to guess."""
    many = _blanks(rep, MANY_BLANKS)
    if not many:
        return ""
    said = [f"<b>{e(c)}</b> {'in every row' if x >= 1 else f'in {x:.0%} of rows'}" for c, x in many[:4]]
    more = f", and {len(many) - 4} more" if len(many) > 4 else ""
    return (
        f"The new table has blanks: {', '.join(said)}{more}. Gaia recommends checking that they "
        "are correct. If a blank should be 0 or another value, change the mapping first, for "
        "example with COALESCE."
    )


def code_report(rep: dict[str, Any], entity: str = "") -> None:
    """What Gaia found when it tried the code, for reading: the checks, the numbers, blanks and rows left out."""
    checks = rep.get("checks") or {}
    ui._part("Checks")
    lines((label, _checked(checks[k])) for k, label in CHECKS if k in checks)
    for said in [why_failed(k, c) for k, c in checks.items() if not c.get("ok")]:
        if said:
            meta(e(said))
    if rows := _compared(checks):
        ui._part("The source beside the new table")
        st.markdown(
            table(["What is compared", "Source", "New table", "Result"], rows, right=(1, 2)),
            unsafe_allow_html=True,
        )
        if said := _sampled(checks):
            meta(e(said))
    if out := [x for x in rep.get("left_out") or [] if x.get("rows")]:
        ui._part("Rows left out")
        lines((str(x["why"]), f"{int(x['rows']):,} rows" if x["rows"] != 1 else "1 row") for x in out)
    if rep.get("column_null_rates") is not None:
        ui._part("Blanks")
        lines((c, "Blank in every row" if x >= 1 else f"{x:.1%} of rows") for c, x in _blanks(rep))
        if not _blanks(rep):
            meta("Every column has a value in every row.")
    if rep.get("warnings"):
        ui._part("Good to know")
        for x in rep["warnings"]:
            meta(e(str(x)))
    if rep.get("select_sql"):
        with st.expander("The SQL that was tested"):
            st.code(str(rep["select_sql"]), language="sql", wrap_lines=True)


def _sampled(checks: dict[str, Any]) -> str:
    s = (checks.get("reconciliation") or {}).get("sample")
    if not s:
        return ""
    off = [*(f"{c} differs in {n}" for c, n in (s.get("mismatches") or {}).items())]
    if s.get("keys_not_in_source"):
        off.append(f"{s['keys_not_in_source']} aren't in the source")
    return f"{s['rows']} rows compared side by side: " + ("; ".join(off) + "." if off else "all match.")


def mapping_build(m: AppModel, pid: str | None, name: str) -> None:
    if not pid:
        none_yet("build", "No project yet", "Describe the table you need first.")
        return
    w = m.mapping_workbench(pid)
    art = next(iter(w["artifacts"]), None)
    if not art:
        with st.container(key="panel_nobuild"):
            title("Nothing to build yet")
            text("Generate the code first, then review and approve it here.")
            if st.button("Generate code", key="build_back"):
                st.session_state["wizard_mapping"] = 3
                st.rerun()
        return
    rep = _report(art)
    checks = rep.get("checks") or {}
    old = m.code_behind(pid)
    if old:
        _old_code(m, pid)
    asked = [r for r in [*w["mappings"], *w["joins"]] if r["status"] in WAITING]
    still_open(m, pid, "build", len(asked) + m.mapping_choices_waiting(pid))
    if ask := (rep.get("repair") or {}).get("question"):
        strip("build_ask", f"The failed check couldn't be fixed automatically. {e(str(ask))}")
    if not old and str(art["status"]) in WAITING and (blank := blanks_first(rep)):
        strip("build_blanks", blank)
    left, right = st.columns([2, 1], gap="medium")
    with left:
        if not old and (diff := m.code_changes(pid)):
            with st.container(key="panel_build_changes"):
                title("What changes in the table")
                meta(
                    (
                        f"Compared with the code that built it {e(ui._near(diff['at']))}. The rows it leaves out "
                        "are below, and are shown again before you approve."
                    )
                    if diff["said"]
                    else f"Nothing changes compared with the code that built it {e(ui._near(diff['at']))}."
                )
                for x in diff["said"]:
                    text(f"{e(x[:1].upper() + x[1:] if ' ' in x.split('_')[0] else x)}.")
        with st.container(key="panel_rows_compare"):
            panel_head("compare", "The source beside the new table")
            rows = _compared(checks, bool(w.get("grouping")))
            if rows:
                st.markdown(
                    table(["What is compared", "Source", "New table", "Result"], rows, right=(1, 2)),
                    unsafe_allow_html=True,
                )
            else:
                nothing("compare", "The numbers couldn't be compared. See the checks on the previous step.")
            if once := _not_added(checks):
                with st.container(key="pad_small_not_added"):
                    meta(e(once))
            if out := [x for x in rep.get("left_out") or [] if x.get("rows")]:
                with st.container(key="pad_left_out"):
                    text("<b>Rows that won't be in the new table</b>")
                    lines(
                        (str(x["why"]), f"{int(x['rows']):,} row{'' if x['rows'] == 1 else 's'}") for x in out
                    )
            with st.container(
                key="tfoot_compare",
                horizontal=True,
                vertical_alignment="center",
                horizontal_alignment="distribute",
            ):
                if said := _sampled(checks):  # an empty line would push the buttons to the right
                    st.markdown(
                        f'<div class="gaia-meta">{e(said)}</div>', unsafe_allow_html=True, width="content"
                    )
                ui._mapping_document(m, pid, name)
        err = (checks.get("reconciliation") or {}).get("error")
        if err:
            st.error(ui._err(str(err)))
        amounts = (checks.get("reconciliation") or {}).get("amounts")
        if amounts:
            monthly = any(str(r.get("period")) != "all" for r in amounts)
            with st.expander("Totals by month" if monthly else "Totals side by side"):
                ui._reconciliation(rep)
        with st.expander("Read the code"):
            _code(m, art, pid)
    with right, st.container(key="panel_side"):
        _build_decision(m, art, checks)


def _runs_as(m: AppModel) -> str:
    cache = ui._run()
    if "job_principal" not in cache:
        try:
            cache["job_principal"] = m.job_principal()
        except Exception:  # the app may not be allowed to read the job
            cache["job_principal"] = ""
    return str(cache["job_principal"])


def _keep_loaded(m: AppModel, project_id: str) -> None:
    """The next step of a built table: a pipeline, so that it doesn't stay as it was on the day it was built."""
    if "pipelines" not in m.installed():
        return
    if (p := m.pipeline_of(project_id)) is not None:
        live = m.runs_in_production(str(p["pipeline_id"]), project_id)
        named = f"<b>{e(str(p.get('name') or p['pipeline_id']))}</b>"
        text(
            f"The pipeline {named} was retired, so nothing new is released for this table."
            if p["status"] == "retired"
            else f"The pipeline {named} keeps this table loaded."
            if live
            else (
                f"This table is in the pipeline {named}. It loads new rows once this version of the "
                "pipeline is released."
            )
        )
        if st.button("Open its pipeline", key="build_pipe", width="stretch"):
            st.session_state["pipe_next"] = str(p["pipeline_id"])
            ui._open_step("Pipelines")
        return
    text("<b>Next: keep it loaded.</b> The table has today's rows only. A pipeline adds new ones.")
    if job_status.state(m, "gaia-pipe-draft").busy:
        meta("Pipeline code is being written. It will appear under Pipelines.")
        if st.button("Go to Pipelines", key="build_pipes", width="stretch"):
            ui._open_step("Pipelines")
        job_status.watch(m, {"gaia-pipe-draft": None})
    elif m.can_run_jobs() and not m.read_only():
        if (
            st.button("Put it in a pipeline", key="build_pipe", type="primary", width="stretch")
            and ui._guard(m.start_job, "gaia-pipe-draft", again=True) is not None
        ):
            ui._run().clear()
            ui._done("Started. Approve the pipeline under Pipelines when it is ready.")
        meta("Gaia writes the code. Nothing runs until you approve it.")
    else:
        meta("An engineer or admin can draft it under Pipelines.")


LOOK_AGAIN_S = 15
LOOK_UNTIL_S = 3600


def _until_built(m: AppModel, aid: str) -> None:
    """The run writes the table long before the run itself ends, so the page looks at the code's own status."""

    since = time.monotonic()

    @st.fragment(run_every=LOOK_AGAIN_S)
    def look() -> None:
        if time.monotonic() - since > LOOK_UNTIL_S:
            return  # a run that died without a word must not keep the warehouse awake
        row = m.review.get("map_artifact", aid)
        if row.get("status") != "approved" or row.get("publish_error"):
            ui._run().clear()
            st.rerun()

    look()


def _waits_for_build(m: AppModel, art: dict[str, Any]) -> str:
    """An approved table that isn't there yet: which run makes it, whether that one started, and how long it takes."""
    now = job_status.state(m, PUBLISH_JOB)
    name = ui.JOB_TITLES.get(PUBLISH_JOB, PUBLISH_JOB)
    said = f"Approved {ui._near(art.get('reviewed_at'))}. The run “{name}” builds the table"
    if not now.busy:
        return f"{said}, and it starts by itself in a moment."
    since = f" since {job_status.clock(now.began or now.at).removeprefix('today, ')}" if now.at else ""
    said += f". It waits{since} for its turn." if now.waits else f" and is running{since}."
    return f"{said} {job_status.how_long(m, now)} This page shows it when the table is there."


def _build_decision(m: AppModel, art: dict[str, Any], checks: dict[str, Any]) -> None:
    aid, status = str(art["artifact_id"]), str(art["status"])
    waiting = status in WAITING
    title("Approve and build" if waiting else "Built" if status == "published" else "Decided")
    n = (checks.get("row_count") or {}).get("target_rows")
    lines(
        [
            (
                "Replaces" if m.built_before(str(art["project_id"])) else "Creates",
                mono(ui._short(art["target_object"])),
            ),
            ("Rows", f"About {int(n):,}" if n is not None else ""),
            ("Runs as", e(_runs_as(m))),
            ("Status", "" if waiting else status_chip(status)),
            (
                "Sent back by" if status == "rejected" else "Approved by",
                "" if waiting else e(str(art.get("reviewer") or "")),
            ),
        ]
    )
    if art.get("publish_error"):
        st.error(ui._err(str(art["publish_error"]))[:600])
    if m.build_stopped(art):
        text(
            "The table isn't built yet, and nothing is building it now. "
            + (
                "See the message above. Try again once the problem is fixed."
                if art.get("publish_error")
                else "The run that builds it stopped too early or didn't start."
            )
        )
        if (
            m.can_run_jobs()
            and st.button("Build it again", key=f"build_again_{aid}", type="primary", width="stretch")
            and ui._guard(m.start_job, PUBLISH_JOB, again=True) is not None
        ):
            ui._run().clear()
            ui._done("The table will be built in a few minutes.")
    elif not waiting:
        meta(
            f"Built {e(ui._near(art.get('published_at')))}. New code comes back here for approval."
            if status == "published"
            else e(_waits_for_build(m, art))
            if status == "approved"
            else e(str(art.get("review_note") or ""))
        )
        if status == "approved" and not art.get("publish_error"):
            _until_built(m, aid)
        if status == "rejected":
            text(
                (
                    "Change the mappings in the step Review mappings, then generate the code again for "
                    "approval here."
                )
                + (" Until then the table stays as it is." if m.built_before(str(art["project_id"])) else "")
            )
        if status == "published":
            _keep_loaded(m, str(art["project_id"]))
        if st.button("Open the full page", key=f"build_open_{aid}", type="tertiary"):
            ui._open_item("map_artifact", aid)
        return
    if m.read_only():
        return
    ask = asks.ask_for("map_artifact", art)
    if ask:
        st.markdown(asks.head(ask), unsafe_allow_html=True)
    if not m.review.may(m.actor, art, "map_artifact", "approve"):
        st.markdown(asks.waits_for(art, m.is_me), unsafe_allow_html=True)
        return
    failed = art.get("validation_status") != "passed"  # the writer never builds code whose checks failed
    if failed:
        who = str(art.get("assigned_to") or "")
        meta(
            (
                "A check failed, so this table can't be built. The previous step, Generate code, shows "
                "what is wrong and what to change."
            )
            + (f" {e(who)} can also send it back with a note." if "@" in who else "")
        )
    read = st.checkbox("I have read the code", key=f"build_read_{aid}", disabled=failed)
    if (
        st.button(
            "Approve and build",
            key=f"build_ok_{aid}",
            type="primary",
            width="stretch",
            disabled=failed or not read or m.code_behind(str(art["project_id"])),
        )
        and ui._guard(m.approve, "map_artifact", aid) is not None
    ):
        ui._run().clear()
        ui._done("Approved. The table will be built in a few minutes.")
    with st.popover("Send back with a note", width="stretch"):
        why = st.text_area("What should change", key=f"build_why_{aid}", height=80)
        if (
            need.button("Send back", key=f"build_no_{aid}", needs=why)
            and ui._guard(m.reject, "map_artifact", aid, why) is not None
        ):
            ui._run().clear()
            ui._done("Sent back. Change the mappings, then generate the code again.")


# KPIs -------------------------------------------------------------------------------------------------------
def kpi_find(m: AppModel, lib: dict[str, Any]) -> None:
    left, right = job_and_numbers()
    with left:
        job_panel(
            m,
            "gaia-kpi-discover",
            "Find KPIs",
            "Reads the calculations in queries and dashboards, and groups the versions of each KPI "
            "for you to choose from.",
            "Find KPIs now",
            "New KPIs appear under Choose versions.",
        )
    did = m.last_stats("gaia-kpi-discover")
    found = m.g.store.select("gaia_kpi_candidates", {"is_current": True})
    with right:
        numbers(
            "kpi",
            "Results so far",
            [
                ("Queries read by the last run", did.get("statements")),
                ("KPIs found in them", len(found)),
                ("With more than one version", sum(len(loads(c["variants_json"], [])) > 1 for c in found)),
                ("Waiting for a choice", len(lib["candidates"])),
                (
                    "Official, with the ones added by hand",
                    sum(k["status"] in ("approved", "published", "drifted") for k in lib["kpis"])
                    + len(lib.get("in_use") or []),
                ),
            ]
            if found or did
            else [],
        )


def kpi_choose(m: AppModel, lib: dict[str, Any]) -> None:
    ss, todo = st.session_state, lib["candidates"]
    ui._undo_strip(m, "kpi_said")
    if not todo:
        none_yet(
            "choose",
            "Nothing is waiting for you here",
            "New KPIs appear here with their versions.",
        )
        if m.kpi_tables() and not m.read_only() and st.button("Add a KPI by hand", key="kpi_to_hand"):
            ss["wizard_semantics"] = 2  # the library step
            st.rerun()
    else:
        ids = [str(c["candidate_id"]) for c in todo]
        if ss.get("kpi_at") not in ids:
            ss["kpi_at"] = ids[0]
        if len(todo) > 1:
            by = {str(c["candidate_id"]): c for c in todo}
            st.selectbox(
                "KPI",
                ids,
                key="kpi_at",
                format_func=lambda i: f"{by[i]['kpi_name']} ({ui._short(by[i]['source_asset'])})",
                width=420,
            )
        _versions(m, todo[ids.index(ss["kpi_at"])])
    if lib["turned_down"]:
        with st.expander(f"Turned down ({len(lib['turned_down'])})"):
            for c in lib["turned_down"]:
                _reopen(m, "kpi_candidate", str(c["candidate_id"]), str(c["kpi_name"]), c.get("review_note"))


def _reopen(m: AppModel, item_type: str, iid: str, name: str, why: Any) -> None:
    row = st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute")
    row.markdown(f"**{e(name)}**  \n{e(str(why or ''))}", width="stretch")
    if (
        not m.read_only()
        and row.button("Reopen", key=f"reopen_{item_type}_{iid}")
        and (back := ui._guard(m.reopen_kpi, item_type, iid)) is not None
    ):
        ui._run().clear()
        ui._done(_open_again(name, back))


def _open_again(name: str, back: dict[str, Any]) -> str:
    """One that was picked among several versions goes back to the picking, not to the list on this page."""
    if "candidate_id" in back:
        return f"{name} is open again. Choose its official version under Choose versions."
    return f"{name} is open again. Approve it at the top of this page."


def _versions(m: AppModel, cand: dict[str, Any]) -> None:
    ss = st.session_state
    cid, aid = str(cand["candidate_id"]), str(cand.get("source_asset") or "")
    # the item page's rules decide what this person may see of the examples and filters
    found = [v for v in m.item("kpi_candidate", cid).get("variants") or [] if v.get("variant_id")]
    names = {
        str(r["column_name"]).lower(): str(r["business_name"])
        for r in m.g.store.select("gaia_column_meanings", {"asset_id": aid, "is_current": True})
        if r.get("business_name")
    }
    ids = [str(v["variant_id"]) for v in found]
    best = str(cand.get("recommended_variant") or "")
    key = f"kpick_{cid}"
    if ss.get(key) not in ids:
        ss[key] = best if best in ids else (ids[0] if ids else "")
    if cand.get("unfinished"):
        strip(f"unfinished_{cid}", "This was approved, but no version was made official. Choose one below.")

    def pick(v: str) -> None:
        ss[key] = v

    left, right = st.columns([2, 1], gap="medium")
    with left, st.container(key="panel_rows_versions"):
        n = len(found)
        panel_head(
            "versions",
            f"{cand['kpi_name']} is calculated {n} ways" if n != 1 else f"{cand['kpi_name']} has one version",
            f"From {mono(ui._short(aid))}",
        )
        for v in found:
            vid = str(v["variant_id"])
            on = vid == ss[key]
            uses, people = int(v.get("usage_count") or 0), int(v.get("users") or 0)
            most = uses == max(int(x.get("usage_count") or 0) for x in found)
            hint = "Suggested, most used" if most else "Gaia suggests"
            with st.container(key=f"pick_{'on_' if on else ''}kv_{vid}"):
                st.markdown(
                    f'<div class="rowv"><i class="dot{" on" if on else ""}"></i><div>'
                    f"<b>{e(f'{version_name(vid)}: ' if n > 1 else '')}{e(version_words(v, names))}</b>{chip(hint, 'hi') if vid == best else ''}"
                    f"{mono(v.get('sql') or v.get('expression'))}</div>"
                    f"<div class='uses'><b>{uses:,}</b> use{'' if uses == 1 else 's'}<br>"
                    f"{people:,} {'person' if people == 1 else 'people'}</div></div>",
                    unsafe_allow_html=True,
                )
                st.button(
                    f"Pick {version_words(v, names)}", key=f"kv_{cid}_{vid}", on_click=pick, args=(vid,)
                )
        why = without_ids(cand.get("rationale")) if best in ids and n > 1 else None
        if cand.get("diff_summary") or why:
            with st.container(key="tfoot_versions"):
                if why:
                    meta(f"<b>Why Gaia suggests {e(version_name(best))}:</b> {e(why)}")
                if cand.get("diff_summary"):
                    meta(f"<b>How they differ:</b> {e(without_ids(cand['diff_summary']) or '')}")
    if len(found) > 1:
        with left:
            _brief(m, cand)
    with right, st.container(key="panel_side"):
        _official(m, cand, found, names, ss[key])


def _brief(m: AppModel, cand: dict[str, Any]) -> None:
    """How far apart the versions are and who uses each one, on the page and as one page to send around."""
    from gaia.services.semantics import brief

    cid = str(cand["candidate_id"])
    work = f"kpi_numbers_{cid}"
    w = desk.get(m, work)
    if w is None and m.can_view_values(
        str(cand["source_asset"])
    ):  # the choice rests on them, so nobody has to ask
        desk.start(m, work, "Running every version on the table…", lambda _: m.kpi_numbers(cid), quiet=True)
        w = desk.get(m, work)
    numbers = w.result if w is not None and not w.going and w.error is None else None
    b = m.kpi_brief(cid, numbers)
    when = ui._near(b["at"]) if b["at"] else ""
    may = m.can_view_values(str(cand["source_asset"]))
    with st.container(key="panel_rows_brief"):
        panel_head("brief", "Compare the versions", f"Worked out {e(when)}" if when else "")
        head: list[Any] = ["Version", "Who uses it"]
        if b["has_values"]:
            head.append("Over all rows")
            if b["month"]:
                head.append(brief.month_name(b["month"]))

        def two(top: str, under: str) -> str:
            return f"<b>{e(top)}</b>" + (f"<br>{e(under)}" if under else "")

        rows = []
        for v in b["versions"]:
            share = f"{v['share']}% of uses" if v["share"] is not None else ""
            row = [f"{e(v['label'])}<br>{e(v['words'])}", two(share, v["who"]) if share else e(v["who"])]
            if b["has_values"]:
                row.append(two(*brief.cell(v["all"])))
                if b["month"]:
                    row.append(two(*brief.cell(v["month"])))
            rows.append(row)
        st.markdown(table(head, rows), unsafe_allow_html=True)
        with st.container(key="tfoot_brief"):
            for n in b["notes"]:
                meta(e(n))
            desk.show(m, work)
            with st.container(horizontal=True):
                if may and st.button(
                    "Work out the results again" if b["has_values"] else "Work out the results",
                    key=f"kbn_{cid}",
                    disabled=desk.going(m, work),
                    help="Runs every version on the whole table and uses your SQL warehouse.",
                ):
                    desk.start(m, work, "Running every version on the table…", lambda _: m.kpi_numbers(cid))
                ui._download(
                    st,
                    "Download the brief",
                    lambda: m.download_kpi_brief(cid, numbers, ui._when(b["at"]) if b["at"] else ""),
                    brief.file_name(b),
                    "text/html",
                    key=f"kbd_{cid}",
                    icon=":material/download:",
                    help="A one-page summary to send or print for the KPI's owners.",
                )


def _official(
    m: AppModel, cand: dict[str, Any], found: list[dict[str, Any]], names: dict[str, str], pick: str
) -> None:
    from gaia.services.semantics.decide import KPIChoice
    from gaia.services.semantics.sql import variant_sql

    cid = str(cand["candidate_id"])
    by = {str(v["variant_id"]): v for v in found}
    title("Your decision")
    kpi, n = str(cand["kpi_name"]), len(found)
    st.markdown(
        asks.head(
            asks.Ask(
                f"Which of these {n} versions of {kpi} is official?",
                "Reports that use different ones show different numbers. Choose one on the left, check "
                "its name and definition, then make it official.",
                "",
                "",
            )
            if n > 1
            else asks.Ask(
                f"Is this the official formula for {kpi}?",
                "It was found in your queries. Once official, every report can use the same number.",
                "",
                "",
            )
        ),
        unsafe_allow_html=True,
    )
    if not m.read_only() and not m.review.may(m.actor, cand, "kpi_candidate", "approve"):
        st.markdown(asks.asked_by_someone(cand, m.actor.name), unsafe_allow_html=True)
        st.markdown(asks.waits_for(cand, m.is_me), unsafe_allow_html=True)
        ui.answer_form(m, "kpi_candidate", cid, cand)
        lines([("Definition", e(str(cand.get("proposed_definition") or "").split(": ", 1)[-1]))])
        if m.review.may(m.actor, cand, "kpi_candidate", "send_to_owner"):
            _ask_someone(m, cand, st)
        return
    several = len(found) > 1 and st.toggle(
        "Keep more than one version",
        key=f"kmany_{cid}",
        help="Each becomes its own KPI with its own name.",
    )
    chosen = (
        st.multiselect(
            "Versions to keep",
            list(by),
            default=[pick] if pick in by else [],
            format_func=lambda v: version_words(by[v], names),
            key=f"v_{cid}",
        )
        if several
        else [pick]
        if pick in by
        else []
    )
    choices = []
    for v in chosen:
        if several:
            meta(f"<b>{e(version_words(by[v], names))}</b>")
        name = st.text_input(
            "Official name",
            str(cand["kpi_name"]) if v == pick or not several else "",
            key=f"n_{cid}_{v}_{int(several)}",
            placeholder="A name that says how this one differs" if several else None,
        )
        said = (
            str(cand.get("proposed_definition") or "").split(": ", 1)[-1]
            if v == cand.get("recommended_variant")
            else f"{version_words(by[v], names)}."
        )
        definition = st.text_area("Definition", said, key=f"d_{cid}_{v}", height=90)
        counted = {
            "source_asset": cand["source_asset"],
            "expression_sql": variant_sql(by[v]["expression"], list(by[v]["filters"])),
        }
        unit = None
        if m.keeps_units():
            unit = st.text_input(
                "Unit",
                m.kpi_unit(counted),
                key=f"u_{cid}_{v}",
                placeholder="minutes, USD, %, orders",
                help="The unit of the number.",
            )
        if name.strip():
            choices.append(
                KPIChoice(name=name.strip(), variant=v, definition=definition.strip() or None, unit=unit)
            )
    if cand.get("assigned_to"):
        lines([("Owner", e(str(cand["assigned_to"])))])
    if m.read_only():
        return
    owner = str(cand.get("assigned_to") or "")
    # their own decision isn't one that somebody else agreed to
    on_behalf = None if m.is_me(owner) else ui._on_behalf_form(cid, owner or None)
    if chosen and len(choices) != len(chosen):
        meta("Give each version you keep its own name first.")
    if (
        st.button(
            "Make it official" if len(chosen) < 2 else f"Make {len(chosen)} official",
            key=f"c_{cid}",
            type="primary",
            icon=":material/check:",
            width="stretch",
            disabled=not chosen or len(choices) != len(chosen) or on_behalf is False,
        )
        and ui._guard(m.certify, cid, choices, on_behalf=on_behalf or None) is not None
    ):
        ui._run().clear()
        ui._remember(
            "kpi_said",
            f"{' and '.join(c.name for c in choices)} {'is' if len(choices) == 1 else 'are'} "
            "official. Publishing to the catalog.",
            [("kpi_candidate", cid, int(cand["version"]))],
        )
        st.rerun()
    if not cand.get("unfinished"):
        a, b = st.columns(2)
        with a.popover("Not a KPI", width="stretch"):
            why = st.text_input("Why not?", key=f"nk_{cid}", placeholder="A one-off query")
            if (
                need.button("Turn it down", key=f"nkb_{cid}", needs=why)
                and ui._guard(m.reject, "kpi_candidate", cid, why) is not None
            ):
                ui._run().clear()
                ui._done("Turned down. You can reopen it below.")
        _ask_someone(m, cand, b)
    rest = len(found) - len(chosen)
    if rest and chosen:
        meta(
            f"The other {f'{rest} versions stay' if rest > 1 else 'version stays'} on record as not official."
        )


def _ask_someone(m: AppModel, cand: dict[str, Any], place: Any) -> None:
    cid = str(cand["candidate_id"])
    with place.popover("Ask someone", width="stretch"):
        who, ask, send = ui.ask_form(m, f"kask_{cid}", [str(cand.get("source_asset") or "")])
        fn = m.reassign if cand["status"] == "needs_owner" else m.send_to_owner
        if send and ui._guard(fn, "kpi_candidate", cid, who, ask or None) is not None:
            ui._run().clear()
            ui._done(f"Sent to {who}.")


def kpi_list(m: AppModel, lib: dict[str, Any]) -> None:
    ss = st.session_state
    if "wizard_semantics" in ss:  # else the page has moved here by itself, and has said it above
        ui._undo_strip(m, "kpi_said")
    # A KPI whose change is waiting keeps its certified version here: that one stays in use (D-198).
    live = sorted(
        [
            *(k for k in lib["kpis"] if k["status"] in ("approved", "published", "drifted")),
            *(lib.get("in_use") or []),
        ],
        key=lambda k: str(k["name"]).lower(),
    )
    gone = [k for k in lib["kpis"] if k["status"] in ("retired", "rejected")]
    left, right = st.columns([2, 1], gap="medium")
    with left:
        waits = {str(k["kpi_id"]) for k in lib["kpis"] if k["status"] in WAITING}
        reopened = waits & ss.get("kpis_gone", set())
        ss["kpis_gone"] = {str(k["kpi_id"]) for k in gone}
        if waits:
            with st.container(key="kpis_waiting"):
                ui._review_list(m, ["kpi"], "wiz_kpi")
            if reopened:  # it was pressed far below, and what to do next is up here
                bring_into_view("kpis_waiting")
        else:  # the last one was just decided: its message and its Undo still belong here
            ui._undo_strip(m, "wiz_kpi")
        with st.container(key="panel_rows_kpis"):
            # read before it is drawn: the title beside it counts what it leaves
            find = str(ss.get("kpi_find") or "").strip().lower() if len(live) > 1 else ""
            shown = [k for k in live if find in f"{k['name']} {k.get('business_definition') or ''}".lower()]
            head = panel_head("kpis", _counted(len(shown), len(live), "official KPI"))
            if len(live) > 1:
                _filter(head, "kpi_find")
            if not live:
                nothing(
                    "kpis",
                    "No official KPIs yet. Choose a version in the previous step, or add one yourself.",
                )
            elif not shown:
                old = sum(find in str(k["name"]).lower() for k in gone)
                more = f" {old} under Retired or removed {'does' if old == 1 else 'do'}." if old else ""
                nothing("kpis", f"No official KPIs match.{more}")
            limit = int(ss.get("kpis_shown", 20))
            day = kpi_day(m, live, "lib")
            uses = m.kpi_uses(shown[:limit])
            left_out = _gone_now(gone)
            for k in shown[:limit]:
                if left_out and left_out[1].lower() < str(k["name"]).lower():
                    _retired_here(m, *left_out)
                    left_out = None
                kid = str(k["kpi_id"])
                view = lib["publishing"]["views"].get(str(k["source_asset"]), "")
                _kpi_row(m, k, view, day.get(kid), uses.get(kid, ""))
            if left_out:
                _retired_here(m, *left_out)
            if len(shown) > limit:
                with st.container(key="more_kpis"):
                    if st.button(f"Show {len(shown) - limit} more", key="kpis_more", type="tertiary"):
                        ss["kpis_shown"] = limit + 20
                        st.rerun()
        if gone:
            with st.expander(f"Retired or removed ({len(gone)})"):
                for k in gone:
                    _reopen(m, "kpi", str(k["kpi_id"]), str(k["name"]), k.get("review_note"))
    with right, st.container(key="panel_side"):
        _by_hand(m)
        if ss.pop("kpi_add_here", False):  # on a phone it is below the list
            bring_into_view("panel_side")


def _gone_now(gone: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The KPI this person just retired, for as long as that is news."""
    kid, name, at = st.session_state.get("kpi_gone") or ("", "", 0.0)
    return (
        (kid, name) if time.time() - at < desk.SAID and any(str(k["kpi_id"]) == kid for k in gone) else None
    )


def _retired_here(m: AppModel, kid: str, name: str) -> None:
    """Said where its row was, because that is where the person looks."""
    with st.container(
        key=f"okstrip_gone_{kid}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;<b>{e(name)}</b> is retired. {e(ui.RETIRE_EFFECT["kpi"])}',
            unsafe_allow_html=True,
            width="stretch",
        )
        if (
            st.button("Reopen it", key=f"kgone_back_{kid}", type="tertiary")
            and (back := ui._guard(m.reopen_kpi, "kpi", kid)) is not None
        ):
            st.session_state.pop("kpi_gone", None)
            ui._run().clear()
            ui._done(_open_again(name, back))


KPI_STATUS = {
    "approved": ("Official, being published", "mid"),
    "published": ("Official", "hi"),
    "drifted": ("Changed outside Gaia", "lo"),
}


def kpi_day(m: AppModel, rows: list[dict[str, Any]], key: str, say: bool = True) -> dict[str, dict[str, str]]:
    """KPI -> its number today and what exact copies do to it. Worked out beside the page, which is drawn meanwhile."""
    from gaia.ui.model import KPI_DAY

    if not rows or m.read_only():
        return {}
    of = sorted((str(k["kpi_id"]), f"{k['expression_sql']} {k.get('unit') or ''}") for k in rows)
    kept: dict[tuple[str, str], dict[str, str]] = st.session_state.setdefault("_kpi_numbers", {})
    work = f"kpi_day_{key}_{hashlib.md5(repr(of).encode(), usedforsecurity=False).hexdigest()[:10]}"
    w = desk.get(m, work)
    if w is None or (w.ended and time.time() - w.started > KPI_DAY):
        asked = [dict(k) for k in rows]
        desk.start(m, work, "Calculating today's numbers…", lambda _: m.kpis_today(asked), quiet=True)
        w = desk.get(m, work)
    # always in the same place: a line that comes and goes moves what is below it, which closes an open Retire box
    here = st.container() if say else None
    if w is not None and w.going:
        if here is not None:
            with here, st.container(key=f"working_{key}"):
                desk.show(m, work)
        return {
            k: v for (k, sql), v in kept.items() if (k, sql) in of
        }  # the numbers it has go on standing there
    got = dict(w.result or {}) if w is not None and w.error is None else {}
    kept.update({(k, sql): got[k] for k, sql in of if k in got})
    return got


COPIES_GO = {
    "use": "Use the corrected data",
    "approve": "Look at the correction",
    "again": "Look at the correction",
    "rule": "Look at the rule",
    "run": "Check the table",
    "draft": "Add the rule",
}


def kpi_numbers_said(m: AppModel, got: dict[str, str] | None, asset: str, key: str, where: Any = st) -> None:
    """That exact copies count twice in a KPI, and one button to where that is settled."""
    if not got or not got.get("copies"):
        return
    where.warning(got["copies"], icon=":material/content_copy:")
    if m.read_only() or not m.can_define_kpi(asset):
        return
    step, about = m.kpi_copies_next(asset)
    if step not in COPIES_GO or not where.button(COPIES_GO[step], key=f"copies_{key}"):
        return
    if step == "use":
        from gaia.ui.steps import _kpis_corrected

        st.session_state.pop("kpis_corrected", None)
        _kpis_corrected(m, asset, True)
    elif about and step != "run":
        ui._open_item(
            "dq_rule" if step == "rule" else "dq_correction", about, back=("KPI library", "Back to the KPIs")
        )
    else:
        if step == "draft":  # filled in, so it only has to be read and pressed
            words = f"{m.kpi_table_key(asset) or 'The ID'} is different in every row"
            st.session_state.update(
                own_t=asset, own_words=words, own_read=words, own_by_hand=True, own_why=""
            )
        handoff.go("Quality", {"quiet": True, "step": step, "assets": [asset]}, ui._pages())


def _agreed(k: dict[str, Any]) -> str:
    """Who made this version official, when, and the note they left (D-227)."""
    who, at = str(k.get("reviewer") or ""), k.get("reviewed_at") or k.get("certified_at")
    if not who or not at:
        return ""
    note = str(k.get("review_note") or "").strip()
    said = "" if not note or note.startswith("certified: ") else f" “{e(note)}”"
    return f"Made official by {e(who)}, {e(ui._near(at))}.{said}"


def _kpi_row(
    m: AppModel, k: dict[str, Any], view: str, day: dict[str, str] | None = None, uses: str = ""
) -> None:
    kid = str(k["kpi_id"])
    word, cls = KPI_STATUS.get(str(k["status"]), (str(k["status"]).capitalize(), ""))
    if k.get("publish_error"):
        word, cls = "Couldn't publish", "lo"
    waiting = bool(k.get("change_waiting"))
    if waiting:
        word, cls = "Change waiting", "mid"
    said = str(k.get("business_definition") or "").removeprefix(f"{k['name']}: ")
    with st.container(key=f"prow_kpi_{kid}"):
        row = st.container(
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
            key=f"kpihead_{kid}",
        )
        row.markdown(
            f'<div class="panel-title">{e(str(k["name"]))}</div><div class="panel-sub">{e(said)}</div>',
            unsafe_allow_html=True,
            width="stretch",
        )
        bar = row.container(
            horizontal=True, vertical_alignment="center", width="content", key=f"small_kpi_{kid}"
        )
        bar.markdown(chip(word, cls), unsafe_allow_html=True, width="content")
        if waiting:
            who = f" by {e(str(k['change_by']))}" if k.get("change_by") else ""
            meta(f"A change{who} is waiting for review above. This version stays in use until it is decided.")
        elif not m.read_only() and m.review.may(m.actor, k, "kpi", "approve"):
            with bar.popover("Edit"):
                meta(
                    "Saving creates a new version and publishes it again."
                    + (
                        ""
                        if m.alone()
                        else (
                            " If you change the calculation, someone else has to approve it. This version stays in "
                            "use until then."
                        )
                    )
                )
                ui._kpi_form(m, k, "edit", "Save changes")
            with bar.popover("Retire"):
                meta(e(ui.RETIRE_EFFECT["kpi"]))
                why = st.text_input("Why", key=f"kret_{kid}")
                if (
                    need.button("Retire it", key=f"kretb_{kid}", needs=why)
                    and ui._guard(m.retire_item, "kpi", kid, why) is not None
                ):
                    ui._forget_undo()
                    st.session_state["kpi_gone"] = (kid, str(k["name"]), time.time())
                    ui._run().clear()
                    ui._shut()
                    st.rerun()  # _retired_here says it where the row was
        if not m.read_only():
            ui._kpi_saved(m, kid)
        if agreed := _agreed(k):
            meta(agreed)
        st.code(str(k["expression_sql"]), language="sql", wrap_lines=True)
        dims = m.kpi_dims(k)
        cols = m.kpi_columns(str(k["source_asset"])) if dims else {}
        split = ", ".join(cols.get(d, d).rsplit(" (", 1)[0] for d in dims)
        facts = [
            f"Broken down by {e(split)}" if split else "",
            f"Owner {e(str(k['owner']))}" if k.get("owner") else "",
            f"Version {k['version']}",
            mono(view or ui._short(k["source_asset"])),
        ]
        if day and day.get("says"):
            facts.insert(0, f"<b>{e(day['says'])}</b>")
        st.markdown(
            '<div class="gaia-meta factline">' + "".join(f"<span>{x}</span>" for x in facts if x) + "</div>",
            unsafe_allow_html=True,
        )
        if uses:
            meta(f"<b>Used:</b> {e(uses)}")
        kpi_numbers_said(m, day, str(k["source_asset"]), kid)


NEW_KPI_SEEN = (
    "nkpi_value", "nkpi_guess", "nkpi_keep", "nkpi_asked", "nkpi_copies", "nkpi_wrote",
    "nkpi_unit_was", "nkpi_unit_of", "nkpi_moved",
)  # fmt: skip
NEW_KPI = ("nkpi_name", "nkpi_asset", "nkpi_words", "nkpi_sql", "nkpi_unit", "nkpi_def", "nkpi_dims")


def _by_hand(m: AppModel) -> None:
    """Leaving the page drops what is in its fields, so a copy brings it back until the KPI is added (D-229)."""
    if st.session_state.pop("nkpi_added", False):
        ui._keep_no_more(*NEW_KPI)
    ui._keep(*NEW_KPI)
    _new_kpi(m)


def kpi_rows_said(m: AppModel, asset: str, sql: str) -> None:
    """Which rows a KPI counts and which it leaves out."""
    if said := m.kpi_counts(asset, sql):
        meta("<b>Which rows count:</b> " + e(" ".join(said)))


def kpi_beside_said(
    m: AppModel, name: str, asset: str, sql: str, drafts: list[dict[str, Any]] | None = None, kpi_id: str = ""
) -> None:
    if said := m.kpi_beside(name, asset, sql, drafts or [], kpi_id):
        st.warning(ui._plain(said), icon=":material/difference:")


def _idea(m: AppModel, x: dict[str, str], _: Any) -> tuple[str, str, str, dict[str, Any]]:
    return x["name"], x["asset"], x["words"], m.draft_kpi(x["name"], x["asset"], x["words"], elsewhere=False)


def _drafted(
    m: AppModel, name: str, asset: str, words: str, keep: bool, _: Any
) -> tuple[str, str, str, dict[str, Any]]:
    """The draft and the table it is on, which is another one when the chosen table can't answer it."""
    draft = m.draft_kpi(name, asset, words, elsewhere=not keep)
    return name, str(draft["asset"]), words, {**draft, "moved_from": asset}


def _new_kpi(m: AppModel) -> None:
    ss = st.session_state
    title("Add a KPI yourself")
    tables = m.kpi_tables()
    if not tables or m.read_only():
        text("An engineer or the table's owner adds KPIs that weren't found automatically.")
        return

    def take(got: tuple[str, str, str, dict[str, Any]]) -> None:
        if (w := desk.get(m, "draft_kpi")) is not None and w.started == ss.get("nkpi_dropped"):
            return
        named, table_, words_, draft = got
        ss["nkpi_name"], ss["nkpi_asset"], ss["nkpi_words"] = named, table_, words_
        ss["nkpi_sql"], ss["nkpi_def"] = draft["expression_sql"], draft["definition"]
        ss["nkpi_dims"], ss["nkpi_open"] = draft["dimensions"], table_
        ss["nkpi_unit"] = ss["nkpi_unit_was"] = draft.get("unit") or ""
        ss["nkpi_guess"] = None
        ss["nkpi_value"] = (draft["expression_sql"], draft.get("value"))
        ss["nkpi_copies"] = (draft["expression_sql"], draft.get("copies") or "")
        ss["nkpi_wrote"] = (draft["expression_sql"], draft["definition"])
        ss["nkpi_moved"] = (draft.get("moved_from") or table_, table_)
        mine = {
            "name": named,
            "source_asset": table_,
            "expression_sql": draft["expression_sql"],
            "status": "draft",
        }
        ss["nkpi_before"] = [*(x for x in ss.get("nkpi_before") or [] if x["name"] != named), mine][-10:]

    _added(m)
    desk.take(m, "draft_kpi", take)  # before the fields are drawn: a drawn field can't be filled in
    described = " ".join(str(ss.get(k) or "") for k in ("nkpi_name", "nkpi_words")).strip()
    fit: dict[str, Any] = {"tables": [], "missing": []}
    fresh = False  # Gaia chose the table just now, so nobody has seen it yet
    if not any(ss.get(k) for k in ("nkpi_name", "nkpi_words", "nkpi_asset")):
        ss.pop("nkpi_guess", None)
        ideas = m.suggest_kpis()
        if ideas:
            meta("Suggested from what your columns mean. Choose one, and Gaia drafts it for you to check.")
        for n, x in enumerate(ideas):
            if st.button(f"{x['name']} · {ui._short(x['asset'])}", key=f"nkpi_idea_{n}", type="tertiary"):
                ss["nkpi_name"], ss["nkpi_asset"], ss["nkpi_words"] = x["name"], x["asset"], x["words"]
                ss["nkpi_asked"] = (x["name"], x["asset"], x["words"])
                desk.start(
                    m, "draft_kpi", "Drafting the formula and testing it on the table…", partial(_idea, m, x)
                )
                st.rerun()
    elif ss.get("nkpi_words"):
        fit = m.kpi_fit(described, ss.get("nkpi_asset"))
        best = next((x["asset"] for x in fit["tables"] if x["asset"] in tables), None)
        mine = ss.get("nkpi_asset") and ss["nkpi_asset"] != ss.get("nkpi_guess")
        if best and not mine and ss.get("nkpi_asset") != best and not ss.get("nkpi_open"):
            ss["nkpi_asset"] = ss["nkpi_guess"] = best
            fit, fresh = m.kpi_fit(described, best), True
    name = st.text_input("Name", key="nkpi_name", placeholder="Average order value")
    words = st.text_area(
        "How it is calculated",
        key="nkpi_words",
        height=90,
        placeholder="Total amount divided by number of orders",
    )
    called = m.table_names()

    def table_name(a: str) -> str:
        return f"{called[a]} ({ui._short(a)})" if called.get(a) else ui._short(a)

    asset = st.selectbox(
        "Table",
        tables,
        index=None,
        format_func=table_name,
        key="nkpi_asset",
        placeholder="Suggested once you enter how it is calculated",
    )
    fits = _table_fits(m, asset, fit, table_name)
    opened = bool(asset) and ss.get("nkpi_open") == asset
    row = st.container(horizontal=True)
    asked = (name, asset, words)
    if (
        need.button(
            "Draft it",
            key="nkpi_draft",
            disabled=desk.going(m, "draft_kpi"),
            needs=bool(name.strip() and asset and words.strip()),
            say=_still_needs(("a name", name), ("how it is calculated", words), ("its table", asset)),
            on=row,
        )
        and fits
    ):
        if fresh:
            st.info("Check the recommended table, then press Draft it again.", icon=":material/table_view:")
        else:
            says = "Drafting the formula and testing it on the table…"
            ss["nkpi_asked"] = asked
            keep = (ss.get("nkpi_keep") or ("",))[0] == asset
            desk.start(m, "draft_kpi", says, partial(_drafted, m, name, str(asset), words, keep))
    going = desk.get(m, "draft_kpi")
    # why the last draft failed says nothing about what is in the fields now
    if going is None or going.going or going.error is None or ss.get("nkpi_asked", asked) == asked:
        desk.show(m, "draft_kpi", taken=True)
    if any((name, words, asset)):
        row.button("Start over", key="nkpi_over", type="tertiary", on_click=_forget_new_kpi, args=(m,))
    if not opened:
        if need.button(
            "Write the formula",
            key="nkpi_manual",
            type="tertiary",
            needs=asset,
            say="Choose its table first.",
            on=row,
        ):
            ss["nkpi_open"] = asset
            st.rerun()
        meta("AI drafts the formula. The owner approves it.")
        return
    sql = st.text_area("Formula", key="nkpi_sql", height=80, placeholder="SUM(net_amount) / COUNT(*)")
    of, value = ss.get("nkpi_value") or ("", None)
    if (now := (str(asset), sql)) != ss.get("nkpi_unit_of"):  # another formula may count something else
        if ss.get("nkpi_unit_of") and str(ss.get("nkpi_unit") or "") == str(ss.get("nkpi_unit_was") or ""):
            said = m.kpi_unit({"source_asset": asset, "expression_sql": sql})
            ss["nkpi_unit"] = ss["nkpi_unit_was"] = said or ss.get("nkpi_unit") or ""
        ss["nkpi_unit_of"] = now
    unit = str(ss.get("nkpi_unit") or "")
    if m.keeps_units():
        unit = st.text_input(
            "Unit",
            key="nkpi_unit",
            placeholder="minutes, USD, %, orders",
            help="The unit of the number.",
        )
    if value is not None and of == sql:
        meta(f"Result on current data: <b>{e(_number(value, name, sql, units.clean(unit)))}</b>.")
        if (twice := ss.get("nkpi_copies") or ("", ""))[0] == sql:
            kpi_numbers_said(m, {"copies": twice[1]}, str(asset), "new")
    elif (
        sql.strip()
        and m.can_view_values(str(asset))
        and st.button("See what it comes to today", key="nkpi_try", type="tertiary")
        and (
            got := ui._guard(
                lambda: (m.kpi_value(str(asset), sql), m.kpi_copies(str(asset), sql, name, unit))
            )
        )
        is not None
    ):
        if got[0] is None:
            st.info("This formula returns nothing on current data. Check the columns it uses.")
        else:
            ss["nkpi_value"], ss["nkpi_copies"] = (sql, got[0]), (sql, got[1])
            st.rerun()
    kpi_rows_said(m, str(asset), sql)
    cols = m.kpi_columns(str(asset))
    dims = st.multiselect(
        "Break it down by (optional)",
        list(cols),
        format_func=lambda x: cols.get(x, x),
        key="nkpi_dims",
        select_all=False,
    )
    if like := m.kpi_like(name, str(asset), sql):
        st.warning(
            f"{like['name']} is already official on this table. A second KPI for the same thing would "
            "show people two numbers. Gaia recommends correcting the official one, or giving this "
            "one a name that says how it differs.",
            icon=":material/difference:",
        )
    else:
        kpi_beside_said(
            m, name, str(asset), sql, [x for x in ss.get("nkpi_before") or [] if x["name"] != name]
        )
    definition = st.text_area("What it means", key="nkpi_def", height=80)
    wrote = ss.get("nkpi_wrote") or ("", "")
    if sql.strip() and wrote[0] and sql != wrote[0] and definition.strip() == str(wrote[1]).strip():
        _new_meaning(m, str(asset), sql)
    ready = all(x.strip() for x in (name, sql, definition))
    go = need.button(
        "Add KPI",
        type="primary",
        key="nkpi_go",
        width="stretch",
        needs=ready,
        say=_still_needs(("a name", name), ("a formula", sql), ("what it means", definition)),
    )
    if (
        go
        and (
            row := ui._guard(
                m.define_kpi,
                name,
                asset,
                sql,
                definition,
                dims,
                by_gaia=bool(sql.strip()) and wrote[0] == sql,
                unit=unit,
            )
        )
        is not None
    ):
        redraw.forget(NEW_KPI)
        desk.drop(m, "draft_kpi")  # why an earlier try didn't work is no news about the next KPI
        for k in (*NEW_KPI_SEEN, "nkpi_open"):
            ss.pop(k, None)
        ss["nkpi_added"] = True  # or the copy that brings the fields back would keep the old table
        mine = m.review.may(m.actor, row, "kpi", "approve")
        ss["nkpi_new"] = (str(row["kpi_id"]), name.strip(), mine)
        ui._run().clear()
        ui._done(f"{name.strip()} is added. {_NEXT_MINE if mine else _NEXT_OWNER}")


_NEXT_MINE = "It isn't official yet: check it and approve it."
_NEXT_OWNER = "It becomes official when the table's owner approves it."


def _added(m: AppModel) -> None:
    """What became of the KPI this person just added, where they pressed the button, until the next one is typed."""
    ss = st.session_state
    kid, name, mine = ss.get("nkpi_new") or ("", "", False)
    if not kid:
        return
    if any(ss.get(k) for k in ("nkpi_name", "nkpi_words")) or not m.kpi_waits(kid):
        ss.pop("nkpi_new")
        return
    with st.container(key="okstrip_nkpi"):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;<b>{e(name)}</b> is added. '
            f"{_NEXT_MINE if mine else _NEXT_OWNER}",
            unsafe_allow_html=True,
        )
        if st.button("Check and approve it" if mine else "Look at it", key="nkpi_new_go"):
            ui._open_item("kpi", kid, back=("KPI library", "Back to the KPIs"))


def _new_meaning(m: AppModel, asset: str, sql: str) -> None:
    """The formula was changed by hand and what it means wasn't: say so, and offer the words for the new one."""
    said = m.kpi_words(asset, sql)
    st.warning(
        "You changed the formula, and the description above still describes the previous one."
        + (f" Gaia suggests: “{said}”" if said else " Update it to match."),
        icon=":material/edit_note:",
    )
    if said:
        st.button("Use these words", key="nkpi_words_new", on_click=_take_meaning, args=(said,))


def _take_meaning(said: str) -> None:
    st.session_state["nkpi_def"] = said


def _forget_new_kpi(m: AppModel) -> None:
    """A new KPI starts empty, the table too: a table left from the one before gave the next one a wrong number."""
    ss = st.session_state
    ui._keep_no_more(*NEW_KPI)
    ss["nkpi_name"], ss["nkpi_words"], ss["nkpi_asset"] = "", "", None
    # These aren't drawn after this. An empty value set for a field that isn't drawn stays behind the one its box gets
    # later, and came back as "what was typed" when the page was left and opened again.
    for k in ("nkpi_sql", "nkpi_unit", "nkpi_def", "nkpi_dims"):
        ss.pop(k, None)
    if (w := desk.get(m, "draft_kpi")) is not None and w.going:
        ss["nkpi_dropped"] = w.started  # what it writes is for the KPI that was dropped
    desk.drop(m, "draft_kpi")
    for k in (*NEW_KPI_SEEN, "nkpi_open"):
        ss.pop(k, None)


def _still_needs(*parts: tuple[str, Any]) -> str:
    left = [what for what, x in parts if not (x.strip() if isinstance(x, str) else x)]
    return f"It still needs {' and '.join([', '.join(left[:-1]), left[-1]] if len(left) > 1 else left)}."


def _number(value: float, name: str, sql: str = "", unit: str = "") -> str:
    """A share is read as a percentage; other small numbers keep their digits."""
    return say(value, name, sql, unit)


def _table_fits(m: AppModel, asset: str | None, fit: dict[str, Any], called: Any) -> bool:
    """Says which table Gaia recommends and which others could fit. False while the chosen one has nothing about
    what this KPI measures, until the person takes Gaia's or says theirs is right."""
    ss = st.session_state
    first = next(iter(fit["tables"]), None)
    was, now = ss.get("nkpi_moved") or ("", "")
    if asset and asset == now != was:
        meta(f"{e(called(was))} doesn't have what this KPI needs, so Gaia used <b>{e(called(now))}</b>.")
        return True
    if not asset or first is None:
        return True
    others = [called(x["asset"]) for x in fit["tables"][1:] if x["asset"] != asset]
    more = f" {e(', '.join(others))} could fit too." if others else ""
    missing = tuple(fit["missing"])
    if not missing:
        if asset == first["asset"]:
            meta(f"Gaia recommends this table: it has columns about {e(', '.join(first['has']))}.{more}")
        return True
    if ss.get("nkpi_keep") == (asset, missing):
        return True
    best = str(first["asset"])

    def use() -> None:
        ss["nkpi_asset"] = ss["nkpi_guess"] = best
        for k in ("nkpi_open", "nkpi_value"):
            ss.pop(k, None)

    def keep() -> None:
        ss["nkpi_keep"] = (asset, missing)

    strip(
        "kpi_table",
        f"{e(called(asset))} has nothing about {e(' or '.join(missing))}, so this KPI would "
        f"measure something else. Gaia recommends <b>{e(called(best))}</b>, which has columns "
        f"about {e(', '.join(first['has']))}.{more}",
    )
    bar = st.container(horizontal=True, key="nkpi_which")
    bar.button(f"Use {called(best)}", key="nkpi_use", type="primary", on_click=use)
    bar.button("Keep this table", key="nkpi_keep_it", on_click=keep)
    return False


def kpi_publish(m: AppModel, lib: dict[str, Any]) -> None:
    pub = lib["publishing"]
    totals(
        [
            ("Waiting to publish", len(pub["waiting"]), "KPI"),
            ("Published", len(pub["published"]), "KPI"),
            ("Could not publish", len(pub["failed"]), "KPI"),
        ]
    )
    if pub["blocked"]:
        strip("kpi_blocked", e(pub["blocked"]))
    left, right = st.columns([2, 1], gap="medium")
    with left:
        for k in pub["failed"]:
            ui._failed_kpi(m, k, pub["views"].get(str(k["source_asset"]), ""))
        in_catalog(
            m,
            "kpicat",
            ["KPI", "Metric view", "Published"],
            [
                (
                    f"<b>{e(str(k['name']))}</b>",
                    mono(pub["views"].get(str(k["source_asset"]), "")),
                    e(ui._near(k.get("published_at"))),
                )
                for k in sorted(
                    pub["published"], key=lambda k: str(k.get("published_at") or ""), reverse=True
                )
            ],
            "No KPIs are in the catalog yet.",
        )
    with right:
        auto = pub["mode"] == "auto_on_approve"
        side_job(
            m,
            PUBLISH_JOB,
            "Publishing is automatic" if auto else "Publish the official KPIs",
            "Official KPIs become metric views in Databricks, so dashboards and Genie show the same number.",
            "Publish now",
            primary=not auto and bool(pub["waiting"]) and not pub["blocked"],
        )
        genie_card(m)
