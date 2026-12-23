"""What a person tells Gaia about a system to connect (D-208). Names only: there is no field for a login, and
text that looks like one is refused, because all of this is stored, shown and written into files."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_SECRETS = [
    re.compile(
        r"\b(pass(word|wd|phrase)?|pwd|secret|client[_ -]?secret|api[_ -]?key|access[_ -]?key|account[_ -]?key"
        r"|access[_ -]?token|auth[_ -]?token|token|sig)\s*[=:]\s*\S+",
        re.I,
    ),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),  # user:password@host
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/-]{12,}", re.I),
    re.compile(r"\b(dapi[0-9a-f]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[a-z]-[\w-]{10,}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\."),  # a JWT
]
NO_SECRETS = (
    "That looks like a login. Gaia never takes passwords, keys or tokens: they go into the connection in "
    "Databricks. Take it out and try again."
)

Keep = Literal["latest", "history", "add"]


def has_secret(text: str) -> bool:
    return any(p.search(text or "") for p in _SECRETS)


class SourceTable(BaseModel):
    """One table, object or report to copy. ``table`` empty means every table in ``schema``."""

    model_config = {"populate_by_name": True, "str_strip_whitespace": True}

    database: str = ""  # the database, Oracle service or foreign catalog
    schema_: str = Field(default="", alias="schema")
    table: str = ""  # or the report's address
    lands_as: str = ""
    keys: list[str] = Field(default_factory=list)
    changed_by: str = ""  # one column that only grows: a changed-at time, or an id for rows that never change
    keep: Keep = "latest"  # latest: one row per key; history: every version; add: only ever add rows
    deleted_when: str = ""  # SQL condition that marks a row as deleted in the source

    @field_validator("keys", mode="before")
    @classmethod
    def _keys(cls, v: Any) -> Any:
        return [x.strip() for x in v.split(",") if x.strip()] if isinstance(v, str) else v


class SystemRequest(BaseModel):
    model_config = {"str_strip_whitespace": True}

    name: str = Field(min_length=1, max_length=60)
    system: str = ""  # in the person's words
    connector: str = ""  # an id from connectors.yaml, "team", or empty: Gaia goes by ``system``
    connection: str = ""  # the Unity Catalog connection that holds the login
    lands_in: str = ""  # catalog.schema
    method: Literal["schedule", "change_log"] = "schedule"  # databases only
    tables: list[SourceTable] = Field(default_factory=list)
    schedule: str = "0 0 5 * * ?"
    timezone: str = "UTC"
    jar_path: str = ""  # NetSuite's driver in a volume
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def _no_logins(self) -> SystemRequest:
        texts = [self.name, self.system, self.connection, self.lands_in, self.jar_path, self.note]
        for t in self.tables:
            texts += [t.database, t.schema_, t.table, t.lands_as, t.changed_by, t.deleted_when, *t.keys]
        if any(has_secret(x) for x in texts):
            raise ValueError(NO_SECRETS)
        return self


class IngestRef(BaseModel):
    """What Gaia created in Databricks for one system."""

    system_id: str
    pipelines: dict[str, str] = Field(default_factory=dict)  # name -> pipeline id
    job_id: str | None = None
    code_hash: str = ""
