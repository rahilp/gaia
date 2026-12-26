"""Heuristic "model" used by the fake backend when no canned response exists.

It behaves like a careful model would on the evidence in the context (aliases, lineage, known meanings,
name tokens, stats) and nothing else. It is not tuned to the golden files; real-model accuracy is
measured on Databricks in M1.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

ABBREV: dict[str, str] = {
    "mbr": "member",
    "sts": "status",
    "cd": "code",
    "jn": "join",
    "dt": "date",
    "eml": "email",
    "fst": "first",
    "lst": "last",
    "nm": "name",
    "hm": "home",
    "loc": "location",
    "no": "number",
    "num": "number",
    "nbr": "number",
    "cust": "customer",
    "addr": "address",
    "ln": "line",
    "cty": "city",
    "st": "state",
    "zip": "zip",
    "zip5": "zip code",
    "txn": "transaction",
    "id": "id",
    "shp": "ship",
    "inv": "invoice",
    "amt": "amount",
    "tax": "tax",
    "rfnd": "refund",
    "pmt": "payment",
    "typ": "type",
    "load": "load",
    "ts": "timestamp",
    "sku": "sku",
    "qty": "quantity",
    "unit": "unit",
    "prc": "price",
    "open": "open",
    "region": "region",
    "status": "status",
    "hdr": "header",
    "dtl": "detail",
    "mstr": "master",
    "ord": "order",
    "qty1": "quantity",
    "desc": "description",
    "flg": "flag",
    "ind": "indicator",
    "pct": "percent",
    "ph": "phone",
    "tel": "phone",
    "email": "email",
    "date": "date",
}
GENERIC = {"status", "code", "date", "type", "flag", "id", "number", "value", "indicator", "c", "o", "d"}
ENTITY = {"mbr": "member", "txn": "transaction", "cust": "customer", "loc": "location", "addr": "address"}
UPPER_WORDS = {"id": "ID", "sku": "SKU", "zip": "ZIP", "erp": "ERP", "crm": "CRM", "pos": "POS"}


def _tokens(name: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[_\s.]+", name.lower()):
        if not part:
            continue
        if part in ABBREV:
            out.append(part)
            continue
        m = re.match(r"^([a-z]+)(\d+)$", part)
        if m:
            out.extend([m.group(1), m.group(2)])
        else:
            out.append(part)
    return out


def _expand(tokens: list[str]) -> list[str]:
    words: list[str] = []
    for t in tokens:
        words.extend(ABBREV.get(t, t).split())
    return words


def _title(words: list[str]) -> str:
    return " ".join(UPPER_WORDS.get(w, w.capitalize()) for w in words)


def _humanize(identifier: str) -> str:
    return _title(re.split(r"[_\s]+", identifier.strip().lower()))


def _entity(table: str) -> str:
    name = table.split(".")[-1].lower()
    for tok in re.split(r"_", name):
        if tok in ENTITY:
            return ENTITY[tok]
    return name


def _semantic_type(col: dict[str, Any], words: list[str], table_entity: str) -> str:
    dtype = str(col.get("data_type", "")).lower()
    stats = col.get("stats", {})
    shares = stats.get("type_shares", {}) or {}
    w = set(words)
    if shares.get("email", 0) >= 0.9 or "email" in w:
        return "email"
    if dtype.startswith("timestamp") or "timestamp" in w:
        return "timestamp"
    if dtype == "date" or "date" in w:
        return "date"
    if "phone" in w:
        return "phone"
    if "line" in w and "number" in w:
        return "identifier"
    if "sku" in w:
        return "code"
    if w & {"id", "number"}:
        unique = float(stats.get("unique_ratio") or 0.0)
        return "identifier" if unique >= 0.98 else "foreign_key"
    numeric = dtype.startswith(("double", "float", "decimal", "int", "bigint", "smallint"))
    if numeric and w & {"amount", "price", "tax", "revenue", "cost"}:
        return "amount"
    if numeric and "quantity" in w:
        return "quantity"
    if w & {"name", "first", "last"}:
        return "name"
    if words and words[-1] in ("type", "status"):  # ADDR_TYPE is a code about an address, not an address
        return "code"
    if w & {"address", "city", "street", "zip"}:
        return "address"
    if w & {"code", "status", "type"}:
        return "code"
    if w & {"flag", "indicator"}:
        return "flag"
    distinct = int(stats.get("distinct_count") or 0)
    if dtype.startswith("string") and 0 < distinct <= 50:
        return "category"
    if numeric:
        return "quantity"
    return "free_text" if dtype.startswith("string") else "other"


def _pii(stype: str, words: list[str]) -> str:
    if stype in ("email", "phone", "address"):
        return "likely"
    if stype == "name" and set(words) & {"first", "last", "customer", "member"}:
        return "likely"
    if stype in ("identifier", "foreign_key") and "member" in words:
        return "possible"
    return "none"


_DESC = {
    "identifier": "Unique identifier of the {e} record.",
    "foreign_key": "Reference to the {n} that this {e} record belongs to.",
    "date": "Calendar date: {n_lower}.",
    "timestamp": "Date and time: {n_lower}.",
    "amount": "Money amount: {n_lower}, in US dollars.",
    "quantity": "Count: {n_lower}.",
    "code": "Coded value for {n_lower}.",
    "category": "Category: {n_lower}.",
    "name": "{n}.",
    "address": "{n} of the {e}'s address.",
    "email": "Email address of the {e}.",
}


# what a model would guess from the letters
_CODES = {
    "A": "Active",
    "C": "Cancelled",
    "F": "Frozen",
    "I": "Inactive",
    "P": "Pending",
    "R": "Retail",
    "W": "Wholesale",
}


def _stat_evidence(col: dict[str, Any], stype: str) -> str:
    stats = col.get("stats", {})
    if stype in ("date", "timestamp") and stats.get("min"):
        return f"values are {stype}s from {str(stats['min'])[:10]} to {str(stats.get('max'))[:10]}"
    if stype in ("identifier", "foreign_key"):
        return f"distinct ratio {float(stats.get('unique_ratio') or 0):.2f}"
    if stype in ("code", "category"):
        vals = [v["value"] for v in col.get("top_values", [])[:6]]
        return f"{stats.get('distinct_count')} distinct values" + (
            f": {', '.join(map(str, vals))}" if vals else ""
        )
    if stype == "email":
        return f"{float((stats.get('type_shares') or {}).get('email', 0)):.0%} of values look like emails"
    return f"type {col.get('data_type')}, {float(stats.get('null_pct') or 0):.1%} null"


def column_meanings(ctx: dict[str, Any]) -> dict[str, Any]:
    table = str(ctx.get("table", ""))
    ent = _entity(table)
    out = []
    for col in ctx.get("columns", []):
        name = col["name"]
        usage = col.get("query_usage", {}) or {}
        aliases: dict[str, int] = usage.get("aliases", {}) or {}
        lineage_from: list[str] = col.get("lineage_from", []) or []
        known: list[dict[str, Any]] = col.get("known_meanings", []) or []
        tokens = _tokens(name)
        words = _expand(tokens)
        evidence: list[str] = []
        alternatives: list[dict[str, Any]] = []
        question = None

        ranked = sorted(aliases.items(), key=lambda kv: (-kv[1], kv[0]))
        if known:
            k = known[0]
            bname, conf = k["business_name"], 0.9
            evidence.append(f"same meaning approved for {k['source']} ({k['relation']})")
            words = _expand(_tokens(bname.replace(" ", "_")))
        elif ranked and ranked[0][1] >= 2:
            alias, n = ranked[0]
            bname = _humanize(alias)
            conf = 0.92 if n >= 5 else 0.85
            evidence.append(f"aliased as {alias} in {n} queries")
            if len(ranked) > 1:
                second, n2 = ranked[1]
                alt_conf = round(conf * n2 / n, 2)
                alternatives.append({"business_name": _humanize(second), "confidence": alt_conf})
                evidence.append(f"also aliased as {second} in {n2} queries")
            words = _expand(_tokens(alias))
        elif lineage_from and not set(_tokens(lineage_from[0].split(".")[-1])) <= GENERIC:
            src = lineage_from[0]
            bname = _humanize(src.split(".")[-1])
            conf = 0.88
            evidence.append(f"lineage: from {src}")
            words = _expand(_tokens(src.split(".")[-1]))
        else:
            specific = [t for t in words if t not in GENERIC and not t.isdigit()]
            unknown = [t for t in tokens if t not in ABBREV and not t.isdigit()]
            if not specific:
                stem = [w for w in words if not w.isdigit()] or ["value"]
                bname = _title([ent, *stem]) if ent else _title(stem)
                conf = 0.4
                alternatives.append({"business_name": _title(["account", *stem]), "confidence": 0.35})
                vals = [str(v["value"]) for v in col.get("top_values", [])[:6]]
                question = f"What does {name} on {table} mean" + (
                    f", and what do the values {', '.join(vals)} stand for?" if vals else "?"
                )
                evidence.append(f"name '{name}' is generic; no aliases, lineage or approved meanings found")
            else:
                bname = _title([w for w in words if not w.isdigit()] or words)
                conf = 0.6 if unknown else 0.78
                evidence.append(
                    "name tokens: "
                    + ", ".join(f"{t}={ABBREV.get(t, '?')}" for t in tokens if not t.isdigit())
                )
        if col.get("existing_comment"):
            evidence.append(f"existing comment: {col['existing_comment']}")
        name_words = _expand(tokens)
        stype = _semantic_type(col, list(dict.fromkeys(words + name_words)), ent)
        evidence.append(_stat_evidence(col, stype))
        if usage.get("filters"):
            f, n = next(iter(usage["filters"].items()))
            evidence.append(f"filtered as `{f}` in {n} queries")
        desc_tpl = _DESC.get(stype, "{n}.")
        desc = desc_tpl.format(e=ent, n=bname, n_lower=bname.lower())
        unit = "USD" if stype == "amount" else None
        out.append(
            {
                "column_name": name,
                "business_name": bname,
                "description": desc,
                "semantic_type": stype,
                "unit": unit,
                "pii": _pii(stype, words),
                "confidence": conf,
                "evidence": evidence[:5]
                if len(evidence) >= 2
                else [*evidence, f"type {col.get('data_type')}"],
                "alternatives": alternatives,
                "question_for_owner": question,
                "code_guesses": [
                    {"value": str(v["value"]), "meaning": _CODES[str(v["value"])]}
                    for v in col.get("top_values", [])
                    if stype in ("code", "category") and str(v["value"]) in _CODES
                ],
            }
        )
    return {
        "table_summary": f"{ent.capitalize()} records from {table}.",
        "table_business_name": _table_name(table),
        "columns": out,
    }


_NOISE = {"mstr", "master", "hdr", "header", "tbl", "dim", "fact", "raw"}


def _table_name(table: str) -> str:
    """'crm.mbr_mstr' -> 'Members', 'pos.txn_dtl' -> 'Transaction Details'."""
    toks = [t for t in re.split(r"_", table.split(".")[-1].lower()) if t and t not in _NOISE]
    words = [ENTITY.get(t, ABBREV.get(t, t)) for t in toks] or [_entity(table)]
    words = " ".join(words).split()
    last = words[-1]
    if last.endswith(("ss", "x", "ch", "sh")):
        words[-1] = last + "es"
    elif last.endswith("y"):
        words[-1] = last[:-1] + "ies"
    elif not last.endswith("s"):
        words[-1] = last + "s"
    return _title(words)


def dq_rule_draft(ctx: dict[str, Any]) -> dict[str, Any]:
    """The columns the sentence names, and a rule type from its key words, else a question."""
    words = str(ctx.get("request") or "")
    lower = f" {re.sub(r'[^a-z0-9]+', ' ', words.lower())} "
    named: list[tuple[int, str]] = []
    for c in ctx.get("columns") or []:
        labels = [c["name"].replace("_", " "), str((c.get("meaning") or {}).get("business_name") or "")]
        at = [lower.find(f" {x.lower()} ") for x in labels if x]
        if any(i >= 0 for i in at):
            named.append((min(i for i in at if i >= 0), str(c["name"])))
    cols = [name for _, name in sorted(named)]
    rule: dict[str, Any] | None = None
    digits = re.search(r"\b(\d+|five|four|ten) digits", lower)
    if cols and digits:
        n = {"five": "5", "four": "4", "ten": "10"}.get(digits[1], digits[1])
        rule = {"type": "pattern", "column": cols[0], "params": {"regex": f"^[0-9]{{{n}}}$"}}
    elif len(cols) > 1 and any(x in lower for x in (" before ", " after ")):
        never = " never " in lower or " not " in lower
        later = (" after " in lower) != never
        rule = {
            "type": "column_comparison",
            "params": {"left": cols[0], "op": ">=" if later else "<=", "right": cols[1]},
        }
    elif cols and " future " in lower:
        rule = {"type": "not_future", "column": cols[0]}
    elif cols and any(x in lower for x in (" unique ", " twice ", " duplicate ")):
        rule = {"type": "unique", "column": cols[0]}
    elif cols and any(x in lower for x in (" blank ", " empty ", " missing ", " required ")):
        rule = {"type": "not_null", "column": cols[0]}
    if rule is None:
        return {"rule": None, "question": "Which column is this about, and what must be true of it?"}
    return {
        "rule": {
            **rule,
            "id": "x",
            "severity": "error",
            "description": words.strip().rstrip(".") + ".",
            "rationale": f"The sentence names {', '.join(cols[:2])}.",
            "confidence": 0.8,
        }
    }


def job_failure(ctx: dict[str, Any]) -> dict[str, Any]:
    """The last line of the error, said plainly: enough to show where the model's words end up."""
    lines = [x.strip() for x in str(ctx.get("error") or "").splitlines() if x.strip()]
    last = lines[-1] if lines else "no error text was kept"
    return {
        "cause": f"The job stopped with: {last[:200]}",
        "next_step": "An engineer opens Jobs, reads the full error and runs the job again once it's fixed.",
        "try_again": False,
    }


