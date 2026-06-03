"""
Kalshi API v2 client.

Base URL: https://api.elections.kalshi.com/trade-api/v2
  (the old trading-api.kalshi.com/trade-api/v2 was retired)

Market data endpoints are PUBLIC — no auth needed for reading prices.
Auth (RSA private key) is stored for future order-placement use.

RSA auth scheme:
  KALSHI-ACCESS-KEY        → key ID (UUID from Kalshi dashboard)
  KALSHI-ACCESS-TIMESTAMP  → Unix time in milliseconds (string)
  KALSHI-ACCESS-SIGNATURE  → base64( RSA-SHA256-PKCS1v15( "{ts}{METHOD}{path}" ) )
  Path in the signed string = full path, e.g. "/trade-api/v2/portfolio/balance"

.env keys:
  KALSHI_KEY_ID             UUID of the API key
  KALSHI_PRIVATE_KEY_PATH   path to PKCS#8 or PKCS#1 PEM file  (preferred)
  KALSHI_PRIVATE_KEY        PEM inline — use \\n for line breaks  (fallback)

Kalshi prices are integers representing cents (0–100).
"""

from __future__ import annotations

import base64
import os
import time
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests
from requests.auth import AuthBase

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_private_key

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"

# KXBTC15M — "BTC price up in next 15 mins?" — fifteen_min frequency, directly
# comparable to PolyMarket's "Bitcoin Up or Down" updown-15m markets.
_BTC_15M_SERIES = "KXBTC15M"

# Fallback daily/hourly series (used if 15m markets are unavailable)
_BTC_FALLBACK_SERIES = ["KXBTCD", "KXBTC"]


# ---------------------------------------------------------------------------
# RSA auth hook
# ---------------------------------------------------------------------------

class _KalshiRSAAuth(AuthBase):
    """Signs every request with the Kalshi RSA scheme."""

    def __init__(self, key_id: str, private_key) -> None:
        self._key_id = key_id
        self._private_key = private_key

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        ts_ms = str(int(time.time() * 1000))
        path = urlparse(r.url).path
        message = f"{ts_ms}{r.method.upper()}{path}".encode("utf-8")
        sig = self._private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
        r.headers["KALSHI-ACCESS-KEY"] = self._key_id
        r.headers["KALSHI-ACCESS-TIMESTAMP"] = ts_ms
        r.headers["KALSHI-ACCESS-SIGNATURE"] = base64.b64encode(sig).decode()
        return r


# ---------------------------------------------------------------------------
# Public client
# ---------------------------------------------------------------------------

