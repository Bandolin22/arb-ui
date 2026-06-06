"""
Kalshi order placement.

Separate from kalshi_client.py (market data) so execution logic is isolated.
Reuses the same RSA-PSS auth (KALSHI_KEY_ID + KALSHI_PRIVATE_KEY).

Order endpoint: POST /trade-api/v2/portfolio/orders
  Body: ticker, client_order_id, action(buy/sell), side(yes/no),
        count(contracts), type(limit/market),
        yes_price/no_price (cents, limit) | buy_max_cost (cents, market buy).

Two buy paths:
  • place_market_buy — `type:market` with buy_max_cost (= count × cap¢). Kalshi
    treats a buy_max_cost order as Fill-or-Kill: it fills the FULL count at/below
    the cap or is killed (0 fill) — never rests, never partials, never runs the
    price past the cap. So it can't leave the other leg half-hedged.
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
    def place_market_buy(
        self,
        ticker: str,
        side: str,              # "yes" or "no"
        count: int,             # number of contracts
        max_price_cents: int,   # worst price/contract willing to pay (cost cap)
        label: str = "",
    ) -> Dict:
        """Place a MARKET BUY that fills immediately against resting liquidity.

        Unlike a limit order (which RESTS when the price ticks past it, leaving
        the paired leg naked), this carries `buy_max_cost = count ×
        max_price_cents`. Kalshi runs a buy_max_cost order as Fill-or-Kill:
        it fills the FULL count at an average ≤ the cap, or is killed (0 fill).
        So it never rests, never partials, and never pays past the cap — a fast
        move that would breach the cap kills the order (caught by the caller's
        naked-leg handling) rather than chasing a runaway price.
        """
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        max_price_cents = max(1, min(99, int(round(max_price_cents))))
        buy_max_cost = int(count) * max_price_cents   # cents

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "buy",
            "side": side,
            "count": int(count),
            "type": "market",
            "buy_max_cost": buy_max_cost,
        }

        tag = f"[kalshi {label}]".strip()
        if self.dry_run:
            print(f"{tag} [DRY-RUN] MARKET BUY {count} {side.upper()} "
                  f"≤{max_price_cents}¢/ct (cap ${buy_max_cost/100:.2f})  ({ticker})")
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
                if filled >= count:
                    print(f"{tag} FILLED {filled}/{count} {side.upper()} "
                          f"(market, ≤{max_price_cents}¢/ct) → {oid}")
                    return {"status": "PLACED", "filled": filled, "order_id": oid, "response": data}
                # Fill-or-Kill: a short fill means the full count couldn't be had
                # at ≤cap, so Kalshi killed it (filled 0). Nothing rests. Report
                # the real fill so the caller treats the leg as un-hedged.
                print(f"{tag} MARKET KILLED ({filled}/{count}) — couldn't fill at "
                      f"≤{max_price_cents}¢/ct (thin book / price moved) → {oid}")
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


def estimate_fee_cents(price_cents: int, count: int) -> int:
    """Kalshi trading fee ≈ ceil(0.07 × count × P × (1−P)) in cents, P in dollars."""
    p = max(0, min(100, price_cents)) / 100.0
    return math.ceil(0.07 * count * p * (1 - p) * 100)
