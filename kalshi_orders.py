"""
Kalshi order placement.

Separate from kalshi_client.py (market data) so execution logic is isolated.
Reuses the same RSA-PSS auth (KALSHI_KEY_ID + KALSHI_PRIVATE_KEY).

Order endpoint: POST /trade-api/v2/portfolio/orders
  Body: ticker, client_order_id, action(buy/sell), side(yes/no),
        count(contracts), type(limit/market),
        yes_price/no_price (cents, limit) | buy_max_cost (cents, market buy).

Two buy paths (Kalshi has NO price-less market order — every order needs a
price, so both are limits; the difference is how aggressively they're priced
and what happens to an unfilled remainder):
  • place_market_buy — one-tap fill: a marketable LIMIT priced at the worst
    acceptable price. Crosses the book and fills NOW at the best price ≤ the
    ceiling; any remainder is canceled immediately, so it never rests and can't
    strand the paired leg. This is the Kalshi equivalent of Poly's one-tap FAK.
  • place_limit_buy  — a marketable LIMIT priced at/above the ask. Fast and
    takes a known max price, but RESTS unfilled if the price ticks past it.

Safety: dry_run=True by default. Real orders only when explicitly armed.
"""

from __future__ import annotations

import os
import uuid
from typing import Dict, Optional

import requests

# Reuse the proven PSS auth + PEM loading from the market-data client.
from kalshi_client import KALSHI_BASE, _KalshiRSAAuth
from cryptography.hazmat.primitives.serialization import load_pem_private_key

ORDERS_PATH = "/trade-api/v2/portfolio/orders"

# Cents added above the live best ask so the limit is sure to cross (covers a
# one-tick move between reading the book and the order landing).
KALSHI_CROSS_BUFFER_C = 2


