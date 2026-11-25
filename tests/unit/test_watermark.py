"""Watermark advance rules and persistence (watermark.py, invariant 4)."""
from __future__ import annotations

import json
from datetime import datetime

from python.fledge.plugins.south.rdbms import watermark
from python.fledge.plugins.south.rdbms.watermark import WatermarkStore, state_path


def _store(tmp_path, wm_type="datetime", fingerprint="fp1", warn=None):
    return WatermarkStore(
        tmp_path / "wm.json", wm_type=wm_type, fingerprint=fingerprint, warn=warn
    )


# --- advance rules -----------------------------------------------------------

def test_first_data_sets_watermark(tmp_path):
    s = _store(tmp_path)
    assert s.value is None
    assert s.advance(datetime(2026, 7, 12)) is True
    assert s.value == datetime(2026, 7, 12)


def test_advance_is_monotonic_and_never_regresses(tmp_path):
    s = _store(tmp_path)
    s.advance(datetime(2026, 7, 12, 10))
    assert s.advance(datetime(2026, 7, 12, 12)) is True
    assert s.value == datetime(2026, 7, 12, 12)
    # earlier candidate ignored
    assert s.advance(datetime(2026, 7, 12, 9)) is False
    assert s.value == datetime(2026, 7, 12, 12)


def test_advance_none_is_noop(tmp_path):
    s = _store(tmp_path)
    s.advance(datetime(2026, 7, 12))
    assert s.advance(None) is False
    assert s.value == datetime(2026, 7, 12)


def test_advance_incomparable_is_ignored_with_warning(tmp_path):
    warnings = []
    s = _store(tmp_path, warn=warnings.append)
    s.advance(datetime(2026, 7, 12))
    assert s.advance("not-a-datetime") is False
    assert warnings


def test_id_watermark_integer(tmp_path):
    s = _store(tmp_path, wm_type="id")
    s.advance(100)
    assert s.advance(250) is True
    assert s.advance(200) is False
    assert s.value == 250


# --- persistence -------------------------------------------------------------

def test_commit_only_when_dirty(tmp_path):
    s = _store(tmp_path)
    assert s.commit() is False  # nothing to write yet
    s.advance(datetime(2026, 7, 12))
    assert s.commit() is True
    assert s.commit() is False  # no change since last commit


def test_datetime_round_trip(tmp_path):
    s = _store(tmp_path)
    s.advance(datetime(2026, 7, 12, 13, 45))
    s.commit()
    s2 = _store(tmp_path)
    s2.load()
    assert s2.value == datetime(2026, 7, 12, 13, 45)


def test_id_round_trip(tmp_path):
    s = _store(tmp_path, wm_type="id")
    s.advance(4242)
    s.commit()
    s2 = _store(tmp_path, wm_type="id")
    s2.load()
    assert s2.value == 4242


def test_load_missing_file_is_cold_start(tmp_path):
    s = _store(tmp_path)
    state = s.load()
    assert state.value is None


def test_fingerprint_mismatch_keeps_value_and_warns(tmp_path):
    s = _store(tmp_path, fingerprint="fp1")
    s.advance(datetime(2026, 7, 12))
    s.commit()
    warnings = []
    s2 = WatermarkStore(tmp_path / "wm.json", "datetime", "DIFFERENT", warn=warnings.append)
    state = s2.load()
    assert state.value == datetime(2026, 7, 12)  # kept, not reset
    assert any("query changed" in w.lower() for w in warnings)


def test_type_change_ignores_stored_value(tmp_path):
    s = _store(tmp_path, wm_type="datetime")
    s.advance(datetime(2026, 7, 12))
    s.commit()
    warnings = []
    s2 = WatermarkStore(tmp_path / "wm.json", "id", "fp1", warn=warnings.append)
    state = s2.load()
    assert state.value is None
    assert warnings


def test_unreadable_file_starts_cold(tmp_path):
    path = tmp_path / "wm.json"
    path.write_text("{ this is not json", encoding="utf-8")
    warnings = []
    s = WatermarkStore(path, "datetime", "fp1", warn=warnings.append)
    assert s.load().value is None
    assert warnings


def test_commit_is_atomic_no_tmp_left(tmp_path):
    s = _store(tmp_path)
    s.advance(datetime(2026, 7, 12))
    s.commit()
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []
    written = json.loads((tmp_path / "wm.json").read_text())
    assert written["type"] == "datetime"
    assert written["fingerprint"] == "fp1"


# --- path resolution ---------------------------------------------------------

def test_state_path_sanitizes_key(tmp_path):
    p = state_path("weird/asset name", data_dir=tmp_path)
    assert p.parent == tmp_path
    assert "/" not in p.name and " " not in p.name
    assert p.name.startswith("rdbms.") and p.name.endswith(".watermark.json")


def test_default_state_dir_prefers_fledge_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    assert watermark.default_state_dir() == tmp_path


def test_default_state_dir_falls_back_to_fledge_root_data(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEDGE_DATA", raising=False)
    monkeypatch.setenv("FLEDGE_ROOT", str(tmp_path))
    assert watermark.default_state_dir() == tmp_path / "data"
