# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Result-row -> reading mapping for fledge-south-rdbms (DESIGN §4, invariants 3-7).

Column roles are declared in the user's SQL via reserved, case-insensitive
aliases (``FLEDGE_*``), never in config. This module
reads ``cursor.description`` to detect those roles and converts DB-API rows into
Fledge reading dicts. It is adapter-agnostic: driver-native values are passed
through the adapter's ``normalize_value`` before coercion.

Supported shapes (DESIGN §2):

* **wide** (scenarios 1, 2, 8) - each row is one reading; non-role columns
  become datapoints named after the column; asset from ``FLEDGE_ASSET`` or
  config.
* **narrow / EAV** (scenarios 3, 4) - rows sharing ``(asset, timestamp)`` pivot
  into one reading; ``FLEDGE_DP`` names the datapoint, ``FLEDGE_VALUE`` supplies
  its value (default ``numeric_or_string`` text policy).
* **snapshot** (scenario 6) - no timestamp column; readings are stamped at
  ingestion time and no watermark is produced.

RxC numbered aliases (``FLEDGE_TS1`` …) are detected and **rejected** because
they are not supported. ``FLEDGE_STATUS`` is recognized as reserved but carries
no behaviour yet; it is simply excluded from datapoints.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence

from . import coercion
from .coercion import OMIT, TypeStabilityTracker

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"

WarnFn = Callable[[str], None]


class MappingConfigError(ValueError):
    """A result-set/config combination the plugin cannot map (fatal, not transient).

    Raised for ambiguous or unsupported alias layouts (duplicate role columns,
    RxC numbered aliases, ``mode=narrow`` without the required columns). The
    engine treats this like a fatal SQL error: log once and idle until
    reconfigure - retrying the same query cannot help.
    """


# Reserved alias -> role, all lower-cased (DESIGN §4).
#
# FLEDGE_DP is the datapoint-name column, not the asset: a narrow query
# FLEDGE_TS/FLEDGE_DP/FLEDGE_VALUE pivots its rows into one asset's
# datapoints, which is what makes it a "narrow" query at all. The asset comes
# from FLEDGE_ASSET or config.
_TS_ALIASES = {"fledge_ts"}
_ASSET_ALIASES = {"fledge_asset"}
_DP_ALIASES = {"fledge_dp"}
_VALUE_ALIASES = {"fledge_value"}
_STATUS_ALIASES = {"fledge_status"}
_WM_ALIASES = {"fledge_wm"}

# Numbered RxC variants (unsupported). DP is intentionally not numbered (DESIGN §4).
_NUMBERED_RE = re.compile(
    r"^fledge_(?:ts|asset|value|status)\d+$"
)

_ROLE_ALIASES = {
    "ts": _TS_ALIASES,
    "asset": _ASSET_ALIASES,
    "dp": _DP_ALIASES,
    "value": _VALUE_ALIASES,
    "status": _STATUS_ALIASES,
    "wm": _WM_ALIASES,
}


@dataclass
class Schema:
    """Resolved column roles for a result set."""

    mode: str  # "wide" | "narrow"
    columns: list[str]  # original column names, in order
    ts_index: Optional[int] = None
    asset_index: Optional[int] = None
    dp_index: Optional[int] = None
    value_index: Optional[int] = None
    status_index: Optional[int] = None
    wm_index: Optional[int] = None
    datapoint_indices: list[int] = field(default_factory=list)

    @property
    def has_timestamp(self) -> bool:
        return self.ts_index is not None

    @property
    def watermark_index(self) -> Optional[int]:
        """Column whose value advances the watermark: explicit WM else the ts."""
        return self.wm_index if self.wm_index is not None else self.ts_index

    @property
    def is_snapshot(self) -> bool:
        """No timestamp column => ingestion-time stamping, no watermark."""
        return self.ts_index is None


@dataclass
class MapResult:
    """Outcome of mapping one result set."""

    readings: list[dict]
    wm_candidate: Any = None  # raw (normalized) max watermark value, or None
    row_count: int = 0
    emitted: int = 0


