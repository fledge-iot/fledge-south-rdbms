"""Fixed-width CHAR/NCHAR padding must not leak into asset or datapoint names.

A ``NCHAR(10)`` column holding 'Line-001' returns 'Line-001  ' - the database
blank-pads to the declared width. Left alone, that padding became part of the
asset name, and the damage was invisible: Fledge writes the padded name into
``statistics`` but the trimmed name into ``asset_tracker``, so the South page
looked up 'LINE-001', missed 'LINE-001  ', and displayed a reading count of 0
while the assets and datapoints showed up normally.

Users could work around it with ``RTRIM(asset)`` in their SQL, but every user
of every fixed-width column would have to know that. The mapper strips it now.

Only *names* are stripped - asset names and narrow-mode datapoint names. String
**values** are passed through verbatim, because trailing whitespace in a value
may be real data and the plugin's contract is full-fidelity strings (DESIGN §6).
"""
from __future__ import annotations

from datetime import datetime

from fakes import FakeAdapter, make_description
from python.fledge.plugins.south.rdbms import rowmapper

ADAPTER = FakeAdapter()
TS = datetime(2026, 8, 3, 19, 55, 30)


def map_rows(description, rows, **kwargs):
    schema = rowmapper.detect_schema(description, kwargs.pop("mode", "auto"))
    return rowmapper.map_rows(schema, rows, ADAPTER, **kwargs)


# --- wide mode: the asset name ----------------------------------------------

def test_padded_asset_name_is_stripped():
    """NCHAR(10) 'Line-001  ' must become the asset 'Line-001'."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "temperature")
    result = map_rows(desc, [(TS, "Line-001  ", 1.5)])

    assert [r["asset"] for r in result.readings] == ["Line-001"]


def test_asset_of_only_spaces_falls_back_to_the_configured_name():
    """An all-blank CHAR column must not produce an empty asset name."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "temperature")
    result = map_rows(desc, [(TS, "          ", 1.5)], asset_name="fallback")

    assert [r["asset"] for r in result.readings] == ["fallback"]


def test_leading_whitespace_in_an_asset_name_is_preserved():
    """Only trailing padding is a database artifact; a leading space is data."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "temperature")
    result = map_rows(desc, [(TS, " Line-001  ", 1.5)])

    assert [r["asset"] for r in result.readings] == [" Line-001"]


def test_unpadded_asset_names_are_untouched():
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "temperature")
    result = map_rows(desc, [(TS, "Line-001", 1.5)])

    assert [r["asset"] for r in result.readings] == ["Line-001"]


# --- narrow mode: the datapoint name ----------------------------------------

def test_padded_datapoint_name_is_stripped():
    """A fixed-width tag column would otherwise register padded datapoints."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "FLEDGE_DP", "FLEDGE_VALUE")
    result = map_rows(desc, [
        (TS, "reactor1", "temp      ", "75.2"),
        (TS, "reactor1", "ph        ", "7.1"),
    ])

    assert len(result.readings) == 1
    assert result.readings[0]["readings"] == {"temp": 75.2, "ph": 7.1}


def test_datapoint_name_of_only_spaces_is_skipped():
    """A blank tag cannot name a datapoint, so the row is dropped."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "FLEDGE_DP", "FLEDGE_VALUE")
    result = map_rows(desc, [
        (TS, "reactor1", "          ", "75.2"),
        (TS, "reactor1", "ph", "7.1"),
    ])

    assert len(result.readings) == 1
    assert result.readings[0]["readings"] == {"ph": 7.1}


def test_padding_does_not_split_one_datapoint_into_two():
    """'temp' and 'temp      ' are the same tag and must land in one reading."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "FLEDGE_DP", "FLEDGE_VALUE")
    result = map_rows(desc, [
        (TS, "reactor1", "temp", "75.2"),
        (TS, "reactor1", "temp      ", "76.4"),
    ])

    assert list(result.readings[0]["readings"]) == ["temp"]


def test_padded_asset_groups_with_its_unpadded_twin():
    """Otherwise the same physical asset pivots into two separate readings."""
    desc = make_description("FLEDGE_TS", "FLEDGE_ASSET", "FLEDGE_DP", "FLEDGE_VALUE")
    result = map_rows(desc, [
        (TS, "reactor1  ", "temp", "75.2"),
        (TS, "reactor1", "ph", "7.1"),
    ])

    assert len(result.readings) == 1
    assert result.readings[0]["asset"] == "reactor1"
    assert result.readings[0]["readings"] == {"temp": 75.2, "ph": 7.1}


# --- values are NOT stripped -------------------------------------------------

def test_string_datapoint_values_keep_their_whitespace():
    """Values are data, not identifiers - full-fidelity strings (DESIGN §6)."""
    desc = make_description("FLEDGE_TS", "run_state")
    result = map_rows(desc, [(TS, "RUN  ")])

    assert result.readings[0]["readings"] == {"run_state": "RUN  "}
