"""The install answers (one file, flags or prompts) and what they become: gaia.yaml and bundle variables.

No answer holds a secret: unknown keys are refused and anything that looks like a token is rejected.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from gaia.domain.config import GaiaConfig
from gaia.install import MODULES

_IDENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
_TOKEN = re.compile(r"dapi[0-9a-f]{32}")
_SECRET_KEYS = {"token", "password", "secret", "client_secret", "pat", "access_token"}


class AnswersError(ValueError):
    pass


def _two_part(v: str, what: str) -> str:
    v = (v or "").strip()
    if not v:
        return v
    parts = v.split(".")
    if len(parts) != 2 or not all(_IDENT.match(p) for p in parts):
        raise ValueError(f"{what} must be catalog.schema, got {v!r}")
    return v


def _group(v: str) -> str:
    v = (v or "").strip()
    if "`" in v:
        raise ValueError(f"no backticks in a group or principal name: {v!r}")
    return v


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class WorkspaceA(_Strict):
    host: str = ""
    profile: str = ""

    @field_validator("host")
    @classmethod
    def _https(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not v.lower().startswith("https://"):
            raise ValueError("workspace.host must start with https://")
        return v


class StateA(_Strict):
    catalog: str = ""
    schema_: str = Field(default="gaia", alias="schema")

    @field_validator("catalog", "schema_")
    @classmethod
    def _ident(cls, v: str) -> str:
        v = v.strip()
        if v and not _IDENT.match(v):
            raise ValueError(f"not a valid catalog or schema name: {v!r}")
        return v


class ScopeA(_Strict):
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)

    @field_validator("include")
    @classmethod
    def _fixed_catalog(cls, v: list[str]) -> list[str]:
        for p in v:
            first = p.split(".")[0]
            if not first or any(ch in first for ch in "*?[`"):
                raise ValueError(f"scope pattern {p!r} needs a fixed catalog (e.g. sales.* or sales.crm.*)")
        return v


class ModelsA(_Strict):
    chat_endpoint: str = ""
    embed_endpoint: str = ""


class JobsA(_Strict):
    run_as: Literal["service_principal", "installer", ""] = ""
    service_principal: str = ""


class AuditA(_Strict):
    schema_: str = Field(default="", alias="schema")
    admin_group: str = ""
    auditor_group: str = ""
    legal_hold: bool = False

    @field_validator("schema_")
    @classmethod
    def _s(cls, v: str) -> str:
        return _two_part(v, "audit.schema")

    @field_validator("admin_group", "auditor_group")
    @classmethod
    def _g(cls, v: str) -> str:
        return _group(v)


class PrivacyA(_Strict):
    phi_store_acknowledged: bool = False
    data_viewer_group: str = ""
    allow_masking_off: bool = True

    @field_validator("data_viewer_group")
    @classmethod
    def _g(cls, v: str) -> str:
        return _group(v)


class QueryHistoryA(_Strict):
    pii_access: bool = False


class MappingA(_Strict):
    target_schema: str = ""

    @field_validator("target_schema")
    @classmethod
    def _s(cls, v: str) -> str:
        return _two_part(v, "mapping.target_schema")


class SemanticsA(_Strict):
    metric_view_schema: str = ""

    @field_validator("metric_view_schema")
    @classmethod
    def _s(cls, v: str) -> str:
        return _two_part(v, "semantics.metric_view_schema")


class PipelinesA(_Strict):
    dev_schema: str = ""
    prod_schema: str = ""

    @field_validator("dev_schema", "prod_schema")
    @classmethod
    def _s(cls, v: str) -> str:
        return _two_part(v, "pipelines schema")


class GovernanceA(_Strict):
    policy_schema: str = ""
    security_group: str = ""

    @field_validator("policy_schema")
    @classmethod
    def _s(cls, v: str) -> str:
        return _two_part(v, "governance.policy_schema")

    @field_validator("security_group")
    @classmethod
    def _g(cls, v: str) -> str:
        return _group(v)


class InstallAnswers(_Strict):
    version: Literal[1] = 1
    workspace: WorkspaceA = Field(default_factory=WorkspaceA)
    warehouse_id: str = ""
    state: StateA = Field(default_factory=StateA)
    scope: ScopeA = Field(default_factory=ScopeA)
    admin_group: str = ""
    # Pre-enabled modules only: every module is deployed; an admin normally turns them on in the app (D-155).
    modules: list[str] = Field(default_factory=list)
    secret_scope: str = "gaia"  # created by the installer; the app writes secret values there (D-155)
    models: ModelsA = Field(default_factory=ModelsA)
    models_approved: bool = False
    jobs: JobsA = Field(default_factory=JobsA)
    audit: AuditA = Field(default_factory=AuditA)
    privacy: PrivacyA = Field(default_factory=PrivacyA)
    query_history: QueryHistoryA = Field(default_factory=QueryHistoryA)
    mapping: MappingA = Field(default_factory=MappingA)
    semantics: SemanticsA = Field(default_factory=SemanticsA)
    pipelines: PipelinesA = Field(default_factory=PipelinesA)
    governance: GovernanceA = Field(default_factory=GovernanceA)
    notify_email: str = ""

    @field_validator("warehouse_id")
    @classmethod
    def _wh(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^[A-Za-z0-9]+$", v):
            raise ValueError(f"warehouse_id looks wrong: {v!r}")
        return v

    @field_validator("admin_group")
    @classmethod
    def _g(cls, v: str) -> str:
        return _group(v)

    @field_validator("secret_scope")
    @classmethod
    def _scope(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^[A-Za-z0-9_.-]{1,128}$", v):
            raise ValueError(f"secret_scope must be a plain scope name, got {v!r}")
        return v

    @field_validator("notify_email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^[^@\s,]+@[^@\s,]+$", v):
            raise ValueError("notify_email takes one email address")
        return v

    @field_validator("modules")
    @classmethod
    def _mods(cls, v: list[str]) -> list[str]:
        bad = [m for m in v if m not in MODULES]
        if bad:
            raise ValueError(f"unknown modules {bad}; choose from {', '.join(MODULES)}")
        return [m for m in MODULES if m in v]  # install order

    @model_validator(mode="after")
    def _rules(self) -> InstallAnswers:
        if "pipelines" in self.modules and "mapping" not in self.modules:
            raise ValueError("Pipelines needs Mapping: add mapping to modules")
        if self.jobs.run_as == "service_principal" and not self.jobs.service_principal.strip():
            raise ValueError(
                "jobs.run_as service_principal needs jobs.service_principal (its application id)"
            )
        if self.jobs.run_as == "service_principal" and self.jobs.service_principal.strip() == EXAMPLE_ID:
            raise ValueError(
                "jobs.service_principal is still the example: put in the application id of the service principal that "
                "runs Gaia's jobs, or set jobs.run_as to installer"
            )
        if self.audit.schema_ and not self.audit.admin_group:
            raise ValueError("audit.schema needs audit.admin_group: the group that owns the audit tables")
        return self

    # -- derived ----------------------------------------------------------------------------------------
    @property
    def target(self) -> str:
        return "customer_sp" if self.jobs.run_as == "service_principal" else "customer"

    @property
    def state_fq(self) -> str:
        return f"{self.state.catalog}.{self.state.schema_}"

    def missing(self) -> list[tuple[str, str]]:
        """(path, question) for every answer the install can't go without."""
        out: list[tuple[str, str]] = []

        def need(cond: bool, path: str, q: str) -> None:
            if cond:
                out.append((path, q))

        need(not self.workspace.host, "workspace.host", "Workspace URL (https://...)")
        need(not self.warehouse_id, "warehouse_id", "SQL warehouse id for the app")
        need(not self.state.catalog, "state.catalog", "Catalog for GAIA's own tables (must exist)")
        # Scope, the first admin, who runs the jobs and the customer's two approvals are optional here: they
        # default (scope empty, admin = you, jobs run as you) and are set in the app's Get started steps (D-157).
        need(
            "mapping" in self.modules and not self.mapping.target_schema,
            "mapping.target_schema",
            "Mapping target schema (catalog.schema)",
        )
        need(
            "semantics" in self.modules and not self.semantics.metric_view_schema,
            "semantics.metric_view_schema",
            "Metric view schema for certified KPIs (catalog.schema)",
        )
        need(
            "pipelines" in self.modules and not self.pipelines.prod_schema,
            "pipelines.prod_schema",
            "Pipelines production schema (catalog.schema)",
        )
        need(
            "governance" in self.modules and not self.governance.policy_schema,
            "governance.policy_schema",
            "Schema for mask and row filter functions, not GAIA's own (catalog.schema)",
        )
        return out

    def sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.dump(), sort_keys=True).encode()).hexdigest()

    def dump(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True)


