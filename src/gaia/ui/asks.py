"""What Gaia asks a person to decide, in three parts every decision shows (D-222): the question, why it matters
or what is wrong today, and what each button does. One place for all item types, so no screen can leave a person
guessing what Approve means."""

from __future__ import annotations

import ast
import html
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from gaia.domain.keys import checks_of, data_problem, missing_part
from gaia.domain.rule_words import share
from gaia.services.mapping.copies import is_copies
from gaia.services.review import asks_if_personal

e = html.escape


WRITTEN = (
    "column_meaning",
    "table_meaning",
    "table_description",
)  # the answer goes into the draft's own text

SOURCE_NO = (  # what release._refused does: only a rejected source the code still has stops a release
    "A pipeline whose code still loads it this way can't be released until you reopen this, or change it and "
    "draft the pipeline again. While this is only waiting, a release isn't stopped."
)


@dataclass(frozen=True)
class Ask:
    question: str  # what the person decides, as a question with a yes or a no
    why: str  # what it is for, or what is wrong today
    approve: str  # what happens after Approve
    reject: str  # what happens after Reject
    yes: str = "Approve"  # what the two buttons say
    no: str = "Reject"


KEEP, PUT_BACK = "Keep their change", "Put back the approved text"
CHANGED_OUTSIDE = (
    "This text was changed in Databricks, outside Gaia. Keep that change, or put back the approved text?"
)
REMOVED_OUTSIDE = "This text was removed in Databricks, outside Gaia. Put it back?"


def changed_outside(r: Mapping[str, Any]) -> bool:
    """The draft is what someone wrote in Databricks over what was approved, not something Gaia drafted."""
    return str(r.get("proposed_by") or "").startswith("drift:")


def keep_or_put_back(ask: Ask | None) -> Ask | None:
    """The question whether a change made outside stays, whose two buttons are both answers."""
    return ask if ask is not None and ask.yes == KEEP else None


def approved_text(r: Mapping[str, Any]) -> str:
    """What was approved before the change outside, as the check that found it noted it."""
    for x in _list(r.get("evidence_json")):
        if x.startswith("approved value: "):
            try:
                return str(ast.literal_eval(x.removeprefix("approved value: ")))
            except (ValueError, SyntaxError):
                return ""
    return ""


def other_name(r: Mapping[str, Any]) -> str:
    """The other name Gaia can't choose between, where that is what it asks: each name then has its own button."""
    if r.get("status") != "needs_owner" or str(r.get("question_for_owner") or "").strip():
        return ""
    name = str(r.get("business_name") or "")
    raw = r.get("alternatives_json")
    try:
        others = json.loads(raw) if isinstance(raw, str) else raw or []
    except ValueError:
        return ""
    names = [str(a.get("business_name") or "") for a in others if isinstance(a, dict)]
    return next((x for x in names if x and x.lower() != name.lower()), "") if name else ""


def _short(asset: Any) -> str:
    return str(asset or "").split(".")[-1]


def _list(raw: Any) -> list[str]:
    try:
        got = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return [str(x) for x in got] if isinstance(got, list) else []


def _rule(r: Mapping[str, Any], table: str) -> Ask:
    bad, seen = int(r.get("dryrun_rows_failed") or 0), int(r.get("dryrun_rows_checked") or 0)
    whole = r.get("rule_type") in ("freshness", "row_count_change")
    from gaia.ui.screens import tried_when  # which imports this module

    when = tried_when(r)
    tried = any("could not run" in x for x in _list(r.get("evidence_json")))
    if tried:
        why = "Gaia couldn't try this rule on today's data, so it can't say how many rows break it."
    elif bad and whole:
        why = f"The table broke it {when}. " + str(
            r.get("advice")
            or "Approve it if the data is late or incomplete, and reject it if this is normal."
        )
    elif bad:
        why = f"{bad:,} of {seen:,} rows ({share(bad, seen)}) broke it {when}. " + str(
            r.get("advice") or "Approve it if those rows are wrong, and reject it if they are fine."
        )
    elif not seen:
        why = (
            "Gaia hasn't tried this rule on your data yet."
            if r.get("dryrun_fail_rate") is None
            else "The table has no rows yet, so nothing breaks it today."
        )
    else:
        why = f"Every row followed it {when}. If you approve it, Gaia flags the table when that isn't true."
    return Ask(
        f"Should this always be true for {table}?",
        why,
        "Gaia checks it with each quality check, normally once a day. Your data doesn't change.",
        "Gaia never checks it, and doesn't suggest this same rule again.",
    )


