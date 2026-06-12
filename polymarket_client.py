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
from datetime import datetime
from typing import Dict, List, Optional

import requests
import websockets

import clock

log = logging.getLogger("polymarket")

GAMMA_BASE = "https://gamma-api.polymarket.com"
DATA_BASE  = "https://data-api.polymarket.com"
CLOB_BASE  = "https://clob.polymarket.com"
CLOB_WS    = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
POLY_WEB   = "https://polymarket.com/event"

UPDOWN_TAG_ID = 102127

_session = requests.Session()
_session.headers.update({"User-Agent": "arb-monitor/1.0"})

# ── Gamma resilience ────────────────────────────────────────────────────────
# Gamma (the discovery API) occasionally goes down while CLOB stays up. Cache
# the last good market per coin so we can keep it alive via CLOB, and use a
# circuit breaker so an outage can't hang the loop on every call.
_last_good: Dict[str, Dict] = {}     # coin → last successfully discovered market
_gamma_fail_until: float = 0.0       # skip Gamma calls until this time (breaker)
_gamma_down_logged: float = 0.0      # throttle the "Gamma unreachable" log
GAMMA_DOWN: bool = False             # surfaced to the monitor for a banner


def _gamma_circuit_open() -> bool:
    return time.time() < _gamma_fail_until


def _gamma_get(path: str, params: dict, timeout: float = 12.0, retries: int = 1):
    """GET the Gamma API with a circuit breaker, so a Gamma outage can't hang
    the discovery loop on every coin/tick. The timeout is generous (Gamma is
    healthy at <1s but has been seen responding in ~8s) so a SLOW-but-up Gamma
    isn't wrongly treated as down. A timeout is NOT retried (don't hammer a hung
    server — the breaker handles it); only a fast connection error is retried.
    Returns (json | None, error_str)."""
    global _gamma_fail_until, GAMMA_DOWN
    if _gamma_circuit_open():
        return None, "gamma-circuit-open"
    err = ""
    for attempt in range(retries + 1):
        try:
            resp = _session.get(f"{GAMMA_BASE}{path}", params=params, timeout=timeout)
            resp.raise_for_status()
            GAMMA_DOWN = False
            return resp.json(), ""
        except requests.exceptions.Timeout:
            err = "timeout"
            break                       # hung server → don't retry; let the breaker act
        except requests.exceptions.ConnectionError:
            err = "connection error"    # fast/transient → worth a retry
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:60]}"
            break
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))
    # Hard failure → open the breaker so the next ~20s of calls skip Gamma fast.
    _gamma_fail_until = time.time() + 20.0
    GAMMA_DOWN = True
    return None, err


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def refresh_volumes(markets: List[Dict]) -> None:
    """Refresh volume + liquidity for each market in-place (every ~30 s).

    Gamma's cumulative `volume` LAGS during the live window (verified: a
    window 10 min in reported $16 while its trade tape held $2,500+; the full
    $45k only appeared after close), so the LIVE volume is taken from the
    data-api trade tape instead — every trade on a window-market belongs to
    its own window, so summing the tape IS the market's volume. Gamma still
    supplies `liquidity` (resting book depth, live) and a volume floor that
    self-corrects after close. Both values only ever ratchet UP via max(), so
    a failed fetch can't shrink them; the WS doesn't carry either field.
    """
    for market in markets:
        condition_id = market.get("id")
        if not condition_id:
            continue
        if not _gamma_circuit_open():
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
                        market["volume"] = max(vol, market.get("volume") or 0.0)
                    liq = _to_float(data[0].get("liquidity"))
                    if liq is not None:
                        market["liquidity"] = liq
            except Exception:
                pass
        # TRUE live volume: sum the trade tape. Capped at 500 trades — enough
        # to clear any sane ARB_MIN_POLY_VOLUME floor; a truncated tape only
        # UNDER-counts (the guard stays conservative, never optimistic).
        try:
            resp = _session.get(
                f"{DATA_BASE}/trades",
                params={"market": condition_id, "limit": 500},
                timeout=6,
            )
            resp.raise_for_status()
            tape = sum(
                (_to_float(t.get("size")) or 0.0) * (_to_float(t.get("price")) or 0.0)
                for t in resp.json()
            )
            market["volume"] = max(tape, market.get("volume") or 0.0)
        except Exception:
            pass


