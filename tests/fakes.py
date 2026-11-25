"""In-memory DB-API fakes for unit tests (no live database).

``FakeCursor`` implements the DB-API 2.0 surface the engine touches
(``execute``/``fetchmany``/``description``/``close``); ``FakeConnection``
hands out cursors; ``FakeAdapter`` is a :class:`DBAdapter` whose behaviour
(connection, error classification, normalization) is scripted per test.
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

from python.fledge.plugins.south.rdbms.adapters.base import DBAdapter, ErrorClass


def make_description(*names: str) -> list[tuple]:
    """Build a DB-API ``cursor.description`` from column names."""
    return [(name, None, None, None, None, None, None) for name in names]


class FakeCursor:
    def __init__(self, description: Sequence[Sequence[Any]], rows: Sequence[Sequence[Any]],
                 raise_on_execute: Optional[BaseException] = None) -> None:
        self.description = list(description) if description is not None else None
        self._rows = list(rows)
        self._raise = raise_on_execute
        self.executed: "list[tuple[str, Any]]" = []
        self.closed = False

    def execute(self, sql: str, params: Any = None):
        if self._raise is not None:
            raise self._raise
        self.executed.append((sql, params))
        return self

    def fetchmany(self, size: int) -> list:
        chunk = self._rows[:size]
        self._rows = self._rows[size:]
        return chunk

    def fetchall(self) -> list:
        rows, self._rows = self._rows, []
        return rows

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor
        self.closed = False

    def cursor(self) -> FakeCursor:
        return self._cursor

    def close(self) -> None:
        self.closed = True


class FakeAdapter(DBAdapter):
    """A scriptable adapter for engine tests.

    ``connect_result`` is either a :class:`FakeConnection` to return or an
    exception to raise. ``error_class`` fixes what ``classify_error`` returns.
    ``normalize`` may override value normalization (default: identity).
    """

    paramstyle = "qmark"
    name = "fake"

    def __init__(
        self,
        connection: Optional[FakeConnection] = None,
        connect_error: Optional[BaseException] = None,
        error_class: ErrorClass = ErrorClass.TRANSIENT,
        row_limit_sql: Optional[str] = None,
        normalize=None,
    ) -> None:
        self._connection = connection
        self._connect_error = connect_error
        self._error_class = error_class
        self._row_limit_sql = row_limit_sql
        self._normalize = normalize
        self.connect_calls = 0

    def connect(self, config: dict) -> Any:
        self.connect_calls += 1
        if self._connect_error is not None:
            raise self._connect_error
        return self._connection

    def normalize_value(self, value: Any) -> Any:
        return self._normalize(value) if self._normalize else value

    def classify_error(self, exc: BaseException) -> ErrorClass:
        return self._error_class

    def inject_row_limit(self, sql: str, n: int) -> Optional[str]:
        return self._row_limit_sql