_CODE_MEANING = re.compile(r"\b[A-Z0-9]{1,3}\s*(=|means|stands for)\s*[A-Za-z]")


def second_opinion(ctx: dict[str, Any]) -> dict[str, Any]:
    """Agree with a draft unless it says what a code stands for and nothing in the context does."""
    cols = {str(c.get("name") or "").lower(): c for c in ctx.get("columns") or []}
    out = []
    for d in ctx.get("drafts") or []:
        name = str(d.get("column_name") or "")
        col = cols.get(name.lower()) or {}
        said = bool(_CODE_MEANING.search(str(d.get("description") or "")))
        if said and not col.get("existing_comment") and not col.get("known_meanings"):
            verdict, reason = "disagree", "It says what a code stands for, and nothing in the evidence does."
        elif not col:
            verdict, reason = "unsure", "There was no evidence for this column."
        else:
            verdict, reason = "agree", "The name, type and values fit the drafted meaning."
        out.append({"column_name": name, "verdict": verdict, "reason": reason})
    return {"columns": out}


def _default_responders() -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    from gaia.llm.backends.fake_describe import table_description
    from gaia.llm.backends.fake_grain import grain, purpose_conditions, row_filter_draft, row_filters
    from gaia.llm.backends.fake_help import help_answer
    from gaia.llm.backends.fake_intent import intent
    from gaia.llm.backends.fake_mapping import code_fix, crosswalks, join_fix, mapping_fix, mappings
    from gaia.llm.backends.fake_matching import match_plan, match_things
    from gaia.llm.backends.fake_quality import dq_incident_explain, dq_rules
    from gaia.llm.backends.fake_rules import business_rules
    from gaia.llm.backends.fake_semantics import kpi_differences, kpi_draft, kpi_fix, kpi_formula
    from gaia.llm.backends.fake_target import target_draft

    return {
        "kpi_differences": kpi_differences,
        "kpi_formula": kpi_formula,
        "kpi_draft": kpi_draft,
        "kpi_fix": kpi_fix,
        "mappings": mappings,
        "column_meanings": column_meanings,
        "second_opinion": second_opinion,
        "table_description": table_description,
        "dq_rules": dq_rules,
        "dq_incident_explain": dq_incident_explain,
        "business_rules": business_rules,
        "rule_second_look": lambda ctx: {"verdict": "agree"},
        "grain": grain,
        "crosswalks": crosswalks,
        "join_fix": join_fix,
        "mapping_fix": mapping_fix,
        "code_fix": code_fix,
        "row_filters": row_filters,
        "purpose_conditions": purpose_conditions,
        "row_filter_draft": row_filter_draft,
        "dq_rule_draft": dq_rule_draft,
        "intent": intent,
        "target_draft": target_draft,
        "job_failure": job_failure,
        "help_answer": help_answer,
        "match_things": match_things,
        "match_plan": match_plan,
    }


DEFAULT_RESPONDERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = _default_responders()
