"""The Audit page (D-176): what happened, in plain sentences, and whether the log itself is intact.

Reading either tab is logged before anything is shown, and nothing is shown when that can't be written."""

from __future__ import annotations

import contextlib
import datetime as dt
import html
import json
import logging
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

import pandas as pd
import streamlit as st

from gaia.domain.keys import UNTIL_FIXED
from gaia.services.audit_view import AUTH_LABELS, FINISHED
from gaia.ui import address, job_status, need, redraw
from gaia.ui import screens as ui
from gaia.ui.browse import chip, html_table, mono, panel_head, windows_table
from gaia.ui.layout import bring_into_view
from gaia.ui.steps import lines, meta, title

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

log = logging.getLogger(__name__)
e = html.escape
Row = dict[str, Any]
VERIFY = "gaia-core-audit-verify"
TABS = ("What happened", "Is the log intact?", "Who can do what")
CHANNEL_WORD = {"app": "App", "cli": "Command line", "job": "Job", "system": "System"}
SHORT = {"exceptions": "Exceptions"}
COUNTED = {
    "changes": "change",
    "access": "view",
    "exports": "export",
    "ai_calls": "AI call",
    "runs": "run",
    "denials": "refusal",
    "exceptions": "exception",
    "app_logs": "log line",
}
# The word people pick -> the actions it stands for
ACTIONS = {
    "Suggested": "propose*",
    "Approved": "status:approved, approve*, edit_and_approve, bulk_approve, certify",
    "Rejected": "status:rejected, reject",
    "Withdrawn": "withdraw",
    "Published": "status:published",
    "Undone": "undo",
    "Answered": "answer*, ask_again*",
    "Changed in Databricks": "platform:*",
    "Role given or taken away": "grant, revoke",
    "Settings": "update",
}
ACTION_HINT = {
    "denials": "e.g. denied:approve*",
    "access": "e.g. column_samples",
    "exports": "e.g. audit_export",
    "ai_calls": "e.g. mappings*",
    "runs": "e.g. gaia-dq-run",
    "app_logs": "e.g. gaia.*",
}
ACTION_NAME = {
    "denials": "Tried to",
    "access": "Why",
    "exports": "What",
    "ai_calls": "Prompt",
    "runs": "Job",
    "app_logs": "Logger",
}


