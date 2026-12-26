"""The steps of Governance and Pipelines around their review lists (D-176)."""

from __future__ import annotations

import datetime as dt
import html
import time
from typing import Any

import pandas as pd
import streamlit as st

from gaia.domain.evidence import canonical_time
from gaia.domain.pipelines import area_name
from gaia.services import items, job_state, schedules
from gaia.services.leftout import COMPARE, TAKES_OUT
from gaia.services.mapping.copies import is_copies
from gaia.services.pipelines.draft import COMPARED, LANDING
from gaia.services.review import approvable_together
from gaia.ui import asks, check_words, connect, desk, job_status, leaving, need, redraw
from gaia.ui import screens as ui
from gaia.ui.browse import _filter, chip, html_table, mono, panel_head, status_chip
from gaia.ui.build import none_yet, refresh, strip
from gaia.ui.model import DONE, WAITING, AppModel, unmasked
from gaia.ui.steps import (
    job_and_numbers,
    job_panel,
    lines,
    loads,
    meta,
    nothing,
    numbers,
    text,
    title,
    totals,
)

e = html.escape


# Governance: who decides ------------------------------------------------------------------------------------
# kind of data -> its label and the type of column its example uses. The examples are made up.
KINDS = {
    "email": ("Email", "string"),
    "phone": ("Phone", "string"),
    "birth_date": ("Birth date", "date"),
    "address": ("Street address", "string"),
    "person_name": ("Name", "string"),
    "ssn": ("Social security number", "string"),
}


LATE = dt.timedelta(minutes=20)  # an approved release that hasn't moved by then can be started again


def governance_who(m: AppModel, gov: dict[str, Any]) -> None:
    cfg = gov["cfg"]
    tags = cfg.protect_with == "policy_tags"
    if not m.is_admin():
        _who_read_only(gov, tags)
        return
    ours = m.suggest_protection()
    if tags:
        ours["schema"] = ""
    picks = [
        *([f"keep the mask functions in {mono(ours['schema'])}"] if ours["schema"] else []),
        *([f"let {mono(', '.join(ours['groups']))} see real values"] if ours["groups"] else []),
    ]
    unknown, _ = m.who_to_fix()
    # who approves instead of a name Databricks doesn't know: whoever is left, or else an admin
    known = [x for x in gov["approvers"] if x not in unknown]
    instead = (
        [] if known or not unknown else [m.actor.name] if m.alone() else m.who_else_approves_access()[:1]
    )
    if unknown:
        them = "it" if len(unknown) == 1 else "them"
        strip(
            "gov_unknown",
            (
                f"{mono(', '.join(unknown))} {'was' if len(unknown) == 1 else 'were'} not found as a "
                "person or group in this workspace, so nobody can approve or see real values under "
                f"{'that name' if len(unknown) == 1 else 'those names'}. "
            )
            + (
                "Until this is corrected, the changes wait for an admin. "
                if gov["approvers"] and not _deciders(m, gov)
                else ""
            )
            + (
                f"{them} {'was' if len(unknown) == 1 else 'were'} left out of Who sees real values. "
                if any(x in unknown for x in gov["sees_values"])
                else ""
            )
            + (
                (
                    f"Gaia suggests {mono(instead[0])} as approver and entered it under Who decides. "
                    if instead
                    else f"Gaia left {them} out of Who decides. "
                )
                + "Check it or enter another name, then choose <b>Save</b>."
                if any(x in unknown for x in gov["approvers"])
                else "Check the choice and choose <b>Save</b>."
            ),
            "warnstrip",
        )
    if lost := ours["unseen"]:
        strip(
            "gov_unseen",
            (
                f"{mono(', '.join(lost))} exist{'s' if len(lost) == 1 else ''} only in this workspace, "
                "and masks can't check membership of such a group. The people in it see <b>masked</b> "
                "values too. "
            )
            + (
                "A replacement is filled in. Check it and choose <b>Save</b>."
                if ours["groups"]
                else "Choose a group from your Databricks account, or enter people's emails."
            ),
            "warnstrip",
        )
    if picks:
        strip(
            "gov_suggest",
            f"Gaia suggests to {' and '.join(picks)}. Adjust if needed, then choose <b>Save</b>. "
            + (
                ""
                if ours["groups"] or gov["sees_values"]
                else "Also choose who sees real values: a Databricks account group, or people by email. "
            )
            + "Nothing changes for anyone until you approve a change.",
            "notestrip",
        )
    _still_sees(m)
    left, right = st.columns([2, 1], gap="medium")
    roles = sorted({str(r["principal"]) for r in m.g.store.select("gaia_roles")}, key=str.lower)
    seen = [x for x in (cfg.clear_groups or gov["sees_values"]) if x not in (*ours["unseen"], *unknown)]
    with left:
        with st.container(key="panel_gov_who"):
            title("Who decides")
            a, b = st.columns(2)
            approvers = a.multiselect(
                "People who approve access changes",
                list(
                    dict.fromkeys(
                        [
                            *known,
                            *instead,
                            *(r for r in roles if r not in unknown and (m.alone() or not m.is_me(r))),
                        ]
                    )
                ),
                [*known, *instead],
                key="gw_approvers",
                wrap=True,
                accept_new_options=True,
                placeholder="A person or a Databricks group",
            )
            a.markdown(
                '<div class="gaia-meta">They receive every proposal in Review changes. '
                + (
                    "Admins can approve them too. Only an admin can approve a change they proposed themselves, and "
                    "the audit log marks it.</div>"
                    if m.alone()
                    else (
                        "Nobody can approve their own. You can't add yourself or a group you're in. Another "
                        "admin has to.</div>"
                    )
                ),
                unsafe_allow_html=True,
            )
            clear = b.multiselect(
                "Who sees real values",
                list(
                    dict.fromkeys(
                        x
                        for x in [*seen, *ours["groups"], *m.access_groups()]
                        if x not in ours["unseen"] and not m.only_in_this_workspace([x])
                    )
                ),
                ours["groups"] or seen,
                key="gw_clear",
                wrap=True,  # in one line the second address was out of sight
                accept_new_options=True,
                placeholder="A Databricks account group, or a person's email",
            )
            rest = (
                "Everyone else sees masked values once the changes for the masks in place are approved."
                if m.still_sees()["old"]
                else "Everyone else sees masked values."
            )
            b.markdown(
                f'<div class="gaia-meta">{e(m.who_really_sees(clear))} {rest}</div>', unsafe_allow_html=True
            )
        styles = _styles(cfg) if not tags else dict(cfg.mask_styles)
    with right, st.container(key="panel_side"):
        title("Before the first change")
        schema = cfg.policy_schema
        if tags:
            text(f"Gaia sets the tag {mono(cfg.policy_tag_key)}, and your existing access policies apply it.")
        else:
            schema = ui._pick(
                "Where mask functions live",
                "schemas",
                cfg.policy_schema or ours["schema"],
                "gw_schema",
                blank="Not set",
                help=(
                    "A schema only for these functions, separate from Gaia's own. Never delete it: tables "
                    "that use the functions can't be read without them."
                ),
            )
            if schema and schema == ours["schema"] and not ours["exists"]:
                meta("This schema doesn't exist yet. Save, then run the grant script to create it.")
        kept = [str(r["asset_id"]) for r in gov["in_place"] if r["kind"] in ("mask", "row_filter")]
        done = sorted({ui._short(a).rpartition(".")[0] or a.rpartition(".")[0] for a in kept})
        strip(
            "gov_manage",
            (
                "Changes are already in place in "
                f"{mono(', '.join(done[:4]))}{' and more' if len(done) > 4 else ''}, so Gaia has the "
                "Manage permission there. Run the script only if a change in another schema fails "
                "without it."
            )
            if done
            else "Gaia needs the Manage permission on each schema it protects. An admin grants it once.",
            "notestrip" if done else "warnstrip",
        )
        ui._download(
            st,
            "Download the grant script (.sql)",
            lambda: m.download_grant_script(),
            "gaia_grants.sql",
            "text/plain",
            key="gw_grants",
            icon=":material/download:",
            help="Downloads gaia_grants.sql. Nothing runs until an admin runs it.",
            width="stretch",
        )
        note = st.text_input(
            "Reason (required)",
            "" if cfg.policy_schema or cfg.clear_groups else "First setup" if picks else "",
            key="gw_note",
            placeholder="Saved in the audit log",
        )
        old = {str(x) for x in gov["approvers"]}
        added, gone = (
            [x for x in approvers if x not in old],
            [x for x in gov["approvers"] if x not in approvers],
        )
        new = {"policy_schema": schema, "mask_styles": styles}
        if clear != (cfg.clear_groups or gov["sees_values"]):
            new["clear_groups"] = clear
        changed = {k: v for k, v in new.items() if v != getattr(cfg, k)}
        ui._unknown_names(m, [x for x in [*added, *new.get("clear_groups", [])] if x not in unknown])
        if need.button(
            "Save",
            type="primary",
            key="gw_save",
            width="stretch",
            disabled=not (added or gone or changed),
            needs=note,
        ) and _save_who(m, added, gone, changed, note):
            left_on = m.still_sees()["old"]
            st.toast(
                "Saved. Next, approve the changes for the masks in place." if left_on else "Saved.",
                icon=":material/check_circle:",
            )
            redraw.forget(("gw_approvers", "gw_clear", "gw_note"))
            waits = "clear_groups" in new and any(r["kind"] == "mask" for r in gov["waiting"])
            if (unmasked(gov["scan"]) or waits) and schema and clear and m.can_approve_access():
                # now it can suggest the masks, and the ones that wait get the new people
                ui._start(m, "gaia-gov-scan", "Find what's exposed")
            if changed:
                ui._reload()
            refresh()
        meta("More choices are in Settings → Modules → Governance.")


def _still_sees(m: AppModel) -> None:
    """Whom the masks on the tables show real values to, although step 1 doesn't name them (any more)."""

    def said(rows: list[dict[str, Any]]) -> tuple[str, str]:
        who = list(dict.fromkeys(x for r in rows for x in r["who"]))
        at = [f"{ui._short(r['asset'])}.{r['column']}" for r in rows]
        more = f" and {len(at) - 4:,} more" if len(at) > 4 else ""
        return f"{mono(', '.join(who))} still {'sees' if len(who) == 1 else 'see'}", mono(
            ", ".join(at[:4])
        ) + more

    seen = m.still_sees()
    if seen["old"]:
        who, at = said(seen["old"])
        n, waits = len(seen["old"]), sum(r["waits"] for r in seen["old"])
        ends = (
            (f"This ends when {'the change for it is' if n == 1 else 'the changes for them are'} approved.")
            if waits == n
            else (
                f"{waits:,} of these changes {'waits' if waits == 1 else 'wait'} for a decision. For the "
                "others, propose the mask again in the step Review changes."
            )
            if waits
            else "No change is waiting for this. Propose the mask again in the step Review changes."
        )
        row = strip("gov_still", f"{who} real values in {n:,} column{'' if n == 1 else 's'}: {at}. {ends}")
        if row.button("Review these changes" if n > 1 else "Review this change", key="gov_still_go"):
            ui._open_step("Governance", "governance", "review")
    if seen["chosen"]:
        who, at = said(seen["chosen"])
        strip(
            "gov_chosen",
            f"{who} real values in {at}, because someone chose that for "
            f"{'this column' if len(seen['chosen']) == 1 else 'these columns'}. To change it, propose "
            "a mask again in the step Review changes.",
            "notestrip",
        )


def _deciders(m: AppModel, gov: dict[str, Any]) -> list[str]:
    """Who gets the proposals: the people of step 1, without names Databricks doesn't know."""
    unknown = m.not_in_databricks(gov["approvers"])
    return [str(x) for x in gov["approvers"] if x not in unknown]


def _save_who(m: AppModel, added: list[str], gone: list[str], changed: dict[str, Any], note: str) -> bool:
    if mine := [
        x for x in added if m.is_me(x) and not m.alone()
    ]:  # before anything is saved, so it is all or nothing
        st.error(
            f"You can't add {' and '.join(mine)}, because that gives you the role. Another admin can. "
            "Nothing was saved."
        )
        return False
    if changed and ui._guard(m.save_settings, "governance", changed, note) is None:
        return False
    for who in added:
        try:
            m.add_role(who, "security", "*", note)
        except Exception as x:  # its rules explain themselves, like nobody giving themselves a role
            st.error(ui._err(x))
            return False
    return all(ui._guard(m.remove_role, who, "security", "*", note) is not None for who in gone)


def _styles(cfg: Any) -> dict[str, str]:
    """How each kind of data is masked, with a made-up value put through the mask."""
    from gaia.domain.governance import default_strategy, sample_value, short_sample, strategies_for

    out = dict(cfg.mask_styles)
    with st.container(key="panel_rows_styles"):
        panel_head(
            "styles",
            "How each kind of data is masked",
            "Applies to new suggestions and to masks still waiting. Examples are made up.",
        )
        st.markdown(
            '<div class="rowm head"><span>Kind of data</span><span>What others see</span><span>Example</span></div>',
            unsafe_allow_html=True,
        )
        for kind, (label, dtype) in KINDS.items():
            usual = default_strategy(kind, dtype)
            with st.container(key=f"prow_style_{kind}"):
                a, b, c = st.columns([1, 1.4, 1], vertical_alignment="center")
                a.markdown(f"<b>{e(label)}</b>", unsafe_allow_html=True)
                options = strategies_for(dtype)
                now = default_strategy(kind, dtype, cfg.mask_styles)
                how = b.selectbox(
                    f"What others see of {label.lower()}",
                    options,
                    options.index(now),
                    format_func=lambda x: ui.STRATEGY_LABEL[x],
                    key=f"gw_style_{kind}",
                    label_visibility="collapsed",
                )
                c.markdown(
                    mono(short_sample(how, sample_value(kind, dtype), dtype) or "(empty)"),
                    unsafe_allow_html=True,
                )
            if how != usual or kind in out:
                out[kind] = how
    return out


