"""Privacy controls applied before any value is shown, stored or sent to a model (spec 13.2, D-118, D-119).

``gaia.domain.sensitivity.classify`` decides whether a column is sensitive; ``Sensitivity`` gathers what it
needs (platform tags, the column's current meaning, the flag stored with its profile) once per asset.
"""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.config import PrivacyConfig
from gaia.domain.enums import Status
from gaia.domain.nested import is_position, parts_of, table_and_column
from gaia.domain.sensitivity import (
    NOT_SENSITIVE,
    SECRET,
    SENSITIVE_SEMANTIC_TYPES,
    SENSITIVE_VALUE_PATTERNS,
    Verdict,
    classify,
    is_secret_value,
    is_sensitive_value,
    name_category,
    says_not_personal,
)
from gaia.domain.unfamiliar import is_measured, unchecked_name, unchecked_reason
from gaia.services.profiling import pattern_shape

if TYPE_CHECKING:
    from gaia.services.container import Gaia

__all__ = [
    "HIDDEN_VALUES",
    "SENSITIVE_SEMANTIC_TYPES",
    "SENSITIVE_VALUE_PATTERNS",
    "Sensitivity",
    "Verdict",
    "column_is_sensitive",
    "describe_shape",
    "is_sensitive_value",
    "judge_profile",
    "mask_profile",
    "mask_rows",
    "mask_top_values",
    "mask_value",
    "prompt_top_values",
    "prompt_value",
    "remask_all_profiles",
    "remask_profile_column",
]
_RANK = {"approved": 0, "published": 0, "needs_owner": 1, "proposed": 1}


def column_is_sensitive(
    col: ColumnSchema, privacy: PrivacyConfig, approved_semantic_type: str | None = None
) -> bool:
    meaning = (
        {"status": "approved", "semantic_type": approved_semantic_type} if approved_semantic_type else None
    )
    return classify(
        col.name, privacy=privacy, tags=col.tags, meaning=meaning, data_type=col.data_type
    ).sensitive


def _split_ref(ref: str) -> tuple[str | None, str]:
    parts = parts_of(ref)
    if len(parts) >= 4:
        return ".".join(parts[:3]), parts[-1]
    return None, parts[-1]


_PLACE = re.compile(r"(?i)(?:^|_)(?:city|town|county|state|province|region|country)(?:_|$)")


