"""Gaia brand assets (D-067). Rules: docs/brand/README.md. Size by height only; never alter the files."""

from __future__ import annotations

import base64
from functools import cache
from importlib import resources

PRODUCT = "Gaia"
PAGE_TITLE = "Gaia by Insight Global"
ASSETS = (
    "gaia-logo-reversed.svg",
    "gaia-logo.svg",
    "gaia-icon-reversed.svg",
    "gaia-icon.svg",
    "gaia-icon.png",
)

SIDEBAR_LOGO_PX = 33  # the icon is then 28 px
COLLAPSED_ICON_PX = 28
MIN_LOGO_PX = 28  # below this, use the icon alone
MIN_ICON_PX = 16


@cache
def asset(name: str) -> bytes:
    if name not in ASSETS:
        raise KeyError(f"{name} isn't a Gaia brand asset")
    return resources.files("gaia.ui").joinpath("assets", name).read_bytes()


@cache
def data_uri(name: str) -> str:
    mime = "image/svg+xml" if name.endswith(".svg") else "image/png"
    return f"data:{mime};base64,{base64.b64encode(asset(name)).decode()}"


@cache
def aspect(name: str) -> float:
    """Width over height, from the SVG's viewBox."""
    head = asset(name)[:400].decode()
    box = head.split('viewBox="', 1)[1].split('"', 1)[0].split()
    return float(box[2]) / float(box[3])


def page_icon() -> object:
    from io import BytesIO

    from PIL import Image

    return Image.open(BytesIO(asset("gaia-icon.png")))


def mark(height: int, *, on_dark: bool = False, alt: str = PAGE_TITLE) -> str:
    """Logo at 28 px and up, icon alone below that."""
    if height >= MIN_LOGO_PX:
        name = "gaia-logo-reversed.svg" if on_dark else "gaia-logo.svg"
    else:
        height = max(height, MIN_ICON_PX)
        name = "gaia-icon-reversed.svg" if on_dark else "gaia-icon.svg"
    return f'<img class="gaia-mark" src="{data_uri(name)}" alt="{alt}" style="height:{height}px;width:auto">'