class KalshiClient:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        # True once RSA key is loaded (key validity not verified against server)
        self.key_loaded = False

    # ------------------------------------------------------------------
    # Auth setup (optional for market monitoring)
    # ------------------------------------------------------------------

    def load_key(self, key_id: str, private_key_pem: bytes) -> bool:
        """Attach RSA signing to the session. Accepts PKCS#8 and PKCS#1 PEM."""
        try:
            private_key = load_pem_private_key(private_key_pem, password=None)
            self._session.auth = _KalshiRSAAuth(key_id, private_key)
            self.key_loaded = True
            return True
        except Exception as e:
            print(f"[kalshi] Failed to load private key: {e}")
            return False

    @classmethod
    def from_env(cls) -> "KalshiClient":
        """Build a client from env vars. Key is optional for market monitoring."""
        client = cls()

        key_id = os.getenv("KALSHI_KEY_ID", "").strip()
        if not key_id:
            return client

        pem: Optional[bytes] = None
        key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "").strip()
        if key_path:
            try:
                with open(key_path, "rb") as f:
                    pem = f.read()
            except OSError as e:
                print(f"[kalshi] Cannot read key file {key_path}: {e}")
        else:
            raw = os.getenv("KALSHI_PRIVATE_KEY", "").strip()
            if raw:
                pem = raw.replace("\\n", "\n").encode("utf-8")

        if pem:
            client.load_key(key_id, pem)

        return client

    # ------------------------------------------------------------------
    # Market data (public endpoints — no auth required)
    # ------------------------------------------------------------------

    def fetch_btc_15m_markets(self, limit: int = 10) -> List[Dict]:
        """Return open KXBTC15M markets ('BTC price up in next 15 mins?').

        Falls back to daily/hourly series when 15m markets are outside trading
        hours or unavailable.
        """
        markets = self._fetch_series(_BTC_15M_SERIES, limit)

        if not markets:
            for series in _BTC_FALLBACK_SERIES:
                markets = self._fetch_series(series, limit)
                if markets:
                    break

        return markets[:limit]

    # Keep the old name as an alias for backward compatibility with monitor.py
    def fetch_btc_markets(self, limit: int = 10) -> List[Dict]:
        return self.fetch_btc_15m_markets(limit)

    def refresh_prices(self, markets: List[Dict]) -> None:
        """Re-fetch current bid/ask for each known market in-place.

        Calls GET /markets/{ticker} individually so each request is minimal.
        Intended to run every tick (1 s) for real-time prices.
        """
        for m in markets:
            ticker = m.get("ticker")
            if not ticker:
                continue
            try:
                resp = self._session.get(
                    f"{KALSHI_BASE}/markets/{ticker}",
                    headers={"Cache-Control": "no-cache"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    raw = resp.json().get("market", {})
                    updated = _parse_market(raw)
                    m["yes_bid"]     = updated["yes_bid"]
                    m["yes_ask"]     = updated["yes_ask"]
                    m["yes_mid"]     = updated["yes_mid"]
                    m["spread"]      = updated["spread"]
                    m["last_price"]  = updated["last_price"]
                    m["volume"]      = updated["volume"]
                    if updated.get("floor_strike") is not None:
                        m["floor_strike"] = updated["floor_strike"]
            except requests.RequestException:
                pass

    def _fetch_series(self, series_ticker: str, limit: int) -> List[Dict]:
        try:
            resp = self._session.get(
                f"{KALSHI_BASE}/markets",
                params={"series_ticker": series_ticker, "status": "open", "limit": limit},
                timeout=10,
            )
            if resp.status_code == 200:
                return [_parse_market(m) for m in resp.json().get("markets", [])]
        except requests.RequestException:
            pass
        return []



# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_dollars(value) -> Optional[float]:
    """Parse a dollar-string like '0.0100' or a numeric into a 0.0–1.0 float."""
    if value is None:
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _parse_market(raw: Dict) -> Dict:
    # New API uses *_dollars string fields (e.g. "0.0100" = $0.01 = 1¢ probability)
    bid_f = _parse_dollars(raw.get("yes_bid_dollars"))
    ask_f = _parse_dollars(raw.get("yes_ask_dollars"))
    last_f = _parse_dollars(raw.get("last_price_dollars"))

    # Fallback: legacy integer cent fields (older API versions)
    if bid_f is None and raw.get("yes_bid") is not None:
        bid_f = round(raw["yes_bid"] / 100, 4)
    if ask_f is None and raw.get("yes_ask") is not None:
        ask_f = round(raw["yes_ask"] / 100, 4)

    spread: Optional[float] = None
    if bid_f is not None and ask_f is not None:
        spread = round(ask_f - bid_f, 4)

    title = raw.get("title", "")
    # For 15m markets the title is already clear; for daily price-level markets
    # append the strike so rows are distinguishable.
    if "15" not in title.lower() and "up" not in title.lower():
        subtitle = raw.get("subtitle") or raw.get("yes_sub_title", "")
        if subtitle and subtitle not in title:
            title = f"{title}  [{subtitle}]"

    # Volume: prefer volume_fp (fractional) over integer volume
    vol_raw = raw.get("volume_fp") or raw.get("volume")
    try:
        volume = float(vol_raw) if vol_raw is not None else None
    except (TypeError, ValueError):
        volume = None

    return {
        "platform": "Kalshi",
        "ticker": raw.get("ticker", ""),
        "title": title,
        "yes_bid": bid_f,
        "yes_ask": ask_f,
        "spread": spread,
        "yes_mid": round((bid_f + ask_f) / 2, 4) if (bid_f is not None and ask_f is not None) else None,
        "last_price": last_f,
        "volume": volume,
        "close_time":   raw.get("close_time", ""),
        "status":       raw.get("status", ""),
        "floor_strike": raw.get("floor_strike"),   # BTC reference price at window open
    }
