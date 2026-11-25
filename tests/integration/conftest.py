"""Integration-test fixtures: a live SQL Server 2022 (docker-compose.test.yml).

These tests are marked ``integration`` and deselected by default (see
pytest.ini). They require the Microsoft ODBC Driver 18 (pyodbc) and a running
container. Connection parameters come from ``RDBMS_IT_*`` env vars (see
``helpers.py``), defaulting to the docker-compose service.
"""
from __future__ import annotations

import pytest

from integration.helpers import DATABASE, base_conn_str, plugin_config

pyodbc = pytest.importorskip("pyodbc")


@pytest.fixture(scope="session")
def raw_connection():
    """A session-scoped pyodbc connection; skips the suite if unreachable."""
    try:
        conn = pyodbc.connect(base_conn_str("master"), autocommit=True, timeout=5)
    except pyodbc.Error as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server not reachable: {exc}")
    cur = conn.cursor()
    cur.execute(f"IF DB_ID('{DATABASE}') IS NULL CREATE DATABASE [{DATABASE}]")
    cur.close()
    conn.close()

    conn = pyodbc.connect(base_conn_str(DATABASE), autocommit=True, timeout=5)
    yield conn
    conn.close()


@pytest.fixture
def db(raw_connection):
    """Per-test cursor with a clean slate of the scenario tables."""
    cur = raw_connection.cursor()
    for table in ("wide1", "wide2", "narrow3", "snapshot6"):
        cur.execute(f"IF OBJECT_ID('dbo.{table}','U') IS NOT NULL DROP TABLE dbo.{table}")
    yield cur
    cur.close()


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """Redirect watermark persistence into a per-test temp directory.

    ``watermark.default_state_dir`` resolves ``$FLEDGE_DATA`` first, so setting
    it here keeps state files out of the repo and gives every test a cold start.
    """
    monkeypatch.setenv("FLEDGE_DATA", str(tmp_path))
    return tmp_path


@pytest.fixture
def service(state_dir):
    """Factory for live plugin handles, shut down automatically at teardown.

    Drives the real Fledge entry points (``plugin_init`` -> ``plugin_poll`` ->
    ``plugin_shutdown``) rather than the engine directly, so the tests exercise
    the same path a south service does. Keyword arguments are plugin config
    items, e.g. ``service(sql=..., watermarkType="datetime")``.
    """
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    handles = []

    def _start(**overrides):
        handle = plugin.plugin_init(plugin_config(**overrides))
        handles.append(handle)
        return handle

    yield _start

    for handle in handles:
        plugin.plugin_shutdown(handle)


@pytest.fixture
def poll():
    """``poll(handle)`` -> readings, via the real ``plugin_poll`` entry point."""
    from python.fledge.plugins.south.rdbms import rdbms as plugin

    def _poll(handle):
        assert handle["alive"], "plugin_init rejected the config; see caplog"
        return plugin.plugin_poll(handle)

    return _poll
