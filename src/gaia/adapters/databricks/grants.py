"""The grant script an admin reviews and runs (spec 13.1). GAIA never runs grants outside its own schema.

``governed_mode`` adds the REVOKE statements that leave GAIA's service principal as the only writer of
comments on in-scope schemas: built from ``SHOW GRANTS`` output when it is given, else as a template.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from gaia.adapters.databricks.sql import quote_name
from gaia.domain.config import GaiaConfig

# Privileges that let someone change comments or tags on a table in a schema.
WRITE_PRIVILEGES = ("MODIFY", "ALL PRIVILEGES", "MANAGE")


def _principal(p: str) -> str:
    if "`" in p:
        raise ValueError(f"bad principal {p!r}")
    return f"`{p}`"


def scope_targets(cfg: GaiaConfig) -> tuple[list[str], list[tuple[str, str]]]:
    """Catalogs read whole (``cat.*``) and schemas (``cat.schema.*``) the scope includes."""
    catalogs: list[str] = []
    schemas: list[tuple[str, str]] = []
    for pattern in cfg.scope.include:
        parts = pattern.split(".")
        if not parts or any(ch in parts[0] for ch in "*?["):
            raise ValueError(f"scope pattern {pattern!r} needs a fixed catalog for grants")
        if len(parts) >= 2 and not any(ch in parts[1] for ch in "*?["):
            if (parts[0], parts[1]) not in schemas:
                schemas.append((parts[0], parts[1]))
        elif parts[0] not in catalogs:
            catalogs.append(parts[0])
    return catalogs, schemas


def grant_script(
    cfg: GaiaConfig,
    principal: str,
    *,
    app_principal: str | None = None,
    current_grants: Mapping[str, Iterable[tuple[str, str]]] | None = None,
) -> str:
    sp = _principal(principal)
    state_cat, state_schema = cfg.state.catalog, cfg.state.schema_
    catalogs, schemas = scope_targets(cfg)
    lines = [
        f"-- GAIA grants for service principal {principal}. Review, then run as a metastore or catalog admin.",
        "-- GAIA does not run these itself (spec 13.1).",
        "",
        "-- 0. Jobs as a service principal (bundle target customer_sp, D-113)",
        "--    Run this script with --principal <the service principal's application id>, then deploy every",
        "--    bundle with -t customer_sp --var job_principal=<the same id>. The deploying user needs the Service",
        "--    Principal User role on it. Give it CAN QUERY on the serving endpoints and CAN USE on the warehouse",
        "--    (section 6). On an existing install, hand GAIA's tables to it (ALTER TABLE ... OWNER TO, or GRANT",
        "--    MANAGE) because setup runs ALTER TABLE. Section 3's system.access grant also lets the nightly",
        "--    check cross-check runs and writes with system.access.audit (D-117). Moving an existing install:",
        "--    retire the customer deployment first (RUNBOOK), or every job runs twice. Deploy core with",
        "--    --var app_principal=<the app's application id> so the check knows the app's writes are GAIA's.",
        "",
        "-- 1. GAIA's own schema",
        f"GRANT USE CATALOG ON CATALOG {quote_name(state_cat)} TO {sp};",
        f"CREATE SCHEMA IF NOT EXISTS {quote_name(state_cat, state_schema)};",
        f"GRANT ALL PRIVILEGES ON SCHEMA {quote_name(state_cat, state_schema)} TO {sp};",
    ]
    if app_principal:
        ap = _principal(app_principal)
        lines += [
            "-- the review app reads and writes GAIA's tables (it never writes customer objects)",
            f"GRANT USE CATALOG ON CATALOG {quote_name(state_cat)} TO {ap};",
            f"GRANT USE SCHEMA, SELECT, MODIFY ON SCHEMA {quote_name(state_cat, state_schema)} TO {ap};",
        ]
    lines += ["", *audit_schema_grants(cfg, principal, app_principal)]
    lines += ["", "-- 2. In-scope data: read for profiling and validation; MODIFY to set comments"]
    tag = ", APPLY TAG" if cfg.publish.write_tags else ""
    for cat in catalogs:
        lines += [
            f"GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT MODIFY{tag} ON CATALOG {quote_name(cat)} TO {sp};",
        ]
    for cat, sch in schemas:
        lines += [
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
            f"GRANT MODIFY{tag} ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
    if app_principal:
        ap = _principal(app_principal)
        lines.append("-- the review app reads in-scope data (read only) for masked samples and dry runs")
        for cat in catalogs:
            lines.append(f"GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG {quote_name(cat)} TO {ap};")
        for cat, sch in schemas:
            lines += [
                f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {ap};",
                f"GRANT USE SCHEMA, SELECT ON SCHEMA {quote_name(cat, sch)} TO {ap};",
            ]
    lines += [
        "-- Views: comments on a view need its ownership; transfer it only if you want GAIA to comment views.",
        "",
        "-- 3. System tables (lineage, query history, audit; system.access.audit for the platform cross-check).",
        "--    System schemas must be enabled.",
        f"GRANT USE CATALOG ON CATALOG system TO {sp};",
        f"GRANT USE SCHEMA, SELECT ON SCHEMA system.access TO {sp};",
        f"GRANT USE SCHEMA, SELECT ON SCHEMA system.query TO {sp};",
    ]
    if app_principal:
        lines += [
            "-- the review app shows lineage on the asset page",
            f"GRANT USE CATALOG ON CATALOG system TO {_principal(app_principal)};",
            f"GRANT USE SCHEMA, SELECT ON SCHEMA system.access TO {_principal(app_principal)};",
        ]
    lines += [
        "-- system.query.history shows statement text as <REDACTED> unless the reader is an account admin or",
        "-- in the account group databricks_pii_access. Add the service principal to that group in the account",
        "-- console if GAIA should learn from query history (DECISIONS D-041).",
    ]
    if cfg.mapping.target_schema:
        cat, sch = cfg.mapping.target_schema.split(".")
        lines += [
            "",
            "-- 4. Mapping targets (written only after a person approves the generated code)",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE TABLE, MODIFY, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
    if cfg.semantics.metric_view_schema:
        cat, sch = cfg.semantics.metric_view_schema.split(".")
        lines += [
            "",
            "-- 5. Metric views for certified KPIs",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE TABLE, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
    lines += [
        "",
        "-- 6. Not SQL: give the service principal CAN QUERY on the model serving endpoints",
        f"--    ({cfg.llm.chat_endpoint or '<chat endpoint>'}, {cfg.llm.embed_endpoint or '<embedding endpoint>'})",
        "--    and CAN USE on the SQL warehouse; the bundle gives the app CAN MANAGE RUN on GAIA's jobs.",
    ]
    if cfg.publish.governed_mode:
        lines += ["", *governed_mode_revokes(cfg, principal, current_grants)]
    return "\n".join(lines) + "\n"


def audit_schema_grants(cfg: GaiaConfig, principal: str, app_principal: str | None) -> list[str]:
    """Section 1b (D-105): GAIA adds and reads audit rows but can't change, delete or unprotect them."""
    a = cfg.audit
    if not a.audit_schema:
        return [
            "-- 1b. Audit tables are in GAIA's schema. For segregation of duties set audit.audit_schema and",
            "--     audit.admin_group (D-105).",
        ]
    cat, sch = a.audit_schema.split(".")
    owner = _principal(a.admin_group)
    sp = _principal(principal)
    lines = [
        f"-- 1b. Audit evidence (D-105). Owned by {a.admin_group}; GAIA adds rows and reads them, never changes",
        "--     or deletes them.",
        f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
        f"ALTER SCHEMA {quote_name(cat, sch)} OWNER TO {owner};",
        f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
        "-- CREATE TABLE: setup creates the audit tables and a purge writes its archives here",
        f"GRANT USE SCHEMA, CREATE TABLE, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        "-- INSERT on its own: where the workspace rejects it, the grants above still apply",
        f"GRANT INSERT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
    ]
    if app_principal:
        ap = _principal(app_principal)
        lines += [
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {ap};",
            f"GRANT USE SCHEMA, SELECT ON SCHEMA {quote_name(cat, sch)} TO {ap};",
            f"GRANT INSERT ON SCHEMA {quote_name(cat, sch)} TO {ap};",
        ]
    lines += [
        "-- No MODIFY here: MODIFY would let GAIA change rows or turn off delta.appendOnly. If the workspace rejects",
        "-- INSERT (a newer, fine-grained privilege), grant MODIFY instead and treat appendOnly as a guard rail only.",
        f"-- gaia-core-setup hands each audit table to {a.admin_group} after creating it.",
    ]
    return lines