# Words ------------------------------------------------------------------------------------------------------
NOUN = {
    "column_meaning": "a meaning",
    "table_meaning": "a table name",
    "table_description": "a table description",
    "table_key": "a key",
    "match_set": "rules to match records",
    "match_pair": "a possible match",
    "match_pair_list": "a list of possible matches",
    "dq_rule": "a quality rule",
    "dq_correction": "a correction",
    "dq_incident": "a data problem",
    "map_join": "a join",
    "mapping": "a column mapping",
    "map_project": "a mapping",
    "map_artifact": "generated code",
    "kpi_candidate": "a KPI",
    "kpi": "a KPI",
    "map_branch": "source rows",
    "map_filter": "a row filter",
    "map_precedence": "which source wins",
    "map_aggregation": "a roll-up",
    "ref_table": "a code list",
    "business_rule": "a business rule",
    "pipeline": "a pipeline",
    "pipeline_source": "a pipeline source",
    "pipeline_expectation": "a pipeline check",
    "pipeline_artifact": "pipeline code",
    "source_system": "a system to connect",
    "pipeline_deployment": "a pipeline release",
    "gov_control": "an access change",
    "job": "a job",
    "module": "a module",
    "role": "a role",
    "settings": "settings",
    "goal": "a goal",
    "audit_chain": "the audit log",
    "archive": "the archive",
    "secret": "a secret",
    "goal_focus": "a goal",
    "genie_space": "the Genie space",
    "audit_table": "an audit table",
    "history": "the history",
    "profile_history": "column profiles",
    "source_schema": "a source table",
    "pipeline_full_refresh": "a full reload",
    "asset": "a table",
    "glossary": "the glossary",
}
VERB = {
    "approve": "Approved",
    "bulk_approve": "Approved",
    "edit_and_approve": "Changed and approved",
    "certify": "Made official:",
    "reject": "Rejected",
    "withdraw": "Withdrew",
    "write": "Wrote the results of",
    "revert": "Went back to an earlier version of",
    "undo": "Undid a decision on",
    "retire": "Retired",
    "reopen": "Opened again for a decision:",
    "reset": "Went back to the installed version of",
    "keep_after_reject": "Kept what was in place, after a rejected change:",
    "restore_after_reject": "Went back to the version before, after a rejected change:",
    "restore_after_drift": "Went back to the version before, after an outside change:",
    "back_to_review": "Sent back to review:",
    "back_with_its_table": "Put back, with the decision it had,",
    "create": "Created",
    "define": "Wrote",
    "propose_formula": "Changed the formula of",
    "update": "Changed",
    "edit": "Changed",
    "change": "Changed",
    "archive": "Archived",
    "restore": "Took back out of the archive:",
    "start": "Started",
    "auto_start": "Started",
    "auto_retry": "Ran again:",
    "auto_gave_up": "Stopped retrying",
    "auto_waited": "Couldn't start yet:",
    "auto_approve": "Approved without a person:",
    "setup": "Set up",
    "upgrade": "Updated",
    "uninstall": "Turned off",
    "grant": "Gave",
    "revoke": "Took away",
    "open": "Opened",
    "resolved": "Closed",
    "reassign": "Asked someone else about",
    "reply": "Answered a question about",
    "send_to_owner": "Asked the business owner about",
    "assign": "Assigned",
    "deployed_ref": "Recorded the release of",
    "propose_requested": "Asked for suggestions for",
    "acknowledge": "Accepted a finding in",
    "seal": "Sealed",
    "verify_passed": "Checked, all intact:",
    "delete": "Deleted",
    "note": "Added a note to",
    "run_pipeline": "Started",
    "test_run": "Tried on today's data:",
    "add_match_thing": "Added something to match:",
    "baseline": "Accepted the changed columns of",
    "baseline_versions": "Noted the columns today of",
    "cancel": "Stopped",
    "cancel_noop": "Tried to stop, but it had already ended:",
    "change_goal": "Changed",
    "change_match_rules": "Changed",
    "change_rules": "Changed",
    "check": "Checked",
    "check_key": "Checked",
    "columns_added": "Found new columns in",
    "created": "Created",
    "decide_match": "Answered a pair in",
    "dismiss_fix": "Dismissed Gaia's fix for",
    "drift_proposal": "Suggested an answer to an outside change to",
    "drop": "Deleted old rows in",
    "drop_requested": "Asked to delete old rows in",
    "expand_rules": "Added what the rules say to",
    "finish_setup": "Finished setting up",
    "fix": "Fixed",
    "focus": "Started working towards",
    "clear": "Stopped working towards",
    "genie_again": "Asked for it to be written again:",
    "genie_check": "Checked",
    "genie_share": "Shared",
    "history_purge": "Deleted old versions in",
    "impact": "Checked what would change with",
    "import": "Imported",
    "install": "Set up",
    "link_dq_rule": "Added a quality rule to",
    "publish_error": "Couldn't publish",
    "written_before_change": "Recorded what Gaia had already written for",
    "publish_fix": "Fixed how Gaia publishes",
    "restored_outside": "Found it back in place outside Gaia:",
    "schema_change": "Found changed columns behind",
    "secure_failed": "Couldn't protect",
    "secured": "Protected",
    "save": "Changed",
    "start_by_hand": "Started writing the rules by hand for",
    "start_match_rules": "Started the rules of",
    "test_message": "Sent a test message, from",
    "turned_down": "Didn't apply",
    "unpause": "Started again:",
    "use": "Said where Gaia uses",
    "waiting_for_code": "Waiting for the pipeline's code before applying",
    "withdrawn": "Took out of the catalog:",
    "daily_archive": "Kept a copy of the day in",
    "daily_archive_failed": "Couldn't keep a copy of the day in",
    "archive_verify": "Checked",
    "quarantine_governance": "Protected the rows set aside by",
    "release_state": "Updated the state of",
    "validate:passed": "Checked, and it works:",
    "validate:failed": "Checked, and it doesn't work:",
    "refuse:prod": "Refused to put into production:",
    "revise:join": "Changed",
    "publish:table_comment": "Wrote to the catalog:",
    "publish:kept_existing_comment": "Kept the text someone else had written, instead of",
    "publish:already_loaded": "Found the rows already loaded, so did not add them again:",
    "withdraw:table_comment": "Took out of the catalog:",
    "use_corrected": "Switched to the corrected copy for",
    "use_loaded": "Switched back to the data as loaded for",
    "masking_off": "Turned masking off for a while, in",
    "masking_on": "Turned masking on again, in",
    "revoke_noop": "Tried to take away, but nobody had it:",
}
ANSWERED = {
    "blank:no_value": "the text means no value",
    "blank:real_value": "the text is a real value",
    "hidden:not_personal": "not personal",
    "hidden:personal": "personal",
}
STATUS_VERB = {
    "approved": "Approved",
    "published": "Published",
    "rejected": "Rejected",
    "proposed": "Sent back to review:",
    "needs_owner": "Asked the business owner about",
    "superseded": "Replaced",
    "retired": "Retired",
    "drifted": "Found an outside change to",
    "paused": "Put on hold:",  # Gaia no longer reads its table (D-284, D-298)
    "paused_owner": "Put on hold:",
}
ON_HOLD = ("paused", "paused_owner")
PLATFORM = {
    "set_column_comment": "Wrote a meaning to the catalog",
    "set_table_comment": "Wrote a table description to the catalog",
    "replace_metric_view": "Wrote a KPI to the catalog",
    "verify_metric_view": "Checked a KPI in the catalog",
    "write_target": "Built a mapped table",
    "deploy_pipeline": "Deployed a pipeline",
    "validate_pipeline": "Checked a pipeline in Databricks",
    "start_update": "Started a pipeline",
    "governance_mask": "Set a mask on a column",
    "governance_row_filter": "Set a row filter on a table",
    "governance_grant": "Gave a group access to a table",
    "governance_owner": "Changed who owns a table",
    "governance_policy_tag": "Tagged a column",
    "job_schedule": "Changed a job's schedule",
    "trigger_job": "Started a job",
    "pause_pipeline_job": "Paused a pipeline",
    "resume_pipeline_job": "Started a paused pipeline again",
    "set_column_tags": "Tagged columns in the catalog",
    "take_back_column_tags": "Took Gaia's own tags off a column",
    "restore_metric_view": "Put a KPI back in the catalog",
    "rebuild_metric_view": "Wrote a KPI to the catalog again",
    "drop_metric_view": "Took a KPI out of the catalog",
    "restore_column_comment": "Put the earlier column text back in the catalog",
    "restore_table_comment": "Put the earlier table text back in the catalog",
    "write_corrected_view": "Wrote a corrected copy of a table",
    "genie_update": "Wrote the Genie space",
    "genie_share": "Shared the Genie space",
    "open_pull_request": "Opened a pull request with the code",
    "create_ingestion": "Set up bringing data in",
    "secret_put": "Saved a secret",
    "unprotect_pipeline": "Allowed a pipeline's history to be rebuilt",
    "reprotect_pipeline": "Protected a pipeline's history again",
}
TAKEN_OFF = {
    "governance_mask": "Took a mask off a column",
    "governance_row_filter": "Took a row filter off a table",
    "governance_grant": "Took a group's access to a table away",
    "governance_policy_tag": "Took a tag off a column",
}
# An approval that is one of two leaves the item waiting, so its status alone reads as sent back
NOUNS_MANY = {"business_rule": "business rules", "dq_rule": "quality rules", "kpi": "KPIs"}
FIRST_HALF = {
    "rule_statement": "Approved the wording of",
    "rule_sql": "Approved the SQL of",
    "pipeline_impact": "Accepted the impact of",
}
REFUSED = {"open_app": "opening Gaia, without a role"}
HIDDEN = "Opened it with the sample values hidden, because their role doesn't show values"
OUTCOME = {"attempt": " (started)", "failed": " (failed)"}


def humanize(x: Any) -> str:
    s = re.sub(r"[_\-:.]+", " ", str(x or "")).strip()
    s = re.sub(r"\b(ai|dq|kpis?|pii|sql)\b", lambda m: INITIALS[m[1].lower()], s, flags=re.I)
    return s[:1].upper() + s[1:]


INITIALS = {"ai": "AI", "dq": "quality", "kpi": "KPI", "kpis": "KPIs", "pii": "personal data", "sql": "SQL"}


def _part(r: Row, key: str) -> dict[str, Any]:
    v = r.get(key)
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            v = None
    return v if isinstance(v, dict) else {}


def _job_named(target: Any) -> str:
    """The job a row started, by the name the Jobs page gives it."""
    if not isinstance(target, dict):
        return ""
    name = str(target.get("job") or str(target.get("object") or "").removeprefix("job "))
    return ui.JOB_TITLES.get(name, name)


