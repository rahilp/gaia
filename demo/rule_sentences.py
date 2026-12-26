"""Business rules written from words, measured against the right rows (``make bench WHAT=rules``).

Every sentence of ``golden/rule_sentences.yaml`` goes through the same code as "Let Gaia write it" on the page,
on the demo tables. The formula that comes out is compared row by row with the right one, so it may be written any
way. What counts is what a person would be led to approve:

* right, and Gaia found nothing to ask;
* right, but Gaia asks something about it;
* wrong, and Gaia says so (it can't run, or Gaia asks about it);
* wrong, and nothing says so: the only bad one.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SENTENCES = ROOT / "demo" / "golden" / "rule_sentences.yaml"
_INPUT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def load(path: Path = SENTENCES) -> list[dict[str, Any]]:
    return list(yaml.safe_load(path.read_text())["cases"])


def _aliases(source: str) -> dict[str, str]:
    """``pos.txn_hdr AS h`` -> {"gaia_demo.pos.txn_hdr": "h"}"""
    return {f"gaia_demo.{t}".lower(): a for t, a in re.findall(r"(\w+\.\w+) AS (\w+)", source)}


def compare(
    g: Any, case: dict[str, Any], sql: str, inputs: list[dict[str, Any]], about: str | None = None
) -> str:
    """Nothing when the formula puts the rows in the same groups as a right one, else what is different."""
    alias = _aliases(case["from"])
    bound = {}
    for i in inputs:
        table, _, column = str(i.get("column") or "").rpartition(".")
        if "{" + str(i["name"]) + "}" not in sql:
            continue
        if table.lower() not in alias:
            return f"reads {table or 'an unknown column'}"
        bound[str(i["name"])] = f"{alias[table.lower()]}.`{column}`"
    first = case["from"].split(" AS ")[0]  # the rule is about these rows, so it has to read them
    mine = f"gaia_demo.{first}"
    if str(about or "").lower() != mine and f"{alias[mine]}." not in " ".join(bound.values()):
        return f"isn't about {first}"
    text = _INPUT.sub(lambda m: f"({bound[m[1]]})" if m[1] in bound else m[0], sql)
    text = re.sub(r"`?gaia_demo`?\.(`?\w+`?\.`?\w+`?)", r"\1", text)
    said = ""
    for right in case["right"]:
        q = (
            f"SELECT r, c, COUNT(*) AS n FROM (SELECT {right} AS r, {text} AS c FROM {case['from']}) "
            "GROUP BY r, c"
        )
        try:
            got = g.engine.sql(q)
        except Exception as e:
            return "can't run: " + str(e).strip().splitlines()[0][:160]
        rows = sum(int(x["n"]) for x in got)
        off = _off(got, bool(case.get("value")))
        if off <= rows * float(case.get("tolerance", 0)):
            return ""
        said = said or f"{off:,} of {rows:,} rows differ"
    return said


def _off(got: list[dict[str, Any]], value: bool) -> int:
    if value:
        return sum(
            int(x["n"])
            for x in got
            if (x["r"] is None) != (x["c"] is None)
            or (x["r"] is not None and abs(float(x["r"]) - float(x["c"])) > 0.005)
        )
    if all(x["c"] is None or isinstance(x["c"], bool) for x in got):
        return sum(int(x["n"]) for x in got if bool(x["r"]) != bool(x["c"]))
    # a formula that names the groups ('Large', 'Other'): each name must stand for one side only
    sides: dict[Any, Counter[bool]] = {}
    for x in got:
        sides.setdefault(x["c"], Counter())[bool(x["r"])] += int(x["n"])
    if len(sides) > 100:  # a value for each row, not groups of rows
        return sum(int(x["n"]) for x in got)
    return (
        sum(min(s[True], s[False]) for s in sides.values())
        if len(sides) > 1
        else sum(s[True] for s in sides.values())
    )


def prepare(as_of: Any, seed: int, backend: Any) -> Any:
    """The demo with its meanings drafted by the offline model, its links approved, then the real model."""
    import generate_demo_data as gen
    from gaia.domain import load_config
    from gaia.factory import build_local
    from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup

    data = Path(tempfile.mkdtemp(prefix="gaia_rules_"))
    gen.write(gen.build(as_of, seed), data, as_of, seed)
    cfg = load_config(ROOT / "demo" / "gaia.local.yaml")
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    for job in (job_discover, job_profile, job_infer):
        job(g)
    for k in g.store.select("gaia_table_keys", {"is_current": True}):
        if k["status"] in ("proposed", "needs_owner"):
            g.store.update("gaia_table_keys", {"status": "approved"}, {"key_id": k["key_id"]})
    g.llm_backend = backend
    return g


def _asked(g: Any, row: dict[str, Any]) -> dict[str, Any]:
    """What Gaia tells the person about this rule before they approve it: that it can't run, or its question."""
    try:
        from gaia.services import rule_counts, rule_look
    except ImportError:  # a version of Gaia from before the second look
        return {}
    got = rule_counts.count(g, row)
    if got is not None and got.error:
        return {"cant_run": got.error}
    look = rule_look.open_question(g, row)
    if look is None:
        return {}
    return {"question": look.question, "answer": look.answer, "found": look.found, "better": look.better}