def detect_schema(description: Sequence[Sequence[Any]], mode: str = "auto") -> Schema:
    """Detect column roles from a DB-API ``cursor.description``.

    ``mode`` is ``auto`` (narrow iff both ``FLEDGE_DP`` and a value alias are
    present, else wide), or an explicit ``wide`` / ``narrow`` override. Raises
    :class:`MappingConfigError` on ambiguous or unsupported layouts.
    """
    if not description:
        raise MappingConfigError("query returned no column description")

    columns = [str(col[0]) for col in description]
    roles: dict[str, int] = {}
    numbered: list[str] = []

    for index, name in enumerate(columns):
        lname = name.lower()
        if _NUMBERED_RE.match(lname):
            numbered.append(name)
            continue
        for role, aliases in _ROLE_ALIASES.items():
            if lname in aliases:
                if role in roles:
                    raise MappingConfigError(
                        f"duplicate {role!r} role columns: "
                        f"{columns[roles[role]]!r} and {name!r}"
                    )
                roles[role] = index
                break

    if numbered:
        raise MappingConfigError(
            "numbered RxC aliases %s are not supported; "
            "use one row per (asset, timestamp) instead" % sorted(numbered)
        )

    resolved = _resolve_mode(mode, roles, columns)

    role_indices = {roles.get(r) for r in ("ts", "asset", "wm", "status")}
    role_indices.discard(None)
    if resolved == "narrow":
        # DP and VALUE are consumed by the pivot, not emitted as columns.
        role_indices.update({roles.get("dp"), roles.get("value")})
        role_indices.discard(None)
    datapoint_indices = [i for i in range(len(columns)) if i not in role_indices]

    return Schema(
        mode=resolved,
        columns=columns,
        ts_index=roles.get("ts"),
        asset_index=roles.get("asset"),
        dp_index=roles.get("dp"),
        value_index=roles.get("value"),
        status_index=roles.get("status"),
        wm_index=roles.get("wm"),
        datapoint_indices=datapoint_indices if resolved == "wide" else [],
    )


def _resolve_mode(mode: str, roles: dict, columns: list) -> str:
    mode = (mode or "auto").lower()
    has_narrow_cols = "dp" in roles and "value" in roles
    if mode == "auto":
        return "narrow" if has_narrow_cols else "wide"
    if mode == "narrow":
        if not has_narrow_cols:
            raise MappingConfigError(
                "mode=narrow requires both a FLEDGE_DP datapoint "
                "column and a FLEDGE_VALUE value column"
            )
        return "narrow"
    if mode == "wide":
        return "wide"
    raise MappingConfigError(f"unknown mode: {mode!r} (expected auto|wide|narrow)")


def map_rows(
    schema: Schema,
    rows: Sequence[Sequence[Any]],
    adapter: Any,
    *,
    asset_name: str = "rdbms",
    timestamp_format: str = "native",
    source_timezone: str = "UTC",
    watermark_type: Optional[str] = None,
    tracker: Optional[TypeStabilityTracker] = None,
    warn: Optional[WarnFn] = None,
    now: Optional[datetime] = None,
) -> MapResult:
    """Convert result rows into Fledge readings for the given ``schema``.

    ``now`` (default ``datetime.now(UTC)``) stamps snapshot/timestamp-less rows;
    it is injectable for deterministic tests. ``tracker`` enforces per-datapoint
    type stability across polls (pass the same instance each poll). The returned
    ``wm_candidate`` is the max watermark-column value among *converted* rows in
    the driver's own value space (for binding the next ``{start}``).
    """
    tracker = tracker if tracker is not None else TypeStabilityTracker(warn=warn)
    now = now if now is not None else datetime.now(timezone.utc)

    if schema.mode == "narrow":
        return _map_narrow(
            schema, rows, adapter, asset_name, timestamp_format,
            source_timezone, watermark_type, tracker, warn, now,
        )
    return _map_wide(
        schema, rows, adapter, asset_name, timestamp_format,
        source_timezone, watermark_type, tracker, warn, now,
    )


# --- wide --------------------------------------------------------------------

def _map_wide(schema, rows, adapter, asset_name, tsfmt, srctz, wm_type, tracker, warn, now):
    readings: list[dict] = []
    wm_candidate: Any = None

    for row in rows:
        asset = _asset_for(row, schema, asset_name)
        timestamp = _row_timestamp(row, schema, tsfmt, srctz, warn, now)
        if timestamp is None:
            continue  # unparseable timestamp => skip row (fail-closed for that row)

        datapoints: dict[str, Any] = {}
        for index in schema.datapoint_indices:
            name = schema.columns[index]
            value = coercion.coerce_scalar(adapter.normalize_value(row[index]))
            if value is OMIT:
                continue  # NULL => omit datapoint (invariant 6)
            value = tracker.reconcile(name, value)
            if value is OMIT:
                continue
            datapoints[name] = value

        wm_candidate = _fold_watermark(wm_candidate, row, schema, adapter, wm_type)

        if datapoints:
            readings.append(_reading(asset, timestamp, datapoints))

    return MapResult(readings=readings, wm_candidate=wm_candidate,
                     row_count=len(rows), emitted=len(readings))