def fetch_15m_markets(coins) -> List[Dict]:
    """Return the live 15m updown market for each requested coin (one per coin).

    Discovery queries Gamma per coin by its updown SERIES
    (`?series_slug={coin}-up-or-down-15m&closed=false`), which returns ONLY that
    coin's active 15m windows (current + the next few). We then pick the window
    that ends soonest in the future = the one trading right now. This is robust to:
      • a wrong/unsynced CLOCK — the series only holds real current/near windows,
        so "soonest-ending" is the current one regardless of the clock's value
        (unlike an exact clock-derived slug, which builds a non-existent slug);
      • Gamma's `?slug=` filter HANGING on a non-existent slug (we don't use it);
      • pre-created far-future windows burying the current one in a recency list.
    Each returned market dict carries a "coin" field for pairing with Kalshi.
    """
    coins = [c.lower() for c in coins]
    now = clock.now_utc()
    out: List[Dict] = []
    for coin in coins:
        data, err = _gamma_get("/events", {
            "series_slug": f"{coin}-up-or-down-15m", "closed": "false", "limit": 12,
        })
        if data is None:
            _log_gamma_down(err)
            m = _clob_fallback(coin)      # keep the current market alive via CLOB
            if m:
                out.append(m)
            continue
        events = data if isinstance(data, list) else []
        m = _pick_current(_extract_markets(events, coin), now)
        if m:
            _last_good[coin] = m          # remember for the fallback
            _populate_token_ids(m)
            out.append(m)
    return out


def fetch_btc_15m_markets(limit: int = 10) -> List[Dict]:
    """Backward-compatible single-coin (BTC) helper."""
    return fetch_15m_markets(["btc"])[:limit]


def _pick_current(cands: List[Dict], now) -> Optional[Dict]:
    """From a coin's active updown markets, pick the live window — the one whose
    end is SOONEST in the future (the 15-minute window trading right now). Robust
    to a wrong clock: it still returns a real, active market to pair on."""
    best = None
    for m in cands:
        try:
            end = datetime.fromisoformat((m.get("end_date") or "").replace("Z", "+00:00"))
        except Exception:
            continue
        secs = (end - now).total_seconds()
        if secs <= 0:
            continue                       # already ended
        if best is None or secs < best[0]:
            best = (secs, m)
    return best[1] if best else None


def _log_gamma_down(err: str) -> None:
    global _gamma_down_logged
    now = time.time()
    if now - _gamma_down_logged > 30:
        _gamma_down_logged = now
        log.warning("PolyMarket Gamma API unreachable (%s) — discovery degraded. "
                    "Keeping cached markets alive via CLOB; a brand-new window "
                    "can't be found until Gamma recovers.", err)


def _clob_fallback(coin: str) -> Optional[Dict]:
    """Gamma is down. Reuse the last-known market for this coin IF its window is
    still open, confirming it on CLOB (which stays up when Gamma doesn't).

    Polymarket has no slug->market lookup outside Gamma, so a brand-new window
    cannot be discovered during a full Gamma outage — this keeps the CURRENT
    market live (prices still stream over the CLOB WebSocket) rather than going
    dark, and lets order placement keep working."""
    m = _last_good.get(coin)
    if not m or not m.get("id"):
        return None
    try:
        dt = datetime.fromisoformat((m.get("end_date") or "").replace("Z", "+00:00"))
    except Exception:
        return None
    if (dt - clock.now_utc()).total_seconds() <= 5:
        return None      # cached window (almost) expired; the next one needs Gamma
    try:
        resp = _session.get(f"{CLOB_BASE}/markets/{m['id']}", timeout=8)
        if resp.status_code == 200 and resp.json().get("tokens"):
            return m      # still tradeable on CLOB → reuse it
    except Exception:
        pass
    return None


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
                    log.info(f"WS connected, subscribed to {len(token_map)} tokens")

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

def _extract_markets(events: List[Dict], coin: str) -> List[Dict]:
    prefix = f"{coin}-updown-15m-"
    out = []
    for event in events:
        for raw in event.get("markets") or []:
            slug = (raw.get("slug") or "").lower()
            if prefix not in slug:
                continue
            if raw.get("active") is not True or raw.get("closed") is not False:
                continue
            out.append(_parse_market(raw, event, coin))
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


def _parse_market(raw: Dict, event: Dict, coin: str = "") -> Dict:
    event_slug = event.get("slug", "")
    return {
        "platform":     "PolyMarket",
        "coin":         coin,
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
        "liquidity":    _to_float(raw.get("liquidity")),  # resting book depth $
        "end_date":     raw.get("endDate", ""),
    }
