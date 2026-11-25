# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Fledge south plugin: RDBMS.

Polls a relational database with a user-authored SQL query on Fledge's south
service schedule and converts result rows into readings. This module is the
thin boundary between Fledge and the plugin's engine - it holds the config
schema and the lifecycle functions and no business logic (that lives in
``engine.py`` / ``rowmapper.py`` / ``coercion.py`` / ``watermark.py``).

See ``DESIGN.md`` for the architecture. The current release supports MSSQL
only. Watermark state persists to a JSON file in the Fledge data
directory because Fledge 3.1.0 exposes no plugin-data persistence callback to
poll-mode Python plugins (see ``watermark.py``).
"""
from __future__ import annotations

import copy
import logging
from typing import Any

try:  # pragma: no cover - Fledge install path
    from fledge.common import logger
except ImportError:  # pragma: no cover - test shim falls back to stdlib
    logger = None  # type: ignore[assignment]

try:
    from . import engine
    from .engine import ConfigError
except ImportError:
    # Fledge 3.1.0's C++ loader (PluginInterfaceInit) puts the *plugin
    # directory* on sys.path and imports this file by bare name, so it runs as a
    # top-level module with no parent package and the relative import above
    # fails.
    #
    # Importing the siblings bare (`import engine`) does not fix it: engine.py,
    # rowmapper.py and the adapters use relative imports among themselves, and
    # those fail the same way one level down. What they need is a real package
    # to be relative *to*.
    #
    # So register this directory as a package explicitly. It cannot be
    # registered under its own name ("rdbms"): the loader has already bound that
    # name in sys.modules to this module, and a module cannot also be a package.
    # Hence the private alias - relative imports inside the siblings resolve
    # against it, and nothing else ever refers to it by name.
    import importlib
    import importlib.util
    import sys
    from pathlib import Path

    _pkg_dir = Path(__file__).resolve().parent
    _pkg_name = "_fledge_south_" + _pkg_dir.name

    if _pkg_name not in sys.modules:
        _spec = importlib.util.spec_from_file_location(
            _pkg_name,
            _pkg_dir / "__init__.py",
            submodule_search_locations=[str(_pkg_dir)],
        )
        _pkg = importlib.util.module_from_spec(_spec)
        # Must be in sys.modules before any submodule is imported, or their
        # relative imports will not find the parent.
        sys.modules[_pkg_name] = _pkg
        _spec.loader.exec_module(_pkg)

    engine = importlib.import_module(_pkg_name + ".engine")
    ConfigError = engine.ConfigError


__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"
__version__ = "3.1.0"


if logger is not None:
    _LOGGER = logger.setup(__name__, level=logging.INFO)  # type: ignore[attr-defined]
else:  # pragma: no cover
    _LOGGER = logging.getLogger(__name__)


# --- Configuration schema ----------------------------------------------------

_DEFAULT_CONFIG: dict[str, dict[str, Any]] = {
    "plugin": {
        "description": "RDBMS south plugin",
        "type": "string",
        "default": "rdbms",
        "readonly": "true",
        "displayName": "Plugin",
        "order": "1",
        "group": "Basic",
    },
    "assetName": {
        "description": "Default asset name (used when no FLEDGE_ASSET column is present)",
        "type": "string",
        "default": "rdbms",
        "displayName": "Asset Name",
        "order": "2",
        "group": "Basic",
    },
    "mode": {
        "description": "Row-mapping mode. 'auto' picks narrow vs wide by alias detection.",
        "type": "enumeration",
        "options": ["auto", "wide", "narrow"],
        "default": "auto",
        "displayName": "Mapping Mode",
        "order": "3",
        "group": "Basic",
    },
    "adapter": {
        "description": "Database adapter (MSSQL)",
        "type": "enumeration",
        "options": ["mssql"],
        "default": "mssql",
        "displayName": "Adapter",
        "order": "10",
        "group": "Connection",
    },
    "driver": {
        "description": "ODBC driver name as registered with unixODBC",
        "type": "string",
        "default": "ODBC Driver 18 for SQL Server",
        "displayName": "ODBC Driver",
        "order": "11",
        "group": "Connection",
    },
    "host": {
        "description": "SQL Server hostname or IP",
        "type": "string",
        "default": "localhost",
        "displayName": "Host",
        "order": "12",
        "group": "Connection",
    },
    "port": {
        "description": "SQL Server TCP port",
        "type": "integer",
        "default": "1433",
        "displayName": "Port",
        "order": "13",
        "group": "Connection",
    },
    "database": {
        "description": "Database (catalog) name",
        "type": "string",
        "default": "",
        "displayName": "Database",
        "order": "14",
        "group": "Connection",
    },
    "user": {
        "description": "Login user name",
        "type": "string",
        "default": "",
        "displayName": "User",
        "order": "15",
        "group": "Connection",
    },
    "password": {
        "description": "Login password (never logged)",
        "type": "password",
        "default": "",
        "displayName": "Password",
        "order": "16",
        "group": "Connection",
    },
    "encrypt": {
        "description": "Encrypt the connection (ODBC Driver 18 defaults to on)",
        "type": "boolean",
        "default": "true",
        "displayName": "Encrypt",
        "order": "17",
        "group": "Connection",
    },
    "trustServerCertificate": {
        "description": "Trust a self-signed server certificate (dev only)",
        "type": "boolean",
        "default": "false",
        "displayName": "Trust Server Certificate",
        "order": "18",
        "group": "Connection",
    },
    "odbcExtra": {
        "description": "Extra ODBC connection-string options appended verbatim (k=v;k=v)",
        "type": "string",
        "default": "",
        "displayName": "ODBC Extra",
        "order": "19",
        "group": "Connection",
    },
    "sql": {
        "description": (
            "SQL query. Use {start}/{end} placeholders (bound as parameters) for "
            "watermarked polling; declare column roles with FLEDGE_* aliases."
        ),
        "type": "string",
        # Fledge 3.1.0 refuses to create the whole category when a mandatory item
        # defaults to an empty string (configuration_manager._validate_category_val),
        # so this ships a replace-me template rather than "". It is deliberately
        # placeholder-free to match the default watermarkType of 'none': left
        # unedited it passes plugin_init and fails on the first poll with the
        # server's own "Invalid object name 'my_table'", which points at the
        # problem far better than an idle service would.
        "default": "SELECT sample_time AS FLEDGE_TS, reading_value FROM my_table",
        "displayName": "SQL Query",
        "order": "20",
        "group": "Query",
        "mandatory": "true",
    },
    "watermarkType": {
        "description": "Incremental watermark column type; 'none' = snapshot (re-read each poll)",
        "type": "enumeration",
        "options": ["none", "datetime", "id"],
        "default": "none",
        "displayName": "Watermark Type",
        "order": "30",
        "group": "Watermark",
    },
    "overlapSeconds": {
        "description": "Re-read window subtracted from the watermark for {start} (absorbs late rows)",
        "type": "integer",
        "default": "300",
        "displayName": "Overlap (seconds)",
        "order": "31",
        "group": "Watermark",
    },
    "lagSeconds": {
        "description": "Delay applied to {end} = now - lag (lets in-flight transactions settle)",
        "type": "integer",
        "default": "0",
        "displayName": "Lag (seconds)",
        "order": "32",
        "group": "Watermark",
    },
    "sourceTimezone": {
        "description": "IANA timezone of naive DB timestamps (localized then converted to UTC)",
        "type": "string",
        "default": "UTC",
        "displayName": "Source Timezone",
        "order": "40",
        "group": "Coercion",
    },
    "timestampFormat": {
        "description": "How timestamp columns are encoded",
        "type": "enumeration",
        "options": ["native", "epoch_s", "epoch_ms"],
        "default": "native",
        "displayName": "Timestamp Format",
        "order": "41",
        "group": "Coercion",
    },
    "maxRows": {
        "description": "Maximum rows fetched per poll (caps memory)",
        "type": "integer",
        "default": "10000",
        "displayName": "Max Rows",
        "order": "50",
        "group": "Tuning",
    },
}


# --- Fledge lifecycle --------------------------------------------------------

def plugin_info() -> dict:
    return {
        "name": "rdbms",
        "version": __version__,
        "type": "south",
        "mode": "poll",
        "interface": "2.0",
        "config": _DEFAULT_CONFIG,
    }


def plugin_init(config: dict) -> dict:
    """Validate config and build the engine. Does NOT open a DB connection.

    A configuration error yields a dead handle (``alive=False``) rather than an
    exception, so a misconfigured service idles cleanly instead of crashing the
    south service; fix the config and reconfigure to recover.
    """
    values = _unwrap(config)
    handle: dict[str, Any] = {"config": values, "engine": None, "alive": False}
    try:
        handle["engine"] = engine.build_engine(values)
        handle["alive"] = True
        _LOGGER.info(
            "plugin_init: adapter=%s host=%s database=%s mode=%s watermark=%s",
            values.get("adapter"), values.get("host"), values.get("database"),
            values.get("mode"), values.get("watermarkType"),
        )
    except ConfigError as exc:
        _LOGGER.error("plugin_init: invalid configuration; plugin idle: %s", exc)
    return handle


def plugin_poll(handle: dict) -> list:
    """One poll cycle. Returns readings (possibly empty); never raises."""
    if not handle or not handle.get("alive") or handle.get("engine") is None:
        return []
    try:
        return handle["engine"].poll()
    except Exception:  # noqa: BLE001 - top-level catch-all per south-plugin contract
        _LOGGER.exception("plugin_poll: unexpected exception; returning []")
        return []


def plugin_reconfigure(handle: dict, new_config: dict) -> dict:
    """Rebuild the handle from ``new_config``; keep the old one on failure."""
    _LOGGER.info("plugin_reconfigure: rebuilding handle")
    new_handle = plugin_init(new_config)
    if not new_handle.get("alive"):
        _LOGGER.warning("plugin_reconfigure: new config invalid; keeping current handle")
        return handle
    plugin_shutdown(handle)
    return new_handle


def plugin_shutdown(handle: dict) -> None:
    """Close the connection and mark the handle dead (idempotent)."""
    if not handle:
        return
    eng = handle.get("engine")
    if eng is not None:
        try:
            eng.shutdown()
        except Exception:  # noqa: BLE001 - best-effort shutdown
            _LOGGER.exception("plugin_shutdown: error during shutdown")
    handle["alive"] = False
    _LOGGER.info("plugin_shutdown: complete")


# --- helpers -----------------------------------------------------------------

def _unwrap(config: dict) -> dict:
    """Pull ``.value`` out of each Fledge config item; pass plain values through."""
    out: dict[str, Any] = {}
    for key, item in (config or {}).items():
        if isinstance(item, dict) and "value" in item:
            out[key] = item["value"]
        else:
            out[key] = item
    return out


def _default_config_copy() -> dict:
    return copy.deepcopy(_DEFAULT_CONFIG)