def in_one(ask: Ask, r: Mapping[str, Any]) -> Ask:
    """A breaking pipeline change for an admin alone, whose one press accepts the impact and the code."""
    if "owner" not in _list(r.get("approvals_needed_json")):
        return ask
    return replace(ask, approve="This approves the code too. You can run it in the test environment next.")


def with_evidence(r: Mapping[str, Any], evidence: Any) -> dict[str, Any]:
    """The row an item's page gets has no evidence in it (D-125), and what is asked can depend on it."""
    return {**r, "evidence_json": r.get("evidence_json") or evidence}


def ask_for(item_type: str, r: Mapping[str, Any], question: str = "") -> Ask | None:
    """``question``: what Gaia itself asks about this draft, when it has something to ask. Its own open question
    ("What do these codes stand for?") is what the person answers. "Should this be called A or B?" has a button for
    each name. Anything else Gaia made up explains the draft's own question instead."""
    ask = _ask(item_type, r)
    # "Where does it come from?" was asked before the grouping filled it
    if ask is None or not question or r.get("grouping_sql"):
        return ask
    if item_type == "column_meaning" and (other := other_name(r)):
        return Ask(
            question,
            "Gaia can't settle this from the data. The buttons below choose the name. Change the description too if "
            "it is wrong.",
            f"The column gets the name you choose, “{r.get('business_name')}” or “{other}”, with this description.",
            ask.reject,
            "Either name",
        )
    if not str(r.get("question_for_owner") or "").strip():
        return Ask(ask.question, f"Gaia isn't sure. {question}", ask.approve, ask.reject)
    if r.get("recommends"):
        ways = f"Gaia recommends {r['recommends']}. Pick the column that is right."
        why = f"Gaia can't settle this from the data. {ways}"
        return Ask(question, why, ask.approve, ask.reject, "Use a column")
    how = (
        "Pick Personal or Not personal below, then approve."
        if asks_if_personal(item_type, dict(r))
        else "Put the answer in the description, then approve."
        if item_type in WRITTEN
        else ask.why
    )
    return Ask(question, f"Gaia can't settle this from the data. {how}", ask.approve, ask.reject)


CATALOG = "A comment someone else wrote there stays. The data doesn't change."


def _key_waits(r: Mapping[str, Any], cols: str, table: str) -> Ask:
    later = "It leaves this list and changes nothing. Gaia suggests it again once a check finds that the data allows it."
    if r.get("kind") == "primary":
        return Ask(
            f"{cols} can't be the key of {table} yet. Set it aside until the data is fixed?",
            "Gaia recommends setting it aside. A key has a value of its own in every row, and here some rows have none "
            "or share one. Show the rows to whoever loads this table.",
            later,
            f"For when {cols} was never meant to be different in every row. Gaia doesn't suggest a key for this table "
            "again.",
            "Set aside for now",
        )
    ref = _short(r.get("ref_asset"))
    return Ask(
        f"{cols} in {table} can't be linked to {ref} yet. Set the link aside?",
        "Gaia recommends setting it aside. "
        + (
            "You can still join the two tables without it."
            if checks_of(dict(r)).get("joinable")
            else f"The reason below says what has to change first. Reject it if {cols} has nothing to do with {ref}."
        ),
        later,
        "No link is added, and Gaia doesn't suggest it again.",
        "Set aside for now",
    )


