"""
Cross-Platform Prediction Market Arbitrage Calculator
======================================================
Platforms : Kalshi (YES) × Polymarket (NO)
Formula   : accounts for execution spread + taker/maker fees
Author    : generated for bot development
"""

from dataclasses import dataclass
from typing import Optional
import math


# ─────────────────────────────────────────────
#  Constants
# ─────────────────────────────────────────────

TAKER_RATE   = 0.07          # both platforms use same base rate
MAKER_MULT   = 0.25          # maker fee = taker × 0.25
MAKER_RATE   = TAKER_RATE * MAKER_MULT   # = 0.0175


# ─────────────────────────────────────────────
#  Data classes
# ─────────────────────────────────────────────

@dataclass
class MarketPrices:
    """Raw mid prices from order books (0.0 – 1.0)."""
    kalshi_yes:    float   # e.g. 0.81
    polymarket_yes: float  # e.g. 0.85


@dataclass
class ArbConfig:
    """Execution parameters."""
    spread:        float = 0.005   # one-way spread cost (0.5¢ each side → 1% total)
    kalshi_fee:    float = TAKER_RATE
    poly_fee:      float = TAKER_RATE
    capital:       float = 100.0   # total USDC to deploy


@dataclass
class ArbResult:
    """Full arbitrage calculation result."""
    # Execution prices (mid + spread)
    kalshi_exec:   float
    poly_no_exec:  float

    # Cost weights
    wK:  float
    wP:  float
    W:   float           # total weight — must be < 1 for arb

    # Position sizes
    kalshi_bet:    float  # USDC on Kalshi YES
    poly_bet:      float  # USDC on Polymarket NO

    # Shares
    kalshi_shares: float
    poly_shares:   float

    # Fees
    kalshi_fee_paid: float
    poly_fee_paid:   float
    total_fees:      float

    # Total cost
    total_cost:    float

    # Outcomes
    yes_wins_payout: float   # Kalshi YES resolves $1
    yes_wins_pnl:    float
    no_wins_payout:  float   # Polymarket NO resolves $1
    no_wins_pnl:     float

    # Summary
    worst_case_pnl:  float
    best_case_pnl:   float
    guaranteed_profit: float
    roi_pct:         float
    is_arb:          bool

    # Break-even spread
    breakeven_spread: float


# ─────────────────────────────────────────────
#  Core formula
# ─────────────────────────────────────────────