class KalshiOrderClient:
    def __init__(self, dry_run: bool = True) -> None:
        self.dry_run = dry_run
        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.ready = False

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, dry_run: bool = True) -> "KalshiOrderClient":
        client = cls(dry_run=dry_run)
        key_id = os.getenv("KALSHI_KEY_ID", "").strip()
        if not key_id:
            print("[kalshi-orders] KALSHI_KEY_ID not set — ordering disabled")
            return client

        pem: Optional[bytes] = None
        key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "").strip()
        if key_path:
            try:
                with open(key_path, "rb") as f:
                    pem = f.read()
            except OSError as e:
                print(f"[kalshi-orders] cannot read key file: {e}")
        else:
            raw = os.getenv("KALSHI_PRIVATE_KEY", "").strip()
            if raw:
                pem = raw.replace("\\n", "\n").encode("utf-8")

        if pem:
            try:
                pk = load_pem_private_key(pem, password=None)
                client._session.auth = _KalshiRSAAuth(key_id, pk)
                client.ready = True
            except Exception as e:
                print(f"[kalshi-orders] failed to load key: {e}")
        return client

    # ------------------------------------------------------------------
    def get_balance_cents(self) -> Optional[int]:
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/balance", timeout=8)
            if r.status_code == 200:
                return r.json().get("balance")
        except requests.RequestException:
            pass
        return None

    # ------------------------------------------------------------------
    def place_limit_buy(
        self,
        ticker: str,
        side: str,            # "yes" or "no"
        count: int,           # number of contracts
        price_cents: int,     # limit price in cents (0–100)
        label: str = "",
    ) -> Dict:
        """Place a marketable limit BUY. Returns a result dict with status."""
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        price_cents = max(1, min(99, int(round(price_cents))))

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "buy",
            "side": side,
            "count": int(count),
            "type": "limit",
        }
        body["yes_price" if side == "yes" else "no_price"] = price_cents

        tag = f"[kalshi {label}]".strip()
        if self.dry_run:
            print(f"{tag} [DRY-RUN] BUY {count} {side.upper()} @ {price_cents}¢  ({ticker})")
            return {"status": "DRY-RUN", "filled": int(count), "order": body}

        if not self.ready:
            return {"status": "FAILED", "filled": 0, "error": "auth not ready"}

        try:
            r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            if r.status_code in (200, 201):
                data = r.json()
                order = data.get("order") or {}
                oid = order.get("order_id") or data.get("order_id")
                filled = _fill_count(order)
                # A 200 only means ACCEPTED — a stale-priced limit is accepted but
                # RESTS unfilled. Report the ACTUAL fill so the caller never treats
                # a resting order as a completed hedge (that left a naked Poly leg).
                if filled >= count:
                    print(f"{tag} FILLED {filled}/{count} {side.upper()} @ ≤{price_cents}¢ → {oid}")
                    return {"status": "PLACED", "filled": filled, "order_id": oid, "response": data}
                st = (order.get("status") or "").lower()
                print(f"{tag} ONLY {filled}/{count} FILLED — rest RESTING @ {price_cents}¢ "
                      f"(status={st}) → {oid}")
                return {"status": "PARTIAL" if filled > 0 else "RESTING",
                        "filled": filled, "order_id": oid, "response": data}
            print(f"{tag} REJECTED {r.status_code}: {r.text[:160]}")
            return {"status": "REJECTED", "filled": 0, "code": r.status_code, "error": r.text[:200]}
        except requests.RequestException as e:
            print(f"{tag} ERROR: {e}")
            return {"status": "FAILED", "filled": 0, "error": str(e)}

    # ------------------------------------------------------------------
    def _best_ask_cents(self, ticker: str, side: str) -> Optional[int]:
        """Live executable ask (cents) to BUY `side`, read from the order book.

        Kalshi's book lists resting BIDS as [price¢, size] under "yes" and "no".
        Buying NO matches the best YES bid (NO ask = 100 − best yes bid); buying
        YES matches the best NO bid. Returns None if that side is empty/thin so
        the caller can skip instead of pricing off a stale quote."""
        try:
            r = self._session.get(f"{KALSHI_BASE}/markets/{ticker}/orderbook", timeout=6)
            if not r.ok:
                return None
            ob = r.json().get("orderbook") or {}
            opp = ob.get("yes" if side == "no" else "no") or []
            bids = [int(p) for p, _ in opp if p is not None]
            if not bids:
                return None
            return 100 - max(bids)
        except (requests.RequestException, ValueError, TypeError):
            return None

    def kalshi_fillable(self, ticker: str, side: str, qty: int,
                        max_price_cents: int) -> tuple:
        """Can we BUY `qty` of `side` right now at avg price ≤ max_price_cents?

        Reads the LIVE book and sums the depth available at/under the limit, so
        the caller can gate BEFORE committing the paired leg. Returns
        (ok, available_qty, best_ask_cents). Fails CLOSED — on an empty book or
        any fetch error it returns (False, 0, None) so the caller skips rather
        than risk a naked leg.

        Buying NO matches resting YES bids (NO ask = 100 − yes bid); buying YES
        matches resting NO bids. An offer is within reach iff its bid price ≥
        100 − max_price_cents."""
        side = side.lower()
        try:
            r = self._session.get(f"{KALSHI_BASE}/markets/{ticker}/orderbook", timeout=6)
            if not r.ok:
                return (False, 0, None)
            ob = r.json().get("orderbook") or {}
        except (requests.RequestException, ValueError, TypeError):
            return (False, 0, None)
        opp = ob.get("yes" if side == "no" else "no") or []
        bids = [(int(p), int(sz)) for p, sz in opp if p is not None]
        if not bids:
            return (False, 0, None)
        best_ask = 100 - max(p for p, _ in bids)
        threshold = 100 - int(round(max_price_cents))     # min bid price within our cap
        avail = sum(sz for p, sz in bids if p >= threshold)
        return (avail >= int(qty), avail, best_ask)

    def place_market_buy(
        self,
        ticker: str,
        side: str,              # "yes" or "no"
        count: int,             # number of contracts
        max_price_cents: int,   # hard ceiling — never pay more than this/contract
        label: str = "",
    ) -> Dict:
        """One-tap market-style BUY, priced off the LIVE order book.

        Kalshi has no price-less market order, and pricing off a (possibly stale)
        WS quote is what left orders resting. So at order time this reads the
        CURRENT book, finds the real executable ask, and places a limit just
        above it (+KALSHI_CROSS_BUFFER_C) so it crosses and fills NOW at the real
        price (price improvement). `max_price_cents` is a HARD ceiling:

          • book empty/thin            → skip (UNFILLED, "no liquidity")
          • real ask  >  ceiling       → skip (UNFILLED) — the price moved past
                                          what you'll pay; chasing it would just
                                          lock a loss. Raise the ceiling
                                          (ARB_KALSHI_MAX_SLIP) to allow it.
          • real ask  ≤  ceiling       → fill at the real ask now.

        Any unfilled remainder is canceled immediately (never left resting), and
        the ACTUAL fill is returned so the caller hedges to reality.
        """
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        cap = max(1, min(99, int(round(max_price_cents))))   # hard ceiling
        tag = f"[kalshi {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] MARKET(buy) {count} {side.upper()} @ ≤{cap}¢  ({ticker})")
            return {"status": "DRY-RUN", "filled": int(count),
                    "order": {"ticker": ticker, "side": side, "count": int(count),
                              "type": "limit",
                              ("yes_price" if side == "yes" else "no_price"): cap}}

        if not self.ready:
            return {"status": "FAILED", "filled": 0, "error": "auth not ready"}

        # Reprice off the live book — never trust the stale WS quote.
        real_ask = self._best_ask_cents(ticker, side)
        if real_ask is None:
            print(f"{tag} no live {side.upper()} liquidity — not placing (UNFILLED)")
            return {"status": "UNFILLED", "filled": 0, "error": "empty book"}
        if real_ask > cap:
            print(f"{tag} live {side.upper()} ask {real_ask}¢ > cap {cap}¢ — price moved "
                  f"past limit, not chasing (raise ARB_KALSHI_MAX_SLIP) (UNFILLED)")
            return {"status": "UNFILLED", "filled": 0, "error": f"ask {real_ask}>cap {cap}"}
        price = min(cap, real_ask + KALSHI_CROSS_BUFFER_C)

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "buy",
            "side": side,
            "count": int(count),
            "type": "limit",
            ("yes_price" if side == "yes" else "no_price"): price,
        }
        try:
            r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            if r.status_code in (200, 201):
                data = r.json()
                order = data.get("order") or {}
                oid = order.get("order_id") or data.get("order_id")
                filled = _filled_from_order(order, count)
                if filled >= count:
                    print(f"{tag} FILLED {filled}/{count} {side.upper()} @ ~{real_ask}¢ (≤{price}¢) → {oid}")
                    return {"status": "PLACED", "filled": filled, "order_id": oid, "response": data}
                # Book thinned between read and place — cancel any remainder so it
                # can't fill later and strand the paired leg.
                if oid:
                    self.cancel_order(oid)
                print(f"{tag} ONLY {filled}/{count} FILLED @ ≤{price}¢ — remainder canceled → {oid}")
                return {"status": "PARTIAL" if filled > 0 else "UNFILLED",
                        "filled": filled, "order_id": oid, "response": data}
            print(f"{tag} REJECTED {r.status_code}: {r.text[:160]}")
            return {"status": "REJECTED", "filled": 0, "code": r.status_code, "error": r.text[:200]}
        except requests.RequestException as e:
            print(f"{tag} ERROR: {e}")
            return {"status": "FAILED", "filled": 0, "error": str(e)}

    # ------------------------------------------------------------------
    def cancel_order(self, order_id: str) -> bool:
        """Cancel a resting order so an unfilled hedge can't fill later at a bad
        time. Returns True on success."""
        if not order_id or self.dry_run or not self.ready:
            return False
        try:
            r = self._session.delete(f"{KALSHI_BASE}/portfolio/orders/{order_id}", timeout=8)
            ok = r.status_code in (200, 201, 202, 204)
            print(f"[kalshi cancel] {order_id} → {'OK' if ok else r.status_code}")
            return ok
        except requests.RequestException:
            return False


