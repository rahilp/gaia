"""Gaia brand assets ship in the package and drive the page config and sidebar mark."""

from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from gaia.ui import brand
from gaia.ui.theme import brand_css

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("name", brand.ASSETS)
def test_assets_load_from_the_package(name: str) -> None:
    assert brand.asset(name)


def test_unknown_asset_is_refused() -> None:
    with pytest.raises(KeyError):
        brand.asset("sheet.png")


def test_page_config_uses_the_icon() -> None:
    from gaia.ui.screens import page_config

    cfg = page_config()
    assert cfg["page_title"] == "Gaia by Insight Global"
    assert isinstance(cfg["page_icon"], Image.Image)


def test_sidebar_logo_is_33px_and_keeps_its_shape() -> None:
    css = brand_css()
    assert "height: 33px" in css and "aspect-ratio" in css and "gaia-logo-reversed" not in css
    assert "data:image/svg+xml" in css


def test_mark_switches_to_icon_below_logo_minimum() -> None:
    assert "height:36px" in brand.mark(36).replace(" ", "")
    small = brand.mark(20)
    assert small != brand.mark(36) and "height:20px" in small.replace(" ", "")


def test_wheel_includes_assets(tmp_path: Path) -> None:
    out = subprocess.run(
        ["uv", "build", "--wheel", "-o", str(tmp_path), str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        pytest.skip(f"wheel build unavailable: {out.stderr[-200:]}")
    wheel = next(tmp_path.glob("*.whl"))
    names = set(zipfile.ZipFile(wheel).namelist())
    for a in brand.ASSETS:
        assert f"gaia/ui/assets/{a}" in names, a


def test_phone_menu_only_moves_up_and_down_and_keeps_room_above_the_logo() -> None:
    from gaia.ui.theme import CSS

    # a menu taller than the screen must scroll, not squeeze its header until the logo touches the top
    assert '[data-testid="stSidebarContent"] > * { flex-shrink: 0; }' in CSS
    # the close button's tap area stays inside the menu, or the menu can be dragged sideways
    assert '[data-testid="stSidebarCollapseButton"] button::after { inset: -10px -8px -10px -12px; }' in CSS
    phone = CSS.split("@media (max-width: 768px)", 1)[1]
    assert "touch-action: pan-y pinch-zoom" in phone and "position: sticky; top: 0" in phone
