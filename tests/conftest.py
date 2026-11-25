"""Pytest configuration for fledge-south-rdbms.

Shims ``fledge.common.logger`` so the plugin imports outside a real Fledge
install, and makes the repository root importable so the plugin package path
(``python.fledge.plugins.south.rdbms``) resolves. Mirrors the sibling
fledge-south-restclient conftest.
"""
from __future__ import annotations

import logging
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _install_fledge_shim() -> None:
    if "fledge.common" in sys.modules:
        return
    fledge_pkg = sys.modules.setdefault("fledge", types.ModuleType("fledge"))
    fledge_pkg.__path__ = []  # mark as package for submodule imports

    fledge_common = types.ModuleType("fledge.common")
    logger_mod = types.ModuleType("fledge.common.logger")
    logger_mod.setup = lambda name, level=logging.INFO: logging.getLogger(name)
    fledge_common.logger = logger_mod

    sys.modules["fledge.common"] = fledge_common
    sys.modules["fledge.common.logger"] = logger_mod


_install_fledge_shim()
