"""``make bench``: GAIA's prompts against a real model endpoint, with every answer paid for once.

Model usage is the scarce thing here (a customer sets its own limit, and a test workspace has little), so
the bench is built around a cache of real answers:

* ``cases`` asks one saved example of every prompt (``demo/bench_cases/<purpose>/*.json``: the context
  GAIA sends, and what a good answer must and must not say), rendered with today's template.
* ``rules`` writes a business rule from each sentence of ``golden/rule_sentences.yaml`` and compares its rows with
  the right ones (``rule_sentences.py``).
* ``flow`` runs the Crunchy Fit demo end to end and scores it against ``demo/golden``.

A real answer is saved under the exact prompt that produced it. A second run costs nothing, and after a
prompt is rewritten only its own calls are asked again. ``--max-new-calls`` is a hard stop: the run ends
there, the report says so, and the next run picks up from the cache. ``--offline`` never calls a model.

The report (``report.md`` and ``report.json`` in ``--out``) holds every answer, so judging them and
rewriting a weak prompt needs no further model calls.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

from gaia.llm.backends.base import ChatBackend, ChatResult  # noqa: E402
from gaia.llm.templates import REGISTRY, render  # noqa: E402

CASES_DIR = ROOT / "demo" / "bench_cases"
# The demo data is generated relative to a day. A fixed day keeps the sample values in the prompts, and so
# the cache keys, the same from one run to the next.
AS_OF = date(2026, 12, 1)
SEED = 42
STAGES = ("core", "quality", "mapping", "semantics")


class CallCapReached(BaseException):
    """The run may not make another new model call. Not an ``Exception``: the gateway treats those as a
    failed answer and tries again, and the point of the cap is that nothing more is sent."""


_VOLATILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # run and item ids
    r"|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"  # when a run happened
)


def stable(prompt: str) -> str:
    """The prompt without what changes on every run (ids, clock times), so a rerun finds its answer."""
    return _VOLATILE.sub("~", prompt)


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


@dataclass
class Entry:
    """One call the bench saw, new or replayed."""

    kind: str  # chat | embed
    purpose: str
    cached: bool
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    error: str | None = None


class CachedBackend:
    """A real backend behind a cache of its answers, with a hard cap on new calls."""

    def __init__(
        self,
        inner: ChatBackend,
        cache_dir: str | Path,
        *,
        variant: str,
        max_new_calls: int = 0,
        offline: bool = False,
    ) -> None:
        self.inner = inner
        self.cache_dir = Path(cache_dir) / re.sub(r"[^A-Za-z0-9_.-]", "_", variant)
        self.variant = variant
        self.max_new_calls = 0 if offline else max_new_calls
        self.name = inner.name
        self.ledger: list[Entry] = []
        self._spent = 0
        self._lock = threading.Lock()  # GAIA's jobs call the model from several threads

    # -- accounting -------------------------------------------------------------------------------
    def _spend(self, what: str) -> None:
        with self._lock:
            if self._spent >= self.max_new_calls:
                raise CallCapReached(
                    f"{what} is not in the cache and the run may make {self.max_new_calls} new calls"
                )
            self._spent += 1

    # -- chat -------------------------------------------------------------------------------------
    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult:
        path = (
            self.cache_dir
            / purpose
            / f"{_digest(self.variant, purpose, system, stable(user), max_tokens)}.json"
        )
        if path.exists():
            d = json.loads(path.read_text())
            self.ledger.append(
                Entry("chat", purpose, True, d["input_tokens"], d["output_tokens"], d.get("latency_ms", 0))
            )
            return ChatResult(d["text"], d["input_tokens"], d["output_tokens"], d["model"])
        self._spend(f"a {purpose} prompt")
        started = time.monotonic()
        try:
            res = self.inner.chat(
                purpose=purpose, system=system, user=user, json_schema=json_schema, max_tokens=max_tokens
            )
        except Exception as e:  # a failed call still used the endpoint: count it, never cache it
            self.ledger.append(Entry("chat", purpose, False, error=repr(e)[:300]))
            raise
        latency = int((time.monotonic() - started) * 1000)
        self.ledger.append(Entry("chat", purpose, False, res.input_tokens, res.output_tokens, latency))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "purpose": purpose,
                    "variant": self.variant,
                    "model": res.model,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                    "latency_ms": latency,
                    "max_tokens": max_tokens,
                    "text": res.text,
                    "system": system,
                    "user": user,
                },
                indent=1,
            )
        )
        return res

    # -- embeddings: cached per text, one new call for whatever is missing ----------------------------
    def embed(self, texts: list[str]) -> list[list[float]]:
        folder = self.cache_dir / "_embed"
        paths = [folder / f"{_digest(self.variant, t)}.json" for t in texts]
        missing = [i for i, p in enumerate(paths) if not p.exists()]
        if missing:
            self._spend(f"an embedding of {len(missing)} texts")
            try:
                vectors = self.inner.embed([texts[i] for i in missing])
            except Exception as e:
                self.ledger.append(Entry("embed", "embedding", False, error=repr(e)[:300]))
                raise
            folder.mkdir(parents=True, exist_ok=True)
            for i, v in zip(missing, vectors, strict=True):
                paths[i].write_text(json.dumps(v))
        self.ledger.append(Entry("embed", "embedding", not missing))
        return [json.loads(p.read_text()) for p in paths]


# -- cases ----------------------------------------------------------------------------------------
@dataclass
class Case:
    purpose: str
    name: str
    context: dict[str, Any]
    max_tokens: int | None = None
    source: str = ""
    expect: dict[str, Any] = field(default_factory=dict)


def load_cases(folder: Path = CASES_DIR, purposes: list[str] | None = None) -> list[Case]:
    out = []
    for path in sorted(folder.glob("*/*.json")):
        d = json.loads(path.read_text())
        if purposes and d["purpose"] not in purposes:
            continue
        out.append(
            Case(
                d["purpose"],
                path.stem,
                d["context"],
                d.get("max_tokens"),
                d.get("source", ""),
                d.get("expect") or {},
            )
        )
    return out


def _strings(value: Any, keys: set[str], under: bool = False) -> list[str]:
    """Every string in ``value`` that sits under one of ``keys``."""
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in _strings(v, keys, under or k in keys)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, keys, under)]
    return [value] if under and isinstance(value, str) and value else []


def check_answer(answer: dict[str, Any], context: dict[str, Any], expect: dict[str, Any]) -> list[str]:
    """What the answer gets wrong against the case's expectations; empty when it meets them all.

    ``must`` / ``must_not``: patterns the answer's JSON has to match or avoid (case ignored).
    ``grounded``: answer keys whose every value has to appear in the context: no invented names.
    ``rules_run``: every quality rule in the answer compiles for the table in the context.
    """
    text = json.dumps(answer, default=str)
    problems = [f"does not say /{p}/" for p in expect.get("must", []) if not re.search(p, text, re.I)]
    problems += [f"says /{p}/" for p in expect.get("must_not", []) if re.search(p, text, re.I)]
    seen = json.dumps(context, default=str).lower()
    for name in sorted(set(_strings(answer, set(expect.get("grounded", []))))):
        table, _, column = name.lower().rpartition(".")  # a context may list a table and its columns apart
        if name.lower() not in seen and not (table and table in seen and f'"{column}"' in seen):
            problems.append(f"names {name!r}, which is not in the context")
    if expect.get("rules_run"):
        problems += rules_that_cannot_run(answer, context)
    return problems


def rules_that_cannot_run(answer: dict[str, Any], context: dict[str, Any]) -> list[str]:
    """Quality rules in the answer that GAIA's own compiler refuses for this table."""
    from gaia.domain import AssetRef
    from gaia.domain.assets import ColumnSchema, TableSchema
    from gaia.domain.contracts import RuleSpec
    from gaia.services.quality.compiler import RuleCompileError, compile_rule

    schema = TableSchema(
        asset=AssetRef.parse(context["table"]),
        columns=[ColumnSchema(name=c["name"], data_type=c["data_type"]) for c in context["columns"]],
    )
    out = []
    for r in answer.get("rules") or [x for x in [answer.get("rule")] if x]:
        spec = RuleSpec(**{k: v for k, v in r.items() if k in RuleSpec.model_fields})
        try:
            compile_rule(spec, schema, "t", ref_table="r" if spec.params.get("ref_asset") else None)
        except RuleCompileError as e:
            out.append(f"the {spec.type} rule on {spec.column or json.dumps(spec.params)} cannot run: {e}")
    return out


