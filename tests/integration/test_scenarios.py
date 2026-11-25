"""Scenarios 1, 2, 3 and 6 (DESIGN §2) end-to-end against SQL Server 2022.

Each test creates its own synthetic table, drives the real plugin entry points,
and asserts on the readings a south service would hand to Fledge. Scenario
coverage here is the supported scope; the alias convention under test is
DESIGN §4.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from integration.helpers import ago, as_reading_ts, by_asset, datapoints

pytestmark = pytest.mark.integration


# --- scenario 1: wide, no asset column ---------------------------------------

def test_scenario1_wide_row_per_reading_asset_from_config(db, service, poll):
    """`ts, flow, pressure, temp` -> one reading per row, asset from config."""
    db.execute(
        "CREATE TABLE dbo.wide1 ("
        " ts DATETIME2(0) NOT NULL,"
        " flow FLOAT NULL,"
        " pressure DECIMAL(10,3) NULL,"
        " temp INT NULL)"
    )
    older, newer = ago(240), ago(120)
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?,?,?)", older, 1.5, 12.125, 70)
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?,?,?)", newer, 2.5, 13.250, 71)

    handle = service(
        assetName="tank1",
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, flow, pressure, temp FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts",
    )
    readings = poll(handle)

    assert [r["asset"] for r in readings] == ["tank1", "tank1"]
    assert [r["timestamp"] for r in readings] == [
        as_reading_ts(older), as_reading_ts(newer),
    ]
    assert datapoints(readings) == [
        {"flow": 1.5, "pressure": 12.125, "temp": 70},
        {"flow": 2.5, "pressure": 13.25, "temp": 71},
    ]
    # DECIMAL arrives as decimal.Decimal and must be normalized to float, not str.
    assert isinstance(readings[0]["readings"]["pressure"], float)


# --- scenario 2: wide with an asset column -----------------------------------

def test_scenario2_asset_column_overrides_config_asset(db, service, poll):
    """`FLEDGE_ASSET` names the asset per row; the config default is unused."""
    db.execute(
        "CREATE TABLE dbo.wide2 ("
        " ts DATETIME2(0) NOT NULL,"
        " unit NVARCHAR(50) NOT NULL,"
        " flow FLOAT NULL,"
        " pressure FLOAT NULL)"
    )
    stamp = ago(120)
    db.execute("INSERT INTO dbo.wide2 VALUES (?,?,?,?)", stamp, "UNIT-A", 1.0, 10.0)
    db.execute("INSERT INTO dbo.wide2 VALUES (?,?,?,?)", stamp, "UNIT-B", 2.0, 20.0)

    handle = service(
        assetName="unused-default",
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, unit AS FLEDGE_ASSET, flow, pressure FROM dbo.wide2"
            " WHERE ts > {start} AND ts <= {end} ORDER BY unit",
    )
    readings = poll(handle)

    grouped = by_asset(readings)
    assert sorted(grouped) == ["UNIT-A", "UNIT-B"]
    assert grouped["UNIT-A"][0]["readings"] == {"flow": 1.0, "pressure": 10.0}
    assert grouped["UNIT-B"][0]["readings"] == {"flow": 2.0, "pressure": 20.0}
    assert all(r["timestamp"] == as_reading_ts(stamp) for r in readings)


# --- scenario 3: narrow / EAV ------------------------------------------------

NARROW_DDL = (
    "CREATE TABLE dbo.narrow3 ("
    " ts DATETIME2(0) NOT NULL,"
    " asset NVARCHAR(50) NOT NULL,"
    " tag NVARCHAR(50) NOT NULL,"
    " value NVARCHAR(50) NULL)"
)


def seed_narrow(db, first, second):
    rows = [
        (first, "reactor1", "ph", "7.1"),
        (first, "reactor1", "temp", "75.2"),
        (first, "reactor2", "temp", "80.5"),
        (second, "reactor1", "temp", "76.4"),
    ]
    for row in rows:
        db.execute("INSERT INTO dbo.narrow3 VALUES (?,?,?,?)", *row)


def test_scenario3_narrow_pivots_rows_into_one_reading(db, service, poll):
    """Rows sharing (asset, ts) pivot into a single multi-datapoint reading."""
    db.execute(NARROW_DDL)
    first, second = ago(240), ago(120)
    seed_narrow(db, first, second)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, asset AS FLEDGE_ASSET, tag AS FLEDGE_DP,"
            " value AS FLEDGE_VALUE FROM dbo.narrow3"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts, asset, tag",
    )
    readings = poll(handle)

    # 4 rows -> 3 readings: (reactor1, first) absorbs both ph and temp.
    assert len(readings) == 3
    grouped = by_asset(readings)
    assert grouped["reactor1"][0]["readings"] == {"ph": 7.1, "temp": 75.2}
    assert grouped["reactor1"][0]["timestamp"] == as_reading_ts(first)
    assert grouped["reactor1"][1]["readings"] == {"temp": 76.4}
    assert grouped["reactor1"][1]["timestamp"] == as_reading_ts(second)
    assert grouped["reactor2"][0]["readings"] == {"temp": 80.5}
    # NVARCHAR values that look numeric become numbers (numeric_or_string).
    assert isinstance(grouped["reactor1"][0]["readings"]["temp"], float)


def test_scenario3_lowercase_aliases(db, service, poll):
    """Reserved aliases are matched case-insensitively."""
    db.execute(NARROW_DDL)
    first, second = ago(240), ago(120)
    seed_narrow(db, first, second)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS fledge_ts, asset AS fledge_asset, tag AS fledge_dp,"
            " value AS fledge_value FROM dbo.narrow3"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts, asset, tag",
    )
    readings = poll(handle)

    grouped = by_asset(readings)
    assert len(readings) == 3
    assert grouped["reactor1"][0]["readings"] == {"ph": 7.1, "temp": 75.2}
    assert grouped["reactor2"][0]["readings"] == {"temp": 80.5}


def test_scenario3_null_value_row_omits_the_datapoint(db, service, poll):
    """Invariant 6: a NULL value column contributes no datapoint, never null."""
    db.execute(NARROW_DDL)
    stamp = ago(120)
    db.execute("INSERT INTO dbo.narrow3 VALUES (?,?,?,?)", stamp, "reactor1", "ph", None)
    db.execute("INSERT INTO dbo.narrow3 VALUES (?,?,?,?)", stamp, "reactor1", "temp", "75.2")

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, asset AS FLEDGE_ASSET, tag AS FLEDGE_DP,"
            " value AS FLEDGE_VALUE FROM dbo.narrow3"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts, tag",
    )
    readings = poll(handle)

    assert len(readings) == 1
    assert readings[0]["readings"] == {"temp": 75.2}


# --- scenario 6: snapshot / stateless ----------------------------------------

def test_scenario6_snapshot_stamps_now_and_keeps_no_watermark(db, service, poll, state_dir):
    """No ts column and no placeholders: ingestion-time stamps, full re-read."""
    db.execute(
        "CREATE TABLE dbo.snapshot6 (tank NVARCHAR(50) NOT NULL, level FLOAT NOT NULL)"
    )
    db.execute("INSERT INTO dbo.snapshot6 VALUES (?,?)", "tank-1", 42.0)
    db.execute("INSERT INTO dbo.snapshot6 VALUES (?,?)", "tank-2", 17.5)

    handle = service(
        watermarkType="none",
        sql="SELECT tank AS FLEDGE_ASSET, level FROM dbo.snapshot6 ORDER BY tank",
    )
    first = poll(handle)

    assert [r["asset"] for r in first] == ["tank-1", "tank-2"]
    assert datapoints(first) == [{"level": 42.0}, {"level": 17.5}]
    # Stamped at ingestion time - after the rows were written, and tz-aware UTC.
    stamps = [datetime.fromisoformat(r["timestamp"]) for r in first]
    assert all(s > datetime.now(timezone.utc) - timedelta(seconds=60) for s in stamps)
    assert all(s.utcoffset() == timedelta(0) for s in stamps)

    # Stateless: the same rows come back every poll, and nothing is persisted.
    second = poll(handle)
    assert datapoints(second) == datapoints(first)
    assert list(state_dir.glob("*.watermark.json")) == []
