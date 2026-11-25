"""Reading timestamps must be in the format Fledge's C++ parser accepts.

Fledge 3.1.0 turns the ``timestamp`` string of a Python reading into a
``struct timeval`` in ``Reading::stringToTimestamp`` (C/common/reading.cpp)::

    strptime(date_time, "%Y-%m-%d %H:%M:%S", &tm);

That format wants a **space** between the date and the time. Python's
``datetime.isoformat()`` emits a ``T``, so strptime matched only the date and
left ``tm`` zeroed for hour/minute/second - every reading landed at midnight.

Worse, it did not fail loudly. ``stringToTimestamp`` caches the epoch for the
first 16 characters of the string and, on a cache hit, adds only the seconds
parsed from offset 17. So readings in the same minute came out as
``00:00:<seconds of the real timestamp>`` - a plausible-looking value that is
wrong by hours. Observed in the field as 19:55:30 arriving as 00:00:30.

The fix is ``isoformat(sep=" ")``. These tests parse our output exactly the way
Fledge does, so the two cannot drift apart again.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from python.fledge.plugins.south.rdbms.coercion import format_timestamp

# Verbatim from Fledge's DEFAULT_DATE_TIME_FORMAT (C/common/include/reading.h).
FLEDGE_FORMAT = "%Y-%m-%d %H:%M:%S"
# stringToTimestamp() copies this many characters before parsing.
FLEDGE_PARSE_LEN = 19


def parse_like_fledge(rendered: str) -> time.struct_time:
    """Parse exactly as Reading::stringToTimestamp does - 19 chars, that format."""
    return time.strptime(rendered[:FLEDGE_PARSE_LEN], FLEDGE_FORMAT)


@pytest.mark.parametrize("moment", [
    datetime(2026, 8, 3, 23, 55, 30, tzinfo=timezone.utc),
    datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
    datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
])
def test_output_parses_with_fledges_own_format(moment):
    parsed = parse_like_fledge(format_timestamp(moment))

    assert (parsed.tm_year, parsed.tm_mon, parsed.tm_mday) == (
        moment.year, moment.month, moment.day)
    assert (parsed.tm_hour, parsed.tm_min, parsed.tm_sec) == (
        moment.hour, moment.minute, moment.second)


def test_separator_is_a_space_not_a_T():
    """The single character that caused every reading to land at midnight."""
    rendered = format_timestamp(datetime(2026, 8, 3, 23, 55, 30, tzinfo=timezone.utc))

    assert rendered[10] == " ", f"Fledge cannot parse a {rendered[10]!r} separator"
    assert rendered.startswith("2026-08-03 23:55:30")


def test_time_of_day_survives_the_round_trip():
    """Regression: 19:55:30 must not arrive as 00:00:30."""
    parsed = parse_like_fledge(
        format_timestamp(datetime(2026, 8, 3, 19, 55, 30, tzinfo=timezone.utc)))

    assert (parsed.tm_hour, parsed.tm_min, parsed.tm_sec) == (19, 55, 30)
    assert (parsed.tm_hour, parsed.tm_min) != (0, 0)


def test_non_utc_input_is_converted_before_rendering():
    """A -04:00 wall clock of 19:55 is 23:55 UTC, and must render as such."""
    eastern = timezone(timedelta(hours=-4))
    parsed = parse_like_fledge(
        format_timestamp(datetime(2026, 8, 3, 19, 55, 30, tzinfo=eastern)))

    assert (parsed.tm_hour, parsed.tm_min, parsed.tm_sec) == (23, 55, 30)


def test_offset_is_still_present_for_readers_that_want_it():
    """Fledge ignores the suffix, but dropping it would lose the UTC marker."""
    rendered = format_timestamp(datetime(2026, 8, 3, 23, 55, 30, tzinfo=timezone.utc))

    assert rendered.endswith("+00:00")


def test_microseconds_do_not_break_the_19_character_prefix():
    """Fractional seconds are parsed separately by Fledge, after char 19."""
    rendered = format_timestamp(
        datetime(2026, 8, 3, 23, 55, 30, 123456, tzinfo=timezone.utc))
    parsed = parse_like_fledge(rendered)

    assert (parsed.tm_hour, parsed.tm_min, parsed.tm_sec) == (23, 55, 30)
    assert rendered[19] == ".", "Fledge scans for '.' to pick up fractional seconds"