# --- narrow / EAV ------------------------------------------------------------

def _map_narrow(schema, rows, adapter, asset_name, tsfmt, srctz, wm_type, tracker, warn, now):
    # Preserve first-seen (asset, timestamp) group order.
    groups: "dict[tuple, dict]" = {}
    order: list[tuple] = []
    wm_candidate: Any = None

    for row in rows:
        dp_raw = row[schema.dp_index]
        if dp_raw is None:
            continue  # cannot name a datapoint without FLEDGE_DP
        asset = _asset_for(row, schema, asset_name)
        timestamp = _row_timestamp(row, schema, tsfmt, srctz, warn, now)
        if timestamp is None:
            continue

        wm_candidate = _fold_watermark(wm_candidate, row, schema, adapter, wm_type)

        dp_name = _strip_pad(dp_raw)
        if not dp_name:
            continue  # an all-blank tag column cannot name a datapoint
        value = coercion.coerce_scalar(adapter.normalize_value(row[schema.value_index]))
        if value is OMIT:
            continue  # NULL value => omit (invariant 6)
        value = coercion.apply_numeric_or_string(value)
        value = tracker.reconcile(dp_name, value)
        if value is OMIT:
            continue

        key = (asset, timestamp)
        group = groups.get(key)
        if group is None:
            group = {"asset": asset, "timestamp": timestamp, "readings": {}}
            groups[key] = group
            order.append(key)
        group["readings"][dp_name] = value

    readings = [
        _reading(groups[k]["asset"], groups[k]["timestamp"], groups[k]["readings"])
        for k in order
        if groups[k]["readings"]
    ]
    return MapResult(readings=readings, wm_candidate=wm_candidate,
                     row_count=len(rows), emitted=len(readings))


# --- shared helpers ----------------------------------------------------------

def _asset_for(row, schema: Schema, default: str) -> str:
    if schema.asset_index is not None:
        raw = row[schema.asset_index]
        if raw is not None:
            name = _strip_pad(raw)
            if name:
                return name
    return default


def _strip_pad(raw: Any) -> str:
    """Trim fixed-width padding from a name column.

    A ``CHAR(n)``/``NCHAR(n)`` column blank-pads to its declared width, so
    'Line-001' in an NCHAR(10) comes back as 'Line-001  '. Left in place the
    padding becomes part of the asset or datapoint name, which splits one
    logical asset into two and - because Fledge stores the padded name in
    ``statistics`` but the trimmed name in ``asset_tracker`` - makes the South
    page report a reading count of zero while the data flows normally.

    Only the trailing side is stripped: that is the part the database added.
    Leading whitespace is left alone, on the grounds that it came from the data.
    Applied to *names* only; string values pass through untouched.
    """
    return str(raw).rstrip()


def _row_timestamp(row, schema: Schema, tsfmt, srctz, warn, now) -> Optional[str]:
    if schema.ts_index is None:
        return coercion.format_timestamp(now)  # snapshot / ingestion-time
    raw = row[schema.ts_index]
    try:
        return coercion.format_timestamp(coercion.to_utc(raw, tsfmt, srctz, warn))
    except ValueError as exc:
        if warn is not None:
            warn(f"skipping row with bad timestamp {raw!r}: {exc}")
        return None


def _fold_watermark(current, row, schema: Schema, adapter, wm_type) -> Any:
    if wm_type is None or schema.watermark_index is None:
        return current
    raw = adapter.normalize_value(row[schema.watermark_index])
    if raw is None:
        return current
    if current is None:
        return raw
    try:
        return raw if raw > current else current
    except TypeError:
        return current


def _reading(asset: str, timestamp: str, datapoints: dict) -> dict:
    return {
        "asset": asset,
        "timestamp": timestamp,
        "key": str(uuid.uuid4()),
        "readings": datapoints,
    }