def reject_secrets(raw: Any, path: str = "") -> None:
    """Refuse token-like values or secret-named keys anywhere in the answers."""
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k).lower() in _SECRET_KEYS:
                raise AnswersError(f"{path}{k}: secrets never go in the answers file (use a secret scope)")
            reject_secrets(v, f"{path}{k}.")
    elif isinstance(raw, list):
        for v in raw:
            reject_secrets(v, path)
    elif isinstance(raw, str) and _TOKEN.search(raw):
        raise AnswersError(f"{path.rstrip('.')}: looks like an access token; never put tokens in the answers")


def deep_merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in top.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def set_path(raw: dict[str, Any], path: str, value: Any) -> None:
    *head, last = path.split(".")
    cur = raw
    for h in head:
        cur = cur.setdefault(h, {})
    cur[last] = value


def get_path(raw: dict[str, Any], path: str) -> Any:
    cur: Any = raw
    for h in path.split("."):
        if not isinstance(cur, dict) or h not in cur:
            return None
        cur = cur[h]
    return cur


def validate(raw: dict[str, Any]) -> InstallAnswers:
    reject_secrets(raw)
    try:
        return InstallAnswers.model_validate(raw)
    except ValidationError as e:
        msgs = []
        for err in e.errors():
            loc = ".".join(str(x) for x in err["loc"]) or "answers"
            msgs.append(f"{loc}: {err['msg'].removeprefix('Value error, ')}")
        raise AnswersError("; ".join(msgs)) from None