@dataclass
class CaseResult:
    purpose: str
    case: str
    status: str  # ok | ok_after_retry | failed | not_run
    problems: list[str] = field(default_factory=list)
    answer: dict[str, Any] | None = None
    error: str | None = None
    new_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    note: str = ""


def run_cases(backend: CachedBackend, cases: list[Case], llm_cfg: Any) -> list[CaseResult]:
    from gaia.llm.gateway import AIFailed, Gateway

    results: list[CaseResult] = []
    for c in cases:
        r = CaseResult(c.purpose, c.name, "not_run", note=str(c.expect.get("note", "")))
        results.append(r)
        mark = len(backend.ledger)
        gateway = Gateway(backend, None, llm_cfg)  # the app's own validation and single retry
        try:
            done = gateway.complete(
                c.purpose, render(c.purpose, c.context), REGISTRY[c.purpose][1], max_tokens=c.max_tokens
            )
        except CallCapReached:
            pass  # nothing was sent; a later case may still be in the cache
        except AIFailed as e:
            r.status, r.error = "failed", str(e)[:500]
        else:
            r.answer = done.value.model_dump(mode="json")
            r.status = "ok" if len(backend.ledger) - mark == 1 else "ok_after_retry"
            r.problems = check_answer(r.answer, c.context, c.expect)
        seen = backend.ledger[mark:]
        r.new_calls = sum(1 for e in seen if not e.cached)
        r.input_tokens = sum(e.input_tokens for e in seen)
        r.output_tokens = sum(e.output_tokens for e in seen)
    return results