def _changed(r: Row) -> str:
    """Which settings a change was about, by the names Settings gives them; never what they were set to."""
    from gaia.ui.settings_page import FIELDS

    if r.get("entity_type") != "settings" or r.get("entity_id") == "_scope_grants":
        return ""
    was, now = _part(r, "before"), _part(r, "after")
    keys = [k for k in (*was, *now) if was.get(k) != now.get(k)]
    names = [FIELDS.get((str(r.get("entity_id")), k)) or humanize(k) for k in dict.fromkeys(keys)]
    return _some(names)


def _what(r: Row) -> str:
    """The sentence, and under it what it was about: the settings that changed, or why a draft was rejected."""
    more = _changed(r)
    if not more and str(r.get("action")) in ("status:rejected", "reject"):
        more = str(r.get("reason") or "")
        more = "" if more == UNTIL_FIXED else more
    return f"{e(said(r))}" + (f'<div class="gaia-meta">{e(more)}</div>' if more else "")


def said(r: Row) -> str:
    """One audit row as a sentence: "Approved a join"."""
    action, kind = str(r.get("action") or ""), str(r.get("entity_type") or "")
    noun = NOUN.get(kind) or humanize(kind).lower()
    head, _, tail = action.partition(":")
    end = OUTCOME.get(str(r.get("outcome") or ""), "")
    if head == "platform":
        target = _part(r, "after").get("target") or {}
        if tail in TAKEN_OFF and isinstance(target, dict) and target.get("operation") == "remove":
            return TAKEN_OFF[tail] + end
        if tail == "trigger_job" and (job := _job_named(target)):  # the item column says what it was for
            return f"Started a job: {job}{end}"
        return PLATFORM.get(tail, f"{humanize(tail)} in Databricks") + end
    if action == "denied:view_values":  # nobody tried anything: the page hides them by itself
        return HIDDEN
    if head == "denied":
        what = REFUSED.get(tail) or humanize(tail).lower()
        if tail.endswith("_same_person"):  # the reason is in the name of the step
            what = humanize(tail.removesuffix("_same_person")).lower() + ", because someone else has to"
        return f"Was refused: {what}"
    if (
        head == "status"
        and tail == "proposed"
        and (half := FIRST_HALF.get(str(r.get("approval_kind") or "")))
    ):
        return f"{half} {noun}" + end
    if head == "status" and _part(r, "before").get("status") in ON_HOLD:
        return f"Took off hold: {noun}" + end  # its table is read again, so it waits where it waited
    was, now = _part(r, "before"), _part(r, "after")
    if (
        tail == "approved" and was.get("status") == "published" and was.get("version") == now.get("version")
    ):  # what a person approved stands; Gaia only writes it to the catalog once more
        return f"Will write to the catalog again: {noun}" + end
    if head == "status":
        return f"{STATUS_VERB.get(tail, humanize(tail) + ':')} {noun}" + end
    if (
        head == "draft" and r.get("entity_id") == "*"
    ):  # the asking; each draft that came of it has its own row
        return f"Asked Gaia to draft {NOUNS_MANY.get(kind, 'drafts')}" + end
    if head in ("propose", "regenerate", "draft"):
        return f"Suggested {noun}" + end
    if head == "follow_settings":  # a waiting mask or filter, after step 1 of Governance was saved
        return f"Updated {noun} to the choices in Governance, step 1" + end
    if head == "approve" and tail:
        return f"Approved {noun} ({humanize(tail).lower()})" + end
    if head == "answer" and tail:  # answer:blank:no_value (D-217)
        return f"Answered Gaia's question about {noun} ({ANSWERED.get(tail, humanize(tail).lower())})" + end
    if head == "ask_again":
        return f"Opened Gaia's question again about {noun}" + end
    if action == "roles_config_reload":
        return "Updated who has which role from the settings" + end
    if kind == "settings" and action in ("update", "reset"):
        was, now = _part(r, "before"), _part(r, "after")
        if bool(was.get("two_people")) != bool(now.get("two_people")):
            return f"Turned two-person approval {'on' if now.get('two_people') else 'off'}" + end
    if kind == "table_key" and action == "reject" and UNTIL_FIXED in str(r.get("reason") or ""):
        return "Set aside a key until the data is fixed" + end
    if verb := VERB.get(action):
        return f"{verb} {noun}" + end
    return f"{humanize(action)}: {noun}" + end


def who(r: Row, key: str = "actor") -> str:
    """The name, with the whole identity on hover. Gaia's own work says Gaia; the download has every name."""
    name = str(r.get(key) or "")
    kind = str(r.get("actor_type") or "")
    if kind in ("service", "ai") or name.startswith(("ai:", "gaia:", "rule:")):
        shown = "Gaia's AI" if kind == "ai" or name.startswith("ai:") else "Gaia"
    else:
        shown = name.removeprefix("user:") or "Gaia"
    return f'<span title="{e(name, quote=True)}">{e(shown)}</span>'


def at(v: Any) -> str:
    t = ui._utc(v)
    if not t:
        return e(str(v or ""))
    x = pd.Timestamp(t).tz_convert(job_status.zone())
    year = "" if x.year == pd.Timestamp.now(tz=job_status.zone()).year else f" {x.year}"
    return f'<span class="nowrap">{x:%b} {x.day}{year}, {x:%H:%M:%S}</span>'


def item(r: Row) -> str:
    x = str(r.get("entity_id") or r.get("asset_id") or "")
    if x == "*":
        return "Everything in reach"
    if r.get("entity_type") == "settings":
        from gaia.ui.settings_page import SECTION

        said_ = "Tables waiting for access" if x == "_scope_grants" else SECTION.get(x)
        if said_:
            return f'<span title="{e(x, quote=True)}">{e(said_)}</span>'
    return f'<span class="mono clip" title="{e(x, quote=True)}">{e(str(r.get("_name") or x))}</span>'


def how(r: Row) -> str:
    word = CHANNEL_WORD.get(str(r.get("channel") or ""), humanize(r.get("channel")))
    auth = AUTH_LABELS.get(str(r.get("auth_method") or ""))
    return e(word) + (f'<div class="gaia-meta">{e(auth)}</div>' if auth else "")


def text(key: str, *, words: bool = True) -> Callable[[Row], str]:
    return lambda r: e(humanize(r.get(key)) if words else str(r.get(key) or ""))


