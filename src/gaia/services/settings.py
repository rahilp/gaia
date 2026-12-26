"""Settings managed in the review app (D-059, D-071).

``gaia.yaml`` holds the install defaults. Each change an admin saves is a new version of its section in
``gaia_settings`` (section = key; value_json holds every field the app overrides in that section). The latest
version of each section is merged over the file whenever a job, the CLI or the app starts.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import ValidationError

from gaia.adapters.base import StateStore
from gaia.domain import ActorType, evidence
from gaia.domain.config import EDITABLE, SECRET_FIELDS, GaiaConfig, with_overrides
from gaia.domain.scrub import scrub_error
from gaia.services import items

TABLE = "gaia_settings"
_UNSET = object()
SECRET_REF = re.compile(r"^\{\{\s*secrets/([\w.\-]+)/([\w.\-]+)\s*\}\}$")
# Internal sections that aren't config: they ride along in the same table but are never merged.
SCOPE_GRANTS = "_scope_grants"

__all__ = ["EDITABLE", "SECRET_REF", "TABLE"]


def _rows(store: StateStore, section: str | None = None) -> list[dict[str, Any]]:
    if not store.table_exists(TABLE):
        return []
    rows = store.select(TABLE, {"section": section} if section else None)
    for r in rows:
        r["version"] = int(r.get("version") or 0)
    return sorted(rows, key=lambda r: (str(r["section"]), r["version"], str(r.get("updated_at") or "")))


def _latest(store: StateStore) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for r in _rows(store):
        latest[str(r["section"])] = r
    return latest


def saved(store: StateStore) -> dict[str, dict[str, Any]]:
    """Section -> the values the app overrides now (latest version of each section)."""
    out: dict[str, dict[str, Any]] = {}
    for section, r in _latest(store).items():
        if section.startswith("_"):
            continue
        try:
            values = json.loads(r["value_json"])
        except (TypeError, ValueError):
            continue
        if values:
            out[section] = values
    return out


def effective(cfg: GaiaConfig, store: StateStore, unread: list[str] | None = None) -> GaiaConfig:
    """``cfg`` with the app's saved settings applied, and masking from the masking-off windows (D-150). A store
    that can't be read yet leaves ``cfg`` as is, and ``unread`` gets the reason."""
    from gaia.services import masking_window

    try:
        cfg = with_overrides(cfg, saved(store))
    except Exception as e:  # before setup, or unreadable: the file's settings still work
        if unread is not None:
            unread.append(scrub_error(e, 200))
    try:
        return masking_window.apply(cfg, store)
    except Exception:  # masking stays on (fail closed)
        out = cfg.model_copy(deep=True)
        out.privacy.mask_pii = True
        return out


def _masked(cfg: GaiaConfig, store: StateStore) -> GaiaConfig:
    from gaia.services import masking_window

    try:
        return masking_window.apply(cfg, store)
    except Exception:
        return cfg


def plain_errors(e: ValidationError, section: str) -> dict[str, str]:
    """Field -> a sentence a person can act on."""
    out: dict[str, str] = {}
    for err in e.errors():
        loc = [str(x) for x in err.get("loc", ())]
        field = loc[1] if len(loc) > 1 and loc[0] == section else ".".join(loc)
        msg = str(err.get("msg", "isn't valid"))
        msg = msg.removeprefix("Value error, ").removeprefix("Input should be ")
        if err.get("type", "").startswith(("greater", "less")):
            msg = f"must be {msg}"
        elif err.get("type") == "literal_error":
            msg = f"must be one of {msg}"
        elif err.get("type", "").endswith("_parsing") or err.get("type", "").endswith("_type"):
            msg = f"must be {msg}"
        # our own checks write whole sentences; pydantic's start after the field's name
        whole = err.get("type") == "value_error" and msg.endswith(".")
        out[field] = msg if whole else f"{field.replace('_', ' ').capitalize()} {msg.rstrip('.')}."
    return out


