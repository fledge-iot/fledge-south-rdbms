"""Watermark behaviour against a live server (DESIGN §5, invariant 4).

Covers the behaviour that only a real database can prove:
incremental polling with real `{start}`/`{end}` binds, resume after a restart
without re-ingesting, and the watermark staying put when a poll fails.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from integration.helpers import ago, as_reading_ts, datapoints, plugin_config

pytestmark = pytest.mark.integration

WIDE_DDL = (
    "CREATE TABLE dbo.wide1 ("
    " id INT IDENTITY(1,1) PRIMARY KEY,"
    " ts DATETIME2(0) NOT NULL,"
    " approved_at DATETIME2(0) NULL,"
    " flow FLOAT NULL)"
)

INCREMENTAL_SQL = (
    "SELECT ts AS FLEDGE_TS, flow FROM dbo.wide1"
    " WHERE ts > {start} AND ts <= {end} ORDER BY ts"
)


def insert(db, stamp, flow, approved_at=None):
    db.execute(
        "INSERT INTO dbo.wide1 (ts, approved_at, flow) VALUES (?,?,?)",
        stamp, approved_at, flow,
    )


def read_state(state_dir, asset="rdbms"):
    path = state_dir / f"rdbms.{asset}.watermark.json"
    return json.loads(path.read_text(encoding="utf-8"))


def seed_state(state_dir, value, sql, asset="rdbms"):
    """Write the state file a previously-running service would have left behind.

    Without this a cold start seeds ``{start}`` from *now* (see
    ``test_cold_start_window_is_bounded_by_overlap``), so a test that wants to
    observe watermark-bounded exclusion has to start from a warm one.
    """
    from python.fledge.plugins.south.rdbms.engine import fingerprint_sql

    path = state_dir / f"rdbms.{asset}.watermark.json"
    path.write_text(
        json.dumps({
            "type": "datetime",
            "value": value.isoformat(),
            "fingerprint": fingerprint_sql(sql),
        }),
        encoding="utf-8",
    )


# --- cold start --------------------------------------------------------------

def test_cold_start_window_is_bounded_by_overlap(db, service, poll):
    """With no stored watermark, the first poll looks back exactly `overlap`.

    Rows older than that are not backfilled - chunked backfill is not supported - so
    a fresh service picks up only recent history. Worth pinning down: it is the
    behaviour most likely to be mistaken for dropped data.
    """
    db.execute(WIDE_DDL)
    insert(db, ago(3600), 1.0)  # older than the overlap window
    insert(db, ago(60), 2.0)    # inside it

    handle = service(watermarkType="datetime", overlapSeconds="300", sql=INCREMENTAL_SQL)

    assert datapoints(poll(handle)) == [{"flow": 2.0}]


# --- steady-state incremental polling ----------------------------------------

def test_stored_watermark_bounds_the_next_window(db, service, poll, state_dir):
    """`ts > {start}` with start = the stored watermark excludes ingested rows."""
    db.execute(WIDE_DDL)
    already_seen, fresh = ago(900), ago(300)
    insert(db, already_seen, 1.0)
    insert(db, fresh, 2.0)
    seed_state(state_dir, ago(600), INCREMENTAL_SQL)

    # overlap 0 makes {start} exactly the stored watermark. Production defaults
    # to 300s of deliberate re-read; that is what this test switches off.
    handle = service(watermarkType="datetime", overlapSeconds="0", sql=INCREMENTAL_SQL)

    assert datapoints(poll(handle)) == [{"flow": 2.0}]
    assert read_state(state_dir)["value"] == fresh.isoformat()

    assert poll(handle) == []  # nothing new

    newest = ago(30)
    insert(db, newest, 3.0)
    assert datapoints(poll(handle)) == [{"flow": 3.0}]
    assert read_state(state_dir)["value"] == newest.isoformat()


def test_overlap_window_re_reads_recent_rows(db, service, poll):
    """A non-zero overlap deliberately re-reads inside its window (idempotency)."""
    db.execute(WIDE_DDL)
    stamp = ago(60)
    insert(db, stamp, 1.0)

    handle = service(watermarkType="datetime", overlapSeconds="300", sql=INCREMENTAL_SQL)

    assert datapoints(poll(handle)) == [{"flow": 1.0}]
    # The row is 60s old and the overlap reaches back 300s from the watermark,
    # so the same row is served again rather than being lost to a late edit.
    assert datapoints(poll(handle)) == [{"flow": 1.0}]


def test_restart_resumes_from_persisted_watermark(db, service, poll, state_dir):
    """A restarted service does not re-ingest old rows."""
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    db.execute(WIDE_DDL)
    stamp = ago(240)
    insert(db, stamp, 1.0)
    seed_state(state_dir, ago(600), INCREMENTAL_SQL)

    first_handle = service(watermarkType="datetime", overlapSeconds="0", sql=INCREMENTAL_SQL)
    assert datapoints(poll(first_handle)) == [{"flow": 1.0}]
    plugin.plugin_shutdown(first_handle)

    # A fresh handle over the same state directory - as after a service restart.
    restarted = service(watermarkType="datetime", overlapSeconds="0", sql=INCREMENTAL_SQL)
    assert poll(restarted) == []

    later = ago(60)
    insert(db, later, 2.0)
    assert datapoints(poll(restarted)) == [{"flow": 2.0}]
    assert read_state(state_dir)["value"] == later.isoformat()


# --- distinct watermark column (LIMS pattern) --------------------------------

def test_fledge_wm_advances_independently_of_the_reading_timestamp(db, service, poll, state_dir):
    """LIMS shape: watermark on `approved_at`, reading stamped from `ts`."""
    db.execute(WIDE_DDL)
    sampled, approved = ago(3 * 86400), ago(120)
    insert(db, sampled, 1.0, approved_at=approved)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, approved_at AS FLEDGE_WM, flow FROM dbo.wide1"
            " WHERE approved_at > {start} AND approved_at <= {end} ORDER BY approved_at",
    )
    readings = poll(handle)

    # The reading carries the sample time (3 days old) even though the poll
    # window is minutes wide - the window applies to approved_at.
    assert len(readings) == 1
    assert readings[0]["timestamp"] == as_reading_ts(sampled)
    assert readings[0]["readings"] == {"flow": 1.0}
    assert read_state(state_dir)["value"] == approved.isoformat()


# --- id watermark ------------------------------------------------------------

def test_id_watermark_binds_integers_and_advances(db, service, poll, state_dir):
    """`watermarkType=id` binds `{start}` as an int against an identity column."""
    db.execute(WIDE_DDL)
    insert(db, ago(240), 1.0)
    insert(db, ago(180), 2.0)

    handle = service(
        watermarkType="id",
        overlapSeconds="0",
        sql="SELECT id AS FLEDGE_WM, ts AS FLEDGE_TS, flow FROM dbo.wide1"
            " WHERE id > {start} ORDER BY id",
    )

    assert datapoints(poll(handle)) == [{"flow": 1.0}, {"flow": 2.0}]
    state = read_state(state_dir)
    assert state["type"] == "id"
    assert state["value"] == 2

    assert poll(handle) == []
    insert(db, ago(60), 3.0)
    assert datapoints(poll(handle)) == [{"flow": 3.0}]
    assert read_state(state_dir)["value"] == 3


# --- failure leaves the watermark alone --------------------------------------

def test_failed_poll_yields_no_readings_and_no_watermark(db, service, poll, state_dir):
    """Invariant 4/9: a bad query returns [] and never writes a watermark."""
    db.execute(WIDE_DDL)
    insert(db, ago(120), 1.0)

    handle = service(
        watermarkType="datetime",
        overlapSeconds="3600",
        sql="SELECT ts AS FLEDGE_TS, no_such_column FROM dbo.wide1"
            " WHERE ts > {start} AND ts <= {end}",
    )

    assert poll(handle) == []
    assert list(state_dir.glob("*.watermark.json")) == []


def test_unreachable_server_is_transient_and_does_not_advance(db, service, poll, state_dir):
    """A down database produces zero readings, not an exception or a watermark."""
    db.execute(WIDE_DDL)
    insert(db, ago(120), 1.0)

    handle = service(
        port="1",  # nothing listening; connect fails
        watermarkType="datetime",
        overlapSeconds="3600",
        sql=INCREMENTAL_SQL,
    )

    assert poll(handle) == []
    assert list(state_dir.glob("*.watermark.json")) == []


def test_error_after_a_good_poll_leaves_the_stored_value_untouched(db, service, poll, state_dir):
    """The watermark from a successful poll survives a later failing one."""
    db.execute(WIDE_DDL)
    stamp = ago(120)
    insert(db, stamp, 1.0)

    good = service(watermarkType="datetime", overlapSeconds="3600", sql=INCREMENTAL_SQL)
    assert datapoints(poll(good)) == [{"flow": 1.0}]
    before = read_state(state_dir)

    broken = service(
        port="1",
        assetName="rdbms",  # same state file as `good`
        watermarkType="datetime",
        overlapSeconds="3600",
        sql=INCREMENTAL_SQL,
    )
    assert poll(broken) == []
    assert read_state(state_dir) == before
    assert datetime.fromisoformat(before["value"]) == stamp


# --- config rejection --------------------------------------------------------

def test_placeholders_without_watermark_type_is_rejected_at_init(state_dir, caplog):
    """A misconfigured service idles instead of polling (dead handle)."""
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    handle = plugin.plugin_init(plugin_config(watermarkType="none", sql=INCREMENTAL_SQL))

    assert handle["alive"] is False
    assert plugin.plugin_poll(handle) == []
    assert "watermarkType" in caplog.text