# ---------------------------------------------------------------------------
# Fee estimate (Kalshi trading fee schedule)
# ---------------------------------------------------------------------------

import math


def _fill_count(order: Dict) -> int:
    """Contracts actually filled, from a Kalshi order object. A resting (unfilled)
    limit reports 0 even though the POST returned 200."""
    for k in ("fill_count", "fill_count_fp"):
        v = order.get(k)
        if v is not None:
            try:
                return int(round(float(v)))
            except (TypeError, ValueError):
                pass
    return 0


def _filled_from_order(order: Dict, requested: int) -> int:
    """Contracts filled by a marketable order, from the create response.

    A fully-matched order comes back with status "executed" (and often no
    fill_count field); a resting/partial one carries fill_count or a
    remaining_count. Read whichever is present, conservatively."""
    status = (order.get("status") or "").lower()
    if status == "executed":
        return int(requested)
    fc = _fill_count(order)
    if fc:
        return min(int(requested), fc)
    for k in ("remaining_count", "remaining_count_fp"):
        v = order.get(k)
        if v is not None:
            try:
                return max(0, int(requested) - int(round(float(v))))
            except (TypeError, ValueError):
                pass
    return 0


def estimate_fee_cents(price_cents: int, count: int) -> int:
    """Kalshi trading fee ≈ ceil(0.07 × count × P × (1−P)) in cents, P in dollars."""
    p = max(0, min(100, price_cents)) / 100.0
    return math.ceil(0.07 * count * p * (1 - p) * 100)
