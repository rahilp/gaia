"""An embedding endpoint that is busy leaves a signal out; it doesn't make every column a poor match (D-251)."""

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.config import MappingConfig
from gaia.services.mapping.candidates import SourceColumn, retrieve


class Busy:
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise TimeoutError


class Same:
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] for _ in texts]


def _score(gateway: Any) -> tuple[float, list[str]]:
    col = SimpleNamespace(
        name="on_time_rate", type="double", description="", business_key=False, listed_values=lambda: []
    )
    project: Any = SimpleNamespace(project_id="p", model=SimpleNamespace(columns=[col]))
    g: Any = SimpleNamespace(cfg=SimpleNamespace(mapping=MappingConfig()))
    source = SourceColumn("c.s.t", "t", "on_time_flag", "double", {"business_name": "On Time Rate"}, None)
    found = retrieve(g, gateway, project, [source])["on_time_rate"][0]
    return found.score, found.evidence


def test_a_missing_similarity_does_not_count_against_a_column():
    score, evidence = _score(Busy())
    assert score == pytest.approx(1.0)
    assert not any("similarity" in e for e in evidence)
    assert any("description similarity 1.00" in e for e in _score(Same())[1])