def _why(r: Row) -> str:
    more = f'<div class="gaia-meta">{e(str(r["reason"]))}</div>' if r.get("reason") else ""
    kinds = [x.strip() for x in str(r.get("sod_exception") or "").split(",") if x.strip()]
    return e(". ".join(ui.EXCEPTION_LABEL.get(x, humanize(x)) for x in kinds)) + more


def _why_listed(m: AppModel) -> str:
    """Why these are listed at all, and whether that is a problem here."""
    out = "Decisions one person made alone, or that skipped a step. They are listed so an auditor can look at them. "
    if m.g.cfg.review.two_people:
        return out + "This company asks for two people, so look at each one."
    return out + (
        "That is allowed here: an admin may do every step, and with one admin there is nobody else to ask. To need two "
        "people from now on, an admin turns that on in Settings, Users and roles."
    )


def _state(r: Row) -> str:
    s = str(r.get("status") or r.get("level") or "").lower()
    good = s in ("succeeded", "ok", "done")
    bad = s in ("failed", "error", "critical")
    return chip(humanize(s), "hi" if good else "lo" if bad else "")


def _values(r: Row) -> str:
    if r.get("entity_type") == "audit":
        return "None"  # the log itself never shows data values
    cols = [c for c in r.get("columns") or [] if isinstance(c, dict)]
    hidden = [str(c.get("column")) for c in cols if c.get("masked")]
    if r.get("masked") or (cols and len(hidden) == len(cols)):
        return "Hidden"
    # one column shown is enough for the row to count as real values, so it has to say what stayed hidden
    personal = [str(c.get("column")) for c in cols if c.get("sensitive") and not c.get("masked")]
    out = chip("Personal data shown" if personal else "Real values", "lo" if personal else "mid")
    if personal:
        out += f'<div class="gaia-meta">{e(_some(personal))}</div>'
    if hidden:
        out += f'<div class="gaia-meta">Hidden: {e(_some(hidden))}</div>'
    return out


def _some(names: list[str], most: int = 4) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _tokens(r: Row) -> str:
    n = int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
    return f"{n:,}" if n else ""


def _head(name: str) -> str:
    """The times in the list carry no zone, unlike those on the other pages, so the head says it."""
    zone = pd.Timestamp.now(tz=job_status.zone()).tzname()
    return f"{name} ({zone})" if name in ("When", "Started") else name


Column = tuple[str, Callable[[Row], str]]
SHOWN: dict[str, Sequence[Column]] = {
    "changes": [
        ("When", lambda r: at(r.get("event_at"))),
        ("Who", who),
        ("What", _what),
        ("Item", item),
        ("How", how),
    ],
    "access": [
        ("When", lambda r: at(r.get("accessed_at"))),
        ("Who", who),
        ("Looked at", text("purpose")),
        ("Item", item),
        ("Values", _values),
        ("How", how),
    ],
    "exports": [
        ("When", lambda r: at(r.get("exported_at"))),
        ("Who", who),
        ("What", text("what")),
        ("File", lambda r: mono(r.get("file_name"))),
        ("Real values", lambda r: chip("Yes", "mid") if r.get("includes_values") else "No"),
        ("How", how),
    ],
    "ai_calls": [
        ("When", lambda r: at(r.get("called_at"))),
        ("Asked by", lambda r: who(r, "requested_by" if r.get("requested_by") else "actor")),
        ("For", text("purpose")),
        ("Model", lambda r: mono(r.get("model"))),
        ("Tokens", _tokens),
        ("Result", _state),
    ],
    "runs": [
        ("Started", lambda r: at(r.get("started_at"))),
        ("Job", lambda r: e(ui.JOB_TITLES.get(str(r.get("job")), str(r.get("job") or "")))),
        ("Asked by", lambda r: who(r, "requested_by")),
        ("Result", _state),
        ("How", how),
    ],
    "denials": [
        ("When", lambda r: at(r.get("event_at"))),
        ("Who", who),
        ("What", _what),
        ("Item", item),
        ("Needs", text("required")),
        ("How", how),
    ],
    "exceptions": [
        ("When", lambda r: at(r.get("event_at"))),
        ("Who", who),
        ("What", lambda r: e(said(r))),  # the reason stands beside it
        ("Item", item),
        ("Why it's here", _why),
    ],
    "app_logs": [
        ("When", lambda r: at(r.get("logged_at"))),
        ("Level", _state),
        ("Message", text("message", words=False)),
        ("From", lambda r: mono(r.get("logger"))),
    ],
}


# The page ---------------------------------------------------------------------------------------------------
def page() -> None:
    m = ui._model()
    head = ui._header(
        "Audit",
        "Who did what, and when, in your time zone. Downloads use UTC. The log never shows data values.",
    )
    if not m.can_audit():
        with contextlib.suppress(PermissionError):
            m.audit_view("changes", {})  # writes the denied:audit_view row
        st.info("Only auditors, admins and people with the security role see the audit log.")
        return
    if m.read_only():
        head.html('<span class="gaia-ro">Read only</span>')
    download = head.container(width="content")
    if (link := address.opened(ui._URLS["Audit"], _address)) is not None:
        _from_address(m, link)
    ui._keep("logtab", "audit_src")
    st.session_state.setdefault("logtab", TABS[0])
    with st.container(key="tabrow"):
        tab = (
            st.segmented_control("Audit", TABS, key="logtab", label_visibility="collapsed", required=True)
            or TABS[0]
        )
    ui._crumb(tab)
    if tab == TABS[1]:
        f = {k: v for k, v in _kept().items() if k != "action"}
        _integrity(m)
    elif tab == TABS[2]:
        f = {k: v for k, v in _kept().items() if k != "action"}
        _people(m)
    else:
        f = _happened(m)
    address.update()
    name = f"gaia_audit_export_{_stamp()}.zip"  # the log names the file as the person gets it
    ui._download(
        download,
        "Download everything",
        lambda: m.audit_download_all({k: f.get(k) for k in ("since", "until")}, "csv", name),
        name,
        "application/zip",
        key="audit_all_dl",
        icon=":material/download:",
        help="A zip of every source for the dates on the page, with the integrity report and a manifest of sha256 "
        "hashes. The other filters don't apply to it. To save only what you filtered, use CSV or JSON.",
    )


def _stamp() -> str:
    return pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")


def _usual() -> Row:
    today = pd.Timestamp.now(tz="UTC").date()
    return {"since": today - dt.timedelta(days=30), "until": today}


def _kept() -> Row:
    kept: Row = st.session_state.setdefault("audit_f", {})
    return {**_usual(), **kept}


