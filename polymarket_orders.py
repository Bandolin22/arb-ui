"""
PolyMarket order placement (CLOB) — FOK market buys.

Separate from polymarket_client.py (market data). Modelled on risk_bot's
order_manager._place_fok, adapted to the public `py-clob-client` SDK:
    MarketOrderArgsV2            → MarketOrderArgs
    create_and_post_market_order → create_market_order + post_order

A FOK (fill-or-kill) market buy fills immediately at the best ask or cancels —
no resting order, which is what we want for one leg of a fast arb.

.env keys:
  PK               wallet private key (0x…)
  FUNDER_ADDRESS   funding/proxy address (for email/magic wallets)
  SIGNATURE_TYPE   0 = EOA, 1 = email/magic proxy, 2 = browser proxy
  CLOB_API_KEY / CLOB_SECRET / CLOB_PASS_PHRASE   (optional; derived from PK if absent)

Safety: dry_run=True by default.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Optional

HOST     = "https://clob.polymarket.com"
CHAIN_ID = 137


class PolyOrderClient:
    def __init__(self, dry_run: bool = True) -> None:
        self.dry_run = dry_run
        self.ready   = False
        self._client = None

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, dry_run: bool = True) -> "PolyOrderClient":
        client = cls(dry_run=dry_run)
        if dry_run:
            # In dry-run we still try to build the client so token lookups work,
            # but failure is non-fatal (we can simulate without it).
            try:
                client._build()
            except Exception as e:
                print(f"[poly-orders] (dry-run) client not built: {e}")
            return client
        client._build()   # live: must succeed
        return client

    def _build(self) -> None:
        from py_clob_client.client import ClobClient
        from py_clob_client.clob_types import ApiCreds

        pk = _clean("PK")
        if not pk:
            raise ValueError("PK (wallet private key) not set in .env")

        funder = _clean("FUNDER_ADDRESS")
        sig_env = os.getenv("SIGNATURE_TYPE", "").strip()
        if sig_env.isdigit():
            signature_type = int(sig_env)
        elif funder:
            signature_type = 1
        else:
            signature_type = 0

        # The CLOB order builder only accepts 0 (EOA), 1 (email/magic proxy),
        # or 2 (browser/Gnosis Safe). Anything else fails later with the opaque
        # "Invalid order inputs" — catch it here with an actionable message.
        if signature_type not in (0, 1, 2):
            raise ValueError(
                f"SIGNATURE_TYPE={signature_type} is invalid. Use 0 (EOA), "
                f"1 (email/magic proxy), or 2 (browser/Gnosis Safe). "
                f"With a FUNDER_ADDRESS set, it's usually 1 (email) or 2 (browser)."
            )

        api_key  = _clean("CLOB_API_KEY")
        secret   = _clean("CLOB_SECRET")
        passph   = _clean("CLOB_PASS_PHRASE")

        self._client = ClobClient(
            HOST, chain_id=CHAIN_ID, key=pk,
            funder=funder, signature_type=signature_type,
        )

        if api_key and secret and passph:
            creds = ApiCreds(api_key=api_key, api_secret=secret, api_passphrase=passph)
        else:
            # Derive (or create) L2 API creds from the wallet key.
            try:
                creds = self._client.derive_api_key()
            except Exception:
                creds = self._client.create_api_key()
            print("[poly-orders] derived CLOB creds — add to .env to skip this next time:")
            print(f"  CLOB_API_KEY={creds.api_key}")
            print(f"  CLOB_SECRET={creds.api_secret}")
            print(f"  CLOB_PASS_PHRASE={creds.api_passphrase}")

        self._client.set_api_creds(creds)
        self.ready = True

    # ------------------------------------------------------------------
    def place_fok_buy(
        self,
        token_id: str,
        usdc_amount: float,
        max_price: float,
        label: str = "",
    ) -> Dict:
        """Market BUY `usdc_amount` of `token_id` via FOK. Fills now or cancels.

        `max_price` is the highest price to pay (already includes slippage from
        the caller). Capped at 0.99 and rounded to the cent tick.
        """
        fok_price = round(min(0.99, max_price), 2)
        tag = f"[poly {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] FOK BUY ${usdc_amount} @ max {fok_price:.2f}  (token {token_id[:14]}…)")
            return {"status": "DRY-RUN", "token_id": token_id,
                    "amount": usdc_amount, "price": fok_price}

        if not self.ready:
            return {"status": "FAILED", "error": "client not ready"}

        from py_clob_client.clob_types import MarketOrderArgs, OrderType
        from py_clob_client.order_builder.constants import BUY

        try:
            args = MarketOrderArgs(
                token_id   = token_id,
                amount     = usdc_amount,   # USDC to spend
                side       = BUY,
                price      = fok_price,
                order_type = OrderType.FOK,
            )
            signed = self._client.create_market_order(args)
            resp   = self._client.post_order(signed, OrderType.FOK)

            body = str(resp).lower()
            if any(k in body for k in ("not match", "cancel", "unmatch", "not fill", "no match")):
                print(f"{tag} FOK UNFILLED (resp={resp})")
                return {"status": "UNFILLED", "response": resp}

            oid = (resp or {}).get("orderID") or (resp or {}).get("id")
            print(f"{tag} FOK FILLED ${usdc_amount} @ max {fok_price:.2f} → {oid}")
            return {"status": "PLACED", "order_id": oid, "response": resp}

        except Exception as e:
            err = str(e).lower()
            if any(k in err for k in (
                "no match", "no asks", "not enough", "insufficient",
                "couldn't be fully", "fully filled", "killed",
            )):
                print(f"{tag} FOK UNFILLED (no liquidity) — {e}")
                return {"status": "UNFILLED", "error": str(e)}
            print(f"{tag} FOK ERROR: {e}")
            return {"status": "FAILED", "error": str(e)}


def _clean(name: str) -> Optional[str]:
    val = os.getenv(name, "").strip()
    if not val or val.startswith("your_") or val.startswith("0xYOUR"):
        return None
    return val
