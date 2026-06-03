"""
Real-time BTC spot price from Binance (BTCUSDT).
No authentication required.
"""

from __future__ import annotations

import threading
from typing import Optional

import requests

_session = requests.Session()
_session.headers.update({"User-Agent": "arb-monitor/1.0"})

_price:  Optional[float] = None
_lock = threading.Lock()


def refresh() -> Optional[float]:
    """Fetch latest BTC/USDT price and cache it. Returns None on failure."""
    global _price
    try:
        r = _session.get(
            "https://api.binance.com/api/v3/ticker/price",
            params={"symbol": "BTCUSDT"},
            timeout=5,
        )
        r.raise_for_status()
        val = float(r.json()["price"])
        with _lock:
            _price = val
        return val
    except Exception:
        return _price   # return last cached value on error


def get() -> Optional[float]:
    with _lock:
        return _price