def _ask(t: str, r: Mapping[str, Any]) -> Ask | None:
    table = str(r.get("table_label") or _short(r.get("asset_id") or r.get("asset")) or "this table")
    name = str(r.get("business_name") or r.get("name") or "")
    target = str(r.get("target_entity") or "the new table")
    column = str(r.get("target_column") or "this column")
    by = str(r.get("proposed_by") or "")
    if t == "dq_rule":
        return _rule(r, table)
    if t == "column_meaning":
        col = r.get("column_name")
        if changed_outside(r):
            gone = not str(r.get("description") or "").strip()
            was = approved_text(r)
            return Ask(
                REMOVED_OUTSIDE if gone else CHANGED_OUTSIDE,
                (f"The approved text is: “{was}”" if was else "People see this text in the catalog.")
                + ("" if gone else " The text below is what is in Databricks now."),
                "What you see below becomes the approved text, and stays in Databricks.",
                "Gaia writes the approved text to Databricks again.",
                KEEP,
                PUT_BACK,
            )
        return Ask(
            f"Is “{name}” what {col} means, and is the description right?"
            if name
            else f"Does the description say what {col} holds?",
            "People see this text in the catalog, and Gaia uses it to write rules, mappings and KPIs.",
            f"The name and description go on the column in the catalog. {CATALOG}",
            "Nothing is written. Gaia drafts a new meaning when the table changes or someone asks it to.",
        )
    if t == "table_meaning":
        return Ask(
            f"Is “{name}” the right name for {_short(r.get('asset_id')) or 'this table'}?",
            "Gaia shows this name instead of the technical one, here and in what it writes.",
            "Gaia uses this name. The table itself isn't renamed.",
            "Gaia keeps showing the technical name.",
        )
    if t == "table_description":
        return Ask(
            f"Does this say correctly what {table} holds?",
            "People see this text in the catalog when they look for data.",
            f"It goes on the table in the catalog. {CATALOG}",
            "Nothing is written, and Gaia doesn't describe this table again on its own.",
        )
    if t == "table_key":
        cols = ", ".join(_list(r.get("columns_json")))
        if data_problem(dict(r)):  # there is no Approve: what the two buttons do is about waiting
            return _key_waits(r, cols, table)
        if r.get("kind") == "primary":
            return Ask(
                f"Is {cols} what tells one row of {table} from another?",
                "Joins and checks go wrong when the wrong columns identify a row.",
                "The catalog shows this as the table's key. After that, a load that leaves it blank fails.",
                "No key is added, and Gaia doesn't suggest one for this table again.",
            )
        return Ask(
            f"Does {cols} in {table} point to a row in {_short(r.get('ref_asset'))}?",
            "People and AI tools use this to join the two tables.",
            "The catalog shows the link once the other table's key is approved. No load fails because of it.",
            "No link is added.",
        )
    if t == "dq_correction":
        return Ask(
            f"Should these values in {table} be corrected like this?",
            "They break an approved rule. Compare each loaded value with what it becomes.",
            "The corrected values show in a corrected copy of the table. The loaded table doesn't change.",
            "The values stay as they were loaded, and Gaia doesn't suggest this correction again.",
        )
    if t == "map_join":
        return Ask(
            f"Should {_short(r.get('left_asset'))} and {_short(r.get('right_asset'))} be joined on this match?",
            f"Gaia needs both to fill {target}. A wrong match repeats rows or loses them.",
            "The code Gaia writes joins the two tables this way. Nothing is built until the code is approved.",
            "Gaia doesn't use this join. If the new table needs both tables, its code waits for another join.",
        )
    if t == "mapping" and (sql := str(r.get("grouping_sql") or "")):
        return Ask(
            f"Should {column} in {target} be {'this count' if sql.upper().startswith('COUNT(') else 'worked out like this'}: {sql}?",
            "No source column holds it, so Gaia fills it when it groups the rows. If it should count something "
            "else, use Edit and approve and change the SQL.",
            f"{column} is filled with this SQL.",
            f"The grouping still fills {column}, so the column isn't lost. To fill it another way, use Edit and "
            "approve.",
        )
    if t == "mapping" and r.get("transform_type") == "unmapped":
        return Ask(
            f"Gaia found nothing that fills {column} in {target}. Should it stay empty?",
            "If you know where it comes from, pick the column with Edit and approve. In a list, Details opens the page with "
            "that button.",
            "The column is there and stays empty. Code for a column that is required waits until something fills it.",
            f"{column} has no source, which has the same effect. Gaia looks again when you propose mappings again.",
        )
    if t == "mapping":
        return Ask(
            f"Is this where {column} in {target} should come from?",
            "Each column of the new table needs one agreed source.",
            "The code Gaia writes fills the column this way. Nothing is built until the code is approved.",
            "The mapping approved before stays in use."
            if ":code_fix." in by
            else f"{column} has no source. It stays empty, or the code waits if the column is required.",
        )
    if t == "map_branch" and (part := missing_part(r)):
        return Ask(
            f"Should {part} be part of what identifies a row in {target}?",
            "Without it, the same key stands for several rows that have nothing to do with each other. Gaia "
            "recommends adding it.",
            f"{part} joins the key, and Gaia proposes the mappings again. What you approved stays.",
            "The key stays as it is, and Gaia doesn't ask this again unless the table changes.",
        )
    if t == "map_branch":
        return Ask(
            f"Is this what one row of {_short(r.get('driving_asset'))} stands for?",
            f"{target} takes its rows from this table, so everyone has to read a row the same way.",
            f"This table's rows go into {target}.",
            f"When {target} combines several systems, this system's rows are left out.",
        )
    if t == "map_filter" and is_copies(dict(r)):
        n = int(r.get("rows_removed") or 0)
        return Ask(
            f"{_short(r.get('asset_id'))} holds {n:,} exact cop{'y' if n == 1 else 'ies'} of rows. Should {target} "
            "leave them out?",
            "Each copy is counted again when Gaia adds the rows up. Gaia recommends leaving them out.",
            "The new table counts one of each row. The source table keeps them all.",
            "The new table counts every row, the copies too, and its checks say so.",
            "Leave the copies out",
            "Count every row",
        )
    if t == "map_filter" and r.get("only_blanks"):
        table, main = _short(r.get("asset_id")), r["only_blanks"]
        return Ask(
            f"Should {target} go without what these rows of {table} say?",
            f"This filter reads the joined {table}. It leaves no row of {main} out.",
            f"Every row of {main} stays. What comes from these rows of {table} is left blank.",
            "These rows are used too. Gaia may suggest this filter again.",
        )
    if t == "map_filter":
        return Ask(
            f"Should {target} leave out these rows?"
            if r.get("target_entity")
            else "Should these rows be left out?",
            "Rows left out here never reach the new table or its reports.",
            "The code Gaia writes leaves them out. The source table keeps them.",
            "These rows stay in. Gaia may suggest this filter again.",
        )
    if t == "map_precedence":
        return Ask(
            f"Is this the right way to choose {column} when systems disagree?",
            "The same record is in more than one system, with different values.",
            "The new table picks the value this way.",
            "Until another rule is approved, the first system that has a value wins.",
        )
    if t == "map_aggregation":
        return Ask(
            f"Should several source rows become one row of {target} this way?",
            "The source has more detail than the new table needs.",
            "The code Gaia writes adds the rows up this way. The source table keeps its detail.",
            "The code can't be written until someone says how to add the rows up.",
        )
    if t == "ref_table":
        return Ask(
            f"Does each code in {r.get('source_column') or 'this column'} translate to the right word?",
            f"{_short(r.get('source_asset'))} holds codes, and the new table shows words.",
            "The new table shows these words. Where quality checks are on, Gaia warns about a new code.",
            "This translation isn't used. A mapping that needs it waits for one that is approved.",
        )
    if t == "map_artifact":
        return Ask(
            f"Is this code ready to build {target}?",
            "Gaia wrote it from the approved joins and mappings, and tested it on your data."
            if r.get("validation_status") == "passed"
            else "A check on it failed or hasn't finished, so it can't be approved yet.",
            f"Gaia runs it once and writes {r.get('target_object') or 'the table'}. It doesn't run on a schedule.",
            "Nothing is built. Gaia writes the code again the next time code is generated.",
        )
    if t == "match_set":
        return Ask(
            f"Are these the right rules for deciding which records are the same {name or 'thing'}?",
            "The same thing is recorded in more than one table, and Gaia needs to know which records match.",
            "Gaia writes a table that says which records match. Your source tables don't change.",
            "No new matches are written. Rules approved before stay in use.",
        )
    if t == "kpi_candidate":
        return Ask(
            f"Is the recommended way to calculate {r.get('kpi_name') or 'this KPI'} the official one?",
            "Gaia found this in your queries and reports. Where people use different formulas, they get "
            "different numbers.",
            "The recommended formula becomes the official one for everyone.",
            "Gaia stops asking, unless it finds a new way people calculate it.",
        )
    if t == "kpi" and changed_outside(r) and "the measure was removed" in _list(r.get("evidence_json")):
        return Ask(
            f"{name or 'This KPI'} isn't in its metric view any more, and Gaia didn't take it out. Put it back?",
            "Reports that use the metric view can't show it now.",
            "Gaia puts it back. If it should stay away, approve this, then retire the KPI.",
            "The official version stays as it is in Gaia, and it is written to the metric view again.",
        )
    if t == "kpi" and changed_outside(r):
        return Ask(
            f"Someone changed {name or 'this KPI'} in the metric view, outside Gaia. Should that change stay?",
            "Until you decide, reports use what is in the metric view now.",
            "What is in the metric view now becomes the official version.",
            "Gaia puts back the version that was official.",
            KEEP,
            "Put back the official version",
        )
    if t == "kpi":
        return Ask(
            f"Is this the official way to calculate {name or 'this KPI'}?",
            "Everyone who uses the KPI gets the number this formula gives.",
            "It becomes the official formula, and Gaia publishes it for reports to use.",
            "The formula isn't used. One that was approved before stays in use.",
        )
    if t == "business_rule":
        if not r.get("statement_approved_by"):
            return Ask(
                "Does this sentence say the rule your business follows?",
                "This approves the words. The SQL is a second approval, after this one.",
                "The words are agreed. Where the rule has SQL, that is approved next.",
                "This version isn't used. One that was approved before stays in use.",
            )
        return Ask(
            "Does this SQL do what the sentence says?",
            "The business has agreed on the words. This is the second and last approval.",
            "KPIs, mappings and quality rules can use the rule. What used an older version comes back for review.",
            "This version isn't used. One that was approved before stays in use.",
        )
    if t == "pipeline":
        return Ask(
            f"Should {name or 'this pipeline'} run on this schedule?",
            "The schedule decides how fresh the tables are, and what they cost to keep up to date.",
            "The schedule is agreed. Nothing runs until the pipeline's code is approved and released.",
            "The pipeline can't be released until its schedule is agreed.",
        )
    if t == "pipeline_source" and r.get("ingestion_path") == "unity_catalog":
        return Ask(
            f"Should the pipeline read {_short(r.get('asset_id'))} where it is?",
            "The table is already in your catalog, so nothing has to be loaded first.",
            "The pipeline reads it directly.",
            SOURCE_NO,
        )
    if t == "pipeline_source":
        return Ask(
            f"Is this the right way to load {_short(r.get('asset_id'))}?",
            "The pipeline needs a way to bring in new rows from each source.",
            "This way of loading is agreed.",
            SOURCE_NO,
        )
    if t == "pipeline_expectation":
        return Ask(
            "Should the pipeline check this on every row it loads?",
            "It keeps bad rows out, or counts them."
            + (" It comes from an approved quality rule." if r.get("rule_id") else ""),
            "The check stays in the pipeline, and does what is shown when a row fails.",
            "Gaia takes the check out and writes the code again, for you to approve.",
        )
    if t == "pipeline_artifact":
        if "owner" in _list(r.get("approvals_needed_json")):
            return Ask(
                "Do you accept what this change breaks?",
                "Tables or reports that use the old version may stop working.",
                "An engineer is asked to approve the code next.",
                "This version isn't used.",
            )
        return Ask(
            "Is this pipeline code ready to test?",
            "Gaia wrote it from the approved table code and quality rules.",
            "You can run it in the test environment next. Production needs its own go-ahead.",
            "This version isn't used.",
        )
    if t == "source_system":
        return Ask(
            f"Is this the right way to load {name or 'this system'} into Databricks?",
            "Its tables have to be in Databricks before Gaia can read them.",
            str(
                r.get("after_approve")
                or "Next, Gaia can create the load once the steps on this page are done."
            ),
            "Nothing is created.",
        )
    if t == "gov_control" and r.get("operation") == "remove" and r.get("kind") in ("mask", "row_filter"):
        mask = r["kind"] == "mask"
        all_of = "the real values" if mask else "every row"
        return Ask(
            f"Should everyone who can read the table see {all_of} again?",
            str(r.get("rationale") or "Someone asked to take it off."),
            f"Gaia takes the {'mask' if mask else 'filter'} off in Databricks, usually within minutes. Everyone who can "
            f"read the table then sees {all_of}.",
            f"The {'mask' if mask else 'filter'} stays in place, and people see what they see today.",
        )
    if t == "gov_control":
        return Ask(
            "Should Gaia make this change to who can see the data?",
            str(r.get("rationale") or "The data looks more open than it should be."),
            "Gaia makes it in Databricks, usually within minutes. "
            + (
                "The group can then do more than today."
                if r.get("kind") == "grant" and r.get("operation") == "apply"
                else "People may see less than today."
            ),
            "Who can see the data stays as it is, and Gaia doesn't suggest this again.",
        )
    return None


