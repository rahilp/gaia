"""Goal type from keywords, when there is no model or it failed (spec 6.7). Refuses to guess between close types."""

from __future__ import annotations

import re

from gaia.domain.intent import GoalType

LEXICON: dict[GoalType, dict[str, float]] = {
    GoalType.DESCRIBE: {
        "describe": 2, "document": 2, "meaning": 2, "meanings": 2, "means": 1.5, "mean": 1.5, "what is": 1, "columns": 1,
        "catalog": 1, "comments": 1, "understand": 1,
    },
    GoalType.CONNECT: {
        "connect": 3, "connect to": 0.5, "connector": 2, "bring in": 2.5, "import": 1.5, "ingest": 1.5,
        "isn't here yet": 3, "not in databricks": 3, "isn't in databricks": 3, "new system": 1.5, "sync": 1,
    },
    GoalType.FIX: {
        "fix": 3, "correct": 2.5, "correction": 2.5, "corrections": 2.5, "repair": 2.5, "misspelled": 2.5,
        "typo": 2, "typos": 2, "clean up": 2.5, "wrong": 1,
    },
    GoalType.MATCH: {
        "match": 2.5, "matching": 2.5, "same person": 2, "same customer": 2, "same customers": 2, "same": 1,
        "same record": 2, "across systems": 2, "across our": 1, "link records": 2.5, "deduplicate": 2.5,
        "duplicates across": 3,
    },
    GoalType.PROTECT: {
        "protect": 3, "mask": 3, "hide": 3, "who can see": 3, "can see": 1.5, "restrict": 2.5, "access": 1.5,
        "permission": 2, "permissions": 2, "sensitive": 1.5, "private": 1.5, "personal data": 1.5,
    },
    GoalType.QUALITY: {
        "quality": 2, "valid": 1.5, "invalid": 2, "duplicate": 2, "duplicates": 2, "null": 1.5, "nulls": 1.5,
        "missing": 1, "check": 1, "checks": 1, "bad": 1.5, "stale": 1.5, "fresh": 1, "clean": 1, "wrong": 1,
    },
    GoalType.BUILD: {
        "build": 2, "create": 1.5, "combine": 2, "consolidate": 2, "merge": 1.5, "map": 1.5, "mapping": 2,
        "target": 1, "clean": 1, "single": 1, "golden": 1.5, "unified": 1.5, "from": 0.5,
    },
    GoalType.PIPELINE: {
        "pipeline": 2.5, "schedule": 2, "nightly": 2, "daily": 1.5, "hourly": 1.5, "every night": 2,
        "every day": 1.5, "load": 1.5, "refresh": 1.5, "production": 1.5, "deploy": 2, "ingest": 1.5,
    },
    GoalType.KPI: {
        "kpi": 2.5, "kpis": 2.5, "metric": 2, "metrics": 2, "measure": 1.5, "revenue": 1, "margin": 1,
        "rate": 0.5, "net": 1.5, "define": 1, "count of": 1, "certify": 1.5, "dashboard": 0.5,
    },
    GoalType.RULE: {
        "rule": 2, "rules": 2, "defined as": 2, "definition": 1.5, "is active when": 2.5, "counts as": 2,
        "when status": 1.5, "policy": 1,
    },
    GoalType.EXPLAIN: {
        "why": 2.5, "differ": 2, "different": 1.5, "difference": 2, "mismatch": 2, "doesn't match": 2, "don't match": 2,
        "not match": 2, "reconcile": 1.5, "explain": 2, "compare": 1,
    },
}  # fmt: skip
MARGIN = 1.0  # the top type must beat the next one by this much


def classify(text: str) -> tuple[GoalType, list[GoalType], float]:
    """(goal type, the top two when unclear, confidence). Confidence is capped at 0.6 so the UI asks."""
    t = " " + re.sub(r"\s+", " ", (text or "").lower().replace("\u2019", "'")) + " "
    differs = bool(
        re.search(r"(n't|\bnot|\bnever) match", t)
    )  # "the totals don't match" asks why, not to match
    scores = {
        g: sum(
            w
            for k, w in words.items()
            if re.search(r"(?<![a-z0-9_.])" + re.escape(k) + r"(?![a-z0-9_]|\.[a-z0-9])", t)
        )
        for g, words in LEXICON.items()
    }
    if differs:
        scores[GoalType.MATCH] = 0.0
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    (top, s1), (second, s2) = ranked[0], ranked[1]
    if s1 == 0:
        return GoalType.UNCLEAR, [], 0.0
    if s1 - s2 < MARGIN:
        return GoalType.UNCLEAR, [top, second], 0.3
    return top, [], min(0.6, 0.3 + 0.1 * (s1 - s2))
