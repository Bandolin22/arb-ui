"""
Divergence tracker — detects and logs when PolyMarket YES% vs Kalshi YES%
differs by THRESHOLD_PCT or more.

Log file format (arb_log.txt):
  [OPEN]  2026-06-03 11:30:15 PM ET | YES gap 6.5% | Poly=45.5% Kalshi=39.0% | Poly > Kalshi
  [CLOSE] 2026-06-03 11:30:28 PM ET | duration=13s | peak=8.2% | started=11:30:15 PM ET
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

import clock

ET = ZoneInfo("America/New_York")
THRESHOLD_PCT: float = 4.0   # percentage points (configurable)


def _now_utc() -> datetime:
    return clock.now_utc()


def _now_et_str() -> str:
    return clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")


class DivergenceTracker:
    def __init__(self, log_path: str = "arb_log.txt",
                 threshold_pct: float = THRESHOLD_PCT,
                 warmup_secs: int = 10, label: str = "") -> None:
        self.log_path      = log_path
        self.label         = label.upper()   # coin tag for multi-coin display/logs
        self._threshold    = threshold_pct / 100.0
        self._warmup_secs  = warmup_secs
        self._ready_after  = _now_utc().timestamp() + warmup_secs

        self._active       = False
        self._start_utc:   Optional[datetime] = None
        self._start_str:   Optional[str]      = None
        self._peak_diff:   float = 0.0
        self._current_diff: float = 0.0
        self._direction:   str   = ""

        # Recent log lines (newest first) — used for screen display
        self.log_lines: List[str] = []

    @property
    def warming_up(self) -> bool:
        return _now_utc().timestamp() < self._ready_after

    def reset_warmup(self) -> None:
        """Restart the warmup window (called when a new market window loads).

        If a divergence is currently open it is closed first, since the new
        window's prices are unrelated to the old window's.
        """
        if self._active:
            self._close_divergence()
        self._ready_after = _now_utc().timestamp() + self._warmup_secs

    # -------------------------------------------------------------------------

    def update(self, poly_yes: Optional[float], kalshi_yes: Optional[float]) -> None:
        """Call on every display tick with current YES prices (0-1 scale)."""
        # Skip tracking until WebSocket feeds have had time to stabilise.
        if self.warming_up:
            return

        if poly_yes is None or kalshi_yes is None:
            if self._active:
                self._close_divergence()
            return

        diff = abs(poly_yes - kalshi_yes)
        self._current_diff = diff

        now_utc = _now_utc()
        now_str = _now_et_str()

        if diff >= self._threshold:
            direction = "Poly > Kalshi" if poly_yes > kalshi_yes else "Kalshi > Poly"

            if not self._active:
                # --- divergence opened ---
                self._active    = True
                self._start_utc = now_utc
                self._start_str = now_str
                self._peak_diff = diff
                self._direction = direction

                tag = f"{self.label} " if self.label else ""
                line = (
                    f"[OPEN]  {now_str} | {tag}"
                    f"diff={diff*100:.1f}% | "
                    f"Poly={poly_yes*100:.1f}%  Kalshi={kalshi_yes*100:.1f}% | "
                    f"{direction}"
                )
                self._record(line)
            else:
                self._peak_diff = max(self._peak_diff, diff)

        else:
            if self._active:
                # --- divergence closed ---
                self._close_divergence(now_utc, now_str)

    # -------------------------------------------------------------------------

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def current_diff_pct(self) -> float:
        return self._current_diff * 100

    @property
    def elapsed_secs(self) -> int:
        if not self._active or self._start_utc is None:
            return 0
        return int((_now_utc() - self._start_utc).total_seconds())

    @property
    def start_str(self) -> str:
        return self._start_str or ""

    @property
    def direction(self) -> str:
        return self._direction

    # -------------------------------------------------------------------------

    def _close_divergence(self, now_utc: Optional[datetime] = None,
                          now_str: Optional[str] = None) -> None:
        if now_utc is None:
            now_utc = _now_utc()
        if now_str is None:
            now_str = _now_et_str()

        duration = int((now_utc - self._start_utc).total_seconds()) if self._start_utc else 0

        tag = f"{self.label} " if self.label else ""
        line = (
            f"[CLOSE] {now_str} | {tag}"
            f"diff={self._current_diff*100:.1f}% | "
            f"peak={self._peak_diff*100:.1f}% | "
            f"duration={duration}s | "
            f"started={self._start_str}"
        )
        self._record(line)

        self._active    = False
        self._start_utc = None
        self._start_str = None
        self._peak_diff = 0.0
        self._direction = ""

    def _record(self, line: str) -> None:
        """Write to log file and prepend to in-memory display list."""
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

        self.log_lines.insert(0, line)
        if len(self.log_lines) > 30:
            self.log_lines = self.log_lines[:30]