def _who_read_only(gov: dict[str, Any], tags: bool) -> None:
    cfg = gov["cfg"]
    with st.container(key="panel_gov_ro"):
        title("Who decides")
        text("People with the security role and admins approve these changes. An admin sets this up.")
        lines(
            [
                ("Who approves", e(", ".join(gov["approvers"]) or "Nobody yet")),
                ("Who sees real values", e(", ".join(gov["sees_values"]) or "Nobody yet")),
                (
                    "How columns are protected",
                    f"The tag {mono(cfg.policy_tag_key)}" if tags else "A mask on each column",
                ),
                ("Mask functions live in", "" if tags else mono(cfg.policy_schema or "Not set yet")),
            ]
        )


# Governance: find and keep ----------------------------------------------------------------------------------
def governance_find(m: AppModel, gov: dict[str, Any]) -> None:
    scan = gov["scan"] or {}
    # without the choices of step 1 nothing can be masked, and "0 to decide" would read as all is well
    if held := unmasked(scan):
        cfg = m.g.cfg.governance
        checking = any(r["job"] == "gaia-gov-scan" for r in m.running_jobs())
        bar = strip(
            "unprotected",
            f"{held:,} column{'s' if held != 1 else ''} with personal data {'have' if held != 1 else 'has'} no mask. "
            + (
                (
                    "A check is running. Suggestions appear under Review changes."
                    if checking
                    else "Your choices are saved. Check again to get suggestions."
                )
                if cfg.policy_schema and gov["sees_values"]
                else "Suggestions start after you choose who decides and where mask functions live."
            ),
        )
        if not (cfg.policy_schema and gov["sees_values"]) and bar.button(
            "Choose who decides", key="gov_choose"
        ):
            st.session_state["wizard_governance"] = 0
            st.rerun()
    # "0 to decide" after a check that couldn't read the tables would read as all is well too (D-228)
    if errors := scan.get("errors"):
        n, read = len(errors), int(scan.get("tables") or 0)
        strip(
            "unread",
            f"{_count(n, 'table')} couldn't be checked"
            + (
                f". The other {read:,} {'was' if read == 1 else 'were'} checked. "
                if read
                else ", so what is exposed isn't known yet. "
            )
            + "See the reason under Couldn't check.",
        )
    left, right = job_and_numbers()
    with left:
        who = ", ".join(_deciders(m, gov))
        if not who and gov["approvers"]:  # step 1 says why
            who = "you" if m.is_admin() else "an admin"
        job_panel(
            m,
            "gaia-gov-scan",
            "Find what's exposed",
            "Finds personal data that everyone can read, groups that are too broad, and tables with "
            "the wrong owner. It proposes fixes and changes nothing.",
            "Check who can see data",
            f"Suggestions wait for {who} under Review changes."
            if who
            else "Suggestions appear under Review changes.",
            allowed=m.can_approve_access(),
        )
    waiting = gov["waiting"]
    kinds = [str(r["kind"]) for r in waiting]
    with right:
        numbers(
            "scan",
            "Results of the last check",
            [
                ("Tables checked", scan.get("tables")),
                ("Columns with personal data", scan.get("sensitive_columns")),
                (
                    "Already protected",
                    max(0, int(scan.get("protected_columns") or 0) + int(gov["masked_since"])),
                ),
                ("Masks to decide", kinds.count("mask") + kinds.count("policy_tag")),
                ("Group access to decide", kinds.count("grant")),
                ("Table owners to decide", kinds.count("owner")),
            ]
            if scan
            else [],
        )
    if scan and (says := _why_numbers(scan, waiting)):
        meta(says)
    if inherited := scan.get("inherited_access"):
        with st.expander(f"Broad access Gaia can't change ({len(inherited)})"):
            text(
                "These groups get access from the schema or catalog, so removing it on one table has no "
                "effect. Your Databricks admin changes it there."
            )
            ui._table(ui._df(inherited, ["asset", "group", "privilege", "from"]), hide_index=True)
    if skipped := scan.get("skipped"):
        with st.expander(f"Left as they are ({sum(skipped.values())})"):
            for why, n in skipped.items():
                which = [str(x) for x in (scan.get("left") or {}).get(why) or []]
                more = f" and {n - len(which):,} more" if len(which) < n else ""
                st.markdown(
                    f"- {e(str(why))} ({n})" + (f": {mono(', '.join(which))}{more}" if which else ""),
                    unsafe_allow_html=True,
                )
    if errors:
        reasons: dict[str, list[str]] = {}
        for x in errors:
            table, _, said = str(x).partition(": ")
            reasons.setdefault(ui._err(said) if said else "", []).append(ui._short(table))
        with st.expander(f"Couldn't check ({len(errors)})"):
            for said, names in reasons.items():
                text(f"<b>{e(', '.join(names))}</b>: {e(said)}" if said else e(", ".join(names)))


def _schemas_of(rows: list[dict[str, Any]]) -> str:
    """Where the functions of the masks and filters in place are kept, by name."""
    from gaia.services.governance import control_of

    names = sorted({s for r in rows if (s := control_of(r).function_schema)})
    if not names:
        return "the schema that holds the mask functions"
    said = " and ".join(e(n) for n in names)
    return f"the schema{'s' if len(names) > 1 else ''} {said}, which hold{'' if len(names) > 1 else 's'} the mask functions"


def _where_they_stand(scan: dict[str, Any], stands: dict[str, int], masks: int) -> str:
    """Where every column with personal data stood after the last check, so that the numbers add up."""
    parts = [
        f"{int(n):,} {words}"
        for n, words in (
            (scan.get("protected_columns") or 0, "already protected"),
            (stands.get("waiting", 0), "waiting for a decision"),
            (stands.get("approved", 0), "approved and on the way"),
            (stands.get("taken_off", 0), "removed again by people"),
            (stands.get("turned_down", 0), "rejected"),
            (stands.get("cant", 0), "can't be protected, see Left as they are"),
        )
        if int(n)
    ]
    if len(parts) < 2:
        return ""
    said = f"The {int(scan.get('sensitive_columns') or 0):,} columns with personal data at the last check: {', '.join(parts)}."
    if masks and masks < int(stands.get("waiting", 0)):
        said += (
            " One mask can cover the same column in dev and in production, so there are fewer masks "
            "to decide than columns."
        )
    return said


def _why_numbers(scan: dict[str, Any], waiting: list[dict[str, Any]]) -> str:
    """Why "columns with personal data" and "masks to decide" differ, when they do."""
    masks = [r for r in waiting if r["kind"] in ("mask", "policy_tag")]
    if stands := scan.get("unmasked_as"):
        return _where_they_stand(scan, stands, len(masks))
    if not masks or len(masks) == int(scan.get("sensitive_columns") or 0):
        return ""
    asked = sum(1 for r in masks if str(r.get("proposed_by") or "").startswith("user:"))
    also = f", also the {asked:,} that people asked for" if asked else ""
    return (
        "The first number counts columns found by the last check, with or without a mask. Masks "
        f"to decide counts every waiting mask{also}, including earlier checks. Masks you "
        "rejected aren't included."
    )


BACK = {
    "mask": "Put the mask back",
    "row_filter": "Put the filter back",
    "grant": "Put it back",
    "owner": "Put the owner back",
    "policy_tag": "Put the tag back",
}


def governance_keep(m: AppModel, gov: dict[str, Any]) -> None:
    outside = [*gov["changed"], *gov["drifted"]]
    totals(
        [
            ("In place", len(gov["in_place"]), "change"),
            ("Being applied", len(gov["applying"]), "change"),
            ("Changed outside Gaia", len(outside), "change"),
        ]
    )
    for r in gov["applying"]:
        if r.get("publish_error"):
            st.error(f"{r['title']} in {ui._short(r['asset_id'])}: {ui._err(str(r['publish_error']))}")
    if gov["applying"] and (m.can_run_jobs() or m.can_approve_access()):
        n = len(gov["applying"])
        bar = strip(
            "gov_apply",
            f"{n} approved change{'' if n == 1 else 's'} will take effect in a few minutes.",
            "notestrip",
        )
        if job_status.button(m, "gaia-gov-apply", "Apply now", key="wiz_gaia-gov-apply", where=bar):
            ui._start(m, "gaia-gov-apply", "Apply approved changes")
        job_status.busy_note(job_status.state(m, "gaia-gov-apply"))
        job_status.watch(m, {"gaia-gov-apply": None})
    if outside:
        with st.container(key="panel_rows_outside"):
            panel_head("outside", "Changed outside Gaia")
            for r in outside:
                _outside(m, r)
    # an approved change to something in place is in both lists: one row says both
    kept = {str(r["control_id"]) for r in gov["in_place"]}
    going = {str(r["control_id"]) for r in gov["applying"]}

    def state(r: dict[str, Any]) -> tuple[str, str]:
        if not (change := r.get("change_waiting")):
            return "In place", "hi"
        if str(r["control_id"]) in going:
            return "Being removed" if change == "remove" else "In place, being changed", "mid"
        return "In place, removal waiting" if change == "remove" else "In place, change waiting", "mid"

    rows = [
        *((r, "Changed", "lo") for r in outside),
        *((r, "Being applied", "mid") for r in gov["applying"] if str(r["control_id"]) not in kept),
        *((r, *state(r)) for r in gov["in_place"]),
    ]
    with st.container(key="panel_rows_kept"):
        head = panel_head("kept", "Kept in place")
        find = _filter(head, "kept_find") if rows else ""
        shown = [
            x
            for x in rows
            if find
            in f"{x[0]['title']} {x[0]['asset_id']} {x[0].get('summary')} {x[0].get('reviewer')}".lower()
        ]
        if not rows:
            nothing(
                "kept",
                "Nothing is in place yet. Approved changes appear here and are checked every day.",
            )
        elif not shown:
            nothing("kept", "Nothing matches.")
        else:
            with st.container(key="thead_kept"):
                st.markdown(
                    '<div class="rowk"><div>Change</div><div>Who sees what</div><div>Approved by</div><div>Status</div></div>',
                    unsafe_allow_html=True,
                )
        limit = int(st.session_state.get("kept_shown", 25))
        for r, word, cls in shown[:limit]:
            cid = str(r["control_id"])
            with st.container(key=f"pick_kept_{cid}"):
                st.markdown(
                    f'<div class="rowk"><div><b>{e(str(r["title"]))}</b><br>{mono(ui._short(r["asset_id"]))}</div>'
                    f"<span>{e(str(r.get('summary') or ''))}</span>"
                    f"<span>{e(str(r.get('reviewer') or ''))}</span><span>{chip(word, cls)}</span></div>",
                    unsafe_allow_html=True,
                )
                if st.button(f"Open {r['title']}", key=f"kept_{cid}"):
                    ui._open_item("gov_control", cid)
        if len(shown) > limit:
            with st.container(key="more_kept"):
                if st.button(f"Show {len(shown) - limit} more", key="kept_more", type="tertiary"):
                    st.session_state["kept_shown"] = limit + 50
                    st.rerun()
    _taken_off(gov["removed"])
    meta(
        "Turning Governance off leaves masks, filters and access as they are. Never delete "
        f"{_schemas_of([r for r, _, _ in rows])}: tables that use them can't be read without it."
    )


def _taken_off(rows: list[dict[str, Any]]) -> None:
    """What people took off again. Gaia doesn't suggest it a second time, so this is where to find it."""
    if not rows:
        return
    with st.expander(f"Taken off ({len(rows):,})", icon=":material/lock_open:"):
        text(
            "People approved removing these, so they aren't suggested again. Open one to see who did "
            "it and why, or to put it back."
        )
        for r in sorted(rows, key=lambda r: str(r.get("published_at") or ""), reverse=True):
            cid = str(r["control_id"])
            with st.container(key=f"prow_job_off_{cid}", horizontal=True, vertical_alignment="center"):
                st.markdown(
                    f'<b>{e(str(r["title"]))}</b><br><span class="gaia-meta">{mono(ui._short(r["asset_id"]))}, approved by '
                    f"{e(str(r.get('reviewer') or ''))}, off since {e(ui._near(r.get('published_at')))}</span>",
                    unsafe_allow_html=True,
                    width="stretch",
                )
                if st.button("Open", key=f"off_{cid}"):
                    ui._open_item("gov_control", cid)


def _outside(m: AppModel, r: dict[str, Any]) -> None:
    from gaia.services.governance import unchecked

    cid = str(r["control_id"])
    seen = r.get("proposed_at") if r["status"] in WAITING else r.get("reviewed_at")
    with st.container(key=f"prow_job_out_{cid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<b>{e(str(r["title"]))}</b> is no longer in place<br><span class="gaia-meta">'
            f"{mono(ui._short(r['asset_id']))}, found {e(ui._near(seen))}</span>",
            unsafe_allow_html=True,
            width="stretch",
        )
        if r["status"] in WAITING and m.can_approve_access(str(r["asset_id"])):
            if (
                st.button(
                    BACK.get(str(r["kind"]), "Put it back"),
                    key=f"out_ok_{cid}",
                    type="primary",
                    disabled=unchecked(r),
                )
                and ui._guard(m.approve, "gov_control", cid) is not None
            ):
                ui._run().clear()
                ui._done("Approved. It will be put back.")
            with st.popover("Accept the change"):
                meta("This is no longer kept in place.")
                why = st.text_input("Why", key=f"out_why_{cid}")
                if (
                    need.button("Accept it", key=f"out_no_{cid}", needs=why)
                    and ui._guard(m.reject, "gov_control", cid, why) is not None
                ):
                    ui._run().clear()
                    ui._done("Accepted. Saved in the audit log.")
        elif st.button("Open", key=f"out_open_{cid}"):
            ui._open_item("gov_control", cid)


