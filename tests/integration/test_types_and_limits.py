"""Coercion of real SQL Server types, row limiting, and credential safety.

The unit suite covers these rules against FakeCursor values; the point here is
that the values pyodbc actually hands back from SQL Server land on the same
side of DESIGN §6 - and that the TOP rewrite produces T-SQL the server accepts.
"""
from __future__ import annotations

import logging
import uuid
from decimal import Decimal

import pytest

from integration.helpers import PASSWORD, ago

pytestmark = pytest.mark.integration


def test_sql_server_types_coerce_per_design(db, service, poll):
    """DECIMAL->float, BIT->int, DATETIME as a value->ISO string, NULL->omitted."""
    db.execute(
        "CREATE TABLE dbo.wide1 ("
        " ts DATETIME2(0) NOT NULL,"
        " f FLOAT NULL,"
        " d DECIMAL(12,4) NULL,"
        " i INT NULL,"
        " big BIGINT NULL,"
        " b BIT NULL,"
        " s NVARCHAR(100) NULL,"
        " sampled DATETIME2(0) NULL,"
        " g UNIQUEIDENTIFIER NULL,"
        " missing INT NULL)"
    )
    stamp, sampled = ago(120), ago(3600)
    guid = uuid.uuid4()
    db.execute(
        "INSERT INTO dbo.wide1 VALUES (?,?,?,?,?,?,?,?,?,?)",
        stamp, 1.25, Decimal("3.1416"), 42, 9007199254740993, True,
        "Ünïcodé ✓ 温度", sampled, str(guid), None,
    )

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, f, d, i, big, b, s, sampled, g, missing"
            " FROM dbo.wide1 WHERE ts > {start} AND ts <= {end}",
    )
    values = poll(handle)[0]["readings"]

    assert values["f"] == 1.25 and isinstance(values["f"], float)
    assert values["d"] == 3.1416 and isinstance(values["d"], float)  # Decimal -> float
    assert values["i"] == 42 and isinstance(values["i"], int)
    assert values["big"] == 9007199254740993  # not truncated through a float
    assert values["b"] == 1 and isinstance(values["b"], int)  # BIT -> 0/1, not bool
    assert values["s"] == "Ünïcodé ✓ 温度"  # full Unicode
    assert values["sampled"] == sampled.isoformat()  # datetime as a value -> ISO string
    assert str(values["g"]).lower() == str(guid)
    assert "missing" not in values  # invariant 6: NULL omits the datapoint


def test_bit_false_emits_zero_not_omitted(db, service, poll):
    """A falsy value is still a value - only NULL omits (invariant 6)."""
    db.execute(
        "CREATE TABLE dbo.wide1 (ts DATETIME2(0) NOT NULL, b BIT NULL, z FLOAT NULL)"
    )
    stamp = ago(120)
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?,?)", stamp, False, 0.0)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, b, z FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end}",
    )
    values = poll(handle)[0]["readings"]

    assert values == {"b": 0, "z": 0.0}


def test_row_with_all_null_datapoints_emits_no_reading(db, service, poll):
    """Nothing to report => no reading, rather than an empty-datapoint reading."""
    db.execute(
        "CREATE TABLE dbo.wide1 (ts DATETIME2(0) NOT NULL, flow FLOAT NULL)"
    )
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?)", ago(180), None)
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?)", ago(120), 1.0)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, flow FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts",
    )
    readings = poll(handle)

    assert [r["readings"] for r in readings] == [{"flow": 1.0}]


def test_type_stability_widens_int_to_float_across_polls(db, service, poll):
    """Invariant 5: a datapoint first seen as float stays float (lossless widen)."""
    db.execute(
        "CREATE TABLE dbo.narrow3 ("
        " ts DATETIME2(0) NOT NULL, tag NVARCHAR(50) NOT NULL, value NVARCHAR(50) NULL)"
    )
    db.execute("INSERT INTO dbo.narrow3 VALUES (?,?,?)", ago(240), "temp", "75.2")

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, tag AS FLEDGE_DP, value AS FLEDGE_VALUE"
            " FROM dbo.narrow3 WHERE ts > {start} AND ts <= {end} ORDER BY ts",
    )
    assert poll(handle)[0]["readings"] == {"temp": 75.2}

    # "80" would parse as an int; the datapoint is already registered as float.
    # The overlap re-reads the first row too, so take the newest reading.
    db.execute("INSERT INTO dbo.narrow3 VALUES (?,?,?)", ago(60), "temp", "80")
    values = poll(handle)[-1]["readings"]

    assert values == {"temp": 80.0}
    assert isinstance(values["temp"], float)


def test_max_rows_caps_the_result_set(db, service, poll):
    """maxRows becomes a real TOP(n) the server parses, not just a fetch cap."""
    db.execute(
        "CREATE TABLE dbo.wide1 (ts DATETIME2(0) NOT NULL, flow FLOAT NOT NULL)"
    )
    for offset in (500, 400, 300, 200, 100):
        db.execute("INSERT INTO dbo.wide1 VALUES (?,?)", ago(offset), float(offset))

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        maxRows="2",
        sql="SELECT ts AS FLEDGE_TS, flow FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end} ORDER BY ts",
    )
    readings = poll(handle)

    assert [r["readings"] for r in readings] == [{"flow": 500.0}, {"flow": 400.0}]


def test_password_never_appears_in_logs(db, service, poll, caplog):
    """The credential is masked at every level."""
    caplog.set_level(logging.DEBUG)
    db.execute(
        "CREATE TABLE dbo.wide1 (ts DATETIME2(0) NOT NULL, flow FLOAT NOT NULL)"
    )
    db.execute("INSERT INTO dbo.wide1 VALUES (?,?)", ago(120), 1.0)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, flow FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end}",
    )
    assert len(poll(handle)) == 1

    assert PASSWORD not in caplog.text
    assert "PWD=***" in caplog.text  # the connection string was logged, masked
