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
        f"GAIA has {len(rows)} new item{'' if len(rows) == 1 else 's'} to review: "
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


def audit_ack_notice(g: Gaia, accepted: list[Any], *, sender: Sender | None = None) -> bool:
    """Audit findings accepted since the last check (D-104): an outside record of every acknowledgement."""
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url or not accepted:
        return False
    lines = [f"GAIA audit: {len(accepted)} finding(s) were accepted since the last check."]
    lines += [f"- {f.detail} Accepted by {f.acked_by}." for f in accepted[:5]]
    if len(accepted) > 5:
        lines.append(f"- and {len(accepted) - 5} more: see Audit → Integrity in the app.")
    try:
        (sender or post_json)(url, {"text": "\n".join(lines)})
        return True
    except Exception as e:
        log.warning("audit notice failed: %s", e)
        return False


def audit_alert(g: Gaia, result: Any, *, sender: Sender | None = None) -> bool:
    """A failed audit check (D-104) to the review webhook, with the latest seal hash as an outside copy."""
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url:
        return False
    bad = result.failures
    lines = [f"GAIA audit check failed: {len(bad)} problem(s)."]
    lines += [f"- {f.detail}" for f in bad[:5]]
    if len(bad) > 5:
        lines.append(f"- and {len(bad) - 5} more: see Audit → Integrity in the app.")
    lines.append(f"Latest seal: {result.last_seal_hash}")
    try:
        (sender or post_json)(url, {"text": "\n".join(lines)})
        return True
    except Exception as e:  # a notification never hides the failure: the run still fails
        log.warning("audit alert failed: %s", e)
        return False


def critical(g: Gaia, text: str, *, sender: Sender | None = None) -> bool:
    """A critical platform problem (D-131) to the review webhook when no incident table can carry it."""
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url:
        return False
    try:
        (sender or post_json)(url, {"text": f"GAIA critical: {text}"})
        return True
    except Exception as e:
        log.warning("critical alert failed: %s", e)
        return False


def settings_notice(
    g: Gaia, section: str, keys: list[str], actor: str, note: str, *, sender: Sender | None = None
) -> bool:
    """An admin changed audit settings that can clear findings (D-155): an outside record of the change."""
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url or not keys:
        return False
    text = f"GAIA audit: {actor} changed {section} {', '.join(keys)} in the app. Note: {note or '(none)'}"
    try:
        (sender or post_json)(url, {"text": text})
        return True
    except Exception as e:
        log.warning("settings notice failed: %s", e)
        return False


def test_message(g: Gaia, url: str, who: str, *, sender: Sender | None = None) -> None:
    """One message that shows a webhook works. Raises when it can't be sent."""
    text = f"GAIA: this is a test from {who}. Messages from GAIA will arrive here."
    if g.cfg.databricks.app_url:
        text += f"\nOpen GAIA: {g.cfg.databricks.app_url.rstrip('/')}"
    (sender or post_json)(url, {"text": text})


def release_ask(g: Gaia, pipeline: str, who: str, note: str, *, sender: Sender | None = None) -> bool:
    """An engineer asks a second one to deploy a pipeline (D-179), to the review webhook."""
    url = resolve_secret(g.runtime, g.cfg.databricks.notify_webhook)
    if not url:
        return False
    text = f"GAIA: {who} asks a second engineer to release {pipeline} to production."
    if note:
        text += f" Note: {note}"
    if g.cfg.databricks.app_url:
        text += f"\nOpen it: {g.cfg.databricks.app_url.rstrip('/')}/pipelines"
    try:
        (sender or post_json)(url, {"text": text})
        return True
    except Exception as e:
        log.warning("release ask notification failed: %s", e)
        return False