def load_file(path: Path) -> dict[str, Any]:
    path = Path(path).expanduser()
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except OSError as e:
        raise AnswersError(f"can't read {path}: {e.strerror or e}") from None
    except yaml.YAMLError as e:
        raise AnswersError(f"{path} is not valid YAML: {e}") from None
    if not isinstance(raw, dict):
        raise AnswersError(f"{path}: expected a mapping")
    return raw


JOBS_QUESTION = (
    "Application id of the service principal that runs Gaia's jobs (recommended; blank = the jobs run as you, with "
    "your own access)"
)
EXAMPLE_ID = "00000000-0000-0000-0000-000000000000"


def fill_missing(
    raw: dict[str, Any],
    ask: Callable[[str, str], str] | None,
    *,
    optional: bool = False,
    first: bool = False,
) -> dict[str, Any]:
    """Ask for each missing required answer (``ask`` None: leave them, the caller lists them)."""
    raw = dict(raw)
    if ask is None:
        return raw
    for _ in range(12):  # each answer can reveal another (modules → schemas)
        try:
            a = InstallAnswers.model_validate(raw)
        except ValidationError:
            return raw  # validation errors are reported by validate()
        todo = a.missing()
        if not todo:
            break
        path, q = todo[0]
        v = ask(q, "").strip()
        if path == "jobs.run_as":
            if v:
                set_path(raw, "jobs.run_as", "service_principal")
                set_path(raw, "jobs.service_principal", v)
            else:
                set_path(raw, "jobs.run_as", "installer")
        elif path in ("models_approved", "privacy.phi_store_acknowledged"):
            if v.lower() not in ("y", "yes"):
                raise AnswersError(f"{path} must be yes to install (spec 14.3, D-126)")
            set_path(raw, path, True)
        elif path == "scope.include":
            set_path(raw, path, [p.strip() for p in v.split(",") if p.strip()])
        elif v:
            set_path(raw, path, v)
        else:
            raise AnswersError(f"{path} is required")
    if first and not get_path(raw, "jobs.run_as"):
        v = ask(JOBS_QUESTION, "").strip()
        set_path(raw, "jobs.run_as", "service_principal" if v else "installer")
        if v:
            set_path(raw, "jobs.service_principal", v)
    if optional:
        for path, q in (
            ("audit.schema", "Separate audit schema (catalog.schema; blank = GAIA's own schema)"),
            ("audit.admin_group", "Audit admin group (owns the audit tables)"),
            ("audit.auditor_group", "Auditor group (blank = none)"),
            (
                "privacy.data_viewer_group",
                "Group cleared to read GAIA's copies of sensitive data (blank = set later)",
            ),
        ):
            if path == "audit.admin_group" and not get_path(raw, "audit.schema"):
                continue
            if get_path(raw, path) in (None, ""):
                v = ask(q, "").strip()
                if v:
                    set_path(raw, path, v)
    return raw


