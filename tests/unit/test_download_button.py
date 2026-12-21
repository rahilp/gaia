"""A download the user may not make shows why, and doesn't break the page."""

from __future__ import annotations

from unittest.mock import Mock

import pytest


@pytest.mark.parametrize(
    "reason,shown", [("Only engineers can export.", "Only engineers can export."), (None, "Tip")]
)
def test_disabled_download_shows_the_reason_instead_of_the_help(reason, shown) -> None:
    pytest.importorskip("streamlit")
    from gaia.ui.screens import _download

    target = Mock()
    _download(target, "Get", lambda: b"", "a.txt", "text/plain", key="k", disabled_reason=reason, help="Tip")
    kw = target.download_button.call_args.kwargs
    assert kw["help"] == shown and kw["disabled"] is bool(reason)