# What happened ----------------------------------------------------------------------------------------------
def _happened(m: AppModel) -> Row:
    with st.container(key="panel_audit_find"):
        sources = {k: SHORT.get(k, v) for k, v in m.audit_sources().items()}
        with st.container(key="seg_audit", width="content"):
            labels = list(sources.values())
            if st.session_state.get("audit_src") not in labels:
                st.session_state["audit_src"] = labels[0]
            pick = (
                st.segmented_control(
                    "Show",
                    labels,
                    key="audit_src",
                    label_visibility="collapsed",
                    required=True,
                )
                or labels[0]
            )
        src = next(k for k, v in sources.items() if v == pick)
        f = _filters(m, src)
    _source(m, src, f)
    return f


TAB_PART = {TABS[1]: "log", TABS[2]: "people"}
FILTERS = ("actor", "item_type", "item_id", "channel", "module", "outcome")


def _source_key() -> str:
    from gaia.services.audit_view import SOURCES

    shown = str(st.session_state.get("audit_src") or "")
    return next((k for k, s in SOURCES.items() if shown in (s.label, SHORT.get(k))), "changes")


def _address() -> dict[str, str]:
    """What the address of Audit says: only what differs from how the page opens by itself."""
    ss, usual = st.session_state, _usual()
    f, src = _kept(), _source_key()
    page = (ss.get(f"audit_pg_{src}") or {}).get("page", 1)
    out = {
        "tab": TAB_PART.get(str(ss.get("logtab")), ""),
        "show": "" if src == "changes" else src,
        **{k: "" if f[k] in (None, usual[k]) else str(f[k]) for k in usual},
        **{k: str(f.get(k) or "") for k in FILTERS},
        "action": str((ss.get("audit_actions") or {}).get(src) or ""),
        "page": "" if page == 1 else str(page),
    }
    return {k: v for k, v in out.items() if v}


def _from_address(m: AppModel, link: dict[str, str]) -> None:
    ss = st.session_state
    src = link["show"] if link.get("show") in m.audit_sources() else "changes"
    page = int(link["page"]) if link.get("page", "").isdigit() else 1
    f: Row = {k: link[k] for k in FILTERS if link.get(k)}
    for k in ("since", "until"):
        with contextlib.suppress(ValueError):
            f |= {k: dt.date.fromisoformat(link[k])} if link.get(k) else {}
    if any(str(k).startswith("audit_") for k in ss):  # Back within the page: its fields are drawn afresh
        _clear()
    ss["logtab"] = next((t for t, part in TAB_PART.items() if part == link.get("tab")), TABS[0])
    label = m.audit_sources()[src]
    ss["audit_src"] = SHORT.get(src, label)
    ss["audit_f"], ss["audit_actions"] = f, {src: link.get("action", "")}
    ss[f"audit_pg_{src}"] = {"page": max(1, page), "size": 50, "sort": None, "desc": True}


def _clear() -> None:
    keys = [str(k) for k in st.session_state if str(k).startswith("audit_") and k != "audit_src"]
    redraw.forget(keys)
    for k in keys:
        del st.session_state[k]


def _choice(where: Any, label: str, options: list[str], now: str, key: str, words: Any) -> str:
    got = where.selectbox(
        label, ["", *options], index=options.index(now) + 1 if now in options else 0, key=key,
        format_func=lambda x: words(x) if x else "Any",
    )  # fmt: skip
    return str(got or "")


DAYS = "Whole days in UTC, the same as in the downloads. The times in the list are in your own time zone."


def _filters(m: AppModel, src: str) -> Row:
    """One line of filters, kept while someone moves between the sources and the tabs."""
    f = _kept()
    a, b, c, d, g, h = st.columns(6)
    since = a.date_input("From", f["since"], key="audit_since", help=DAYS)
    until = b.date_input("To", f["until"], key="audit_until", help=DAYS)
    actor = c.text_input("Person", f.get("actor", ""), key="audit_actor", placeholder="Anyone")
    actions: Row = st.session_state.setdefault("audit_actions", {})  # each source has its own actions
    if src in ACTION_NAME:
        action = d.text_input(
            ACTION_NAME[src], actions.get(src, ""), key=f"audit_action_{src}", placeholder=ACTION_HINT[src],
            help="The exact name, or its start followed by *.",
        )  # fmt: skip
    else:
        words = list(ACTIONS)
        now = actions.get(src, "")
        # it takes only what it lists: with new names allowed, "Add: role" came before "Role given or taken away"
        got = d.selectbox(
            "Action",
            ["Any", *words],
            index=words.index(now) + 1 if now in words else 0,
            key=f"audit_action_{src}",
            help="To look for an action by its name in the download, open More filters.",
        )
        action = "" if got in (None, "Any") else str(got)
    mods = ["core", *[x for x in m.installed() if x != "core"]]
    module = _choice(g, "Module", mods, f.get("module", ""), "audit_module", lambda x: ui.MODULE_LABEL.get(x, humanize(x)))  # fmt: skip
    item_id = h.text_input("Item", f.get("item_id", ""), key="audit_item", placeholder="Name or id")
    kinds = [*ui.ITEM_TYPES, *ui.AUDIT_ENTITY_TYPES]
    more = [f.get(k) for k in ("item_type", "channel", "outcome")]
    row = st.container(horizontal=True, key="audit_more_row", vertical_alignment="center")
    typed = src not in ACTION_NAME and actions.get(src, "") not in ("", *ACTIONS)
    n = sum(bool(x) for x in (*more, typed))
    with row.popover(f"More filters ({n})" if n else "More filters", icon=":material/tune:"):
        kind = _choice(st, "Kind of item", kinds, more[0] or "", "audit_type", lambda x: ui.KIND_LABEL.get(x, humanize(x)))  # fmt: skip
        channel = _choice(st, "How", ui.AUDIT_CHANNELS, more[1] or "", "audit_channel", lambda x: CHANNEL_WORD.get(x, x))  # fmt: skip
        outcome = _choice(st, "Result", ui.AUDIT_OUTCOMES, more[2] or "", "audit_outcome", humanize)
        if src not in ACTION_NAME:
            exact = st.text_input(
                "Action's name in the download",
                "" if now in ACTIONS else now,
                key=f"audit_exact_{src}",
                placeholder="e.g. setup or platform:*",
                help="Used instead of the Action filter.",
            )
            action = exact.strip() or action
    actions[src] = action.strip()
    row.button("Clear", key="audit_clear", type="tertiary", on_click=_clear)
    out = {
        "since": since if isinstance(since, dt.date) else None,
        "until": until if isinstance(until, dt.date) else None,
        "actor": actor.strip(),
        "item_type": kind,
        "item_id": item_id.strip(),
        "channel": channel,
        "module": module,
        "outcome": outcome,
    }
    st.session_state["audit_f"] = out
    return {**out, "action": ACTIONS.get(actions[src], actions[src])}


