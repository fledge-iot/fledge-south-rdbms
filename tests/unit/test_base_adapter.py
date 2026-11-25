"""Placeholder translation and paramstyle handling (adapters/base.py)."""
from __future__ import annotations

import pytest

from python.fledge.plugins.south.rdbms.adapters import base
from python.fledge.plugins.south.rdbms.adapters.base import DBAdapter, ErrorClass


class _Qmark(DBAdapter):
    paramstyle = "qmark"

    def connect(self, config):  # pragma: no cover - not used here
        raise NotImplementedError

    def normalize_value(self, value):  # pragma: no cover
        return value

    def classify_error(self, exc):  # pragma: no cover
        return ErrorClass.TRANSIENT

    def inject_row_limit(self, sql, n):  # pragma: no cover
        return None


def test_prepare_translates_placeholders_to_qmark():
    adapter = _Qmark()
    prepared = adapter.prepare("SELECT * FROM t WHERE ts > {start} AND ts <= {end}")
    assert prepared.sql == "SELECT * FROM t WHERE ts > ? AND ts <= ?"
    assert prepared.param_order == ["start", "end"]
    assert prepared.has_placeholders is True


def test_prepare_is_case_insensitive_and_orders_by_occurrence():
    adapter = _Qmark()
    prepared = adapter.prepare("WHERE ts <= {END} AND ts > {Start}")
    assert prepared.param_order == ["end", "start"]


def test_prepare_repeated_placeholder_binds_each_occurrence():
    adapter = _Qmark()
    prepared = adapter.prepare("WHERE a > {start} OR b > {start}")
    assert prepared.sql == "WHERE a > ? OR b > ?"
    assert prepared.param_order == ["start", "start"]
    assert prepared.bind_sequence({"start": 5}) == [5, 5]


def test_prepare_no_placeholders_is_snapshot():
    adapter = _Qmark()
    prepared = adapter.prepare("SELECT tank, level FROM tanks")
    assert prepared.has_placeholders is False
    assert prepared.param_order == []
    assert prepared.bind_sequence({}) == []


def test_prepare_leaves_unrelated_braces_untouched():
    adapter = _Qmark()
    prepared = adapter.prepare("SELECT '{ not a placeholder }' AS c WHERE ts > {start}")
    assert "{ not a placeholder }" in prepared.sql
    assert prepared.param_order == ["start"]


def test_bind_sequence_orders_values_by_param_order():
    adapter = _Qmark()
    prepared = adapter.prepare("WHERE ts <= {end} AND ts > {start}")
    assert prepared.bind_sequence({"start": 1, "end": 2}) == [2, 1]


def test_parameter_names_dedupes_preserving_order():
    assert list(base.parameter_names("{end} {start} {end}")) == ["end", "start"]
    assert list(base.parameter_names("no placeholders")) == []


@pytest.mark.parametrize(
    "style,expected",
    [
        ("qmark", "SELECT ? , ?"),
        ("format", "SELECT %s , %s"),
        ("numeric", "SELECT :1 , :2"),
    ],
)
def test_marker_supports_multiple_paramstyles(style, expected):
    class _A(_Qmark):
        pass

    adapter = _A()
    adapter.paramstyle = style
    prepared = adapter.prepare("SELECT {start} , {end}")
    assert prepared.sql == expected


def test_marker_rejects_unknown_paramstyle():
    adapter = _Qmark()
    adapter.paramstyle = "bogus"
    with pytest.raises(ValueError):
        adapter.prepare("SELECT {start}")
