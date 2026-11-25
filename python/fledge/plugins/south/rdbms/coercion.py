# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Type and timestamp coercion for fledge-south-rdbms (DESIGN §6, invariants 5-7).

Adapter-agnostic and pure: it consumes plain Python values (the adapter's
``normalize_value`` has already mapped driver types such as ``decimal.Decimal``
to ``float``) and produces JSON-safe datapoint values and timezone-aware UTC
timestamps.

Key rules enforced here:

* **NULL means omit** (invariant 6): a ``None`` value yields the :data:`OMIT`
  sentinel; the row mapper drops that datapoint. JSON ``null`` is never emitted.
* **Timestamps out are tz-aware UTC** (invariant 7): naive DB datetimes are
  localized with ``source_timezone`` then converted; DST-ambiguous wall times
  resolve to the earlier UTC instant (``fold=0``) with a warning.
* **Type stability per datapoint** (invariant 5): :class:`TypeStabilityTracker`
  fixes a datapoint's type on first emission; later values are coerced when
  lossless (``int`` -> ``float``) or dropped with a rate-limited warning.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - stdlib zoneinfo is 3.9+
    try:
        # Python 3.8 (the Fledge floor) gets it from the backport, pulled in by
        # python/requirements-rdbms.txt under a python_version marker.
        from backports.zoneinfo import ZoneInfo  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - neither available
        ZoneInfo = None  # type: ignore[assignment]

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"

WarnFn = Callable[[str], None]


class _Omit:
    """Sentinel type: 'omit this datapoint from the reading' (invariant 6)."""

    _instance: "Optional[_Omit]" = None

    def __new__(cls) -> "_Omit":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "OMIT"

    def __bool__(self) -> bool:  # pragma: no cover - defensive
        return False


#: Returned in place of a value that must be omitted from the reading.
OMIT = _Omit()


_INT_RE = re.compile(r"[+-]?\d+")


# --- scalar datapoint values -------------------------------------------------

def coerce_scalar(value: Any) -> Any:
    """Coerce a datapoint value to a JSON-safe Python type (DESIGN §6).

    ``None`` -> :data:`OMIT`. ``bool`` -> ``int`` (BIT -> 0/1). ``Decimal`` ->
    ``float`` (defensive; the adapter normally does this). A ``datetime`` /
    ``date`` appearing *as a value* becomes an ISO-8601 string. ``bytes`` are
    decoded as UTF-8 or hex. Everything else falls back to ``str``.

    Strings are returned verbatim (full Unicode) - numeric parsing of text is a
    per-column policy applied only to the narrow value column, see
    :func:`apply_numeric_or_string`.
    """
    if value is None:
        return OMIT
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):  # must precede date (datetime subclasses date)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return _bytes_to_str(value)
    return str(value)


def apply_numeric_or_string(value: Any) -> Any:
    """Default text-in-numeric policy for the narrow value column (DESIGN §6).

    If ``value`` is a string that cleanly parses as a finite number, emit the
    number; otherwise keep the string (e.g. ``"<0.01"``, ``"PASS"``). Non-string
    values pass through unchanged. This is the only text-in-numeric policy.
    """
    if isinstance(value, str):
        number = _try_number(value)
        return number if number is not None else value
    return value


def _try_number(text: str) -> "int | float | None":
    stripped = text.strip()
    if not stripped:
        return None
    if _INT_RE.fullmatch(stripped):
        try:
            return int(stripped)
        except ValueError:  # pragma: no cover - regex already guards
            return None
    try:
        number = float(stripped)
    except ValueError:
        return None
    # Never emit inf/nan as a datapoint value; keep the original string.
    return number if math.isfinite(number) else None


def _bytes_to_str(value: "bytes | bytearray") -> str:
    try:
        return bytes(value).decode("utf-8")
    except UnicodeDecodeError:
        return bytes(value).hex()


# --- timestamps --------------------------------------------------------------

def to_utc(
    value: Any,
    timestamp_format: str = "native",
    source_timezone: str = "UTC",
    warn: Optional[WarnFn] = None,
) -> datetime:
    """Convert a source timestamp value to a timezone-aware UTC datetime.

    ``timestamp_format``: ``native`` (driver datetime/date, or an
    ISO-8601 string as a convenience), ``epoch_s`` (seconds since the Unix
    epoch, UTC), or ``epoch_ms`` (milliseconds). Naive ``native`` datetimes are
    localized with ``source_timezone`` (invariant 7); DST-ambiguous wall times
    resolve to the earlier UTC instant (``fold=0``) and emit a warning.

    Raises ``ValueError`` if the value cannot be interpreted - the caller treats
    an unparseable timestamp as a failed row.
    """
    if value is None:
        raise ValueError("timestamp value is NULL")

    fmt = (timestamp_format or "native").lower()
    if fmt == "epoch_s":
        return datetime.fromtimestamp(_as_number(value), tz=timezone.utc)
    if fmt == "epoch_ms":
        return datetime.fromtimestamp(_as_number(value) / 1000.0, tz=timezone.utc)
    if fmt != "native":
        raise ValueError(f"unsupported timestamp_format: {timestamp_format!r}")

    # native
    if isinstance(value, str):
        value = _parse_iso(value)
    if isinstance(value, datetime):
        return _localize(value, source_timezone, warn)
    if isinstance(value, date):
        return _localize(datetime(value.year, value.month, value.day), source_timezone, warn)
    if isinstance(value, (int, float)):
        # A bare number in native mode is ambiguous; require an explicit
        # epoch_* format rather than guessing seconds vs milliseconds.
        raise ValueError(
            "numeric timestamp in native mode; set timestamp_format to epoch_s or epoch_ms"
        )
    raise ValueError(f"cannot interpret timestamp of type {type(value).__name__}")


