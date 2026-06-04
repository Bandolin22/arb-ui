"""
PolyMarket order placement (CLOB) — FOK market buys.

Uses the `py_clob_client_v2` fork, NOT the public `py-clob-client`. Polymarket
migrated to a **V2 exchange** (contract 0xE111…, fee-free); the public SDK only
signs V1 orders, which the server now rejects with `order_version_mismatch`.
The fork auto-detects the version and signs V2 orders. This mirrors the
proven-working risk_bot order code.

.env keys:
  PK               wallet private key (0x…)
  FUNDER_ADDRESS   funding/proxy address
  SIGNATURE_TYPE   0 = EOA, 1 = Polymarket proxy, 2 = Gnosis safe,
                   3 = EIP-1271 smart-contract wallet/vault (V2 only)
  CLOB_API_KEY / CLOB_SECRET / CLOB_PASS_PHRASE   (optional; derived from PK if absent)

Safety: dry_run=True by default.
"""

from __future__ import annotations

import os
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
            # In dry-run, building the client is best-effort (we simulate orders).
            try:
                client._build()
            except Exception as e:
                print(f"[poly-orders] (dry-run) client not built: {e}")
            return client
        client._build()   # live: must succeed
        return client

    def _build(self) -> None:
        from py_clob_client_v2 import ClobClient, ApiCreds

        pk = _clean("PK")
        if not pk:
            raise ValueError("PK (wallet private key) not set in .env")

        funder = _clean("FUNDER_ADDRESS")
        sig_env = os.getenv("SIGNATURE_TYPE", "").strip()
        if sig_env.isdigit():
            signature_type = int(sig_env)        # V2 supports 0/1/2/3 (3 = EIP-1271)
        elif funder:
            signature_type = 1
        else:
            signature_type = 0

        api_key  = _clean("CLOB_API_KEY")
        secret   = _clean("CLOB_SECRET")
        passph   = _clean("CLOB_PASS_PHRASE")

        if api_key and secret and passph:
            creds = ApiCreds(api_key=api_key, api_secret=secret, api_passphrase=passph)
        else:
            auth = ClobClient(HOST, chain_id=CHAIN_ID, key=pk,
                              funder=funder, signature_type=signature_type,
                              use_server_time=True)
            creds = auth.create_or_derive_api_key()
            print("[poly-orders] derived CLOB creds — add to .env to skip this next time:")
            print(f"  CLOB_API_KEY={creds.api_key}")
            print(f"  CLOB_SECRET={creds.api_secret}")
            print(f"  CLOB_PASS_PHRASE={creds.api_passphrase}")

        self._client = ClobClient(
            HOST, key=pk, funder=funder, creds=creds,
            chain_id=CHAIN_ID, signature_type=signature_type,
            use_server_time=True, retry_on_error=True,
        )
        self.ready = True

    # ------------------------------------------------------------------
    def place_fok_buy(
        self,
        token_id: str,
        usdc_amount: float,
        max_price: float,
        label: str = "",
    ) -> Dict:
        """Market BUY `usdc_amount` of `token_id` via FOK. Fills now or cancels."""
        fok_price = round(min(0.99, max_price), 2)
        tag = f"[poly {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] FOK BUY ${usdc_amount} @ max {fok_price:.2f}  (token {token_id[:14]}…)")
            return {"status": "DRY-RUN", "token_id": token_id,
                    "amount": usdc_amount, "price": fok_price}

        if not self.ready:
            return {"status": "FAILED", "error": "client not ready"}

        from py_clob_client_v2.clob_types import MarketOrderArgsV2
        from py_clob_client_v2 import OrderType
        from py_clob_client_v2.order_builder.constants import BUY

        try:
            args = MarketOrderArgsV2(
                token_id   = token_id,
                amount     = usdc_amount,   # USDC to spend (lib converts to shares)
                side       = BUY,
                price      = fok_price,
                order_type = OrderType.FOK,
            )
            resp = self._client.create_and_post_market_order(args)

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
