"""Pieces reused from the Jibble sync (skills/jibble_sync), so both trials share one HTTP helper,
one Doppler loader, one Asana client and one activity -> subtask matcher."""
from __future__ import annotations

import sys
from pathlib import Path

_JIBBLE = Path(__file__).resolve().parents[2] / "jibble_sync"
if str(_JIBBLE) not in sys.path:
    sys.path.insert(0, str(_JIBBLE))

from jibble_sync.asana import Asana  # noqa: E402
from jibble_sync.cli import doppler_cli, load_doppler  # noqa: E402
from jibble_sync.http import HttpError, request, safe_err  # noqa: E402
from jibble_sync.mapping import canonical_activity, choose_subtask  # noqa: E402

__all__ = ["Asana", "HttpError", "canonical_activity", "choose_subtask", "doppler_cli", "load_doppler",
           "request", "safe_err"]