def waits_for(r: Mapping[str, Any], is_me: Callable[[str], bool] = lambda _: False) -> str:
    """Said in place of the buttons to someone who can't decide this draft."""
    if r.get("assigned_to") and is_me(str(r["assigned_to"])):  # asked, without the role it takes (D-258)
        return (
            '<div class="gaia-meta">This was sent to you. You don’t have the role to decide it on this table, but you '
            "can write what you know.</div>"
        )
    who = r.get("assigned_to") or (
        "the table's owner" if r.get("assigned_role") == "owner" else "an engineer"
    )
    who = str(who)
    return f'<div class="gaia-meta">You can read this. {e(who[:1].upper() + who[1:] if " " in who else who)} decides it.</div>'


_STAMPED = re.compile(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d (?P<who>[^\]]+)\] (?P<said>.*)$", re.S)


def asked_by_someone(r: Mapping[str, Any], me: str = "") -> str:
    """The question a colleague typed when they passed this on (D-227). Not the reader's own."""
    note = str(r.get("review_note") or "").strip()
    if r.get("status") != "needs_owner" or not note:
        return ""
    last = note[i + 1 :] if (i := note.rfind("\n[")) >= 0 else note
    who, said = "A colleague", last
    if m := _STAMPED.match(last):
        who, said = m["who"], m["said"]
    elif not last.rstrip().endswith("?"):
        return ""  # a note about what happened, such as why it was reopened, isn't somebody's question
    if who.lower() == me.lower():
        return ""
    if said.startswith("Answer to "):
        answer = re.sub(r"^Answer to .+?: ", "", said, count=1)
        return f'<div class="gaia-ask"><b>{e(who)} answered: {e(answer)}</b></div>'
    said = re.sub(r"^To \S+: ", "", said)
    return f'<div class="gaia-ask"><b>{e(who)} asks: {e(said)}</b></div>'