# -- the demo, end to end ---------------------------------------------------------------------------
def run_flow(backend: CachedBackend, stages: list[str], out: Path) -> dict[str, Any]:
    import evaluate
    import generate_demo_data as gen
    import run_demo
    from gaia.domain import load_config
    from gaia.factory import build_local

    data = Path(tempfile.mkdtemp(prefix="gaia_bench_"))
    gen.write(gen.build(AS_OF, SEED), data, AS_OF, SEED)
    g = build_local(load_config(ROOT / "demo" / "gaia.local.yaml"), data, backend=backend)
    steps = {
        "core": lambda: run_demo.core(g),
        "quality": lambda: run_demo.quality(g, data),
        "mapping": lambda: run_demo.mapping(g),
        "semantics": lambda: run_demo.semantics(g),
    }
    report: dict[str, Any] = {"stages": {}, "scores": {}, "calls": {}}
    with (out / "flow.log").open("w") as log, contextlib.redirect_stdout(log):
        for stage in STAGES:
            if stage not in stages:
                break  # each stage builds on the ones before it
            try:
                report["stages"][stage] = "pass" if steps[stage]() else "below the bar"
            except CallCapReached as e:
                report["stages"][stage] = f"stopped at the call cap: {e}"
                break
            except Exception as e:  # a real model can send the demo script somewhere it never went
                traceback.print_exc(file=log)
                report["stages"][stage] = f"stopped: {type(e).__name__}: {str(e)[:200]}"

    def score(name: str, fn: Any) -> None:
        with contextlib.suppress(Exception):
            got = fn()
            report["scores"][name] = got.as_dict() if hasattr(got, "as_dict") else got

    s = g.store
    score("meanings", lambda: evaluate.score_meanings(s.select("gaia_column_meanings", {"is_current": True})))
    if "quality" in report["stages"]:
        score("issues", lambda: evaluate.score_issues(s.select("gaia_dq_rules", {"is_current": True})))
    if "mapping" in report["stages"]:
        from gaia.services.mapping.project import list_projects

        need = {p.entity: {c.name for c in p.model.columns if c.required} for p in list_projects(g)}
        score(
            "mappings", lambda: evaluate.score_mappings(s.select("gaia_mappings", {"is_current": True}), need)
        )
        score("joins", lambda: evaluate.score_joins(s.select("gaia_map_joins", {"is_current": True})))
    if "semantics" in report["stages"]:
        score("kpis", lambda: evaluate.score_kpis(s.select("gaia_kpi_candidates", {"is_current": True})))
    statuses: dict[str, Counter[str]] = {}
    for row in s.select("gaia_llm_calls"):
        if row.get("call_kind") != "embed":
            statuses.setdefault(row["purpose"], Counter())[row["status"]] += 1
    report["calls"] = {p: dict(c) for p, c in sorted(statuses.items())}
    return report


# -- report ---------------------------------------------------------------------------------------
def usage(backend: CachedBackend) -> dict[str, Any]:
    new = [e for e in backend.ledger if not e.cached]
    return {
        "new_calls": len(new),
        "replayed_calls": len(backend.ledger) - len(new),
        "new_tokens": sum(e.input_tokens + e.output_tokens for e in new),
        "replayed_tokens": sum(e.input_tokens + e.output_tokens for e in backend.ledger if e.cached),
        "errors": [e.error for e in new if e.error],
        "max_new_calls": backend.max_new_calls,
    }


