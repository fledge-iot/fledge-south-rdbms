"""The plugin must import the way Fledge's C++ loader imports it.

Fledge 3.1.0 loads a Python south plugin through a C++ shim
(``PluginInterfaceInit``) that puts the *plugin directory* on ``sys.path`` and
imports the module by bare name - so ``rdbms.py`` runs as a top-level module
with **no parent package** and every ``from . import ...`` in the plugin fails.

The rest of the test suite imports the plugin as
``python.fledge.plugins.south.rdbms.rdbms``, i.e. as a proper package, which
resolves relative imports and hides this entirely. It stayed hidden until a
south service failed to start with::

    ERROR: Python plugin rdbms does not support plugin_info entry point.
    ImportError: attempted relative import with no known parent package

These tests run in a subprocess with only the plugin directory on ``sys.path``,
reproducing the loader's import context exactly.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = (
    Path(__file__).resolve().parents[2]
    / "python" / "fledge" / "plugins" / "south" / "rdbms"
)


def run_as_fledge_loader(body: str) -> subprocess.CompletedProcess:
    """Execute ``body`` with only the plugin dir importable, as the shim does.

    ``cwd`` is deliberately outside the repo so the ``python.fledge...`` package
    path cannot leak in and make a relative import succeed by accident.
    """
    script = f"import sys\nsys.path.insert(0, {str(PLUGIN_DIR)!r})\n{body}"
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, cwd=str(Path(__file__).parent.parent.parent.parent),
    )


def test_plugin_imports_without_a_parent_package():
    result = run_as_fledge_loader("import rdbms\nprint(rdbms.__version__)")

    assert result.returncode == 0, (
        "Fledge's loader imports the plugin with no parent package and this "
        f"failed:\n{result.stderr}"
    )
    assert result.stdout.strip()


def test_plugin_info_entry_point_is_callable_when_loaded_standalone():
    """The symptom Fledge reports: 'does not support plugin_info entry point'."""
    result = run_as_fledge_loader(
        "import rdbms\n"
        "info = rdbms.plugin_info()\n"
        "print(info['name'], info['mode'], info['interface'])\n"
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["rdbms", "poll", "2.0"]


@pytest.mark.parametrize(
    "entry_point",
    ["plugin_info", "plugin_init", "plugin_poll", "plugin_reconfigure", "plugin_shutdown"],
)
def test_every_entry_point_resolves_standalone(entry_point):
    result = run_as_fledge_loader(
        f"import rdbms\nassert callable(rdbms.{entry_point})\nprint('ok')"
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_engine_and_adapters_are_reachable_standalone():
    """A working import is not enough - the lazy adapter load must resolve too.

    ``build_engine`` imports ``.adapters`` only at plugin_init time, so a
    package context that satisfies module import can still break on first use.
    """
    result = run_as_fledge_loader(
        "import rdbms\n"
        "cfg = {k: {'value': v['default']} for k, v in rdbms._DEFAULT_CONFIG.items()}\n"
        "handle = rdbms.plugin_init(cfg)\n"
        "print('alive', handle['alive'])\n"
        "rdbms.plugin_shutdown(handle)\n"
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "alive True"