class SettingsError(ValueError):
    """Invalid settings; ``fields`` maps each field to a plain-English message."""

    def __init__(self, message: str, fields: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.fields = fields or {}


def check(cfg: GaiaConfig, store: StateStore, section: str, values: dict[str, Any]) -> GaiaConfig:
    """Validate ``values`` for ``section`` without saving. Returns the config they would give."""
    if section not in EDITABLE:
        raise SettingsError(f"{section} settings can't be changed in the app")
    allowed = EDITABLE[section]
    bad = set(values) - allowed if allowed is not None else set()
    if bad:
        raise SettingsError(f"these {section} settings can't be changed in the app: {', '.join(sorted(bad))}")
    for sec, field in SECRET_FIELDS:
        v = str(values.get(field, "") or "").strip() if sec == section else ""
        if v and not SECRET_REF.match(v):
            msg = (
                "Enter a secret reference like {{secrets/gaia/teams_webhook}} instead of the webhook "
                "URL. Store the URL in a Databricks secret scope first."
            )
            raise SettingsError(msg, {field: msg})
    current = saved(store)
    try:
        return with_overrides(cfg, {**current, section: {**current.get(section, {}), **values}})
    except ValidationError as e:
        fields = plain_errors(e, section)
        raise SettingsError(" ".join(fields.values()) or str(e), fields) from e


def _write(store: StateStore, section: str, values: dict[str, Any], actor: str, note: str) -> int:
    version = max((r["version"] for r in _rows(store, section)), default=0) + 1
    row = {
        "section": section,
        "value_json": json.dumps(values, sort_keys=True),
        "updated_by": actor,
        "updated_at": items.now(),
        "version": version,
        "note": note,
    }
    store.insert(TABLE, [evidence.stamp(store, TABLE, row)])
    return version


# Sections whose changes need a reason in the audit log (D-106).
NOTE_REQUIRED = {
    "audit": "Enter why you're changing audit settings. It is saved in the audit log.",
    "schedules": "Enter why you're changing Gaia's job schedules. It is saved in the audit log.",
    "governance": "Enter why you're changing who may see data. It is saved in the audit log.",
}
# Single fields whose change needs a reason: (section, field) -> (the value that needs one, message).
FIELD_NOTE_REQUIRED: dict[tuple[str, str], tuple[Any, str]] = {
    ("pipelines", "promotion_second_person"): (
        False,
        "Enter why one engineer may promote their own code. It is saved in the audit log.",
    ),
    ("review", "two_people"): (
        False,
        "Enter why an admin may give both approvals. It is saved in the audit log.",
    ),
    ("review", "auto_approve"): (
        True,
        ("Enter why Gaia may approve column meanings without a person. It is saved in the audit log."),
    ),
}


def _need_note(section: str, note: str, values: dict[str, Any] | None = None, current: Any = None) -> None:
    """``current``: the section's effective config now, so a field rule fires only on a change."""
    if (note or "").strip():
        return
    msg = NOTE_REQUIRED.get(section)
    if msg:
        keys = list(values or {}) or [section]
        raise SettingsError(msg, dict.fromkeys(keys, msg))
    for (sec, field), (trigger, fmsg) in FIELD_NOTE_REQUIRED.items():
        if sec != section or not values or values.get(field, _UNSET) != trigger:
            continue
        if current is None or getattr(current, field, _UNSET) != trigger:
            raise SettingsError(fmsg, {field: fmsg})


def _audit(
    store: StateStore, actor: str, section: str, action: str, before: Any, after: Any, note: str = ""
) -> None:
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="settings",
        entity_id=section,
        action=action,
        before=before,
        after=after,
        reason=note or None,
    )


def save(
    store: StateStore, cfg: GaiaConfig, section: str, values: dict[str, Any], actor: str, note: str = ""
) -> GaiaConfig:
    """Validate and save one section as a new version. Returns the new effective config."""
    before = saved(store).get(section, {})
    try:
        current = getattr(with_overrides(cfg, saved(store)), section, None)
    except ValidationError:
        current = None
    _need_note(section, note, values, current)
    new_cfg = check(cfg, store, section, values)
    after = {**before, **values}
    _write(store, section, after, actor, note)
    _audit(store, actor, section, "update", before, after, note)
    return _masked(new_cfg, store)


