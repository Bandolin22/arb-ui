"""
Kalshi API v2 client.

Base URL: https://api.elections.kalshi.com/trade-api/v2
  (the old trading-api.kalshi.com/trade-api/v2 was retired)

Market data endpoints are PUBLIC — no auth needed for reading prices.
Auth (RSA private key) is stored for future order-placement use.

RSA auth scheme:
  KALSHI-ACCESS-KEY        → key ID (UUID from Kalshi dashboard)
  KALSHI-ACCESS-TIMESTAMP  → Unix time in milliseconds (string)
  KALSHI-ACCESS-SIGNATURE  → base64( RSA-PSS-SHA256( "{ts}{METHOD}{path}" ) )
  Path in the signed string = full path, e.g. "/trade-api/v2/portfolio/balance"

.env keys:
  KALSHI_KEY_ID             UUID of the API key
  KALSHI_PRIVATE_KEY_PATH   path to PKCS#8 or PKCS#1 PEM file  (preferred)
  KALSHI_PRIVATE_KEY        PEM inline — use \\n for line breaks  (fallback)

Prices: the current API returns *_dollars string fields (e.g. "0.0100" = 1¢
probability). Legacy integer-cent fields are handled as a fallback.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests
import websockets
from requests.auth import AuthBase

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_private_key

import clock

log = logging.getLogger("kalshi")

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_WS   = "wss://api.elections.kalshi.com/trade-api/ws/v2"
KALSHI_WS_PATH = "/trade-api/ws/v2"

# Each coin's 15-minute series is KX{COIN}15M ("… price up in next 15 mins?"),
# directly comparable to PolyMarket's "{coin} Up or Down" updown-15m markets.


# ---------------------------------------------------------------------------
# RSA auth hook
# ---------------------------------------------------------------------------

class _KalshiRSAAuth(AuthBase):
    """Signs every request with the Kalshi RSA scheme."""

    def __init__(self, key_id: str, private_key) -> None:
        self._key_id = key_id
        self._private_key = private_key

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        ts_ms = str(clock.time_ms())   # drift-corrected
        path = urlparse(r.url).path
        message = f"{ts_ms}{r.method.upper()}{path}".encode("utf-8")
        sig = self._private_key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
            hashes.SHA256(),
        )
        r.headers["KALSHI-ACCESS-KEY"] = self._key_id
        r.headers["KALSHI-ACCESS-TIMESTAMP"] = ts_ms
        r.headers["KALSHI-ACCESS-SIGNATURE"] = base64.b64encode(sig).decode()
        return r


# ---------------------------------------------------------------------------
# WebSocket feed
# ---------------------------------------------------------------------------

class KalshiFeed:
    """
    Subscribes to the Kalshi WebSocket ticker channel and updates
    market["yes_bid"] / market["yes_ask"] / market["yes_mid"] in real-time.

    Requires a loaded private key (key_id + private_key object).
    Reconnects automatically on disconnect.
    """

    def __init__(self, markets: List[Dict], key_id: str, private_key) -> None:
        self._markets     = markets
        self._key_id      = key_id
        self._private_key = private_key
        self._stop        = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run()),
            daemon=True, name="kalshi-ws",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def update_markets(self, markets: List[Dict]) -> None:
        self._markets = markets

    def _make_auth_headers(self) -> dict:
        ts  = str(clock.time_ms())   # drift-corrected
        sig = self._private_key.sign(
            f"{ts}GET{KALSHI_WS_PATH}".encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY":       self._key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }

    def _current_tickers(self) -> list:
        return [m["ticker"] for m in self._markets if m.get("ticker")]

    async def _run(self) -> None:
        while not self._stop.is_set():
            tickers = self._current_tickers()
            if not tickers:
                await asyncio.sleep(1)
                continue

            sub_msg = {"id": 1, "cmd": "subscribe",
                       "params": {"channels": ["ticker", "orderbook_delta"],
                                  "market_tickers": tickers}}
            try:
                async with websockets.connect(
                    KALSHI_WS,
                    additional_headers=self._make_auth_headers(),
                    ping_interval=20, ping_timeout=10, open_timeout=15,
                ) as ws:
                    await ws.send(json.dumps(sub_msg))
                    log.info(f"Kalshi WS connected, subscribed: {tickers}")

                    # Poll recv() with a timeout rather than `async for`, so the
                    # ticker-change check below still runs even when the current
                    # market goes silent after settling (otherwise we'd block
                    # forever and never resubscribe to the next window).
                    while not self._stop.is_set():
                        # Reconnect if the window rolled over (new tickers)
                        if set(self._current_tickers()) != set(tickers):
                            break

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue   # no message — loop back to re-check tickers

                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue

                        mtype = msg.get("type")
                        if mtype == "ticker":
                            self._on_ticker(msg.get("msg", {}))
                        elif mtype == "orderbook_snapshot":
                            self._on_orderbook(msg.get("msg", {}), snapshot=True)
                        elif mtype == "orderbook_delta":
                            self._on_orderbook(msg.get("msg", {}), snapshot=False)
                    else:
                        return   # stop requested

            except Exception as e:
                if not self._stop.is_set():
                    log.warning(f"Kalshi WS error ({e}), reconnecting in 2s")
                    await asyncio.sleep(2)

    def _on_ticker(self, data: dict) -> None:
        # Always look up the market from self._markets directly so that
        # update_markets() swaps are reflected immediately — no stale refs.
        ticker = data.get("market_ticker", "")
        market = next((m for m in self._markets if m.get("ticker") == ticker), None)
        if not market:
            return

        bid_f  = _parse_dollars(data.get("yes_bid_dollars"))
        ask_f  = _parse_dollars(data.get("yes_ask_dollars"))
        last_f = _parse_dollars(data.get("price_dollars"))

        if bid_f is not None:
            market["yes_bid"] = bid_f
        if ask_f is not None:
            market["yes_ask"] = ask_f
        if last_f is not None:
            market["last_price"] = last_f

        # Recompute mid/spread from the market's CURRENT bid/ask, not just the
        # fields in this message — a ticker update may carry only one side.
        cur_bid = market.get("yes_bid")
        cur_ask = market.get("yes_ask")
        if cur_bid is not None and cur_ask is not None:
            market["yes_mid"] = round((cur_bid + cur_ask) / 2, 4)
            market["spread"]  = round(cur_ask - cur_bid, 4)

        vol = data.get("volume_fp")
        if vol is not None:
            try:
                market["volume"] = float(vol)
            except (TypeError, ValueError):
                pass

    def _on_orderbook(self, data: dict, snapshot: bool) -> None:
        """Maintain a live local order book on market["book"] from the
        orderbook_delta channel, so feasibility can be checked in-memory with
        zero latency. book = {"yes": {price¢: size}, "no": {price¢: size}} of
        resting bids."""
        ticker = data.get("market_ticker", "")
        market = next((m for m in self._markets if m.get("ticker") == ticker), None)
        if not market:
            return

        if snapshot:
            # snapshot carries yes_dollars_fp / no_dollars_fp: [["0.2700","15.0"],…]
            book = {"yes": {}, "no": {}}
            for sd in ("yes", "no"):
                arr = (data.get(f"{sd}_dollars_fp") or data.get(f"{sd}_dollars")
                       or data.get(sd) or [])
                for lvl in arr:
                    try:
                        pc = _level_cents(lvl[0]); sz = float(lvl[1])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if sz > 0:
                        book[sd][pc] = sz
            market["book"] = book
        else:
            # delta carries price_dollars + delta_fp (signed) + side
            book = market.get("book")
            if book is None:
                book = market["book"] = {"yes": {}, "no": {}}
            sd = data.get("side")
            if sd not in ("yes", "no"):
                return
            praw = data.get("price_dollars", data.get("price"))
            draw = data.get("delta_fp", data.get("delta"))
            try:
                pc = _level_cents(praw); d = float(draw)
            except (TypeError, ValueError):
                return
            lvl = book[sd].get(pc, 0.0) + d
            if lvl > 0:
                book[sd][pc] = lvl
            else:
                book[sd].pop(pc, None)

        market["book_ts"] = time.time()


# ---------------------------------------------------------------------------
# Public client
# ---------------------------------------------------------------------------

class KalshiClient:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        self.key_loaded   = False
        self._key_id:     Optional[str] = None
        self._private_key = None          # exposed for KalshiFeed

    def make_feed(self, markets: List[Dict]) -> Optional[KalshiFeed]:
        """Return a KalshiFeed for the given markets, or None if key not loaded."""
        if not self.key_loaded:
            return None
        return KalshiFeed(markets, self._key_id, self._private_key)

    # ------------------------------------------------------------------
    # Auth setup
    # ------------------------------------------------------------------

    def load_key(self, key_id: str, private_key_pem: bytes) -> bool:
        """Attach RSA signing to the session. Accepts PKCS#8 and PKCS#1 PEM."""
        try:
            private_key = load_pem_private_key(private_key_pem, password=None)
            self._session.auth = _KalshiRSAAuth(key_id, private_key)
            self._key_id       = key_id
            self._private_key  = private_key
            self.key_loaded    = True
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

    def fetch_15m_markets(self, coins) -> List[Dict]:
        """Return the live 15m market for each coin (one per coin).

        coins: iterable like ["btc","eth","sol"]. Each coin maps to series
        KX{COIN}15M ('… price up in next 15 mins?'). Each returned market
        carries a "coin" field for pairing with PolyMarket.
        """
        out: List[Dict] = []
        for coin in coins:
            series = f"KX{coin.upper()}15M"
            markets = self._fetch_series(series, limit=1)   # soonest-closing = current
            if markets:
                m = markets[0]
                m["coin"] = coin.lower()
                out.append(m)
        return out

    def fetch_btc_15m_markets(self, limit: int = 10) -> List[Dict]:
        """Backward-compatible single-coin (BTC) helper."""
        return self.fetch_15m_markets(["btc"])

    # Alias kept for callers that used the older name.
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
        "coin": "",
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


