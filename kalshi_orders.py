"""
Kalshi order placement.

Separate from kalshi_client.py (market data) so execution logic is isolated.
Reuses the same RSA-PSS auth (KALSHI_KEY_ID + KALSHI_PRIVATE_KEY).

Order endpoint: POST /trade-api/v2/portfolio/orders
  Body: ticker, client_order_id, action(buy/sell), side(yes/no),
        count(contracts), type(limit/market), yes_price/no_price (cents).

A marketable LIMIT buy (priced at/above the current ask) fills immediately
against resting liquidity — the fastest safe way to take a known price.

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
            return {"status": "DRY-RUN", "order": body}

        if not self.ready:
            return {"status": "FAILED", "error": "auth not ready"}

        try:
            r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            if r.status_code in (200, 201):
                data = r.json()
                oid = (data.get("order") or {}).get("order_id") or data.get("order_id")
                print(f"{tag} PLACED BUY {count} {side.upper()} @ {price_cents}¢ → {oid}")
                return {"status": "PLACED", "order_id": oid, "response": data}
            print(f"{tag} REJECTED {r.status_code}: {r.text[:160]}")
            return {"status": "REJECTED", "code": r.status_code, "error": r.text[:200]}
        except requests.RequestException as e:
            print(f"{tag} ERROR: {e}")
            return {"status": "FAILED", "error": str(e)}


# ---------------------------------------------------------------------------
# Fee estimate (Kalshi trading fee schedule)
# ---------------------------------------------------------------------------

import math


def estimate_fee_cents(price_cents: int, count: int) -> int:
    """Kalshi trading fee ≈ ceil(0.07 × count × P × (1−P)) in cents, P in dollars."""
    p = max(0, min(100, price_cents)) / 100.0
    return math.ceil(0.07 * count * p * (1 - p) * 100)