def calc_arb(prices: MarketPrices, cfg: ArbConfig) -> Optional[ArbResult]:
    """
    Calculate full arbitrage parameters.

    Strategy:
        Buy Kalshi YES  at (kalshi_yes + spread)
        Buy Polymarket NO at ((1 - polymarket_yes) + spread)

    Returns ArbResult, or None if inputs are invalid.
    """
    pK = prices.kalshi_yes
    pP = prices.polymarket_yes
    s  = cfg.spread
    fK = cfg.kalshi_fee
    fP = cfg.poly_fee
    T  = cfg.capital

    # Validate
    if not (0 < pK < 1 and 0 < pP < 1):
        return None
    if pP <= pK:
        # Need Polymarket YES > Kalshi YES for this leg direction
        return None

    # ── Execution prices ──────────────────────────────────────────────
    pK_exec = pK + s                   # Kalshi YES ask
    pP_exec = (1.0 - pP) + s          # Polymarket NO ask  (NO mid = 1-pP)

    if pK_exec >= 1.0 or pP_exec >= 1.0:
        return None

    # ── Cost weights ─────────────────────────────────────────────────
    # fee per dollar: fee = shares × fRate × p × (1-p)
    #               = (capital/p) × fRate × p × (1-p)
    #               = capital × fRate × (1-p)
    # total cost per dollar of capital = 1 + fRate × (1-p)
    # weight = exec_price × (1 + fRate × (1 - exec_price))

    wK = pK_exec * (1.0 + fK * (1.0 - pK_exec))
    wP = pP_exec * (1.0 + fP * (1.0 - pP_exec))
    W  = wK + wP

    is_arb = W < 1.0

    # ── Optimal bet sizes ────────────────────────────────────────────
    kalshi_bet = T * (wK / W)
    poly_bet   = T * (wP / W)

    # ── Shares ───────────────────────────────────────────────────────
    kalshi_shares = kalshi_bet / pK_exec
    poly_shares   = poly_bet   / pP_exec

    # ── Fees ─────────────────────────────────────────────────────────
    kalshi_fee_paid = kalshi_bet * fK * (1.0 - pK_exec)
    poly_fee_paid   = poly_bet   * fP * (1.0 - pP_exec)
    total_fees      = kalshi_fee_paid + poly_fee_paid

    # ── Total cost ───────────────────────────────────────────────────
    total_cost = kalshi_bet + poly_bet + total_fees

    # ── Outcome payouts ──────────────────────────────────────────────
    yes_wins_payout = kalshi_shares * 1.0    # Kalshi YES resolves $1
    yes_wins_pnl    = yes_wins_payout - total_cost

    no_wins_payout  = poly_shares * 1.0     # Polymarket NO resolves $1
    no_wins_pnl     = no_wins_payout - total_cost

    worst_case      = min(yes_wins_pnl, no_wins_pnl)
    best_case       = max(yes_wins_pnl, no_wins_pnl)
    guaranteed      = worst_case if is_arb else worst_case
    roi_pct         = (1.0 / W - 1.0) * 100.0

    # ── Break-even spread ─────────────────────────────────────────────
    # Find s* where W(s*) = 1 numerically
    breakeven_spread = _find_breakeven_spread(pK, pP, fK, fP)

    return ArbResult(
        kalshi_exec      = pK_exec,
        poly_no_exec     = pP_exec,
        wK               = wK,
        wP               = wP,
        W                = W,
        kalshi_bet       = kalshi_bet,
        poly_bet         = poly_bet,
        kalshi_shares    = kalshi_shares,
        poly_shares      = poly_shares,
        kalshi_fee_paid  = kalshi_fee_paid,
        poly_fee_paid    = poly_fee_paid,
        total_fees       = total_fees,
        total_cost       = total_cost,
        yes_wins_payout  = yes_wins_payout,
        yes_wins_pnl     = yes_wins_pnl,
        no_wins_payout   = no_wins_payout,
        no_wins_pnl      = no_wins_pnl,
        worst_case_pnl   = worst_case,
        best_case_pnl    = best_case,
        guaranteed_profit= guaranteed,
        roi_pct          = roi_pct,
        is_arb           = is_arb,
        breakeven_spread = breakeven_spread,
    )


def _w(pK, pP, fK, fP, s) -> float:
    """Compute W for a given spread s."""
    pK_e = pK + s
    pP_e = (1.0 - pP) + s
    wK   = pK_e * (1.0 + fK * (1.0 - pK_e))
    wP   = pP_e * (1.0 + fP * (1.0 - pP_e))
    return wK + wP


def _find_breakeven_spread(pK, pP, fK, fP, precision=1e-6) -> float:
    """Binary search for the spread where W = 1 (arb disappears)."""
    lo, hi = 0.0, 0.49
    if _w(pK, pP, fK, fP, lo) >= 1.0:
        return 0.0   # already no arb at zero spread
    if _w(pK, pP, fK, fP, hi) < 1.0:
        return hi    # arb survives even at extreme spread
    for _ in range(50):
        mid = (lo + hi) / 2
        if _w(pK, pP, fK, fP, mid) < 1.0:
            lo = mid
        else:
            hi = mid
        if hi - lo < precision:
            break
    return (lo + hi) / 2


# ─────────────────────────────────────────────
#  Sensitivity scanner
# ─────────────────────────────────────────────

def scan_spreads(prices: MarketPrices, cfg: ArbConfig,
                 spreads: list[float] = None) -> list[dict]:
    """
    Scan multiple spread values and return a table of results.
    Useful for understanding how spread erodes the edge.
    """
    if spreads is None:
        spreads = [0.000, 0.002, 0.003, 0.004, 0.005,
                   0.006, 0.007, 0.008, 0.010, 0.015]
    rows = []
    for s in spreads:
        c = ArbConfig(spread=s,
                      kalshi_fee=cfg.kalshi_fee,
                      poly_fee=cfg.poly_fee,
                      capital=cfg.capital)
        r = calc_arb(prices, c)
        if r is None:
            continue
        rows.append({
            "spread_pct":  round(s * 200, 2),   # one-way × 2 = round-trip %
            "W":           round(r.W, 6),
            "kalshi_bet":  round(r.kalshi_bet, 4),
            "poly_bet":    round(r.poly_bet, 4),
            "total_cost":  round(r.total_cost, 4),
            "yes_pnl":     round(r.yes_wins_pnl, 4),
            "no_pnl":      round(r.no_wins_pnl, 4),
            "worst_pnl":   round(r.worst_case_pnl, 4),
            "roi_pct":     round(r.roi_pct, 4),
            "is_arb":      r.is_arb,
        })
    return rows