def passed_on(r: Mapping[str, Any], me: str = "") -> str:
    """Where a question stands that was passed on: whom the reader asked, or what they were asked or answered."""
    if asked := asked_by_someone(r, me):
        return asked
    if r.get("status") != "needs_owner":
        return ""
    note = str(r.get("review_note") or "")
    last = _STAMPED.match(note[i + 1 :] if (i := note.rfind("\n[")) >= 0 else note)
    to = re.match(r"To (\S+): ", last["said"]) if last else None
    if not last or last["who"].lower() != me.lower() or not to:
        return ""
    return f'<div class="gaia-meta">You asked {e(to[1])}. You can still answer it yourself.</div>'


def yours(r: Mapping[str, Any]) -> str:
    """Said in place of the buttons to the person who wrote it, when someone else has to approve it (D-227)."""
    if r.get("statement_approved_by"):
        return (
            '<div class="gaia-meta">You approved the words, so someone else checks the formula: '
            f"{e(str(r.get('assigned_to') or 'an engineer'))}, or a Gaia admin.</div>"
        )
    who = str(r.get("assigned_to") or "the table's owner")
    return (
        f'<div class="gaia-meta">You wrote this calculation, so someone else approves it: {e(who)}, '
        "or a Gaia admin.</div>"
    )


def head(ask: Ask) -> str:
    """The question and why it is asked, at the top of a decision."""
    return f'<div class="gaia-ask"><b>{e(ask.question)}</b><span>{e(ask.why)}</span></div>'


def outcome(ask: Ask) -> str:
    """What each button does, beside the buttons."""
    return (
        '<div class="gaia-ask-then">'
        f"<div><b>{e(ask.yes)}</b><span>{e(ask.approve)}</span></div>"
        f"<div><b>{e(ask.no)}</b><span>{e(ask.reject)}</span></div></div>"
    )
