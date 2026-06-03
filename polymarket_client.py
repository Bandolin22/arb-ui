"""
PolyMarket API client — BTC 15-minute updown market monitoring.

WebSocket message structure (no event_type field — detect by key presence):
  Book snapshot : list or dict with  "asset_id" + "bids"/"asks"
  Price change  : dict with          "price_changes"  (list of ticks)

Each price_change tick contains: asset_id, best_bid, best_ask, price
Mid = (best_bid + best_ask) / 2   →  same formula as risk_bot/market_monitor.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import requests
import websockets

import clock

log = logging.getLogger("polymarket")

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE  = "https://clob.polymarket.com"
CLOB_WS    = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
POLY_WEB   = "https://polymarket.com/event"

UPDOWN_TAG_ID = 102127

_session = requests.Session()
_session.headers.update({"User-Agent": "arb-monitor/1.0"})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def refresh_volumes(markets: List[Dict]) -> None:
    """Re-fetch the running volume for each market from the Gamma API in-place.

    Called periodically (every ~30 s) since PolyMarket's WebSocket does not
    expose a reliable cumulative volume field — only per-trade sizes which
    require error-prone accumulation.
    """
    for market in markets:
        condition_id = market.get("id")
        if not condition_id:
            continue
        try:
            resp = _session.get(
                f"{GAMMA_BASE}/markets",
                params={"condition_ids": condition_id},
                timeout=8,
            )
            resp.raise_for_status()
            data = resp.json()
            if data:
                vol = _to_float(data[0].get("volume"))
                if vol is not None:
                    market["volume"] = vol
        except Exception:
            pass


def fetch_btc_15m_markets(limit: int = 10) -> List[Dict]:
    """Return currently live BTC 15m updown markets (metadata + initial prices)."""
    markets = _fetch_by_exact_slug()
    if not markets:
        markets = _fetch_by_tag_window()
    for m in markets[:limit]:
        _populate_token_ids(m)   # one REST call per market to get token IDs + initial price
    return markets[:limit]


# ---------------------------------------------------------------------------
# WebSocket price feed
# ---------------------------------------------------------------------------

class PolyMarketFeed:
    """
    Subscribes to the PolyMarket CLOB WebSocket and updates
    market["yes_price"] / market["no_price"] in real-time.

    Message format detected by key presence (no event_type field):
      - dict/list with "asset_id" + "bids"/"asks"  → book snapshot
      - dict        with "price_changes"            → price tick
    """

    def __init__(self, markets: List[Dict]) -> None:
        self._markets = markets
        self._stop    = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run()),
            daemon=True, name="poly-ws",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def update_markets(self, markets: List[Dict]) -> None:
        """Swap in a new market list when the window rolls over."""
        self._markets = markets

    # ── internals ────────────────────────────────────────────────────────────

    def _token_map(self) -> dict:
        """token_id → (market_dict, "yes"/"no")"""
        tm: dict[str, tuple] = {}
        for m in self._markets:
            if m.get("yes_token_id"):
                tm[m["yes_token_id"]] = (m, "yes")
            if m.get("no_token_id"):
                tm[m["no_token_id"]]  = (m, "no")
        return tm

    async def _run(self) -> None:
        while not self._stop.is_set():
            token_map = self._token_map()
            if not token_map:
                await asyncio.sleep(1)
                continue

            sub = json.dumps({
                "assets_ids": list(token_map.keys()),
                "type":       "price_change",
            })

            try:
                async with websockets.connect(
                    CLOB_WS, ping_interval=20, ping_timeout=10, open_timeout=15,
                ) as ws:
                    await ws.send(sub)
                    log.debug(f"WS subscribed to {len(token_map)} tokens")

                    # Poll recv() with a timeout rather than `async for`, so the
                    # token-change check below still runs even if the current
                    # market goes silent (otherwise we'd block forever and never
                    # resubscribe to the next window).
                    while not self._stop.is_set():
                        # Reconnect if the market window changed (new token IDs)
                        if set(self._token_map()) != set(token_map):
                            break

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue   # no message — loop back to re-check tokens

                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            continue

                        # Normalise: list or single dict → always a list
                        msgs = payload if isinstance(payload, list) else [payload]

                        for msg in msgs:
                            if not isinstance(msg, dict):
                                continue
                            if "price_changes" in msg:
                                # Price tick message
                                for pc in msg["price_changes"]:
                                    self._on_tick(pc, token_map)
                            elif "asset_id" in msg and ("bids" in msg or "asks" in msg):
                                # Book snapshot message
                                self._on_book(msg, token_map)
                    else:
                        return   # stop requested

            except Exception as e:
                if not self._stop.is_set():
                    log.warning(f"WS error ({e}), reconnecting in 2s")
                    await asyncio.sleep(2)

    def _on_book(self, msg: dict, token_map: dict) -> None:
        entry = token_map.get(msg.get("asset_id", ""))
        if not entry:
            return
        market, side = entry
        bids = msg.get("bids") or []
        asks = msg.get("asks") or []
        bid  = max((float(b["price"]) for b in bids), default=None)
        ask  = min((float(a["price"]) for a in asks), default=None)
        if bid is not None:
            market[f"{side}_bid"] = round(bid, 4)
        if ask is not None:
            market[f"{side}_ask"] = round(ask, 4)   # executable price to BUY this side
        mid  = _midpoint(bid, ask, msg.get("last_trade_price"))
        if mid is not None:
            market[f"{side}_price"] = round(mid, 4)
        market["last_update"] = time.time()

    def _on_tick(self, pc: dict, token_map: dict) -> None:
        entry = token_map.get(pc.get("asset_id", ""))
        if not entry:
            return
        market, side = entry

        # Update mid + executable bid/ask
        bb  = pc.get("best_bid")
        ba  = pc.get("best_ask")
        if bb:
            market[f"{side}_bid"] = round(float(bb), 4)
        if ba:
            market[f"{side}_ask"] = round(float(ba), 4)   # price to BUY this side
        mid = _midpoint(
            float(bb) if bb else None,
            float(ba) if ba else None,
            pc.get("price"),
        )
        if mid is not None:
            market[f"{side}_price"] = round(mid, 4)
        market["last_update"] = time.time()


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------

def _next_15m_boundary() -> datetime:
    now    = clock.now_utc()   # drift-corrected
    minute = ((now.minute // 15) + 1) * 15
    base   = now.replace(second=0, microsecond=0)
    if minute >= 60:
        return (base + timedelta(hours=1)).replace(minute=0)
    return base.replace(minute=minute)


def _window_start_ts() -> int:
    return int((_next_15m_boundary() - timedelta(minutes=15)).timestamp())


def _fetch_by_exact_slug() -> List[Dict]:
    slug = f"btc-updown-15m-{_window_start_ts()}"
    try:
        resp = _session.get(f"{GAMMA_BASE}/events", params={"slug": slug}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []
    return _extract_markets(data if isinstance(data, list) else [])


def _fetch_by_tag_window() -> List[Dict]:
    boundary = _next_15m_boundary()
    try:
        resp = _session.get(
            f"{GAMMA_BASE}/events",
            params={
                "tag_id":       UPDOWN_TAG_ID,
                "related_tags": "true",
                "active":       "true",
                "closed":       "false",
                "end_date_min": (boundary - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date_max": (boundary + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit":        20,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []
    return _extract_markets(data if isinstance(data, list) else [])


def _extract_markets(events: List[Dict]) -> List[Dict]:
    out = []
    for event in events:
        for raw in event.get("markets") or []:
            slug = (raw.get("slug") or "").lower()
            if "updown-15m-" not in slug or "btc" not in slug:
                continue
            if raw.get("active") is not True or raw.get("closed") is not False:
                continue
            out.append(_parse_market(raw, event))
    return out


def _populate_token_ids(market: Dict) -> None:
    """Call CLOB once to get token IDs and the initial AMM mid-price."""
    cid = market.get("id")
    if not cid or market.get("yes_token_id"):
        return
    try:
        resp = _session.get(f"{CLOB_BASE}/markets/{cid}", timeout=8)
        resp.raise_for_status()
        tokens = resp.json().get("tokens", [])
        for t in tokens:
            outcome = t.get("outcome", "")
            if outcome == "Up":
                market["yes_token_id"] = t.get("token_id")
                market["yes_price"]    = _to_float(t.get("price"))
            elif outcome == "Down":
                market["no_token_id"]  = t.get("token_id")
                market["no_price"]     = _to_float(t.get("price"))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _midpoint(bid: Optional[float], ask: Optional[float],
              fallback=None) -> Optional[float]:
    if bid is not None and ask is not None:
        return (bid + ask) / 2
    if bid is not None:
        return bid
    if ask is not None:
        return ask
    try:
        return float(fallback) if fallback is not None else None
    except (TypeError, ValueError):
        return None


def _to_float(value) -> Optional[float]:
    try:
        return round(float(value), 4) if value is not None else None
    except (ValueError, TypeError):
        return None


def _parse_market(raw: Dict, event: Dict) -> Dict:
    event_slug = event.get("slug", "")
    return {
        "platform":     "PolyMarket",
        "id":           raw.get("conditionId", ""),
        "question":     raw.get("question", ""),
        "event_slug":   event_slug,
        "url":          f"{POLY_WEB}/{event_slug}" if event_slug else "",
        "yes_token_id": None,
        "no_token_id":  None,
        "yes_price":    None,   # mid, updated live by PolyMarketFeed
        "no_price":     None,
        "yes_ask":      None,   # executable BUY price for Up,   live via WS
        "no_ask":       None,   # executable BUY price for Down, live via WS
        "yes_bid":      None,
        "no_bid":       None,
        "last_update":  0.0,   # epoch of last WS price update (freshness guard)
        "volume":       _to_float(raw.get("volume")),
        "end_date":     raw.get("endDate", ""),
    }