def scan_gaps(kalshi_yes_range: list[float],
              poly_yes: float,
              cfg: ArbConfig) -> list[dict]:
    """
    Scan multiple Kalshi YES prices for a fixed Polymarket YES price.
    Shows which gap sizes produce arb.
    """
    rows = []
    for kY in kalshi_yes_range:
        prices = MarketPrices(kalshi_yes=kY, polymarket_yes=poly_yes)
        r = calc_arb(prices, cfg)
        if r is None:
            continue
        gap = round((poly_yes - kY) * 100, 1)
        rows.append({
            "kalshi_yes":  round(kY * 100, 1),
            "gap_cents":   gap,
            "W":           round(r.W, 6),
            "kalshi_bet":  round(r.kalshi_bet, 4),
            "poly_bet":    round(r.poly_bet, 4),
            "profit":      round(r.worst_case_pnl, 4),
            "roi_pct":     round(r.roi_pct, 4),
            "is_arb":      r.is_arb,
            "be_spread":   round(r.breakeven_spread * 200, 3),  # % round-trip
        })
    return rows


# ─────────────────────────────────────────────
#  Pretty printer
# ─────────────────────────────────────────────

def print_result(r: ArbResult, prices: MarketPrices, cfg: ArbConfig):
    SEP = "─" * 54
    print(f"\n{'═'*54}")
    print(f"  ARBITRAGE CALCULATOR  —  Kalshi YES × Polymarket NO")
    print(f"{'═'*54}")

    print(f"\n  INPUT PRICES (mid)")
    print(f"  {'Kalshi YES':<28} {prices.kalshi_yes*100:.2f}¢")
    print(f"  {'Polymarket YES':<28} {prices.polymarket_yes*100:.2f}¢")
    print(f"  {'Polymarket NO (mid)':<28} {(1-prices.polymarket_yes)*100:.2f}¢")
    print(f"  {'Gap':<28} {(prices.polymarket_yes - prices.kalshi_yes)*100:.2f}¢")

    print(f"\n  EXECUTION (after {cfg.spread*200:.1f}% round-trip spread)")
    print(f"  {'Kalshi YES exec price':<28} {r.kalshi_exec*100:.3f}¢")
    print(f"  {'Polymarket NO exec price':<28} {r.poly_no_exec*100:.3f}¢")

    print(f"\n  COST WEIGHTS")
    print(f"  {'wK (Kalshi leg)':<28} {r.wK:.6f}")
    print(f"  {'wP (Polymarket leg)':<28} {r.wP:.6f}")
    print(f"  {'W = wK + wP':<28} {r.W:.6f}  {'✓ < 1 → ARB' if r.is_arb else '✗ ≥ 1 → NO ARB'}")

    print(f"\n  POSITION SIZES  (total capital: ${cfg.capital:.2f})")
    print(SEP)
    print(f"  {'Leg':<22} {'Capital':>8}  {'Shares':>10}  {'Fee':>9}")
    print(SEP)
    print(f"  {'Kalshi YES':<22} ${r.kalshi_bet:>7.4f}  {r.kalshi_shares:>10.4f}  ${r.kalshi_fee_paid:>8.4f}")
    print(f"  {'Polymarket NO':<22} ${r.poly_bet:>7.4f}  {r.poly_shares:>10.4f}  ${r.poly_fee_paid:>8.4f}")
    print(SEP)
    print(f"  {'TOTAL':<22} ${r.total_cost:>7.4f}  {'':>10}  ${r.total_fees:>8.4f}")

    print(f"\n  OUTCOME SCENARIOS")
    print(SEP)
    print(f"  {'Scenario':<20} {'Payout':>9}  {'P&L':>9}  {'ROI':>8}")
    print(SEP)
    yes_roi = (r.yes_wins_pnl / r.total_cost) * 100
    no_roi  = (r.no_wins_pnl  / r.total_cost) * 100
    print(f"  {'YES wins (Kalshi)':<20} ${r.yes_wins_payout:>8.4f}  ${r.yes_wins_pnl:>+8.4f}  {yes_roi:>+7.3f}%")
    print(f"  {'NO wins (Polymarket)':<20} ${r.no_wins_payout:>8.4f}  ${r.no_wins_pnl:>+8.4f}  {no_roi:>+7.3f}%")

    print(f"\n  SUMMARY")
    print(f"  {'Worst case P&L':<28} ${r.worst_case_pnl:>+.4f}")
    print(f"  {'Best case P&L':<28} ${r.best_case_pnl:>+.4f}")
    print(f"  {'Guaranteed profit':<28} ${r.guaranteed_profit:>+.4f}")
    print(f"  {'ROI on capital':<28} {r.roi_pct:>+.4f}%")
    print(f"  {'Break-even spread':<28} {r.breakeven_spread*200:.3f}% round-trip")
    print(f"  {'True arbitrage':<28} {'YES ✓' if r.is_arb else 'NO ✗'}")
    print(f"{'═'*54}\n")