def _source(m: AppModel, src: str, f: Row) -> None:
    """The page of rows as a table people can read, the pager, and the downloads."""
    key = f"audit_pg_{src}"
    state = st.session_state.setdefault(key, {"page": 1, "size": 50, "sort": None, "desc": True})
    try:
        seen = {**f, "outcome": f.get("outcome") or (FINISHED if src == "changes" else "")}
        res = m.audit_view(src, seen, state["page"], state["size"], state["sort"], state["desc"])
    except ValueError as x:
        st.error(ui._err(x))
        return
    except Exception as x:  # the view couldn't be logged: nothing is shown (fails closed)
        st.error(
            f"Couldn't record this view, so nothing is shown. An admin may need to finish setup. ({ui._err(x)})"
        )
        return
    total, rows = int(res["total"]), res["rows"]
    if src == "exceptions" and rows:
        meta(e(_why_listed(m)))
    with st.container(key="panel_rows_audit"):
        right = panel_head("audit", f"{total:,} {COUNTED[src]}{'' if total == 1 else 's'}")
        everything = right.toggle("All columns", key=f"{key}_all") if rows else False
        for fmt, mime in (("csv", "text/csv"), ("json", "application/json")):
            name = f"gaia_audit_{src}_{_stamp()}.{fmt}"
            ui._download(
                right,
                fmt.upper(),
                lambda fmt=fmt, name=name: m.audit_download(src, f, fmt, name),
                name,
                mime,
                key=f"{key}_dl_{fmt}",
                icon=":material/download:",
                help="Every matching row and column (no data values). The download is logged with its sha256.",
            )
        if not rows:
            with st.container(key="prow_none_audit"):
                st.markdown("Nothing matches these filters.")
        elif everything:
            flat = [
                {k: (json.dumps(v, default=str) if isinstance(v, dict | list) else v) for k, v in r.items()}
                for r in rows
            ]
            ui._table(pd.DataFrame(flat))
        else:
            cols = SHOWN[src]
            names = m.audit_item_names(rows)
            rows = [
                {**r, "_name": names.get((str(r.get("entity_type")), str(r.get("entity_id"))))} for r in rows
            ]
            st.markdown(
                html_table([_head(h) for h, _ in cols], [[draw(r) for _, draw in cols] for r in rows]),
                unsafe_allow_html=True,
            )
        if rows:
            _foot(key, state, res)
    _open_one(m, key, rows)


