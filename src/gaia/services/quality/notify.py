"""Incident notifications (spec 9.7 step 4). v1: one webhook URL from config (Teams, Slack or a mail relay)."""

from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Callable
from typing import Any

from gaia.services.container import Gaia
from gaia.services.settings import resolve_secret

log = logging.getLogger(__name__)

Sender = Callable[[str, dict[str, Any]], None]


def post_json(url: str, payload: dict[str, Any]) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def message(inc: dict[str, Any]) -> str:
    return (
        f"Gaia found a data quality problem in {inc['asset_id']}. {inc['summary']}\n"
        f"Likely cause: {inc['likely_cause']}\nWhat to do: {inc['suggested_action']}"
    )


def notify_incident(g: Gaia, inc: dict[str, Any], *, sender: Sender | None = None) -> bool:
    url = resolve_secret(g.runtime, g.cfg.quality.notify_webhook)
    if not url:
        return False
    try:
        (sender or post_json)(url, {"text": message(inc)})
        return True
    except Exception as e:  # a notification failure never fails the monitor
        log.warning("incident notification failed: %s", e)
        return False