def _localize(value: datetime, source_timezone: str, warn: Optional[WarnFn]) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    tz = _zone(source_timezone)
    earlier = value.replace(fold=0, tzinfo=tz)
    later = value.replace(fold=1, tzinfo=tz)
    if earlier.utcoffset() != later.utcoffset() and warn is not None:
        warn(
            "DST-ambiguous local time %s in %s; resolving to the earlier UTC "
            "instant (fold=0)" % (value.isoformat(), source_timezone)
        )
    return earlier.astimezone(timezone.utc)


def _zone(name: str):
    if name in (None, "", "UTC", "utc"):
        return timezone.utc
    if ZoneInfo is None:  # pragma: no cover - environment without zoneinfo
        raise ValueError("zoneinfo is unavailable; cannot use source_timezone %r" % name)
    return ZoneInfo(name)


def _parse_iso(text: str) -> datetime:
    cleaned = text.strip()
    # datetime.fromisoformat accepts a trailing 'Z' only from Python 3.11; be
    # tolerant of the common UTC 'Z' suffix on older runtimes too.
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"unparseable ISO timestamp: {text!r}") from exc


def _as_number(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid epoch timestamp")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, str):
        number = _try_number(value)
        if number is not None:
            return float(number)
    raise ValueError(f"cannot interpret epoch timestamp: {value!r}")


def format_timestamp(dt: datetime) -> str:
    """Render a tz-aware datetime as a UTC reading timestamp Fledge can parse.

    The separator is a **space**, not the ``T`` of ``isoformat()``. Fledge 3.1.0
    parses reading timestamps in ``Reading::stringToTimestamp`` with
    ``strptime(ts, "%Y-%m-%d %H:%M:%S")``, which requires a space; against a
    ``T`` it matches only the date and leaves the time zeroed, so every reading
    lands at midnight. It fails silently - the epoch cache then re-adds just the
    seconds, producing a believable ``00:00:<ss>``. Matches the format Fledge's
    own ``common.utils.local_timestamp()`` produces.
    """
    return dt.astimezone(timezone.utc).isoformat(sep=" ")


# --- type stability (invariant 5) -------------------------------------------

class TypeStabilityTracker:
    """Fix each datapoint's value type on first emission for the service life.

    On a later type mismatch the value is coerced when lossless (``int`` ->
    ``float`` where the datapoint was first seen as ``float``) or dropped
    (returns :data:`OMIT`). Drops are logged once per datapoint then counted,
    so a persistently mistyped column cannot flood the log (invariant 9).
    """

    #: Python types that map onto the same downstream numeric/string type.
    def __init__(self, warn: Optional[WarnFn] = None) -> None:
        self._types: dict[str, type] = {}
        self._drop_counts: dict[str, int] = {}
        self._warn = warn

    def reconcile(self, datapoint: str, value: Any) -> Any:
        """Return ``value`` (possibly coerced) or :data:`OMIT` on a bad mismatch."""
        if value is OMIT or value is None:
            return OMIT

        current = type(value)
        fixed = self._types.get(datapoint)
        if fixed is None:
            self._types[datapoint] = current
            return value
        if current is fixed:
            return value

        # int -> float where the datapoint is a float: lossless widen.
        if fixed is float and current is int:
            return float(value)
        # A float that happens to be integral, where the datapoint is an int:
        # widen the datapoint's fixed type to float rather than lose precision.
        if fixed is int and current is float:
            self._types[datapoint] = float
            return value

        return self._drop(datapoint, current, fixed)

    def _drop(self, datapoint: str, current: type, fixed: type) -> Any:
        count = self._drop_counts.get(datapoint, 0)
        self._drop_counts[datapoint] = count + 1
        if count == 0 and self._warn is not None:
            self._warn(
                "datapoint %r first emitted as %s; dropping incompatible %s value "
                "(further drops for this datapoint are suppressed)"
                % (datapoint, fixed.__name__, current.__name__)
            )
        return OMIT

    def drop_count(self, datapoint: str) -> int:
        """Total values dropped for ``datapoint`` (for aggregated logging/tests)."""
        return self._drop_counts.get(datapoint, 0)

    def fixed_type(self, datapoint: str) -> "type | None":
        """The type currently fixed for ``datapoint`` (``None`` if unseen)."""
        return self._types.get(datapoint)