def _foot(key: str, state: Row, res: Row) -> None:
    start = (res["page"] - 1) * state["size"]

    def go(by: int) -> None:
        state["page"] = max(1, res["page"] + by)
        st.session_state["_audit_turned"] = True

    if st.session_state.pop("_audit_turned", False):  # start reading a new page at its top
        bring_into_view("panel_rows_audit")
    with st.container(
        key="tfoot_audit", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        meta_ = f"{start + 1:,}–{start + len(res['rows']):,} of {res['total']:,}"
        st.markdown(f'<div class="gaia-meta">{meta_}</div>', unsafe_allow_html=True, width="content")
        nav = st.container(horizontal=True, width="content", key="small_audit_pages")
        with nav.popover("Sort"):
            cols = [
                c
                for c in res["columns"]
                if c.endswith("_at")
                or c in ("actor", "action", "outcome", "status", "level", "job", "purpose", "what")
            ]
            sort = st.selectbox("Sort by", ["(time)", *cols], key=f"{key}_sort", format_func=_sort_word)
            desc = st.toggle("Newest or last first", value=state["desc"], key=f"{key}_desc")
            size = st.segmented_control("Rows on a page", [25, 50, 100], default=state["size"], key=f"{key}_size")  # fmt: skip
            new = {"sort": None if sort == "(time)" else sort, "desc": desc, "size": int(size or 50)}
            if any(state[k] != v for k, v in new.items()):
                state.update(new, page=1)
                st.rerun()
        nav.button("Previous", key=f"{key}_prev", on_click=go, args=(-1,), disabled=res["page"] <= 1)
        nav.button("Next page", key=f"{key}_next", on_click=go, args=(1,), disabled=res["page"] >= res["pages"])  # fmt: skip


def _sort_word(c: str) -> str:
    return "Time" if c == "(time)" else ui._label(c)


def _open_one(m: AppModel, key: str, rows: list[Row]) -> None:
    found = [
        (str(r["entity_type"]), str(r["entity_id"]))
        for r in rows
        if r.get("entity_type") in ui.ITEM_TYPES and r.get("entity_id") not in (None, "", "*")
    ]
    if not found:
        return
    names = m.audit_item_names(rows)
    row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
    pick = row.selectbox(
        "Open an item on this page",
        list(dict.fromkeys(found)),
        format_func=lambda x: f"{ui.KIND_LABEL.get(x[0], x[0])} · {names.get(x) or x[1]}",
        key=f"{key}_open",
        width=420,
    )
    if row.button("Open", key=f"{key}_open_btn"):
        ui._open_item(pick[0], pick[1])


# Is the log intact? -----------------------------------------------------------------------------------------
def _people(m: AppModel) -> None:
    """Everyone with a role, to read (D-257). An admin changes them in Settings."""
    from gaia.ui import settings_page as sp

    held = m.users()["people"]
    _list(
        "People and groups",
        "people",
        ["Name", "", "Can do"],
        [[f"<b>{e(x['name'])}</b>", e(sp._who(m, x)), sp._held(x)] for x in held],
    )
    st.caption("An admin changes these in Settings → Users and roles. Every change is in What happened.")


def _integrity(m: AppModel) -> None:
    try:
        d = m.audit_integrity()
    except Exception as x:
        st.error(f"Couldn't record this view, so nothing is shown. ({ui._err(x)})")
        return
    last, seals, mask = d.get("last_verify") or {}, d.get("seals") or {}, d.get("masking") or {}
    found, accepted = d.get("open_findings") or [], d.get("accepted") or []
    loose, notes = d.get("unconfirmed") or [], d.get("notices") or []
    _verdict(last, found, accepted, seals)
    n = int(seals.get("count") or 0)
    hold = {True: "On", False: "Off"}.get(d.get("legal_hold"), "Not known")  # type: ignore[arg-type]
    cells = [
        (
            "Seals",
            f"{n:,}",
            f"to {ui._near(seals['to_at'])}"
            + (f", {seals['empty']} without entries" if seals.get("empty") and n > 1 else "")
            if seals.get("to_at")
            else "",
        ),
        ("Open findings", f"{len(found):,}", ""),
        ("Unconfirmed changes", f"{len(loose):,}", ""),
        ("Legal hold", hold, "nothing is deleted" if d.get("legal_hold") else ""),
    ]
    st.html(
        '<div class="home-totals">'
        + "".join(
            f"<div><span>{k}</span><div><b>{e(v)}</b><span>{e(sub)}</span></div></div>" for k, v, sub in cells
        )
        + "</div>"
    )
    admin = m.is_admin() and not m.read_only()
    left, right = st.columns(2, gap="medium")
    with left, st.container(key="panel_log_checks"):
        title("Checks")
        # From the seals themselves: a check notes the seal it began from, and seals after that. The first check
        # that sealed anything showed the chain's fixed starting value here (D-225).
        seal = str(seals.get("seal_hash") or "")
        windows = mask.get("windows") or []
        lines(
            [
                ("Last check", e(_first_up(ui._near(last["at"]))) if last.get("at") else "Not yet"),
                (
                    "Last seal",
                    f'<span class="mono" title="{e(seal)}">{e(seal[:12])}</span>' if seal else "None yet",
                ),
                ("Masking", _mask_line(mask, windows)),
                ("Findings", f"{len(found) or 'None'} open, {len(accepted) or 'none'} accepted"),
            ]
        )
        if admin:
            _job(m, VERIFY, "Check the log now", primary=True)
    with right, st.container(key="panel_log_archive"):
        _archive(m, d.get("archive") or [], admin)
    if found:
        _list("Open findings", "findings", ["Kind", "Table", "Item", "What"],
              [[e(humanize(x.get("kind"))), mono(x.get("table")), mono(x.get("subject")), e(str(x.get("detail") or ""))] for x in found])  # fmt: skip
        if admin:
            _accept(m, found)
    if loose:
        _list("Unconfirmed changes", "loose", ["Kind", "Item", "What"],
              [[e(humanize(x.get("kind"))), mono(x.get("subject")), e(str(x.get("detail") or ""))] for x in loose])  # fmt: skip
    if notes:  # reported by the last check without failing it: stuck runs, items that differ from the log
        plain = _notices(m, notes)
        _list("Notices from the last check", "notices", ["Kind", "Item", "What"],
              [[e(humanize(x.get("kind"))), mono(x.get("subject")), says] for x, says in zip(notes, plain, strict=True)])  # fmt: skip
    if accepted:
        with st.expander(f"Accepted findings ({len(accepted)})"):
            ui._table(ui._df(accepted, ["kind", "table", "detail", "acked_by", "acked_at"]))
    if windows:
        with st.expander(
            f"Times masking was turned off ({sum(1 for w in windows if w.get('state') == 'off')})"
        ):
            st.markdown(windows_table(windows), unsafe_allow_html=True)
    name = f"gaia_audit_integrity_{_stamp()}.json"
    ui._download(
        st.container(horizontal=True),
        "This report as JSON",
        lambda: m.audit_download("integrity", {}, "json", name),
        name,
        "application/json",
        key="audit_integrity_dl",
        icon=":material/download:",
    )


# How audit_chain says that a change without a recorded outcome was settled: one change, or several of one run
SETTLED = re.compile(
    r"(?P<who>\S+) started (?P<action>\S+) on (?:(?P<n>\d+) (?P<kinds>\w+) items between (?P<from>.+?) and .+?"
    r"|(?P<kind>\w+) (?P<id>\S+) at (?P<at>.+?)), and no outcome was recorded\. (?:It|They) (?P<landed>landed|didn't land): "
)


def _notices(m: AppModel, notes: list[Row]) -> list[str]:
    """Each notice as HTML. A change that was cut off is said in the words of the rest of this page, with the item's
    name; the whole text is there on hover and in the download."""
    found = [SETTLED.match(str(x.get("detail") or "")) for x in notes]
    names = m.audit_item_names(
        [{"entity_type": f["kind"], "entity_id": f["id"]} for f in found if f and f["id"]]
    )
    out = []
    for x, f in zip(notes, found, strict=True):
        text_ = str(x.get("detail") or "")
        if not f:
            out.append(e(text_))
            continue
        did = said({"entity_type": f["kind"] or f["kinds"], "action": f["action"]})
        what = (
            f"{e(f['n'])} times, from {at(f['from'])}"
            if f["n"]
            else f"<b>{e(names.get((f['kind'], f['id'])) or f['id'])}</b>, {at(f['at'])}"
        )
        end = (
            "The change was saved, so there is nothing to do."
            if f["landed"] == "landed"
            else "That try wasn't saved, but the next one was, so there is nothing to do."
            if "saved again" in text_
            else "The change wasn't saved. If it is still needed, do it again."
        )
        out.append(
            f'<span title="{e(text_, quote=True)}">{who({"actor": f["who"]})}: {e(did[:1].lower() + did[1:])}, {what}. '
            f"Gaia stopped before it noted how this ended. {end}</span>"
        )
    return out


def _first_up(x: str) -> str:
    return x[:1].upper() + x[1:]


def _verdict(last: Row, found: list[Row], accepted: list[Row], seals: Row) -> None:
    """What the last check says, and for how much of the log: an entry is protected once a seal covers it (D-227)."""
    when = ui._near(last.get("at")) if last else ""
    sealed = int(last.get("rows_checked") or 0) - int(last.get("unsealed_rows") or 0)  # the check reads both
    apart = f"{len(accepted)} accepted finding{'' if len(accepted) == 1 else 's'}"
    if not last:
        key, icon, says = "warnstrip_log", "schedule", "The log hasn't been checked yet."
    elif last.get("passed") and not found and sealed <= 0:
        key, icon = "warnstrip_log", "schedule"
        says = "No entry is sealed yet, so Gaia can't tell whether the log was changed. Seals start a few hours after an entry is written."
        if seals.get("to_at"):  # this check ran first, then wrote the seal
            upto, n = ui._near(seals["to_at"]), int(seals.get("count") or 1)
            before = n - int(seals.get("empty") or 0) - 1  # seals before this one that hold entries
            if n > int(seals.get("empty") or 0) and before <= 0:
                says = f"Gaia sealed entries of the log for the first time, up to {upto}. The next check compares them with that seal."
                if n > 1:
                    says += f" The {'seal' if n == 2 else f'{n - 1} seals'} before it held no entries, because none were old enough."
            elif before > 0:
                says = f"The log is sealed up to {upto}. The last check found nothing to compare yet, and the next one compares it with the seals."
        if accepted:
            says = f"The last check found nothing new, apart from {apart}. {says}"
    elif last.get("passed") and not found:
        key, icon = "okstrip_log", "check"
        says = f"The log is intact. Every sealed entry matches its seal, checked {when}."
        if accepted:
            says = f"The log matches its seals, apart from {apart}, checked {when}."
        if new := int(last.get("unsealed_rows") or 0):
            upto = f" after {ui._near(seals['to_at'])}" if seals.get("to_at") else ""
            says += f" {new:,} newer {'entry' if new == 1 else 'entries'}{upto} {'is' if new == 1 else 'are'}n't sealed yet."
    else:
        n, since = int(last.get("problems") or 0) or len(found), int(last.get("accepted_since") or 0)
        key, icon = "warnstrip_log", "warning"
        says = f"The last check found {n} problem{'' if n == 1 else 's'}, {when}. "
        if since and since >= n:  # nothing is sealed until a check has passed, so this isn't "intact" yet
            icon = "schedule"
            says += f"{'It is' if n == 1 else 'All are'} accepted now. Once the next check passes, Gaia seals what is due."
        elif since:
            says += f"{since} {'is' if since == 1 else 'are'} accepted since. "
            says += "Look at the rest below." if found else "The next check lists the rest."
        else:
            says += "Look at each one below."
    with st.container(key=key):
        st.markdown(f'<span class="gmi" aria-hidden="true">{icon}</span> {e(says)}', unsafe_allow_html=True)


def _mask_line(mask: Row, windows: list[Row]) -> str:
    if not mask.get("on", True):
        return f"Off until {e(ui._near(mask.get('expires_at')))}"
    if not windows:
        return "On, never turned off"
    return "On"


def _job(m: AppModel, job: str, label: str, *, primary: bool = False) -> None:
    kind = "primary" if primary else "secondary"
    if job_status.button(m, job, label, key=f"btn_{job}", type=kind):
        ui._start(m, job, label)
    s = job_status.line(m, job)
    job_status.busy_note(s)
    job_status.watch(m, {job: None})


def _list(head: str, key: str, heads: list[str], rows: list[list[str]]) -> None:
    with st.container(key=f"panel_rows_log_{key}"):
        panel_head(f"log_{key}", head)
        st.markdown(html_table(heads, rows), unsafe_allow_html=True)


def _archive(m: AppModel, done: list[Row], admin: bool) -> None:
    title("Archive")
    try:
        a = m.archive_manifests()
    except Exception as x:
        a = {"root": "", "manifests": [], "note": ui._err(x)}
    last = max((str(x["last_at"]) for x in done if x.get("last_at")), default="")
    failed = [str(x["table"]) for x in done if x.get("last_status") not in (None, "done")]
    lines(
        [
            ("Last archive", e(_first_up(ui._near(last))) if last else "Not yet"),
            ("Where", mono(a["root"]) if a.get("root") else ""),
            ("Rows kept there", sum(int(x.get("rows") or 0) for x in done) if done else ""),
            ("The log is kept for", "6 years"),
        ]
    )
    if failed:
        st.warning("The last archive failed for " + ", ".join(failed) + ".")
    if admin:
        _job(m, "gaia-core-audit-archive", "Archive now")
    if a["note"]:
        meta(e(str(a["note"])))
    elif a["manifests"]:
        _check_files(m, a["manifests"])
    if done:
        with st.expander("Each table"):
            ui._table(
                ui._df(done, ["table", "archived_to", "rows", "last_status", "last_at", "manifest_sha256"])
            )


def _check_files(m: AppModel, names: list[str]) -> None:
    row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
    pick = row.selectbox("Check a day's files", names, key="arch_pick", width=300)
    if row.button("Check files", key="arch_check"):
        try:
            with st.spinner("Checking the archive files…"):
                res = m.verify_archive(pick)
        except (ui.PermissionDenied, PermissionError, ValueError) as x:
            st.error(ui._err(x))
            return
        if res["ok"]:
            st.success(f"{pick}: every file matches its manifest and seal.")
        else:
            st.error(f"{pick}: {len(res['problems'])} problem{'' if len(res['problems']) == 1 else 's'}.")
            st.markdown("\n".join(f"- {e(p)}" for p in res["problems"][:20]))


def _accept(m: AppModel, found: list[Row]) -> None:
    with st.popover("Accept a finding", icon=":material/task_alt:"):
        pick = st.selectbox(
            "Finding",
            found,
            format_func=_finding_name,
            key="ack_pick",
        )
        reason = st.text_area("Why is it accepted? This goes in the audit log.", key="ack_reason", height=80)
        meta(
            "Gaia then checks the whole log again by itself."
            if len(found) == 1
            else "Once the last one is accepted, Gaia checks the whole log again by itself."
        )
        if need.button("Accept finding", type="primary", key="ack_go", needs=reason):
            try:
                with st.spinner("Making sure it's still there, then saving. This can take a minute…"):
                    left = m.acknowledge_finding(str(pick.get("finding_id") or ""), reason)["left"]
            except (ui.PermissionDenied, PermissionError, ValueError) as x:
                st.error(ui._err(x))
            else:
                says = f"Accepted. {left} left to look at." if left else _check_again(m)
                redraw.forget(("ack_reason",))  # the next finding needs a reason of its own
                ui._run().clear()
                ui._done(says)


def _finding_name(f: Row) -> str:
    what = str(f.get("subject") or "")
    return f"{humanize(f.get('kind'))} · {f.get('table') if what in ('', '?') else what}"


def _check_again(m: AppModel) -> str:
    """The last open finding was accepted: start the check, which seals what is due. ``again``: a check already
    running may have read the log before this acceptance. Returns what to tell the person."""
    try:
        run = m.start_job(VERIFY, again=True)
    except Exception as x:  # the acceptance is saved whatever happens to the check
        log.warning("couldn't start the audit check after an acceptance: %s", x)
        run = None
    if run:
        return "Accepted. Gaia is checking the whole log now, which takes a few minutes. You can leave this page."
    return "Accepted. Press Check the log now to check the whole log again."
