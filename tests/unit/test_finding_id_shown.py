"""A finding's id reaches the screen unmasked, whatever digits its hash holds; other text is still scrubbed."""

from __future__ import annotations

import pytest

from gaia.services.audit_view import _finding_text


@pytest.mark.parametrize("fid", ["ea4bc34530681222", "5551234567890123", "abcdefabcdefabcd"])
def test_finding_ids_are_kept(fid) -> None:
    assert _finding_text("finding_id", fid) == fid


@pytest.mark.parametrize("text", ["5551234567", "+1 555-123-4567", "ph5551234567", "ana@x.example"])
def test_real_values_are_still_masked(text) -> None:
    for key in ("finding_id", "subject", "detail", "acked_by"):
        assert text not in _finding_text(key, text)
    assert "ea4bc34530681222" not in _finding_text(
        "detail", "ea4bc34530681222"
    )  # only the id field is exempt
