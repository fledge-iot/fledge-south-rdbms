# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Poll orchestration for fledge-south-rdbms (DESIGN §5, invariants 1, 4, 9).

The engine is adapter-agnostic: it speaks only to a :class:`DBAdapter` and to
the pure-Python ``rowmapper`` / ``coercion`` / ``watermark`` modules. One
:meth:`Engine.poll` does:

1. compute ``{start}`` / ``{end}`` binds from the watermark and config, and pass
   them to the driver as **bound parameters** - never string-interpolated
   (invariant 1);
2. execute the prepared query, capping the result at ``max_rows``;
3. map rows to readings and advance the watermark from the converted rows;
4. commit the watermark only on a fully successful poll (invariant 4);
5. on failure, return zero readings, leave the watermark untouched, and log with
   state-change aggregation rather than per-poll spam (invariant 9).

Datetime binds are naive datetimes in ``source_timezone`` wall-clock space, so
they round-trip against the common naive DB ``DATETIME`` column; the same
``source_timezone`` governs the reading-timestamp -> UTC conversion, keeping the
two consistent. Reconnect backoff is non-blocking: a transient failure gates the
next connection attempt behind an injectable monotonic clock so ``poll`` never
sleeps the Fledge south thread.
"""
from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from . import rowmapper
from .adapters.base import DBAdapter, ErrorClass
from .coercion import TypeStabilityTracker, _zone  # _zone: source-tz resolver
from .rowmapper import MappingConfigError
from .watermark import WatermarkStore, state_path

try:  # pragma: no cover - Fledge install path
    from fledge.common import logger
except ImportError:  # pragma: no cover - test/stdlib fallback
    logger = None  # type: ignore[assignment]

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"

if logger is not None:
    _LOGGER = logger.setup(__name__, level=logging.INFO)  # type: ignore[attr-defined]
else:  # pragma: no cover
    _LOGGER = logging.getLogger(__name__)

_BACKOFF_MIN = 1.0
_BACKOFF_MAX = 60.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ConfigError(ValueError):
    """Invalid plugin configuration (fatal - idle until reconfigure)."""


@dataclass
class EngineConfig:
    """Parsed, typed view of the unwrapped plugin config."""

    asset_name: str
    mode: str
    sql: str
    watermark_type: Optional[str]
    overlap: int
    lag: int
    source_timezone: str
    timestamp_format: str
    max_rows: int
    adapter_name: str

    @classmethod
    def from_values(cls, values: dict) -> "EngineConfig":
        wm = (values.get("watermarkType") or "").strip().lower()
        watermark_type = wm if wm in ("datetime", "id") else None
        sql = (values.get("sql") or "").strip()
        if not sql:
            raise ConfigError("sql is required")
        return cls(
            asset_name=(values.get("assetName") or "rdbms").strip() or "rdbms",
            mode=(values.get("mode") or "auto").strip().lower(),
            sql=sql,
            watermark_type=watermark_type,
            overlap=_int(values.get("overlapSeconds"), 300, "overlapSeconds"),
            lag=_int(values.get("lagSeconds"), 0, "lagSeconds"),
            source_timezone=(values.get("sourceTimezone") or "UTC").strip() or "UTC",
            timestamp_format=(values.get("timestampFormat") or "native").strip().lower(),
            max_rows=_int(values.get("maxRows"), 10000, "maxRows", minimum=1),
            adapter_name=(values.get("adapter") or "mssql").strip().lower(),
        )


def _int(raw: Any, default: int, name: str, minimum: Optional[int] = None) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def fingerprint_sql(sql: str) -> str:
    """Stable fingerprint of the SQL text (for watermark change detection)."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()[:16]


