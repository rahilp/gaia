"""Review notifications: one digest per proposing job, only when a webhook is set."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from gaia.domain import load_config
from gaia.services.container import Gaia
from gaia.services.notify import notify_review, review_digest


def _g(store) -> Gaia:
    import conftest

    cfg = load_config(conftest.DEMO_CONFIG)
    return Gaia(
        cfg=cfg, store=store, engine=None, collector=None, publisher=None, runtime=None, llm_backend=None
    )  # type: ignore[arg-type]


def _item(store, mid: str, owner: str, role: str, status: str = "needs_owner") -> None:
    store.insert(
        "gaia_column_meanings",
        [
            {
                "meaning_id": mid,
                "asset_id": "c.s.t",
                "column_name": mid,
                "business_name": "X",
                "description": "d",
                "status": status,
                "confidence": 0.4,
                "assigned_role": role,
                "assigned_to": owner,
                "proposed_at": datetime.now(UTC),
                "version": 1,
                "is_current": True,
            }
        ],
    )


def test_digest_names_assignees_and_links_app(store) -> None:
    g = _g(store)
    since = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    assert review_digest(g, since) is None
    _item(store, "a", "ops@x.example", "owner")
    _item(store, "b", "ops@x.example", "owner")
    _item(store, "c", "", "engineer", "proposed")
    g.cfg.databricks.app_url = "https://gaia-review.example/"
    text = review_digest(g, since) or ""
    assert text.startswith("GAIA has 3 new item(s) to review: 3 column meaning")
    assert "- ops@x.example: 2" in text and "- engineer: 1" in text
    assert text.endswith("https://gaia-review.example/review-queue")
    sent: list[tuple[str, dict]] = []
    assert not notify_review(g, since, sender=lambda u, p: sent.append((u, p)))  # no webhook configured
    g.cfg.databricks.notify_webhook = "https://hooks.example/x"
    assert notify_review(g, since, sender=lambda u, p: sent.append((u, p)))
    assert sent[0][0] == "https://hooks.example/x" and "3 new" in sent[0][1]["text"]
    assert not notify_review(g, datetime.now(UTC).isoformat(), sender=lambda u, p: sent.append((u, p)))


def test_failed_send_never_raises(store) -> None:
    g = _g(store)
    g.cfg.databricks.notify_webhook = "https://hooks.example/x"
    _item(store, "a", "ops@x.example", "owner")

    def boom(url: str, payload: dict) -> None:
        raise OSError("down")

    assert notify_review(g, "2000-01-01", sender=boom) is False
