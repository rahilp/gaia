"""Review notifications (spec M5): after a job proposes items, one message to the review webhook saying who has
new work, with a link to the app. Same transport as incident alerts: a webhook URL (Teams, Slack, mail relay).
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.quality.notify import Sender, post_json
from gaia.services.settings import resolve_secret

log = logging.getLogger(__name__)


def review_digest(g: Gaia, since: str) -> str | None:
    """Text for items that started waiting for review at or after ``since`` (ISO time), or None if none."""
    if not g.store.table_exists(items.QUEUE_VIEW):
        return None
    rows = [r for r in g.store.select(items.QUEUE_VIEW) if str(r.get("proposed_at") or "") >= since]
    if not rows:
        return None
    who = Counter(str(r.get("assigned_to") or r.get("assigned_role") or "unassigned") for r in rows)
    kinds = Counter(str(r["item_type"]).replace("_", " ") for r in rows)
    lines = [
        f"GAIA has {len(rows)} new item(s) to review: "
        + ", ".join(f"{n} {k}" for k, n in kinds.most_common())
    ]
    lines += [f"- {name}: {n}" for name, n in who.most_common()]
    if g.cfg.databricks.app_url:
        lines.append(f"Open the review queue: {g.cfg.databricks.app_url.rstrip('/')}/review-queue")
    return "\n".join(lines)


def notify_review(g: Gaia, since: str, *, sender: Sender | None = None) -> bool:
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url:
        return False
    text = review_digest(g, since)
    if not text:
        return False
    try:
        (sender or post_json)(url, {"text": text})
        return True
    except Exception as e:  # a notification never fails the job
        log.warning("review notification failed: %s", e)
        return False


def after_job(g: Gaia, started: Any, sender: Sender | None = None) -> None:
    notify_review(g, started.isoformat() if hasattr(started, "isoformat") else str(started), sender=sender)