def render_bound_sql(sql: str, params: "Sequence[Any]") -> str:
    """Inline bound values into ``sql`` to produce a readable DEBUG log line.

    **Display only - never execute this.** The driver is always handed the
    parameters separately (invariant 1); this rendering exists purely so an
    operator can see the ``{start}``/``{end}`` window a poll actually used.
    A window that does not overlap the data - usually a ``source_timezone``
    that disagrees with the column - is otherwise invisible: the query
    succeeds, returns nothing, and the watermark never moves.

    Whitespace is collapsed so a multi-line query stays on one syslog line.
    """
    rendered = sql
    for value in params:
        rendered = rendered.replace("?", _sql_literal(value), 1)
    return " ".join(rendered.split())


def _sql_literal(value: Any) -> str:
    """A value as it would appear inline in SQL. For logs, not for execution."""
    if value is None:
        return "NULL"
    if isinstance(value, datetime):
        return "'{}'".format(value.isoformat(sep=" "))
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    return "'{}'".format(str(value).replace("'", "''"))


class Engine:
    """Owns the connection, watermark and type-stability state for one service."""

    def __init__(
        self,
        adapter: DBAdapter,
        config: EngineConfig,
        raw_values: dict,
        watermark: WatermarkStore,
        now_fn: Callable[[], float] = time.monotonic,
        wall_now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._adapter = adapter
        self._config = config
        self._raw = raw_values
        self._wm = watermark
        self._now = now_fn
        self._wall_now = wall_now_fn if wall_now_fn is not None else _utc_now
        self._prepared = adapter.prepare(config.sql)
        self._tracker = TypeStabilityTracker(warn=_LOGGER.warning)

        self._connection: Any = None
        self._fatal = False           # auth/fatal/config: idle until reconfigure
        self._down = False            # transient outage in progress (for aggregation)
        self._backoff = _BACKOFF_MIN
        self._next_retry = 0.0

        self._validate()
        self._wm.load()

    # -- validation ----------------------------------------------------------

    def _validate(self) -> None:
        has_ph = self._prepared.has_placeholders
        wm = self._config.watermark_type
        if has_ph and wm is None:
            raise ConfigError(
                "SQL uses {start}/{end} placeholders but no watermarkType is set; "
                "set watermarkType to datetime or id"
            )
        if not has_ph and wm is not None:
            raise ConfigError(
                "snapshot query (no placeholders) must not set a watermarkType"
            )
        if wm == "id" and "end" in self._prepared.param_order:
            raise ConfigError(
                "{end} is only supported with watermarkType=datetime; "
                "an id watermark query should bound only with {start}"
            )

    # -- public API ----------------------------------------------------------

    def poll(self) -> list[dict]:
        """Run one poll cycle. Returns readings (possibly empty); never raises."""
        if self._fatal:
            return []
        if self._connection is None and self._now() < self._next_retry:
            return []  # inside reconnect backoff window

        try:
            rows, description = self._execute()
        except Exception as exc:  # noqa: BLE001 - classify and handle centrally
            return self._handle_error(exc)

        try:
            schema = rowmapper.detect_schema(description, self._config.mode)
            result = rowmapper.map_rows(
                schema,
                rows,
                self._adapter,
                asset_name=self._config.asset_name,
                timestamp_format=self._config.timestamp_format,
                source_timezone=self._config.source_timezone,
                watermark_type=self._config.watermark_type,
                tracker=self._tracker,
                warn=_LOGGER.warning,
            )
        except MappingConfigError as exc:
            _LOGGER.error("fatal mapping error; idling until reconfigure: %s", exc)
            self._fatal = True
            return []

        if _LOGGER.isEnabledFor(logging.DEBUG):
            # Separates "the query matched nothing" from "rows came back but
            # mapped to nothing" (all-NULL rows, unparseable timestamps).
            _LOGGER.debug(
                "mapped %d row(s) -> %d reading(s); watermark %r -> candidate %r",
                result.row_count, len(result.readings),
                self._wm.value, result.wm_candidate,
            )

        if self._down:
            _LOGGER.info("database recovered; resuming polling")
            self._down = False
        self._backoff = _BACKOFF_MIN

        self._wm.advance(result.wm_candidate)
        self._wm.commit()
        return result.readings

    def shutdown(self) -> None:
        """Close the connection (idempotent)."""
        self._adapter.close(self._connection)
        self._connection = None

    # -- execution -----------------------------------------------------------

    def _execute(self) -> "tuple[list, Any]":
        if self._connection is None:
            self._connection = self._adapter.connect(self._raw)

        binds = self._compute_binds()
        params = self._prepared.bind_sequence(binds)

        sql = self._prepared.sql
        limited = self._adapter.inject_row_limit(sql, self._config.max_rows)
        if limited is not None:
            sql = limited

        # Rendering the bound values costs a little string work, so only do it
        # when someone is actually listening at DEBUG.
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("poll query: %s", render_bound_sql(sql, params))

        cursor = self._connection.cursor()
        try:
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            rows = list(cursor.fetchmany(self._config.max_rows))
            description = cursor.description
        finally:
            try:
                cursor.close()
            except Exception:  # noqa: BLE001 - best effort
                pass
        _LOGGER.debug("fetched %d row(s)", len(rows))
        return rows, description

    def _compute_binds(self) -> dict:
        wm = self._config.watermark_type
        order = self._prepared.param_order
        if not order:
            return {}
        binds: dict[str, Any] = {}
        if wm == "datetime":
            now_local = self._local_now()
            end_dt = now_local - timedelta(seconds=self._config.lag)
            seed = self._wm.value if self._wm.value is not None else end_dt
            binds["end"] = end_dt
            binds["start"] = seed - timedelta(seconds=self._config.overlap)
        elif wm == "id":
            seed = self._wm.value if self._wm.value is not None else 0
            binds["start"] = seed - self._config.overlap
            if "end" in order:  # guarded out in _validate, but keep bind total
                binds["end"] = seed
        return binds

    def _local_now(self) -> datetime:
        """Wall-clock 'now' in source_timezone, as a naive datetime."""
        tz = _zone(self._config.source_timezone)
        return self._wall_now().astimezone(tz).replace(tzinfo=None)

    # -- error handling ------------------------------------------------------

    def _handle_error(self, exc: BaseException) -> list[dict]:
        self._adapter.close(self._connection)
        self._connection = None

        cls = self._classify(exc)
        if cls is ErrorClass.TRANSIENT:
            if not self._down:
                _LOGGER.warning("database unavailable; will retry with backoff: %s", exc)
                self._down = True
            self._backoff = min(self._backoff * 2, _BACKOFF_MAX) if self._down else _BACKOFF_MIN
            self._next_retry = self._now() + self._backoff
            return []

        # AUTH / FATAL_SQL - retrying cannot help.
        _LOGGER.error("fatal database error (%s); idling until reconfigure: %s", cls.value, exc)
        self._fatal = True
        return []

    def _classify(self, exc: BaseException) -> ErrorClass:
        try:
            return self._adapter.classify_error(exc)
        except Exception:  # noqa: BLE001 - a broken classifier must not crash the poll
            return ErrorClass.TRANSIENT


# --- construction from Fledge config ----------------------------------------

def build_engine(values: dict, now_fn: Callable[[], float] = time.monotonic) -> Engine:
    """Build an :class:`Engine` from unwrapped config values.

    Used by ``rdbms.py`` at ``plugin_init`` time. Imports the concrete adapter
    lazily via the registry (so the DB driver loads only here, not at module
    import). Raises :class:`ConfigError` on invalid configuration.
    """
    from .adapters import get_adapter

    config = EngineConfig.from_values(values)
    adapter = get_adapter(config.adapter_name)
    fp = fingerprint_sql(config.sql)
    store = WatermarkStore(
        state_path(config.asset_name),
        wm_type=config.watermark_type,
        fingerprint=fp,
        warn=_LOGGER.warning,
    )
    return Engine(adapter, config, values, store, now_fn=now_fn)