# Pipelines --------------------------------------------------------------------------------------------------
def _area(p: dict[str, Any]) -> str:
    return area_name(p)


def _all(m: AppModel, pls: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Every pipeline with what the lists need, read once a page."""
    cache = ui._run()
    if "pipes" not in cache:
        m.pipelines_ahead(pls)
        cache["pipes"] = {str(p["pipeline_id"]): m.pipeline(str(p["pipeline_id"])) for p in pls}
    got: dict[str, dict[str, Any]] = cache["pipes"]
    return got


def _here(d: dict[str, Any], env: str) -> bool:
    """Whether the current code is what runs there."""
    ref, art = d["deployed"].get(env), d["artifact"]
    return bool(ref and art and ref.code_hash == art.get("code_hash"))


def _state(d: dict[str, Any]) -> tuple[str, str]:
    art = d["artifact"]
    if d["row"].get("status") == "retired":
        return "Retired", ""
    if not art:
        return "No code yet", ""
    if art["status"] in WAITING:
        return "Code waiting", "mid"
    if art["status"] not in DONE:
        return "Sent back", "lo"
    if d["out_of_step"]:
        return "Code out of date", "lo"
    if _here(d, "prod"):
        return "Live", "hi"
    return ("In dev", "hi") if _here(d, "dev") else ("Code approved", "hi")


def _tables(d: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        x
        for x in d["datasets"]
        if x.get("kind") != "temp_view" and x.get("layer") not in ("validation", "quarantine")
    ]


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def pipes_draft(m: AppModel, pls: list[dict[str, Any]], pid: str | None) -> None:
    left, right = job_and_numbers()
    with left:
        job_panel(
            m,
            "gaia-pipe-draft",
            "Draft pipelines",
            "Turns approved mappings into pipeline code, one pipeline per subject area. Approved "
            "quality rules become checks on every load.",
            "Draft pipelines now",
            "The code appears under Review code. Drafting changes nothing in production.",
        )
    # what the last run said may be over by now
    waiting = m.not_ready(m.last_stats("gaia-pipe-draft").get("waiting") or {})
    said = _leaving(m, pls)
    if pls:
        every = _all(m, pls)
        with right, st.container(key="panel_rows_pipes"):
            panel_head("pipes", _count(len(pls), "pipeline"))
            st.markdown(
                html_table(
                    ["Pipeline", "Status"],
                    [
                        (
                            f"<b>{e(_area(p))}</b><br><span class='gaia-meta'>"
                            f"{_count(len(_tables(every[str(p['pipeline_id'])])), 'table')}, code version "
                            f"{(every[str(p['pipeline_id'])]['artifact'] or {}).get('pipeline_version') or p['version']}"
                            f"{_runs_meanwhile(every[str(p['pipeline_id'])])}"
                            f"{_unsure(every[str(p['pipeline_id'])])}</span>",
                            chip(*_state(every[str(p["pipeline_id"])])),
                        )
                        for p in pls
                    ],
                ),
                unsafe_allow_html=True,
            )
    now = m.outside_pipelines()
    ready = "Its code is approved. Choose Draft pipelines now to put it in a pipeline."
    left_out = {
        k: "; ".join(str(x)[:1].upper() + str(x)[1:] for x in v).rstrip(".") + "."
        for k, v in waiting.items()
        if k not in now["newer"]
    }
    left_out |= dict.fromkeys(now["new"], ready)
    left_out |= dict.fromkeys(
        now["retired"], "Its pipeline was retired. You can reopen it in the step Release."
    )
    left_out = {k: v for k, v in left_out.items() if k not in said}  # production loads these
    if left_out:
        with st.expander(f"Not in a pipeline yet ({len(left_out)})", expanded=bool(now["new"])):
            for name, says in left_out.items():
                st.markdown(f"**{e(str(name))}**: {e(says)}")
    if now["newer"]:
        with st.expander(f"Newer code waits ({len(now['newer'])})"):
            for name in now["newer"]:
                st.markdown(
                    f"**{e(name)}**: The pipeline keeps loading the previously approved code. Approve the "
                    "newer code under Mapping to use it."
                )
    connect.panel(m)
    if pid:
        every = _all(m, pls)
        _sources(m, every[pid], pid)
        # the step says how many sources wait in all pipelines, and this page shows those of one
        for p in pls:
            other = str(p["pipeline_id"])
            n = 0 if other == pid else _to_confirm(every[other])
            if n and st.button(
                f"Show the {_count(n, 'source')} to confirm in {_area(p)}",
                key=f"psrc_other_{other}",
                icon=":material/arrow_forward:",
            ):
                st.session_state["pipe_next"] = other
                st.rerun()


def _to_confirm(d: dict[str, Any]) -> int:
    return sum(r["status"] in WAITING for r in d["sources"])


def with_work(m: AppModel, pls: list[dict[str, Any]], step: str, now: str) -> str:
    """The pipeline a step opens on: ``now`` when there is something to do for it there, or nowhere, else the first
    one that has something."""
    every = _all(m, pls)

    def has(d: dict[str, Any]) -> bool:
        art = d["artifact"] or {}
        if step == "build":
            return _to_confirm(d) > 0
        if step == "review":
            checks, agreed = _open_parts(d)
            return art.get("status") in WAITING or checks > 0 or not agreed
        ready = art.get("status") in DONE and not d["out_of_step"]
        if step == "dev":
            return ready and _test(d)[0] != "Passed"
        return step == "release" and ready and _test(d)[0] == "Passed" and not _here(d, "prod")

    if has(every[now]):
        return now
    return next((str(p["pipeline_id"]) for p in pls if has(every[str(p["pipeline_id"])])), now)


def _runs_meanwhile(d: dict[str, Any]) -> str:
    """The status is about the newest code, and what runs can be older."""
    if not d["deployed"].get("prod") or _here(d, "prod"):
        return ""
    return "<br>An earlier version runs in production"


def _leaving(m: AppModel, pls: list[dict[str, Any]], only: str | None = None) -> set[str]:
    """Says which tables production loads and the version that waits would take out. Returns their projects' names."""
    projects = {str(p["project_id"]): p for p in m.mapping_projects()}
    leaves = m.leaves_production()
    for pid, gone in leaves.items():
        if only and pid != only:
            continue
        area = next((_area(p) for p in pls if str(p["pipeline_id"]) == pid), pid)
        for table_, project, name in gone:
            back = (projects.get(project) or {}).get("status") != "archived"
            if only and not back:  # what changed says so already
                continue
            strip(
                f"leaves_{table_}",
                (
                    f"<b>{e(table_)}</b> loads in production, but isn't in the new version of {e(area)}. If "
                    "you release that version, the table stays but gets no new rows. "
                )
                + (
                    "To keep it, choose Draft pipelines now in step 1, once its mapping's code is approved."
                    if back
                    else (
                        f"Its mapping project {e(name)} was archived. To keep the table, restore the project "
                        "under Mapping."
                    )
                ),
            )
    return {name for gone in leaves.values() for _, _, name in gone}


def _unsure(d: dict[str, Any]) -> str:
    n = _to_confirm(d)
    return f"<br><b>{_count(n, 'source')} to confirm</b>" if n else ""


ARRIVES = {
    "unity_catalog": "Already in the catalog",
    "auto_loader": "Files dropped in a folder, loaded as they arrive",
    "lakeflow_connect": "A managed connector",
}


def _clear(m: AppModel, todo: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The sources with nothing to decide: the table is in the catalog and nothing is missing. A person still says
    yes, to all of them at once."""
    thr = m.g.cfg.review.bulk_approve_min_confidence
    return [
        r
        for r in todo
        if r.get("ingestion_path") == "unity_catalog"
        and not loads(r.get("gaps_json"), [])
        and approvable_together("pipeline_source", r, thr)
    ]


def _nothing_to_decide(clear: int, todo: int) -> str:
    one = clear == 1
    if clear == todo:
        who = "This table is" if one else f"All {clear} tables are"
        return (
            f"{who} already in your catalog, and the pipeline reads {'it' if one else 'them'} "
            f"directly. You can confirm {'it' if one else 'them'} together."
        )
    return (
        f"{clear} of the {todo} {'is' if one else 'are'} already in your catalog. Check the "
        f"{'other one' if todo - clear == 1 else f'other {todo - clear}'} yourself."
    )


def _sources(m: AppModel, d: dict[str, Any], pid: str) -> None:
    rows = d["sources"]
    todo = [r for r in rows if r["status"] in WAITING]
    sure = _clear(m, todo)
    with st.container(key="panel_rows_psrc"):
        head = panel_head(
            "psrc",
            "Where the data comes from",
            f"{e(_area(d['row']))}. Confirm how each source arrives."
            if len(sure) < len(todo)
            else e(_area(d["row"])),
        )
        if not rows:
            nothing("psrc", "This pipeline reads tables that are already mapped.")
            return
        going = desk.going(m, "approve_psrc")
        if (
            sure
            and m.can_run_jobs()
            and head.button(
                f"Confirm {'it' if len(sure) == 1 else f'all {len(sure)}'}"
                if len(sure) == len(todo)
                else f"Confirm the {_count(len(sure), 'clear one')}",
                key="psrc_all",
                type="primary",
                disabled=going,
            )
        ):
            ui._approve_many(m, "psrc", {"pipeline_source": [str(r["source_id"]) for r in sure]}, {})
        desk.show(m, "approve_psrc", lambda _: refresh())
        if sure:
            with st.container(key="pad_psrc_sure"):
                text(_nothing_to_decide(len(sure), len(todo)))
        with st.container(key="thead_psrc"):
            st.markdown(
                '<div class="rowk"><div>Source</div><div>How it arrives</div><div>Lands in</div><div></div></div>',
                unsafe_allow_html=True,
            )
        for r in rows[:100]:
            sid, path = str(r["source_id"]), str(r.get("ingestion_path"))
            how = chip("Not in Databricks yet", "mid") if path == "flag" else e(ARRIVES.get(path, path))
            kind = str(r.get("connector_type") or "").replace("files:", "")
            sub = f"{kind.upper()} files" if str(r.get("connector_type")).startswith("files:") else kind
            with st.container(key=f"prow_job_src_{sid}", horizontal=True, vertical_alignment="center"):
                lands = (
                    mono(ui._short(r["landing_table"]))
                    if r.get("landing_table")
                    else "<span>No copy needed</span>"
                )
                st.markdown(
                    f'<div class="rowk"><div><b>{e(ui._short(r["asset_id"]))}</b><span class="gaia-meta">{e(sub)}</span>'
                    f"</div><span>{how}</span>{lands}"
                    f"<span>{'' if r in todo else status_chip(r['status'])}</span></div>",
                    unsafe_allow_html=True,
                    width="stretch",
                )
                box = st.container(key=f"small_src_{sid}", width="content")
                if box.button("Review" if r in todo and r not in sure else "Open", key=f"src_{sid}"):
                    ui._open_item("pipeline_source", sid)


def pipes_review(m: AppModel, d: dict[str, Any] | None, pid: str | None) -> None:
    if not d or not pid:
        none_yet("preview", "No pipeline yet", "Draft pipelines first.")
        return
    art = d["artifact"]
    with st.container():  # always there, so the tabs under it keep their place when the line comes and goes
        if art and d["out_of_step"]:
            strip(
                "outofstep",
                (
                    "A mapping this pipeline loads was changed, so this code is out of date. Approve the "
                    "mapping's new code under Mapping. Then choose Draft pipelines now in step 1."
                )
                if d["mapping_moved"]
                else (
                    "A check or a mask was changed, so this code is out of date and is being rewritten. "
                    "Approve the new version here. If nothing changes in a few minutes, choose Draft "
                    "pipelines now in step 1."
                ),
            )
            job_status.watch(m, {"gaia-pipe-draft": None})  # the page moves on when the new version is there
        if art and not _here(d, "prod"):
            _leaving(m, [d["row"]], pid)
    left, right = st.columns([2, 1], gap="medium")
    with left, st.container(key="panel_rows_pcode"):
        # the names stay as they are: a tab whose name changes sends the person back to the first one
        changed, code_tab, checks, when = st.tabs(
            ["What changed", "All the code", "Checks", "Schedule and cost"]
        )
        code = m.pipeline_code(pid)
        with changed, st.container(key="pad_pchanged"):
            why = [str(x) for x in loads((art or {}).get("change_reasons_json"), [])]
            if art and (says := loads_what(d)):
                text(f"<b>{e(says)}</b>")
            if not why:
                text("The same tables, with new code." if art else "No code yet. Draft pipelines first.")
            against = next(
                (x for x in loads((art or {}).get("evidence_json"), []) if str(x).startswith(COMPARED)), None
            )
            if against:
                meta(f"{e(str(against))}.")
            named = {str(t["dataset"]) for t in d["datasets"]}
            for x in why:
                table_, _, what = x.partition(": ")
                text(
                    f"<b>{e(table_)}</b>: {e(what)}."
                    if table_ in named and what
                    else f"<b>{e(x.split(' ', 1)[0])}</b> {e(x.split(' ', 1)[1])}."  # starts with a table's name
                    if " is no longer built" in x
                    else f"{e(x[:1].upper() + x[1:])}."
                )
            if art and (back := _back_today(m, d, pid)):
                row_ = strip("rowsback", e(_back_words(back)))
                if row_.button("See the rows", key=f"rowsback_{pid}"):
                    _rows_back(back)
            if code["withheld"]:
                st.info(code["withheld"], icon=":material/visibility_off:")
            if art:
                with st.expander("See the code that changed", key="pchanged_code"):
                    ui._diff_view(code["diff"])
        with code_tab, st.container(key="pad_pcode"):
            if art:
                ui._files_view(m, pid, code["files"], key=pid)
        with checks:
            _checks(m, d)
            _old_rows(m, pid)
        with when, st.container(key="pad_pwhen"):
            _schedule(m, d["row"], pid)
    with right, st.container(key="panel_side"):
        _code_decision(m, d, pid)


def _open_parts(d: dict[str, Any]) -> tuple[int, bool]:
    """How many checks wait for a decision, and whether the schedule is settled."""
    return sum(r["status"] in WAITING for r in d["expectations"]), d["row"].get("status") not in (
        *WAITING,
        "rejected",
    )


def _also_open(d: dict[str, Any]) -> None:
    n, agreed = _open_parts(d)
    left = [
        *([f"{_count(n, 'check')} (under Checks)"] if n else []),
        *([] if agreed else ["when it runs (under Schedule and cost)"]),
    ]
    if left:
        meta(f"Also to decide: {' and '.join(left)}.")


def loads_what(d: dict[str, Any]) -> str:
    """What the pipeline does, for someone who doesn't read code: "Fills customer from mbr and cust. Runs every
    day, 02:30 UTC." """

    tables = _tables(d)
    ends = [t for t in tables if t.get("target_object")] or tables  # not the steps in between
    fills = list(dict.fromkeys(str(t.get("target_object") or t["dataset"]).split(".")[-1] for t in ends))
    # "flag": a table Gaia only points out, not one this pipeline reads
    read = [r for r in d["sources"] if r.get("ingestion_path") != "flag"]
    froms = list(
        dict.fromkeys(
            "the files that arrive"
            if r.get("ingestion_path") == "auto_loader"
            else ui._short(str(r["asset_id"]))
            for r in read
        )
    )
    if not fills:
        return ""
    row = d["row"]
    when = job_status.said({"cron": row.get("schedule"), "timezone": row.get("timezone")})
    runs = "Runs when someone starts it" if when == "By hand" else "Runs " + when[:1].lower() + when[1:]
    return f"Fills {_names(fills)}" + (f" from {_names(froms)}" if froms else "") + f". {runs}."


def _names(xs: list[str], most: int = 4) -> str:
    said = xs if len(xs) <= most else [*xs[: most - 1], f"{len(xs) - most + 1} more"]
    return " and ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)


def _checks(m: AppModel, d: dict[str, Any]) -> None:
    rows = [r for r in d["expectations"] if r["status"] != "retired"]
    if not rows:
        nothing("pexp", "No checks on this pipeline. Approved quality rules on its tables appear here.")
        return
    todo = [r for r in rows if r["status"] in WAITING]
    may = m.can_run_jobs() and not m.read_only()
    if said := st.session_state.pop("pexp_said", None):
        st.success(said)
    if todo and may:
        with st.container(key="prow_job_pexp_all", horizontal=True, vertical_alignment="center"):
            st.markdown(
                f'<div class="gaia-meta">{_count(len(todo), "check")} to decide, tested on every row '
                "loaded. For each check, choose what happens to a failing row, then approve it, or "
                "reject it to leave it out.</div>",
                unsafe_allow_html=True,
                width="stretch",
            )
            if len(todo) > 1 and st.button("Approve them all", key="pexp_all"):
                res = ui._guard(m.approve_checks, [(str(r["expectation_id"]), _fail_edit(r)) for r in todo])
                if res is not None and res.skipped:
                    ui._issues(list(dict.fromkeys(str(x) for x in res.skipped.values())))
                elif res is not None:
                    _none_fail(m)
                    refresh()
    for r in [*todo, *(x for x in rows if x not in todo)]:  # the ones to decide come first
        xid = str(r["expectation_id"])
        with st.container(key=f"prow_exp_{xid}"):
            a, b, c = st.columns([1.2, 1.1, 1.05], gap="small", vertical_alignment="center")
            name = str(r.get("description") or str(r["expectation_name"]).replace("_", " ").capitalize())
            a.markdown(
                f"<b>{e(name)}</b><br><span class='gaia-meta'>{e(str(r['dataset']))}: "
                f"{e(check_words.said(str(r['expectation_sql'])))}</span>",
                unsafe_allow_html=True,
            )
            if r not in todo or not may:
                says = ui.PIPE_ACTION.get(str(r["action"]), str(r["action"]))
                b.markdown(e("Left out" if r["status"] == "rejected" else says), unsafe_allow_html=True)
                with c.container(key=f"small_pexpd_{xid}", horizontal=True, vertical_alignment="center"):
                    st.markdown(status_chip(r["status"]), unsafe_allow_html=True, width="content")
                    if may and r not in todo and st.button("Change", key=f"pexp_chg_{xid}", type="tertiary"):
                        ui._open_item("pipeline_expectation", xid)  # change it, take it out or bring it back
                continue
            # rows that are dropped are gone before anyone could see them, so Gaia doesn't offer it (D-254)
            actions = [x for x in ui.PIPE_ACTION if x != "drop" or r["action"] == "drop"]
            b.selectbox(
                f"If this fails: {name}",
                actions,
                actions.index(str(r["action"])) if r["action"] in actions else 0,
                format_func=lambda x: ui.PIPE_ACTION[x],
                key=f"pexp_{xid}",
                label_visibility="collapsed",
            )
            with c.container(key=f"small_pexp_{xid}", horizontal=True):
                if (
                    st.button("Approve", key=f"pexp_ok_{xid}")
                    and ui._guard(m.approve, "pipeline_expectation", xid, edits=_fail_edit(r)) is not None
                ):
                    _none_fail(m)
                    refresh()
                with st.popover("Reject"):
                    why = st.text_input("Why", key=f"pexp_why_{xid}")
                    if (
                        need.button("Reject it", key=f"pexp_no_{xid}", needs=why)
                        and ui._guard(m.reject, "pipeline_expectation", xid, why) is not None
                    ):
                        refresh()


def _none_fail(m: AppModel) -> None:
    """The window with the rows opens only when there are some, so say that Gaia looked and found none."""
    if n := m.tried_clean:
        st.session_state["pexp_said"] = (
            "Approved. No rows fail it today, so nothing is set aside."
            if n == 1
            else f"Approved. No rows fail these {n} checks today, so nothing is set aside."
        )


def _old_rows(m: AppModel, pid: str) -> None:
    """Failing rows are kept until someone looks at them and deletes them."""
    if not m.can_run_jobs() or m.read_only() or not m.set_aside(pid):
        return
    days = int(m.g.cfg.pipelines.quarantine_retention_days)
    before = (items.now().date() - dt.timedelta(days=days)).isoformat()
    with st.container(key="prow_job_old_rows", horizontal=True, vertical_alignment="center"):
        st.markdown(
            '<div class="gaia-meta">Failing rows stay in a separate table until someone deletes '
            f"them. Rows older than {days} days are shown before you delete them.</div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        if st.button("Delete old failing rows", key=f"oldrows_{pid}"):
            n = ui._guard(m.delete_set_aside, pid, before, _said=lambda n: OLD_ROWS if n else NO_OLD_ROWS)
            if n:
                refresh()


OLD_ROWS = "Rows will be deleted after the next load."
NO_OLD_ROWS = "No failing rows are that old."


def _fail_edit(r: dict[str, Any]) -> dict[str, Any] | None:
    pick = st.session_state.get(f"pexp_{r['expectation_id']}", r["action"])
    return {"action": pick} if pick != r["action"] else None


def _schedule(m: AppModel, row: dict[str, Any], pid: str) -> None:
    from gaia.services import schedules as sched

    cron, cap = str(row.get("schedule") or ""), float(row.get("monthly_cost_alert") or 0)
    zone = str(row.get("timezone") or "UTC")
    now = sched.describe(cron)
    may = m.can_run_jobs() and not m.read_only()
    kinds = ["daily", "weekly", *(["custom"] if now["kind"] == "custom" else [])]
    names = {"daily": "Every day", "weekly": "Every week", "custom": "On its own schedule"}
    weekly = (st.session_state.get(f"ps_kind_{pid}") or now["kind"]) == "weekly"
    cols = st.columns([1.2, 0.9, 1, 1.3] if weekly else 3, vertical_alignment="bottom")
    of, limited = (cols[2], cols[3]) if weekly else (cols[1], cols[2])
    kind = cols[0].selectbox(
        "Runs",
        kinds,
        kinds.index(now["kind"]),
        format_func=lambda x: names[x],
        key=f"ps_kind_{pid}",
        disabled=not may,
    )
    new = cron
    if kind != "custom":
        day = "MON"
        if kind == "weekly":
            day = cols[1].selectbox(
                "On",
                ui.DAYS,
                ui.DAYS.index(now["day"]) if now.get("day") in ui.DAYS else 0,
                format_func=lambda x: str(x).capitalize(),
                key=f"ps_day_{pid}",
                disabled=not may,
            )
        at = of.time_input(
            f"At ({zone})",
            dt.time(int(now.get("hh") or 0), int(now.get("mm") or 0)),
            key=f"ps_at_{pid}",
            disabled=not may,
        )
        new = sched.daily(at.hour, at.minute) if kind == "daily" else sched.weekly(day, at.hour, at.minute)
    else:
        of.text_input("Cron", cron, disabled=True, key=f"ps_cron_{pid}")
    limit = limited.number_input(
        "Warn above ($ a month)",
        0.0,
        None,
        cap,
        50.0,
        key=f"ps_cap_{pid}",
        format="%.0f",
        disabled=not may,
    )
    here = job_status.said({"cron": new, "timezone": zone})  # the same time on this person's clock
    if kind != "custom" and here != sched.words({"cron": new, "timezone": zone}):
        meta(f"For you: {here[:1].lower() + here[1:]}.")
    edits: dict[str, Any] = {}
    if kind != "custom" and sched.describe(new) != now:
        edits["schedule"] = new
    if float(limit) != cap:
        edits["monthly_cost_alert"] = float(limit)
    turned_down = row.get("status") == "rejected"  # it waits for another one
    waiting = row.get("status") in WAITING or turned_down
    if row.get("status") == "retired":
        return
    if may and st.button(
        "Save schedule" if edits or not waiting else "Approve this schedule",
        key=f"ps_save_{pid}",
        disabled=not edits and not waiting,
    ):
        if turned_down and ui._guard(m.reopen_item, "pipeline", pid) is None:
            return
        done = (
            ui._guard(m.approve, "pipeline", pid, edits=edits or None)
            if waiting
            else ui._guard(m.change_item, "pipeline", pid, edits)
        )
        if done is not None:
            refresh()
    if m.pipeline(pid)["schedule_waits"]:
        meta("Production still runs on the old schedule. Release the pipeline again to use this one.")
    est = loads((m.pipeline(pid)["artifact"] or {}).get("cost_estimate_json"), {})
    if est.get("monthly_estimate") is not None:
        meta(
            f"Estimated cost: about ${float(est['monthly_estimate']):,.0f} a month. "
            f"{e(str(est.get('basis') or ''))}"
        )
    meta("Warnings are sent at 80% and 100% of the monthly amount. Pipelines are never stopped over cost.")


def _sure_parts(m: AppModel, d: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """What can be approved with the code: the waiting checks Gaia is sure about, as they are, and when it runs, in
    words. One that keeps rows out, or that someone just changed on the page, is decided on its own."""
    if not m.can_run_jobs():
        return [], ""
    thr, row = m.g.cfg.review.bulk_approve_min_confidence, d["row"]
    back = {str(x["of"]).rsplit(".", 1)[-1] for x in _back_today(m, d, str(row.get("pipeline_id") or ""))}
    checks = [
        r
        for r in d["expectations"]
        if approvable_together("pipeline_expectation", r, thr)
        and str(r["dataset"]).removeprefix("stg_") not in back  # rows would load again: decided on its own
        and not _fail_edit(r)
        and m.review.may(m.actor, r, "pipeline_expectation", "approve")
    ]
    if row.get("status") not in WAITING or not m.review.may(m.actor, row, "pipeline", "approve"):
        return checks, ""
    when = job_status.said({"cron": row.get("schedule"), "timezone": row.get("timezone")})
    cap = float(row.get("monthly_cost_alert") or 0)
    return checks, when + (f". Warning above ${cap:,.0f} a month" if cap else "")


def _with_it(checks: list[dict[str, Any]], when: str, pid: str) -> bool:
    """Shows exactly what would be approved with the code, and whether this person wants that."""
    items_ = [f"When it runs: {e(when)}."] if when else []
    for r in checks:
        name = str(r.get("description") or str(r["expectation_name"]).replace("_", " ").capitalize())
        does = ui.PIPE_ACTION.get(str(r["action"]), str(r["action"]))
        items_.append(f"{e(name.rstrip('.'))} ({e(str(r['dataset']))}). If this fails: {e(does)}.")
    text("<b>Other high-confidence items</b><ul>" + "".join(f"<li>{x}</li>" for x in items_) + "</ul>")
    return st.checkbox("Approve these with the code", key=f"pwith_{pid}")


def _code_decision(m: AppModel, d: dict[str, Any], pid: str) -> None:
    art = d["artifact"]
    title("Your decision")
    if not art:
        text("There is no code to decide on yet.")
        return
    change, waiting = str(art.get("change_class") or "new"), art["status"] in WAITING
    breaking = change == "breaking"
    lines(
        [
            ("Version", f"{art.get('pipeline_version')}{', the first' if change == 'new' else ''}"),
            ("Tables", len(_tables(d))),
            ("Breaks anything", chip("Yes", "lo") if breaking else "No"),
            ("Status", "" if waiting else status_chip(art["status"])),
            ("Decided by", "" if waiting else e(str(art.get("reviewer") or ""))),
        ]
    )
    if not waiting:
        meta(e(str(art.get("review_note") or "")) or "New code comes back here to approve.")
        _also_open(d)
        if (
            art["status"] in DONE
            and not d["out_of_step"]
            and not _here(d, "dev")
            and st.button("Test it in dev", key="pdec_dev", width="stretch")
        ):
            _go(2)
        if (nxt := m.next_pipeline(pid)) and st.button(
            f"Review {_area(nxt)} next", key="pdec_next", width="stretch"
        ):
            st.session_state["pipe_next"] = str(nxt["pipeline_id"])
            _go(1)
        return
    halves = breaking and "owner" in (loads(art.get("approvals_needed_json"), []) or [])
    alone = m.alone()
    if breaking and not alone:
        strip(
            "breaking",
            (
                "Two approvals needed. 1 of 2: the table's business owner accepts the impact on users. 2 "
                "of 2: an engineer approves the code."
            )
            if halves
            else (
                "Approval 2 of 2: the business owner accepted the impact on users. An engineer approves "
                "the code."
            ),
        )
    if m.read_only():
        return
    if d["out_of_step"]:
        text("This code is out of date, so there is nothing to approve yet. The new version appears here.")
        return
    aid = str(art["artifact_id"])
    ask = asks.ask_for("pipeline_artifact", art)
    if ask and alone:
        ask = asks.in_one(ask, art)
    if ask:
        st.markdown(asks.head(ask), unsafe_allow_html=True)
    if not m.review.may(m.actor, art, "pipeline_artifact", "approve"):
        st.markdown(asks.waits_for(art, m.is_me), unsafe_allow_html=True)
        return
    if ask:
        st.markdown(asks.outcome(ask), unsafe_allow_html=True)
    _also_open(d)
    checks, when = ([], "") if breaking else _sure_parts(m, d)
    both = bool(checks or when) and _with_it(checks, when, pid)
    note = st.text_area("Note (optional)", key=f"pnote_{pid}", height=80)
    if st.button(
        "Approve the code and these"
        if both
        else "Accept the change (1 of 2)"
        if halves and not alone
        else "Approve code",
        key=f"papprove_{pid}",
        type="primary",
        icon=":material/check:",
        width="stretch",
    ):
        done = (
            ui._guard(
                m.approve_code_and,
                aid,
                [str(r["expectation_id"]) for r in checks],
                pid if when else None,
                note or None,
            )
            if both
            else ui._guard(m.approve, "pipeline_artifact", aid, note=note or None)
        )
        if done is not None:
            ui._run().clear()
            ui._done(
                "Accepted, 1 of 2. An engineer approves the code next."
                if halves and not alone
                else "Approved. Test it in dev next."
            )
    with st.popover("Reject", width="stretch"):
        why = st.text_input("Reason for rejecting", key=f"preason_{pid}")
        if (
            need.button("Reject it", key=f"preject_{pid}", needs=why)
            and ui._guard(m.reject, "pipeline_artifact", aid, why) is not None
        ):
            ui._run().clear()
            ui._done("Rejected.")


def _go(step: int) -> None:
    st.session_state["wizard_pipelines"] = step
    st.rerun()


def _test(d: dict[str, Any]) -> tuple[str, str, Any]:
    """The last test in dev of the current code: word, color, when."""
    art = d["artifact"] or {}
    rep = loads(art.get("validation_report_json"), {})
    dev = [r for r in d["deployments"] if r["env"] == "dev"]
    ran = rep.get("first_run") or {}
    if ran and _here(d, "dev"):
        ok = str(ran.get("state")) == "COMPLETED"
        return ("Passed", "hi", dev[0]["deployed_at"] if dev else None) if ok else ("Failed", "lo", None)
    if rep:
        return ("Code checked", "hi", rep.get("checked_at")) if rep.get("ok") else ("Failed", "lo", None)
    return "Not tested yet", "", None


def _dev_note(m: AppModel, pls: list[dict[str, Any]]) -> str:
    """Where a test writes: every schema the pipelines on this page have, from the pipelines themselves. A setting
    names one, and a pipeline whose tables are in another catalog doesn't use it."""
    own: list[str] = []
    files: list[str] = []
    for p in pls:
        spec = loads(p.get("spec_json"), {})
        cat, sch = spec.get("catalog"), spec.get("schema")
        if (
            not cat or not sch or spec.get("style") == "sql_job"
        ):  # a SQL job writes to the table that is there
            continue
        dev = f"{cat}.{sch}"
        if _area(p) == LANDING:
            files.append(dev)
        elif dev.lower() != m.g.cfg.pipeline_prod_schema(cat).lower():
            own.append(dev)
    own, files = list(dict.fromkeys(own)), list(dict.fromkeys(files))
    said = []
    if own:
        said.append(
            f"A test writes to {_names(own)} and never to production."
            + (
                " The tables you built in Mapping are there too, and a test loads them again."
                if m.g.cfg.mapping.target_schema.lower() in {x.lower() for x in own}
                else ""
            )
        )
    if files:
        said.append(
            f"New files are loaded into {_names(files)}, also in a test, because your mappings read "
            "them there."
        )
    return " ".join(said)


def pipes_test(m: AppModel, pls: list[dict[str, Any]], pid: str | None) -> None:
    if not pls or not pid:
        none_yet("ptest", "No pipeline yet", "Draft pipelines first.")
        return
    every = _all(m, pls)
    left, right = st.columns([2, 1], gap="medium")
    said = left.container()
    with left, st.container(key="panel_rows_ptest"):
        panel_head("ptest", "Test in dev")
        for p in pls:
            _test_row(m, p, every[str(p["pipeline_id"])], str(p["pipeline_id"]) == pid, said)
    with right, st.container(key="panel_side"):
        _last_test(m, every[pid])
    if says := _dev_note(m, pls):
        strip("devnote", e(says), "notestrip")
    if not m.can_run_jobs():
        st.info("An engineer or admin tests and deploys pipelines.")


def _test_row(m: AppModel, p: dict[str, Any], d: dict[str, Any], chosen: bool, said: Any) -> None:
    pid, art = str(p["pipeline_id"]), d["artifact"]
    approved = bool(art and art["status"] in DONE)
    word, cls, when = _test(d)
    going = [
        s
        for j in ("gaia-pipe-validate", "gaia-pipe-deploy")
        if (s := job_status.state(m, j, {"pipeline": pid})).busy
    ]
    if going and m.can_run_jobs():  # not the result of the run before this one
        (word, cls), when = job_status.CHIP[going[0].state], None
    with st.container(key=f"prow_job_test_{pid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="rowt"><div><b>{e(_area(p))}</b><span class="gaia-meta">Code version '
            f"{(art or {}).get('pipeline_version') or p['version']}</span></div>"
            f"<span>{chip(word, cls) if cls else e(word)} {e(ui._near(when)) if when else ''}</span></div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        bar = st.container(key=f"small_test_{pid}", width="content")
        ui._pipe_job(
            m,
            "gaia-pipe-validate",
            "Test without writing",
            pid,
            primary=chosen and not approved,
            where=bar,
            say=said,
            about=_area(p),
        )
        ui._pipe_job(
            m,
            "gaia-pipe-deploy",
            "Run in dev again" if _here(d, "dev") else "Deploy to dev and run",
            pid,
            disabled=not approved,
            help="" if approved else "Approve the code first.",
            primary=chosen and approved and not _here(d, "dev"),
            where=bar,
            say=said,
            about=_area(p),
        )
    if not approved and m.can_run_jobs():  # why the second button is off, without having to hover over it
        with st.container(key=f"note_job_test_{pid}"):
            meta("Approve the code in the previous step to open <b>Deploy to dev and run</b>.")


def _aside(m: AppModel, pid: str, env: str, n: Any) -> None:
    """The way to the rows a run kept aside: a count alone doesn't tell a wrong code from a wrong check."""
    where = "production" if env == "prod" else "dev"
    if _whole(n) and st.button(f"See the rows kept aside in {where}", key=f"aside_{env}_{pid}"):
        _rows_aside(m, pid, env)


@st.dialog("Rows kept aside", width="large")
def _rows_aside(m: AppModel, pid: str, env: str) -> None:
    with st.spinner("Reading the rows\u2026"):
        try:
            got = m.rows_aside(pid, env)
        except Exception as err:
            st.error(ui._err(err))
            return
    got = [x for x in got if x["seen"].total or x["seen"].rows is None]
    if not got:
        text("No rows are kept aside.")
        return
    text(
        "These rows failed a check, so they aren't in the new table. They stay in a separate "
        "table. If they are right, change the check. If they are wrong, correct them at the "
        "source."
    )
    for x in got:
        if x["checks"]:
            text(f"<b>{e(ui._short(x['of']))}</b>, by the check they failed:")
            lines([(k, f"{v:,} row{'' if v == 1 else 's'}") for k, v in x["checks"].items()])
    leaving.rows_of([x["seen"] for x in got])


def _last_test(m: AppModel, d: dict[str, Any]) -> None:
    rep = loads((d["artifact"] or {}).get("validation_report_json"), {})
    est = loads((d["artifact"] or {}).get("cost_estimate_json"), {})
    title(f"Last test: {_area(d['row'])}")
    if not rep and not est:
        text("Not tested yet.")
        return
    ran = rep.get("first_run") or {}
    # the run of this test: a test without writing loads nothing, and the run before it was another version's
    this = [r for r in d["runs"] if r["env"] == "dev" and r["update_id"] == ran.get("update_id")]
    run = this[0] if this else {}
    cost = est.get("monthly_estimate")
    lines(
        [
            # a run in dev without "Test without writing" first leaves no code check
            (
                "Code check",
                "" if "ok" not in rep else chip("Passed", "hi") if rep["ok"] else chip("Failed", "lo"),
            ),
            ("Run in dev", _run_chip(ran.get("state")) if ran else ""),
            ("Rows loaded", _whole(run.get("rows_upserted"))),
            ("Rows dropped", _whole(run.get("rows_dropped"))),
            ("Rows kept aside", _whole(run.get("rows_quarantined"))),
            ("Took", e(_lasted(run.get("duration_s")))),
            ("Expected cost", f"${float(cost):,.0f} a month" if cost is not None else ""),
        ]
    )
    _aside(m, str(d["row"].get("pipeline_id") or ""), "dev", run.get("rows_quarantined"))
    ui._issues([str(x) for x in rep.get("errors", [])])
    for x in rep.get("reconciliation", []):
        meta(e(str(x)))


def _whole(v: Any) -> int | None:
    return None if v is None or pd.isna(v) else int(v)


def _lasted(v: Any) -> str:
    if v is None or pd.isna(v):
        return ""
    s = float(v)
    return f"{s / 60:.0f} minutes" if s >= 120 else f"{s:.0f} seconds"


def _run_chip(state: Any) -> str:
    s = str(state or "").upper()
    word = {"COMPLETED": "Finished", "FAILED": "Failed", "CANCELED": "Cancelled"}.get(s, s.capitalize())
    return chip(word, "hi" if s == "COMPLETED" else "lo" if s == "FAILED" else "mid")


# Pipelines: release -----------------------------------------------------------------------------------------
def pipes_release(m: AppModel, pls: list[dict[str, Any]], pid: str | None) -> None:
    if not pls or not pid:
        none_yet("prelease", "No pipeline yet", "Draft pipelines first.")
        return
    every = _all(m, pls)
    d = every[pid]
    left, right = st.columns([2, 1], gap="medium")
    with left, st.container(key="panel_release"):
        _release(m, d, pid)
    with right:
        behind = [(p, *_missing(every[str(p["pipeline_id"])])) for p in pls if str(p["pipeline_id"]) != pid]
        behind = [x for x in behind if x[1]]
        if behind:
            with st.container(key="panel_side"):
                title("Not ready yet")
                for p, why, step, button in behind[:5]:
                    st.markdown(f"**{e(_area(p))}**")
                    meta(e(why))
                    if st.button(button, key=f"behind_{p['pipeline_id']}", width="stretch"):
                        st.session_state["pipe_next"] = str(p["pipeline_id"])
                        _go(step)
    if d["deployments"]:
        with st.expander(f"Earlier deployments ({len(d['deployments'])})"):
            _deployments(d["deployments"])


DEPLOYED = {
    "deployed": ("Deployed", "hi"),
    "failed": ("Failed", "lo"),
    "pr_opened": ("Pull request opened", "mid"),
    "restored": ("Approved code restored", "hi"),
    "unprotected": ("Opened for a rebuild", ""),
}
RELEASED = {
    "pending": "Not merged yet",
    "merged": "Merged",
    "released": "Released",
    "closed": "Closed without merging",
    "drifted": "Changed outside Gaia since",
}


def _deployments(rows: list[dict[str, Any]]) -> None:
    def said(v: Any, words: dict[str, str]) -> str:
        v = "" if v is None or pd.isna(v) else str(v)
        return e(words.get(v, v.replace("_", " ").capitalize()))

    st.markdown(
        html_table(
            ["When", "Version", "Where", "Result", "State", "By"],
            [
                (
                    e(job_status.clock(job_state.when(r["deployed_at"]))),
                    e(str(r.get("code_version") or "")),
                    "Production" if r["env"] == "prod" else "Dev",
                    chip(*DEPLOYED.get(str(r["result"]), (str(r["result"]).replace("_", " "), "")))
                    + (
                        f' <a href="{e(str(r["pr_url"]))}" target="_blank" rel="noopener">Pull request</a>'
                        if str(r.get("pr_url") or "").startswith("https://")
                        else ""
                    ),
                    said(r.get("release_state"), RELEASED),
                    e(ui._who_words(r.get("deployed_by"))),
                )
                for r in rows
            ],
        ),
        unsafe_allow_html=True,
    )


def _missing(d: dict[str, Any]) -> tuple[str, int, str]:
    """What still stands between a pipeline and its release, and the step that settles it."""
    art = d["artifact"]
    if not art or art["status"] not in DONE:
        return "The code is still waiting for review." if art else "There is no code yet.", 1, "Review code"
    if d["out_of_step"]:
        return "Something it is made from changed after the code was written.", 1, "Review code"
    if not _here(d, "dev"):
        return "This version hasn't run in dev.", 2, "Test in dev"
    return "", 3, ""


def _when(d: dict[str, Any]) -> str:

    return str(job_status.said({"cron": d["row"].get("schedule"), "timezone": d["row"].get("timezone")}))


def _prod_tables(m: AppModel, pid: str) -> list[str]:
    """The full names of the tables this pipeline fills in production."""
    from gaia.services.pipelines.release import for_env, next_spec

    spec = for_env(m.g, next_spec(m.g, pid), "prod")
    return [
        str(x.target) if x.kind == "merge_task" and x.target else f"{spec.catalog}.{spec.schema_}.{x.name}"
        for x in spec.published()
        if x.layer not in ("validation", "quarantine")
    ]


def _undo(d: dict[str, Any], git: bool, again: bool) -> str:
    """How to take a release back, with what Gaia and Databricks can do today."""
    if git:
        return "Close the pull request without merging it. Nothing changes in production."
    stop = (
        f"Pause the job {d['row'].get('name')} in Databricks to stop loading. The tables and "
        "their rows stay until someone deletes them, and your source tables never change."
    )
    back = (
        " To return to the previous version, reverse the change to the mapping or the check and "
        "release it again."
    )
    return stop + (back if again else "")


def _out_today(m: AppModel, kind: str, iid: str, at: Any) -> list[Any]:
    """The rows of today's data that this item leaves out. Kept for a minute while ``at`` stays the same, so that a
    click in the window doesn't read them all again."""
    kept = st.session_state.setdefault("_out_today", {})
    got = kept.get((kind, iid))
    if got is None or got[0] != at or time.monotonic() - got[1] > 60:
        with st.spinner("Counting the rows left out today…"):
            got = kept[(kind, iid)] = (at, time.monotonic(), m.rows_left_out(kind, iid))
    seen: list[Any] = got[2]
    return seen


def _fail_today(m: AppModel, d: dict[str, Any]) -> dict[str, list[Any]]:
    """Check id -> the rows of today's data that it keeps out of the new table, for each approved check that does."""
    code = (d["artifact"] or {}).get("code_hash")
    return {
        str(r["expectation_id"]): _out_today(
            m, "pipeline_expectation", str(r["expectation_id"]), (r.get("version"), code)
        )
        for r in d["expectations"]
        if r["status"] in DONE and str(r["action"]) in TAKES_OUT
    }


def _mapping_leaves_out(m: AppModel, pid: str) -> list[tuple[str, list[Any]]]:
    """Each approved filter and join of the mappings this pipeline loads that can leave rows out: what it is (HTML),
    and today's rows."""
    out = []
    for r in m.pipeline_narrows(pid):
        if is_copies(r):  # it has no condition of its own
            what = f"{mono(ui._short(r['asset_id']))}: extra copies of the same row are left out, so each row counts once"
        elif r["item_type"] == "map_filter":
            what = f"{mono(ui._short(r['asset_id']))} keeps only rows where {mono(r['filter_sql'])}"
            if r.get("only_blanks"):
                what = f"from the joined {mono(ui._short(r['asset_id']))}, only rows where {mono(r['filter_sql'])} are used"
            elif r.get("takes_from"):  # it reads a joined table and leaves rows of the main one out
                what = f"only rows of {mono(r['takes_from'])} where {mono(r['filter_sql'])} are used"
        else:
            what = f"{mono(ui._short(r['left_asset']))} joined to {mono(ui._short(r['right_asset']))}"
            if r.get("join_filter_sql"):
                what += f", only where {mono(r['join_filter_sql'])}"
        if r.get("fills"):  # the same filter can belong to several tables
            what = f"For <b>{e(ui._short(r['fills']))}</b>: {what}"
        out.append((what, _out_today(m, r["item_type"], r["item_id"], r.get("version"))))
    return out


def _code_leaves_out(m: AppModel, pid: str) -> list[tuple[str, list[Any]]]:
    """What the code itself takes out of each table: rows that repeat a key, and blanks it refuses."""
    kept = st.session_state.setdefault("_out_today", {})
    got = kept.get(("code", pid))
    if got is None or time.monotonic() - got[1] > 60:
        with st.spinner("Counting the rows that repeat a key today…"):
            got = kept[("code", pid)] = (None, time.monotonic(), m.rows_by_code(pid))
    return [
        (f"For <b>{e(ui._short(table))}</b>: {e(x.why[:1].lower() + x.why[1:])}", [x])
        for table, _, seen in got[2]
        for x in seen
    ]


def _gone_today(m: AppModel, d: dict[str, Any], pid: str) -> list[Any]:
    """The rows in production's tables now that this version wouldn't make again. Read only when it isn't what runs."""
    if not d["deployed"].get("prod") or _here(d, "prod"):
        return []
    kept, at = st.session_state.setdefault("_out_today", {}), (d["artifact"] or {}).get("code_hash")
    got = kept.get(("gone", pid))
    if got is None or got[0] != at or time.monotonic() - got[1] > 60:
        with st.spinner("Counting the rows that production would lose…"):
            got = kept[("gone", pid)] = (at, time.monotonic(), m.rows_gone(pid))
    return [x for x in got[2] if x.total or x.rows is None]


def _gone_words(gone: list[Any]) -> str:
    unread = " ".join(str(x.why) for x in gone if x.rows is None)
    n = sum(x.total for x in gone)
    if not n:
        return unread
    return (f"{unread} " if unread else "") + (
        f"{n:,} row{' that is' if n == 1 else 's that are'} in production now will be gone after "
        f"this release. The new version leaves {'it' if n == 1 else 'them'} out, or the source no "
        f"longer has {'it' if n == 1 else 'them'}."
    )


def _back_today(m: AppModel, d: dict[str, Any], pid: str) -> list[dict[str, Any]]:
    """The rows production keeps aside that this version would load. Read only when it isn't what runs."""
    art = d["artifact"] or {}
    if not d["deployed"].get("prod") or _here(d, "prod"):
        return []
    kept, at = st.session_state.setdefault("_out_today", {}), art.get("code_hash")
    got = kept.get(("back", pid))
    if got is None or got[0] != at or time.monotonic() - got[1] > 300:
        got = kept[("back", pid)] = (at, time.monotonic(), m.rows_back(pid))
    return [x for x in got[2] if x["seen"].total or x["seen"].rows is None]


def _back_words(back: list[dict[str, Any]]) -> str:
    def rows(of: list[dict[str, Any]]) -> str:
        n = sum(x["seen"].total for x in of)
        names = _names([str(x["of"]).split(".")[-1] for x in of])
        how = f"{n:,} row{'' if n == 1 else 's'}" if all(x["seen"].rows is not None for x in of) else "Rows"
        return f"{how} of {names} that production keeps aside now"

    said = []
    if load := [x for x in back if not x.get("stays")]:
        said.append(
            f"{rows(load)} would be loaded into the table with this version, because a check changed or is gone."
        )
    if stay := [x for x in back if x.get("stays")]:
        said.append(
            f"{rows(stay)} would pass the checks of this version, but stay aside because a load reads "
            "each row only once. To load them, choose Rebuild a table in the step Run and watch, "
            "after the release. A rebuild only has the rows that the source still holds."
        )
    return " ".join(said)


@st.dialog("Rows kept aside that pass now", width="large")
def _rows_back(back: list[dict[str, Any]]) -> None:
    text(e(_back_words(back)) + " To keep them out, choose what happens to a failing row under Checks.")
    leaving.rows_of([x["seen"] for x in back])


def _once_a_minute(d: dict[str, Any], pid: str, what: str, says: str, read: Any) -> list[Any]:
    """What a release does to production, read again when the code changes or a minute has passed. Nothing when this
    version runs there already."""
    if not d["deployed"].get("prod") or _here(d, "prod"):
        return []
    kept, at = st.session_state.setdefault("_out_today", {}), (d["artifact"] or {}).get("code_hash")
    got = kept.get((what, pid))
    if got is None or got[0] != at or time.monotonic() - got[1] > 60:
        with st.spinner(says):
            got = kept[(what, pid)] = (at, time.monotonic(), read(pid))
    seen: list[Any] = got[2]
    return seen


def _going_words(x: Any) -> str:
    """One table that leaves the pipeline (HTML): what happens to it, its rows, and who reads it."""
    rows = (
        "Its rows couldn't be counted"
        if x.rows is None
        else f"It has {x.rows:,} row{'' if x.rows == 1 else 's'}"
    )
    unread = [
        *(["which tables are filled from it"] if x.tables is None else []),
        *(["who read it lately"] if x.people is None else []),
    ]
    said = [
        *(
            [f"These tables are filled from it: {_names([ui._short(t) for t in x.tables])}."]
            if x.tables
            else []
        ),
        *([f"KPIs made from it: {_names(x.kpis)}."] if x.kpis else []),
        *([f"Who read it in the last {x.days} days: {_names(x.people)}."] if x.people else []),
        *([f"Gaia couldn't read {' or '.join(unread)}."] if unread else []),
    ]
    if not said:
        said = [f"No table and no KPI uses it, and nobody read it in the last {x.days} days."]
    return f"{mono(x.table)}. {rows} now. {e(' '.join(said))}"


def _going_note(going: list[Any]) -> str:
    one = len(going) == 1
    it, its = ("it", "its") if one else ("them", "their")
    stay = f"{'The table' if one else 'The tables'} and {its} rows stay, and people can still read {it}"
    if all(x.job for x in going):
        return f"{stay}. After the next run, nothing writes to {it}."
    return (
        f"{stay}. After the next run, nothing loads {it}, so {its} rows go out of date. "
        f"Databricks marks {it} as inactive and keeps {it} until someone drops {it}. A dropped "
        "table can be restored for 7 days."
    )


def _changing_words(x: Any) -> str:
    """How many rows of production get another value in one column (HTML)."""
    how = f"in every row ({x.rows:,})" if x.rows == x.of else f"in {x.rows:,} of {x.of:,} rows"
    return f"<b>{e(x.column)}</b> of {mono(x.table)} changes {how}"


def _copies_asked(m: AppModel, pid: str, where: str) -> int:
    """The open questions about rows that count twice in this pipeline's tables, each with the way to it."""
    asked = m.open_copies(pid)
    for r in asked:
        n, table = int(r.get("rows_removed") or 0), ui._short(str(r["asset_id"]))
        copies = f"{n:,} row{' is an exact copy' if n == 1 else 's are exact copies'}"
        with st.container(key=f"prow_job_copies_{where}_{r['filter_id']}", horizontal=True):
            st.markdown(
                f"<div><b>Unanswered: do copies in {e(table)} count?</b> In {e(table)}, {copies} of "
                f"another row, so {e(ui._short(str(r['fills'])))} counts {'it' if n == 1 else 'them'} "
                "twice. Gaia recommends leaving the copies out. You can release without an answer, and "
                "the copies count until there is one.</div>",
                unsafe_allow_html=True,
                width="stretch",
            )
            if st.button("Answer it", key=f"copies_{where}_{r['filter_id']}"):
                ui._open_item("map_filter", str(r["filter_id"]), ("Pipelines", "Back to Pipelines"))
    return len(asked)


def _out_words(seen: list[Any]) -> str:
    if any(x.rows is None for x in seen):
        return "The number of rows this leaves out today is unknown."
    n = sum(x.total for x in seen)
    if seen and seen[0].blanks:
        return (
            f"It doesn't use {n:,} row{'' if n == 1 else 's'} today. Every row of {e(seen[0].blanks)} "
            "stays, and values from the unused rows are left blank."
        )
    return f"It leaves out {n:,} row{'' if n == 1 else 's'} today." if n else "It leaves out no rows today."


def _fails_words(seen: list[Any]) -> str:
    if any(x.rows is None for x in seen):
        return "The number of rows that fail this today is unknown."
    n = sum(x.total for x in seen)
    return f"{n:,} row{' fails' if n == 1 else 's fail'} this today." if n else "No rows fail this today."


def _open_edits(d: dict[str, Any]) -> list[dict[str, Any]]:
    """The changes that somebody made to the code in production outside Gaia, and that nobody decided on."""
    return [x for x in d["drift"] if str(x["entity_id"]).endswith("@prod")]


def _edit_words(edits: list[dict[str, Any]]) -> str:
    seen = max(str(x["detected_at"]) for x in edits)
    return f"Someone edited the code in production outside Gaia (found {ui._near(seen)})."


@st.dialog("Before it goes to production", width="large")
def _before_release(m: AppModel, d: dict[str, Any], pid: str, note: str, git: bool) -> None:
    """What the release does, once more, with a way back (D-260)."""
    text(e(loads_what(d)))
    again = bool(d["deployed"].get("prod"))
    tables, ran = (
        _prod_tables(m, pid),
        {str(r["dataset"]) for r in m.running_tables(pid, "prod")} if again else set(),
    )
    est = loads((d["artifact"] or {}).get("cost_estimate_json"), {}).get("monthly_estimate")
    lines(
        [
            (
                "Writes to" if again else "Creates",
                "<br>".join(
                    mono(t) + (" (new)" if again and t.rsplit(".", 1)[-1] not in ran else "") for t in tables
                ),
            ),
            (
                "Expected cost",
                f"About ${float(est):,.0f} a month"
                if est is not None
                else "Unknown from the run in dev"
                if d["deployed"].get("dev")
                else "Not known until it has run in dev",
            ),
        ]
    )
    if again:
        meta("It replaces the version now running in production.")
    if edits := _open_edits(d):
        text(
            f"<b>{e(_edit_words(edits))}</b> This release replaces the edit, and Gaia keeps no copy "
            "of it. To keep it, cancel and choose Keep the edit in the step Run and watch."
        )
    if going := _once_a_minute(d, pid, "going", "Checking the tables that leave…", m.tables_going):
        text(
            (
                f"<b>This version no longer loads {_count(len(going), 'table')} that production loads "
                "now:</b><ul>"
            )
            + "".join(f"<li>{_going_words(x)}</li>" for x in going)
            + f"</ul>{e(_going_note(going))}"
        )
    if changing := _once_a_minute(
        d, pid, "changing", "Comparing the values with production\u2026", m.values_changing
    ):
        if some := [x for x in changing if not x.why_not]:
            text(
                "<b>Values that change in rows that are in production now:</b><ul>"
                + "".join(f"<li>{_changing_words(x)}</li>" for x in some)
                + (
                    "</ul>Production is compared with the run in dev. The old and the new formula are in the "
                    "step Review code."
                )
            )
        if unread := [x for x in changing if x.why_not]:
            text(
                " ".join(
                    f"<b>It is unknown which values of {mono(x.table)} change:</b> {e(x.why_not)}."
                    for x in unread
                )
                + f" {e(COMPARE)}"
            )
    does: dict[str, list[str]] = {}
    fails = _fail_today(m, d)
    for r in d["expectations"]:
        if r["status"] in DONE:
            said = str(r.get("description") or str(r["expectation_name"]).replace("_", " ").capitalize())
            if str(r["expectation_id"]) in fails:
                said = f"{said.rstrip('.')}. {_fails_words(fails[str(r['expectation_id'])])}"
            if r.get("dataset"):  # two tables can have the same check
                said = f"{str(r['dataset']).removesuffix('_key_check')}: {said}"
            does.setdefault(str(r["action"]), []).append(said)
    for action, says in {
        "quarantine": "A row that fails one of these is set aside, so it isn't in the new table:",
        "drop": "A row that fails one of these is left out and not kept:",
        "fail": "One row that fails one of these stops the whole load:",
        "warn": "Rows that fail these are loaded and counted:",
    }.items():
        if got := does.get(action):
            text(f"<b>{e(says)}</b>")
            st.markdown("\n".join(f"- {e(x)}" for x in got))
    narrows = _mapping_leaves_out(m, pid)
    if narrows:
        text(
            "<b>The approved mapping leaves these rows out before the checks see them:</b><ul>"
            + "".join(f"<li>{what}. {_out_words(seen)}</li>" for what, seen in narrows)
            + "</ul>"
        )
    repeats = [
        (what, seen)
        for what, seen in _code_leaves_out(m, pid)
        if any(x.total or x.rows is None for x in seen)
    ]
    if repeats:
        text(
            "<b>The approved mapping also leaves these rows out, so they aren't in the new table and aren't kept:</b>"
            "<ul>" + "".join(f"<li>{what}. {_out_words(seen)}</li>" for what, seen in repeats) + "</ul>"
        )
    back = _back_today(m, d, pid)
    if back:
        text(f"<b>{e(_back_words(back))}</b>")
    gone = _gone_today(m, d, pid)
    if gone:
        text(f"<b>{e(_gone_words(gone))}</b>")
    _copies_asked(m, pid, "window")
    every = [gone, *(seen for _, seen in narrows), *(seen for _, seen in repeats), *fails.values()]
    every.append([x["seen"] for x in back])
    if out := [x for seen in every for x in seen if x.total or x.rows is None]:
        leaving.rows_of(out)
    if n := sum(r["status"] in WAITING for r in d["sources"]):
        meta(
            f"{_count(n, 'source')} of this pipeline {'is' if n == 1 else 'are'} still to confirm, in "
            "the first step."
        )
    text(f"<b>To undo this:</b> {e(_undo(d, git, again))}")
    bar = st.container(horizontal=True)
    if bar.button(
        "Open the pull request" if git else "Deploy it now", type="primary", key=f"promote_go_{pid}"
    ):
        ui._run().clear()
        ui._pipe_request(
            m,
            pid,
            "promote",
            {"note": note, "replaces": [str(x["drift_id"]) for x in edits]},
            "Approved. The release is in progress.",
        )
    if bar.button("Cancel", key=f"promote_no_{pid}"):
        st.rerun()


def _release(m: AppModel, d: dict[str, Any], pid: str) -> None:
    art, name = d["artifact"], _area(d["row"])
    if d["row"].get("status") == "retired":
        title(f"{name} was retired")
        text(
            "It is no longer drafted or released."
            + (" Anything already running in Databricks keeps running." if d["deployed"] else "")
        )
        if note := str(d["row"].get("review_note") or ""):
            meta(f"{e(str(d['row'].get('reviewer') or ''))}: {e(note)}")
        if (
            m.can_run_jobs()
            and not m.read_only()
            and st.button("Reopen the pipeline", key=f"reopen_{pid}")
            and ui._guard(m.reopen_item, "pipeline", pid) is not None
        ):
            ui._run().clear()
            ui._done("Pipeline reopened. Approve its schedule in the step Review code.")
        return
    approved = bool(art and art["status"] in DONE)
    word, _, when = _test(d)
    tested = approved and _here(d, "dev") and word == "Passed"
    n_open, agreed = _open_parts(d)
    live = [x for x in d["expectations"] if x["status"] in DONE or x["status"] in WAITING]
    reviewer = str((art or {}).get("reviewer") or "")
    two = m.two_to_release()
    mine = approved and two and reviewer.lower() == m.actor.name.lower()
    ask = m.release_ask(pid) if approved else None
    late = bool(d["schedule_waits"])
    out = _here(d, "prod") and not late
    old = bool(art) and d["out_of_step"]
    unsure = sum(r["status"] in WAITING for r in d["sources"])
    pr = next(
        (r for r in d["deployments"] if r.get("pr_url") and r.get("release_state") in ("pending", "merged")),
        None,
    )
    asked = next((r for r in d["requests"] if r["kind"] == "promote" and r["status"] == "pending"), None)
    title(f"{name} is in production" if out or late else f"Release {name} to production")
    steps: list[tuple[bool, str, str]] = [
        (approved, "Code approved", reviewer if approved else "Waiting"),
        (tested, "Test in dev passed", ui._near(when) if tested and when else "" if tested else word),
        (
            not n_open,
            "Checks on every load",
            f"{n_open} of {_count(len(live), 'check')} not decided"
            if n_open
            else _count(len(live), "check")
            if live
            else "None",
        ),
        (agreed, "Schedule agreed", _when(d) if agreed else "Not decided"),
        (
            not unsure,
            "Sources confirmed",
            f"{unsure} of {_count(len(d['sources']), 'source')} to confirm, in the first step"
            if unsure
            else _count(len(d["sources"]), "source"),
        ),
    ]
    if old:
        what = "A mapping" if d["mapping_moved"] else "A check or a mask"
        steps.insert(1, (False, "Code is up to date", f"{what} changed since"))
    if two and not out:
        # whoever may press the button below is that second engineer
        steps.append(
            (
                False,
                "Approval from a second engineer",
                ("Asked" if ask else "Waiting") if mine else "Yours, when you deploy it",
            )
        )
    st.markdown(
        '<div class="ticks">'
        + "".join(
            f'<div><span class="gmi {"ok" if ok else "wait"}" aria-hidden="true">{"check" if ok else "schedule"}</span>'
            f"<b>{e(label)}</b><span>{e(str(right))}</span></div>"
            for ok, label, right in steps
        )
        + "</div>",
        unsafe_allow_html=True,
    )
    if out and old:
        text("Production runs the code from before your change. The new code goes through these steps again.")
        return
    if out:
        meta("This is the version in production. New code goes through these steps again.")
        _first_run(m, d, pid)
        return
    _copies_asked(m, pid, "page")
    if late and _here(d, "prod"):
        text("Production still runs on the old schedule. Release again to use the new one.")
    if asked:
        going = job_status.state(m, "gaia-pipe-act", {"pipeline": pid}).busy
        if going or items.now() - (job_state.when(asked["requested_at"]) or items.now()) < LATE:
            meta("Approved and in progress. This takes a few minutes, and the page updates when it is done.")
            job_status.watch(m, {"gaia-pipe-act": {"pipeline": pid}})
        else:
            text("This was approved, but hasn't started. Start it again.")
            ui._pipe_job(m, "gaia-pipe-act", "Carry it out now", pid)
        return
    if pr:
        st.link_button("Open the pull request", str(pr["pr_url"]), icon=":material/open_in_new:")
        ui._pipe_job(m, "gaia-pipe-release", "Check the pull request now", pid, primary=False)
        return
    if ask:
        said = f' "{e(str(ask["note"]))}"' if ask.get("note") else ""
        meta(
            f"{e(str(ask['requested_by']))} asked for a second engineer {e(ui._near(ask['requested_at']))}.{said}"
        )
    if not m.can_run_jobs():
        st.info("An engineer or admin releases pipelines.")
        return
    note = st.text_input("Note (optional)", key=f"prnote_{pid}")
    bar = st.container(horizontal=True)
    if (
        mine
        and not ask
        and bar.button("Ask a second engineer", key=f"ask_{pid}", type="primary", disabled=not tested)
    ):
        sent = ui._guard(m.ask_to_release, pid, note)
        if sent is not None:
            ui._run().clear()
            ui._done(
                "Request sent. It appears on every engineer's Home"
                + (", and a message went out." if sent else ".")
            )
    git = d["mode"] != "gaia"
    undecided = [*(["checks"] if n_open else []), *([] if agreed else ["schedule"])]
    if bar.button(
        "Approve and open the pull request" if git else "Deploy to production",
        key=f"promote_{pid}",
        type="secondary" if mine else "primary",
        disabled=mine or old or not tested or bool(undecided),
    ):
        _before_release(m, d, pid, note, git)
    meta(
        "You approved the code, so a different engineer has to deploy it."
        if mine
        else "This code is out of date. Approve the new code first."
        if old
        else "Test this version in dev first."
        if approved and not tested
        else "Approve the code and test this version in dev first."
        if not tested
        else f"Decide the {' and the '.join(undecided)} first, in the step Review code."
        if undecided
        else e(ui.DEPLOY_MODE.get(d["mode"], ""))
    )


def _running(m: AppModel, d: dict[str, Any], pid: str, kind: str = "run") -> str:
    """The run or rebuild somebody started that has no result yet, in words. Empty when there is none."""
    r = next((r for r in d["requests"] if r["kind"] == kind and r["status"] == "pending"), None)
    if r is None:
        return ""
    at = job_state.when(r["requested_at"])
    since = job_status.clock(at).removeprefix("today, ")
    who = "you" if m.is_me(str(r["requested_by"])) else str(r["requested_by"])
    if (
        job_status.state(m, "gaia-pipe-act", {"pipeline": pid}).busy
        or items.now() - (at or items.now()) < LATE
    ):
        doing = "Rebuilding" if kind == "full_refresh" else "Running"
        return f"{doing} since {since}, started by {who}"
    what = "a rebuild" if kind == "full_refresh" else "a run"
    return f"{'You' if who == 'you' else who} asked for {what} at {since}, and it hasn't started"


def _first_run(m: AppModel, d: dict[str, Any], pid: str) -> None:
    """After a release: the tables have no rows until something runs, so say when that is and offer it now."""
    if not d["deployed"].get("prod"):
        return
    ran = max((str(canonical_time(r.get("started_at"))) for r in d["runs"] if r["env"] == "prod"), default="")
    put = max(
        (
            str(canonical_time(r.get("deployed_at")))
            for r in d.get("deployments") or []
            if r["env"] == "prod" and r.get("result") == "deployed"
        ),
        default="",
    )
    if ran and ran >= put:
        return
    if now := _running(m, d, pid):
        text(f"{e(now)}. New rows are in the tables once it is done.")
        job_status.watch(m, {"gaia-pipe-act": {"pipeline": pid}})
        return
    at = schedules.next_run({"cron": d["row"].get("schedule"), "timezone": d["row"].get("timezone")})
    when = f": {job_status.clock(at)}" if at else ", which starts on its schedule"
    text(
        (
            f"<b>The release loads no data. The next run does{e(when)}.</b> Until then new tables "
            "don't exist yet, and the others keep the rows of the previous version."
        )
        if ran
        else f"<b>The tables in production are empty until the first run{e(when)}.</b>"
    )
    if m.can_run_jobs() and st.button(
        "Run it now", key=f"firstrun_{pid}", type="primary", disabled=d["paused"]
    ):
        ui._run().clear()
        ui._pipe_request(m, pid, "run", {}, "Started. New rows arrive in a few minutes.")


# Pipelines: watch -------------------------------------------------------------------------------------------
def pipes_watch(m: AppModel, pls: list[dict[str, Any]], pid: str | None) -> None:
    if not pls or not pid:
        none_yet("pwatch", "No pipeline yet", "Draft pipelines first.")
        return
    every = _all(m, pls)
    d = every[pid]
    if d["paused"]:
        bar = strip(
            "paused",
            f"{e(_area(d['row']))} is paused: a source column it reads is gone. Approve the new "
            "mapping and code, then resume.",
        )
        if m.can_run_jobs() and bar.button("Resume", key=f"unpause_{pid}"):
            ui._pipe_request(m, pid, "unpause", {}, "Resuming once the source check passes.")
    live = [
        p
        for p in pls
        if every[str(p["pipeline_id"])]["deployed"].get("prod") or every[str(p["pipeline_id"])]["runs"]
    ]
    with st.container(key="panel_rows_live"):
        panel_head("live", "Live pipelines")
        if not live:
            nothing("live", "No runs yet. Release a pipeline to see its runs here.")
        else:
            with st.container(key="thead_live"):
                st.markdown(
                    '<div class="rowl"><div>Pipeline</div><div>Last run</div><div>Last 10 runs</div>'
                    "<div>This month</div></div>",
                    unsafe_allow_html=True,
                )
        for p in live:
            _live_row(m, p, every[str(p["pipeline_id"])])
    a, b, c = st.columns(3, gap="medium")
    # of every pipeline: a failed run of another one would go unseen
    with a, st.container(key="panel_pproblems"):
        _problems(m, [(_area(p), every[str(p["pipeline_id"])]) for p in pls])
    with b, st.container(key="panel_pdrift"):
        _edited(m, [(p, every[str(p["pipeline_id"])]) for p in pls])
    with c, st.container(key="panel_prebuild"):
        title("Rebuild from the start")
        text("Reloads every row. It can take hours and cost more than a normal run.")
        if not d["deployed"]:
            meta(f"{e(_area(d['row']))} isn't deployed yet.")
        elif not (m.can_run_jobs() or m.can_approve_history_loss()):
            meta("An engineer does this.")
        else:
            if now := _running(m, d, pid, "full_refresh"):
                text(f"{e(now)}. The result appears under Approved actions.")
                job_status.watch(m, {"gaia-pipe-act": {"pipeline": pid}})
            if st.button("Rebuild a table", key=f"rebuild_{pid}", width="stretch"):
                st.session_state.pop(f"fr_seen_{pid}", None)
                _rebuild(m, pid, d)
    if d["runs"]:
        with st.expander(f"Runs of {_area(d['row'])} ({len(d['runs'])})"):
            _runs(d["runs"])
        env = "prod" if d["deployed"].get("prod") else "dev"
        _aside(m, pid, env, sum(_whole(r.get("rows_quarantined")) or 0 for r in d["runs"] if r["env"] == env))
    if d["requests"]:
        with st.expander(f"Approved actions ({len(d['requests'])})"):
            _actions(d["requests"])


def _live_row(m: AppModel, p: dict[str, Any], d: dict[str, Any]) -> None:

    pid = str(p["pipeline_id"])
    env = "prod" if d["deployed"].get("prod") or any(r["env"] == "prod" for r in d["runs"]) else "dev"
    runs = [r for r in d["runs"] if r["env"] == env]
    last = runs[0] if runs else None
    ten = list(reversed(runs[:10]))
    bad = sum(str(r["state"]).upper() == "FAILED" for r in ten)
    strip_ = "".join(f'<i class="{"bad" if str(r["state"]).upper() == "FAILED" else ""}"></i>' for r in ten)
    said = f"{bad} failed" if bad else "All finished" if ten else "None yet"
    month = pd.Timestamp.now(tz="UTC").strftime("%Y-%m")
    costs = [
        float(r["cost_estimate"])
        for r in d["runs"]
        if r.get("cost_estimate") and str(r["started_at"])[:7] == month
    ]
    cap = float(p.get("monthly_cost_alert") or 0)
    spent = (f"${sum(costs):,.0f}" + (f" of ${cap:,.0f}" if cap else "")) if costs else ""
    when = job_status.said({"cron": p.get("schedule"), "timezone": p.get("timezone")})
    now = _running(m, d, pid)
    if now:
        job_status.watch(m, {"gaia-pipe-act": {"pipeline": pid}})
    done = (
        _run_chip(last["state"]) + " " + e(ui._near(last["started_at"]))
        if last
        else "Not in production yet"
        if d["runs"]
        else "No runs yet"
    )
    with st.container(key=f"prow_job_live_{pid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="rowl"><div><b>{e(_area(p))}</b><span class="gaia-meta">'
            f"{e(when if env == 'prod' else 'In dev only')}</span></div>"
            f"<span>{e(now) or done}</span>"
            f'<span class="ten" title="{e(said)}">{strip_}<em>{e(said)}</em></span><span>{e(spent)}</span></div>',
            unsafe_allow_html=True,
            width="stretch",
        )
        if m.can_run_jobs() and d["deployed"].get("prod"):
            box = st.container(key=f"small_live_{pid}", width="content")
            if box.button("Run now", key=f"runnow_{pid}", disabled=bool(now) or d["paused"]):
                ui._run().clear()
                ui._pipe_request(m, pid, "run", {}, "Started. The result appears here in a few minutes.")


def _problems(m: AppModel, pipes: list[tuple[str, dict[str, Any]]]) -> None:
    """The open problems of all pipelines, each under the name of its pipeline."""
    title("Problems")
    named = {str(x["incident_id"]): (area, x) for area, d in pipes for x in d["incidents"]}
    todo = [x for x in named.values() if x[1]["status"] in ("open", "acknowledged")]
    if not todo:
        st.markdown("**Nothing needs attention**")
        meta(
            (
                f"{'This pipeline has' if len(pipes) == 1 else f'All {len(pipes)} pipelines have'} no "
                "open problems. "
            )
            + (
                f"{_count(len(named), 'earlier problem')} closed."
                if named
                else "Failed runs, costs and missing columns appear here."
            )
        )
        return
    if len(todo) > 5:
        meta(f"The newest 5 of {len(todo)}.")
    for area, inc in sorted(todo, key=lambda x: str(x[1].get("opened_at") or ""), reverse=True)[:5]:
        iid = str(inc["incident_id"])
        if len(pipes) > 1:
            meta(e(area))
        st.markdown(f"**{e(str(inc.get('summary') or inc['kind']))}**")
        meta(e(str(inc.get("likely_cause") or "")))
        text(e(str(inc.get("suggested_action") or "")))
        row = st.container(horizontal=True)
        for nxt in ui.INCIDENT_NEXT.get(str(inc["status"]), []):
            if ui._incident_action(m, row, inc, nxt, f"pinc_{iid}_{nxt}"):
                refresh()


def _edited(m: AppModel, pipes: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    title("Code changed outside Gaia")
    if not any(d["drift"] for _, d in pipes):
        st.markdown("**None**")
        last = m.last_run("gaia-pipe-drift")
        meta(f"Checked {e(ui._near(last['started_at']))}" if last else "Checked on a schedule.")
        return
    for p, d, ev in [(p, one, ev) for p, one in pipes for ev in one["drift"]]:
        pid = str(p["pipeline_id"])
        env = str(ev["entity_id"]).rsplit("@", 1)[-1]
        text(
            f"The code of {e(_area(p))} running in {e('production' if env == 'prod' else env)} was "
            "changed outside Gaia."
        )
        if not m.can_run_jobs():
            continue
        git = env == "prod" and d["mode"] == "git"
        if st.button(
            "Restore the approved code",
            key=f"restore_{ev['drift_id']}",
            disabled=git,
            help="Revert the change in your repository." if git else None,
            width="stretch",
        ):
            ui._pipe_request(m, pid, "restore", {"drift_id": ev["drift_id"], "env": env}, "Restoring.")
        if st.button("Keep the edit", key=f"keep_{ev['drift_id']}", width="stretch"):
            ui._pipe_request(m, pid, "keep", {"drift_id": ev["drift_id"]}, "Keeping the edit.")


@st.dialog("Rebuild from the start", width="large", on_dismiss=redraw.closed("fr_"))
def _rebuild(m: AppModel, pid: str, d: dict[str, Any]) -> None:
    title(_area(d["row"]))
    envs = [x for x in ("dev", "prod") if d["deployed"].get(x)]
    env = st.radio(
        "Where",
        envs,
        horizontal=True,
        key=f"fr_env_{pid}",
        format_func=lambda x: {"dev": "Dev", "prod": "Production"}[x],
    )
    rows = m.running_tables(pid, str(env))  # a version that waits can have other ones
    text(
        (
            "This never runs automatically. Tables that keep history lose anything the sources no "
            "longer hold, so "
        )
        + (
            "review those rows and accept the loss first, when you choose one."
            if m.alone()
            else "they also need the business owner's approval, from a second person."
        )
        + " The rows that checks keep aside are read again too."
    )
    locked = {str(r["dataset"]) for r in rows if not r.get("resettable")}
    pick = st.multiselect(
        "Tables",
        [str(r["dataset"]) for r in rows],
        format_func=lambda n: n + (" (keeps history)" if n in locked else ""),
        key=f"fr_pick_{pid}_{env}",
        placeholder="Choose one or more tables",
    )
    note = st.text_input("Why", key=f"fr_note_{pid}")
    losing = sorted(set(pick) & locked)
    found = _loses(m, pid, sorted(pick), str(env)) if pick and env else []
    seen = [p for x in found or [] for p in x["seen"]]
    if seen:
        title("What this loses")
        leaving.rows_of(seen)
    for x in found or []:
        if x["said"]:
            text(e(x["said"]))
    row = st.container(horizontal=True)
    if m.can_run_jobs() and need.button(
        "Rebuild and lose these rows"
        if any(p.total for p in seen)
        else "Rebuild anyway"
        if seen
        else "Rebuild",
        key=f"fr_run_{pid}",
        type="primary",
        needs=found and note.strip(),
        say="Choose the tables and enter a reason.",
        on=row,
    ):
        ui._run().clear()
        ui._pipe_request(
            m,
            pid,
            "full_refresh",
            {
                "datasets": pick,
                "env": env,
                "note": note,
                "rows_shown": {
                    x["dataset"]: None if x["unread"] else sum(p.total for p in x["seen"])
                    for x in found or []
                },
            },
            "Request sent. It starts in a minute.",
        )
    if (
        losing
        and found
        and m.can_approve_history_loss()
        and not any(
            x["unread"] for x in found if x["dataset"] in locked
        )  # nobody accepts what nobody looked at
        and need.button(
            f"Accept losing history in {_count(len(losing), 'table')}",
            key=f"fr_owner_{pid}",
            needs=note,
            on=row,
        )
    ):
        try:
            m.approve_refresh_history(pid, losing, note)
        except Exception as x:  # its rules explain themselves
            st.error(ui._err(x))
        else:
            ui._done(f"Recorded. {'You' if m.alone() else 'A second person'} can run the rebuild now.")


def _loses(m: AppModel, pid: str, pick: list[str], env: str) -> list[dict[str, Any]] | None:
    """What a rebuild of these tables loses, read once per choice: the window is drawn again on every click in it."""
    key, ss = f"fr_seen_{pid}", st.session_state
    if ss.get(key, (None,))[0] != (env, pick):
        with st.spinner("Comparing the table with its source\u2026"):
            try:
                ss[key] = ((env, pick), m.rebuild_loses(pid, pick, env))
            except Exception as x:
                st.error(ui._err(x))
                return None
    return list(ss[key][1])


def _runs(runs: list[dict[str, Any]]) -> None:
    st.markdown(
        html_table(
            ["Started", "Where", "Result", "Took", "Loaded", "Kept aside", "Dropped", "Cost"],
            [
                (
                    e(ui._near(r["started_at"])),
                    "Production" if r["env"] == "prod" else "Dev",
                    _run_chip(r["state"])
                    + (f"<br>{e(ui._err(str(r['error']))[:200])}" if r.get("error") else ""),
                    e(_lasted(r.get("duration_s"))),
                    *(
                        f"{int(r.get(k) or 0):,}"
                        for k in ("rows_upserted", "rows_quarantined", "rows_dropped")
                    ),
                    f"${float(r['cost_estimate']):,.2f}" if r.get("cost_estimate") else "",
                )
                for r in runs
            ],
            right=(4, 5, 6, 7),
        ),
        unsafe_allow_html=True,
    )
    meta("Costs are estimates.")


ACTION = {
    "promote": "Release to production",
    "full_refresh": "Rebuild from the start",
    "restore": "Restore the approved code",
    "keep": "Keep an edit",
    "unpause": "Resume",
    "run": "Run now",
    "ask_release": "Ask a second engineer",
}
STATE = {
    "pending": ("Waiting to run", "mid"),
    "done": ("Done", "hi"),
    "failed": ("Failed", "lo"),
    "asked": ("Asked", ""),
}


def _asked_for(r: dict[str, Any]) -> str:
    """The tables an action is about, and the reason that was given."""
    p = items.loads(r.get("params_json"), {}) or {}
    said = [", ".join(str(x) for x in p.get("datasets") or []), str(p.get("note") or "").strip()]
    return "".join(f'<div class="gaia-meta">{e(x)}</div>' for x in said if x)


def _actions(rows: list[dict[str, Any]]) -> None:
    st.markdown(
        html_table(
            ["What", "Who", "When", "State", "Result"],
            [
                (
                    e(ACTION.get(str(r["kind"]), str(r["kind"]))) + _asked_for(r),
                    e(str(r["requested_by"])),
                    e(ui._near(r["requested_at"])),
                    chip(*STATE.get(str(r["status"]), (str(r["status"]), ""))),
                    e(str(r.get("result") or "")[:300]),
                )
                for r in rows
            ],
        ),
        unsafe_allow_html=True,
    )
