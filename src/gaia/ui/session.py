"""Building GAIA for the app and working out who is signed in (spec 12.2).

On Databricks the app reads and writes GAIA's tables and customer data through a SQL warehouse as the app's
service principal, and attributes every decision to the user the Apps platform forwards in ``X-Forwarded-Email``
(auth method ``databricks_headers``, D-110). The forwarded user token is used only to list the user's groups.
Locally (the demo) there is no sign-in, so the sidebar picks who to act as; those rows are ``local_unverified``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain.config import GaiaConfig, load_config
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.services.container import Gaia

log = logging.getLogger(__name__)
# Only the email identifies the user: other headers could record a different id for the same person (D-149).
USER_HEADERS = ("X-Forwarded-Email",)
NO_EMAIL = (
    "no signed-in user email: Gaia needs the X-Forwarded-Email header Databricks Apps forwards. "
    "Open Gaia through its Databricks App URL."
)
TOKEN_HEADER = "X-Forwarded-Access-Token"


def _get(headers: Mapping[str, str], name: str) -> str | None:
    for k, v in headers.items():
        if k.lower() == name.lower() and v:
            return str(v)
    return None


def config_from_env() -> GaiaConfig:
    """``GAIA_CONFIG``, else ``gaia.yaml`` next to the app (``make app-stage`` copies it there)."""
    cfg = load_config(os.environ.get("GAIA_CONFIG") or "gaia.yaml")
    if os.environ.get("GAIA_CATALOG"):
        cfg.state.catalog = os.environ["GAIA_CATALOG"]
    if os.environ.get("GAIA_SCHEMA"):
        cfg.state.schema_ = os.environ["GAIA_SCHEMA"]
    if os.environ.get("DATABRICKS_WAREHOUSE_ID"):
        cfg.databricks.warehouse_id = os.environ["DATABRICKS_WAREHOUSE_ID"]
    for env, attr in (("GAIA_CHAT_ENDPOINT", "chat_endpoint"), ("GAIA_EMBED_ENDPOINT", "embed_endpoint")):
        if os.environ.get(env):
            setattr(cfg.llm, attr, os.environ[env])
    return cfg


def build_app_gaia(cfg: GaiaConfig) -> Gaia:
    if cfg.adapter == "local":
        from gaia.factory import build_local
        from gaia.services.snapshot import SnapshotStore

        data = os.environ.get("GAIA_DATA_DIR")
        if not data:
            raise SystemExit("GAIA_DATA_DIR is required for the local adapter (gaia ... app sets it)")
        g = build_local(cfg, data, os.environ.get("GAIA_STATE", ".gaia/state.db"))
        g.store = SnapshotStore(g.store)  # the same reads as on Databricks, so the demo shows what it shows
        return g
    from gaia.factory import build_databricks
    from gaia.services.snapshot import SnapshotStore
    from gaia.ui import first_reads

    def wrap(store: StateStore) -> StateStore:  # a page reads each thing once, side by side (D-204)
        snap = SnapshotStore(store)
        snap.start(first_reads.start)
        return snap

    return build_databricks(cfg, wrap=wrap)  # no Spark in the app: a SQL warehouse as its service principal


def behind_apps_proxy() -> bool:
    """True inside Databricks Apps, whose proxy sets the forwarded headers; anywhere else a client can."""
    return bool(os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("DATABRICKS_APP_PORT"))


def databricks_actor(
    headers: Mapping[str, str], groups_for: Any = None, kept: MutableMapping[str, Any] | None = None
) -> Actor:
    """The signed-in user from ``X-Forwarded-Email`` (trimmed, lower case); refused without it. ``groups_for(token)``
    lists their groups (for group roles); a failed lookup is logged and the user carries on with none, unless
    ``kept``, the browser session's memory, says it worked before: then their page has to be loaded again."""
    name = (_get(headers, "X-Forwarded-Email") or "").strip().lower()
    if not name:
        raise PermissionError(NO_EMAIL)
    groups: list[str] = []
    unread = False
    token = _get(headers, TOKEN_HEADER)
    if token and groups_for is not None:
        try:
            groups = list(groups_for(token))
        except Exception as e:  # group roles don't apply this time; the user's own roles still do
            log.warning("group lookup failed for %s: %s", name, scrub_error(e))
            groups, unread = [], True
    actor = Actor(name=name, groups=groups)
    return actor if kept is None else still_signed_in(actor, token, unread, kept)


class SignInExpired(PermissionError):
    """An open page's sign-in token has run out, so Gaia can't tell which groups the person is in any more."""


def still_signed_in(actor: Actor, token: str | None, unread: bool, kept: MutableMapping[str, Any]) -> Actor:
    """The token Databricks sends comes with the page and runs out after a while. Without groups, a person whose
    role comes from one would read that they have no access (D-270). ``kept``: this browser session's own memory
    of whether their groups could be read before; never the groups themselves, so leaving a group still counts."""
    if not unread:
        kept["_groups_read"] = bool(token)
        return actor
    if kept.get("_groups_read"):
        raise SignInExpired("Your sign-in on this page has expired.")
    return actor


_REFUSED = re.compile(r"\b40[13]\b|token|unauthenticated|unauthorized|permission|credential", re.I)
_last: dict[str, tuple[float, list[str]]] = {}  # by a hash of the token: when, and the groups Databricks gave
LAST_FOR = 1800.0


def user_groups(host: str, token: str, read: Callable[[str, str], list[str]] | None = None) -> list[str]:
    """The signed-in user's groups, read with their own token (user authorization). When Databricks doesn't answer
    or asks to slow down, the groups it gave for the same token in the last half hour still count, so a hiccup
    doesn't load the page again and lose what someone is typing. A refused token never falls back (D-270)."""
    key, now = hashlib.sha256(token.encode()).hexdigest(), time.monotonic()
    try:
        got = (read or _read_groups)(host, token)
    except Exception as e:
        at, before = _last.get(key, (0.0, None))
        if before is None or now - at > LAST_FOR or _REFUSED.search(f"{type(e).__name__} {e}"):
            raise
        log.warning("group lookup failed, the last answer is used: %s", scrub_error(e))
        return before
    for old in [k for k, (at, _) in _last.items() if now - at > LAST_FOR]:
        del _last[old]
    _last[key] = (now, got)
    return got


def _read_groups(host: str, token: str) -> list[str]:
    from databricks.sdk import WorkspaceClient

    me = WorkspaceClient(host=host, token=token, auth_type="pat").current_user.me()
    return sorted(str(g.display) for g in (me.groups or []) if getattr(g, "display", None))
