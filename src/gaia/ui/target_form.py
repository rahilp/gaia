"""The app's "New mapping project" form, without Streamlit (D-063): the target model from the column
builder or from YAML, checked with ``load_target_model``, with every problem in plain English and tied to the
field it belongs to, so the screen can show it next to that field."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import ValidationError

from gaia.domain.mapping import TargetModel, TargetType, load_target_model

TARGET_TYPES = ["string", "int", "bigint", "double", "decimal(18,2)", "date", "timestamp", "boolean"]
ALLOWED_TYPES = sorted(TargetType.__args__)  # type: ignore[attr-defined]
COLUMNS = ["name", "type", "required", "business_key", "description"]


@dataclass(frozen=True)
class Issue:
    """One problem. ``where`` is ``target``, ``columns``, ``column:<n>`` (1-based row) or ``yaml``."""

    where: str
    message: str


@dataclass
class TargetCheck:
    model: TargetModel | None
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.model is not None and not self.errors

    def at(self, where: str) -> list[str]:
        return [i.message for i in self.errors if i.where == where or i.where.startswith(where + ":")]


def tidy(r: dict[str, Any]) -> dict[str, Any]:
    """A row of the grid without the marks pandas puts in cells nobody filled in: they were saved as "nan"."""
    return {k: None if v is None or (isinstance(v, float) and v != v) else v for k, v in r.items()}


def unfinished(rows: list[dict[str, Any]]) -> list[str]:
    """What is missing in the grid, row by row (D-260)."""
    out = []
    for n, r in enumerate(map(tidy, rows), 1):
        name = str(r.get("name") or "").strip()
        filled = name or str(r.get("description") or "").strip() or r.get("required") or r.get("business_key")
        if filled and not name:
            out.append(f"Row {n} has no name, so it isn't part of the table yet.")
        elif name and not str(r.get("type") or "").strip():
            out.append(f"{name} has no type. Pick one.")
    return out


def yaml_from_rows(
    target: str, description: str, rows: list[dict[str, Any]], extra: dict[str, Any] | None = None
) -> str:
    """The target model YAML (the format ``gaia map-create`` reads) from the builder's fields. Rows with no
    name are skipped; nothing is validated here, so the check reports problems against the right field."""
    cols = []
    for r in map(tidy, rows):
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        col: dict[str, Any] = {"name": name, "type": str(r.get("type") or "string").strip()}
        if _truthy(r.get("required")):
            col["required"] = True
        if _truthy(r.get("business_key")):
            col["business_key"] = True
        if str(r.get("description") or "").strip():
            col["description"] = str(r["description"]).strip()
        cols.append(col)
    doc: dict[str, Any] = {"target": target.strip()}
    if description.strip():
        doc["description"] = description.strip()
    doc |= {k: v for k, v in (extra or {}).items() if v not in (None, "", [], {})}
    doc["columns"] = cols
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def rows_from_model(model: TargetModel) -> list[dict[str, Any]]:
    return [
        {
            "name": c.name,
            "type": c.type,
            "required": c.required,
            "business_key": c.business_key,
            "description": c.description or "",
        }
        for c in model.columns
    ]


def check_target(text: str) -> TargetCheck:
    """Validate target model YAML with ``load_target_model``; explain what's wrong in plain English."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" on line {mark.line + 1}" if mark is not None else ""
        problem = getattr(e, "problem", None) or "it can't be read"
        return TargetCheck(None, [Issue("yaml", f"The YAML isn't valid{where}: {problem}.")])
    if data is None or (isinstance(data, str) and not data.strip()):
        return TargetCheck(None, [Issue("yaml", "The YAML is empty. Start with `target:` and `columns:`.")])
    if not isinstance(data, dict):
        return TargetCheck(
            None,
            [
                Issue(
                    "yaml",
                    "The YAML should be a set of fields (`target:`, `columns:`), not a list or a value.",
                )
            ],
        )
    rows = data.get("columns")
    try:
        model = load_target_model(text)
    except ValidationError as e:
        return TargetCheck(None, [_explain(err, rows) for err in e.errors()])
    except ValueError as e:  # duplicate column names
        msg = str(e)
        if "unique" in msg:
            names = [str(c.get("name", "")).lower() for c in rows or [] if isinstance(c, dict)]
            dup = sorted({n for n in names if names.count(n) > 1})
            msg = f"Two columns have the same name ({', '.join(dup)}). Each column needs its own name."
        return TargetCheck(None, [Issue("columns", msg)])
    check = TargetCheck(model)
    if not model.business_keys:
        check.warnings.append(
            Issue(
                "columns",
                "No column is marked as a business key. Without one Gaia can't tell when two source rows are the "
                "same record, so duplicates can't be removed. Tick business key on the column that identifies a "
                "row (for example customer_id).",
            )
        )
    return check


def _explain(err: Any, rows: Any) -> Issue:
    loc = tuple(err.get("loc") or ())
    kind = str(err.get("type") or "")
    raw = str(err.get("msg") or "")
    if not loc:
        return Issue("yaml", f"The target model isn't valid: {raw}.")
    top = loc[0]
    if top == "target":
        if kind == "missing":
            return Issue("target", "Give the target table a name.")
        if kind.startswith("string"):
            return Issue("target", "The target name should be text, for example `customer`.")
        return Issue(
            "target",
            "The target name can only use letters, numbers and underscores, and can't start with a number "
            "(for example `customer_profile`).",
        )
    if top == "columns":
        if len(loc) == 1:
            if kind in ("missing", "too_short"):
                return Issue("columns", "Add at least one column to the target table.")
            return Issue("columns", "`columns` should be a list of columns, each with at least a name.")
        n = int(loc[1]) + 1 if isinstance(loc[1], int) else 0
        name = ""
        if (
            isinstance(rows, list)
            and isinstance(loc[1], int)
            and loc[1] < len(rows)
            and isinstance(rows[loc[1]], dict)
        ):
            name = str(rows[loc[1]].get("name") or "")
        label = f"Column {n}" + (f" ({name})" if name else "")
        what = loc[2] if len(loc) > 2 else ""
        if what == "name":
            if kind == "missing":
                return Issue(f"column:{n}", f"{label} needs a name.")
            return Issue(
                f"column:{n}",
                f"{label}: a column name can only use letters, numbers and underscores, and can't start with a "
                "number (for example `first_name`).",
            )
        if what == "type":
            return Issue(
                f"column:{n}",
                f"{label}: the type should be one of {', '.join(ALLOWED_TYPES)}. Decimal can take a size, like "
                "decimal(18,2).",
            )
        if what in ("required", "business_key"):
            return Issue(f"column:{n}", f"{label}: {what.replace('_', ' ')} should be true or false.")
        if not what:
            return Issue(
                f"column:{n}", f"{label} should be a set of fields, like `{{ name: email, type: string }}`."
            )
        return Issue(f"column:{n}", f"{label}: {what} isn't valid ({raw}).")
    if top == "description":
        return Issue("target", "The description should be text.")
    return Issue("yaml", f"`{top}` isn't valid: {raw}.")


def _truthy(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1", "y")
    return bool(v) and v == v  # NaN from an empty grid cell is not true
