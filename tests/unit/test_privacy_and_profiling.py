from __future__ import annotations

from gaia.domain.assets import ColumnSchema
from gaia.domain.config import PrivacyConfig
from gaia.services.masking import column_is_sensitive, mask_top_values, mask_value
from gaia.services.profiling import pattern_shape


def test_pattern_shape() -> None:
    assert pattern_shape("AB-1234") == "AA-9999"
    assert pattern_shape("john@x.io") == "aaaa@a.aa"
    assert pattern_shape("2024-01-31") == "9999-99-99"
    assert pattern_shape(None) is None


def test_values_masked_by_regex_even_in_plain_columns() -> None:
    p = PrivacyConfig()
    assert mask_value("call 555-123-4567", sensitive_column=False, privacy=p) == "aaaa 999-999-9999"
    assert mask_value("123-45-6789", sensitive_column=False, privacy=p) == "999-99-9999"
    assert mask_value("ann@example.com", sensitive_column=False, privacy=p) == "aaa@aaaaaaa.aaa"
    assert mask_value("GOLD", sensitive_column=False, privacy=p) == "GOLD"


def test_sensitive_columns() -> None:
    p = PrivacyConfig()
    assert column_is_sensitive(ColumnSchema(name="X", data_type="string", tags={"pii": "email"}), p)
    assert column_is_sensitive(ColumnSchema(name="FST_NM", data_type="string"), p)
    assert column_is_sensitive(ColumnSchema(name="ADDR_LN1", data_type="string"), p)
    assert column_is_sensitive(ColumnSchema(name="X", data_type="string"), p, approved_semantic_type="name")
    assert column_is_sensitive(ColumnSchema(name="CTY", data_type="string"), p)
    assert column_is_sensitive(ColumnSchema(name="ZIP5", data_type="string"), p)
    assert not column_is_sensitive(ColumnSchema(name="MBR_STS_CD", data_type="string"), p)
    assert not column_is_sensitive(ColumnSchema(name="CAPACITY", data_type="int"), p)


def test_sample_limits_and_collapse() -> None:
    p = PrivacyConfig(max_sample_values=3, max_value_chars=5)
    vals = [{"value": f"Name{i}", "count": 1} for i in range(10)]
    out = mask_top_values(vals, sensitive_column=True, privacy=p)
    assert out == [{"value": "Aaaa9", "count": 3}]  # masked to one shape, counts merged, only 3 used
    out = mask_top_values([{"value": "abcdefgh", "count": 2}], sensitive_column=False, privacy=p)
    assert out == [{"value": "abcde", "count": 2}]
