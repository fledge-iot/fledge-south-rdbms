"""Shared constants/helpers for integration tests (importable, unlike conftest)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

HOST = os.environ.get("RDBMS_IT_HOST", "127.0.0.1")
PORT = os.environ.get("RDBMS_IT_PORT", "14330")
USER = os.environ.get("RDBMS_IT_USER", "sa")
PASSWORD = os.environ.get("RDBMS_IT_PASSWORD", "Fledge!Passw0rd")
DRIVER = os.environ.get("RDBMS_IT_DRIVER", "ODBC Driver 18 for SQL Server")
DATABASE = "rdbms_it"


def base_conn_str(database: str = "master") -> str:
    return (
        f"DRIVER={{{DRIVER}}};SERVER={HOST},{PORT};DATABASE={database};"
        f"UID={USER};PWD={PASSWORD};Encrypt=no;TrustServerCertificate=yes"
    )


def plugin_config(**overrides) -> dict:
    """A Fledge-shaped ({'value':...}) config pointed at the test container."""
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    cfg = {k: {"value": v["default"]} for k, v in plugin._DEFAULT_CONFIG.items()}
    cfg["host"]["value"] = HOST
    cfg["port"]["value"] = PORT
    cfg["database"]["value"] = DATABASE
    cfg["user"]["value"] = USER
    cfg["password"]["value"] = PASSWORD
    cfg["driver"]["value"] = DRIVER
    cfg["encrypt"]["value"] = "false"
    cfg["trustServerCertificate"]["value"] = "true"
    for key, value in overrides.items():
        cfg[key]["value"] = value
    return cfg


# --- time helpers ------------------------------------------------------------
#
# Row timestamps are generated on the test host rather than by the server
# (GETUTCDATE()) so the expected reading timestamp is known exactly, and so the
# engine's {start}/{end} binds - computed from the same host clock - line up
# with the data regardless of any container clock skew. Whole seconds only, so
# the ISO-8601 assertions stay free of microsecond noise.

def ago(seconds: int) -> datetime:
    """Naive UTC wall-clock ``seconds`` in the past, truncated to the second."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).replace(
        tzinfo=None, microsecond=0
    )


def as_reading_ts(naive_utc: datetime) -> str:
    """The reading timestamp the plugin should emit for a naive UTC DB value."""
    return naive_utc.replace(tzinfo=timezone.utc).isoformat(sep=" ")


# --- assertion helpers -------------------------------------------------------

def by_asset(readings: "list[dict]") -> "dict[str, list[dict]]":
    """Group readings by asset name, preserving emission order within an asset."""
    grouped: "dict[str, list[dict]]" = {}
    for reading in readings:
        grouped.setdefault(reading["asset"], []).append(reading)
    return grouped


def datapoints(readings: "list[dict]") -> "list[dict]":
    """Just the datapoint dicts, in order."""
    return [reading["readings"] for reading in readings]
