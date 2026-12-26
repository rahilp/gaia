"""Governance (D-170): who may see data, as controls a security approver decides on one by one.

Pure models and rules. The SQL is the platform adapter's (``GovernanceOps``); the flow is
``gaia.services.governance``.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Collection, Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from gaia.domain.sensitivity import normalize_name

Kind = Literal["mask", "row_filter", "grant", "owner", "policy_tag"]
Operation = Literal["apply", "remove"]
KINDS: tuple[Kind, ...] = ("mask", "row_filter", "grant", "owner", "policy_tag")
PRIVILEGES = ("SELECT", "MODIFY")
TABLE_TYPES = frozenset({"MANAGED", "EXTERNAL"})
PIPELINE_TYPES = frozenset({"MATERIALIZED_VIEW", "STREAMING_TABLE"})

# mask strategy -> what a reader without access sees
STRATEGIES: dict[str, str] = {
    "redact": "[hidden]",
    "null": "an empty value",
    "last4": "only the last 4 characters",
    "email_domain": "only the part after the @",
    "hash": "a code that is the same for the same value",
    "year": "January 1 of the same year",
}
_BY_CATEGORY = {
    "email": "email_domain",
    "phone": "last4",
    "birth_date": "year",
    "service_date": "year",
}


class MaskState(BaseModel):
    function: str  # catalog.schema.name, lower case
    using: str | None = None
    body: str | None = None


class FilterState(BaseModel):
    function: str
    columns: list[str] = Field(default_factory=list)
    body: str | None = None


class Grant(BaseModel):
    principal: str
    privilege: str
    level: str = "TABLE"  # TABLE, or SCHEMA / CATALOG when inherited


class Policy(BaseModel):
    """A tag-based (ABAC) policy that can apply to the table."""

    name: str
    kind: Literal["COLUMN_MASK", "ROW_FILTER"]
    on: str = ""


class TableState(BaseModel):
    """What Unity Catalog says about one table now."""

    asset_id: str
    table_type: str = "MANAGED"
    owner: str | None = None
    columns: dict[str, str] = Field(default_factory=dict)  # name -> full data type
    masks: dict[str, MaskState] = Field(default_factory=dict)  # lower-case column
    row_filter: FilterState | None = None
    grants: list[Grant] | None = None  # None = not read
    tags: dict[str, dict[str, str]] = Field(default_factory=dict)  # lower-case column -> tags
    policies: list[Policy] | None = None  # None = couldn't be read

    def column(self, name: str | None) -> str | None:
        n = str(name or "").lower()
        return next((c for c in self.columns if c.lower() == n), None)

    def column_type(self, name: str | None) -> str:
        c = self.column(name)
        return self.columns[c] if c else ""

    def holds(self, principal: str, privilege: str, level: str | None = None) -> bool:
        p, v = principal.lower(), privilege.upper()
        return any(
            g.principal.lower() == p
            and g.privilege.upper().replace("_", " ") == v
            and (level is None or g.level.upper() == level)
            for g in self.grants or []
        )


class Control(BaseModel):
    kind: Kind
    operation: Operation = "apply"
    asset_id: str
    column_name: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)

    def key(self) -> str:
        """What this control is about: one live control per key, whatever its settings."""
        extra = ""
        if self.kind == "grant":
            extra = f"{self.params.get('principal', '')}|{self.params.get('privilege', '')}"
        elif self.kind == "policy_tag":
            extra = str(self.params.get("tag") or "")
        return "|".join([self.kind, self.subject, self.column_name or "", extra]).lower()

    @property
    def subject(self) -> str:
        """The table, or for one a pipeline builds the pipeline's name for it: the same in dev and prod."""
        home = self.params.get("pipeline")
        return pipeline_subject(home) if home else self.asset_id

    def control_id(self) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "gaia:governance:" + self.key()))

    def fingerprint(self) -> str:
        """Same operation and settings = the same proposal."""
        text = json.dumps([self.operation, self.params], sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    @property
    def function(self) -> str:
        return str(self.params.get("function") or "").lower()

    @property
    def function_schema(self) -> str:
        """The schema its function is kept in, for people to read; "" for one without a function."""
        return self.function.replace("`", "").rpartition(".")[0]


def pipeline_subject(home: Mapping[str, str]) -> str:
    return f"{home['id']}/{home['table']}"


def function_name(
    policy_schema: str,
    kind: Kind,
    asset_id: str,
    column: str | None = None,
    home: Mapping[str, str] | None = None,
) -> str:
    """One function per protected object, with a stable name so that a change replaces it in place and the
    table is never without its mask. ``home``: the pipeline that builds the table; its schema isn't in the name,
    because dev and prod use the same function."""
    key = f"{pipeline_subject(home) if home else asset_id}.{column or ''}".lower()
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    _, schema, table = asset_id.split(".")
    words = "_".join(x for x in ("" if home else schema, table, column) if x)
    slug = re.sub(r"[^a-z0-9]+", "_", words.lower()).strip("_")[:120]
    prefix = "gaia_mask" if kind == "mask" else "gaia_filter"
    return f"{policy_schema}.{prefix}_{slug}_{digest}".lower()


def ours(function: str | None, policy_schema: str) -> bool:
    f = str(function or "").lower()
    return bool(policy_schema) and f.startswith(
        (f"{policy_schema.lower()}.gaia_mask_", f"{policy_schema.lower()}.gaia_filter_")
    )


def base_type(data_type: str) -> str:
    return re.split(r"[(<\s]", str(data_type or "").strip().lower(), maxsplit=1)[0]


_TEXT = frozenset({"string", "varchar", "char"})
_DATES = frozenset({"date", "timestamp", "timestamp_ntz"})


def text_length(data_type: str) -> int | None:
    """The limit of VARCHAR(n) / CHAR(n); None for other types."""
    m = re.fullmatch(r"\s*(?:varchar|char)\s*\(\s*(\d+)\s*\)\s*", str(data_type or ""), re.IGNORECASE)
    return int(m.group(1)) if m else None


def strategies_for(data_type: str) -> list[str]:
    t = base_type(data_type)
    if t in _TEXT:
        n = text_length(data_type)
        fits = ["hash"] if n is None or n >= 64 else []  # a cut-off hash isn't unique
        return ["redact", "last4", "email_domain", *fits, "null"]
    if t in _DATES:
        return ["year", "null"]
    return ["null"]


# IDs that stand for a record. What says by itself who someone is (a social security or license number) isn't one.
RECORD_IDS = {
    "account_number",
    "member_id",
    "patient_id",
    "subscriber_id",
    "beneficiary_id",
    "claim_number",
    "mrn",
    "device_id",
    "vehicle_id",
}


def default_strategy(
    category: str | None, data_type: str, styles: Mapping[str, str] | None = None, *, links: bool = False
) -> str:
    """How GAIA proposes to mask this kind of data. ``styles``: what the customer chose in settings.
    ``links``: an ID that tables are joined on. One "[hidden]" for all of them would match every row with every
    other, so each keeps a code of its own (D-252). A number that says by itself who someone is stays hidden."""
    allowed = strategies_for(data_type)
    kind = str(category or "")
    usual = "hash" if links and (not kind or kind in RECORD_IDS) else "redact"
    want = (styles or {}).get(kind) or _BY_CATEGORY.get(kind, usual)
    return want if want in allowed else ("redact" if "redact" in allowed else "null")


def filterable(data_type: str) -> bool:
    return base_type(data_type) in _TEXT | {
        "int",
        "integer",
        "bigint",
        "long",
        "smallint",
        "tinyint",
        "short",
        "byte",
        "boolean",
    }


def category_of(reasons: tuple[str, ...] | list[str], name_category: str | None) -> str | None:
    """The kind of sensitive data a column holds: from its name, else its approved meaning."""
    if name_category:
        return name_category
    for r in reasons:
        head, _, val = str(r).partition("=")
        if head == "meaning:name":
            return val
        if head == "meaning:type":
            return {"name": "person_name"}.get(val, val)
    return None


def before(control: Control, state: TableState) -> dict[str, Any]:
    """The part of the live state this control changes or depends on. The apply step refuses when it differs
    from what the approver saw."""
    out: dict[str, Any] = {"table_type": state.table_type}
    col = str(control.column_name or "").lower()
    if control.kind == "mask":
        m = state.masks.get(col)
        out |= {"type": state.column_type(col), "mask": m.model_dump() if m else None}
        out["policies"] = _policy_names(state, "COLUMN_MASK")
        out["filter_columns"] = (
            sorted(c.lower() for c in state.row_filter.columns) if state.row_filter else []
        )
    elif control.kind == "row_filter":
        f = state.row_filter
        out |= {
            "type": state.column_type(control.params.get("column")),
            "filter": f.model_dump() if f else None,
        }
        out["policies"] = _policy_names(state, "ROW_FILTER")
        out["masked"] = str(control.params.get("column") or "").lower() in state.masks
    elif control.kind == "grant":
        who, priv = str(control.params["principal"]), str(control.params["privilege"])
        out |= {"held": state.holds(who, priv, "TABLE")}
    elif control.kind == "owner":
        out |= {"owner": state.owner}
    else:
        out |= {"value": state.tags.get(col, {}).get(str(control.params["tag"]))}
    return out


def _policy_names(state: TableState, kind: str) -> list[str] | None:
    if state.policies is None:
        return None
    return sorted(p.name for p in state.policies if p.kind == kind)


def satisfied(control: Control, state: TableState, applied_body: str | None = None) -> bool:
    """Whether the live table is as ``control`` leaves it. ``applied_body``: the function body read back when
    it was applied; a different one now means that someone changed the function."""
    col = str(control.column_name or "").lower()
    applying = control.operation == "apply"
    if control.kind == "mask":
        m = state.masks.get(col)
        if not applying:
            return m is None or m.function != control.function
        return m is not None and m.function == control.function and _same_body(m.body, applied_body)
    if control.kind == "row_filter":
        f = state.row_filter
        if not applying:
            return f is None or f.function != control.function
        return (
            f is not None
            and f.function == control.function
            and [c.lower() for c in f.columns] == [str(control.params.get("column") or "").lower()]
            and _same_body(f.body, applied_body)
        )
    if control.kind == "grant":
        held = state.holds(str(control.params["principal"]), str(control.params["privilege"]), "TABLE")
        return held if applying else not held
    if control.kind == "owner":
        return str(state.owner or "").lower() == str(control.params["owner"]).lower()
    live = state.tags.get(col, {}).get(str(control.params["tag"]))
    return live == str(control.params.get("value") or "") if applying else live is None


def _same_body(live: str | None, applied: str | None) -> bool:
    return applied is None or live == applied


def live_body(control: Control, state: TableState) -> str | None:
    if control.kind == "mask":
        m = state.masks.get(str(control.column_name or "").lower())
        return m.body if m else None
    return state.row_filter.body if control.kind == "row_filter" and state.row_filter else None


def title(control: Control) -> str:
    p, table = control.params, control.asset_id
    applying = control.operation == "apply"
    if control.kind == "mask":
        return f"{'Mask' if applying else 'Remove the mask on'} {control.column_name}"
    if control.kind == "row_filter":
        return f"{'Limit rows of' if applying else 'Remove the row filter on'} {table.split('.')[-1]}"
    if control.kind == "grant":
        verb, prep = ("Give", "") if applying else ("Take", " away from")
        what = "read access" if p["privilege"] == "SELECT" else f"{str(p['privilege']).lower()} access"
        return f"{verb} {p['principal']} {what}" if applying else f"{verb} {what}{prep} {p['principal']}"
    if control.kind == "owner":
        return f"Make {p['owner']} the owner"
    return f"{'Tag' if applying else 'Remove the policy tag from'} {control.column_name}"


def viewers(groups: Any, exempt: Any = (), blind: Collection[str] = ()) -> tuple[list[str], list[str]]:
    """Who really sees the data through a mask or filter, and which of the chosen groups don't. ``blind``: groups that
    exist only in this workspace, which ``is_account_group_member`` never recognises (D-272). A person whose account
    runs Gaia's jobs (``exempt``) sees it too."""
    local = {b.lower() for b in blind}
    named = [str(x) for x in groups or []]
    see = [x for x in named if x.lower() not in local]
    see += [
        x for x in dict.fromkeys(map(str, exempt or [])) if "@" in x and x.lower() not in map(str.lower, see)
    ]
    return see, [x for x in named if x.lower() in local]


def _not_them(cant: list[str], what: str) -> str:
    one = len(cant) == 1
    return (
        f"People in {_names(cant)} see {what} too, because {'this group exists' if one else 'these groups exist'} only "
        "in this workspace and Databricks can't check who is in it."
    )


CHECKING_WHO = "Gaia is still checking who sees real values."


def sees_words(groups: Any, exempt: Any = (), blind: Collection[str] = ()) -> str:
    """The one sentence every screen uses for who sees real values under a mask."""
    see, cant = viewers(groups, exempt, blind)
    said = f"{_cap(_people(see))} {_see(see)} real values." if see else "Nobody sees real values."
    return f"{said} {_not_them(cant, 'masked values')}" if cant else said


def summary(control: Control, blind: Collection[str] = (), checking: bool = False) -> str:
    """``checking``: Gaia doesn't know yet who runs its jobs, so "nobody sees it" can't be said."""
    p = control.params
    if control.operation == "remove":
        if control.kind in ("mask", "row_filter"):
            what = "real values" if control.kind == "mask" else "every row"
            return f"Everyone who can read the table will see {what}."
        if control.kind == "grant":
            return "Access from the schema, the catalog or another group stays."
        return "Access policies that look for this tag stop covering the column."
    if control.kind == "mask":
        see, cant = viewers(p.get("clear_groups"), p.get("exempt"), blind)
        said = CHECKING_WHO if checking and not see else sees_words(see)
        else_ = "Everyone else" if see or checking else "Everyone"
        first = f"{said} {else_} sees {STRATEGIES[p['strategy']]}."
        return f"{first} {_not_them(cant, 'the masked value')}" if cant else first
    if control.kind == "row_filter":
        see, cant = viewers(p.get("full_access_groups"), p.get("exempt"), blind)
        ruled, off = _rules(p, blind)
        parts = [
            f"people in {r['group']} see {p['column']} {', '.join(map(str, r['values']))}" for r in ruled
        ]
        full = f"{_people(see)} {_see(see)} every row" if see else ""
        said = "; ".join(x for x in [full, *parts] if x)
        said = f"{_cap(said)}. Everyone else sees no rows." if said else "Nobody sees any rows."
        cant = list(dict.fromkeys([*cant, *off]))
        return f"{said} {_not_them(cant, 'no rows')}" if cant else said
    if control.kind == "grant":
        return "On this table only."
    if control.kind == "owner":
        return "The owner can read and change the table, give others access, and remove masks."
    return f"{p['tag']} = {p.get('value') or ''}, for your tag-based access policies."


def _rules(p: Mapping[str, Any], blind: Collection[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """The rules of a row filter that work, and the groups whose rule doesn't, as in ``viewers``."""
    local = {b.lower() for b in blind}
    rules = p.get("rules") or []
    off = [str(r["group"]) for r in rules if str(r["group"]).lower() in local]
    return [r for r in rules if str(r["group"]).lower() not in local], off


def _names(groups: Any) -> str:
    g = [str(x) for x in groups or []]
    return " and ".join([", ".join(g[:-1]), g[-1]] if len(g) > 1 else g)


def _see(groups: Any) -> str:
    """One person sees; the people in a group, or more than one, see."""
    g = [str(x) for x in groups or []]
    return "sees" if len(g) == 1 and "@" in g[0] else "see"


def _people(groups: Any) -> str:
    """Who sees something, to start a sentence with: "People in member-care and ana@x.example"."""
    g = [str(x) for x in groups or []]
    teams, people = [x for x in g if "@" not in x], [x for x in g if "@" in x]
    return _names([*([f"people in {_names(teams)}"] if teams else []), *people])


def _cap(said: str) -> str:
    """Starts a sentence, but an email address stays as it is written."""
    return f"P{said[1:]}" if said.startswith("people in ") else said


# how much of a value a strategy leaves readable: nothing, whether two values are the same, or a part of it
_LEAVES = {"redact": 0, "null": 0, "hash": 1, "last4": 2, "email_domain": 2, "year": 2}


def shows_more(old: Control, new: Control, blind: Collection[str] = ()) -> str:
    """What a changed mask lets people see that the one on the table hides now, in one text; "" when nothing."""
    if new.kind != "mask" or new.operation != "apply" or old.operation != "apply":
        return ""
    had = {x.lower() for x in viewers(old.params.get("clear_groups"), old.params.get("exempt"), blind)[0]}
    see = viewers(new.params.get("clear_groups"), new.params.get("exempt"), blind)[0]
    said = []
    if more := [x for x in see if x.lower() not in had]:
        said.append(f"{_cap(_people(more))} will see real values too.")
    was, now = str(old.params["strategy"]), str(new.params["strategy"])
    if now != was and _LEAVES[now] and _LEAVES[now] >= _LEAVES[was]:
        rest = "Everyone else" if see else "Everyone"
        said.append(f"{rest} will see {STRATEGIES[now]}. Today they see {STRATEGIES[was]}.")
    return " ".join(["This mask will show more than it does now.", *said]) if said else ""


# -- what each side sees (D-176) ---------------------------------------------------------------------------
# Made-up values, never the customer's: the review screen runs one through the mask to show what it does.
_SAMPLES = {
    "email": "ana@mail.example",
    "phone": "555-010-0142",
    "ssn": "000-00-1234",
    "person_name": "Ana Example",
    "address": "12 Sample Street",
    "street_address": "12 Sample Street",
    "city": "Sampletown",
    "zip": "00501",
    "postal_code": "00501",
}


# what a column's name says it holds, for a made-up value that looks like it. The first that fits counts.
_NAMED = (
    (r"(?:^|_)(?:zip\d*|postal|postcode)(?:_|$)", "00501"),
    (r"(?:^|_)(?:city|cty|town)(?:_|$)", "Sampletown"),
    (r"(?:^|_)(?:country|ctry)(?:_|$)", "US"),
    (r"^st$|(?:^|_)(?:st_?cd|st_?code|state|province)(?:_|$)", "CA"),
    (r"(?:^|_)(?:gender|gndr|sex)(?:_|$)", "F"),
)
_PLAIN = ("address", "street_address", "geo", "protected_trait")  # kinds whose name says more than the kind
_DATE_NAME = r"(?:^|_)(?:dt|date|dob)(?:_|$)"
_CODE_NAME = r"(?:^|_)(?:cd\d*|code|typ|type|flg|flag|ind|sts|status)$"


def sample_value(category: str | None, data_type: str, column: str | None = None) -> str:
    """A made-up value that fits the column: its type, its length and what its name says it holds."""
    t, name = base_type(data_type), normalize_name(str(column or ""))
    born = category == "birth_date" or (category is None and not column)
    day = "1988-04-12" if born else "2021-04-12"
    if t == "date":
        return day
    if t in _DATES:
        return f"{day} 09:30:00"
    if t == "boolean":
        return "true"
    if t in ("double", "float", "decimal"):
        return "40.71" if category == "geo" else "123.45"
    if t not in _TEXT:
        return "12345"
    n = text_length(data_type)
    text = next((x for pat, x in _NAMED if re.search(pat, name)), "") if category in (*_PLAIN, None) else ""
    if not text and (
        category == "birth_date" or (category in (None, "service_date") and re.search(_DATE_NAME, name))
    ):
        text = day
    if not text:
        text = _SAMPLES.get(str(category or ""), "")
    if not text:
        text = "A1" if re.search(_CODE_NAME, name) or (n and n < 8) else "SAMPLE-1234"
    return text[:n] if n else text


def masked_sample(strategy: str, value: str, data_type: str) -> str:
    """``value`` as the mask function returns it: the same rules as the SQL in the Databricks adapter
    (a test holds the two together)."""
    if strategy == "null":
        return ""
    if strategy == "year":
        return f"{value[:4]}-01-01" + (" 00:00:00" if base_type(data_type) != "date" else "")
    if strategy == "last4":
        out = f"****{value[-4:]}" if len(value) > 8 else "[hidden]"
    elif strategy == "email_domain":
        out = f"***@{value.rsplit('@', 1)[1]}" if "@" in value else "[hidden]"
    elif strategy == "hash":
        out = hashlib.sha256(value.encode()).hexdigest()
    else:
        out = "[hidden]"
    n = text_length(data_type)
    return out[:n] if n else out


def short_sample(strategy: str, value: str, data_type: str) -> str:
    """``masked_sample`` for people to look at: a code is 64 characters long, and its start is enough."""
    out = masked_sample(strategy, value, data_type)
    return f"{out[:10]}…" if strategy == "hash" and len(out) > 12 else out


def _who(groups: Any) -> str:
    g = [str(x) for x in groups or []]
    if len(g) < 4:
        return _names(g)
    return f"{g[0]}, {g[1]} and {len(g) - 2} more"


def who_sees(
    control: Control,
    live: dict[str, Any],
    category: str | None = None,
    blind: Collection[str] = (),
    checking: bool = False,
) -> list[dict[str, str]]:
    """Two sides of a change: who, what they get, and a line about it. ``live``: ``before()`` of the table.
    ``blind``: groups that a mask or filter can't recognise, see ``viewers``. ``checking``: as in ``summary``."""
    p, applying = control.params, control.operation == "apply"

    def side(who: str, value: str, text: str) -> dict[str, str]:
        return {"who": who, "value": value, "text": text}

    if control.kind == "mask":
        dtype = str(live.get("type") or "string")
        real = sample_value(category, dtype, control.column_name)
        how = str(p.get("strategy") or "redact")
        hidden = short_sample(how, real, dtype)
        note = {"redact": "The value is hidden", "null": "The value is left empty"}.get(
            how, STRATEGIES.get(how, "")
        )
        note = note[:1].upper() + note[1:]
        if not applying:
            return [
                side("Today, most people see", hidden or "(empty)", note),
                side("After this, everyone sees", real, "The real value"),
            ]
        named, cant = viewers(p.get("clear_groups"), p.get("exempt"), blind)
        clear = _who(named)
        people = [x for x in named if "@" in x]
        also = f". {_not_them(cant, 'the masked value')}" if cant else ""
        return [
            side(
                f"{clear} {_see(named)}" if people else f"People in {clear} see",
                real,
                "The real value, as today",
            )
            if clear
            else side("Gaia is still checking who sees", real, "The real value")
            if checking
            else side(
                "Nobody sees",
                real,
                "No one who is set to see the real value can"
                if cant
                else "No group is set to see the real value",
            ),
            side(
                "Everyone else sees" if clear or checking else "Everyone sees",
                hidden or "(empty)",
                note + also,
            ),
        ]
    if control.kind == "row_filter":
        if not applying:
            return [
                side("Today", "Some rows", "Each group sees its own rows"),
                side("After this", "Every row", "For everyone who can read the table"),
            ]
        named, cant = viewers(p.get("full_access_groups"), p.get("exempt"), blind)
        full = _who(named)
        rules, unseen = _rules(p, blind)
        cant = list(dict.fromkeys([*cant, *unseen]))
        not_these = f" {_not_them(cant, 'no rows')}" if cant else ""
        people = [x for x in named if "@" in x]
        some = "; ".join(f"{r['group']}: {', '.join(str(v) for v in r['values'])}" for r in rules[:3])
        more = f" and {len(rules) - 3} more groups" if len(rules) > 3 else ""
        return [
            side(
                (f"{full} {_see(named)}" if people else f"People in {full} see") if full else "No group sees",
                "Every row",
                "As today" if full else "Nobody is set to see all rows",
            ),
            side(
                "Everyone else sees",
                f"Rows by {p.get('column')}" if rules else "No rows",
                ((some + more + ". Other groups see no rows.") if rules else "The table looks empty to them.")
                + not_these,
            ),
        ]
    if control.kind == "grant":
        what = "Can read the table" if p.get("privilege") == "SELECT" else "Can change the data"
        off = "Can't, unless the schema or catalog allows it"
        who = str(p.get("principal") or "")
        return [
            side(f"{who} today", "No access" if applying else "Has access", off if applying else what),
            side(f"{who} after this", "Has access" if applying else "No access", what if applying else off),
        ]
    if control.kind == "owner":
        return [
            side("Owner today", str(live.get("owner") or "Not known"), "Can change and share the table"),
            side("Owner after this", str(p.get("owner") or ""), "Can change and share the table"),
        ]
    tag = str(p.get("tag") or "")
    new = f"{tag} = {p.get('value')}"
    now = f"{tag} = {live['value']}" if live.get("value") else "No tag"
    return [
        side("Today", now, "What your access policies see now"),
        side("After this", new if applying else "No tag", "Your own access policies decide what this hides"),
    ]
