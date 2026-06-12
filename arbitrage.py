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
import threading
import time
import uuid
from datetime import datetime
from dataclasses import dataclass
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests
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


_BINANCE = "https://api.binance.com/api/v3/klines"
_BINANCE_SYM = {"btc": "BTCUSDT", "eth": "ETHUSDT", "xrp": "XRPUSDT", "sol": "SOLUSDT",
                "doge": "DOGEUSDT", "bnb": "BNBUSDT"}   # hype: not on Binance
_spot_session = requests.Session()


def _binance_spot(coin: str, ts: int):
    """Spot price (~OPEN of the 1m candle covering unix `ts`) for `coin`, or None.
    Used as a PROXY for Polymarket's Chainlink reference at the window open
    (Poly doesn't publish its number). Fails soft → None."""
    sym = _BINANCE_SYM.get((coin or "").lower())
    if not sym or not ts:
        return None
    start_ms = (int(ts) // 60) * 60 * 1000
    try:
        r = _spot_session.get(_BINANCE, params={"symbol": sym, "interval": "1m",
                                                "startTime": start_ms, "limit": 1}, timeout=5)
        if r.status_code == 200:
            k = r.json()
            if k:
                return float(k[0][1])
    except Exception:
        return None
    return None


# Pyth oracle price feed IDs (USD). Pyth is a free, real-time, multi-source
# aggregate (same family as Chainlink) with second-precision HISTORICAL data —
# verified to match Polymarket's reference within ~$2 at the window open.
_PYTH_ID = {
    "btc":  "e62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
    "eth":  "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace",
    "sol":  "ef0d8b6fda2ceba41da15d4095d1da392a0d2f8ed0c6c7bc0f4cfac8c280b56d",
    "xrp":  "ec5d399846a9209f3fe5881d70aae9268c94339ff9817e8d18ff19fa05eea1c8",
    "doge": "dcef50dd0a4cd2dcc17e45df1676dcb336a11a61c69df7a0299b0150c672d25c",
    "bnb":  "2f95862b045670cd22bee3114c39763a4a08beeb663b145d283c31d7d1101c4f",
}


def _pyth_spot(coin: str, ts: int):
    """Pyth oracle price for `coin` AT unix second `ts` (free benchmarks API) — the
    closest free match to Polymarket's Chainlink reference. Second precision (which
    matters: the price can move tens of $ within a minute). None if unavailable."""
    fid = _PYTH_ID.get((coin or "").lower())
    if not fid or not ts:
        return None
    try:
        r = _spot_session.get(f"https://benchmarks.pyth.network/v1/updates/price/{int(ts)}",
                              params={"ids": fid}, timeout=6)
        if r.status_code == 200:
            parsed = r.json().get("parsed") or []
            if parsed:
                pr = parsed[0]["price"]
                return int(pr["price"]) * (10 ** int(pr["expo"]))
    except Exception:
        return None
    return None


_COINBASE_SYM = {"btc": "BTC-USD", "eth": "ETH-USD", "sol": "SOL-USD",
                 "doge": "DOGE-USD", "xrp": "XRP-USD"}   # bnb/hype: not on Coinbase


def _coinbase_spot(coin: str, ts: int):
    """Coinbase price (~OPEN of the 1m candle covering unix `ts`) for `coin`, or
    None. Real-time and the closest free match to Polymarket's reference (Coinbase
    is a major Chainlink source). Fails soft → None."""
    sym = _COINBASE_SYM.get((coin or "").lower())
    if not sym or not ts:
        return None
    start = (int(ts) // 60) * 60          # align to the window-open minute
    try:
        r = _spot_session.get(f"https://api.exchange.coinbase.com/products/{sym}/candles",
                              params={"granularity": 60, "start": start, "end": start + 60},
                              timeout=6)
        if r.status_code == 200:
            c = r.json()                  # [[time, low, high, OPEN, close, vol], ...] NEWEST-first
            if c:
                # The range can return BOTH the `start` and `start+60` buckets, with
                # the newer one first — so DON'T take c[0] (that's a minute late).
                # Pick the bucket whose time == start (the window open); else the
                # oldest returned (which, newest-first, is the start bucket).
                for cd in c:
                    if int(cd[0]) == start:
                        return float(cd[3])      # open of the window-open minute
                return float(c[-1][3])
    except Exception:
        return None
    return None


def _poly_fill_price(res: Dict):
    """Average Poly fill price ($) from the order response = USDC spent / shares
    received (makingAmount / takingAmount). None if not filled."""
    resp = (res or {}).get("response") or {}
    try:
        making = float(resp.get("makingAmount") or 0)   # USDC given
        taking = float(resp.get("takingAmount") or 0)   # shares received
        return (making / taking) if taking else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _kalshi_fill_price(res: Dict):
    """Average Kalshi fill price ($) from the order response = total fill cost /
    contracts filled (taker_fill_cost_dollars [+maker] / fill_count_fp). None if
    not filled. Works for BUY or SELL (it's the notional value transacted ÷ count).
    Read straight from the create response — no extra API call."""
    order = ((res or {}).get("response") or {}).get("order") or {}
    try:
        cost = float(order.get("taker_fill_cost_dollars") or 0) \
             + float(order.get("maker_fill_cost_dollars") or 0)
        cnt  = float(order.get("fill_count_fp") or 0)
        return (cost / cnt) if cnt else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _poly_sell_price(res: Dict):
    """Average Poly SELL price ($) = USDC received / shares given
    (takingAmount / makingAmount — the mirror of a BUY). None if not filled."""
    resp = (res or {}).get("response") or {}
    try:
        making = float(resp.get("makingAmount") or 0)   # shares given
        taking = float(resp.get("takingAmount") or 0)   # USDC received
        return (taking / making) if making else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _kalshi_fee_dollars(res: Dict):
    """Taker fee ($) charged on a Kalshi order, from its response (0 if absent)."""
    order = ((res or {}).get("response") or {}).get("order") or {}
    try:
        return float(order.get("taker_fees_dollars") or 0)
    except (TypeError, ValueError):
        return 0.0


class ArbExecutor:
    def __init__(self, poly_orders, kalshi_orders, dry_run: bool = True,
                 settlement=None) -> None:
        self._poly   = poly_orders
        self._kalshi = kalshi_orders
        self.dry_run = dry_run
        self._settlement = settlement   # optional SettlementTracker

        # Read tunables at construction (AFTER load_dotenv) so .env is honoured.
        self.edge        = float(os.getenv("ARB_EDGE", "0.05"))           # min 1−W
        # Dynamic edge: demand a BIGGER edge as the Poly/Kalshi START-price gap
        # widens (wider gap = more disagreement risk → require more margin to
        # compensate; wider gaps also tend to offer bigger edges). The required
        # edge = base + EDGE_GAP_K × gap$, capped at ARB_EDGE_MAX (clamped ≥ base).
        # EDGE_GAP_K=0 → fixed threshold (unchanged behaviour).
        self.edge_gap_k  = float(os.getenv("ARB_EDGE_GAP_K", "0"))
        self.edge_max    = max(self.edge, float(os.getenv("ARB_EDGE_MAX", "0.15")))
        # Fat-edge cap: REJECT entries whose edge EXCEEDS this (0 = off). An edge
        # far past the venues' normal spread is not free money — it's the market
        # pricing in settlement disagreement (the venues resolve on different
        # references, and a wide cross-venue gap is the split signal itself).
        # Log data: realized P&L inverts above ~8¢ (8–12¢ → −1.1¢/ct, ≥12¢ →
        # −5.7¢/ct; the fattest edges were all disagreements).
        self.edge_cap    = float(os.getenv("ARB_EDGE_CAP", "0.10"))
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
        # Guards _box mutations: the maker watcher credits pairs from its own
        # thread while the main loop reads/writes the same tallies.
        self._box_lock = threading.Lock()
        # Live-BTC-position box scaler: a split is only possible if the close lands
        # in the [Poly_start, Kalshi_start] band. Once live BTC (Pyth, real-time)
        # has moved DECISIVELY outside that band (by ≥ SAFE_MARGIN $) and we're in
        # the final SAFE_SECS, the disagreement risk for this window is ~0 → raise
        # the one-sided cap to MAX_OPEN_SAFE so we can pile on safely. (The static
        # start-gap barely predicts splits; the live position does — verified.)
        # MARGIN is now vol-aware: the value is the required $ distance AT 60s
        # to close, scaled by √(secs_left/60) — BTC drift grows with √time, so a
        # fixed margin that's safe at 60s is noise at 240s (the Jun-10 10:27
        # boost at "$37 outside, 161s left" reversed and split for −$21).
        # e.g. 120 → $120 needed at 60s, $197 at 160s, $254 at 270s.
        self.box_safe_margin   = float(os.getenv("ARB_BOX_SAFE_MARGIN", "0"))   # 0 = off
        self.box_safe_secs     = float(os.getenv("ARB_BOX_SAFE_SECS", "300"))
        self.box_max_open_safe = int(os.getenv("ARB_BOX_MAX_OPEN_SAFE", str(self.box_max_open)))
        # Second, independent confirmation before boosting: BOTH venues' YES must
        # already price the outcome BTC's position implies (≥ this on the matching
        # side). BTC outside the band but prices near 0.5 = the market doesn't
        # believe the move will hold → don't boost. 0 = skip this check.
        self.box_safe_yes      = float(os.getenv("ARB_BOX_SAFE_YES", "0.80"))
        self._live_px: dict = {}        # coin → (price, fetched_ts) — short-TTL cache
        self._safe_logged: set = set()  # window keys already logged as "safe boost"
        # Panic-sell: in the final PANIC_SELL_SECS, if the two platforms' YES prices
        # have diverged ≥ PANIC_SELL_DIFF in the direction that makes THIS box LOSE
        # (an unfavorable split → $0), EXIT by selling both legs to recover value
        # instead of riding to $0. DIRECTION-AWARE: a divergence the other way means
        # a FAVORABLE split ($2) → hold. 0 = off. (e.g. 0.30 = a 30¢ adverse gap.)
        self.panic_sell_diff = float(os.getenv("ARB_PANIC_SELL_DIFF", "0"))
        self.panic_sell_secs = float(os.getenv("ARB_PANIC_SELL_SECS", "60"))
        # Daily circuit breaker. Split-heavy days are autocorrelated — flat,
        # choppy BTC stays flat and choppy (Jun 9 took 8 disagreement losses;
        # halting after the 2nd would have saved ~75% of −$44). After either
        # trigger, HALT new entries for the rest of the ET day (existing
        # positions still hedge/panic-sell/settle normally). 0 = off.
        self.day_max_disagree = int(os.getenv("ARB_DAY_MAX_DISAGREE", "2"))
        self.day_max_loss     = float(os.getenv("ARB_DAY_MAX_LOSS", "0"))   # $/day
        self.halted: bool = False        # day-scoped (unlike `paused`, which
        self.halt_reason: str = ""       # auto-clears every window)
        self._day_et: str = ""
        self._day_pnl: float = 0.0
        self._day_disagree: int = 0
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
        # Gap-reversal EXIT: when the opposite pair turns profitable, SELL the
        # held pair instead of BUYING the completing one. Locks (nearly) the
        # same profit but RETURNS the capital now instead of parking ~$2/box to
        # settlement — balance is the binding constraint (175 no_balance skips
        # in 2 days). Attempted only while > box_force_secs remain, so a partial
        # sell can still be defensively boxed later; falls back to buy-complete
        # whenever the sell estimate is worse by more than EXIT_GIVEUP $/ct or
        # the Poly leg won't sell. 0 = off (always buy-complete, old behavior).
        self.box_exit_sell   = os.getenv("ARB_BOX_EXIT_SELL", "0").strip().lower() \
                                 in ("1", "true", "yes", "on")
        self.box_exit_giveup = float(os.getenv("ARB_BOX_EXIT_GIVEUP", "0.02"))
        self._box_force_ts: dict = {}   # window key → last hedge attempt
        self._hedge_locked: dict = {}   # window key → {"poly":n,"kalshi":n,"credited":n}
        self._box_opens: dict = {}      # window key → count of OPEN entries (cap churn)
        # How the two legs are placed:
        #   parallel     = fire both at once (default; most reliable at buying both)
        #   kalshi_first = buy Kalshi, then Poly only if Kalshi filled
        #   poly_first   = buy Poly, then Kalshi only if Poly filled
        self.order_mode  = os.getenv("ARB_ORDER_MODE", "parallel").strip().lower()
        if self.order_mode not in ("parallel", "kalshi_first", "poly_first"):
            self.order_mode = "parallel"
        self.slippage    = float(os.getenv("ARB_SLIPPAGE", "0.06"))       # price = ask + this
        # Kalshi leg as a one-tap market-style order: a marketable limit priced
        # at ask + kalshi_max_slip that fills now and cancels any remainder
        # (never rests → no naked leg). 0 = old marketable limit (can rest).
        self.kalshi_market   = os.getenv("ARB_KALSHI_MARKET", "1").strip().lower() \
                                 not in ("0", "false", "no", "off")
        self.kalshi_max_slip = float(os.getenv("ARB_KALSHI_MAX_SLIP", "0.10"))
        # MAKER mode for the Kalshi lead (kalshi_first only): REST a post-only
        # bid one tick inside the spread instead of CROSSING the book. A maker
        # fill pays ARB_MAKER_FEE (0 on Kalshi today) instead of the ~7% taker
        # formula — the single biggest cost in the edge math — so the gate
        # prices the Kalshi leg at our own bid with that fee. Fills are NOT
        # guaranteed: the order rests up to ARB_MAKER_WAIT_SECS; every fill is
        # hedged on Poly within one poll (Poly is the fast, ~free FAK leg) and
        # the remainder is canceled at the deadline. Trade-off vs taker: fewer
        # entries, each ~2× the net edge, plus adverse-selection risk borne by
        # the Poly hedge speed.
        self.kalshi_maker    = os.getenv("ARB_KALSHI_MAKER", "0").strip().lower() \
                                 in ("1", "true", "yes", "on")
        if self.kalshi_maker and self.order_mode != "kalshi_first":
            # Maker mode REQUIRES kalshi-first semantics (the resting bid IS
            # the lead). Silently ignoring the flag here once put a "maker"
            # bot in full taker mode — force the mode and say so instead.
            print(f"[ARB] ARB_KALSHI_MAKER=1 requires ARB_ORDER_MODE=kalshi_first "
                  f"— forcing kalshi_first (was '{self.order_mode}')")
            self.order_mode = "kalshi_first"
        self.maker_fee       = float(os.getenv("ARB_MAKER_FEE", "0"))
        self.maker_wait_secs = float(os.getenv("ARB_MAKER_WAIT_SECS", "20"))
        self.maker_improve   = float(os.getenv("ARB_MAKER_IMPROVE", "0.01"))
        self._maker_priced = False   # set per-evaluate: this opp gated at maker prices
        self._maker_open: set = set()   # (window key, direction) with a LIVE resting
                                        # maker order — blocks duplicate stacking
        # Extra-aggressive buffer for the COMPLETING leg (the one placed SECOND
        # in kalshi_first / poly_first). Once the first leg has filled, the edge
        # is already banked — failing to complete costs an unwind round-trip or
        # a naked ride, both worse than paying a few extra cents to cross. Used
        # as a FLOOR over the normal buffer (never lowers it); the first leg
        # keeps the tight normal buffer. No effect in parallel mode.
        self.cover_slippage  = float(os.getenv("ARB_COVER_SLIPPAGE", "0.04"))
        # If the Kalshi hedge under-fills after Poly is bought, SELL the unmatched
        # Poly back so we never hold a naked leg ("both or neither"). 1 = unwind
        # (default); 0 = keep the naked Poly and just flag it.
        self.unwind_naked = os.getenv("ARB_UNWIND_NAKED", "1").strip().lower() \
                              in ("1", "true", "yes", "on")
        # UNWIND mode: instead of selling the naked Poly the instant Kalshi under-
        # fills, leave the Kalshi order RESTING and watch it for ARB_UNWIND_WAIT_SECS.
        # If it completes the hedge in that window, no unwind is needed; if it still
        # hasn't filled, cancel it and unwind the naked Poly at market (guaranteed
        # exit). 0 = unwind immediately (old behavior).
        self.unwind_wait_secs = float(os.getenv("ARB_UNWIND_WAIT_SECS", "0"))
        self.unwind_wait_poll = float(os.getenv("ARB_UNWIND_WAIT_POLL", "3"))
        self.poly_fee    = float(os.getenv("ARB_POLY_FEE", "0.0"))        # ~0 on Polymarket
        self.kalshi_fee  = float(os.getenv("ARB_KALSHI_FEE", str(TAKER_RATE)))
        self.max_orders  = int(os.getenv("ARB_MAX_ORDERS", "1"))          # per window
        self.avoid_min   = float(os.getenv("ARB_AVOID_MIN", "0.50"))      # high-fee band lo
        self.avoid_max   = float(os.getenv("ARB_AVOID_MAX", "0.75"))      # high-fee band hi
        # Skip a trade when the two platforms' START reference prices diverge by
        # more than this many $ (disagreement risk — the close can land between
        # them → opposite outcomes). Kalshi start = its floor_strike (exact);
        # Poly start = Chainlink (not published) ≈ Binance spot at the window open
        # (a PROXY, so this is a coarse tail filter). 0 = off. Fails OPEN if the
        # proxy can't be fetched (never blocks trading on a price-feed hiccup).
        self.max_strike_diff = float(os.getenv("ARB_MAX_STRIKE_DIFF", "0"))
        self._open_spot: dict = {}        # window key → Poly start price at open (cached)
        self._open_spot_src: dict = {}    # window key → "Coinbase" | "Binance"
        self._startpx_logged: set = set() # window keys whose start-prices we've logged
        self.near_expiry = int(os.getenv("ARB_NEAR_EXPIRY_SECS", "40"))
        self.min_age     = int(os.getenv("ARB_MIN_AGE_SECS", "40"))
        # Liquidity / freshness guards — never trade a thin or stale market.
        self.min_poly_vol   = float(os.getenv("ARB_MIN_POLY_VOLUME", "500"))    # USDC
        # Poly book depth floor ($, Gamma `liquidity`). 0 = off. Volume answers
        # "has anyone traded?"; this answers "is there anything to hit NOW?".
        self.min_poly_liq   = float(os.getenv("ARB_MIN_POLY_LIQUIDITY", "0"))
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
        # Balance is checked ONCE per 15m window (on rollover), not per order.
        # This holds the set of window keys we last balance-checked, so we only
        # re-check (and re-pause/resume) when the markets actually roll over.
        self._bal_window_keys: frozenset = frozenset()

        # Rejection visibility — why a setup did NOT fire.
        self.last_reject: str = ""
        self.reject_counts: dict = {}
        self._reject_log_ts: dict = {}      # reason → last time logged (throttle)
        # Reasons that mean "would have been an arb but a guard blocked it".
        self._near_miss = {"avoid_band", "illiquid_poly", "illiquid_kalshi",
                           "stale", "near_expiry", "just_opened", "max_orders",
                           "box_full", "no_balance", "box_leg_costly", "box_agree",
                           "box_leg_tiny", "poly_min", "box_closing", "kalshi_thin",
                           "box_costly", "kalshi_unfilled", "strike_diff"}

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
    def _roll_day(self) -> None:
        """Reset the daily circuit-breaker counters on an ET day change."""
        today = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d")
        if today == self._day_et:
            return
        if self.halted:
            self._log_event(f"[BREAKER] new ET day {today} — resuming "
                            f"(was halted: {self.halt_reason})")
        self._day_et = today
        self._day_pnl = 0.0
        self._day_disagree = 0
        self.halted, self.halt_reason = False, ""

    def note_result(self, pnl: float, agree: bool) -> None:
        """Settlement callback: feed each realized result to the daily circuit
        breaker. Trips → no NEW entries for the rest of the ET day (hedging,
        panic-sell and settlement of existing positions continue)."""
        self._roll_day()
        self._day_pnl += pnl
        if not agree and pnl < 0:
            self._day_disagree += 1
        if self.halted:
            return
        trip = ""
        if 0 < self.day_max_disagree <= self._day_disagree:
            trip = f"{self._day_disagree} disagreement losses today"
        elif self.day_max_loss > 0 and self._day_pnl <= -self.day_max_loss:
            trip = f"day P&L ${self._day_pnl:+.2f} breached −${self.day_max_loss:.2f}"
        if trip:
            self.halted, self.halt_reason = True, trip
            self._log_event(f"[BREAKER] HALTED until next ET day — {trip} "
                            f"(day P&L ${self._day_pnl:+.2f})")

    # ------------------------------------------------------------------
    def evaluate(self, poly: Optional[Dict], kalshi: Optional[Dict]) -> Optional[Opportunity]:
        if not poly or not kalshi:
            return self._reject("no_market")
        # NOTE: the circuit-breaker halt is enforced where exposure is OPENED
        # (below), not here — a halt must never block box COMPLETIONS or
        # sell-exits, which REDUCE the risk of positions we already hold.
        self._roll_day()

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

        # MAKER pricing: the Kalshi price we'd actually pay is our own resting
        # bid (best bid + improve, capped 1¢ below the ask so post-only can
        # never cross) — not ask + slip. The gate then sees maker economics;
        # _pair_cost applies the maker fee instead of the taker formula.
        # ONLY for entries that would OPEN exposure: a gap-reversal COMPLETION
        # executes through _hedge_box as a TAKER, so gating it on maker prices
        # would fire on phantom edges and lock losses — completions keep the
        # real taker asks.
        self._maker_priced = False
        if self.kalshi_maker:
            would_complete = False
            if self.box_mode:
                direction_pre = "PY_KN" if poly_yes_mid <= kalshi_yes_mid else "PN_KY"
                opp_pre = "PN_KY" if direction_pre == "PY_KN" else "PY_KN"
                box_pre = self._box.get(self._key(poly, kalshi), {"PY_KN": 0, "PN_KY": 0})
                would_complete = box_pre[opp_pre] - box_pre[direction_pre] > 0
            if not would_complete:
                self._maker_priced = True
                kalshi_no_bid = round(1.0 - kalshi_yes_ask, 4)   # NO bid ≈ 1 − yes_ask
                k_yes_maker = round(max(0.01, min(kalshi_yes_bid + self.maker_improve,
                                                  kalshi_yes_ask - 0.01)), 4)
                k_no_maker  = round(max(0.01, min(kalshi_no_bid + self.maker_improve,
                                                  kalshi_no_ask - 0.01)), 4)
                kalshi_yes_ask, kalshi_no_ask = k_yes_maker, k_no_maker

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
        req_edge = self._eff_edge(poly, kalshi)   # gap-scaled required edge
        if edge < req_edge:
            tag = f" (gap-adj)" if req_edge > self.edge + 1e-9 else ""
            return self._reject("sub_edge", f"{edge*100:.1f}¢ < {req_edge*100:.1f}¢{tag}")
        # Too-good-to-be-true gate: a fat edge means the venues disagree about
        # the window — the gap prices split risk, not profit (see edge_cap).
        if 0 < self.edge_cap < edge:
            return self._reject("edge_cap",
                                f"{edge*100:.1f}¢ > {self.edge_cap*100:.1f}¢ (split risk)")

        # ── From here it WOULD be an arb; report exactly which guard blocks it ──
        # Avoid the high-fee price band on EITHER leg's executable price.
        for leg in (yes_leg, no_leg):
            if self.avoid_min <= leg.ask <= self.avoid_max:
                return self._reject("avoid_band", f"{leg.platform} {leg.ask*100:.0f}¢")

        # Disagreement guard: skip when the two platforms' START reference prices
        # diverge by more than ARB_MAX_STRIKE_DIFF $ — the close can land between
        # them → opposite outcomes. (Kalshi strike exact; Poly via spot proxy.)
        if self.max_strike_diff > 0:
            gap = self._strike_gap(poly, kalshi)
            if gap is not None and gap > self.max_strike_diff:
                return self._reject("strike_diff",
                                    f"start gap ${gap:.0f} > ${self.max_strike_diff:.0f} "
                                    f"(Kalshi strike vs Poly spot proxy)")

        poly_vol = poly.get("volume") or 0
        if poly_vol < self.min_poly_vol:
            return self._reject("illiquid_poly", f"${poly_vol:.0f} < ${self.min_poly_vol:.0f}")
        # Book-depth guard — the direct "will my FAK find a counterparty?"
        # signal (volume is history; liquidity is the book right now). None =
        # not fetched yet (first ~30s of a window) → let the other guards rule.
        poly_liq = poly.get("liquidity")
        if self.min_poly_liq > 0 and poly_liq is not None and poly_liq < self.min_poly_liq:
            return self._reject("illiquid_poly_book",
                                f"${poly_liq:.0f} depth < ${self.min_poly_liq:.0f}")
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
            # ALWAYS allowed — even under a circuit-breaker halt. net_exposed >= 0
            # → it OPENS / extends one-sided exposure, which is what we throttle.
            if net_exposed >= 0:
                if self.halted:
                    return self._reject("halted",
                                        f"{self.halt_reason} (opens blocked; completions allowed)")
                secs = self._secs_to_close(poly, kalshi)
                cap = self._box_cap(key, poly, kalshi, secs)   # live-BTC scaler
                if net_exposed >= cap:
                    return self._reject("box_full", f"{direction} exposed {net_exposed}/{cap}")
                # Once inside the completion/hedge window, only FINISH existing
                # boxes — don't open new one-sided exposure (it just churns
                # orders and drains balance near the close).
                if secs is not None and secs <= self.box_force_secs:
                    return self._reject("box_closing", f"{secs:.0f}s left — finishing only")
                # Cap the NUMBER of opens per window — bounds total orders and
                # the balance committed, even when the gap keeps flipping.
                if self._box_opens.get(key, 0) >= self.max_orders:
                    return self._reject("max_orders", f"{self.max_orders} box opens this window")
        elif self.halted:
            # Non-box entries always OPEN exposure → fully blocked under a halt.
            return self._reject("halted", self.halt_reason)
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
        # Hedge/completion legs execute as TAKER — don't let a maker-priced
        # gate from the last evaluate() leak into _pair_cost here.
        self._maker_priced = False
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
            # Run the loop for the WIDER of the hedge window and the panic window, so
            # panic-sell can fire even if ARB_PANIC_SELL_SECS > ARB_BOX_FORCE_SECS.
            panic_on = self.panic_sell_diff > 0
            window = max(self.box_force_secs, self.panic_sell_secs) if panic_on else self.box_force_secs
            if secs_left is None or secs_left > window or secs_left < 3:
                continue

            # PANIC-SELL: in the final window, if the platforms' YES prices have
            # diverged ≥ panic_sell_diff in the direction that makes THIS box lose
            # ($0), sell both legs to recover value. Direction-aware — a divergence
            # the other way is a FAVORABLE split ($2), so we DON'T sell it.
            #   exposed>0 (PY_KN) loses when Kalshi UP & Poly DOWN → ky ≫ py.
            #   exposed<0 (PN_KY) loses when Poly UP & Kalshi DOWN → py ≫ ky.
            if self.panic_sell_diff > 0 and secs_left <= self.panic_sell_secs:
                py = poly.get("yes_price")
                ky = kalshi.get("yes_mid")
                if py is not None and ky is not None:
                    adverse = (ky - py) if exposed > 0 else (py - ky)
                    if adverse >= self.panic_sell_diff:
                        self._panic_sell(key, coin, poly, kalshi, exposed,
                                         secs_left, py, ky, adverse)
                        continue

            # Defensive HEDGE below — only inside its own (box_force_secs) window.
            if secs_left > self.box_force_secs:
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

    def _panic_sell(self, key, coin: str, poly: Dict, kalshi: Dict, exposed: int,
                    secs_left: float, py: float, ky: float, adverse: float) -> None:
        """Exit a one-sided box by SELLING both legs (recover value instead of riding
        to $0) on a late, ADVERSE price divergence. Sells Poly FIRST and caps the
        Kalshi sell at what Poly actually sold, so a partial fill (e.g. unsettled
        Poly shares that can't be sold) can NEVER leave a new naked leg."""
        now = time.time()
        if now - self._box_force_ts.get(key, 0) < 3.0:   # share the box throttle
            return
        self._box_force_ts[key] = now
        n = abs(exposed)
        direction = "PY_KN" if exposed > 0 else "PN_KY"
        if exposed > 0:                                  # hold Poly YES + Kalshi NO
            poly_tok = poly.get("yes_token_id", ""); k_side = "no"
        else:                                            # hold Poly NO  + Kalshi YES
            poly_tok = poly.get("no_token_id", "");  k_side = "yes"

        # 1) sell the Poly leg first (it's the one that may be unsettled/unsellable)
        if self.dry_run:
            poly_sold = n
        else:
            try:
                p_res = self._poly.place_fok_sell(token_id=poly_tok, shares=float(n),
                                                  min_price=0.01, label="panic")
                poly_sold = int(math.floor(float(p_res.get("filled_size") or 0)))
            except Exception:
                poly_sold = 0

        # 2) sell ONLY as many Kalshi as Poly actually sold → never over-unwind
        k_sold = 0
        if poly_sold >= 1:
            if self.dry_run:
                k_sold = poly_sold
            else:
                try:
                    k_res = self._kalshi.place_market_sell(
                        ticker=kalshi.get("ticker", ""), side=k_side, count=poly_sold,
                        min_price_cents=1, label="panic")
                    k_sold = int(k_res.get("filled", 0))
                except Exception:
                    k_sold = 0

        # Poly is sold first and Kalshi is capped at poly_sold (so k_sold ≤ poly_sold).
        # Matched PAIRS remaining = orig − poly_sold (Poly is the limiting side), so
        # drop the box by poly_sold. Any (poly_sold − k_sold) Kalshi we couldn't sell
        # is a residual on the ALREADY-LOSING side → rides to ~$0 (not new risk), but
        # we flag it so it isn't silently lost.
        residual = poly_sold - k_sold
        if poly_sold > 0:
            box = self._box.get(key, {"PY_KN": 0, "PN_KY": 0})
            box[direction] = max(0, box[direction] - poly_sold)
            self._box[key] = box

        ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        outcome = (f"SOLD poly {poly_sold}/{n}" if poly_sold > 0 else f"could NOT sell {n}")
        warn = (f"  ⚠ {residual} {k_side.upper()} Kalshi unsold → rides to settle"
                if residual > 0 else "")
        line = (f"[PANIC-SELL {coin}] {ts}  ({secs_left:.0f}s left)  adverse "
                f"{adverse*100:.0f}¢ (py {py:.2f} / ky {ky:.2f}) → {outcome} {direction} "
                f"(poly {poly_sold} / kalshi {k_sold}) to exit before $0{warn}")
        self.log_lines.insert(0, f"[PANIC-SELL {coin}] {outcome} {direction}"
                                 + (f" ⚠{residual} K unsold" if residual > 0 else ""))
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass

    def _sell_close(self, key, coin: str, poly: Dict, kalshi: Dict,
                    exposed: int, opp, secs_left: float) -> bool:
        """Gap-reversal EXIT: SELL the held one-sided pair instead of BUYING the
        completing pair. True iff at least one pair was exited (False → caller
        falls back to buy-completion, which carries no leg risk).

        Economics: buy-completion locks (1 + opp.edge) extra value per contract
        at settlement while parking the completion cost; selling realizes the
        proceeds immediately and frees the entry capital too. Sell only when the
        conservative proceeds estimate ≥ 1 + edge − box_exit_giveup.

        Order safety mirrors _panic_sell: Poly sells FIRST (it's the leg that
        can be unsellable before on-chain settlement) and the Kalshi sell is
        capped at the Poly fill, so this can never over-unwind. A Kalshi
        remainder that fails to sell keeps riding and is flagged (same
        convention as panic-sell); since this only runs > box_force_secs out,
        the defensive hedge pass can still box a flagged remainder later."""
        n = abs(exposed)
        if n < 1:
            return False
        if time.time() - self._box_force_ts.get(key, 0) < 3.0:   # shared throttle
            return False
        poly_yes_ask   = poly.get("yes_ask")
        poly_no_ask    = poly.get("no_ask")
        kalshi_yes_ask = kalshi.get("yes_ask")
        kalshi_yes_bid = kalshi.get("yes_bid")
        if None in (poly_yes_ask, poly_no_ask, kalshi_yes_ask, kalshi_yes_bid):
            return False
        if exposed > 0:        # holding Poly YES + Kalshi NO
            direction, poly_tok, k_side = "PY_KN", poly.get("yes_token_id", ""), "no"
            poly_bid = 1.0 - poly_no_ask          # YES bid ≈ 1 − NO ask
            k_bid    = 1.0 - kalshi_yes_ask       # NO bid ≈ 1 − YES ask
        else:                  # holding Poly NO + Kalshi YES
            direction, poly_tok, k_side = "PN_KY", poly.get("no_token_id", ""), "yes"
            poly_bid = 1.0 - poly_yes_ask
            k_bid    = kalshi_yes_bid
        # Conservative exit estimate: 1¢ inside each bid, Kalshi sell fee out.
        k_min_c = max(1, min(99, int(round(k_bid * 100)) - 1))
        p_min   = max(0.01, round(poly_bid - 0.01, 2))
        k_fee   = estimate_fee_cents(k_min_c, n) / 100.0 / n
        proceeds = p_min + k_min_c / 100.0 - k_fee            # $/contract
        target   = 1.0 + opp.edge - self.box_exit_giveup      # buy-completion value
        if proceeds < target:
            self._reject("exit_worse",
                         f"sell ≈${proceeds:.2f} < ${target:.2f}/ct — buy-completing")
            return False

        # 1) Poly first (the leg that may be unsellable) — FOK at our floor.
        if self.dry_run:
            poly_sold = n
        else:
            try:
                p_res = self._poly.place_fok_sell(token_id=poly_tok, shares=float(n),
                                                  min_price=p_min, label="exit")
                poly_sold = int(math.floor(float(p_res.get("filled_size") or 0)))
            except Exception:
                poly_sold = 0
        if poly_sold < 1:
            return False       # nothing changed — buy-completion still available
        self._box_force_ts[key] = time.time()

        # 2) Kalshi capped at the Poly fill → never over-unwinds.
        if self.dry_run:
            k_sold = poly_sold
        else:
            try:
                k_res = self._kalshi.place_market_sell(
                    ticker=kalshi.get("ticker", ""), side=k_side, count=poly_sold,
                    min_price_cents=k_min_c, label="exit")
                k_sold = int(k_res.get("filled", 0))
            except Exception:
                k_sold = 0
        residual = poly_sold - k_sold
        # Decrement only the FULLY exited pairs (k_sold). A residual (poly sold
        # but its Kalshi leg unsold) stays in the tally: the force-complete
        # hedge then still buys it a Kalshi-side lock (the now-pointless Poly
        # quarter costs a few ¢ — cheap vs an untracked 50/50 ride to $0).
        box = self._box.get(key, {"PY_KN": 0, "PN_KY": 0})
        with self._box_lock:
            box[direction] = max(0, box[direction] - k_sold)
            self._box[key] = box

        ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        warn = (f"  ⚠ {residual} {k_side.upper()} Kalshi unsold → kept in tally for the "
                f"defensive hedge" if residual > 0 else "")
        line = (f"[EXIT {coin}] {ts}  ({secs_left:.0f}s left)  gap reversed → SOLD "
                f"{direction} ×{poly_sold} (poly ≥{p_min:.2f} / kalshi ≥{k_min_c}¢) "
                f"≈ ${proceeds:.2f}/ct vs buy-complete ${1.0 + opp.edge:.2f}/ct "
                f"— capital freed{warn}")
        self.log_lines.insert(0, f"[EXIT {coin}] sold {direction} ×{poly_sold}"
                                 + (f" ⚠{residual} K unsold" if residual > 0 else ""))
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass
        return True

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

        # Completing legs are placed per ARB_ORDER_MODE (same as execute()): the
        # SECOND leg is capped to the FIRST leg's fill so they stay matched, and a
        # failed first leg means the second is never placed (no naked completion).
        placed = []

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
            try:
                res, filled = self._place_leg(leg, qty)
            except Exception:
                return   # a thrown leg places nothing; Kalshi-first means no naked Poly
            f = min(qty, int(math.floor(filled)))   # never lock more than asked
            if f > 0:
                locked[platform] += f
                self._bal_ts = 0.0
                placed.append((platform, leg, f, res))

        # Place per ARB_ORDER_MODE. The SECOND leg is capped to what the FIRST leg
        # actually secured (locked diff) so the two never get out of step; a failed
        # first leg → second never placed. (No predictive book-gate — the order is
        # the test, like execute().)
        if self.order_mode == "poly_first":
            # POLY FIRST: Poly, then Kalshi only up to the Poly secured.
            if poly_need > 0:
                _place_hedge_leg("poly", poly_leg, poly_need)
            if kalshi_need > 0:
                _place_hedge_leg("kalshi", kalshi_leg,
                                 min(kalshi_need, locked["poly"] - locked["kalshi"]))
        else:
            # KALSHI FIRST (kalshi_first / parallel): Kalshi, then Poly up to Kalshi.
            if kalshi_need > 0:
                _place_hedge_leg("kalshi", kalshi_leg, kalshi_need)
            if poly_need > 0:
                _place_hedge_leg("poly", poly_leg,
                                 min(poly_need, locked["kalshi"] - locked["poly"]))

        # Unwind whichever side over-locked vs the other (only one can). Kalshi
        # excess sells back instantly; Poly excess in the background (settlement).
        excess_k = locked["kalshi"] - locked["poly"]
        excess_p = locked["poly"] - locked["kalshi"]
        if excess_k > 0:
            sold = self._unwind_naked_kalshi(coin, kalshi_leg, excess_k,
                                             locked["poly"], locked["kalshi"])
            if sold > 0:
                locked["kalshi"] -= sold      # rebalance: those contracts are gone
        elif excess_p > 0:
            poly_buy_res = next((r for p, _l, _f, r in placed if p == "poly"), {})
            k_buy_res    = next((r for p, _l, _f, r in placed if p == "kalshi"), {})
            # ARB_UNWIND_WAIT_SECS in box mode: if the completing Kalshi cover is
            # still RESTING, give it the wait window to fill before unwinding the
            # excess Poly — each late fill completes one opposite pair (credited to
            # the box). Without a resting order this is the old immediate unwind.
            wait_order = None
            if (self.unwind_wait_secs > 0 and (k_buy_res or {}).get("order_id")
                    and (k_buy_res or {}).get("status") in ("RESTING", "PARTIAL")):
                wait_order = (kalshi_leg.ticker, k_buy_res["order_id"], secs_left)
            _cdir = "PN_KY" if exposed > 0 else "PY_KN"
            def _credit_box(n, _d=_cdir):
                if key in self._box:
                    self._box[key][_d] += n        # a late Kalshi fill completed n opposite pairs
            self._unwind_naked_poly(coin, poly_leg, excess_p,
                                    locked["poly"], locked["kalshi"], buy_res=poly_buy_res,
                                    wait_order=wait_order,
                                    on_late=(_credit_box if wait_order else None))
            # Rebalance (mirror the Kalshi case): the background unwind / late-hedge
            # flattens this excess Poly, so drop it from `locked` now — otherwise a
            # LATER _hedge_box cycle in the same window would see stale Poly, over-
            # credit the box, and over-buy Kalshi to match Poly that's already gone.
            locked["poly"] -= excess_p

        if not placed:
            return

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
        """True if the wallet can fund this single hedge leg. Rejects LOCALLY (skips
        this leg) if not — it does NOT flip the global window-pause, which is owned
        solely by refresh_balance_if_new_window (per-window, not per-leg)."""
        if platform == "poly":
            need_usd = max(POLY_MIN_USDC, qty * (leg.ask + self.slippage))
            if self._bal_poly_usdc is not None and self._bal_poly_usdc < need_usd:
                self._reject("no_balance", f"poly hedge ${self._bal_poly_usdc:.2f} < ${need_usd:.2f}")
                return False
        else:
            # Reserve the worst-case spend: a market hedge can pay up to
            # ask + kalshi_max_slip; a limit pays at most ask + slippage.
            slip = self.kalshi_max_slip if self.kalshi_market else self.slippage
            pc = max(1, min(99, int(round((leg.ask + slip) * 100))))
            need_c = qty * pc + estimate_fee_cents(pc, qty)
            if self._bal_kalshi_cents is None or self._bal_kalshi_cents < need_c:
                self._reject("no_balance", f"kalshi hedge needs ${need_c/100:.2f}")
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

    def prewarm(self, pby: Dict, kby: Dict) -> None:
        """On ENTERING a new market window, fetch each platform's BTC START price
        and LOG it (like the balance line), ONCE per window per coin. Done here —
        not in the order path — so evaluate()'s gate stays a fast cached lookup.
        Called every tick by the monitor; the Binance fetch happens at most once
        per window per coin (cached in _open_spot)."""
        if self.max_strike_diff <= 0:
            return
        for coin, poly in pby.items():
            kalshi = kby.get(coin)
            if not (poly and kalshi) or self._key(poly, kalshi) in self._startpx_logged:
                continue
            key = self._key(poly, kalshi)
            try:
                gap = self._strike_gap(poly, kalshi)   # fetch + cache Poly-proxy spot
            except Exception:
                continue
            c = (coin or "?").upper()
            if gap is not None:        # both start prices available
                strike = float(kalshi.get("floor_strike"))
                spot   = self._open_spot.get(key)
                verdict = (f"SKIP window (Δ>${self.max_strike_diff:.0f})"
                           if gap > self.max_strike_diff else "OK")
                src = self._open_spot_src.get(key, "proxy")
                self._log_event(
                    f"[START-PX {c}] new 15m window — Poly({src}) ${spot:,.2f}"
                    f"  |  Kalshi(CF-Bench) ${strike:,.2f}  |  Δ ${gap:,.2f}  → {verdict}")
                self._startpx_logged.add(key)
            elif key in self._open_spot:   # Kalshi strike known, Poly proxy unavailable
                ks = kalshi.get("floor_strike")
                self._log_event(
                    f"[START-PX {c}] new 15m window — Kalshi(CF-Bench) "
                    f"${float(ks):,.2f}  |  Poly proxy n/a — disagreement gate fail-open")
                self._startpx_logged.add(key)
            # else: Kalshi strike not loaded yet → retry next tick

    def _strike_gap(self, poly: Dict, kalshi: Dict) -> Optional[float]:
        """|Kalshi start (floor_strike, exact) − Poly start| in $, or None if
        unavailable (gate then fails OPEN). Poly start = PYTH oracle price at the
        exact window-open second (matches Poly's Chainlink reference within ~$2,
        verified), with Coinbase then Binance as fallback. Computed once per window
        and cached, so the network call happens at most once per market window."""
        strike = kalshi.get("floor_strike")
        if strike is None:
            return None
        try:
            strike = float(strike)
        except (TypeError, ValueError):
            return None
        key = self._key(poly, kalshi)
        if key not in self._open_spot:
            try:
                close_dt = datetime.fromisoformat(
                    (kalshi.get("close_time", "") or "").replace("Z", "+00:00"))
                open_ts = int(close_dt.timestamp()) - 900       # window opened 15m before close
            except Exception:
                open_ts = None
            coin = (kalshi.get("coin") or poly.get("coin") or "")
            # Poly settles on Chainlink Data STREAMS (real-time multi-source). PYTH
            # is a free, real-time, second-precision oracle aggregate that matches
            # it within ~$2 at the EXACT open second (verified). Use Pyth; fall back
            # to Coinbase then Binance. (open_ts is the exact open second — the
            # second precision matters, the price can move tens of $ within a min.)
            spot, src = None, None
            if open_ts:
                spot = _pyth_spot(coin, open_ts)
                if spot is not None:
                    src = "Pyth"
                if spot is None:
                    spot = _coinbase_spot(coin, open_ts)
                    if spot is not None:
                        src = "Coinbase"
                if spot is None:
                    spot = _binance_spot(coin, open_ts)
                    if spot is not None:
                        src = "Binance"
            self._open_spot[key] = spot
            self._open_spot_src[key] = src
        spot = self._open_spot[key]
        if spot is None:
            return None
        return abs(strike - spot)

    def _pyth_now(self, coin: str) -> Optional[float]:
        """Live (real-time) Pyth price for `coin` via Hermes, cached ~2s to avoid
        hammering it per tick. None if unavailable (returns last known on error)."""
        fid = _PYTH_ID.get((coin or "").lower())
        if not fid:
            return None
        px, ts = self._live_px.get(coin, (None, 0.0))
        if px is not None and (time.time() - ts) < 2.0:
            return px
        try:
            r = _spot_session.get("https://hermes.pyth.network/v2/updates/price/latest",
                                  params={"ids[]": fid}, timeout=4)
            if r.status_code == 200:
                parsed = r.json().get("parsed") or []
                if parsed:
                    pr = parsed[0]["price"]
                    px = int(pr["price"]) * (10 ** int(pr["expo"]))
                    self._live_px[coin] = (px, time.time())
                    return px
        except Exception:
            pass
        # Last known price — but never older than ~30s: a stale "outside the
        # band" reading must not keep the safe-boost on after a reversal.
        if px is not None and (time.time() - ts) > 30.0:
            return None
        return px

    def _box_cap(self, key, poly: Dict, kalshi: Dict, secs_left: Optional[float]) -> int:
        """Effective one-sided cap for THIS window. A split is only possible if the
        close lands in the [Poly_start, Kalshi_start] band; once live BTC has moved
        decisively (≥ box_safe_margin $) outside that band in the final
        box_safe_secs, the split risk is ~0 → raise the cap to box_max_open_safe.
        Otherwise the base box_max_open."""
        base = self.box_max_open
        if self.box_safe_margin <= 0 or self.box_max_open_safe <= base:
            return base                                    # feature off
        if secs_left is None or secs_left > self.box_safe_secs:
            return base                                    # too early — can still reverse
        ps = self._open_spot.get(key)                      # Poly start (Pyth @ open)
        if ps is None:
            self._strike_gap(poly, kalshi)                 # populate the cache if gate is off
            ps = self._open_spot.get(key)
        ks = kalshi.get("floor_strike")
        if ps is None or ks is None:
            return base
        try:
            ks = float(ks)
        except (TypeError, ValueError):
            return base
        coin = (kalshi.get("coin") or poly.get("coin") or "")
        btc = self._pyth_now(coin)
        if btc is None:
            return base
        lo, hi = (ps, ks) if ps <= ks else (ks, ps)        # the danger band
        outside = (btc - hi) if btc > hi else ((lo - btc) if btc < lo else 0.0)
        # Vol-aware threshold: required distance grows with √(time left) — the
        # margin value is calibrated to 60s-to-close (see __init__ comment).
        need = self.box_safe_margin * math.sqrt(max(secs_left, 30.0) / 60.0)
        if outside < need:
            return base
        # Independent confirmation: both venues must already price the outcome
        # BTC's position implies. Above the band → close should be UP → both
        # YES ≥ box_safe_yes; below → both YES ≤ 1 − box_safe_yes.
        if self.box_safe_yes > 0:
            py = poly.get("yes_price")
            ky = kalshi.get("yes_mid")
            if py is None or ky is None:
                return base
            if btc > hi:
                confirmed = py >= self.box_safe_yes and ky >= self.box_safe_yes
            else:
                confirmed = py <= 1.0 - self.box_safe_yes and ky <= 1.0 - self.box_safe_yes
            if not confirmed:
                return base
        if key not in self._safe_logged:
            self._safe_logged.add(key)
            self._log_event(
                f"[SAFE-BOOST {coin.upper()}] BTC ${btc:,.0f} is ${outside:,.0f} "
                f"outside band [${lo:,.0f}–${hi:,.0f}] (need ${need:,.0f} @ "
                f"{secs_left:.0f}s left, prices confirm) "
                f"→ split risk ~0 → box cap {base}→{self.box_max_open_safe}")
        return self.box_max_open_safe

    def _eff_edge(self, poly: Dict, kalshi: Dict) -> float:
        """Required edge (ARB_EDGE) widened by the Poly/Kalshi START-price gap — a
        wider gap = more disagreement risk, so demand more margin to enter. =
        base + EDGE_GAP_K × gap$, capped at ARB_EDGE_MAX. EDGE_GAP_K=0 → fixed."""
        if self.edge_gap_k <= 0:
            return self.edge
        gap = self._strike_gap(poly, kalshi)
        if gap is None:
            return self.edge
        return min(self.edge_max, self.edge + self.edge_gap_k * gap)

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
    def _place_parallel(self, poly_leg: Leg, kalshi_leg: Leg, qty: int):
        """Fire BOTH legs at the SAME instant (separate threads → no inter-leg
        price drift; most reliable at buying both). Returns
        (poly_res, poly_shares, kalshi_res, kfilled)."""
        results: dict = {}

        def _fire(name, leg, q):
            try:
                results[name] = self._place_leg(leg, q)
            except Exception as e:
                results[name] = ({"status": f"ERROR ({e})", "filled": 0}, 0)

        tp = threading.Thread(target=_fire, args=("poly", poly_leg, qty), daemon=True)
        tk = threading.Thread(target=_fire, args=("kalshi", kalshi_leg, qty), daemon=True)
        tp.start(); tk.start()
        tp.join(timeout=20); tk.join(timeout=20)
        poly_res, poly_shares = results.get("poly", ({"status": "ERROR (timeout)"}, 0.0))
        kalshi_res, kfilled   = results.get("kalshi", ({"status": "ERROR (timeout)", "filled": 0}, 0))
        return poly_res, poly_shares, kalshi_res, kfilled

    def _place_kalshi_first(self, poly_leg: Leg, kalshi_leg: Leg, qty: int):
        """Buy Kalshi first; buy Poly only if Kalshi filled, sized to the Kalshi
        fill. Kalshi failure → Poly never placed (no orphan)."""
        try:
            kalshi_res, kfilled = self._place_leg(kalshi_leg, qty)
        except Exception as e:
            kalshi_res, kfilled = {"status": f"ERROR ({e})", "filled": 0}, 0
        if kfilled < 1:
            return ({"status": "SKIPPED (kalshi unfilled — Poly not placed)"}, 0.0,
                    kalshi_res, 0)
        try:
            poly_res, poly_shares = self._place_leg(poly_leg, kfilled, completing=True)
        except Exception as e:
            poly_res, poly_shares = {"status": f"ERROR ({e})"}, 0.0
        return poly_res, poly_shares, kalshi_res, kfilled

    def _place_poly_first(self, poly_leg: Leg, kalshi_leg: Leg, qty: int):
        """Buy Poly first; buy Kalshi only if Poly filled, sized to the Poly fill
        but NEVER above qty. Poly failure → Kalshi never placed (no orphan). NOTE:
        if Kalshi then fails, the orphan is Poly, which can only be unwound after
        on-chain settlement (background retry) — less safe than kalshi_first."""
        try:
            poly_res, poly_shares = self._place_leg(poly_leg, qty)
        except Exception as e:
            poly_res, poly_shares = {"status": f"ERROR ({e})"}, 0.0
        pf = int(math.floor(poly_shares))
        if pf < 1:
            return (poly_res, 0.0,
                    {"status": "SKIPPED (poly unfilled — Kalshi not placed)", "filled": 0}, 0)
        # Poly can OVER-fill (USDC-capped buy) beyond qty; cap Kalshi at qty so we
        # don't over-trade. Any excess Poly (pf − matched) is unwound by reconcile.
        kqty = min(pf, qty)
        try:
            kalshi_res, kfilled = self._place_leg(kalshi_leg, kqty, completing=True)
        except Exception as e:
            kalshi_res, kfilled = {"status": f"ERROR ({e})", "filled": 0}, 0
        return poly_res, poly_shares, kalshi_res, kfilled

    # ── Kalshi MAKER mode (post-only lead, hedge-on-fill) ─────────────
    def _place_kalshi_maker(self, key, coin: str, poly: Dict, kalshi: Dict, opp,
                            poly_leg: Leg, kalshi_leg: Leg, qty: int,
                            trade_id: str) -> Dict:
        """Rest the Kalshi lead post-only at the gate's maker price (leg.ask).
        Immediate full fill → hedge synchronously; resting → hand off to the
        watcher (hedge per fill, cancel remainder at deadline). Returns the
        execute()-style result dict; bookkeeping for async fills happens in
        _credit_maker_pair, NOT in execute()'s reconcile."""
        mk = (key, opp.direction)
        if mk in self._maker_open:
            # A resting maker order's exposure isn't in the box tally yet, so
            # the headroom gate can't see it — without this guard every tick
            # would stack another resting order (up to MAX_ORDERS × qty).
            self._reject("maker_pending", f"{opp.direction} maker order already resting")
            return {"poly": {"status": "SKIPPED (maker order already resting)"},
                    "kalshi": {"status": "SKIPPED (maker_pending)"},
                    "filled": 0, "trade_id": trade_id}
        px_c = max(1, min(99, int(round(kalshi_leg.ask * 100))))
        res = self._kalshi.place_limit_buy(
            ticker=kalshi_leg.ticker, side=kalshi_leg.side, count=qty,
            price_cents=px_c, label="maker lead", post_only=True)
        status = res.get("status", "?")
        filled = int(res.get("filled", 0))
        secs_left = self._secs_to_close(poly, kalshi)

        self._record_entry(trade_id, coin, opp, qty,
                           {"status": "PENDING (hedges each maker fill)"}, res,
                           f"maker: bid {px_c}¢ post-only, wait ≤{self.maker_wait_secs:.0f}s")

        if status == "DRY-RUN" or filled >= qty:
            # Filled at once (post-only normally can't, but the book can move
            # between gate and order) → hedge synchronously.
            n = self._maker_hedge_fill(key, coin, poly, kalshi, opp, poly_leg,
                                       kalshi_leg, filled if filled >= 1 else qty,
                                       trade_id)
            return {"poly": {"status": f"PLACED ({n} pairs hedged)"}, "kalshi": res,
                    "filled": n, "trade_id": trade_id}
        if not res.get("order_id"):
            # Rejected / failed / crossed-and-killed — nothing resting, no leg on.
            return {"poly": {"status": "SKIPPED (maker order not resting)"},
                    "kalshi": res, "filled": 0, "trade_id": trade_id}

        self._maker_open.add(mk)
        self._maker_watch(key, coin, poly, kalshi, opp, poly_leg, kalshi_leg,
                          qty, res["order_id"], trade_id, secs_left)
        return {"poly": {"status": "PENDING (maker watch)"}, "kalshi": res,
                "filled": 0, "trade_id": trade_id}

    def _maker_hedge_fill(self, key, coin: str, poly: Dict, kalshi: Dict, opp,
                          poly_leg: Leg, kalshi_leg: Leg, n: int,
                          trade_id: str) -> int:
        """Hedge `n` freshly-filled Kalshi maker contracts on Poly (completing
        FAK). Credits the matched pairs; any contracts the Poly leg missed are
        unwound immediately (sold back) so no naked Kalshi survives. Returns
        the matched count; every one of the `n` is either credited or unwound."""
        try:
            pres, pshares = self._place_leg(poly_leg, n, completing=True)
        except Exception as e:
            pres, pshares = {"status": f"ERROR ({e})"}, 0.0
        pf = int(math.floor(pshares))
        matched = min(pf, n)
        if matched >= 1:
            self._credit_maker_pair(key, coin, poly, kalshi, opp, matched,
                                    trade_id, pres)
        if n - matched >= 1:
            self._unwind_naked_kalshi(coin, kalshi_leg, n - matched, pf, n)
        return matched

    def _credit_maker_pair(self, key, coin: str, poly: Dict, kalshi: Dict, opp,
                           n: int, trade_id: str, poly_res: Dict) -> None:
        """Bookkeeping for `n` maker-hedged pairs — the async twin of the
        credit block at the end of execute(): box tally, per-window caps,
        settlement record, ledger line."""
        if self.box_mode:
            with self._box_lock:
                box = self._box.setdefault(key, {"PY_KN": 0, "PN_KY": 0})
                box[opp.direction] += n
        self._completed_pairs += 1
        self._orders_by_window[key] = self._orders_by_window.get(key, 0) + 1
        self._bal_ts = 0.0
        if self._settlement is not None:
            self._settlement.record_entry(
                poly, kalshi, opp, lead_qty=n, cover_qty=n,
                trade_id=trade_id, coin=coin,
                poly_status=poly_res.get("status", "?"),
                kalshi_status="MAKER-FILLED")
        kleg = opp.lead if opp.lead.platform == "kalshi" else opp.cover
        pfill = _poly_fill_price(poly_res)
        pstr = f"{pfill:.2f}" if pfill is not None else "?"
        ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        line = (f"[MAKER-FILL #{trade_id}] {ts} | {coin} | {n} ct | kalshi maker "
                f"{kleg.side} @ {kleg.ask:.2f} (maker fee) + poly hedge @ {pstr} "
                f"→ pair locked")
        self.log_lines.insert(0, f"[MAKER-FILL #{trade_id}] {coin} ×{n}")
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass

    def _maker_watch(self, key, coin: str, poly: Dict, kalshi: Dict, opp,
                     poly_leg: Leg, kalshi_leg: Leg, qty: int, order_id: str,
                     trade_id: str, secs_left: Optional[float]) -> None:
        """Watch a resting post-only Kalshi lead: hedge every new fill on Poly
        within one poll, cancel the remainder at the deadline (never closer
        than ~30s to the window close), then run one final poll to catch a
        fill that raced the cancel."""
        horizon = (secs_left - 30.0) if secs_left is not None else self.maker_wait_secs
        deadline = time.time() + max(3.0, min(self.maker_wait_secs, horizon))
        # The Poly hedge limit _place_leg will use — needed for the $1-min batch.
        poly_lim = min(0.99, poly_leg.ask + self._leg_slip("poly", completing=True))

        def loop():
            hedged = 0          # kalshi fills already hedged or unwound
            seen = 0            # max fill count observed (monotone)
            got_read = False    # at least one successful fill-state read
            cancelled = False
            try:
                while True:
                    try:
                        f = self._kalshi.order_filled_count(kalshi_leg.ticker, order_id, qty)
                    except Exception:
                        f = None
                    if f is not None:
                        got_read = True
                        seen = max(seen, min(int(f), qty))
                    pend = seen - hedged
                    if pend >= 1:
                        # Polymarket enforces a $1 minimum order — BATCH dribble
                        # fills until the hedge is placeable. The final pass
                        # (after cancel) hedges what it can; a remainder too
                        # small to ever hedge is unwound, not left naked.
                        if pend * poly_lim >= POLY_MIN_USDC:
                            self._maker_hedge_fill(key, coin, poly, kalshi, opp,
                                                   poly_leg, kalshi_leg, pend, trade_id)
                            hedged = seen
                        elif cancelled:
                            self._unwind_naked_kalshi(coin, kalshi_leg, pend, 0, seen)
                            hedged = seen
                    if cancelled:
                        if not got_read:
                            # Every poll failed: fills are UNKNOWN, not zero.
                            # The cancel landed (or no-opped on an executed
                            # order) but any real fills are unhedged.
                            self._log_event(
                                f"[MAKER {coin}] ⚠ #{trade_id} fill state UNKNOWN "
                                f"(all polls failed) — canceled blind; CHECK "
                                f"{kalshi_leg.ticker} for naked fills MANUALLY")
                        elif seen < 1:
                            self._log_event(f"[MAKER {coin}] #{trade_id} no fill in "
                                            f"{self.maker_wait_secs:.0f}s — canceled")
                        break
                    if time.time() >= deadline:
                        try:
                            self._kalshi.cancel_order(order_id)
                        except Exception:
                            pass
                        cancelled = True      # one last poll catches a race fill
                        time.sleep(1.0)
                        continue
                    time.sleep(max(1.0, self.unwind_wait_poll))
            except Exception as e:
                self._log_event(f"[MAKER {coin}] #{trade_id} watcher error: {e} "
                                f"(hedged {hedged}/{seen}) — canceling order")
                # Best-effort final reconcile: a fill that landed just before
                # the crash must still be hedged or unwound, not stranded.
                try:
                    f = self._kalshi.order_filled_count(kalshi_leg.ticker, order_id, qty)
                    if f is not None and min(int(f), qty) > hedged:
                        self._maker_hedge_fill(key, coin, poly, kalshi, opp,
                                               poly_leg, kalshi_leg,
                                               min(int(f), qty) - hedged, trade_id)
                except Exception:
                    pass
            finally:
                # ALWAYS release the pending slot and never leave the order
                # resting unwatched — a watcher crash must not strand it.
                if not cancelled:
                    try:
                        self._kalshi.cancel_order(order_id)
                    except Exception:
                        pass
                self._maker_open.discard((key, opp.direction))

        threading.Thread(target=loop, daemon=True).start()

    # ------------------------------------------------------------------
    def execute(self, opp: Opportunity, poly: Dict, kalshi: Dict) -> Dict:
        """Place both legs per ARB_ORDER_MODE (parallel | kalshi_first | poly_first),
        then keep the matched pairs, sweep any resting Kalshi order, and UNWIND any
        orphan (sell it back) → never left holding a naked leg."""
        key = self._key(poly, kalshi)

        trade_id = uuid.uuid4().hex[:6]
        coin = (poly.get("coin") or kalshi.get("coin") or "?").upper()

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
                if self._maker_priced:
                    # The gate priced this opp as a maker OPEN, but the box
                    # flipped to a completion in between (an async maker credit
                    # landed). Completing executes as TAKER — acting on the
                    # maker-priced edge would be a phantom. Skip; the next tick
                    # re-gates it with taker prices.
                    self._reject("box_changed", "maker-priced opp became a completion")
                    return {"poly": {"status": "SKIPPED (box changed — re-gating)"},
                            "kalshi": {"status": "SKIPPED (box changed)"},
                            "filled": 0, "trade_id": trade_id}
                # Gap reversed → realize the locked profit. Preferred: SELL the
                # held pair (same profit, capital back NOW — see box_exit_sell);
                # fallback / default: COMPLETE the box by buying the opposite
                # pair, routed through the unified hedge path so it shares
                # `locked` state with the near-expiry hedge (no double-buy) and
                # gets the same per-leg guards. defensive=False → complete fully.
                exposed = box["PY_KN"] - box["PN_KY"]
                secs = self._secs_to_close(poly, kalshi) or 9999
                if (self.box_exit_sell and secs > self.box_force_secs
                        and self._sell_close(key, coin, poly, kalshi, exposed, opp, secs)):
                    return {"poly": {"status": "box-exit (held pair SOLD — see EXIT log)"},
                            "kalshi": {"status": "box-exit"},
                            "filled": 0, "trade_id": trade_id}
                self._hedge_box(key, coin, poly, kalshi, exposed, secs, defensive=False)
                return {"poly": {"status": "box-complete (see HEDGE log)"},
                        "kalshi": {"status": "box-complete"},
                        "filled": 0, "trade_id": trade_id}
            # Open new exposure, but never let it exceed the cap (not even by 1).
            secs = self._secs_to_close(poly, kalshi)
            cap = self._box_cap(key, poly, kalshi, secs)   # live-BTC scaler
            headroom = cap - (-net_opp)                     # cap − current one-sided exposure
            if headroom < 1:
                self._reject("box_full", f"{opp.direction} at cap {cap}")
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

        # Balance is checked ONCE per 15-minute window (when the market rolls over
        # — see refresh_balance_if_new_window), NOT per order. So there's no
        # balance API call here. If that window-level check paused the bot, don't
        # place anything for the rest of this window.
        if self.paused and not self.dry_run:
            self._reject("no_balance", self.pause_reason)
            return {"poly": {"status": f"SKIPPED (paused — {self.pause_reason})"},
                    "kalshi": {"status": "SKIPPED (paused — insufficient balance)"},
                    "filled": 0, "trade_id": trade_id}

        # Per-trade affordability (TTL-cached balance reads — no API call per
        # tick). The window-level check alone reserves for ONE trade; a drained
        # balance mid-window otherwise slips through: Poly fills, Kalshi rejects
        # insufficient_balance → naked Poly.
        if not self.dry_run:
            ok, why = self._ensure_balances(poly_leg, kalshi_leg, qty)
            if not ok:
                self._reject("no_balance", why)
                return {"poly": {"status": f"SKIPPED (no balance — {why})"},
                        "kalshi": {"status": "SKIPPED (no balance)"},
                        "filled": 0, "trade_id": trade_id}

        # A maker order for this window+direction is already resting → reject
        # BEFORE the open-budget increment below, or a single 20s resting order
        # would burn the whole ARB_MAX_ORDERS budget in a few ticks.
        if self.kalshi_maker and (key, opp.direction) in self._maker_open:
            self._reject("maker_pending", f"{opp.direction} maker order already resting")
            return {"poly": {"status": "SKIPPED (maker order already resting)"},
                    "kalshi": {"status": "SKIPPED (maker_pending)"},
                    "filled": 0, "trade_id": trade_id}

        # Count this placement attempt toward the per-window cap NOW (before
        # placing), so even a string of Kalshi failures can't churn out orders
        # every tick — capped at ARB_MAX_ORDERS attempts per window.
        if self.box_mode:
            self._box_opens[key] = self._box_opens.get(key, 0) + 1

        # MAKER path: rest the Kalshi lead post-only and hedge each fill on Poly
        # as it lands (async watcher). Bookkeeping happens per fill in the
        # watcher; return EARLY so the standard reconcile below can't sweep
        # (cancel) our own deliberately-resting order.
        if self.kalshi_maker:
            return self._place_kalshi_maker(key, coin, poly, kalshi, opp,
                                            poly_leg, kalshi_leg, qty, trade_id)

        # Place BOTH legs per ARB_ORDER_MODE (parallel | kalshi_first | poly_first):
        #   parallel     — fire together (no inter-leg drift; most reliable "buy both")
        #   kalshi_first — buy Kalshi, then Poly only if Kalshi filled
        #   poly_first   — buy Poly, then Kalshi only if Poly filled
        # All three return the same tuple; the reconcile/unwind below is shared.
        if self.order_mode == "kalshi_first":
            poly_res, poly_shares, kalshi_res, kfilled = self._place_kalshi_first(poly_leg, kalshi_leg, qty)
        elif self.order_mode == "poly_first":
            poly_res, poly_shares, kalshi_res, kfilled = self._place_poly_first(poly_leg, kalshi_leg, qty)
        else:
            poly_res, poly_shares, kalshi_res, kfilled = self._place_parallel(poly_leg, kalshi_leg, qty)
        poly_status   = poly_res.get("status", "?")
        kalshi_status = kalshi_res.get("status", "?")
        poly_filled   = int(math.floor(poly_shares))

        # Keep matched pairs; unwind whichever leg over-filled (only one can, since
        # matched = min). Both fill → matched; otherwise the orphan is sold back.
        matched   = min(poly_filled, kfilled)
        pair_done = matched >= 1
        rec_qty   = matched if matched > 0 else qty

        # Backstop (UNWIND MODE ONLY): make SURE no Kalshi order is left RESTING on
        # the book — it could fill later and re-create a naked leg after we've
        # already sold the filled side back. Covers a timed-out remainder-cancel or
        # an order id lost to a request error. In NON-unwind mode we deliberately
        # do NOT cancel: the filled leg is kept, and the unfilled order is left
        # resting so it can still fill later and complete the pair.
        # Only sweep when Kalshi did NOT cleanly fully fill (status != PLACED) — a
        # full fill leaves nothing resting, so sweeping every trade just burns API
        # calls (429 risk). This still covers every risky case: a partial/unfilled
        # order, OR an order id lost to a request error (status ERROR), both of
        # which are ≠ PLACED.
        monitor_launched = False
        if poly_filled > matched:
            # UNWIND mode + wait enabled + a resting Kalshi order → watch it for
            # unwind_wait_secs; unwind the naked Poly at market only if it STILL
            # hasn't completed the hedge. Otherwise (no wait, or nothing resting)
            # use the normal immediate handling.
            if (self.unwind_naked and self.unwind_wait_secs > 0
                    and kalshi_status in ("RESTING", "PARTIAL")
                    and kalshi_res.get("order_id")):
                self._wait_then_unwind(coin, key, opp.direction, kalshi_leg, kalshi_res,
                                       poly_leg, poly_res, poly_filled, qty, matched,
                                       self._secs_to_close(poly, kalshi))
                monitor_launched = True
            else:
                self._unwind_naked_poly(coin, poly_leg, poly_filled - matched, poly_filled, kfilled,
                                        buy_res=poly_res)

        # Backstop: cancel any resting Kalshi the wait-monitor did NOT take over —
        # covers non-wait unwind mode AND wait mode when no naked-Poly monitor fired
        # (an orphan resting remainder must not fill later → naked leg). A clean full
        # fill (PLACED) leaves nothing resting, so skip it (429 risk).
        if (self.kalshi_market and self.unwind_naked and kalshi_status != "PLACED"
                and not monitor_launched):
            try:
                ncx = self._kalshi.cancel_resting(kalshi_leg.ticker)
                if ncx:
                    self._log_event(f"[CANCEL-KALSHI {coin}] swept {ncx} resting order(s) on "
                                    f"{kalshi_leg.ticker}")
            except Exception:
                pass
        if kfilled > matched:
            self._unwind_naked_kalshi(coin, kalshi_leg, kfilled - matched, poly_filled, kfilled,
                                      buy_res=kalshi_res)

        # Credit the box tally only with the matched pairs (both legs on).
        box_note = ""
        if self.box_mode and pair_done:
            with self._box_lock:
                box[opp.direction] += matched
            boxed   = min(box["PY_KN"], box["PN_KY"])
            exposed = abs(box["PY_KN"] - box["PN_KY"])
            # Live disagreement exposure: every one-sided (un-boxed) pair in THIS
            # window shares the same close-vs-start outcome, so they all swing
            # together — ≈ $1 per pair if the platforms split. boxed pairs are
            # risk-free ($2 locked). This is the $ you'd lose if this window
            # disagrees unfavorably, against your box_max_open × $1 budget.
            split_risk = exposed * 1.0
            budget = self._box_cap(key, poly, kalshi,
                                   self._secs_to_close(poly, kalshi)) * 1.0
            box_note = (f"box [{box_action}]: boxed={boxed} (risk-free)  "
                        f"exposed={exposed} ({'PY_KN' if box['PY_KN']>box['PN_KY'] else 'PN_KY'})  "
                        f"→ window-split risk ±${split_risk:,.0f} of ${budget:,.0f} budget "
                        f"({100*split_risk/budget if budget else 0:.0f}% used)")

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

    def _unwind_loss_str(self, platform: str, buy_res: Dict, sell_res: Dict,
                         sold: int, buy_count: int) -> str:
        """Realized loss of an unwind round-trip for the `sold` contracts:
        what they cost to BUY minus what selling them back returned (incl. fees).
        Returns ' | loss ≈ $X (bought @a → sold @b)' or '' if prices unknown."""
        if sold <= 0:
            return ""
        if platform == "kalshi":
            bp = _kalshi_fill_price(buy_res)
            sp = _kalshi_fill_price(sell_res)
            if bp is None or sp is None:
                return ""
            buy_fee_per = (_kalshi_fee_dollars(buy_res) / buy_count) if buy_count else 0.0
            loss = sold * (bp - sp) + sold * buy_fee_per + _kalshi_fee_dollars(sell_res)
        else:  # poly (fees ≈ 0)
            bp = _poly_fill_price(buy_res)
            sp = _poly_sell_price(sell_res)
            if bp is None or sp is None:
                return ""
            loss = sold * (bp - sp)
        return f"  | loss ≈ ${loss:.4f} (bought @{bp:.3f} → sold @{sp:.3f}, incl. fees)"

    def _log_event(self, msg: str) -> None:
        """Insert a one-liner into the live log + persist it to arb_trades.txt."""
        self.log_lines.insert(0, msg)
        self.log_lines = self.log_lines[:30]
        try:
            ts = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(f"!! {ts} {msg}\n\n")
        except OSError:
            pass

    def _unwind_naked_poly(self, coin: str, poly_leg: Leg, naked: int,
                           poly_filled: int, kfilled: int, buy_res: Dict = None,
                           wait_order: tuple = None, on_late=None) -> None:
        """Poly over-filled vs Kalshi → SELL the unmatched Poly back. BUT Poly
        shares aren't sellable the instant after buying — the buy must settle
        on-chain first (selling immediately gives 'balance: 0'). So we retry the
        sell in a BACKGROUND thread with backoff, instead of failing once and
        leaving it naked. Doesn't block the trading loop.

        wait_order=(ticker, order_id, secs_left): if given and unwind-wait is on,
        FIRST watch that resting Kalshi order for up to unwind_wait_secs (capped at
        the window close). Each contract it fills hedges one naked Poly — credited
        via on_late(n) — shrinking the unwind; only the STILL-naked remainder is
        sold. This is what makes ARB_UNWIND_WAIT_SECS apply to box completions."""
        if not self.unwind_naked:
            self._log_event(f"[NAKED-POLY {coin}] {naked} Poly {poly_leg.side.upper()} UNHEDGED "
                            f"(ARB_UNWIND_NAKED=0). poly {poly_filled}/kalshi {kfilled}.")
            return

        def _bg():
            nonlocal naked
            # Optional: wait for a RESTING Kalshi order to complete the hedge before
            # selling — so we unwind only what truly can't be hedged.
            if wait_order and self.unwind_wait_secs > 0:
                tkr, oid, secs_left = wait_order
                init_rem = self._kalshi.order_remaining(tkr, oid)
                credited = 0
                cap = max(0.0, (secs_left if secs_left is not None else 9999) - 10.0)
                deadline = time.time() + min(self.unwind_wait_secs, cap)
                while time.time() < deadline and naked > 0:
                    time.sleep(self.unwind_wait_poll)
                    rem = self._kalshi.order_remaining(tkr, oid)
                    if rem is None:
                        continue
                    if init_rem is None:
                        init_rem = rem
                    new = min(naked, max(0, (init_rem - rem) - credited))   # newly hedged
                    if new > 0:
                        naked -= new; credited += new
                        if on_late:
                            try: on_late(new)
                            except Exception: pass
                    if naked <= 0 or rem == 0:
                        break
                try: self._kalshi.cancel_order(oid)        # stop further fills; no-op if filled/gone
                except Exception: pass
                rem = self._kalshi.order_remaining(tkr, oid)   # final reconcile post-cancel
                if rem is not None and init_rem is not None:
                    new = min(naked, max(0, (init_rem - rem) - credited))
                    if new > 0:
                        naked -= new; credited += new
                        if on_late:
                            try: on_late(new)
                            except Exception: pass
                if naked <= 0:
                    self._log_event(f"[UNWIND-WAIT {coin}] resting Kalshi completed the hedge "
                                    f"({credited}) → no Poly unwind ✓")
                    return
                self._log_event(f"[UNWIND-WAIT {coin}] {self.unwind_wait_secs:.0f}s wait elapsed "
                                f"({credited} late-hedged) → unwinding {naked} still-naked Poly "
                                f"{poly_leg.side.upper()} @ market")

            for delay in (3.0, 4.0, 5.0, 6.0):    # wait for the buy to settle, then retry
                time.sleep(delay)
                res = {}
                try:
                    res = self._poly.place_fok_sell(
                        token_id=poly_leg.token_id, shares=naked, min_price=0.01, label="unwind")
                    sold = int(math.floor(float(res.get("filled_size") or 0)))
                except Exception:
                    sold = 0
                if sold >= naked:
                    loss = self._unwind_loss_str("poly", buy_res, res, sold, poly_filled)
                    self._log_event(f"[UNWIND-POLY {coin}] sold {sold}/{naked} naked Poly "
                                    f"{poly_leg.side.upper()} back → FLAT ✓ (after settlement){loss}")
                    return
            self._log_event(f"[UNWIND-POLY {coin}] could NOT flatten {naked} naked Poly "
                            f"{poly_leg.side.upper()} after retries — FLATTEN MANUALLY "
                            f"(poly {poly_filled}/kalshi {kfilled})")

        threading.Thread(target=_bg, daemon=True).start()

    def _wait_then_unwind(self, coin: str, key, direction: str, kalshi_leg: Leg,
                          kalshi_res: Dict, poly_leg: Leg, poly_res: Dict,
                          poly_filled: int, qty: int, matched: int,
                          secs_left: Optional[float]) -> None:
        """UNWIND mode: a Kalshi order is RESTING (Poly filled, Kalshi under-filled).
        Watch it for unwind_wait_secs (but never past the window close). If it
        completes the hedge, CANCEL it (no over-fill), credit the late pairs, and
        sell back any over-fill. If it still hasn't filled, cancel + unwind the
        remaining naked Poly at market (a guaranteed exit). Background thread."""
        order_id = kalshi_res.get("order_id")
        ticker   = kalshi_leg.ticker

        def _credit_late(kf):
            late = min(poly_filled, kf) - matched
            if self.box_mode and late > 0 and key in self._box:
                self._box[key][direction] += late      # the resting order completed these pairs

        def _finish_hedged(kf, where):
            try:
                self._kalshi.cancel_order(order_id)      # stop further fills → no over-hedge
            except Exception:
                pass
            _credit_late(kf)
            excess = max(0, kf - poly_filled)            # parallel-mode over-fill past the Poly
            if excess > 0:
                self._unwind_naked_kalshi(coin, kalshi_leg, excess, poly_filled, kf,
                                          buy_res=kalshi_res)
            self._log_event(f"[UNWIND-WAIT {coin}] Kalshi filled {kf}/{poly_filled} {where} → hedged, "
                            f"no Poly unwind ✓" + (f" (sold {excess} over-fill back)" if excess else ""))

        def _bg():
            # Never wait past the window close — leave a ~10s margin so the unwind
            # itself still has liquidity to flatten the Poly.
            cap = max(0.0, (secs_left if secs_left is not None else 9999) - 10.0)
            deadline = time.time() + min(self.unwind_wait_secs, cap)
            while time.time() < deadline:
                time.sleep(self.unwind_wait_poll)
                kf = self._kalshi.order_filled_count(ticker, order_id, qty)
                if kf is not None and kf >= poly_filled:
                    _finish_hedged(kf, "in time")
                    return
            # Deadline → re-read; a late fill can still have completed the hedge.
            kf = self._kalshi.order_filled_count(ticker, order_id, qty)
            if kf is not None and kf >= poly_filled:
                _finish_hedged(kf, "at deadline")
                return
            try:
                self._kalshi.cancel_order(order_id)          # safe: no-op if already gone
            except Exception:
                pass
            khedged = kf if kf is not None else matched      # be conservative if unreadable
            _credit_late(khedged)
            naked = poly_filled - khedged
            if naked < 1:
                self._log_event(f"[UNWIND-WAIT {coin}] Kalshi filled {khedged}/{poly_filled} by "
                                f"deadline → hedged, nothing to unwind ✓")
                return
            self._log_event(f"[UNWIND-WAIT {coin}] no Kalshi fill in time → "
                            f"cancel resting + unwind {naked} naked Poly {poly_leg.side.upper()} @ market")
            self._unwind_naked_poly(coin, poly_leg, naked, poly_filled, khedged, buy_res=poly_res)

        threading.Thread(target=_bg, daemon=True).start()

    def _unwind_naked_kalshi(self, coin: str, kalshi_leg: Leg, naked: int,
                             poly_filled: int, kfilled: int, buy_res: Dict = None) -> int:
        """Kalshi filled but Poly under-filled afterwards → `naked` unhedged
        Kalshi contracts. SELL them back so no naked leg remains ("both or
        neither"). We sell into the resting bids (the side that existed when we
        bought), so it usually flattens; it costs ~the Kalshi spread. Returns the
        contracts sold; flags loudly if unwind is off or the sell can't flatten."""
        sold = 0
        if self.unwind_naked:
            res = {}
            try:
                res = self._kalshi.place_market_sell(
                    ticker=kalshi_leg.ticker, side=kalshi_leg.side, count=naked,
                    min_price_cents=1, label="unwind")
                sold = int(res.get("filled", 0))
            except Exception:
                sold = 0
            flat = sold >= naked
            loss = self._unwind_loss_str("kalshi", buy_res, res, sold, kfilled)
            msg = (f"[UNWIND-KALSHI {coin}] poly {poly_filled}/kalshi {kfilled} — sold "
                   f"{sold}/{naked} naked Kalshi {kalshi_leg.side.upper()} back"
                   + ("  → FLAT ✓" if flat else f"  → STILL NAKED {naked - sold}!")
                   + loss)
        else:
            msg = (f"[NAKED-KALSHI {coin}] {naked} Kalshi {kalshi_leg.side.upper()} UNHEDGED "
                   f"(ARB_UNWIND_NAKED=0). poly {poly_filled}/kalshi {kfilled}.")
        self._log_event(msg)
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

        poly_price   = min(0.99, poly_leg.ask +
                           self._leg_slip("poly", completing=self.order_mode == "kalshi_first"))
        poly_need    = max(POLY_MIN_USDC, qty * poly_price)
        # Reserve the WORST-CASE Kalshi spend — the order's limit is ask + the
        # exact buffer _place_leg will use (incl. the completing floor in
        # poly_first). Under-reserving here lets the gate pass, Poly fill, then
        # Kalshi reject for funds → naked Poly. Maker lead: pays exactly its
        # posted bid (leg.ask is already the maker price) — no buffer.
        kalshi_slip  = 0.0 if self.kalshi_maker else \
            self._leg_slip("kalshi", completing=self.order_mode == "poly_first")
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

    def refresh_balance_if_new_window(self, pby: Dict, kby: Dict) -> None:
        """Balance check ONCE per 15-minute window, on ROLLOVER — not per order.

        Called every tick by the monitor. It only does work when the set of live
        market windows changes (a new 15m market). On a rollover it refreshes both
        wallets and decides whether there's enough to trade THIS window (pausing
        if not); during the window, execute() just trusts that pause state and
        places orders with no balance API call.

        Funding check is sized for one trade at the configured size and a
        representative leg price (legs of a $1 instrument run ~0.3–0.7; we reserve
        a conservative 0.70/contract so a normal trade is covered)."""
        if self.dry_run:
            return
        keys = frozenset(self._key(p, kby.get(c))
                         for c, p in pby.items() if p and kby.get(c))
        if not keys or keys == self._bal_window_keys:
            return                                  # same window(s) — already checked
        self._refresh_balances(force=True)          # the only balance API call now

        # If the balance read FAILED (Kalshi unknown), pause but DON'T commit the
        # window key — so the next tick RETRIES instead of staying stuck (paused)
        # for the whole 15-minute window on a transient API blip.
        if self._bal_kalshi_cents is None:
            self.paused, self.pause_reason = True, "kalshi balance unknown (window check)"
            self._reject("no_balance", self.pause_reason)
            return
        self._bal_window_keys = keys                # commit only after a good read

        # Balances are known here (Kalshi confirmed non-None above).
        kalshi_bal = self._bal_kalshi_cents / 100.0
        poly_bal   = self._bal_poly_usdc
        bal_str = (f"Poly ${poly_bal:.2f}" if poly_bal is not None else "Poly $?") \
                  + f"  |  Kalshi ${kalshi_bal:.2f}"

        qty = self.contracts if self.bet_usdc <= 0 else max(1, math.ceil(self.bet_usdc / 0.5))
        rep_price_c  = 70                            # ~0.70/contract representative leg cost
        poly_need    = max(POLY_MIN_USDC, qty * rep_price_c / 100.0)
        kalshi_need  = qty * rep_price_c + estimate_fee_cents(rep_price_c, qty)   # cents

        reasons = []
        if self._bal_kalshi_cents < kalshi_need:
            reasons.append(f"kalshi ${kalshi_bal:.2f}<${kalshi_need/100:.2f}")
        if poly_bal is not None and poly_bal < poly_need:
            reasons.append(f"poly ${poly_bal:.2f}<${poly_need:.2f}")

        # Always log the balances on a new 15m window (whether OK or paused).
        if reasons:
            self.paused, self.pause_reason = True, "; ".join(reasons) + " (window check)"
            self._reject("no_balance", self.pause_reason)
            self._log_event(f"[BALANCE] new 15m window — {bal_str}  → PAUSED ({self.pause_reason})")
        else:
            was_paused = self.paused
            self.paused, self.pause_reason = False, ""
            self._log_event(f"[BALANCE] new 15m window — {bal_str}  → OK"
                            + ("  (resumed)" if was_paused else ""))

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
        if self._maker_priced:
            # Maker fill: no taker formula. ARB_MAKER_FEE flat rate (0 today),
            # same p(1−p) shape if ever nonzero, rounded up like Kalshi does.
            # (_maker_priced — NOT kalshi_maker — so completion gates, which
            # execute as taker, keep the taker fee.)
            fee = (math.ceil(self.maker_fee * qty * kalshi_ask * (1 - kalshi_ask) * 100) / 100.0
                   if self.maker_fee > 0 else 0.0)
        else:
            fee = estimate_fee_cents(int(round(kalshi_ask * 100)), qty) / 100.0
        return round(qty * yes_leg.ask + qty * no_leg.ask + fee, 4)

    # ------------------------------------------------------------------
    def _leg_slip(self, platform: str, completing: bool = False) -> float:
        """Price buffer added to a leg's ask. The COMPLETING leg (placed second,
        after the other leg already filled) gets at least cover_slippage — at
        that point failing to fill costs an unwind or a naked ride, so we cross
        harder. The first leg keeps the tight normal buffer."""
        if platform == "poly":
            base = self.slippage
        else:
            # NOTE: no maker special-case here — the maker lead never goes
            # through _place_leg (it posts leg.ask directly, post-only), while
            # the box-HEDGE path does and must keep its full taker buffer.
            base = self.kalshi_max_slip if self.kalshi_market else self.slippage
        return max(base, self.cover_slippage) if completing else base

    def _place_leg(self, leg: Leg, qty: int, kalshi_book_ask: Optional[int] = None,
                   completing: bool = False) -> tuple:
        """Place one leg; return (result_dict, filled).

        `kalshi_book_ask` (cents): the live ask the WS-book gate just read for the
        Kalshi leg. Passed straight to the order so it doesn't re-fetch via REST
        and second-guess a gate that already approved the trade.

        `completing`: this leg is placed SECOND (the other leg already filled),
        so its buffer is floored at ARB_COVER_SLIPPAGE (see _leg_slip).

        For the Poly leg, `filled` is the ACTUAL shares bought (FAK can partial-
        fill), read from the order's filled_size — NOT the requested qty — so the
        caller hedges to what really filled. For the Kalshi leg `filled` is the
        requested count (its marketable limit fills fully or rejects).

        Order price = live ask + ARB_SLIPPAGE (how aggressively we cross the
        book). Capped at 0.99 / 99¢.
        """
        max_price = min(0.99, leg.ask + self._leg_slip(leg.platform, completing))
        if leg.platform == "poly":
            # Buy by EXACT share count, not USDC. A USDC-amount market order spends
            # the whole budget, so a cheaper-than-limit fill OVER-buys (wanted 4,
            # got 5.9) → leftover naked Poly that can't be sold back (unsettled).
            # A size-capped FAK limit buys at most `qty` shares. (The $1 Poly min is
            # guarded upstream by poly_min / box_leg_tiny before we reach here.)
            res = self._poly.place_fak_buy_shares(
                token_id=leg.token_id, shares=qty, max_price=max_price, label=f"{leg.role}",
            )
            if res.get("status") == "DRY-RUN":
                filled = float(qty)
            elif res.get("status") == "PLACED":
                filled = float(res.get("filled_size") or 0)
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
                res = self._kalshi.place_market_buy(
                    ticker=leg.ticker, side=leg.side, count=qty,
                    max_price_cents=int(round(max_price * 100)), label=f"{leg.role}",
                    book_ask_cents=kalshi_book_ask,
                    # KALSHI_FIRST is always immediate-or-cancel: Kalshi is the FIRST
                    # leg and Poly is sized to its fill, so a resting remainder could
                    # only fill later as a NAKED Kalshi — cancel it now regardless of
                    # the wait setting (the wait only helps the naked-Poly case, which
                    # kalshi_first can't produce). Otherwise cancel only when we'd
                    # unwind immediately; with unwind-wait on, leave it RESTING so it
                    # can still complete the hedge during the wait window.
                    cancel_remainder=(self.order_mode == "kalshi_first"
                                      or (self.unwind_naked and self.unwind_wait_secs <= 0)),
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

        def err_detail(res):
            # Only surface an ERROR (the fill price is shown separately below).
            err = res.get("error")
            return f"  — {str(err)[:160]}" if err else ""

        # SENT (the LIMIT price actually put on each order = ask + slippage, what we
        # were willing to pay) vs BOUGHT (the actual average fill price from the
        # order response). Also shows the original quote for reference.
        poly_leg   = opp.lead if opp.lead.platform == "poly" else opp.cover
        kalshi_leg = opp.lead if opp.lead.platform == "kalshi" else opp.cover
        poly_fill   = _poly_fill_price(poly_res)
        kalshi_fill = _kalshi_fill_price(kalshi_res)
        # The limit each order was SENT with — exactly what _place_leg uses
        # (the second-placed leg carries the completing floor; a maker lead
        # posts exactly leg.ask).
        poly_sent   = min(0.99, poly_leg.ask +
                          self._leg_slip("poly", completing=self.order_mode == "kalshi_first"))
        kslip       = 0.0 if self.kalshi_maker else \
            self._leg_slip("kalshi", completing=self.order_mode == "poly_first")
        kalshi_sent = min(0.99, kalshi_leg.ask + kslip)

        def px(leg, sent, fill):
            if fill is None:
                return f"sent ≤{sent:.3f}  →  bought  n/a   (quote {leg.ask:.3f})"
            return (f"sent ≤{sent:.3f}  →  bought {fill:.3f}"
                    f"   ({(sent - fill) * 100:.1f}¢ below limit; quote {leg.ask:.3f})")

        # Symmetric mode labels both legs equally ("leg") instead of lead/cover.
        l_lbl, c_lbl = ("leg ", "leg ") if self.symmetric else ("lead ", "cover")
        line = (
            f"[ENTRY #{trade_id}] {ts} | {coin} | qty={qty}"
            f"{'  (symmetric — both legs +EV)' if self.symmetric else ''}\n"
            f"    {l_lbl} = {opp.lead.platform}.{opp.lead.side} @ {opp.lead.ask:.2f}"
            f"   {c_lbl} = {opp.cover.platform}.{opp.cover.side} @ {opp.cover.ask:.2f}"
            f"   (net edge={net_edge*100:+.1f}¢/ct after fees)\n"
            f"    poly:   {mark(poly_status)} {poly_status:9} {px(poly_leg, poly_sent, poly_fill)}{err_detail(poly_res)}\n"
            f"    kalshi: {mark(kalshi_status)} {kalshi_status:9} {px(kalshi_leg, kalshi_sent, kalshi_fill)}{err_detail(kalshi_res)}\n"
            f"    cost ≈ ${cost:.2f} (at quoted)  →  payout $1.00/ct if both windows agree"
            + (f"\n    {box_note}" if box_note else "")
        )
        pf = f"{poly_fill:.2f}" if poly_fill is not None else "—"
        kf = f"{kalshi_fill:.2f}" if kalshi_fill is not None else "—"
        self.log_lines.insert(0, f"[ENTRY #{trade_id}] {coin} q{qty} "
                                 f"poly={mark(poly_status)}@{pf} kalshi={mark(kalshi_status)}@{kf} "
                                 f"cost≈${cost:.2f}"
                                 + (f"  | {box_note}" if box_note else ""))
        self.log_lines = self.log_lines[:30]
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n\n")
        except OSError:
            pass
