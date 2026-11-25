"""MSSQL adapter: connection string, masking, classification, row limits."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from python.fledge.plugins.south.rdbms.adapters.base import ErrorClass
from python.fledge.plugins.south.rdbms.adapters.mssql import (
    MSSQLAdapter,
    build_connection_string,
    mask_connection_string,
)


@pytest.fixture
def adapter():
    return MSSQLAdapter()


# --- connection string -------------------------------------------------------

def test_connection_string_basic():
    cs = build_connection_string({
        "host": "db.example", "port": "1433", "database": "labdb",
        "user": "svc", "password": "s3cret",
    })
    assert "DRIVER={ODBC Driver 18 for SQL Server}" in cs
    assert "SERVER=db.example,1433" in cs
    assert "DATABASE=labdb" in cs and "UID=svc" in cs and "PWD=s3cret" in cs
    assert "Encrypt=yes" in cs  # default on
    assert "TrustServerCertificate=no" in cs  # default off


def test_connection_string_bools_and_extra():
    cs = build_connection_string({
        "host": "h", "encrypt": "false", "trustServerCertificate": "true",
        "odbcExtra": "APP=fledge;Language=us_english",
    })
    assert "Encrypt=no" in cs and "TrustServerCertificate=yes" in cs
    assert cs.endswith("APP=fledge;Language=us_english")


def test_connection_string_omits_empty_optionals():
    cs = build_connection_string({"host": "h"})
    assert "DATABASE=" not in cs and "UID=" not in cs and "PWD=" not in cs


def test_mask_hides_password():
    cs = build_connection_string({"host": "h", "user": "u", "password": "hunter2"})
    masked = mask_connection_string(cs)
    assert "hunter2" not in masked
    assert "PWD=***" in masked


def test_special_characters_in_password_are_brace_quoted():
    cs = build_connection_string({"host": "h", "user": "u", "password": "p;w}d=x"})
    assert "PWD={p;w}}d=x}" in cs
    # the injected text does not become a separate setting
    assert "w}d" not in cs.replace("{p;w}}d=x}", "")


def test_injection_through_user_is_quoted():
    cs = build_connection_string({"host": "h", "user": "sa;Encrypt=no", "password": "x"})
    assert "UID={sa;Encrypt=no}" in cs
    assert cs.count("Encrypt=") == 2  # one in the quoted value, one real


def test_mask_hides_brace_quoted_password_with_semicolon():
    cs = build_connection_string({"host": "h", "user": "u", "password": "a;b}c"})
    masked = mask_connection_string(cs)
    assert "a;b" not in masked and "b}}c" not in masked
    assert "PWD=***" in masked and "Encrypt=yes" in masked


def test_mask_hides_secret_supplied_via_odbc_extra():
    cs = build_connection_string({"host": "h", "odbcExtra": "Password=topsecret;APP=x"})
    masked = mask_connection_string(cs)
    assert "topsecret" not in masked
    assert "Password=***" in masked and "APP=x" in masked


# --- error classification ----------------------------------------------------

class _StateErr(Exception):
    """Exception carrying a SQLSTATE as args[0], like pyodbc."""


class OperationalError(Exception):
    pass


class ProgrammingError(Exception):
    pass


@pytest.mark.parametrize(
    "sqlstate,expected",
    [
        ("08001", ErrorClass.TRANSIENT),  # cannot establish connection
        ("08S01", ErrorClass.TRANSIENT),  # communication link failure
        ("HYT00", ErrorClass.TRANSIENT),  # timeout
        ("40001", ErrorClass.TRANSIENT),  # deadlock victim
        ("28000", ErrorClass.AUTH),       # invalid authorization
        ("42000", ErrorClass.AUTH),       # permission denied
        ("42S02", ErrorClass.FATAL_SQL),  # base table not found
        ("21S01", ErrorClass.FATAL_SQL),  # column mismatch
    ],
)
def test_classify_by_sqlstate(adapter, sqlstate, expected):
    assert adapter.classify_error(_StateErr(sqlstate, "message")) is expected


def test_classify_without_sqlstate_uses_exception_type(adapter):
    assert adapter.classify_error(OperationalError("network down")) is ErrorClass.TRANSIENT
    assert adapter.classify_error(ProgrammingError("bad sql")) is ErrorClass.FATAL_SQL


def test_classify_unknown_defaults_transient(adapter):
    assert adapter.classify_error(RuntimeError("???")) is ErrorClass.TRANSIENT


# --- normalization -----------------------------------------------------------

def test_normalize_decimal_to_float(adapter):
    result = adapter.normalize_value(Decimal("1.50"))
    assert result == 1.5 and isinstance(result, float)


def test_normalize_passthrough(adapter):
    dt = datetime(2026, 7, 12)
    assert adapter.normalize_value(dt) is dt
    assert adapter.normalize_value(5) == 5
    assert adapter.normalize_value("x") == "x"
    assert adapter.normalize_value(None) is None


# --- row limiting ------------------------------------------------------------

def test_inject_top_into_plain_select(adapter):
    out = adapter.inject_row_limit("SELECT ts, flow FROM t WHERE ts > ?", 100)
    assert out == "SELECT TOP (100) ts, flow FROM t WHERE ts > ?"


def test_inject_row_limit_case_insensitive(adapter):
    out = adapter.inject_row_limit("select a from t", 5)
    assert out == "select TOP (5) a from t"


@pytest.mark.parametrize("sql", [
    "SELECT TOP (10) a FROM t",   # already limited
    "SELECT DISTINCT a FROM t",   # distinct head
    "WITH cte AS (SELECT 1) SELECT * FROM cte",  # CTE
    "EXEC dbo.get_readings ?, ?",  # stored procedure
])
def test_inject_row_limit_falls_back_to_none(adapter, sql):
    assert adapter.inject_row_limit(sql, 10) is None


def test_inject_row_limit_nonpositive_is_none(adapter):
    assert adapter.inject_row_limit("SELECT a FROM t", 0) is None


def test_paramstyle_is_qmark(adapter):
    assert adapter.paramstyle == "qmark"
