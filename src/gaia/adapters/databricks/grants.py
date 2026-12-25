"""The grant script an admin reviews and runs (spec 13.1). GAIA never runs grants outside its own schema.

``governed_mode`` adds the REVOKE statements that leave GAIA's service principal as the only writer of
comments on in-scope schemas: built from ``SHOW GRANTS`` output when it is given, else as a template.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from gaia.adapters.databricks.sql import quote_name
from gaia.domain.config import GaiaConfig

# Privileges that let someone change comments or tags on a table in a schema.
WRITE_PRIVILEGES = ("MODIFY", "ALL PRIVILEGES", "MANAGE")


_OUR_NOTES = re.compile(r"(?:, | ?\()(?:DECISIONS )?(?:D-\d+|spec \d+(?:\.\d+)*)(?=\)|$)\)?", re.M)


def plain(script: str) -> str:
    """The script without references to Gaia's own design notes, which a customer's admin doesn't have."""
    return "\n".join(
        _OUR_NOTES.sub(lambda m: ")" if m[0].startswith(",") else "", x) if x.lstrip().startswith("--") else x
        for x in script.split("\n")
    )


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
    quarantine: Iterable[Any] | None = None,
    state_grants: Iterable[tuple[str, str]] | None = None,
    include_volume: bool = True,
) -> str:
    """``quarantine``: ``QuarantineTable``s (section 8). ``state_grants``: ``SHOW GRANTS ON SCHEMA`` of GAIA's
    schema as (principal, privilege), for section 1c's revokes (``gaia grants --inspect``).
    ``include_volume=False`` leaves out the grants on the archive volume, which only work once
    gaia-core-setup has created it (the installer runs them after setup: ``archive_volume_grants``)."""
    sp = _principal(principal)
    state_cat, state_schema = cfg.state.catalog, cfg.state.schema_
    catalogs, schemas = scope_targets(cfg)
    lines = [
        f"-- GAIA grants for {principal}, who its jobs run as. Review, then run as a metastore or catalog admin.",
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
    lines += ["", *audit_schema_grants(cfg, principal, app_principal, include_volume=include_volume)]
    lines += ["", *phi_store_section(cfg, principal, app_principal, state_grants)]
    lines += ["", *auditor_section(cfg)]
    lines += [
        "",
        "-- 2. In-scope data: read for profiling and validation; MODIFY to set column comments and, for",
        "--    approved table descriptions, the table comment (COMMENT ON TABLE needs MODIFY or ownership)",
    ]
    if cfg.keys.write_to_catalog:
        lines += [
            "--    Declaring approved primary keys and relationships needs more than MODIFY: Gaia's jobs must own",
            "--    the table or have MANAGE on it. MANAGE also lets them grant access and drop the table, so it is",
            "--    left commented out. Uncomment it, or run Gaia's jobs as the tables' owner; without either, an",
            "--    approved key stays in Gaia with the reason. Turn this off in Settings, Review and publishing.",
            *[f"-- GRANT MANAGE ON CATALOG {quote_name(cat)} TO {sp};" for cat in catalogs],
            *[f"-- GRANT MANAGE ON SCHEMA {quote_name(cat, sch)} TO {sp};" for cat, sch in schemas],
        ]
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
        "-- Optional, and left for you to run: Databricks' own table maintenance (predictive optimization) writes",
        "-- to GAIA's tables as a service principal of its own. The nightly audit check tells those writes from",
        "-- an unknown writer by Databricks' record of them, and reports them as problems while it can't read",
        "-- that record (DECISIONS D-200). Run this line if the system.storage schema is enabled:",
        f"-- GRANT USE SCHEMA, SELECT ON SCHEMA system.storage TO {sp};",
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
    for place in cfg.homes(cfg.mapping.target_schema):
        cat, sch = place.split(".")
        lines += [
            "",
            "-- 4. Mapping targets (written only after a person approves the generated code)",
            "-- GAIA never creates schemas itself: the admin running this script creates the target schema.",
            f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, APPLY TAG, CREATE TABLE, MODIFY, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
            "-- APPLY TAG: GAIA tags quarantine tables (PHI copies) after each pipeline update (D-126)",
        ]
    lines += pipeline_schema_grants(cfg, principal)
    for place in cfg.homes(cfg.semantics.metric_view_schema):
        cat, sch = place.split(".")
        lines += [
            "",
            "-- 5. Metric views for certified KPIs",
            f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE TABLE, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
    for place in cfg.homes(cfg.quality.corrected_schema):
        cat, sch = place.split(".")
        lines += [
            "",
            "-- 5b. Corrected tables: a view beside each table people approved corrections for (D-209).",
            "--     GAIA owns these views, so whoever may read this schema reads the corrected data even without",
            "--     access to the table itself. Row filters and column masks on the table still apply to them.",
            f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE TABLE, SELECT ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
        if app_principal:
            ap = _principal(app_principal)
            lines += [
                "-- the review app reads them to show each KPI before and after a switch to corrected data (D-218)",
                f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {ap};",
                f"GRANT USE SCHEMA, SELECT ON SCHEMA {quote_name(cat, sch)} TO {ap};",
            ]
    lines += [
        "",
        "-- 6. Not SQL: give the service principal CAN QUERY on the model serving endpoints",
        f"--    ({cfg.llm.chat_endpoint or '<chat endpoint>'}, {cfg.llm.embed_endpoint or '<embedding endpoint>'})",
        "--    and CAN USE on the SQL warehouse; the bundle gives the app CAN MANAGE RUN on GAIA's jobs.",
        "--    The app calls the models too (Settings → Models and budget → Test the connection, the goal box): give the app's service",
        "--    principal CAN QUERY on both endpoints as well (tools/install.py writes these commands for you).",
    ]
    if cfg.publish.governed_mode:
        lines += ["", *governed_mode_revokes(cfg, principal, current_grants)]
    lines += ["", *quarantine_section(cfg, quarantine)]
    lines += governance_section(cfg, principal)
    return plain("\n".join(lines) + "\n")


def _viewer_group(cfg: GaiaConfig) -> str:
    g = cfg.privacy.data_viewer_group
    return _principal(g) if g else "`<data viewer group>`"


def phi_store_section(
    cfg: GaiaConfig,
    principal: str,
    app_principal: str | None,
    state_grants: Iterable[tuple[str, str]] | None = None,
) -> list[str]:
    """Section 1c (D-126): GAIA's schema holds PHI (masked profiles, failing-row samples, code lists, access
    and export logs), so only GAIA's principals, the audit admins and the data viewer group read it."""
    state = quote_name(cfg.state.catalog, cfg.state.schema_)
    # the auditor group is never kept: it reads nothing in GAIA's schema directly (section 1d)
    keep = {p for p in (principal, app_principal, cfg.audit.admin_group, cfg.privacy.data_viewer_group) if p}
    out = [
        "-- 1c. GAIA's schema is a PHI store (D-126): masked profiles, failing-row samples, code lists, the access",
        "--     and export logs. Only GAIA's principals, the audit admin group and the data viewer group read it.",
    ]
    if not cfg.privacy.data_viewer_group:
        out.append("--     Set privacy.data_viewer_group to name the group that may read GAIA's PHI copies.")
    else:
        out.append(f"GRANT USE CATALOG ON CATALOG {quote_name(cfg.state.catalog)} TO {_viewer_group(cfg)};")
        out.append(f"GRANT USE SCHEMA, SELECT ON SCHEMA {state} TO {_viewer_group(cfg)};")
    grants = list(state_grants or [])
    if not grants:
        out += [
            f"-- Check with SHOW GRANTS ON SCHEMA {state}; and revoke SELECT from any other principal",
            "-- (Settings → Grants in the app can read the current grants and write those statements for you).",
        ]
        return out
    for who, privilege in sorted(set(grants)):
        if not who or who in keep:
            continue
        p = str(privilege).upper()
        if p in ("SELECT", "ALL PRIVILEGES", "MODIFY", "MANAGE"):
            out.append(f"REVOKE {p} ON SCHEMA {state} FROM {_principal(who)};")
    return out


def quarantine_section(cfg: GaiaConfig, tables: Iterable[Any] | None) -> list[str]:
    """Section 8 (D-126): quarantine tables copy whole failing rows; tag them and limit who reads them."""
    tables = list(tables or [])
    out = [
        "-- 8. Quarantine tables (PHI copies of failing rows). Unity Catalog grants only add access: anyone with",
        "--    SELECT on the pipeline's schema or catalog still reads these tables; no table-level grant can stop",
        "--    that. The GRANTs below give the data viewer group access; limiting everyone else means keeping the",
        "--    pipeline schema's readers to people cleared for PHI (D-126).",
    ]
    if not cfg.privacy.data_viewer_group:
        out.append("--    WARNING: privacy.data_viewer_group is not set; replace <data viewer group> below.")
    if not tables:
        out.append(
            "--    No quarantine tables listed: download the script from Settings → Grants in the app."
        )
        return out
    for t in tables:
        fq = quote_name(*str(t.fq_name).split("."))
        out += [
            f"-- {t.fq_name}: failing rows of {t.of}; kept {t.retention_days} days. Readers of "
            f"{'.'.join(str(t.fq_name).split('.')[:2])} also read it.",
            f"GRANT SELECT ON TABLE {fq} TO {_viewer_group(cfg)};",
            f"ALTER TABLE {fq} SET TAGS ('gaia_phi' = 'true');",
        ]
    return out


def pipeline_schema_grants(cfg: GaiaConfig, principal: str) -> list[str]:
    """Section 4b: the schemas Pipelines publishes to (dev and prod). Lakeflow pipelines need CREATE TABLE
    (streaming tables) and CREATE MATERIALIZED VIEW on the target schema; APPLY TAG for quarantine tables."""
    p = cfg.pipelines
    # A blank dev schema means the mapping target's name with _dev, whatever prod is.
    # Modules are turned on in the app, so the app passes the installed ones in cfg.modules (D-155).
    on = p.dev_schema or p.prod_schema or "pipelines" in cfg.modules
    built = cfg.homes(cfg.mapping.target_schema) or [""]
    dev = [cfg.pipeline_dev_schema(b) for b in built] if on else []
    # files land where mappings read
    landing = (p.dev_schema or cfg.mapping.target_schema) if on and p.file_drops else ""
    schemas = list(dict.fromkeys(s for s in (*dev, landing, *cfg.prod_schemas()) if s))
    if not schemas:
        return []
    sp = _principal(principal)
    out = [
        "",
        "-- 4b. Pipeline schemas (dev and prod): Lakeflow pipelines publish tables and materialized views here",
    ]
    for s in schemas:
        cat, sch = s.split(".", 1)
        out += [
            f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE TABLE, CREATE MATERIALIZED VIEW, MODIFY, SELECT, APPLY TAG ON SCHEMA "
            f"{quote_name(cat, sch)} TO {sp};",
        ]
    return out


def governance_section(cfg: GaiaConfig, principal: str) -> list[str]:
    """Section 9 (D-170): only when the Governance module is on. MANAGE lets GAIA's jobs change who may see
    the in-scope tables; Core only suggests it, commented out, for declaring keys (D-166)."""
    if "governance" not in cfg.modules:
        return []
    sp = _principal(principal)
    out = [
        "",
        "-- 9. Governance module: masks, row filters, table access and owners.",
        "--    MANAGE is strong: whoever holds it can give anyone access to these tables. Gaia's jobs use it only",
        "--    for changes that someone with the security role approved. To take it back, turn the module off and",
        "--    run the same lines as REVOKE ... FROM. Masks and filters already in place keep working.",
    ]
    if not cfg.governance.policy_schema:
        out.append(
            "--    Set governance.policy_schema (Settings → Modules → Governance), then download this script again."
        )
    for home in cfg.homes(cfg.governance.policy_schema):
        cat, sch = home.split(".")
        out += [
            "--    Mask and filter functions. Don't drop this schema: tables that use its functions become unreadable.",
            f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)};",
            f"GRANT USE CATALOG ON CATALOG {quote_name(cat)} TO {sp};",
            f"GRANT USE SCHEMA, CREATE FUNCTION, EXECUTE ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        ]
        out += _pipeline_mask_grants(cfg, principal, (cat, sch))
    tags = cfg.governance.protect_with == "policy_tags"
    catalogs, schemas = scope_targets(cfg)
    targets = [f"CATALOG {quote_name(c)}" for c in catalogs] + [f"SCHEMA {quote_name(*s)}" for s in schemas]
    out += [f"GRANT MANAGE{', APPLY TAG' if tags else ''} ON {t} TO {sp};" for t in targets]
    if tags:
        out.append(
            f"-- If {cfg.governance.policy_tag_key or 'your policy tag'} is a governed tag, also give {principal} "
            "ASSIGN on it in Catalog Explorer."
        )
    return out


def _pipeline_mask_grants(cfg: GaiaConfig, principal: str, home: tuple[str, str]) -> list[str]:
    """Masks on the tables Gaia's pipelines build (D-230): the jobs change those tables, and whoever runs the
    pipelines uses the mask functions in their code."""
    p = cfg.pipelines
    if not ("pipelines" in cfg.modules or p.prod_schema):
        return []
    out = ["--    Masks on the tables Gaia's pipelines build."]
    dev, prods = cfg.pipeline_dev_schema(), cfg.prod_schemas()
    if (
        home[0].lower() != cfg.governance.policy_schema.split(".")[0].lower()
    ):  # another catalog's functions (D-264)
        dev = cfg.pipeline_dev_schema(f"{home[0]}.{cfg.mapping.target_schema.partition('.')[2]}")
        prods = [s for s in prods if s.split(".")[0].lower() == home[0].lower()]
    for s in dict.fromkeys(x for x in (dev, *prods) if x):
        out.append(f"GRANT MANAGE ON SCHEMA {quote_name(*s.split('.', 1))} TO {_principal(principal)};")
    for who in dict.fromkeys(x for x in (p.run_as_dev, p.run_as_prod) if x and x != principal):
        out += [
            f"GRANT USE CATALOG ON CATALOG {quote_name(home[0])} TO {_principal(who)};",
            f"GRANT USE SCHEMA, EXECUTE ON SCHEMA {quote_name(*home)} TO {_principal(who)};",
        ]
    return out


def archive_volume_grants(cfg: GaiaConfig, principal: str, app_principal: str | None = None) -> list[str]:
    """The archive volume grants alone (D-151): they need the volume, which gaia-core-setup creates."""
    return [ln for ln in _archive_volume(cfg, principal, app_principal=app_principal) if " ON VOLUME " in ln]


def _archive_volume(
    cfg: GaiaConfig, principal: str, include_volume: bool = True, *, app_principal: str | None = None
) -> list[str]:
    """The daily archive's volume (D-151): the job principal writes it, the audit admins read it, and the app
    reads it to check archive files (Audit → Integrity, D-155)."""
    a = cfg.audit
    if a.archive_path.strip():
        return [
            f"-- Daily archive (D-151): written to {a.archive_path}; give {principal} write access there."
        ]
    cat, sch = a.audit_schema.split(".") if a.audit_schema else (cfg.state.catalog, cfg.state.schema_)
    vol = quote_name(cat, sch, "gaia_archive")
    sp = _principal(principal)
    out = [
        f"-- Daily archive (D-151): gaia-core-setup creates the volume {cat}.{sch}.gaia_archive; the archive job",
        "-- writes JSONL files and manifests there. Run the two volume grants after setup has created it.",
        f"GRANT CREATE VOLUME ON SCHEMA {quote_name(cat, sch)} TO {sp};",
        f"GRANT READ VOLUME, WRITE VOLUME ON VOLUME {vol} TO {sp};",
    ]
    if a.admin_group:
        out.append(f"GRANT READ VOLUME ON VOLUME {vol} TO {_principal(a.admin_group)};")
    if app_principal:
        out.append(f"GRANT READ VOLUME ON VOLUME {vol} TO {_principal(app_principal)};")
    if not include_volume:
        out = [ln for ln in out if " ON VOLUME " not in ln]
        out.append("-- (the volume grants come after gaia-core-setup: grants-2-after-setup.sql)")
    return out


def auditor_section(cfg: GaiaConfig) -> list[str]:
    """Section 1d (D-144): auditors get no direct table access. Raw evidence rows carry values (before/after
    of rules and code lists, drift values), which the app and the evidence pack redact; and an auditor's own
    login couldn't write the export log the CLI requires. Auditors use the app, whose principal reads and logs."""
    a = cfg.audit
    out = [
        "-- 1d. Auditors (D-144) work in the app (Audit screen, downloads, evidence packs): the app's principal",
        "--     reads the evidence tables, withholds values and writes the access and export log rows. They get no",
        "--     SELECT here: raw evidence rows hold values. `gaia audit export` / `gaia audit pack` against a",
        "--     workspace are run by an audit admin (or the job principal), not under an auditor's login.",
    ]
    if not a.auditor_group:
        return out
    grp = _principal(a.auditor_group)
    home = (cfg.state.catalog, cfg.state.schema_)
    audit = tuple(a.audit_schema.split(".")) if a.audit_schema else home
    out.append(f"--     Remove any earlier direct read by {a.auditor_group}:")
    for cat, sch in sorted({home, audit}):
        out.append(f"REVOKE SELECT ON SCHEMA {quote_name(cat, sch)} FROM {grp};")
    return out


def audit_schema_grants(
    cfg: GaiaConfig, principal: str, app_principal: str | None, *, include_volume: bool = True
) -> list[str]:
    """Section 1b (D-105): GAIA adds and reads audit rows but can't change, delete or unprotect them."""
    a = cfg.audit
    if not a.audit_schema:
        return [
            "-- 1b. Audit tables are in GAIA's schema. For segregation of duties set audit.audit_schema and",
            "--     audit.admin_group (D-105).",
            *_archive_volume(cfg, principal, include_volume, app_principal=app_principal),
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
        *_archive_volume(cfg, principal, include_volume, app_principal=app_principal),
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
    return "\n".join([*head, lines[start].replace("-- 2.", "--   "), *lines[start + 1 : end]]) + "\n"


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


def inspect_grants(
    runner: Any, cfg: GaiaConfig
) -> tuple[dict[str, list[tuple[str, str]]], list[tuple[str, str]]]:
    """SHOW GRANTS on each in-scope catalog and schema and on GAIA's schema: (current grants, state grants).
    Raises if any SHOW GRANTS fails; callers never build REVOKEs from partial data."""

    def pairs(rows: Iterable[Any]) -> list[tuple[str, str]]:
        return [
            (str(r.get("Principal") or r.get("principal")), str(r.get("ActionType") or r.get("action_type")))
            for r in rows
        ]

    catalogs, schemas = scope_targets(cfg)
    current: dict[str, list[tuple[str, str]]] = {}
    for cat in catalogs:
        current[f"{cat}.*"] = pairs(runner.query(f"SHOW GRANTS ON CATALOG {quote_name(cat)}"))
    for cat, sch in schemas:
        current[f"{cat}.{sch}"] = pairs(runner.query(f"SHOW GRANTS ON SCHEMA {quote_name(cat, sch)}"))
    state = pairs(runner.query(f"SHOW GRANTS ON SCHEMA {quote_name(cfg.state.catalog, cfg.state.schema_)}"))
    return current, state
