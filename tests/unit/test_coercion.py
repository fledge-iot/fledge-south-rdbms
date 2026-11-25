"""Type and timestamp coercion (coercion.py, DESIGN §6, invariants 5-7)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from python.fledge.plugins.south.rdbms.coercion import (
    OMIT,
    TypeStabilityTracker,
    apply_numeric_or_string,
    coerce_scalar,
    format_timestamp,
    to_utc,
)


# --- coerce_scalar -----------------------------------------------------------

def test_null_is_omitted():
    assert coerce_scalar(None) is OMIT


@pytest.mark.parametrize(
    "value,expected",
    [
        (5, 5),
        (3.14, 3.14),
        (Decimal("1.50"), 1.5),
        (True, 1),
        (False, 0),
        ("hello", "hello"),
        ("café", "café"),  # full Unicode preserved
    ],
)
def test_scalar_types(value, expected):
    result = coerce_scalar(value)
    assert result == expected
    assert type(result) is type(expected)


def test_datetime_value_becomes_iso_string():
    dt = datetime(2026, 7, 12, 13, 45, 0)
    assert coerce_scalar(dt) == "2026-07-12T13:45:00"


def test_date_value_becomes_iso_string():
    assert coerce_scalar(date(2026, 7, 12)) == "2026-07-12"


def test_bytes_decoded_as_utf8_then_hex():
    assert coerce_scalar(b"abc") == "abc"
    assert coerce_scalar(b"\xff\xfe") == "fffe"


# --- numeric_or_string -------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("42", 42),
        ("3.5", 3.5),
        ("-7", -7),
        ("<0.01", "<0.01"),
        ("PASS", "PASS"),
        ("", ""),
        ("nan", "nan"),   # never emit NaN as a value
        ("inf", "inf"),
        (5, 5),           # non-strings pass through
    ],
)
def test_numeric_or_string(value, expected):
    result = apply_numeric_or_string(value)
    assert result == expected
    assert type(result) is type(expected)


# --- timestamps --------------------------------------------------------------

def test_native_aware_datetime_converted_to_utc():
    dt = datetime(2026, 7, 12, 8, 0, tzinfo=timezone.utc)
    assert to_utc(dt, "native", "UTC") == dt


def test_native_naive_localized_with_source_timezone():
    naive = datetime(2026, 1, 15, 12, 0, 0)  # winter, EST = UTC-5
    result = to_utc(naive, "native", "America/New_York")
    assert result == datetime(2026, 1, 15, 17, 0, 0, tzinfo=timezone.utc)


def test_native_naive_utc_default():
    naive = datetime(2026, 7, 12, 6, 30, 0)
    assert to_utc(naive, "native", "UTC") == naive.replace(tzinfo=timezone.utc)


def test_epoch_seconds():
    assert to_utc(0, "epoch_s", "UTC") == datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert to_utc(1_600_000_000, "epoch_s", "UTC") == datetime(
        2020, 9, 13, 12, 26, 40, tzinfo=timezone.utc
    )


def test_epoch_millis():
    assert to_utc(1_600_000_000_000, "epoch_ms", "UTC") == datetime(
        2020, 9, 13, 12, 26, 40, tzinfo=timezone.utc
    )


def test_native_iso_string_accepted():
    assert to_utc("2026-07-12T00:00:00Z", "native", "UTC") == datetime(
        2026, 7, 12, tzinfo=timezone.utc
    )


def test_dst_ambiguous_resolves_earlier_and_warns():
    warnings = []
    # 2026-11-01 01:30 America/New_York occurs twice (fall-back).
    ambiguous = datetime(2026, 11, 1, 1, 30, 0)
    result = to_utc(ambiguous, "native", "America/New_York", warn=warnings.append)
    # fold=0 is the earlier UTC instant (still in EDT, UTC-4) -> 05:30 UTC.
    assert result == datetime(2026, 11, 1, 5, 30, 0, tzinfo=timezone.utc)
    assert warnings and "ambiguous" in warnings[0].lower()


def test_native_numeric_requires_epoch_format():
    with pytest.raises(ValueError):
        to_utc(1_600_000_000, "native", "UTC")


def test_null_timestamp_raises():
    with pytest.raises(ValueError):
        to_utc(None, "native", "UTC")


def test_unparseable_iso_raises():
    with pytest.raises(ValueError):
        to_utc("not-a-date", "native", "UTC")


def test_format_timestamp_is_utc_with_a_space_separator():
    """Space, not 'T' - Fledge's strptime format requires it. See
    tests/unit/test_reading_timestamp_format.py for the full rationale."""
    dt = datetime(2026, 7, 12, 17, 0, tzinfo=timezone.utc)
    assert format_timestamp(dt) == "2026-07-12 17:00:00+00:00"


# --- TypeStabilityTracker ----------------------------------------------------

def test_first_type_is_fixed_and_kept():
    t = TypeStabilityTracker()
    assert t.reconcile("dp", 5) == 5
    assert t.fixed_type("dp") is int


def test_int_widens_to_float_when_datapoint_is_float():
    t = TypeStabilityTracker()
    assert t.reconcile("dp", 1.0) == 1.0
    result = t.reconcile("dp", 3)
    assert result == 3.0 and isinstance(result, float)


def test_float_widens_the_fixed_type_from_int():
    t = TypeStabilityTracker()
    assert t.reconcile("dp", 1) == 1
    assert t.reconcile("dp", 2.5) == 2.5
    assert t.fixed_type("dp") is float


def test_incompatible_type_is_dropped_and_warns_once():
    warnings = []
    t = TypeStabilityTracker(warn=warnings.append)
    assert t.reconcile("dp", 5) == 5
    assert t.reconcile("dp", "oops") is OMIT
    assert t.reconcile("dp", "again") is OMIT
    assert t.drop_count("dp") == 2
    assert len(warnings) == 1  # rate-limited: logged once


def test_none_and_omit_pass_through_as_omit():
    t = TypeStabilityTracker()
    assert t.reconcile("dp", None) is OMIT
    assert t.reconcile("dp", OMIT) is OMIT
