# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Database adapter interface for fledge-south-rdbms.

All database-specific behaviour lives behind :class:`DBAdapter` (DESIGN
invariant 2): connection, DB-API paramstyle, type normalization, error
classification, and row-limit injection. ``engine.py``, ``rowmapper.py`` and
``coercion.py`` are adapter-agnostic and speak only DB-API 2.0 shapes.

The single most important rule this module enforces is invariant 1: **the
plugin never composes SQL from values.** :meth:`DBAdapter.prepare` rewrites the
user's ``{start}`` / ``{end}`` placeholder tokens into the adapter's paramstyle
marker and records their bind order; the values themselves are always passed to
the driver as bound parameters, never interpolated into the SQL text.
"""
from __future__ import annotations

import enum
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Sequence

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"


class ErrorClass(enum.Enum):
    """Classification of a driver error, used to decide the resilience action.

    * ``TRANSIENT`` - retry with capped exponential backoff (network blips,
      connection drops, timeouts). Watermark untouched, zero readings.
    * ``AUTH`` - credentials/permission problem. Log once, idle until
      reconfigure; retrying will not help.
    * ``FATAL_SQL`` - the query itself is wrong (syntax, bad column). Log once,
      idle until reconfigure.
    """

    TRANSIENT = "transient"
    AUTH = "auth"
    FATAL_SQL = "fatal_sql"


# The only placeholder tokens the plugin recognises in user SQL (DESIGN §3).
# Matched case-insensitively; anything else in the SQL is left verbatim.
_PLACEHOLDER_RE = re.compile(r"\{(start|end)\}", re.IGNORECASE)


@dataclass
class PreparedQuery:
    """A user query with placeholders rewritten to paramstyle markers.

    :param sql: the executable SQL, with each ``{start}``/``{end}`` occurrence
        replaced by the adapter's parameter marker.
    :param param_order: the placeholder name (``"start"`` / ``"end"``) for each
        marker, in the order the driver expects positional binds. For a
        named/pyformat paramstyle this still records order so a mapping of
        binds can be built deterministically.
    :param has_placeholders: whether the original SQL contained any placeholder
        (``False`` => snapshot-mode query that runs verbatim).
    """

    sql: str
    param_order: list[str] = field(default_factory=list)
    has_placeholders: bool = False

    def bind_sequence(self, values: dict[str, Any]) -> list[Any]:
        """Build the positional bind list from a ``{name: value}`` mapping.

        A placeholder used more than once yields its value repeated in the
        right positions - the value is still bound, never interpolated.
        """
        return [values[name] for name in self.param_order]


class DBAdapter(ABC):
    """Abstract base for a database adapter.

    Concrete adapters set :attr:`paramstyle` to a DB-API 2.0 paramstyle string
    and implement the connection/normalization/classification hooks. The
    placeholder rewriting in :meth:`prepare` is shared here so every adapter
    substitutes markers identically.
    """

    #: DB-API 2.0 paramstyle. The mssql adapter uses ``"qmark"``.
    paramstyle: str = "qmark"

    #: Human-readable adapter name (registry key).
    name: str = "base"

    # -- shared placeholder handling -----------------------------------------

    def _marker(self, position: int, pname: str) -> str:
        """Return the parameter marker for the ``position``-th bind (0-based).

        Supports the common DB-API paramstyles. Only ``qmark`` is used by the
        mssql adapter; the others are implemented so further adapters need no
        change here.
        """
        style = self.paramstyle
        if style == "qmark":
            return "?"
        if style == "format":
            return "%s"
        if style == "numeric":
            return f":{position + 1}"
        if style == "named":
            return f":{pname}_{position}"
        if style == "pyformat":
            return f"%({pname}_{position})s"
        raise ValueError(f"unsupported paramstyle: {style!r}")

    def prepare(self, sql: str) -> PreparedQuery:
        """Rewrite ``{start}``/``{end}`` tokens to paramstyle markers.

        Never substitutes values - only markers. Returns a :class:`PreparedQuery`
        recording the bind order so the engine can pass values positionally.
        """
        order: list[str] = []

        def _sub(match: "re.Match[str]") -> str:
            pname = match.group(1).lower()
            marker = self._marker(len(order), pname)
            order.append(pname)
            return marker

        new_sql = _PLACEHOLDER_RE.sub(_sub, sql)
        return PreparedQuery(
            sql=new_sql,
            param_order=order,
            has_placeholders=bool(order),
        )

    # -- abstract driver hooks -----------------------------------------------

    @abstractmethod
    def connect(self, config: dict) -> Any:
        """Open and return a DB-API 2.0 connection from unwrapped config.

        Must mask any secret (password) in every log line it emits.
        """

    @abstractmethod
    def normalize_value(self, value: Any) -> Any:
        """Map a driver-native value to a plain Python type.

        e.g. ``decimal.Decimal`` -> ``float``, driver datetime -> ``datetime``,
        GUID/bytes -> ``str``. ``None`` passes through unchanged (the row mapper
        handles NULL-omission, invariant 6).
        """

    @abstractmethod
    def classify_error(self, exc: BaseException) -> ErrorClass:
        """Classify a driver exception into an :class:`ErrorClass`."""

    @abstractmethod
    def inject_row_limit(self, sql: str, n: int) -> "str | None":
        """Return ``sql`` rewritten to cap the result at ``n`` rows.

        Return ``None`` when the adapter cannot rewrite safely; the engine then
        falls back to a cursor-side ``fetchmany(n)`` cap.
        """

    # -- optional hook -------------------------------------------------------

    def close(self, connection: Any) -> None:
        """Close a connection, swallowing errors (idempotent shutdown path)."""
        try:
            if connection is not None:
                connection.close()
        except Exception:  # noqa: BLE001 - best-effort close
            pass


def parameter_names(sql: str) -> Sequence[str]:
    """Return the placeholder names present in ``sql``, in first-seen order.

    Convenience used by the engine to validate config (e.g. snapshot mode must
    have no placeholders). Lower-cased and de-duplicated preserving order.
    """
    seen: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(sql):
        name = match.group(1).lower()
        if name not in seen:
            seen.append(name)
    return seen