class Sensitivity:
    """Verdicts for one job run or app rerun; reads each asset's meanings, stored flags and tags once.

    ``describe=False`` (the app): no DESCRIBE; tags come from the ``ColumnSchema`` passed in or the flag stored
    with the profile at write time.

    ``fresh=True`` (while reading a table again): a stored "can't tell" is left out, since the new read decides it
    anew."""

    def __init__(self, g: Gaia, *, describe: bool = True, fresh: bool = False) -> None:
        self.g = g
        self.privacy = g.cfg.privacy
        self.describe = describe
        self.fresh = fresh
        self._meanings: dict[str, dict[str, dict[str, Any]]] = {}
        self._stored: dict[str, dict[str, bool]] = {}
        self._unchecked: dict[str, dict[str, str]] = {}  # stored flags that only say "can't tell", and why
        self._types: dict[str, dict[str, str]] = {}
        self._schemas: dict[str, TableSchema | None] = {}

    def _rows(self, table: str, where: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows that say what is sensitive. A table that isn't there says nothing: its module isn't
        installed, or nothing was profiled yet. A table that is there and can't be read stops the work. It was
        read as no rows before, so a column a person had marked as personal was shown, stored and sent to a
        model as if nobody had (D-196)."""
        try:
            return self.g.store.select(table, where)
        except Exception:
            if self.g.store.table_exists(table):
                raise
            return []

    def _meaning(self, asset_id: str, column: str) -> dict[str, Any] | None:
        key = asset_id.lower()
        if key not in self._meanings:
            by_col: dict[str, dict[str, Any]] = {}
            rows = self._rows("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
            for r in rows:
                c = str(r.get("column_name") or "").lower()
                prev = by_col.get(c)
                if prev is None or _RANK.get(str(r.get("status")), 9) < _RANK.get(str(prev.get("status")), 9):
                    by_col[c] = r
            self._meanings[key] = by_col
        return self._meanings[key].get(column.lower())

    def stored(self, asset_id: str, column: str) -> bool | None:
        key = asset_id.lower()
        if key not in self._stored:
            flags: dict[str, bool] = {}
            unsure: dict[str, str] = {}
            types: dict[str, str] = {}
            rows = self._rows("gaia_profiles", {"asset_id": asset_id})
            for r in rows:
                types[str(r.get("column_name") or "").lower()] = str(r.get("data_type") or "")
                try:
                    data = json.loads(r.get("profile_json") or "{}")
                except ValueError:
                    continue
                if data.get("sensitive") is not None:
                    c = str(r.get("column_name") or "").lower()
                    flags[c] = bool(data["sensitive"])
                    was = Verdict(flags[c], tuple(data.get("sensitivity") or ()))
                    if was.unchecked:
                        unsure[c] = was.reasons[0]
                        if self.fresh:
                            del flags[c]
            self._stored[key], self._unchecked[key], self._types[key] = flags, unsure, types
        return self._stored[key].get(column.lower())

    def _cant_tell(self, asset_id: str, column: str, data_type: str | None) -> str | None:
        """Why Gaia can't tell whether a column is personal: as stored when its table was read, or from its name
        while it hasn't been. The values are still hidden after a person said "not personal": what Gaia kept is
        masked, so they show once the table is read again (``read_again``)."""
        if self.fresh:
            return None
        if self.stored(asset_id, column) is None:
            if says_not_personal(self._meaning(asset_id, column)) or not data_type:
                return None
            return unchecked_name(column, data_type)
        return self._unchecked[asset_id.lower()].get(column.lower())

    def ahead(self, asset_ids: Iterable[str]) -> None:
        """Describe these tables side by side, where the state store reads that way too: each one is a question to
        the platform, and ``tags`` would ask them one after another."""
        todo = {a.lower(): a for a in asset_ids if a.lower() not in self._schemas}
        workers = min(int(getattr(self.g.store, "workers", 1) or 1), len(todo))
        if workers < 2 or not self.describe or self.g.collector is None:
            return

        def one(asset_id: str) -> TableSchema | None:
            try:
                return self.g.collector.describe(AssetRef.parse(asset_id))
            except Exception:
                return None

        with ThreadPoolExecutor(workers, thread_name_prefix="gaia-describe") as pool:
            going = {k: pool.submit(contextvars.copy_context().run, one, a) for k, a in todo.items()}
        self._schemas |= {k: f.result() for k, f in going.items()}

    def tags(self, asset_id: str, column: str) -> dict[str, str] | None:
        if not self.describe or self.g.collector is None:
            return None
        key = asset_id.lower()
        if key not in self._schemas:
            try:
                self._schemas[key] = self.g.collector.describe(AssetRef.parse(asset_id))
            except Exception:
                self._schemas[key] = None
        s = self._schemas[key]
        c = s.column(column) if s else None
        return dict(c.tags) if c else None

    def name_alone(self, asset_id: str, column: str, v: Verdict) -> bool:
        """Only a name like STR_NM or facility_city says it could be about a person, and the column's meaning says it
        is about something else: a store. Gaia still hides the values, but that is no reason to change who can read them.
        A person has to have approved that meaning: what a model says is not enough to leave a name open."""
        from gaia.services.second_opinion import approved_by_gaia

        m = self._meaning(asset_id, column) or {}
        about = name_category(column)
        fits = {"stored", "name:person_name", "meaning:name=person_name", "meaning:type=name"}
        if about in ("geo", "vehicle_id") or (about == "address" and _PLACE.search(column)):
            # a warehouse's city or position, a truck's number; never a street, which can be somebody's home (D-258)
            fits = {"stored", f"name:{about}", f"meaning:name={about}", f"meaning:type={about}"}
        return (
            set(v.reasons) <= fits
            and set(v.reasons) != {"stored"}
            and says_not_personal(m)
            and not approved_by_gaia(m)
        )

    def known(self, asset_id: str | None, column: str) -> bool:
        """Whether tags were readable or a flag was stored: the app fails closed on columns it can't judge."""
        if asset_id is None:
            return False
        return self.stored(asset_id, column) is not None or self.tags(asset_id, column) is not None

    def verdict(
        self,
        asset_id: str | None,
        column: str | ColumnSchema,
        *,
        tags: Mapping[str, str] | None = None,
        stored: bool | None = None,
    ) -> Verdict:
        name = column.name if isinstance(column, ColumnSchema) else str(column)
        dtype = column.data_type if isinstance(column, ColumnSchema) else None
        if isinstance(column, ColumnSchema) and tags is None:
            tags = column.tags
        if asset_id is None:
            return classify(name, privacy=self.privacy, tags=tags, stored=stored, data_type=dtype)
        if tags is None:
            tags = self.tags(asset_id, name)
        if stored is None:
            stored = self.stored(asset_id, name)
        if dtype is None:
            dtype = self._type_of(asset_id, name)
        unsure = self._cant_tell(asset_id, name, dtype)
        return classify(
            name,
            privacy=self.privacy,
            tags=tags,
            meaning=self._meaning(asset_id, name),
            stored=stored and not unsure,
            data_type=dtype,
            unchecked=unsure,
        )

    def _type_of(self, asset_id: str, column: str) -> str | None:
        s = self._schemas.get(asset_id.lower())  # read by ``tags``; never described just for this
        c = s.column(column) if s else None
        return c.data_type if c else None

    def _stored_type(self, asset_id: str, column: str) -> str | None:
        self.stored(asset_id, column)
        return self._types[asset_id.lower()].get(column.lower())

    def for_schema(self, schema: TableSchema) -> dict[str, Verdict]:
        aid = schema.asset.asset_id
        return {c.name.lower(): self.verdict(aid, c) for c in schema.columns}

    def is_position(self, ref: str) -> bool:
        """The place of an item in its list, which Gaia counts itself: never personal."""
        asset, col = table_and_column(ref)
        return bool(asset) and is_position(ref, self._type_of(asset, col) or self._stored_type(asset, col))

    def for_ref(self, ref: str) -> Verdict:
        asset, col = _split_ref(ref)
        parts = parts_of(ref)
        if len(parts) <= 4:
            return self.verdict(asset, col)
        if self.is_position(ref):
            return Verdict(False, ())
        v = self.verdict(asset, col)
        # a field inside a column: what is known about the column holds for everything in it (D-215)
        whole = self.verdict(asset, parts[3])
        own = () if v.unchecked else v.reasons
        return Verdict(bool(own) or whole.sensitive, tuple(dict.fromkeys((*whole.reasons, *own))))

    def target(self, project: Any, column: str, *, ever: bool = False) -> Verdict:
        """A target column: its own name, plus every source column its current mappings read, by what they say and
        by their SQL. ``ever``: also those that an earlier decided mapping or roll-up read, for rows that can be from
        before the newest one."""
        from gaia.services.mapping.grain import rolled_up_refs
        from gaia.services.mapping.reads import shown_refs

        reasons = list(classify(column, privacy=self.privacy).reasons)
        mine = {"project_id": project.project_id, "is_current": True}
        if ever:
            rows = [
                r for r in self._decided("gaia_mappings", project) if _same(r.get("target_column"), column)
            ]
        else:
            rows = self._rows("gaia_mappings", {**mine, "target_column": column})
        if not rows and not ever:  # stores without case-insensitive matching
            rows = [
                r
                for r in self._rows("gaia_mappings", mine)
                if str(r.get("target_column") or "").lower() == column.lower()
            ]
        rolled = self._rows("gaia_map_aggregations", mine)
        refs = rolled_up_refs(self.g, project, column) if rolled else []
        for r in rows:
            refs += shown_refs(r, project)
        for r in self._decided("gaia_map_aggregations", project) if ever else []:
            for a in json.loads(r.get("aggregates_json") or "[]"):
                if _same(a.get("target_column"), column):
                    refs += shown_refs({"transform_expr": a.get("expr")}, project)
        for ref in dict.fromkeys(refs):
            v = self.for_ref(ref)
            reasons.extend(f"source:{x}" for x in v.reasons)
        return Verdict(bool(reasons), tuple(dict.fromkeys(reasons)))

    def _decided(self, table: str, project: Any) -> list[dict[str, Any]]:
        """The current versions of a project's items, and the earlier ones that were approved once."""
        return [
            r
            for r in self._rows(table, {"project_id": project.project_id})
            if r.get("is_current") or (r.get("reviewed_at") and r.get("status") != Status.REJECTED.value)
        ]

    def ever_filled(self, project: Any, column: str) -> bool:
        """Whether the project says what is in this target column: one it has now, or one it once filled."""
        return any(_same(c.name, column) for c in project.model.columns) or any(
            _same(r.get("target_column"), column) for r in self._decided("gaia_mappings", project)
        )

    def sql_predicate(self, asset_ids: Iterable[str]) -> Callable[[str], bool]:
        """Column name -> sensitive, over the given assets (names, tags, meanings, stored flags)."""
        ids = [a for a in asset_ids if a]

        def check(name: str) -> bool:
            n = str(name).strip('`"').split(".")[-1]
            if name_category(n):
                return True
            return any(self.verdict(a, n).sensitive for a in ids)

        return check


def _same(a: Any, b: str) -> bool:
    return str(a or "").lower() == b.lower()


def judge_profile(
    sens: Sensitivity, asset_id: str, profile: TableProfile, verdicts: Mapping[str, Verdict]
) -> dict[str, Verdict]:
    """The verdicts for a table that was just read. A column nothing calls personal is also hidden when nothing
    shows it isn't: a name Gaia can't read, or fields inside it that it can't (D-210). A person's approved "not
    personal" settles that. ``profile`` holds the values as read."""
    out = dict(verdicts)
    for c in profile.columns:
        key = c.column_name.lower()
        if not out.get(key, NOT_SENSITIVE).sensitive:
            why = _unsettled(sens, asset_id, c)
            if why:
                out[key] = Verdict(True, (why,))
    return out


def _unsettled(sens: Sensitivity, asset_id: str, c: ColumnProfile) -> str | None:
    return None if says_not_personal(sens._meaning(asset_id, c.column_name)) else unchecked_reason(c)


def live_values_cleared(sens: Sensitivity, asset_id: str, column: str) -> bool:
    """Whether a column Gaia couldn't judge was approved as not personal. What Gaia kept of it stays masked until
    its table is read again, but values that are read from the table now can be shown."""
    return bool(
        sens.verdict(asset_id, column).unchecked and says_not_personal(sens._meaning(asset_id, column))
    )


def read_again(g: Gaia, asset_id: str, column: str, sens: Sensitivity | None = None) -> bool:
    """A person said a column Gaia couldn't judge isn't personal: have its table read again at the next read, so
    its values can be used. True if asked."""
    sens = sens or Sensitivity(g, describe=False)
    if not live_values_cleared(sens, asset_id, column):
        return False
    g.store.update("gaia_assets", {"profile_signature": None}, {"asset_id": asset_id})
    return True


NO_SECRET = "[secret, not kept]"  # what stands in for a password, key or token everywhere, masking on or off


def mask_value(value: str | None, *, sensitive_column: bool, privacy: PrivacyConfig) -> str | None:
    if value is None:
        return None
    if is_secret_value(value):  # also while masking is off
        return NO_SECRET
    v = value[: privacy.max_value_chars]
    if privacy.mask_pii and (sensitive_column or is_sensitive_value(v)):
        return pattern_shape(v, max_len=privacy.max_value_chars)
    return v


def column_value(value: str | None, column: str, verdict: Verdict, privacy: PrivacyConfig) -> str | None:
    """``mask_value`` for a value whose column is known: nothing of a secret is shown, whatever masking says."""
    if value is not None and (verdict.secret or name_category(column) == SECRET):
        return NO_SECRET
    return mask_value(value, sensitive_column=verdict.sensitive, privacy=privacy)


def mask_rule_params(
    sens: Sensitivity, asset_id: str | None, column: str | ColumnSchema | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Rule params for a prompt: accepted values of a sensitive column masked (D-119)."""
    out = dict(params or {})
    if (
        column is not None
        and isinstance(out.get("values"), list)
        and sens.verdict(asset_id, column).sensitive
    ):
        hides = sens.verdict(asset_id, column).secret
        out["values"] = [
            (NO_SECRET if hides else prompt_value(str(v), sensitive_column=True, privacy=sens.privacy))
            if v is not None
            else None
            for v in out["values"]
        ]
    return out


def mask_top_values(
    values: list[dict[str, Any]], *, sensitive_column: bool, privacy: PrivacyConfig
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in values[: privacy.max_sample_values]:
        masked = mask_value(item.get("value"), sensitive_column=sensitive_column, privacy=privacy)
        key = str(masked)
        if key in seen:  # masking can collapse values into the same shape
            out[seen[key]]["count"] += item.get("count", 0)
            continue
        seen[key] = len(out)
        out.append({"value": masked, "count": item.get("count", 0)})
    return out


HIDDEN_VALUES = (
    "Text in square brackets such as [4 digits] describes a value Gaia hides. It isn't a value in the data: don't "
    "read it as a code or a missing value, and don't use it in SQL or a rule."
)
_RUN = re.compile(r"A+a+|A+|a+|9+|[^Aa9]+")
MAX_RUNS = 12  # a full timestamp has 11


def describe_shape(shape: str | None) -> str | None:
    """A masked value in words a reader can't take for the value itself (D-212): ``AB-9999`` becomes
    ``[2 capitals]-[4 digits]``. A hidden birth year used to reach the model as 9999, which it read as a code for
    "unknown". Only for prompts: what Gaia keeps and shows people stays a shape."""
    if shape is None:
        return None
    out = []
    runs = _RUN.findall(pattern_shape(shape, max_len=len(shape)) or "")
    for r in runs[:MAX_RUNS]:
        n, first = len(r), r[0]
        if first == "9":
            out.append(f"[{n} digit{'s' * (n > 1)}]")
        elif first == "a" or (first == "A" and r[-1] == "a"):
            what = "letters, capitalized" if first == "A" else f"letter{'s' * (n > 1)}"
            out.append(f"[{n} {what}]")
        elif first == "A":
            out.append(f"[{n} capital{'s' * (n > 1)}]")
        else:
            out.append(r)
    return "".join(out) + ("[...]" if len(runs) > MAX_RUNS else "")


def prompt_value(value: str | None, *, sensitive_column: bool, privacy: PrivacyConfig) -> str | None:
    """``mask_value`` for a model: what is hidden is described, not shown as a value that looks real."""
    masked = mask_value(value, sensitive_column=sensitive_column, privacy=privacy)
    if value is None or not privacy.mask_pii or masked == NO_SECRET:
        return masked
    hidden = sensitive_column or is_sensitive_value(value[: privacy.max_value_chars])
    return describe_shape(masked) if hidden else masked


def prompt_top_values(
    values: list[dict[str, Any]],
    *,
    sensitive_column: bool,
    privacy: PrivacyConfig,
    stored_masked: bool = False,
) -> list[dict[str, Any]]:
    """``mask_top_values`` for a model. ``stored_masked``: a sensitive column's values were masked when they were
    kept, so they are shapes even while masking is turned off."""
    shapes = sensitive_column and stored_masked and not privacy.mask_pii
    out: dict[str | None, dict[str, Any]] = {}
    for item in values[: privacy.max_sample_values]:
        v = prompt_value(item.get("value"), sensitive_column=sensitive_column, privacy=privacy)
        v = describe_shape(v) if shapes else v
        if v in out:
            out[v]["count"] += item.get("count", 0)
        else:
            out[v] = {"value": v, "count": item.get("count", 0)}
    return list(out.values())


_LONG_DECIMAL = re.compile(r"([-+]?\d{1,4}[.,]\d{4})\d+")


def _rounded(v: str) -> str:
    """A measurement such as 41.97859955 has as many digits as a phone number, so it was kept as 99.99999999:
    no use to anyone, and read as a real value. Its first four decimals are kept instead (D-221)."""
    m = _LONG_DECIMAL.fullmatch(v) if is_sensitive_value(v) else None
    return m.group(1) if m else v


def mask_column_profile(c: ColumnProfile, verdict: Verdict, privacy: PrivacyConfig) -> ColumnProfile:
    """The copy GAIA keeps (D-119): sensitive columns shaped, merged and without quantiles; others masked
    value by value where a value itself looks identifying. Flags record what was done."""
    sensitive = verdict.sensitive
    if verdict.secret or name_category(c.column_name) == SECRET:
        return c.model_copy(
            update={
                "top_values": [],
                "min_value": None,
                "max_value": None,
                "quantiles": {},
                "pattern_shapes": [],
                "blank_texts": [],
                "sensitive": True,
                "sensitivity": list(verdict.reasons) or [f"name:{SECRET}"],
                "values_masked": True,
            }
        )
    if not privacy.mask_pii:
        return c.model_copy(
            update={
                "sensitive": sensitive,
                "sensitivity": list(verdict.reasons),
                "values_masked": False,
            }
        )
    measured = not sensitive and is_measured(c)

    def one(v: str | None) -> str | None:
        if v is not None and measured:
            v = _rounded(v)
        return mask_value(v, sensitive_column=sensitive, privacy=privacy) if v is not None else None

    tops: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for tv in c.top_values:
        m = one(tv.value)
        key = str(m)
        if key in seen:
            tops[seen[key]]["count"] += tv.count
            continue
        seen[key] = len(tops)
        tops.append({"value": m, "count": tv.count})

    return c.model_copy(
        update={
            "top_values": [ValueCount(**t) for t in tops],
            "min_value": one(c.min_value),
            "max_value": one(c.max_value),
            "quantiles": {} if sensitive else c.quantiles,
            "sensitive": sensitive,
            "sensitivity": list(verdict.reasons),
            "values_masked": True,
            "pattern_shapes": _shapes(c.pattern_shapes),
        }
    )


def _shapes(shapes: list[ValueCount]) -> list[ValueCount]:
    """Shapes kept before D-210 still held letters outside A-Z. Shaping a shape again changes nothing else."""
    out: dict[str | None, int] = {}
    for s in shapes:
        k = pattern_shape(s.value)
        out[k] = out.get(k, 0) + s.count
    return [ValueCount(value=k, count=n) for k, n in out.items()]


def mask_profile(
    profile: TableProfile, verdicts: Mapping[str, Verdict], privacy: PrivacyConfig
) -> TableProfile:
    cols = [
        mask_column_profile(
            c, verdicts.get(c.column_name.lower()) or classify(c.column_name, privacy=privacy), privacy
        )
        for c in profile.columns
    ]
    return profile.model_copy(update={"columns": cols})


def mask_rows(
    rows: Iterable[Mapping[str, Any]], verdicts: Mapping[str, Verdict], privacy: PrivacyConfig
) -> list[dict[str, Any]]:
    """Mask sample rows; a column with no verdict is treated as sensitive (failing-row samples carry extra
    columns such as the expression's result)."""
    out = []
    for r in rows:
        row: dict[str, Any] = {}
        for k, v in r.items():
            verdict = verdicts.get(str(k).lower(), Verdict(True, ("unknown",)))
            row[k] = column_value(None if v is None else str(v), str(k), verdict, privacy)
        out.append(row)
    return out


def remask_profile_column(
    g: Gaia,
    asset_id: str,
    column: str,
    *,
    sens: Sensitivity | None = None,
    profiles: dict[str, list[dict[str, Any]]] | None = None,
) -> bool:
    """Re-mask one stored profile column now that it is known to be sensitive (an approval). True if changed.
    ``sens`` and ``profiles`` (kept by table) are shared by columns approved together, so a table is read once."""
    sens = sens or Sensitivity(g, describe=False)
    profiles = {} if profiles is None else profiles
    read_again(g, asset_id, column, sens)
    if not g.cfg.privacy.mask_pii:
        return False
    if asset_id not in profiles:
        profiles[asset_id] = g.store.select("gaia_profiles", {"asset_id": asset_id})
    rows = [r for r in profiles[asset_id] if str(r.get("column_name") or "").lower() == column.lower()]
    changed = False
    for r in rows:
        data = json.loads(r.get("profile_json") or "{}")
        verdict = sens.verdict(asset_id, column)
        if not verdict.sensitive or (data.get("sensitive") and data.get("values_masked")):
            continue
        extra = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
        prof = mask_column_profile(ColumnProfile.model_validate(data), verdict, g.cfg.privacy)
        g.store.update(
            "gaia_profiles",
            {"profile_json": json.dumps({**prof.model_dump(mode="json"), **extra})},
            {"asset_id": r["asset_id"], "column_name": r["column_name"]},
        )
        changed = True
    v = sens.verdict(asset_id, column)
    if v.sensitive:
        n = remask_history(g, asset_id, column, v)
        if n:
            _audit_remask(g, {f"{asset_id}.{column}": n})
    return changed


def remask_history(g: Gaia, asset_id: str, column: str, verdict: Any) -> int:
    """Mask the column in every stored history snapshot too (D-138). Returns rows changed."""
    from gaia.services import items

    if not g.store.table_exists("gaia_profile_history"):
        return 0
    n = 0
    for r in g.store.select("gaia_profile_history", {"asset_id": asset_id}):
        if str(r.get("column_name") or "").lower() != column.lower():
            continue
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        if data.get("sensitive") and data.get("values_masked"):
            continue
        extra = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
        try:
            prof = mask_column_profile(ColumnProfile.model_validate(data), verdict, g.cfg.privacy)
        except Exception:
            continue
        g.store.update(
            "gaia_profile_history",
            {
                "profile_json": json.dumps({**prof.model_dump(mode="json"), **extra}),
                "remasked_at": items.now(),
            },
            {"snapshot_id": r["snapshot_id"], "asset_id": asset_id, "column_name": r["column_name"]},
        )
        n += 1
    return n


def _audit_remask(g: Gaia, counts: dict[str, int]) -> None:
    from gaia.domain.enums import ActorType
    from gaia.services import items

    items.audit(
        g.store,
        actor="gaia:masking",
        actor_type=ActorType.SERVICE,
        entity_type="profile_history",
        entity_id="remask",
        action="profile_history:remask",
        after={"rows": sum(counts.values()), "columns": sorted(counts)[:50]},
    )


def _remasked(
    data: dict[str, Any], privacy: PrivacyConfig, judge: Callable[[ColumnProfile], Verdict]
) -> dict[str, Any] | None:
    """A stored profile as today's check would keep it, or None when it already is."""
    extra: dict[str, Any] = {k: data.pop(k) for k in ("table_row_count", "sampled") if k in data}
    try:
        cp = ColumnProfile.model_validate(data)
    except Exception:
        return None
    verdict = judge(cp)
    new = mask_column_profile(cp, verdict, privacy).model_dump(mode="json")
    return {**new, **extra} if new != cp.model_dump(mode="json") else None


def _stored_verdict(sens: Sensitivity, asset_id: str, c: ColumnProfile) -> Verdict:
    """What today's check says about a profile an older version kept. What was hidden stays hidden."""
    if c.sensitive:
        return Verdict(True, tuple(c.sensitivity) or ("stored",))
    v = sens.verdict(asset_id, ColumnSchema(name=c.column_name, data_type=c.data_type))
    if v.sensitive:
        return v
    why = _unsettled(sens, asset_id, c)
    return Verdict(True, (why,)) if why else v


def remask_all_profiles(g: Gaia) -> int:
    """Bring stored profiles up to today's check (D-119, D-210); run by core setup, so an upgrade also hides what
    an older version kept. Only rows that change are written. Returns columns changed. Name, meaning, stored-tag
    and stored-value checks only: no DESCRIBE during setup. History snapshots are swept on their own."""
    if not g.store.table_exists("gaia_profiles"):
        return 0
    if not g.cfg.privacy.mask_pii:
        return 0
    sens = Sensitivity(g, describe=False)
    n = 0
    for r in g.store.select("gaia_profiles"):
        aid = str(r["asset_id"])
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        new = _remasked(data, g.cfg.privacy, lambda c, aid=aid: _stored_verdict(sens, aid, c))  # type: ignore[misc]
        if new is None:
            continue
        g.store.update(
            "gaia_profiles",
            {"profile_json": json.dumps(new)},
            {"asset_id": r["asset_id"], "column_name": r["column_name"]},
        )
        n += 1
    hist = _sweep_history(g)
    if hist:
        _audit_remask(g, hist)
    return n


def _sweep_history(g: Gaia) -> dict[str, int]:
    """The same for every history row (D-138): a column hidden now is hidden in its old snapshots too. Counts per
    column."""
    from gaia.services import items

    if not g.store.table_exists("gaia_profile_history"):
        return {}
    sens = Sensitivity(g, describe=False)  # after the current profiles were brought up to date
    out: dict[str, int] = {}
    for r in g.store.select("gaia_profile_history"):
        aid = str(r["asset_id"])
        try:
            data = json.loads(r.get("profile_json") or "{}")
        except ValueError:
            continue
        new = _remasked(data, g.cfg.privacy, lambda c, aid=aid: _stored_verdict(sens, aid, c))  # type: ignore[misc]
        if new is None:
            continue
        g.store.update(
            "gaia_profile_history",
            {"profile_json": json.dumps(new), "remasked_at": items.now()},
            {"snapshot_id": r["snapshot_id"], "asset_id": aid, "column_name": r["column_name"]},
        )
        key = f"{aid}.{r['column_name']}"
        out[key] = out.get(key, 0) + 1
    return out


__all__ += ["NOT_SENSITIVE", "mask_column_profile"]