def print_table(rows: list[dict], title: str = ""):
    if not rows:
        print("  (no results)")
        return
    if title:
        print(f"\n  {title}")
    keys = list(rows[0].keys())
    widths = {k: max(len(str(k)), max(len(str(r[k])) for r in rows)) for k in keys}
    header = "  " + "  ".join(str(k).rjust(widths[k]) for k in keys)
    print(f"\n{header}")
    print("  " + "─" * (sum(widths.values()) + 2 * len(keys)))
    for row in rows:
        line = "  " + "  ".join(str(row[k]).rjust(widths[k]) for k in keys)
        print(line)
    print()


# ─────────────────────────────────────────────
#  Main — example run
# ─────────────────────────────────────────────

if __name__ == "__main__":

    # ── Example 1: your specific case ────────────────────────────────
    prices = MarketPrices(kalshi_yes=0.81, polymarket_yes=0.85)
    cfg    = ArbConfig(spread=0.005, kalshi_fee=TAKER_RATE,
                       poly_fee=TAKER_RATE, capital=100.0)

    result = calc_arb(prices, cfg)
    if result:
        print_result(result, prices, cfg)
    else:
        print("Invalid inputs or arb not computable.")

    # ── Example 2: maker fees (both sides) ───────────────────────────
    print("\n  [Maker fees — same prices]\n")
    cfg_maker = ArbConfig(spread=0.005, kalshi_fee=MAKER_RATE,
                          poly_fee=0.0, capital=100.0)
    r2 = calc_arb(prices, cfg_maker)
    if r2:
        print_result(r2, prices, cfg_maker)

    # ── Example 3: spread sensitivity scan ───────────────────────────
    rows_spread = scan_spreads(prices, cfg)
    print_table(rows_spread, "SPREAD SENSITIVITY  (Poly=85¢, Kalshi=81¢, $100, taker)")

    # ── Example 4: gap scan (Poly fixed at 85¢) ──────────────────────
    kal_range = [i/100 for i in range(70, 85)]
    rows_gap = scan_gaps(kal_range, poly_yes=0.85, cfg=cfg)
    print_table(rows_gap, "GAP SCAN  (Poly YES=85¢, spread=1%, $100, taker)")

    # ── Example 5: quick API-style call ──────────────────────────────
    print("  QUICK CALL EXAMPLE")
    print("  " + "─"*40)
    r3 = calc_arb(
        MarketPrices(kalshi_yes=0.78, polymarket_yes=0.85),
        ArbConfig(spread=0.004, capital=250.0)
    )
    if r3:
        print(f"  Kalshi bet  : ${r3.kalshi_bet:.2f}")
        print(f"  Poly bet    : ${r3.poly_bet:.2f}")
        print(f"  Guaranteed  : ${r3.guaranteed_profit:.4f}")
        print(f"  ROI         : {r3.roi_pct:.3f}%")
        print(f"  Is arb?     : {r3.is_arb}")
        print(f"  Max spread  : {r3.breakeven_spread*200:.3f}% before arb dies\n")
