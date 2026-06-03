"""
Shared clock-drift correction.

monitor._sync_clock() measures the local system clock's offset against the
Kalshi server's Date header and calls set_offset(). Every module then uses
now_utc() / time_ms() instead of the raw system clock, so:

  • Kalshi auth timestamps stay within the server's freshness window even if
    the host clock is wrong (otherwise auth fails with header_timestamp_expired).
  • 15-minute window discovery and expiry math target the correct boundary.

This matters on servers whose system time has drifted or been changed.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

_offset_secs: float = 0.0   # add to local time to get true UTC


def set_offset(secs: float) -> None:
    global _offset_secs
    _offset_secs = secs


def get_offset() -> float:
    return _offset_secs


def now_utc() -> datetime:
    """Current UTC corrected for local clock drift."""
    return datetime.now(timezone.utc) + timedelta(seconds=_offset_secs)


def time_ms() -> int:
    """Current Unix time in milliseconds, corrected for drift (for API auth)."""
    return int((time.time() + _offset_secs) * 1000)
