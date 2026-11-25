# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Microsoft SQL Server adapter (pyodbc + ODBC Driver 18).

``pyodbc`` is imported lazily inside :meth:`connect` so the pure-Python core and
its unit tests never require the driver to be installed. The connection string
is built from the plugin's connection-group config; the password is masked in
every log line.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from .base import DBAdapter, ErrorClass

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

_DEFAULT_DRIVER = "ODBC Driver 18 for SQL Server"

# SQLSTATE classes we treat as transient (retry with backoff). 08xxx = connection
# exceptions; HYT00/HYT01 = timeouts; 40001 = serialization/deadlock victim.
_TRANSIENT_STATES = {"HYT00", "HYT01", "40001", "40143"}
_AUTH_STATES = {"28000", "42000"}  # invalid authorization / permission denied

# pyodbc exception class names, used when no SQLSTATE is available.
_TRANSIENT_EXC = {"OperationalError", "InterfaceError"}
_FATAL_EXC = {"ProgrammingError", "DataError", "NotSupportedError", "IntegrityError"}

# Only a plain leading SELECT is safe to rewrite with TOP; anything else
# (CTEs, EXEC, an existing TOP/DISTINCT) falls back to a cursor-side cap.
_SELECT_HEAD_RE = re.compile(r"^\s*SELECT\s+(?!TOP\b|DISTINCT\b)", re.IGNORECASE)


class MSSQLAdapter(DBAdapter):
    paramstyle = "qmark"
    name = "mssql"

    # -- connection ----------------------------------------------------------

    def connect(self, config: dict) -> Any:
        import pyodbc  # lazy: driver only needed at connection time

        conn_str = build_connection_string(config)
        _LOGGER.info("connecting to SQL Server: %s", mask_connection_string(conn_str))
        # autocommit read path; the plugin never writes to the source (invariant 8).
        return pyodbc.connect(conn_str, autocommit=True)

    # -- normalization -------------------------------------------------------

    def normalize_value(self, value: Any) -> Any:
        # decimal.Decimal -> float; UUID/bytes handled by coercion.coerce_scalar.
        # pyodbc already returns datetime/date/int/float/str for the common
        # types, so most values pass straight through.
        import decimal

        if isinstance(value, decimal.Decimal):
            return float(value)
        return value

    # -- error classification ------------------------------------------------

    def classify_error(self, exc: BaseException) -> ErrorClass:
        state = _sqlstate(exc)
        if state:
            if state in _AUTH_STATES:
                return ErrorClass.AUTH
            if state[:2] == "08" or state in _TRANSIENT_STATES:
                return ErrorClass.TRANSIENT
            return ErrorClass.FATAL_SQL
        # No SQLSTATE - fall back to the exception class name.
        name = type(exc).__name__
        if name in _TRANSIENT_EXC:
            return ErrorClass.TRANSIENT
        if name in _FATAL_EXC:
            return ErrorClass.FATAL_SQL
        return ErrorClass.TRANSIENT  # default to retryable rather than idle

    # -- row limiting --------------------------------------------------------

    def inject_row_limit(self, sql: str, n: int) -> Optional[str]:
        if n <= 0:
            return None
        if _SELECT_HEAD_RE.match(sql):
            return _SELECT_HEAD_RE.sub(lambda m: m.group(0).rstrip() + f" TOP ({n}) ", sql, count=1)
        return None  # cursor-side fetchmany(n) cap


_NEEDS_BRACES_RE = re.compile(r"[;{}=]|^\s|\s$")
_SECRET_KEYS_RE = re.compile(
    r"(?<![A-Za-z0-9_])(PWD|Password)(\s*=\s*)(\{(?:[^}]|\}\})*\}|[^;]*)",
    re.IGNORECASE,
)


def _odbc_value(value: object) -> str:
    """Return ``value`` quoted for an ODBC connection string.

    A value holding ``;``, ``{``, ``}``, ``=`` or leading/trailing whitespace is
    wrapped in braces with ``}`` doubled, so it cannot end the setting early or
    inject another keyword. Plain values are left unquoted.
    """
    text = str(value)
    if _NEEDS_BRACES_RE.search(text):
        return "{" + text.replace("}", "}}") + "}"
    return text


def build_connection_string(config: dict) -> str:
    """Build an ODBC connection string from unwrapped connection config.

    Recognised keys: ``driver``, ``host``, ``port``, ``database``, ``user``,
    ``password``, ``encrypt``, ``trustServerCertificate``, ``odbcExtra``.
    Values are escaped so special characters (for example ``;`` or ``}`` in a
    password) cannot break the string or add settings. ``odbcExtra`` is
    appended verbatim for driver-specific options and is trusted configuration.
    """
    driver = (config.get("driver") or _DEFAULT_DRIVER).strip()
    host = (config.get("host") or "localhost").strip()
    port = str(config.get("port") or "1433").strip()
    server = f"{host},{port}" if port else host

    parts = [f"DRIVER={{{driver.replace('}', '}}')}}}", f"SERVER={_odbc_value(server)}"]
    if config.get("database"):
        parts.append(f"DATABASE={_odbc_value(config['database'])}")
    if config.get("user"):
        parts.append(f"UID={_odbc_value(config['user'])}")
    if config.get("password"):
        parts.append(f"PWD={_odbc_value(config['password'])}")
    parts.append(f"Encrypt={'yes' if _truthy(config.get('encrypt'), True) else 'no'}")
    parts.append(
        f"TrustServerCertificate={'yes' if _truthy(config.get('trustServerCertificate'), False) else 'no'}"
    )

    conn_str = ";".join(parts)
    extra = (config.get("odbcExtra") or "").strip()
    if extra:
        conn_str = conn_str + ";" + extra.lstrip(";")
    return conn_str


def mask_connection_string(conn_str: str) -> str:
    """Return ``conn_str`` with every ``PWD=`` / ``Password=`` value replaced by ``***``.

    Handles brace-quoted values (which may contain ``;``) and secrets supplied
    through ``odbcExtra``.
    """
    return _SECRET_KEYS_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", conn_str)


def _truthy(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _sqlstate(exc: BaseException) -> Optional[str]:
    """Extract a 5-character SQLSTATE from a pyodbc error, if present."""
    args = getattr(exc, "args", None)
    if args and isinstance(args[0], str) and len(args[0]) == 5:
        return args[0].upper()
    return None