def write_report(out: Path, variant: str, backend: CachedBackend, cases: list[CaseResult], flow: dict) -> str:
    use = usage(backend)
    lines = [
        f"# GAIA prompt bench: {variant}",
        "",
        f"New model calls: {use['new_calls']} of {use['max_new_calls']} allowed "
        f"({use['new_tokens']:,} tokens). Replayed from the cache: {use['replayed_calls']} "
        f"({use['replayed_tokens']:,} tokens not spent again).",
    ]
    if use["errors"]:
        lines += ["", f"Endpoint errors: {len(use['errors'])}. First: `{use['errors'][0]}`"]
    if cases:
        ran = [c for c in cases if c.status != "not_run"]
        good = [c for c in ran if c.status == "ok" and not c.problems]
        lines += [
            "",
            f"## One example of each prompt: {len(good)} of {len(ran)} clean"
            + (f", {len(cases) - len(ran)} not run (call cap)" if len(ran) < len(cases) else ""),
            "",
            "| Prompt | Case | Answer | Problems |",
            "|---|---|---|---|",
        ]
        words = {"ok": "valid", "ok_after_retry": "valid on the 2nd try", "failed": "never valid"}
        for c in cases:
            what = "; ".join(c.problems) or (c.error or "")
            lines.append(f"| {c.purpose} | {c.case} | {words.get(c.status, 'not run')} | {what[:300]} |")
    if flow:
        lines += ["", "## Crunchy Fit end to end", ""]
        lines += [f"- {stage}: {result}" for stage, result in flow["stages"].items()]
        lines += ["", "Scores against the golden answers:", ""]
        lines += [f"- {name}: `{json.dumps(val)[:400]}`" for name, val in flow["scores"].items()]
        lines += ["", "Model calls by prompt and outcome:", ""]
        lines += [f"- {p}: {json.dumps(c)}" for p, c in flow["calls"].items()]
    text = "\n".join(lines) + "\n"
    (out / "report.md").write_text(text)
    (out / "report.json").write_text(
        json.dumps(
            {"variant": variant, "usage": use, "cases": [asdict(c) for c in cases], "flow": flow},
            indent=1,
            default=str,
        )
    )
    return text


# -- command line -----------------------------------------------------------------------------------
def real_backend(endpoint: str, embed_endpoint: str, response_format: str) -> ChatBackend:
    """The endpoint through the Databricks SDK's usual sign-in (``DATABRICKS_HOST`` and a token or profile)."""
    from databricks.sdk import WorkspaceClient

    from gaia.llm.backends.databricks import DatabricksBackend

    return DatabricksBackend(WorkspaceClient(), endpoint, embed_endpoint, response_format=response_format)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["cases", "rules", "flow", "all"])
    ap.add_argument("--endpoint", default=os.environ.get("GAIA_BENCH_ENDPOINT", ""), help="chat endpoint")
    ap.add_argument("--embed-endpoint", default="databricks-gte-large-en")
    ap.add_argument("--response-format", default="none", choices=["none", "json_object", "json_schema"])
    ap.add_argument("--max-new-calls", type=int, default=25, help="hard stop on calls not in the cache")
    ap.add_argument("--offline", action="store_true", help="answers from the cache only")
    ap.add_argument("--cache", default=str(ROOT / ".gaia" / "bench" / "cache"))
    ap.add_argument("--out", default=str(ROOT / ".gaia" / "bench"))
    ap.add_argument("--purpose", action="append", help="cases: only this prompt (repeatable)")
    ap.add_argument("--case", action="append", help="rules: only this sentence (repeatable)")
    ap.add_argument("--stages", default="core", help=f"flow: run up to this stage ({', '.join(STAGES)})")
    ap.add_argument("--fake", action="store_true", help="the fake model behind the cache (to test the bench)")
    args = ap.parse_args(argv)
    if args.stages not in STAGES:
        ap.error(f"--stages is one of {', '.join(STAGES)}")
    if not args.fake and not args.endpoint:
        ap.error("--endpoint (or GAIA_BENCH_ENDPOINT) names the chat endpoint to test")

    from gaia.domain import load_config

    if args.fake:
        from gaia.llm.backends.fake import FakeBackend

        inner: ChatBackend = FakeBackend()
        variant = "fake"
    else:
        inner = real_backend(args.endpoint, args.embed_endpoint, args.response_format)
        variant = args.endpoint + ("" if args.response_format == "none" else f"+{args.response_format}")
    backend = CachedBackend(
        inner, args.cache, variant=variant, max_new_calls=args.max_new_calls, offline=args.offline
    )
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_config(ROOT / "demo" / "gaia.local.yaml")
    if args.what == "rules":
        import rule_sentences

        only = set(args.case or [])
        wanted = [c for c in rule_sentences.load() if not only or c["name"] in only]
        got = rule_sentences.run(rule_sentences.prepare(AS_OF, SEED, backend), wanted, CallCapReached)
        (out / "rules.json").write_text(
            json.dumps({"usage": usage(backend), "rules": got}, indent=1, default=str)
        )
        print(rule_sentences.report(got))
        print(json.dumps(usage(backend)))
        return 0
    cases = run_cases(backend, load_cases(purposes=args.purpose), cfg.llm) if args.what != "flow" else []
    flow: dict[str, Any] = {}
    if args.what != "cases":
        flow = run_flow(backend, list(STAGES[: STAGES.index(args.stages) + 1]), out)
    print(write_report(out, variant, backend, cases, flow))
    print(f"Every answer is in {out / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