def scope_grant_script(
    cfg: GaiaConfig, principal: str, patterns: list[str], *, app_principal: str | None = None
) -> str:
    """Only the in-scope data grants for ``patterns`` (e.g. a catalog or schema just added to scope)."""
    part = cfg.model_copy(update={"scope": cfg.scope.model_copy(update={"include": patterns})})
    lines = grant_script(part, principal, app_principal=app_principal).splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("-- 2."))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("-- Views:"))
    head = [f"-- Grants for the new scope ({', '.join(patterns)}). Review, then run as a catalog admin."]
    return "\n".join(head + lines[start + 1 : end]) + "\n"


def governed_mode_revokes(
    cfg: GaiaConfig, principal: str, current_grants: Mapping[str, Iterable[tuple[str, str]]] | None
) -> list[str]:
    """Governed mode: GAIA's principal is the only one who can change comments on in-scope schemas.

    ``current_grants`` maps ``catalog.schema`` to ``(principal, privilege)`` pairs from ``SHOW GRANTS``."""
    catalogs, schemas = scope_targets(cfg)
    out = [
        "-- 7. Governed mode: only GAIA changes comments on in-scope schemas. Owners keep ownership, so check",
        "--    these against your operating model before running them.",
    ]
    targets = [f"{c}.{s}" for c, s in schemas] + [f"{c}.*" for c in catalogs]
    for target in targets:
        grants = list((current_grants or {}).get(target, []))
        if not grants:
            name = target.replace(".*", "")
            kind = "CATALOG" if target.endswith(".*") else "SCHEMA"
            parts = name.split(".")
            out += [
                f"-- SHOW GRANTS ON {kind} {quote_name(*parts)};  then, for each other principal with MODIFY:",
                f"-- REVOKE MODIFY ON {kind} {quote_name(*parts)} FROM `<principal>`;",
            ]
            continue
        for who, privilege in sorted(set(grants)):
            if who == principal or privilege.upper() not in WRITE_PRIVILEGES:
                continue
            cat, sch = target.split(".")
            kind, name = ("CATALOG", quote_name(cat)) if sch == "*" else ("SCHEMA", quote_name(cat, sch))
            out.append(f"REVOKE {privilege.upper()} ON {kind} {name} FROM {_principal(who)};")
    return out
