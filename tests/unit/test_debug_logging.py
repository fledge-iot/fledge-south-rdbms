"""DEBUG logging of the poll query with {start}/{end} substituted.

A window that does not overlap the data produces zero readings and no error:
the query runs, matches nothing, the watermark never advances. Nothing in the
logs said what window was tried. These tests cover the DEBUG trail that answers
it, and pin the rule that the rendering is display-only - the driver must still
receive bound parameters (invariant 1).
"""
from __future__ import annotations

import logging
from datetime import datetime

import pytest

from fakes import FakeAdapter, FakeConnection, FakeCursor, make_description
from python.fledge.plugins.south.rdbms.engine import render_bound_sql
from test_engine import conn_with, make_engine

SQL = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"


# --- the renderer ------------------------------------------------------------

def test_renders_values_in_bind_order():
    sql = "SELECT * FROM t WHERE ts > ? AND ts <= ?"
    rendered = render_bound_sql(
        sql, [datetime(2026, 8, 3, 22, 44), datetime(2026, 8, 3, 22, 49)]
    )

    assert rendered == (
        "SELECT * FROM t WHERE ts > '2026-08-03 22:44:00' "
        "AND ts <= '2026-08-03 22:49:00'"
    )
    assert "?" not in rendered


def test_collapses_whitespace_onto_one_line():
    """Multi-line SQL from the UI must not break a syslog line into fragments."""
    rendered = render_bound_sql("SELECT a\n  FROM t\n  WHERE x > ?", [1])

    assert rendered == "SELECT a FROM t WHERE x > 1"
    assert "\n" not in rendered


@pytest.mark.parametrize("value,expected", [
    (None, "NULL"),
    (42, "42"),
    (1.5, "1.5"),
    (True, "1"),
    ("plain", "'plain'"),
    ("O'Brien", "'O''Brien'"),          # quote doubled, as SQL would need
    (datetime(2026, 8, 3, 22, 44), "'2026-08-03 22:44:00'"),
])
def test_literal_rendering(value, expected):
    assert render_bound_sql("SELECT ?", [value]) == "SELECT " + expected


def test_extra_placeholders_are_left_alone():
    """Fewer params than '?' must not raise - this runs inside a log call."""
    assert render_bound_sql("SELECT ? , ?", [1]) == "SELECT 1 , ?"


# --- the engine's debug trail ------------------------------------------------

def test_debug_log_shows_the_substituted_window(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    desc = make_description("FLEDGE_TS", "flow")
    adapter = FakeAdapter(connection=conn_with(desc, [(datetime(2026, 7, 12, 16, 58), 1.5)]))
    engine = make_engine(adapter, SQL, tmp_path / "wm.json", watermark_type="datetime")

    engine.poll()

    query_lines = [r.getMessage() for r in caplog.records if "poll query" in r.getMessage()]
    assert len(query_lines) == 1
    # wall clock is pinned at 17:00 UTC, overlap 300s
    assert "ts > '2026-07-12 16:55:00'" in query_lines[0]
    assert "ts <= '2026-07-12 17:00:00'" in query_lines[0]


def test_debug_log_reports_row_and_reading_counts(tmp_path, caplog):
    """Distinguishes 'matched nothing' from 'matched but mapped to nothing'."""
    caplog.set_level(logging.DEBUG)
    desc = make_description("FLEDGE_TS", "flow")
    rows = [(datetime(2026, 7, 12, 16, 58), None)]  # NULL -> no datapoint -> no reading
    adapter = FakeAdapter(connection=conn_with(desc, rows))
    engine = make_engine(adapter, SQL, tmp_path / "wm.json", watermark_type="datetime")

    assert engine.poll() == []

    text = caplog.text
    assert "fetched 1 row(s)" in text
    assert "mapped 1 row(s) -> 0 reading(s)" in text


def test_execution_still_binds_parameters(tmp_path, caplog):
    """Invariant 1: the log renders values, the driver still gets them bound."""
    caplog.set_level(logging.DEBUG)
    cursor = FakeCursor(make_description("FLEDGE_TS", "flow"),
                        [(datetime(2026, 7, 12, 16, 58), 1.5)])
    adapter = FakeAdapter(connection=FakeConnection(cursor))
    engine = make_engine(adapter, SQL, tmp_path / "wm.json", watermark_type="datetime")

    engine.poll()

    executed_sql, params = cursor.executed[0]
    assert executed_sql.count("?") == 2          # still parameterized
    assert "2026-07-12" not in executed_sql      # no value reached the SQL text
    assert len(params) == 2 and all(isinstance(p, datetime) for p in params)


def test_nothing_logged_when_debug_is_off(tmp_path, caplog):
    """At INFO the per-poll trail must be silent - this runs once a second."""
    caplog.set_level(logging.INFO)
    desc = make_description("FLEDGE_TS", "flow")
    adapter = FakeAdapter(connection=conn_with(desc, [(datetime(2026, 7, 12, 16, 58), 1.5)]))
    engine = make_engine(adapter, SQL, tmp_path / "wm.json", watermark_type="datetime")

    engine.poll()

    assert "poll query" not in caplog.text
    assert "fetched" not in caplog.text
