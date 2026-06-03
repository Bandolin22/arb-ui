"""
Arbitrage detection + paired execution for PolyMarket vs Kalshi BTC 15m markets.

Both are binary YES/NO on "BTC up over the window". The platform with the
LOWER YES price is the profit (lead) leg — we BUY YES there cheaply. The
platform with the HIGHER YES price is the hedge (cover) leg — we BUY NO there.
Holding one YES + one NO pays ~$1 whichever way BTC resolves (if the two
windows agree), so entering both for a combined cost < $1 is a (quasi) arb.

  e.g. Poly YES 81 / Kalshi YES 85  → lead = Poly YES,  cover = Kalshi NO
       Kalshi YES 81 / Poly YES 85  → lead = Kalshi YES, cover = Poly NO

Profit math follows arb_calculator.py:
    leg cost-weight  w(p,f) = p · (1 + f · (1 − p))      # price + fee per $1
    W = w(lead_yes) + w(cover_no)
    guaranteed profit per contract = 1 − W               # this is the "edge"
Fire only when (1 − W) ≥ ARB_EDGE.

Execution (sequential, never left one-sided):
    1. Place the LEAD leg (buy YES on the cheaper platform).
    2. If it fills, place the COVER leg (buy NO on the other) sized to the
       actual filled quantity. If the lead is killed/unfilled, place nothing.
    PolyMarket has a $1 minimum order, enforced on whichever leg is on Poly.

Safety: honours each order client's dry_run flag.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from dataclasses import dataclass
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import clock
from arb_calculator import TAKER_RATE          # 0.07 — reference fee model

ET = ZoneInfo("America/New_York")
POLY_MIN_USDC = 1.0   # PolyMarket minimum order notional


def _leg_weight(price: float, fee_rate: float) -> float:
    """Cost weight per $1 of payout (matches arb_calculator.calc_arb)."""
    return price * (1.0 + fee_rate * (1.0 - price))


@dataclass
class Leg:
    role: str              # "lead" | "cover"
    platform: str          # "poly" | "kalshi"
    side: str              # "yes" (lead) | "no" (cover)
    ask: float             # executable price 0–1
    token_id: str = ""     # poly
    ticker: str = ""       # kalshi


@dataclass
class Opportunity:
    W: float
    edge: float                       # 1 − W  (guaranteed profit per contract)
    lead: Leg = None
    cover: Leg = None


class ArbExecutor:
    def __init__(self, poly_orders, kalshi_orders, dry_run: bool = True,
                 settlement=None) -> None:
        self._poly   = poly_orders
        self._kalshi = kalshi_orders
        self.dry_run = dry_run
        self._settlement = settlement   # optional SettlementTracker

        # Read tunables at construction (AFTER load_dotenv) so .env is honoured.
        self.edge        = float(os.getenv("ARB_EDGE", "0.05"))           # min 1−W
        self.contracts   = int(os.getenv("ARB_CONTRACTS", "5"))           # hedge size (contracts)
        self.bet_usdc    = float(os.getenv("ARB_BET_USDC", "0"))          # if >0, size by $ instead
        self.slippage    = float(os.getenv("ARB_SLIPPAGE", "0.04"))       # price = ask + this
        self.poly_fee    = float(os.getenv("ARB_POLY_FEE", "0.0"))        # ~0 on Polymarket
        self.kalshi_fee  = float(os.getenv("ARB_KALSHI_FEE", str(TAKER_RATE)))
        self.max_orders  = int(os.getenv("ARB_MAX_ORDERS", "1"))          # per window
        self.avoid_min   = float(os.getenv("ARB_AVOID_MIN", "0.50"))      # high-fee band lo
        self.avoid_max   = float(os.getenv("ARB_AVOID_MAX", "0.75"))      # high-fee band hi
        self.near_expiry = int(os.getenv("ARB_NEAR_EXPIRY_SECS", "40"))
        self.min_age     = int(os.getenv("ARB_MIN_AGE_SECS", "40"))
        # Liquidity / freshness guards — never trade a thin or stale market.
        self.min_poly_vol   = float(os.getenv("ARB_MIN_POLY_VOLUME", "500"))    # USDC
        self.min_kalshi_vol = float(os.getenv("ARB_MIN_KALSHI_VOLUME", "100"))  # contracts
        self.max_staleness  = float(os.getenv("ARB_MAX_STALENESS", "15"))       # seconds

        self._orders_by_window: dict = {}   # window key → count of entries
        self.log_lines: List[str] = []

        # Rejection visibility — why a setup did NOT fire.
        self.last_reject: str = ""
        self.reject_counts: dict = {}
        self._reject_log_ts: dict = {}      # reason → last time logged (throttle)
        # Reasons that mean "would have been an arb but a guard blocked it".
        self._near_miss = {"avoid_band", "illiquid_poly", "illiquid_kalshi",
                           "stale", "near_expiry", "just_opened", "max_orders"}

    def _reject(self, reason: str, detail: str = "") -> None:
        self.last_reject = f"{reason}" + (f" ({detail})" if detail else "")
        self.reject_counts[reason] = self.reject_counts.get(reason, 0) + 1
        # Log near-misses (real edge blocked by a guard) to rejects.txt, throttled.
        if reason in self._near_miss:
            now = time.time()
            if now - self._reject_log_ts.get(reason, 0) >= 20:
                self._reject_log_ts[reason] = now
                ts = clock.now_utc().astimezone(ET).strftime("%H:%M:%S %p ET")
                try:
                    with open("arb_rejects.txt", "a", encoding="utf-8") as f:
                        f.write(f"[SKIP] {ts} | {self.last_reject}\n")
                except OSError:
                    pass
        return None

    # ------------------------------------------------------------------
    def evaluate(self, poly: Optional[Dict], kalshi: Optional[Dict]) -> Optional[Opportunity]:
        if not poly or not kalshi:
            return self._reject("no_market")

        # YES mids decide direction; asks are the executable entry prices.
        poly_yes_mid   = poly.get("yes_price")
        kalshi_yes_mid = kalshi.get("yes_mid")
        poly_yes_ask   = poly.get("yes_ask")
        poly_no_ask    = poly.get("no_ask")
        kalshi_yes_ask = kalshi.get("yes_ask")
        kalshi_yes_bid = kalshi.get("yes_bid")
        if None in (poly_yes_mid, kalshi_yes_mid, poly_yes_ask, poly_no_ask,
                    kalshi_yes_ask, kalshi_yes_bid):
            return self._reject("no_prices")
        kalshi_no_ask = round(1.0 - kalshi_yes_bid, 4)   # buy Kalshi NO ≈ 1 − yes_bid

        # Lead = lower YES price (buy YES); cover = higher YES (buy NO).
        if poly_yes_mid <= kalshi_yes_mid:
            lead = Leg("lead", "poly", "yes", poly_yes_ask,
                       token_id=poly.get("yes_token_id", ""))
            cover = Leg("cover", "kalshi", "no", kalshi_no_ask,
                        ticker=kalshi.get("ticker", ""))
            lead_fee, cover_fee = self.poly_fee, self.kalshi_fee
        else:
            lead = Leg("lead", "kalshi", "yes", kalshi_yes_ask,
                       ticker=kalshi.get("ticker", ""))
            cover = Leg("cover", "poly", "no", poly_no_ask,
                        token_id=poly.get("no_token_id", ""))
            lead_fee, cover_fee = self.kalshi_fee, self.poly_fee

        # Edge first (cheap) so guard rejections below are classified as
        # near-misses (a real arb blocked) vs ordinary no-edge ticks.
        W = round(_leg_weight(lead.ask, lead_fee) + _leg_weight(cover.ask, cover_fee), 6)
        edge = round(1.0 - W, 6)
        if edge < self.edge:
            return self._reject("sub_edge", f"{edge*100:.1f}¢ < {self.edge*100:.0f}¢")

        # ── From here it WOULD be an arb; report exactly which guard blocks it ──
        kalshi_leg = lead if lead.platform == "kalshi" else cover
        if self.avoid_min <= kalshi_leg.ask <= self.avoid_max:
            return self._reject("avoid_band", f"kalshi {kalshi_leg.ask*100:.0f}¢")

        poly_vol = poly.get("volume") or 0
        if poly_vol < self.min_poly_vol:
            return self._reject("illiquid_poly", f"${poly_vol:.0f} < ${self.min_poly_vol:.0f}")
        kalshi_vol = kalshi.get("volume") or 0
        if kalshi_vol < self.min_kalshi_vol:
            return self._reject("illiquid_kalshi", f"{kalshi_vol:.0f} < {self.min_kalshi_vol:.0f}")

        last = poly.get("last_update") or 0
        age = time.time() - last if last else 9999
        if age > self.max_staleness:
            return self._reject("stale", f"{age:.0f}s")

        if not self._timing_ok(poly, kalshi):
            return self._reject(self._timing_reason)
        if self._entries(poly, kalshi) >= self.max_orders:
            return self._reject("max_orders")

        self.last_reject = ""   # a real, enterable opportunity
        return Opportunity(W=W, edge=edge, lead=lead, cover=cover)

    # ------------------------------------------------------------------
    def execute(self, opp: Opportunity, poly: Dict, kalshi: Dict) -> Dict:
        """Sequential: place lead, then cover sized to the lead's fill."""
        key = self._key(poly, kalshi)
        self._orders_by_window[key] = self._orders_by_window.get(key, 0) + 1

        # Size: by USDC budget on the lead leg if ARB_BET_USDC set, else contracts.
        if self.bet_usdc > 0:
            qty = max(1, int(self.bet_usdc // opp.lead.ask))
        else:
            qty = self.contracts

        # 1) LEAD (buy YES on the cheaper platform)
        lead_res, filled = self._place_leg(opp.lead, qty)

        # 2) COVER (buy NO on the other), sized to the lead's actual fill
        cover_res = {"status": "SKIPPED (lead unfilled)"}
        cover_ok = False
        if filled > 0:
            cover_res, _ = self._place_leg(opp.cover, filled)
            cover_ok = cover_res.get("status") in ("PLACED", "DRY-RUN")

        res = {"lead": lead_res, "cover": cover_res, "filled": filled}
        self._record(opp, res)

        # Hand a fully-hedged pair to the settlement tracker for later P&L.
        if self._settlement is not None and filled > 0 and cover_ok:
            self._settlement.record_entry(poly, kalshi, opp,
                                          lead_qty=filled, cover_qty=filled)
        return res

    # ------------------------------------------------------------------
    def _place_leg(self, leg: Leg, qty: int) -> tuple:
        """Place one leg; return (result_dict, filled_qty).

        Order price = live ask + ARB_SLIPPAGE (how aggressively we cross the
        book). Capped at 0.99 / 99¢.
        """
        max_price = min(0.99, leg.ask + self.slippage)
        if leg.platform == "poly":
            usdc = max(POLY_MIN_USDC, round(qty * leg.ask, 2))
            res = self._poly.place_fok_buy(
                token_id=leg.token_id, usdc_amount=usdc,
                max_price=max_price, label=f"{leg.role}",
            )
            filled = qty if res.get("status") in ("PLACED", "DRY-RUN") else 0
            return res, filled
        else:
            res = self._kalshi.place_limit_buy(
                ticker=leg.ticker, side=leg.side, count=qty,
                price_cents=int(round(max_price * 100)), label=f"{leg.role}",
            )
            filled = qty if res.get("status") in ("PLACED", "DRY-RUN") else 0
            return res, filled

    # ------------------------------------------------------------------
    def _timing_ok(self, poly: Dict, kalshi: Dict) -> bool:
        self._timing_reason = "timing"
        now = clock.now_utc()
        for m, key in ((poly, "end_date"), (kalshi, "close_time")):
            t = m.get(key, "")
            if not t:
                return False
            try:
                dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
            except Exception:
                return False
            secs_left = (dt - now).total_seconds()
            if secs_left < self.near_expiry:
                self._timing_reason = "near_expiry"
                return False
            if secs_left > (900 - self.min_age):
                self._timing_reason = "just_opened"
                return False
        return True

    def _key(self, poly: Dict, kalshi: Dict):
        return (poly.get("id"), kalshi.get("ticker"))

    def _entries(self, poly: Dict, kalshi: Dict) -> int:
        return self._orders_by_window.get(self._key(poly, kalshi), 0)

    def _record(self, opp: Opportunity, res: Dict) -> None:
        ts = clock.now_utc().astimezone(ET).strftime("%H:%M:%S %p ET")
        qty = res.get("filled") or self.contracts
        line = (f"[ARB] {ts} | lead={opp.lead.platform}.{opp.lead.side}@{opp.lead.ask:.2f} "
                f"cover={opp.cover.platform}.{opp.cover.side}@{opp.cover.ask:.2f} | "
                f"W={opp.W:.3f} edge={opp.edge*100:+.1f}¢/ct x{qty} | "
                f"lead={res['lead'].get('status')} cover={res['cover'].get('status')}")
        self.log_lines.insert(0, line)
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