def _level_cents(price_raw) -> float:
    """Normalize a Kalshi book price to cents. The live API quotes prices as
    dollar strings ('0.2700' = 27¢) on the *_dollars / *_dollars_fp fields;
    a legacy integer-cent value (>1) is passed through unchanged."""
    p = float(price_raw)
    return round(p * 100 if p <= 1.0 else p, 2)


def book_fillable(book: Optional[dict], side: str, qty: int,
                  max_price_cents: int) -> tuple:
    """In-memory feasibility check against a live local order book.

    book = {"yes": {price¢: size}, "no": {price¢: size}} of resting BIDS
    (as maintained by KalshiFeed._on_orderbook). To BUY `side` we match the
    opposite side's bids: buying NO consumes YES bids (NO ask = 100 − yes bid),
    buying YES consumes NO bids. An offer is within reach iff its bid price ≥
    100 − max_price_cents. Returns (ok, available_qty, best_ask_cents); a missing
    or empty book yields (False, 0, None) so callers fail closed."""
    if not book:
        return (False, 0, None)
    opp = book.get("yes" if side.lower() == "no" else "no") or {}
    if not opp:
        return (False, 0, None)
    best_ask = int(round(100 - max(opp)))     # cents (int — Kalshi prices are int)
    threshold = 100 - int(round(max_price_cents))
    avail = sum(sz for p, sz in opp.items() if p >= threshold)
    return (avail >= int(qty), int(round(avail)), best_ask)
