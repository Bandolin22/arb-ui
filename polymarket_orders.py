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
        """Market BUY up to `usdc_amount` of `token_id` via **FAK** (fill-and-kill).

        FAK fills whatever liquidity exists at/under the limit and cancels the
        rest — like the web "Market" (one-tap) button. Unlike FOK it never errors
        with "couldn't be fully filled"; a thin book just yields a smaller fill.

        The result includes `filled_size` = the actual contracts/shares bought
        (parsed from the order's `takingAmount`). The caller MUST hedge the other
        leg to THIS number — never the requested size — so a partial Poly fill
        can't leave an over-hedged (naked) Kalshi leg.
        """
        fok_price = round(min(0.99, max_price), 2)
        tag = f"[poly {label}]".strip()

        if self.dry_run:
            shares = round(usdc_amount / fok_price, 2) if fok_price else 0.0
            print(f"{tag} [DRY-RUN] FAK BUY ${usdc_amount} @ max {fok_price:.2f}  (token {token_id[:14]}…)")
            return {"status": "DRY-RUN", "token_id": token_id,
                    "amount": usdc_amount, "price": fok_price, "filled_size": shares}

        if not self.ready:
            return {"status": "FAILED", "error": "client not ready", "filled_size": 0.0}

        from py_clob_client_v2.clob_types import MarketOrderArgsV2
        from py_clob_client_v2 import OrderType
        from py_clob_client_v2.order_builder.constants import BUY

        try:
            args = MarketOrderArgsV2(
                token_id   = token_id,
                amount     = usdc_amount,   # USDC to spend (lib converts to shares)
                side       = BUY,
                price      = fok_price,
                order_type = OrderType.FAK,
            )
            # NOTE: create_and_post_market_order ignores args.order_type — the
            # posted type comes from THIS parameter (it defaults to FOK).
            resp = self._client.create_and_post_market_order(args, order_type=OrderType.FAK)

            filled = _filled_shares(resp)
            oid = (resp or {}).get("orderID") or (resp or {}).get("id")

            body = str(resp).lower()
            if filled <= 0 or any(k in body for k in ("not match", "unmatch", "no match")):
                print(f"{tag} FAK UNFILLED (resp={resp})")
                return {"status": "UNFILLED", "response": resp, "filled_size": 0.0}

            print(f"{tag} FAK FILLED {filled:.4f} shares (≤ ${usdc_amount} @ max {fok_price:.2f}) → {oid}")
            return {"status": "PLACED", "order_id": oid, "response": resp,
                    "filled_size": filled}

        except Exception as e:
            err = str(e).lower()
            if any(k in err for k in (
                "no match", "no asks", "not enough", "insufficient",
                "couldn't be fully", "fully filled", "killed",
            )):
                print(f"{tag} FAK UNFILLED (no liquidity) — {e}")
                return {"status": "UNFILLED", "error": str(e), "filled_size": 0.0}
            print(f"{tag} FAK ERROR: {e}")
            return {"status": "FAILED", "error": str(e), "filled_size": 0.0}

    # ------------------------------------------------------------------
    def place_fak_buy_shares(
        self,
        token_id: str,
        shares: float,
        max_price: float,
        label: str = "",
    ) -> Dict:
        """BUY exactly up to `shares` of `token_id` via a SIZE-specified FAK LIMIT
        at ≤ max_price. Unlike the USDC-amount market order (which spends the whole
        budget and OVER-buys on a cheap fill), this caps the SHARES — it buys at
        most `shares`, so it can never strand extra Poly. Fills what's available
        ≤ max_price now and cancels the rest. Returns filled_size = shares bought."""
        price = round(min(0.99, max_price), 2)
        tag = f"[poly {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] FAK BUY {shares} shares @ ≤{price:.2f}  (token {token_id[:14]}…)")
            return {"status": "DRY-RUN", "token_id": token_id, "filled_size": float(shares)}
        if not self.ready:
            return {"status": "FAILED", "error": "client not ready", "filled_size": 0.0}

        from py_clob_client_v2.clob_types import OrderArgsV2
        from py_clob_client_v2 import OrderType
        from py_clob_client_v2.order_builder.constants import BUY

        try:
            args = OrderArgsV2(token_id=token_id, price=price, size=float(shares), side=BUY)
            resp = self._client.create_and_post_order(args, order_type=OrderType.FAK)
            filled = _filled_shares(resp)
            oid = (resp or {}).get("orderID") or (resp or {}).get("id")
            body = str(resp).lower()
            if filled <= 0 or any(k in body for k in ("not match", "unmatch", "no match")):
                print(f"{tag} FAK UNFILLED (resp={resp})")
                return {"status": "UNFILLED", "response": resp, "filled_size": 0.0}
            print(f"{tag} FAK FILLED {filled:.4f}/{shares} shares (@ ≤{price:.2f}) → {oid}")
            return {"status": "PLACED", "order_id": oid, "response": resp, "filled_size": filled}
        except Exception as e:
            err = str(e).lower()
            if any(k in err for k in (
                "no match", "no asks", "not enough liquidity", "couldn't be fully",
                "fully filled", "killed",
            )):
                print(f"{tag} FAK UNFILLED (no liquidity) — {e}")
                return {"status": "UNFILLED", "error": str(e), "filled_size": 0.0}
            print(f"{tag} FAK ERROR: {e}")
            return {"status": "FAILED", "error": str(e), "filled_size": 0.0}

    # ------------------------------------------------------------------
    def place_fok_sell(
        self,
        token_id: str,
        shares: float,
        min_price: float = 0.01,
        label: str = "",
    ) -> Dict:
        """SELL `shares` of `token_id` via FAK at ≥ `min_price` — used to UNWIND a
        naked Poly leg when the Kalshi hedge failed. Priced low (default 1¢) so it
        crosses the bids and fills NOW at the best bid (Poly is liquid). Returns
        `filled_size` = shares actually sold (from the order's makingAmount, which
        for a SELL is the shares given — mirror of the BUY's takingAmount)."""
        sell_price = round(max(0.01, min(0.99, min_price)), 2)
        tag = f"[poly {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] FAK SELL {shares} @ ≥{sell_price}  (token {token_id[:14]}…)")
            return {"status": "DRY-RUN", "token_id": token_id, "filled_size": float(shares)}

        if not self.ready:
            return {"status": "FAILED", "error": "client not ready", "filled_size": 0.0}

        from py_clob_client_v2.clob_types import MarketOrderArgsV2
        from py_clob_client_v2 import OrderType
        from py_clob_client_v2.order_builder.constants import SELL

        try:
            args = MarketOrderArgsV2(
                token_id   = token_id,
                amount     = float(shares),   # SELL: amount = shares to sell
                side       = SELL,
                price      = sell_price,
                order_type = OrderType.FAK,
            )
            resp = self._client.create_and_post_market_order(args, order_type=OrderType.FAK)
            sold = _sold_shares(resp)
            oid = (resp or {}).get("orderID") or (resp or {}).get("id")
            body = str(resp).lower()
            if sold <= 0 or any(k in body for k in ("not match", "unmatch", "no match")):
                print(f"{tag} FAK SELL UNFILLED (resp={resp})")
                return {"status": "UNFILLED", "response": resp, "filled_size": 0.0}
            print(f"{tag} FAK SOLD {sold:.4f} shares (≥ {sell_price}) → {oid}")
            return {"status": "PLACED", "order_id": oid, "response": resp, "filled_size": sold}
        except Exception as e:
            print(f"{tag} FAK SELL ERROR: {e}")
            return {"status": "FAILED", "error": str(e), "filled_size": 0.0}

    # ------------------------------------------------------------------
    def get_balance_usdc(self) -> Optional[float]:
        """Available USDC collateral on the CLOB (V2 exchange), in dollars.
        Returns None if it cannot be fetched."""
        if not self.ready or self._client is None:
            return None
        try:
            from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
            resp = self._client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
            raw = (resp or {}).get("balance")
            if raw is None:
                return None
            return int(raw) / 1_000_000.0   # 6-decimal micro-USDC → USDC
        except Exception:
            return None


def _filled_shares(resp: Dict) -> float:
    """Contracts/shares actually bought, from a CLOB order response.

    For a BUY, `takingAmount` is the outcome shares received (e.g. spending
    $1 at 11¢ → takingAmount ≈ 9.09). A killed/unmatched FAK reports 0. We read
    this rather than assuming the requested size so the hedge matches reality.
    """
    if not isinstance(resp, dict):
        return 0.0
    status = str(resp.get("status", "")).lower()
    if status in ("unmatched", "cancelled", "canceled"):
        return 0.0
    try:
        return float(resp.get("takingAmount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _sold_shares(resp: Dict) -> float:
    """Shares actually sold by a SELL order — the `makingAmount` (shares given).
    Mirror of `_filled_shares` (which reads `takingAmount` for a BUY)."""
    if not isinstance(resp, dict):
        return 0.0
    status = str(resp.get("status", "")).lower()
    if status in ("unmatched", "cancelled", "canceled"):
        return 0.0
    try:
        return float(resp.get("makingAmount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _clean(name: str) -> Optional[str]:
    val = os.getenv(name, "").strip()
    if not val or val.startswith("your_") or val.startswith("0xYOUR"):
        return None
    return val
