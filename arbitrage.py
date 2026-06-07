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
from kalshi_client import book_fillable         # in-memory WS order-book check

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
        # Defensive box hedging: if a box is still one-sided this many seconds
        # before the window's end, buy the missing opposite legs. Done EARLY
        # (default 150s, not the last minute) because the final ~60s of a 15m
        # market is often unfillable. Buys both missing quarters when it can
        # (full, risk-free box); if only one platform fills, that platform's set
        # is still locked (half box) — capping the disagreement loss at the $1
        # floor instead of $0.
        self.box_force_secs     = int(os.getenv("ARB_BOX_FORCE_COMPLETE_SECS", "150"))
        # Skip completing a leg whose price has already run past this — a
        # near-certain outcome leg isn't worth buying just to lock a set.
        self.box_hedge_max_leg  = float(os.getenv("ARB_BOX_HEDGE_MAX_LEG", "0.90"))
        # Defensive completion must not LOCK A LOSS. Owning all 4 quarters pays
        # exactly $2, so the completing pair (the two opposite quarters) must cost
        # ≤ this. > $1.00 means the box settles below cost. Default 1.00 = never
        # lock a loss (only complete defensively when it still nets a profit);
        # raise toward ~1.05 to allow break-even insurance against disagreement.
        self.box_force_max_cost = float(os.getenv("ARB_BOX_FORCE_MAX_COST", "1.00"))
        # Only hedge when the outcome is still in doubt (disagreement is likely).
        # If BOTH platforms' YES are decisively on the same side — past 0.5 by at
        # least this margin — they'll almost certainly settle the same, so keep
        # the profitable one-sided position instead of paying to hedge. 0 = always.
        self.box_hedge_margin = float(os.getenv("ARB_BOX_HEDGE_MARGIN", "0.15"))
        self._box_force_ts: dict = {}   # window key → last hedge attempt
        self._hedge_locked: dict = {}   # window key → {"poly":n,"kalshi":n,"credited":n}
        self._box_opens: dict = {}      # window key → count of OPEN entries (cap churn)
        self.slippage    = float(os.getenv("ARB_SLIPPAGE", "0.04"))       # price = ask + this
        # Kalshi leg as a one-tap market-style order: a marketable limit priced
        # at ask + kalshi_max_slip that fills now and cancels any remainder
        # (never rests → no naked leg). 0 = old marketable limit (can rest).
        self.kalshi_market   = os.getenv("ARB_KALSHI_MARKET", "1").strip().lower() \
                                 not in ("0", "false", "no", "off")
        self.kalshi_max_slip = float(os.getenv("ARB_KALSHI_MAX_SLIP", "0.10"))
        # If the Kalshi hedge under-fills after Poly is bought, SELL the unmatched
        # Poly back so we never hold a naked leg ("both or neither"). 1 = unwind
        # (default); 0 = keep the naked Poly and just flag it.
        self.unwind_naked = os.getenv("ARB_UNWIND_NAKED", "1").strip().lower() \
                              in ("1", "true", "yes", "on")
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

        # max_orders is PER-MARKET (per 15-minute window): cap the number of
        # COMPLETED pairs (both legs filled) in a single window. It resets
        # automatically when the window rolls over (the window key changes), so
        # the next market can trade again. Failed/killed attempts never count.
        # _completed_pairs is just a running session total for display.
        self._completed_pairs = 0

        # Pause state, surfaced to the monitor for a banner.
        self.paused: bool = False        # transient (e.g. out of balance) — auto-clears
        self.pause_reason: str = ""
        # Cached balances so we don't hit the APIs every tick (refreshed on a TTL
        # and immediately after each fill).
        self._bal_ttl = 8.0
        self._bal_ts = 0.0
        self._bal_poly_usdc: Optional[float] = None
        self._bal_kalshi_cents: Optional[int] = None

        # Rejection visibility — why a setup did NOT fire.
        self.last_reject: str = ""
        self.reject_counts: dict = {}
        self._reject_log_ts: dict = {}      # reason → last time logged (throttle)
        # Reasons that mean "would have been an arb but a guard blocked it".
        self._near_miss = {"avoid_band", "illiquid_poly", "illiquid_kalshi",
                           "stale", "near_expiry", "just_opened", "max_orders",
                           "box_full", "no_balance", "box_leg_costly", "box_agree",
                           "box_leg_tiny", "poly_min", "box_closing", "kalshi_thin",
                           "box_costly", "kalshi_unfilled"}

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
            key = self._key(poly, kalshi)
            box = self._box.get(key, {"PY_KN": 0, "PN_KY": 0})
            opp_dir = "PN_KY" if direction == "PY_KN" else "PY_KN"
            net_exposed = box[direction] - box[opp_dir]
            # net_exposed < 0 → this entry COMPLETES the box (reduces risk) and is
            # ALWAYS allowed. net_exposed >= 0 → it OPENS / extends one-sided
            # exposure, which is what we throttle to stop last-minutes churn.
            if net_exposed >= 0:
                if net_exposed >= self.box_max_open:
                    return self._reject("box_full", f"{direction} exposed {net_exposed}")
                # Once inside the completion/hedge window, only FINISH existing
                # boxes — don't open new one-sided exposure (it just churns
                # orders and drains balance near the close).
                secs = self._secs_to_close(poly, kalshi)
                if secs is not None and secs <= self.box_force_secs:
                    return self._reject("box_closing", f"{secs:.0f}s left — finishing only")
                # Cap the NUMBER of opens per window — bounds total orders and
                # the balance committed, even when the gap keeps flipping.
                if self._box_opens.get(key, 0) >= self.max_orders:
                    return self._reject("max_orders", f"{self.max_orders} box opens this window")
        elif self._entries(poly, kalshi) >= self.max_orders:
            # Per-window cap reached. Resets next window (key changes on rollover).
            return self._reject("max_orders", f"{self.max_orders}/market this window")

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
    def force_complete_open_boxes(self, pby: Dict, kby: Dict) -> None:
        """Near each window's close, complete any still-one-sided box by buying
        the missing opposite legs — so an un-matched position can't take the full
        disagreement loss. Skipped (HOLD) if the completing pair would cost more
        than ARB_BOX_FORCE_MAX_COST per contract (i.e. lock a loss).

        Call once per tick (box mode only). It reuses execute()'s completion
        path, so the same poly-first ordering, balance gate, and box accounting
        apply. Bypasses only the opportunistic edge/avoid-band gates — this is a
        defensive hedge, not a profit trade.
        """
        if not self.box_mode or self.box_force_secs <= 0:
            return
        for coin, poly in pby.items():
            kalshi = kby.get(coin)
            if not poly or not kalshi:
                continue
            key = self._key(poly, kalshi)
            box = self._box.get(key)
            if not box:
                continue
            exposed = box["PY_KN"] - box["PN_KY"]   # +ve = long PY_KN, -ve = long PN_KY
            if exposed == 0:
                continue

            secs_left = self._secs_to_close(poly, kalshi)
            if secs_left is None or secs_left > self.box_force_secs or secs_left < 3:
                continue
            # Only hedge if the result is still in doubt. When both platforms'
            # YES sit decisively on the SAME side of 0.5 (by box_hedge_margin),
            # they'll almost certainly agree → keep the profit, skip the hedge.
            # Split sides or either price near 0.5 → uncertain → hedge.
            if self.box_hedge_margin > 0:
                py = poly.get("yes_price")
                ky = kalshi.get("yes_mid")
                if py is not None and ky is not None:
                    m = self.box_hedge_margin
                    both_up   = py >= 0.5 + m and ky >= 0.5 + m
                    both_down = py <= 0.5 - m and ky <= 0.5 - m
                    if both_up or both_down:
                        self._reject("box_agree",
                                     f"both {'UP' if both_up else 'DOWN'} "
                                     f"(py {py:.2f}/ky {ky:.2f}) — keep profit")
                        continue

            # _hedge_box throttles internally (shared with the opportunistic
            # complete) so a partial fill can't spam orders.
            self._hedge_box(key, coin, poly, kalshi, exposed, secs_left, defensive=True)

    def _hedge_box(self, key, coin: str, poly: Dict, kalshi: Dict,
                   exposed: int, secs_left: float, defensive: bool = True) -> None:
        """Complete a one-sided box by buying the missing opposite quarters.
        Single path for BOTH completion types (shared `locked` tracking, so they
        can't double-buy):

          defensive=True  (near-expiry safety hedge): cap the disagreement loss.
              Skips a leg that's run past box_hedge_max_leg (don't overpay an
              already-decided side); a one-platform fill = half box ($1 floor).
          defensive=False (opportunistic, the gap reversed and the opposite pair
              is profitable): complete FULLY — buy even a pricey leg to lock the
              risk-free pair.

        Poly-first, with Kalshi never bought beyond the Poly secured (no naked
        Kalshi). A Poly leg too cheap to size at >=$1 is skipped (its $1 floor
        would overbuy — and that side is ~already won)."""
        # Throttle so a partial fill / repeated tick can't spam orders.
        now = time.time()
        if now - self._box_force_ts.get(key, 0) < 3.0:
            return
        self._box_force_ts[key] = now

        need   = abs(exposed)
        locked = self._hedge_locked.setdefault(key, {"poly": 0, "kalshi": 0, "credited": 0})
        # Only UNCREDITED purchases count toward the CURRENT exposure — legs
        # already credited to a finished box belong to a previous open/complete
        # cycle. (Without this, a 2nd box in the same window never completes:
        # locked.poly already == need from the first box, so poly_need = 0.)
        uncredited_poly   = locked["poly"]   - locked["credited"]
        uncredited_kalshi = locked["kalshi"] - locked["credited"]
        poly_need   = need - uncredited_poly
        kalshi_need = need - uncredited_kalshi
        if poly_need <= 0 and kalshi_need <= 0:
            return   # already fully hedged

        # The two missing quarters that complete each platform's $1 set.
        if exposed > 0:    # hold Poly YES + Kalshi NO → lock with Poly NO / Kalshi YES
            poly_leg = Leg("hedge", "poly", "no", poly.get("no_ask"),
                           token_id=poly.get("no_token_id", ""), fee=self.poly_fee)
            kalshi_leg = Leg("hedge", "kalshi", "yes", kalshi.get("yes_ask"),
                             ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
        else:              # hold Poly NO + Kalshi YES → lock with Poly YES / Kalshi NO
            poly_leg = Leg("hedge", "poly", "yes", poly.get("yes_ask"),
                           token_id=poly.get("yes_token_id", ""), fee=self.poly_fee)
            kbid = kalshi.get("yes_bid")
            kalshi_leg = Leg("hedge", "kalshi", "no",
                             round(1.0 - kbid, 4) if kbid is not None else None,
                             ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
        if poly_leg.ask is None or kalshi_leg.ask is None:
            return

        # NEVER LOCK A LOSS on the defensive hedge. The completing pair (both
        # opposite quarters) plus the open already paid must net ≤ $2; since the
        # open had edge (< $1), a completing pair ≤ box_force_max_cost keeps the
        # box profitable. If it costs more, the gap has moved against us — HOLD
        # the directional position (it's +EV when the platforms agree) instead of
        # buying a guaranteed loss. (Opportunistic completes already cleared the
        # edge gate, so this only bites the near-expiry defensive path.)
        if defensive:
            opp_cost = poly_leg.ask + kalshi_leg.ask
            if opp_cost > self.box_force_max_cost:
                self._reject("box_costly",
                             f"complete {poly_leg.side}{poly_leg.ask:.2f}+"
                             f"{kalshi_leg.side}{kalshi_leg.ask:.2f}=${opp_cost:.2f} "
                             f"> ${self.box_force_max_cost:.2f} — HOLD, don't lock a loss")
                return

        if not self.dry_run:
            self._refresh_balances()

        # POLY FIRST — ALWAYS. Kalshi is bought only AFTER Poly and never beyond
        # the Poly we've actually secured, so a failed/unfillable Poly completing
        # leg can NEVER leave a naked Kalshi position. (Mirrors execute().)
        placed = []
        gate_best = None        # live Kalshi ask from the gate below (reused at order time)

        def _place_hedge_leg(platform, leg, qty):
            qty = int(qty)
            if qty <= 0:
                return
            # Defensive hedge: don't overpay to complete an already-decided side.
            # Opportunistic complete (defensive=False): buy even a pricey leg —
            # the pair is profitable, so completing fully locks the edge.
            if defensive and leg.ask > self.box_hedge_max_leg:
                self._reject("box_leg_costly",
                             f"{platform} {leg.side} @ {leg.ask:.2f} > {self.box_hedge_max_leg:.2f}")
                return
            # A missing quarter so cheap that buying qty falls under Poly's $1 min
            # would overbuy (the floor inflates the size); and that leg being ~free
            # means the side we already hold is ~certain to win → no completion.
            if platform == "poly" and qty * leg.ask < POLY_MIN_USDC:
                self._reject("box_leg_tiny",
                             f"poly {leg.side} {qty}×{leg.ask:.2f}=${qty*leg.ask:.2f} "
                             f"< ${POLY_MIN_USDC:.0f} min — would overbuy; side already ~won")
                return
            if not self.dry_run and not self._hedge_leg_affordable(platform, leg, qty):
                return
            res, filled = self._place_leg(
                leg, qty, kalshi_book_ask=(gate_best if platform == "kalshi" else None))
            f = min(qty, int(math.floor(filled)))   # never lock more than asked
            if f > 0:
                locked[platform] += f
                self._bal_ts = 0.0
                placed.append((platform, leg, f, res))

        # WS-BOOK GATE on the completion too: don't buy the Poly completing leg
        # unless the Kalshi completing leg is fillable NOW — otherwise Poly fills
        # and Kalshi can't, leaving a naked Poly completion. Skip → hold instead.
        if kalshi_need > 0:
            gate_qty = min(poly_need, kalshi_need) if poly_need > 0 else kalshi_need
            ok, avail, best, src, kcap = self._kalshi_fillable_now(kalshi, kalshi_leg, gate_qty)
            if not ok:
                self._reject("kalshi_thin",
                             f"complete {kalshi_leg.side} need {gate_qty}≤{kcap}¢ — "
                             f"book[{src}] {avail} (best {best}¢) — holding, not completing")
                return
            gate_best = best   # reuse this ask when placing the Kalshi leg below

        # 1) Poly completing leg FIRST.
        if poly_need > 0:
            _place_hedge_leg("poly", poly_leg, poly_need)
        # 2) Kalshi only up to the Poly now secured — never get ahead of Poly, so
        #    an unfilled Poly leg means ZERO Kalshi bought (no naked hedge).
        if kalshi_need > 0:
            kqty = min(kalshi_need, locked["poly"] - locked["kalshi"])
            _place_hedge_leg("kalshi", kalshi_leg, kqty)

        # UNWIND: if the Kalshi completing leg under-filled, the completing Poly
        # leg is unmatched → sell it back so the completion can't strand a naked
        # Poly leg either (same guarantee as the opens path). Decrement locked so
        # the box accounting stays balanced.
        excess = locked["poly"] - locked["kalshi"]
        if excess > 0:
            sold = self._sell_naked_poly(coin, poly_leg, excess, context="complete: kalshi short — ")
            if sold > 0:
                locked["poly"] -= sold

        if not placed:
            return
        if self.paused:                 # a leg got placed → balances are usable
            self.paused, self.pause_reason = False, ""

        # Credit any NEW fully-locked pairs (both platforms) to the box tally so
        # `exposed` shrinks and settlement sees a completed opposite pair.
        full = min(locked["poly"], locked["kalshi"])
        new_full = full - locked["credited"]
        if new_full > 0:
            opp_dir = "PN_KY" if exposed > 0 else "PY_KN"
            self._box[key][opp_dir] += new_full
            locked["credited"] = full
            if self._settlement is not None:
                opp = self._completion_opp(poly, kalshi, exposed)
                if opp is not None:
                    self._settlement.record_entry(
                        poly, kalshi, opp, lead_qty=new_full, cover_qty=new_full,
                        trade_id=uuid.uuid4().hex[:6], coin=coin,
                        poly_status="PLACED", kalshi_status="PLACED")

        self._record_hedge(coin, need, locked, placed, secs_left)

    def _kalshi_fillable_now(self, kalshi: Dict, kalshi_leg: Leg, qty: int) -> tuple:
        """Can `qty` of the Kalshi leg fill RIGHT NOW at ≤ ask + slip?

        Prefers the in-memory WS order book (zero latency); falls back to a
        one-off REST fetch only on cold start / reconnect, and allows the trade
        only if neither is available (test mocks). Returns
        (ok, available_qty, best_ask_cents, source, cap_cents)."""
        kslip = self.kalshi_max_slip if self.kalshi_market else self.slippage
        kcap = max(1, min(99, int(round((kalshi_leg.ask + kslip) * 100))))
        book = kalshi.get("book")
        book_ts = kalshi.get("book_ts", 0)
        if book and (time.time() - book_ts) <= 30:
            ok, avail, best = book_fillable(book, kalshi_leg.side, qty, kcap)
            return ok, avail, best, "ws", kcap
        if hasattr(self._kalshi, "kalshi_fillable"):
            ok, avail, best = self._kalshi.kalshi_fillable(
                kalshi_leg.ticker, kalshi_leg.side, qty, kcap)
            return ok, avail, best, "rest", kcap
        return True, qty, None, "none", kcap

    def _hedge_leg_affordable(self, platform: str, leg: Leg, qty: int) -> bool:
        """True if the wallet can fund this single hedge leg (pauses + rejects if not)."""
        if platform == "poly":
            need_usd = max(POLY_MIN_USDC, qty * (leg.ask + self.slippage))
            if self._bal_poly_usdc is not None and self._bal_poly_usdc < need_usd:
                self.paused, self.pause_reason = True, f"poly ${self._bal_poly_usdc:.2f} < ${need_usd:.2f} (hedge)"
                self._reject("no_balance", self.pause_reason)
                return False
        else:
            # Reserve the worst-case spend: a market hedge can pay up to
            # ask + kalshi_max_slip; a limit pays at most ask + slippage.
            slip = self.kalshi_max_slip if self.kalshi_market else self.slippage
            pc = max(1, min(99, int(round((leg.ask + slip) * 100))))
            need_c = qty * pc + estimate_fee_cents(pc, qty)
            if self._bal_kalshi_cents is None or self._bal_kalshi_cents < need_c:
                self.paused, self.pause_reason = True, f"kalshi hedge needs ${need_c/100:.2f}"
                self._reject("no_balance", self.pause_reason)
                return False
        return True

    def _record_hedge(self, coin: str, need: int, locked: Dict,
                      placed: list, secs_left: float) -> None:
        full = min(locked["poly"], locked["kalshi"])
        kind = "FULL box (risk-free)" if full >= need else "HALF box ($1 floor — one side)"
        legs = "   ".join(f"{p}.{leg.side} ×{f} @ {leg.ask:.2f}" for p, leg, f, _ in placed)
        ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        line = (f"[HEDGE {coin}] {ts}  ({secs_left:.0f}s to close)  → {kind}\n"
                f"    bought: {legs}\n"
                f"    locked: poly {locked['poly']}/{need}  kalshi {locked['kalshi']}/{need}")
        self.log_lines.insert(0, f"[HEDGE {coin}] {kind}  "
                                 f"poly {locked['poly']}/{need} kalshi {locked['kalshi']}/{need}")
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass

    def _completion_opp(self, poly: Dict, kalshi: Dict, exposed: int) -> Optional["Opportunity"]:
        """Build the Opportunity for the direction that COMPLETES the box, given
        the current one-sided `exposed` count. execute()'s box logic then sizes
        it to the outstanding exposure and marks it a 'complete'."""
        if exposed > 0:
            # Long PY_KN → need PN_KY: Kalshi YES + Poly NO.
            yes_ask = kalshi.get("yes_ask")
            no_ask  = poly.get("no_ask")
            if yes_ask is None or no_ask is None:
                return None
            yes_leg = Leg("", "kalshi", "yes", yes_ask,
                          ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
            no_leg  = Leg("", "poly", "no", no_ask,
                          token_id=poly.get("no_token_id", ""), fee=self.poly_fee)
            direction = "PN_KY"
        else:
            # Long PN_KY → need PY_KN: Poly YES + Kalshi NO.
            yes_ask = poly.get("yes_ask")
            ybid    = kalshi.get("yes_bid")
            if yes_ask is None or ybid is None:
                return None
            yes_leg = Leg("", "poly", "yes", yes_ask,
                          token_id=poly.get("yes_token_id", ""), fee=self.poly_fee)
            no_leg  = Leg("", "kalshi", "no", round(1.0 - ybid, 4),
                          ticker=kalshi.get("ticker", ""), fee=self.kalshi_fee)
            direction = "PY_KN"
        lead, cover = self._assign_lead_cover(yes_leg, no_leg)
        gate_qty = abs(exposed)
        cost = self._pair_cost(yes_leg, no_leg, gate_qty)
        edge = round((gate_qty - cost) / gate_qty, 6) if gate_qty else 0.0
        return Opportunity(W=round(1.0 - edge, 6), edge=edge,
                           lead=lead, cover=cover, direction=direction)

    def _secs_to_close(self, poly: Dict, kalshi: Dict) -> Optional[float]:
        """Seconds until the EARLIER of the two windows closes (None if unknown)."""
        now = clock.now_utc()
        best = None
        for m, k in ((poly, "end_date"), (kalshi, "close_time")):
            t = m.get(k, "")
            if not t:
                return None
            try:
                dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
            except Exception:
                return None
            s = (dt - now).total_seconds()
            best = s if best is None else min(best, s)
        return best

    # ------------------------------------------------------------------
    def execute(self, opp: Opportunity, poly: Dict, kalshi: Dict) -> Dict:
        """Place PolyMarket leg first; place Kalshi only after Poly fills."""
        key = self._key(poly, kalshi)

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
                # Gap reversed → COMPLETE the box. Route through the unified hedge
                # path so it shares `locked` state with the near-expiry hedge
                # (no double-buy) and gets the same per-leg guards (no overbuy on
                # a cheap Poly leg). defensive=False → complete fully for profit.
                exposed = box["PY_KN"] - box["PN_KY"]
                secs = self._secs_to_close(poly, kalshi) or 9999
                self._hedge_box(key, coin, poly, kalshi, exposed, secs, defensive=False)
                return {"poly": {"status": "box-complete (see HEDGE log)"},
                        "kalshi": {"status": "box-complete"},
                        "filled": 0, "trade_id": trade_id}
            # Open new exposure, but never let it exceed the cap (not even by 1).
            headroom = self.box_max_open - (-net_opp)   # cap − current one-sided exposure
            if headroom < 1:
                self._reject("box_full", f"{opp.direction} at cap {self.box_max_open}")
                return {"poly": {"status": "SKIPPED (box at max_open)"},
                        "kalshi": {"status": "SKIPPED (box at max_open)"},
                        "filled": 0, "trade_id": trade_id}
            qty = min(base_qty, headroom)
            box_action = "open"
        else:
            qty = base_qty

        # Polymarket's $1 MINIMUM vs. ARB_BOX_MAX_OPEN. A Poly leg under $1 can't
        # be placed cleanly — its floor would overbuy the Poly side and leave the
        # Kalshi hedge mismatched (the −$0.93 naked-Poly loss). A leg priced p
        # therefore needs ≥ ceil($1/p) contracts (e.g. 7 at 15¢). If the size
        # allowed here (capped by ARB_BOX_MAX_OPEN) is below that, we DON'T
        # overbuy and we DON'T exceed the cap — we skip the open. Raise the cap
        # (or ARB_BET_USDC) to trade cheaper legs.
        poly_lim = min(0.99, poly_leg.ask + self.slippage)
        if poly_lim > 0 and qty * poly_lim < POLY_MIN_USDC:
            need = math.ceil(POLY_MIN_USDC / poly_lim)
            self._reject("poly_min",
                         f"poly {poly_leg.side} {qty}×{poly_leg.ask:.2f}="
                         f"${qty*poly_lim:.2f}<${POLY_MIN_USDC:.0f}; need ≥{need} ct "
                         f"(raise ARB_BOX_MAX_OPEN≥{need})")
            return {"poly": {"status": f"SKIPPED (poly leg <${POLY_MIN_USDC:.0f} min — need ≥{need} ct)"},
                    "kalshi": {"status": "SKIPPED (poly leg below minimum)"},
                    "filled": 0, "trade_id": trade_id}

        # BALANCE GATE (live only): verify BOTH platforms can fund their leg
        # BEFORE placing anything. The naked-leg loss happened when Poly filled
        # but Kalshi had no balance to hedge — so if either side is short we
        # place nothing and pause the bot.
        if not self.dry_run:
            ok, why = self._ensure_balances(poly_leg, kalshi_leg, qty)
            if not ok:
                self.paused = True
                self.pause_reason = why
                self._reject("no_balance", why)
                return {"poly": {"status": f"SKIPPED (paused — {why})"},
                        "kalshi": {"status": "SKIPPED (paused — insufficient balance)"},
                        "filled": 0, "trade_id": trade_id}
            if self.paused:                      # balances recovered → resume
                self.paused = False
                self.pause_reason = ""

        # KALSHI FEASIBILITY GATE — confirm the hedge can actually fill BEFORE we
        # commit Poly. Kalshi's 15m book often empties in the last ~2 min (and can
        # move past our price), so placing Poly first without this check is what
        # leaves a naked leg. Reads the live WS book (zero latency); proceeds only
        # if there's depth at an acceptable price. Fails CLOSED (no book → no order).
        ok, avail, best, src, kcap = self._kalshi_fillable_now(kalshi, kalshi_leg, qty)
        if not ok:
            self._reject("kalshi_thin",
                         f"{kalshi_leg.side} need {qty}≤{kcap}¢ — book[{src}] has "
                         f"{avail} (best ask {best}¢)")
            return {"poly": {"status": "SKIPPED (kalshi not fillable — no naked leg placed)"},
                    "kalshi": {"status": f"SKIPPED (book thin {avail}/{qty} @ ≤{kcap}¢ / best {best}¢)"},
                    "filled": 0, "trade_id": trade_id}

        # Count this placement attempt toward the per-window cap NOW (before
        # placing), so even a string of Kalshi failures can't churn out orders
        # every tick — capped at ARB_MAX_ORDERS attempts per window.
        if self.box_mode:
            self._box_opens[key] = self._box_opens.get(key, 0) + 1

        # POLY FIRST (your chosen order). Poly is the liquid leg: it fills, and —
        # crucially — it can be SOLD BACK reliably. Place Poly, then Kalshi sized
        # to the actual Poly fill. If Kalshi under-fills, UNWIND the unmatched
        # Poly (sell it) so we never hold a naked leg — true "both or neither".
        poly_res, poly_shares = self._place_leg(poly_leg, qty)
        poly_status = poly_res.get("status", "?")
        poly_filled = int(math.floor(poly_shares))
        if poly_filled < 1:
            return {"poly": poly_res,
                    "kalshi": {"status": "SKIPPED (poly unfilled — nothing to hedge)"},
                    "filled": 0, "trade_id": trade_id}

        # Kalshi sized to the REAL Poly fill (reuse the gate's ask, no REST re-check).
        kalshi_res, kfilled = self._place_leg(kalshi_leg, poly_filled, kalshi_book_ask=best)
        kalshi_status = kalshi_res.get("status", "?")

        # Account by what ACTUALLY matched, and UNWIND any Poly we couldn't hedge.
        matched    = min(poly_filled, kfilled)
        pair_done  = matched >= 1
        rec_qty    = matched if matched > 0 else qty
        naked_poly = poly_filled - matched
        if naked_poly > 0:
            self._sell_naked_poly(coin, poly_leg, naked_poly,
                                  context=f"open: kalshi {kfilled}/{poly_filled} — ")

        # Credit the box tally only with the matched pairs (both legs on).
        box_note = ""
        if self.box_mode and pair_done:
            box[opp.direction] += matched
            boxed   = min(box["PY_KN"], box["PN_KY"])
            exposed = abs(box["PY_KN"] - box["PN_KY"])
            box_note = (f"box [{box_action}]: boxed={boxed} (risk-free)  "
                        f"exposed={exposed} ({'PY_KN' if box['PY_KN']>box['PN_KY'] else 'PN_KY'})")

        self._record_entry(trade_id, coin, opp, rec_qty,
                           poly_res, kalshi_res, box_note)

        # Count this completed pair toward the PER-WINDOW cap (keyed by market;
        # resets next window). Also invalidate the balance cache so the next
        # check sees the drained funds. _completed_pairs is a session total.
        if pair_done:
            self._completed_pairs += 1
            self._orders_by_window[key] = self._orders_by_window.get(key, 0) + 1
            self._bal_ts = 0.0

        # Only the truly-matched pair (both legs on) goes to settlement P&L.
        if self._settlement is not None and pair_done:
            self._settlement.record_entry(
                poly, kalshi, opp, lead_qty=matched, cover_qty=matched,
                trade_id=trade_id, coin=coin,
                poly_status=poly_status, kalshi_status=kalshi_status,
            )
        return {"poly": poly_res, "kalshi": kalshi_res, "filled": matched,
                "trade_id": trade_id}

    def _sell_naked_poly(self, coin: str, poly_leg: Leg, naked: int,
                         context: str = "") -> int:
        """Sell `naked` unmatched Poly shares back so no naked directional leg
        remains ("both or neither"). Poly is liquid → reliably flattens; costs
        ~the Poly spread. Logs the outcome and RETURNS the shares actually sold
        (0 if ARB_UNWIND_NAKED=0 or the sell fails). Used by both the opens path
        and the box-completion path."""
        sold = 0
        if self.unwind_naked:
            try:
                res = self._poly.place_fok_sell(
                    token_id=poly_leg.token_id, shares=naked, min_price=0.01, label="unwind")
                sold = int(math.floor(float(res.get("filled_size") or 0)))
            except Exception:
                sold = 0
            flat = sold >= naked
            msg = (f"[UNWIND-POLY {coin}] {context}sold {sold}/{naked} naked Poly "
                   f"{poly_leg.side.upper()} back"
                   + ("  → FLAT ✓" if flat else f"  → STILL NAKED {naked - sold}!"))
        else:
            msg = (f"[NAKED-POLY {coin}] {context}{naked} Poly {poly_leg.side.upper()} "
                   f"UNHEDGED (ARB_UNWIND_NAKED=0 — not selling).")
        self.log_lines.insert(0, msg)
        self.log_lines = self.log_lines[:30]
        try:
            ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(f"!! {ts} {msg}\n\n")
        except OSError:
            pass
        return sold

    # ------------------------------------------------------------------
    def _refresh_balances(self, force: bool = False) -> None:
        """Fetch both platform balances, cached on a short TTL."""
        now = time.time()
        if not force and (now - self._bal_ts) < self._bal_ttl:
            return
        self._bal_ts = now
        try:
            self._bal_poly_usdc = self._poly.get_balance_usdc()
        except Exception:
            self._bal_poly_usdc = None
        try:
            self._bal_kalshi_cents = self._kalshi.get_balance_cents()
        except Exception:
            self._bal_kalshi_cents = None

    def _ensure_balances(self, poly_leg: Leg, kalshi_leg: Leg, qty: int) -> tuple:
        """(ok, reason). Both legs must be fundable before we place anything.

        Kalshi is the critical side: it's placed second, so if it can't pay,
        a filled Poly leg is left naked. We therefore REQUIRE a known, sufficient
        Kalshi balance. Poly is placed first and fails safely on its own, so an
        unknown Poly balance is allowed through.
        """
        self._refresh_balances()

        poly_price   = min(0.99, poly_leg.ask + self.slippage)
        poly_need    = max(POLY_MIN_USDC, qty * poly_price)
        # Reserve the WORST-CASE Kalshi spend — the market order's limit is
        # ask + kalshi_max_slip, not ask + slippage. Under-reserving here lets the
        # gate pass, Poly fill, then Kalshi reject for funds → naked Poly.
        kalshi_slip  = self.kalshi_max_slip if self.kalshi_market else self.slippage
        kalshi_pc    = max(1, min(99, int(round((kalshi_leg.ask + kalshi_slip) * 100))))
        kalshi_need  = qty * kalshi_pc + estimate_fee_cents(kalshi_pc, qty)   # cents

        if self._bal_kalshi_cents is None:
            return False, "kalshi balance unknown"
        if self._bal_kalshi_cents < kalshi_need:
            return False, (f"kalshi ${self._bal_kalshi_cents/100:.2f} < "
                           f"${kalshi_need/100:.2f} needed")
        if self._bal_poly_usdc is not None and self._bal_poly_usdc < poly_need:
            return False, f"poly ${self._bal_poly_usdc:.2f} < ${poly_need:.2f} needed"
        return True, ""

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
    def _place_leg(self, leg: Leg, qty: int, kalshi_book_ask: Optional[int] = None) -> tuple:
        """Place one leg; return (result_dict, filled).

        `kalshi_book_ask` (cents): the live ask the WS-book gate just read for the
        Kalshi leg. Passed straight to the order so it doesn't re-fetch via REST
        and second-guess a gate that already approved the trade.

        For the Poly leg, `filled` is the ACTUAL shares bought (FAK can partial-
        fill), read from the order's filled_size — NOT the requested qty — so the
        caller hedges to what really filled. For the Kalshi leg `filled` is the
        requested count (its marketable limit fills fully or rejects).

        Order price = live ask + ARB_SLIPPAGE (how aggressively we cross the
        book). Capped at 0.99 / 99¢.
        """
        max_price = min(0.99, leg.ask + self.slippage)
        if leg.platform == "poly":
            # Budget by the LIMIT price (ask+slippage), not the ask. Polymarket
            # orders are USDC-amount-based, so sizing at the ask under-fills when
            # the order fills at the limit (e.g. 4×$0.85=$3.40 buys only 3.95
            # shares at a $0.86 fill → floors to 3). Budgeting at the limit means
            # a limit-fill yields the full `qty` whole contracts; the FAK still
            # only pays the best price ≤ limit, so it costs no more when cheaper.
            usdc = max(POLY_MIN_USDC, round(qty * max_price, 2))
            res = self._poly.place_fok_buy(
                token_id=leg.token_id, usdc_amount=usdc,
                max_price=max_price, label=f"{leg.role}",
            )
            if res.get("status") in ("PLACED", "DRY-RUN"):
                filled = float(res.get("filled_size") or qty)
            else:
                filled = 0.0
            return res, filled
        else:
            if self.kalshi_market:
                # One-tap market-style fill: a marketable limit priced at
                # ask + max_slip. Crosses the book and fills NOW at the best
                # price ≤ that ceiling; any remainder is canceled (never left
                # resting → no naked leg). A move past the ceiling under-fills
                # (caught by naked handling) instead of chasing a runaway price.
                cap = min(0.99, leg.ask + self.kalshi_max_slip)
                res = self._kalshi.place_market_buy(
                    ticker=leg.ticker, side=leg.side, count=qty,
                    max_price_cents=int(round(cap * 100)), label=f"{leg.role}",
                    book_ask_cents=kalshi_book_ask,
                )
            else:
                res = self._kalshi.place_limit_buy(
                    ticker=leg.ticker, side=leg.side, count=qty,
                    price_cents=int(round(max_price * 100)), label=f"{leg.role}",
                )
            # ACTUAL fill — a resting/partial order returns 0/partial, not qty.
            if res.get("status") == "DRY-RUN":
                filled = qty
            else:
                filled = int(res.get("filled", 0))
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