def run(g: Any, cases: list[dict[str, Any]], stop: type[BaseException]) -> list[dict[str, Any]]:
    from gaia.services.rule_drafting import draft_rules

    out = []
    for c in cases:
        res: dict[str, Any] = {"case": c["name"], "words": c["words"], "outcome": "not run"}
        out.append(res)
        g.store.delete(
            "gaia_business_rules", {"origin": "typed"}
        )  # each sentence starts with an empty library
        try:
            stats = draft_rules(g, origin="typed", text=c["words"])
        except stop:
            continue
        rows = [r for r in g.store.select("gaia_business_rules", {"origin": "typed", "is_current": True})]
        res |= {"skipped": stats.skipped, "errors": stats.errors, "calls": stats.llm_calls}
        if not rows:
            res["outcome"] = "right" if c.get("refuse") else "refused"
            continue
        row = rows[0]
        asked = _asked(g, row)
        flagged = bool(asked)
        inputs = json.loads(row.get("inputs_json") or "[]")
        res |= {
            "sql": row["expression_sql"],
            "inputs": {i["name"]: i.get("column") for i in inputs},
            "confidence": row["confidence"],
            "asked": asked,
            "more": len(rows) - 1,
        }
        wrong = (
            "no such data"
            if c.get("refuse")
            else compare(g, c, str(row["expression_sql"]), inputs, row.get("asset_id"))
        )
        res["wrong"] = wrong
        res["outcome"] = (
            ("wrong, and Gaia says so" if flagged else "wrong, and nothing says so")
            if wrong
            else ("right, with a question" if flagged else "right")
        )
        better = asked.get("better") or {}
        if better and not c.get("refuse"):
            res["better_is_right"] = not compare(
                g, c, better["expression_sql"], json.loads(better["inputs_json"]), row.get("asset_id")
            )
    return out


def report(results: list[dict[str, Any]]) -> str:
    n = Counter(r["outcome"] for r in results)
    lines = ["## Business rules from words", "", *(f"- {k}: {v}" for k, v in n.most_common()), ""]
    lines += ["| Sentence | Outcome | Confidence | Formula | What is wrong |", "|---|---|---|---|---|"]
    for r in results:
        sql = str(r.get("sql") or "; ".join(r.get("skipped") or [])).replace("|", "\\|").replace("\n", " ")
        conf = f"{r['confidence']:.2f}" if "confidence" in r else ""
        lines.append(f"| {r['case']} | {r['outcome']} | {conf} | `{sql[:200]}` | {r.get('wrong') or ''} |")
    return "\n".join(lines) + "\n"
