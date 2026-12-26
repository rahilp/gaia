"""A page written in a test puts its own functions in place of the app's. The next test gets the real ones back."""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _pages_as_they_were() -> Iterator[None]:
    was = {
        n: dict(vars(m)) for n, m in list(sys.modules.items()) if n.startswith("gaia.ui.") and m is not None
    }
    yield
    for name, before in was.items():
        now = vars(sys.modules[name]) if name in sys.modules else {}
        for k, v in before.items():
            if callable(v) and now.get(k) is not v:
                now[k] = v
