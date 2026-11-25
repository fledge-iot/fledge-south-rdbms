"""Alias detection and row->reading mapping (rowmapper.py, DESIGN §2/§4)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fakes import FakeAdapter, make_description
from python.fledge.plugins.south.rdbms.coercion import TypeStabilityTracker
from python.fledge.plugins.south.rdbms.rowmapper import (
    MappingConfigError,
    detect_schema,
    map_rows,
)

ADAPTER = FakeAdapter()  # identity normalize
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _map(names, rows, mode="auto", **kw):
    schema = detect_schema(make_description(*names), mode)
    return schema, map_rows(schema, rows, ADAPTER, now=NOW, **kw)


# --- schema detection matrix -------------------------------------------------

def test_wide_no_asset():
    s = detect_schema(make_description("FLEDGE_TS", "flow", "pressure"))
    assert s.mode == "wide"
    assert s.ts_index == 0 and s.asset_index is None
    assert s.datapoint_indices == [1, 2]
    assert not s.is_snapshot


def test_wide_with_asset():
    s = detect_schema(make_description("FLEDGE_TS", "FLEDGE_ASSET", "flow"))
    assert s.mode == "wide"
    assert s.asset_index == 1 and s.datapoint_indices == [2]


def test_narrow_auto_detected():
    s = detect_schema(make_description("FLEDGE_TS", "FLEDGE_DP", "FLEDGE_VALUE"))
    assert s.mode == "narrow"
    assert s.dp_index == 1 and s.value_index == 2 and s.datapoint_indices == []


def test_narrow_lowercase_aliases():
    s = detect_schema(make_description("fledge_ts", "fledge_dp", "fledge_value"))
    assert s.mode == "narrow"
    assert s.ts_index == 0 and s.dp_index == 1 and s.value_index == 2


def test_case_insensitive_aliases():
    s = detect_schema(make_description("fledge_ts", "Flow"))
    assert s.ts_index == 0 and s.datapoint_indices == [1]


def test_snapshot_when_no_timestamp():
    s = detect_schema(make_description("tank", "level"))
    assert s.is_snapshot and s.ts_index is None
    assert s.datapoint_indices == [0, 1]


def test_distinct_watermark_column():
    s = detect_schema(make_description("FLEDGE_TS", "FLEDGE_WM", "FLEDGE_DP", "FLEDGE_VALUE"))
    assert s.watermark_index == 1  # FLEDGE_WM, not the ts
    assert s.ts_index == 0


def test_watermark_defaults_to_timestamp_column():
    s = detect_schema(make_description("FLEDGE_TS", "flow"))
    assert s.watermark_index == 0


def test_status_column_excluded_from_datapoints():
    s = detect_schema(make_description("FLEDGE_TS", "flow", "FLEDGE_STATUS"))
    assert s.datapoint_indices == [1]  # status is reserved but unused


def test_explicit_mode_narrow_requires_columns():
    with pytest.raises(MappingConfigError):
        detect_schema(make_description("FLEDGE_TS", "flow"), mode="narrow")


def test_duplicate_role_columns_rejected():
    with pytest.raises(MappingConfigError):
        detect_schema(make_description("FLEDGE_TS", "fledge_ts", "flow"))


def test_numbered_aliases_rejected():
    with pytest.raises(MappingConfigError, match="not supported"):
        detect_schema(make_description("FLEDGE_TS1", "FLEDGE_VALUE1"))


def test_unknown_mode_rejected():
    with pytest.raises(MappingConfigError):
        detect_schema(make_description("FLEDGE_TS", "flow"), mode="sideways")


# --- wide mapping ------------------------------------------------------------

def test_scenario1_wide_asset_from_config():
    _, res = _map(
        ["FLEDGE_TS", "flow", "pressure"],
        [(datetime(2026, 1, 1, 8, 0), 1.5, 100)],
        asset_name="line1",
        watermark_type="datetime",
    )
    r = res.readings[0]
    assert r["asset"] == "line1"
    assert r["timestamp"] == "2026-01-01 08:00:00+00:00"
    assert r["readings"] == {"flow": 1.5, "pressure": 100}
    assert res.wm_candidate == datetime(2026, 1, 1, 8, 0)


def test_scenario2_group_by_asset_column():
    _, res = _map(
        ["FLEDGE_TS", "FLEDGE_ASSET", "flow"],
        [(datetime(2026, 1, 1), "unitA", 1.0), (datetime(2026, 1, 1), "unitB", 2.0)],
    )
    assert {r["asset"] for r in res.readings} == {"unitA", "unitB"}


def test_null_datapoint_is_omitted():
    _, res = _map(["FLEDGE_TS", "flow", "pressure"],
                  [(datetime(2026, 1, 1), None, 5.0)])
    assert res.readings[0]["readings"] == {"pressure": 5.0}


def test_row_with_all_null_datapoints_is_dropped():
    _, res = _map(["FLEDGE_TS", "flow", "pressure"],
                  [(datetime(2026, 1, 1), None, None)])
    assert res.readings == []


def test_bad_timestamp_row_skipped():
    warnings = []
    _, res = _map(["FLEDGE_TS", "flow"],
                  [("not-a-date", 1.0), (datetime(2026, 1, 1), 2.0)],
                  warn=warnings.append)
    assert len(res.readings) == 1 and res.readings[0]["readings"] == {"flow": 2.0}
    assert warnings


# --- narrow / EAV mapping ----------------------------------------------------

def test_scenario3_narrow_pivot():
    ts = datetime(2026, 1, 1, 0, 0)
    _, res = _map(
        ["FLEDGE_TS", "FLEDGE_ASSET", "FLEDGE_DP", "FLEDGE_VALUE"],
        [(ts, "unitA", "flow", 1.0), (ts, "unitA", "temp", 20.0)],
    )
    assert len(res.readings) == 1
    assert res.readings[0]["readings"] == {"flow": 1.0, "temp": 20.0}


def test_narrow_asset_from_config():
    _, res = _map(
        ["FLEDGE_TS", "FLEDGE_DP", "FLEDGE_VALUE"],
        [(datetime(2026, 1, 1), "Reactor1.Flow", 12.5)],
        asset_name="line1",
    )
    r = res.readings[0]
    assert r["asset"] == "line1"
    assert r["readings"] == {"Reactor1.Flow": 12.5}


def test_scenario4_lims_distinct_watermark():
    sampled = datetime(2026, 1, 1, 10, 0)
    approved = datetime(2026, 1, 1, 12, 0)
    _, res = _map(
        ["FLEDGE_TS", "FLEDGE_WM", "FLEDGE_DP", "FLEDGE_VALUE"],
        [(sampled, approved, "pH", 7.1)],
        watermark_type="datetime",
    )
    r = res.readings[0]
    assert r["timestamp"] == "2026-01-01 10:00:00+00:00"  # user ts = sampled_at
    assert res.wm_candidate == approved                    # watermark = approved_at


def test_narrow_numeric_or_string_policy():
    ts = datetime(2026, 1, 1)
    _, res = _map(
        ["FLEDGE_TS", "FLEDGE_DP", "FLEDGE_VALUE"],
        [(ts, "result", "12.5"), (ts, "flag", "<0.01")],
    )
    readings = res.readings[0]["readings"]
    assert readings["result"] == 12.5 and isinstance(readings["result"], float)
    assert readings["flag"] == "<0.01"


def test_narrow_null_dp_name_row_skipped():
    ts = datetime(2026, 1, 1)
    _, res = _map(["FLEDGE_TS", "FLEDGE_DP", "FLEDGE_VALUE"],
                  [(ts, None, 1.0), (ts, "ok", 2.0)])
    assert res.readings[0]["readings"] == {"ok": 2.0}


# --- snapshot ----------------------------------------------------------------

def test_scenario6_snapshot_uses_ingestion_time():
    _, res = _map(["tank", "level"], [("A", 10), ("B", 20)])
    assert all(r["timestamp"] == "2026-01-01 00:00:00+00:00" for r in res.readings)
    assert res.wm_candidate is None  # no watermark in snapshot mode


# --- watermark candidate + type stability -----------------------------------

def test_watermark_candidate_is_max_over_rows():
    _, res = _map(
        ["FLEDGE_TS", "flow"],
        [(datetime(2026, 1, 1, 1), 1.0),
         (datetime(2026, 1, 1, 3), 3.0),
         (datetime(2026, 1, 1, 2), 2.0)],
        watermark_type="datetime",
    )
    assert res.wm_candidate == datetime(2026, 1, 1, 3)


def test_type_stability_shared_tracker_drops_mismatch():
    tracker = TypeStabilityTracker()
    schema = detect_schema(make_description("FLEDGE_TS", "flow"))
    res1 = map_rows(schema, [(datetime(2026, 1, 1), 5)], ADAPTER, tracker=tracker, now=NOW)
    res2 = map_rows(schema, [(datetime(2026, 1, 2), "oops")], ADAPTER, tracker=tracker, now=NOW)
    assert res1.readings[0]["readings"] == {"flow": 5}
    # second poll: str where int was fixed -> datapoint dropped -> empty -> no reading
    assert res2.readings == []


# --- reading shape -----------------------------------------------------------

def test_reading_has_uuid_key():
    import uuid

    _, res = _map(["FLEDGE_TS", "flow"], [(datetime(2026, 1, 1), 1.0)])
    uuid.UUID(res.readings[0]["key"])  # raises if not a valid uuid
