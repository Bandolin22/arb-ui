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

import math
import os
import time
import uuid
from datetime import datetime
from dataclasses import dataclass
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import clock
from arb_calculator import TAKER_RATE          # 0.07 — reference fee model
from kalshi_orders import estimate_fee_cents

ET = ZoneInfo("America/New_York")
POLY_MIN_USDC = 1.0   # PolyMarket minimum order notional


@dataclass
class Leg:
    role: str              # "lead" | "cover"
    platform: str          # "poly" | "kalshi"
    side: str              # "yes" | "no"
    ask: float             # executable price 0–1
    token_id: str = ""     # poly
    ticker: str = ""       # kalshi
    fee: float = 0.0       # fee rate used in the edge math


@dataclass
class Opportunity:
    W: float
    edge: float                       # 1 − W  (guaranteed profit per contract)
    lead: Leg = None
    cover: Leg = None
    direction: str = ""               # "PY_KN" (PolyYES+KalshiNO) | "PN_KY"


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
        # Which leg is the "lead": auto/higher = larger ask, lower = smaller ask,
        # both/symmetric = no hierarchy (equal +EV legs), poly/kalshi = force one,
        # box = two-sided lock (enter both directions over time → risk-free).
        self.lead_mode   = os.getenv("ARB_LEAD", "auto").strip().lower()
        self.symmetric   = self.lead_mode in ("both", "symmetric")
        self.box_mode    = self.lead_mode == "box"
        # Max one-sided contracts to hold open before requiring the box to be
        # completed (caps directional risk while waiting for the gap to reverse).
        self.box_max_open = int(os.getenv("ARB_BOX_MAX_OPEN", str(self.contracts)))
        self._box: dict = {}   # window key → {"PY_KN": contracts, "PN_KY": contracts}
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
                           "stale", "near_expiry", "just_opened", "max_orders",
                           "box_full"}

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

        # Direction is fixed by price: BUY YES on the lower-YES platform, BUY NO
        # on the higher-YES platform. (Which leg is lead vs cover is decided
        # later by ARB_LEAD — it only affects sizing/labeling, not the trade.)
        if poly_yes_mid <= kalshi_yes_mid:
            direction = "PY_KN"   # Poly YES + Kalshi NO
            yes_leg = Leg("", "poly", "yes", poly_yes_ask,
                          token_id=poly.get("yes_token_id", ""), fee=self.poly_fee)
            no_leg  = Leg("", "kalshi", "no", kalshi_no_ask,
                          ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
        else:
            direction = "PN_KY"   # Poly NO + Kalshi YES
            yes_leg = Leg("", "kalshi", "yes", kalshi_yes_ask,
                          ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
            no_leg  = Leg("", "poly", "no", poly_no_ask,
                          token_id=poly.get("no_token_id", ""), fee=self.poly_fee)

        # Edge first (independent of lead/cover labels). Use the ACTUAL cost
        # — Kalshi rounds its fee UP to whole cents — at the size we'd trade, so
        # the gate, the displayed cost, and realized P&L all agree.
        gate_qty = self._gate_qty(yes_leg, no_leg)
        cost = self._pair_cost(yes_leg, no_leg, gate_qty)
        edge = round((gate_qty - cost) / gate_qty, 6)   # net guaranteed profit / contract
        W = round(1.0 - edge, 6)
        if edge < self.edge:
            return self._reject("sub_edge", f"{edge*100:.1f}¢ < {self.edge*100:.0f}¢")

        # ── From here it WOULD be an arb; report exactly which guard blocks it ──
        # Avoid the high-fee price band on EITHER leg's executable price.
        for leg in (yes_leg, no_leg):
            if self.avoid_min <= leg.ask <= self.avoid_max:
                return self._reject("avoid_band", f"{leg.platform} {leg.ask*100:.0f}¢")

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

        if self.box_mode:
            # Box mode: exposure is capped by ARB_BOX_MAX_OPEN (not max_orders,
            # which would block the 2nd-direction entry that completes a box).
            # If this direction only EXTENDS one-sided exposure and we're at the
            # cap, wait for the gap to reverse instead of piling on risk.
            box = self._box.get(self._key(poly, kalshi), {"PY_KN": 0, "PN_KY": 0})
            opp_dir = "PN_KY" if direction == "PY_KN" else "PY_KN"
            net_exposed = box[direction] - box[opp_dir]
            if net_exposed >= self.box_max_open:
                return self._reject("box_full", f"{direction} exposed {net_exposed}")
        elif self._entries(poly, kalshi) >= self.max_orders:
            return self._reject("max_orders")

        lead, cover = self._assign_lead_cover(yes_leg, no_leg)
        self.last_reject = ""   # a real, enterable opportunity
        return Opportunity(W=W, edge=edge, lead=lead, cover=cover, direction=direction)

    def _assign_lead_cover(self, yes_leg: Leg, no_leg: Leg):
        """Pick lead/cover per ARB_LEAD. Cover is always the sizing anchor.

          higher / auto    : lead = higher-ask leg → cover = cheaper leg, so the
                             $1 anchor is on the cheaper side and BOTH legs clear $1.
          lower            : lead = lower-ask leg  → cover = pricier leg; the cheap
                             lead leg can fall below $1 (Poly's $1-min then bumps it).
          both / symmetric : no lead/cover hierarchy — equal contracts on both legs,
                             sized off the cheaper leg so BOTH clear $1. Each leg is
                             an equal, individually +EV position (same hedge trade).
          poly / kalshi    : force that platform to be the lead.
        """
        m = self.lead_mode
        if m == "poly":
            lead, cover = (yes_leg, no_leg) if yes_leg.platform == "poly" else (no_leg, yes_leg)
        elif m == "kalshi":
            lead, cover = (yes_leg, no_leg) if yes_leg.platform == "kalshi" else (no_leg, yes_leg)
        elif m == "lower":
            lead, cover = (yes_leg, no_leg) if yes_leg.ask <= no_leg.ask else (no_leg, yes_leg)
        else:  # "auto" / "higher" / "both" / "symmetric": anchor the cheaper leg
            lead, cover = (yes_leg, no_leg) if yes_leg.ask >= no_leg.ask else (no_leg, yes_leg)
        lead.role, cover.role = "lead", "cover"
        return lead, cover

    # ------------------------------------------------------------------
    def execute(self, opp: Opportunity, poly: Dict, kalshi: Dict) -> Dict:
        """Place PolyMarket leg first; place Kalshi only after Poly fills."""
        key = self._key(poly, kalshi)
        self._orders_by_window[key] = self._orders_by_window.get(key, 0) + 1

        trade_id = uuid.uuid4().hex[:6]
        coin = (poly.get("coin") or kalshi.get("coin") or "?").upper()

        # SAFETY: fire the PolyMarket leg FIRST. PolyMarket's thin book is the
        # leg that can fail (FOK killed); Kalshi is reliable. Placing Kalshi
        # only AFTER Poly confirms a fill means a Poly failure leaves NO
        # position — never a naked Kalshi leg (which cost the last $10).
        poly_leg   = opp.lead if opp.lead.platform == "poly" else opp.cover
        kalshi_leg = opp.cover if opp.lead.platform == "poly" else opp.lead

        # Sizing.
        base_qty = self._base_qty(opp)
        box_action = ""
        if self.box_mode:
            box = self._box.setdefault(key, {"PY_KN": 0, "PN_KY": 0})
            opp_dir = "PN_KY" if opp.direction == "PY_KN" else "PY_KN"
            net_opp = box[opp_dir] - box[opp.direction]   # outstanding opposite exposure
            if net_opp > 0:
                # Gap reversed → COMPLETE the box: match the outstanding opposite
                # side exactly so the pair nets to a guaranteed $2 payout.
                qty = net_opp
                box_action = "complete"
            else:
                # Open new exposure, but never let a single open exceed the cap.
                headroom = self.box_max_open - (-net_opp)   # cap − current one-sided exposure
                qty = max(1, min(base_qty, headroom))
                box_action = "open"
        else:
            qty = base_qty

        # 1) PolyMarket FIRST (FOK — fills fully or not at all)
        poly_res, poly_filled = self._place_leg(poly_leg, qty)
        poly_status = poly_res.get("status", "?")

        # 2) Kalshi ONLY if Poly actually filled, sized to the Poly fill
        if poly_filled > 0:
            kalshi_res, _ = self._place_leg(kalshi_leg, poly_filled)
            kalshi_ok = kalshi_res.get("status") in ("PLACED", "DRY-RUN")
        else:
            kalshi_res = {"status": "SKIPPED (poly unfilled — no naked position)"}
            kalshi_ok = False
        kalshi_status = kalshi_res.get("status", "?")

        # Update the box tally only when the pair actually went on (both legs).
        box_note = ""
        if self.box_mode and poly_filled > 0 and kalshi_ok:
            box[opp.direction] += poly_filled
            boxed   = min(box["PY_KN"], box["PN_KY"])
            exposed = abs(box["PY_KN"] - box["PN_KY"])
            box_note = (f"box [{box_action}]: boxed={boxed} (risk-free)  "
                        f"exposed={exposed} ({'PY_KN' if box['PY_KN']>box['PN_KY'] else 'PN_KY'})")

        self._record_entry(trade_id, coin, opp, qty,
                           poly_res, kalshi_res, box_note)

        # Only a fully-hedged pair (both legs on) goes to settlement P&L.
        if self._settlement is not None and poly_filled > 0 and kalshi_ok:
            self._settlement.record_entry(
                poly, kalshi, opp, lead_qty=poly_filled, cover_qty=poly_filled,
                trade_id=trade_id, coin=coin,
                poly_status=poly_status, kalshi_status=kalshi_status,
            )
        return {"poly": poly_res, "kalshi": kalshi_res, "filled": poly_filled,
                "trade_id": trade_id}

    def _base_qty(self, opp: Opportunity) -> int:
        """Default contract count: from the USDC budget on the (cheaper) cover
        leg if ARB_BET_USDC is set, else the fixed ARB_CONTRACTS."""
        if self.bet_usdc > 0:
            return max(1, math.ceil(self.bet_usdc / opp.cover.ask))
        return self.contracts

    def _gate_qty(self, yes_leg: Leg, no_leg: Leg) -> int:
        """Representative size for the (size-dependent, rounded-up) Kalshi fee
        used in the edge gate — anchored on the cheaper leg, like real sizing."""
        if self.bet_usdc > 0:
            return max(1, math.ceil(self.bet_usdc / min(yes_leg.ask, no_leg.ask)))
        return self.contracts

    def _pair_cost(self, yes_leg: Leg, no_leg: Leg, qty: int) -> float:
        """Total cost to enter `qty` of both legs: ask price on each + Kalshi's
        ACTUAL fee (rounded up to whole cents). Single source of truth for cost,
        used by the edge gate, the trade log, and settlement P&L."""
        kalshi_ask = yes_leg.ask if yes_leg.platform == "kalshi" else no_leg.ask
        fee = estimate_fee_cents(int(round(kalshi_ask * 100)), qty) / 100.0
        return round(qty * yes_leg.ask + qty * no_leg.ask + fee, 4)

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

    def _record_entry(self, trade_id: str, coin: str, opp: Opportunity,
                      qty: int, poly_res: Dict, kalshi_res: Dict,
                      box_note: str = "") -> None:
        ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        # Same cost basis as the gate and settlement (ask + Kalshi's rounded-up
        # fee). The net edge is derived from THIS cost so it matches P&L exactly.
        cost = self._pair_cost(opp.lead, opp.cover, qty)
        net_edge = (qty - cost) / qty   # guaranteed profit per contract, ¢

        poly_status   = poly_res.get("status", "?")
        kalshi_status = kalshi_res.get("status", "?")

        def mark(s): return "✓" if s in ("PLACED", "DRY-RUN") else "✗"

        def detail(res):
            # Append the actual error/response so a failure is diagnosable.
            err = res.get("error") or res.get("response")
            return f"  — {str(err)[:200]}" if err else ""

        # Symmetric mode labels both legs equally ("leg") instead of lead/cover.
        l_lbl, c_lbl = ("leg ", "leg ") if self.symmetric else ("lead ", "cover")
        line = (
            f"[ENTRY #{trade_id}] {ts} | {coin} | qty={qty}"
            f"{'  (symmetric — both legs +EV)' if self.symmetric else ''}\n"
            f"    {l_lbl} = {opp.lead.platform}.{opp.lead.side} @ {opp.lead.ask:.2f}"
            f"   {c_lbl} = {opp.cover.platform}.{opp.cover.side} @ {opp.cover.ask:.2f}"
            f"   (net edge={net_edge*100:+.1f}¢/ct after fees)\n"
            f"    poly:   {mark(poly_status)} {poly_status}{detail(poly_res)}\n"
            f"    kalshi: {mark(kalshi_status)} {kalshi_status}{detail(kalshi_res)}\n"
            f"    cost ≈ ${cost:.2f}  →  payout $1.00/ct if both windows agree"
            + (f"\n    {box_note}" if box_note else "")
        )
        self.log_lines.insert(0, f"[ENTRY #{trade_id}] {coin} q{qty} "
                                 f"poly={mark(poly_status)} kalshi={mark(kalshi_status)} "
                                 f"cost≈${cost:.2f}"
                                 + (f"  | {box_note}" if box_note else ""))
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass
