"""Fake ``help_answer`` answers: the first sentences of the first passage, as a model that only reads would."""

from __future__ import annotations

import re
from typing import Any

ASIDE = {"what", "when", "where", "which", "does", "this", "that", "with", "have", "from", "gaia"}


def help_answer(ctx: dict[str, Any]) -> dict[str, Any]:
    asked = {w for w in re.findall(r"[a-z]{4,}", str(ctx.get("question") or "").lower())} - ASIDE
    for p in ctx.get("passages") or []:
        text = f"{p['title']} {p['text']}".lower()
        if any(w[:6] in text for w in asked):
            first = re.split(r"(?<=[.!?])\s+", str(p["text"]).split("\n")[0])[:4]
            return {"found": True, "answer": " ".join(first), "used": [p["id"]]}
    return {"found": False, "answer": "", "used": []}
