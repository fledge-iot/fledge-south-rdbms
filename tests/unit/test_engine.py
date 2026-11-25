"""Poll orchestration and resilience (engine.py, invariants 1, 4, 9)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fakes import FakeAdapter, FakeConnection, FakeCursor, make_description
from python.fledge.plugins.south.rdbms.adapters.base import ErrorClass
from python.fledge.plugins.south.rdbms.engine import (
    ConfigError,
    Engine,
    EngineConfig,
)
from python.fledge.plugins.south.rdbms.watermark import WatermarkStore

FIXED_WALL = lambda: datetime(2026, 7, 12, 17, 0, tzinfo=timezone.utc)  # noqa: E731


def make_engine(adapter, sql, wm_path, *, watermark_type="", overlap="300", lag="0",
                mode="auto", source_tz="UTC", tsfmt="native", max_rows="10000",
                asset="rdbms", now_fn=None, wall=FIXED_WALL):
    values = {
        "adapter": "mssql", "assetName": asset, "mode": mode, "sql": sql,
        "watermarkType": watermark_type, "overlapSeconds": overlap, "lagSeconds": lag,
        "sourceTimezone": source_tz, "timestampFormat": tsfmt, "maxRows": max_rows,
    }
    config = EngineConfig.from_values(values)
    store = WatermarkStore(wm_path, config.watermark_type, "fp")
    return Engine(adapter, config, values, store,
                  now_fn=now_fn or (lambda: 0.0), wall_now_fn=wall)


def conn_with(description, rows, raise_on_execute=None):
    return FakeConnection(FakeCursor(description, rows, raise_on_execute))


# --- happy path --------------------------------------------------------------

def test_wide_poll_produces_readings_and_advances_watermark(tmp_path):
    desc = make_description("FLEDGE_TS", "flow")
    rows = [(datetime(2026, 7, 12, 16, 58), 1.5)]
    adapter = FakeAdapter(connection=conn_with(desc, rows))
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")

    readings = engine.poll()

    assert len(readings) == 1
    assert readings[0]["asset"] == "rdbms"
    assert readings[0]["timestamp"] == "2026-07-12 16:58:00+00:00"
    assert readings[0]["readings"] == {"flow": 1.5}
    assert engine._wm.value == datetime(2026, 7, 12, 16, 58)
    assert (tmp_path / "wm.json").exists()  # committed on success


def test_binding_never_interpolates_values(tmp_path):
    """Invariant 1: values reach the driver as bound params, not SQL text."""
    desc = make_description("FLEDGE_TS", "flow")
    cursor = FakeCursor(desc, [(datetime(2026, 7, 12, 16, 58), 1.5)])
    adapter = FakeAdapter(connection=FakeConnection(cursor))
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")

    engine.poll()

    executed_sql, params = cursor.executed[0]
    assert executed_sql.count("?") == 2
    assert "{start}" not in executed_sql and "{end}" not in executed_sql
    start, end = params
    assert isinstance(start, datetime) and isinstance(end, datetime)
    # start = end - overlap(300s); end = wall_now(17:00) - lag(0)
    assert end == datetime(2026, 7, 12, 17, 0)
    assert start == datetime(2026, 7, 12, 16, 55)


def test_source_timezone_binds_local_wall_time(tmp_path):
    """Datetime binds are naive wall-clock in source_timezone (July -> EDT, UTC-4)."""
    desc = make_description("FLEDGE_TS", "flow")
    cursor = FakeCursor(desc, [(datetime(2026, 7, 12, 12, 58), 1.5)])
    adapter = FakeAdapter(connection=FakeConnection(cursor))
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json",
                         watermark_type="datetime", source_tz="America/New_York")

    engine.poll()

    _, params = cursor.executed[0]
    # wall_now 17:00 UTC -> 13:00 America/New_York (EDT), naive
    assert params[1] == datetime(2026, 7, 12, 13, 0)


def test_shutdown_closes_connection(tmp_path):
    conn = conn_with(make_description("FLEDGE_TS", "flow"),
                     [(datetime(2026, 7, 12, 16, 58), 1.5)])
    adapter = FakeAdapter(connection=conn)
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")
    engine.poll()
    engine.shutdown()
    assert conn.closed is True


def test_snapshot_query_runs_verbatim_without_params(tmp_path):
    desc = make_description("tank", "level")
    cursor = FakeCursor(desc, [("A", 10), ("B", 20)])
    adapter = FakeAdapter(connection=FakeConnection(cursor))
    engine = make_engine(adapter, "SELECT tank, level FROM tanks", tmp_path / "wm.json")

    readings = engine.poll()

    assert len(readings) == 2
    assert cursor.executed[0][1] is None  # no bound params
    assert {r["readings"]["level"] for r in readings} == {10, 20}


# --- resilience --------------------------------------------------------------

def test_transient_error_backs_off_then_recovers(tmp_path):
    clock = [0.0]
    boom = OSError("connection reset")
    adapter = FakeAdapter(connect_error=boom, error_class=ErrorClass.TRANSIENT)
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json",
                         watermark_type="datetime", now_fn=lambda: clock[0])

    assert engine.poll() == []
    assert adapter.connect_calls == 1
    assert engine._down is True

    # still inside the backoff window: no reconnect attempt
    assert engine.poll() == []
    assert adapter.connect_calls == 1

    # backoff elapsed and the DB is back
    clock[0] = 1000.0
    adapter._connect_error = None
    adapter._connection = conn_with(
        make_description("FLEDGE_TS", "flow"), [(datetime(2026, 7, 12, 16, 58), 1.5)]
    )
    readings = engine.poll()
    assert len(readings) == 1
    assert engine._down is False
    assert adapter.connect_calls == 2


def test_auth_error_idles_until_reconfigure(tmp_path):
    adapter = FakeAdapter(connect_error=OSError("login failed"),
                          error_class=ErrorClass.AUTH)
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")

    assert engine.poll() == []
    assert engine._fatal is True
    # subsequent polls short-circuit; no further connect attempts
    assert engine.poll() == []
    assert adapter.connect_calls == 1


def test_numbered_alias_is_fatal_mapping_error(tmp_path):
    desc = make_description("FLEDGE_TS", "FLEDGE_VALUE1")
    adapter = FakeAdapter(connection=conn_with(desc, [(datetime(2026, 7, 12), 1.0)]))
    sql = "SELECT ts AS FLEDGE_TS, v AS FLEDGE_VALUE1 FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")

    assert engine.poll() == []
    assert engine._fatal is True
    assert engine.poll() == []


def test_error_does_not_advance_watermark(tmp_path):
    adapter = FakeAdapter(connect_error=OSError("down"), error_class=ErrorClass.TRANSIENT)
    sql = "SELECT ts AS FLEDGE_TS, flow FROM t WHERE ts > {start} AND ts <= {end}"
    engine = make_engine(adapter, sql, tmp_path / "wm.json", watermark_type="datetime")
    engine.poll()
    assert engine._wm.value is None
    assert not (tmp_path / "wm.json").exists()


# --- id watermark ------------------------------------------------------------

def test_id_watermark_binds_and_advances(tmp_path):
    # preload a persisted id watermark of 1000
    pre = WatermarkStore(tmp_path / "wm.json", "id", "fp")
    pre.advance(1000)
    pre.commit()

    desc = make_description("FLEDGE_WM", "flow")
    cursor = FakeCursor(desc, [(1005, 2.0), (1003, 1.0)])
    adapter = FakeAdapter(connection=FakeConnection(cursor))
    engine = make_engine(adapter, "SELECT id AS FLEDGE_WM, flow FROM t WHERE id > {start}",
                         tmp_path / "wm.json", watermark_type="id", overlap="0")

    readings = engine.poll()
    assert len(readings) == 2
    assert cursor.executed[0][1] == [1000]  # start = 1000 - overlap(0)
    assert engine._wm.value == 1005


# --- config validation -------------------------------------------------------

def test_placeholders_require_watermark_type(tmp_path):
    adapter = FakeAdapter()
    with pytest.raises(ConfigError):
        make_engine(adapter, "WHERE ts > {start} AND ts <= {end}", tmp_path / "wm.json")


def test_snapshot_must_not_set_watermark_type(tmp_path):
    adapter = FakeAdapter()
    with pytest.raises(ConfigError):
        make_engine(adapter, "SELECT tank, level FROM tanks", tmp_path / "wm.json",
                    watermark_type="datetime")


def test_id_watermark_rejects_end_placeholder(tmp_path):
    adapter = FakeAdapter()
    with pytest.raises(ConfigError):
        make_engine(adapter, "WHERE id > {start} AND id <= {end}", tmp_path / "wm.json",
                    watermark_type="id")


def test_missing_sql_is_config_error():
    with pytest.raises(ConfigError):
        EngineConfig.from_values({"sql": "   "})


def test_bad_integer_config_is_config_error():
    with pytest.raises(ConfigError):
        EngineConfig.from_values({"sql": "SELECT 1", "maxRows": "abc"})
