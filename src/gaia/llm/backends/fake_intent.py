"""Fake `intent` responder: keyword goal type, and candidates whose names appear in the text."""

from __future__ import annotations

import re
from typing import Any


def intent(ctx: dict[str, Any]) -> dict[str, Any]:
    from gaia.services.intent.keywords import classify

    text = str(ctx.get("text") or "").lower()
    words = set(re.findall(r"[a-z0-9_]+", text))
    goal, top2, _ = classify(text)
    refs = list(ctx.get("explicit") or [])
    for c in ctx.get("candidates") or []:
        names = [str(c.get("label") or ""), *[str(b) for b in c.get("business_names") or []]]
        hit = any(
            n and (n.lower() in text or set(re.findall(r"[a-z0-9_]+", n.lower())) <= words) for n in names
        )
        if hit and c["ref"] not in refs:
            refs.append(c["ref"])
    return {
        "goal_type": goal.value,
        "objects": [{"ref": r} for r in refs[:20]],
        "summary": str(ctx.get("text") or "")[:120],
        "clarification": f"Do you want to {top2[0].value} or {top2[1].value}?" if top2 else None,
        "confidence": 0.8 if goal.value != "unclear" else 0.3,
    }
