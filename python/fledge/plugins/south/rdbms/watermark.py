# -*- coding: utf-8 -*-
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END

"""Watermark persistence for fledge-south-rdbms (DESIGN §5, invariant 4).

Fledge 3.1.0 loads Python south plugins through a C++ shim; the Python
``fledge.services.south`` module is an empty stub and exposes **no** plugin-data
persistence callback to poll-mode Python plugins. We therefore persist the
watermark to a small JSON state file in the Fledge data directory
(``$FLEDGE_DATA`` -> ``$FLEDGE_ROOT/data`` -> the current directory as a last
resort). This choice is deliberate; see the module docstring reference in
``README.rst``.

The stored value is the **raw, comparable watermark-column value** as returned
by the driver (a ``datetime`` for ``watermark_type: datetime``, an ``int`` for
``watermark_type: id``). Keeping it in the database's own value space means the
next ``{start}`` bind round-trips back to the DB without a timezone conversion.

Advance rules (invariant 4):

* the watermark advances only to the **max** watermark value among rows
  successfully converted in a poll;
* it **never regresses** (monotonic);
* it is **never taken from the wall clock** - a cold-start lower bound is an
  ephemeral concern of the engine and is not persisted here;
* it is **committed only after a fully successful poll**.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

__author__ = "Industrial Intelligence Group"
__copyright__ = "Copyright (c) 2026 Industrial Intelligence Group, LLC"
__license__ = "Apache 2.0"

WarnFn = Callable[[str], None]

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


def default_state_dir() -> Path:
    """Resolve the directory for watermark state files.

    Order: ``$FLEDGE_DATA``, then ``$FLEDGE_ROOT/data``, then the current
    working directory. The chosen directory is created if necessary.
    """
    for candidate in (
        os.environ.get("FLEDGE_DATA"),
        (os.path.join(root, "data") if (root := os.environ.get("FLEDGE_ROOT")) else None),
    ):
        if candidate:
            return Path(candidate)
    return Path.cwd()


def state_path(key: str, data_dir: "str | os.PathLike | None" = None) -> Path:
    """Return the watermark file path for a plugin instance ``key``.

    ``key`` is sanitized so an asset/service name can be used directly.
    """
    directory = Path(data_dir) if data_dir is not None else default_state_dir()
    safe = _SAFE_KEY_RE.sub("_", key) or "default"
    return directory / f"rdbms.{safe}.watermark.json"


@dataclass
class WatermarkState:
    """The persisted watermark: value, type and query fingerprint."""

    value: Any = None
    wm_type: Optional[str] = None  # "datetime" | "id" | None
    fingerprint: Optional[str] = None


class WatermarkStore:
    """Loads, advances and persists a single plugin instance's watermark."""

    def __init__(
        self,
        path: "str | os.PathLike",
        wm_type: Optional[str],
        fingerprint: Optional[str],
        warn: Optional[WarnFn] = None,
    ) -> None:
        self._path = Path(path)
        self._expected_type = wm_type
        self._fingerprint = fingerprint
        self._warn = warn
        self._state = WatermarkState(value=None, wm_type=wm_type, fingerprint=fingerprint)
        self._dirty = False

    # -- persistence ---------------------------------------------------------

    def load(self) -> WatermarkState:
        """Read the state file if present; validate type and fingerprint.

        A missing file is a clean cold start (value stays ``None``). A stored
        watermark whose fingerprint differs from the current SQL is kept (not
        reset) and a warning is emitted - there is no automatic reset on query change.
        """
        if not self._path.exists():
            return self._state
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if self._warn is not None:
                self._warn(f"unreadable watermark file {self._path}: {exc}; starting cold")
            return self._state

        stored_type = raw.get("type")
        value = self._deserialize(raw.get("value"), stored_type)
        self._state = WatermarkState(
            value=value,
            wm_type=stored_type,
            fingerprint=raw.get("fingerprint"),
        )

        if self._expected_type and stored_type and stored_type != self._expected_type:
            if self._warn is not None:
                self._warn(
                    "watermark type changed from %r to %r; ignoring stored value"
                    % (stored_type, self._expected_type)
                )
            self._state.value = None
        if (
            value is not None
            and self._fingerprint
            and self._state.fingerprint
            and self._state.fingerprint != self._fingerprint
            and self._warn is not None
        ):
            self._warn(
                "SQL query changed since the watermark was written; keeping the "
                "existing watermark (no automatic reset)"
            )
        return self._state

    def commit(self) -> bool:
        """Persist the current watermark if it changed. Returns True if written.

        Writes atomically (temp file + replace) so a crash never leaves a
        truncated state file. Call only after a fully successful poll.
        """
        if not self._dirty:
            return False
        payload = {
            "type": self._expected_type,
            "value": self._serialize(self._state.value),
            "fingerprint": self._fingerprint,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, self._path)
        self._dirty = False
        return True

    # -- advance -------------------------------------------------------------

    @property
    def value(self) -> Any:
        """The current in-memory watermark value (``None`` when unseeded)."""
        return self._state.value

    def advance(self, candidate: Any) -> bool:
        """Advance the watermark toward ``candidate`` using the max rule.

        No-op for ``None``. Sets the value on first data. Otherwise moves only
        forward (monotonic); a candidate ≤ current is ignored. Returns whether
        the value changed. Incomparable candidates are ignored with a warning.
        """
        if candidate is None:
            return False
        current = self._state.value
        if current is None:
            self._state.value = candidate
            self._dirty = True
            return True
        try:
            if candidate > current:
                self._state.value = candidate
                self._dirty = True
                return True
        except TypeError:
            if self._warn is not None:
                self._warn(
                    "watermark candidate %r not comparable to current %r; ignoring"
                    % (candidate, current)
                )
        return False

    # -- serialization helpers ----------------------------------------------

    @staticmethod
    def _serialize(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        return value  # int for id-type

    @staticmethod
    def _deserialize(value: Any, wm_type: Optional[str]) -> Any:
        if value is None:
            return None
        if wm_type == "datetime" and isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None
        if wm_type == "id":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
        return value