def require_complete(a: InstallAnswers) -> None:
    todo = a.missing()
    if todo:
        raise AnswersError("missing answers: " + ", ".join(p for p, _ in todo))


# -- gaia.yaml -------------------------------------------------------------------------------------------

HEADER = (
    "# Written by tools/install.py from the install answers; edit them and rerun, or change settings in the app.\n"
    "# The previous file is kept in the install's state folder (.gaia/install/...).\n"
)


def _answer_roles(a: InstallAnswers, first_admin: str = "") -> list[dict[str, str]]:
    """``first_admin``: who becomes admin when the answers name no admin group (the person installing)."""
    admin = a.admin_group or first_admin
    roles = [{"principal": admin, "role": "admin", "scope": "*"}] if admin else []
    if a.audit.auditor_group:
        roles.append({"principal": a.audit.auditor_group, "role": "auditor", "scope": "*"})
    if a.governance.security_group:
        roles.append({"principal": a.governance.security_group, "role": "security", "scope": "*"})
    return roles


def render_config(
    template: Path,
    a: InstallAnswers,
    *,
    src: str = "the install answers",
    base_text: str | None = None,
    notes: list[str] | None = None,
    prev: InstallAnswers | None = None,
    first_admin: str = "",
) -> tuple[GaiaConfig, str, str]:
    """(config, new gaia.yaml text, unified diff against the file at ``template``).

    ``base_text``: the committed template to render from (default: the file itself), so a release's new
    keys and defaults reach the config. Everything the answers don't set comes from it. When the current
    file holds a legal hold or ``allow_masking_off: false`` they are kept, and so are extra roles in a file
    the installer wrote (an upgrade never loosens them; ``notes`` says what was kept). Roles from ``prev`` (the answers the
    current file was written from) are not kept: changing the first admin in the answers replaces it."""
    old = template.read_text() if template.exists() else ""
    raw: dict[str, Any] = yaml.safe_load(base_text if base_text is not None else old) or {}
    cur: dict[str, Any] = {}
    with contextlib.suppress(yaml.YAMLError):
        cur = yaml.safe_load(old) or {}
    cur = cur if isinstance(cur, dict) else {}
    ours = old.startswith(
        HEADER[:30]
    )  # roles are kept only from a file the installer wrote (not the template's)
    notes = notes if notes is not None else []
    state = a.state_fq
    exclude = list(
        dict.fromkeys(
            [*a.scope.exclude, f"{state}.*", *([f"{a.audit.schema_}.*"] if a.audit.schema_ else [])]
        )
    )
    raw["state"] = {"catalog": a.state.catalog, "schema": a.state.schema_}
    raw["scope"] = {"include": list(a.scope.include), "exclude": exclude}
    raw.setdefault("context", {})["query_history_table"] = ""  # D-055: always empty on a real install
    llm = raw.setdefault("llm", {})
    llm["chat_endpoint"] = a.models.chat_endpoint
    llm["embed_endpoint"] = a.models.embed_endpoint
    # False until an admin approves in the app (D-157); a saved approval there wins over this file
    llm["models_approved"] = a.models_approved
    raw.setdefault("databricks", {})["warehouse_id"] = a.warehouse_id
    roles = _answer_roles(a, first_admin)
    known = {(r["principal"], r["role"]) for r in roles + (_answer_roles(prev, first_admin) if prev else [])}
    extra = [
        r
        for r in (cur.get("roles") or [] if ours else [])
        if isinstance(r, dict) and (r.get("principal"), r.get("role")) not in known
    ]
    if extra:
        notes.append(f"kept {len(extra)} role(s) added to gaia.yaml by hand")
    raw["roles"] = roles + extra
    hold = a.audit.legal_hold or (cur.get("audit") or {}).get("legal_hold") is True
    if hold and not a.audit.legal_hold:
        notes.append(
            "kept audit.legal_hold: true from the current gaia.yaml (to lift it, set it false there and in the answers)"
        )
    masking_off = (
        a.privacy.allow_masking_off and (cur.get("privacy") or {}).get("allow_masking_off") is not False
    )
    if a.privacy.allow_masking_off and not masking_off:
        notes.append("kept privacy.allow_masking_off: false from the current gaia.yaml")
    audit = raw.setdefault("audit", {})
    audit.update(
        audit_schema=a.audit.schema_,
        admin_group=a.audit.admin_group,
        auditor_group=a.audit.auditor_group,
        legal_hold=hold,
    )
    privacy = raw.setdefault("privacy", {})
    privacy.update(
        data_viewer_group=a.privacy.data_viewer_group,
        allow_masking_off=masking_off,
        phi_store_acknowledged=a.privacy.phi_store_acknowledged,
    )
    # Target schemas are written whenever given: modules are turned on later in the app (D-155).
    raw.setdefault("mapping", {})["target_schema"] = a.mapping.target_schema
    raw.setdefault("semantics", {})["metric_view_schema"] = a.semantics.metric_view_schema
    pipes = raw.setdefault("pipelines", {})
    pipes["dev_schema"] = a.pipelines.dev_schema
    pipes["prod_schema"] = a.pipelines.prod_schema
    raw.setdefault("governance", {})["policy_schema"] = a.governance.policy_schema
    raw["modules"] = list(a.modules)
    functions = (cur.get("sql") or {}).get("extra_functions") if isinstance(cur.get("sql"), dict) else None
    if functions:  # set by hand, and nothing in the answers replaces it (D-194)
        raw.setdefault("sql", {})["extra_functions"] = list(functions)
        notes.append(f"kept sql.extra_functions from the current gaia.yaml ({len(functions)} function(s))")
    try:
        cfg = GaiaConfig.model_validate(raw)
    except ValidationError as e:
        raise AnswersError(f"the resulting gaia.yaml is not valid: {e}") from None
    from gaia.adapters.databricks.grants import scope_targets

    try:
        scope_targets(cfg)
    except ValueError as e:
        raise AnswersError(str(e)) from None
    text = HEADER + yaml.safe_dump(raw, sort_keys=False, default_flow_style=False, width=110)
    diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            text.splitlines(keepends=True),
            "gaia.yaml (now)",
            "gaia.yaml (install)",
        )
    )
    return cfg, text, diff


def template_defaults(template: Path) -> dict[str, Any]:
    """Answer defaults from the current gaia.yaml (model endpoints)."""
    raw = yaml.safe_load(template.read_text()) or {}
    llm = raw.get("llm") or {}
    return {
        "models": {
            "chat_endpoint": llm.get("chat_endpoint", ""),
            "embed_endpoint": llm.get("embed_endpoint", ""),
        }
    }


# -- bundle variables ------------------------------------------------------------------------------------


def declared_vars(bundle_dir: Path) -> set[str]:
    raw = yaml.safe_load((bundle_dir / "databricks.yml").read_text()) or {}
    return set((raw.get("variables") or {}).keys())


def bundle_vars(bundle_dir: Path, values: dict[str, str | None]) -> list[str]:
    """``--var=k=v`` for the variables this bundle declares (an undeclared --var is an error); None is left out."""
    declared = declared_vars(bundle_dir)
    return [f"--var={k}={v}" for k, v in values.items() if v is not None and k in declared]
