# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Adapter registry / factory for fledge-south-rdbms.

The concrete adapter modules import their DB driver lazily (inside ``connect``),
and this factory imports the adapter module only when it is requested, so the
pure-Python core and its unit tests never require a database driver to be
installed. Only ``mssql`` is registered.
"""
from __future__ import annotations

from .base import DBAdapter, ErrorClass, PreparedQuery  # noqa: F401 re-export

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"

_SUPPORTED = ("mssql",)


def get_adapter(name: str) -> DBAdapter:
    """Return a new adapter instance for ``name`` (case-insensitive)."""
    key = (name or "").strip().lower()
    if key == "mssql":
        from .mssql import MSSQLAdapter

        return MSSQLAdapter()
    raise ValueError(
        f"unknown adapter {name!r}; supported adapters: {list(_SUPPORTED)}"
    )
