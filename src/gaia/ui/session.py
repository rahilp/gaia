"""Building GAIA for the app and working out who is signed in (spec 12.2).

On Databricks the app reads and writes GAIA's tables and customer data through a SQL warehouse as the app's
service principal, and attributes every decision to the user the Apps platform forwards in ``X-Forwarded-Email``
(auth method ``databricks_headers``, D-110). The forwarded user token is used only to list the user's groups.
Locally (the demo) there is no sign-in, so the sidebar picks who to act as; those rows are ``local_unverified``.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Mapping
from typing import Any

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

    g = build_databricks(cfg)  # no Spark in the app: a SQL warehouse as the app's service principal
    with contextlib.suppress(
        Exception
    ):  # before setup, or no permission: each table is looked up when needed
        g.store.look_up_tables()  # type: ignore[attr-defined]
    g.store = SnapshotStore(g.store)  # a page reads each thing once, side by side (D-201)
    return g


def behind_apps_proxy() -> bool:
    """True inside Databricks Apps, whose proxy sets the forwarded headers; anywhere else a client can."""
    return bool(os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("DATABRICKS_APP_PORT"))


def databricks_actor(headers: Mapping[str, str], groups_for: Any = None) -> Actor:
    """The signed-in user from ``X-Forwarded-Email`` (trimmed, lower case); refused without it. ``groups_for(token)``
    lists their groups (for group roles); a failed lookup is logged and the user carries on with none."""
    name = (_get(headers, "X-Forwarded-Email") or "").strip().lower()
    if not name:
        raise PermissionError(NO_EMAIL)
    groups: list[str] = []
    token = _get(headers, TOKEN_HEADER)
    if token and groups_for is not None:
        try:
            groups = list(groups_for(token))
        except Exception as e:  # group roles don't apply this time; the user's own roles still do
            log.warning("group lookup failed for %s: %s", name, scrub_error(e))
            groups = []
    return Actor(name=name, groups=groups)


def user_groups(host: str, token: str) -> list[str]:
    """The signed-in user's groups, read with their own token (user authorization)."""
    from databricks.sdk import WorkspaceClient

    me = WorkspaceClient(host=host, token=token, auth_type="pat").current_user.me()
    return sorted(str(g.display) for g in (me.groups or []) if getattr(g, "display", None))