def check_all(store: StateStore, cfg: GaiaConfig, changes: dict[str, dict[str, Any]], note: str) -> None:
    """Every section of one Save must be valid before the first is written, so a Save is all or nothing."""
    now = with_overrides(cfg, saved(store))
    for section, values in changes.items():
        _need_note(section, note, values, getattr(now, section, None))
        check(cfg, store, section, values)


def sensitive_changes(section: str, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Audit keys that clear findings and changed in this save (D-155)."""
    from gaia.domain.config import SENSITIVE_AUDIT_KEYS

    if section != "audit":
        return []
    return [k for k in SENSITIVE_AUDIT_KEYS if before.get(k) != after.get(k)]


def reset(store: StateStore, section: str, actor: str, keys: list[str] | None = None, note: str = "") -> None:
    """Back to the gaia.yaml defaults: a whole section, or only ``keys`` of it. Saved as a new version."""
    _need_note(section, note)
    before = saved(store).get(section, {})
    after = {k: v for k, v in before.items() if keys is not None and k not in keys}
    _write(store, section, after, actor, note or "back to install defaults")
    _audit(store, actor, section, "reset", before, after, note)


def history(store: StateStore, section: str | None = None) -> list[dict[str, Any]]:
    """Every saved version, newest first, with what changed from the version before it."""
    out: list[dict[str, Any]] = []
    prev: dict[str, dict[str, Any]] = {}
    for r in _rows(store, section):
        sec = str(r["section"])
        if sec.startswith("_"):
            continue
        try:
            values = json.loads(r["value_json"])
        except (TypeError, ValueError):
            values = {}
        out.append({**r, "values": values, "changes": diff(prev.get(sec, {}), values)})
        prev[sec] = values
    return list(reversed(out))


def diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Field-level changes: [{field, before, after}], None meaning "install default"."""
    return [
        {"field": k, "before": before.get(k), "after": after.get(k)}
        for k in sorted(set(before) | set(after))
        if before.get(k) != after.get(k)
    ]


def revert(
    store: StateStore, cfg: GaiaConfig, section: str, version: int, actor: str, note: str = ""
) -> GaiaConfig:
    """Make ``version`` of ``section`` current again, as a new version (history is never rewritten)."""
    _need_note(section, note)
    rows = [r for r in _rows(store, section) if r["version"] == int(version)]
    if not rows:
        raise SettingsError(f"{section} has no version {version}")
    target = json.loads(rows[-1]["value_json"] or "{}")
    current = saved(store)
    try:
        new_cfg = with_overrides(cfg, {**current, section: target})
    except ValidationError as e:
        raise SettingsError(f"version {version} is no longer valid: {e}") from e
    before = current.get(section, {})
    _write(store, section, target, actor, note or f"reverted to version {version}")
    _audit(store, actor, section, "revert", before, target, note)
    return _masked(new_cfg, store)


# -- Scope that waits for grants -----------------------------------------------------------------------


def waiting_for_grants(store: StateStore) -> list[str]:
    """catalog.schema entries added to scope that Gaia's jobs haven't been able to read yet."""
    r = _latest(store).get(SCOPE_GRANTS)
    try:
        return list(json.loads(r["value_json"]).get("waiting", [])) if r else []
    except (TypeError, ValueError):
        return []


def set_waiting(store: StateStore, schemas: list[str], actor: str) -> None:
    before = sorted(waiting_for_grants(store))
    if sorted(schemas) == before:
        return
    version = _write(store, SCOPE_GRANTS, {"waiting": sorted(set(schemas))}, actor, "scope grants")
    items.audit(  # before and after (D-136)
        store,
        actor=actor,
        actor_type=ActorType.SERVICE if actor.startswith("gaia") else ActorType.USER,
        entity_type="settings",
        entity_id=SCOPE_GRANTS,
        action="save",
        before={"waiting": before},
        after={"waiting": sorted(set(schemas)), "version": version},
    )


def resolve_secret(runtime: Any, value: str) -> str:
    """A ``{{secrets/scope/key}}`` reference -> its value through the runtime; anything else unchanged."""
    m = SECRET_REF.match(str(value or "").strip())
    if not m:
        return value
    get = getattr(runtime, "secret", None)
    return str(get(m.group(1), m.group(2)) or "") if get else ""
