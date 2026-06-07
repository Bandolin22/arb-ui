#!/usr/bin/env python3
"""
Simultaneous-purchase test harness — Kalshi + Polymarket.

Fires ONE Kalshi buy and ONE Polymarket buy for the SAME direction (up/down) on
the current BTC 15-minute market, using the live credentials in .env, and reports
exactly what filled, at what price, and the TIMING (so you can see whether the two
legs really land together).

⚠️  THIS PLACES REAL ORDERS on both platforms. Keep SHARES tiny while testing.
    It does NOT unwind afterwards — flatten any one-sided fill manually.

Configure below (or pass on the command line):
    python test_simul_buy.py <shares> <up|down> <kalshi_first|poly_first|parallel>
"""

# ── parameters ────────────────────────────────────────────────────────────────
SHARES    = 2            # contracts/shares to buy on EACH leg
DIRECTION = "up"         # "up"  → buy YES on both;  "down" → buy NO on both
METHOD    = "parallel"   # "kalshi_first" | "poly_first" | "parallel"
COIN      = "btc"
KALSHI_SLIP_C = 10       # Kalshi limit = best ask + this (cents)
POLY_SLIP     = 0.08     # Poly limit   = best ask + this (dollars)
# ──────────────────────────────────────────────────────────────────────────────

import sys
import time
import threading

from dotenv import load_dotenv
load_dotenv(".env")

from kalshi_client import KalshiClient, KALSHI_BASE
from kalshi_orders import KalshiOrderClient
import polymarket_client
from polymarket_orders import PolyOrderClient


def poly_fill_price(resp: dict):
    """Average Poly fill price (dollars) = USDC spent / shares received.
    For a BUY: makingAmount = USDC given, takingAmount = shares received."""
    try:
        making = float((resp or {}).get("makingAmount") or 0)
        taking = float((resp or {}).get("takingAmount") or 0)
        return (making / taking) if taking else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def kalshi_fill_price(ko: KalshiOrderClient, ticker: str, order_id: str, side: str):
    """Weighted-average Kalshi fill price (dollars) for an order, from
    /portfolio/fills. Returns (avg_price, total_contracts)."""
    pf = "yes_price_dollars" if side == "yes" else "no_price_dollars"
    for _ in range(4):                       # fills can take a moment to register
        try:
            r = ko._session.get(f"{KALSHI_BASE}/portfolio/fills",
                                params={"ticker": ticker, "limit": 50}, timeout=10)
            fills = r.json().get("fills", []) if r.ok else []
        except Exception:
            fills = []
        ct = cost = 0.0
        for f in fills:
            if order_id and f.get("order_id") != order_id:
                continue
            try:
                c = float(f.get("count_fp") or f.get("count") or 0)
                p = float(f.get(pf))
            except (TypeError, ValueError):
                continue
            ct += c; cost += c * p
        if ct > 0:
            return (cost / ct, ct)
        time.sleep(0.5)
    return (None, 0.0)


def poly_best_ask(po: PolyOrderClient, token_id: str):
    """Best (lowest) ask for a Poly token via the CLOB order book, or None."""
    try:
        ob = po._client.get_order_book(token_id)
        asks = getattr(ob, "asks", None) or []
        prices = [float(a.price) for a in asks if a.price is not None]
        return min(prices) if prices else None
    except Exception as e:
        print(f"   (poly book fetch failed: {e})")
        return None


def main() -> None:
    shares    = int(sys.argv[1]) if len(sys.argv) > 1 else SHARES
    direction = (sys.argv[2] if len(sys.argv) > 2 else DIRECTION).lower()
    method    = (sys.argv[3] if len(sys.argv) > 3 else METHOD).lower()
    assert direction in ("up", "down"), "direction must be up|down"
    assert method in ("kalshi_first", "poly_first", "parallel"), \
        "method must be kalshi_first|poly_first|parallel"

    kside  = "yes" if direction == "up" else "no"     # Kalshi side
    p_key  = "yes_token_id" if direction == "up" else "no_token_id"

    # ── 1) find the current 15m market on each platform ──────────────────────
    print(f"\nFinding current {COIN.upper()} 15m markets…")
    kc = KalshiClient.from_env()
    kmkts = kc.fetch_15m_markets([COIN])
    if not kmkts:
        print("✗ no Kalshi market found"); return
    km = kmkts[0]
    kticker = km.get("ticker")

    pmkts = polymarket_client.fetch_15m_markets([COIN])
    if not pmkts:
        print("✗ no Polymarket market found"); return
    pm = pmkts[0]
    ptoken = pm.get(p_key)
    if not ptoken:
        print(f"✗ Poly {p_key} not available (token ids didn't populate)"); return

    print(f"  Kalshi:  {kticker}   (buy {kside.upper()})")
    print(f"  Poly:    {pm.get('id')}   token …{ptoken[-8:]}   (buy {direction.upper()})")

    # ── 2) live order clients ────────────────────────────────────────────────
    ko = KalshiOrderClient.from_env(dry_run=False)
    po = PolyOrderClient.from_env(dry_run=False)
    if not ko.ready:
        print("✗ Kalshi auth not ready (check KALSHI_KEY_ID / KALSHI_PRIVATE_KEY)"); return
    if not po.ready:
        print("✗ Poly client not ready (check PK / FUNDER_ADDRESS / SIGNATURE_TYPE)"); return

    # ── 3) read live asks → sane limit prices ────────────────────────────────
    k_ask = ko._best_ask_cents(kticker, kside)        # cents
    if k_ask is None:
        print(f"✗ no Kalshi {kside.upper()} liquidity right now"); return
    k_cap = max(1, min(99, k_ask + KALSHI_SLIP_C))

    p_ask = poly_best_ask(po, ptoken)
    p_lim = round(min(0.99, (p_ask if p_ask is not None else 0.90) + POLY_SLIP), 2)

    print(f"\n  Kalshi {kside.upper()} best ask {k_ask}¢ → limit ≤{k_cap}¢")
    print(f"  Poly   best ask {p_ask}      → limit ≤{p_lim}")

    # ── 4) confirm (real money) ──────────────────────────────────────────────
    print(f"\n⚠️  About to BUY {shares} {direction.upper()} on BOTH platforms "
          f"({method}). This is REAL money.")
    if input("    type 'yes' to proceed: ").strip().lower() != "yes":
        print("aborted."); return

    # ── 5) fire per method, timestamping each leg ────────────────────────────
    results: dict = {}
    T0 = time.time()

    def fire_kalshi():
        t0 = time.time()
        try:
            r = ko.place_market_buy(kticker, kside, shares, max_price_cents=k_cap, label="test")
        except Exception as e:
            r = {"status": f"ERROR ({e})", "filled": 0}
        results["kalshi"] = (r, t0, time.time())

    def fire_poly():
        t0 = time.time()
        try:
            r = po.place_fak_buy_shares(ptoken, shares, p_lim, label="test")
        except Exception as e:
            r = {"status": f"ERROR ({e})", "filled_size": 0}
        results["poly"] = (r, t0, time.time())

    if method == "parallel":
        tk = threading.Thread(target=fire_kalshi)
        tp = threading.Thread(target=fire_poly)
        tk.start(); tp.start()
        tk.join(); tp.join()
    elif method == "kalshi_first":
        fire_kalshi(); fire_poly()
    else:  # poly_first
        fire_poly(); fire_kalshi()

    # ── 6) report — fills, prices, SLIPPAGE vs quoted, completion log ─────────
    kr, kt0, kt1 = results["kalshi"]
    pr, pt0, pt1 = results["poly"]
    kfilled = int(kr.get("filled", 0) or 0)
    pfilled = float(pr.get("filled_size", 0) or 0)

    # actual average fill prices
    p_avg = poly_fill_price(pr.get("response"))
    k_avg, _ = kalshi_fill_price(ko, kticker, kr.get("order_id"), kside)
    k_quote = k_ask / 100.0                       # quoted ask, dollars
    p_quote = p_ask                              # quoted ask, dollars (or None)

    extra = 0.0   # total $ paid above the quoted asks (the "spread" cost)

    print("\n=== RESULT ===")
    print(f"  method : {method}   ({'CONCURRENT' if (min(kt1,pt1)-max(kt0,pt0))>0 else 'sequential'})")

    # ── Kalshi leg ──
    print(f"\n  KALSHI {kside.upper()}  [{kr.get('status')}]  filled {kfilled}/{shares}"
          f"   (+{(kt0-T0)*1000:.0f}ms, took {(kt1-kt0)*1000:.0f}ms)")
    print(f"     requested (quoted ask) : ${k_quote:.3f}   limit ≤ ${k_cap/100:.2f}")
    if k_avg is not None:
        sl = k_avg - k_quote
        line_cost = sl * kfilled
        extra += line_cost
        print(f"     actual avg fill        : ${k_avg:.3f}")
        print(f"     SLIPPAGE vs quote      : {sl*100:+.2f}¢/contract  →  ${line_cost:+.4f} on {kfilled}")
    else:
        print(f"     actual avg fill        : n/a (no fills found)")
    print(f"     order id               : {kr.get('order_id')}")

    # ── Poly leg ──
    print(f"\n  POLY {direction.upper()}  [{pr.get('status')}]  filled {pfilled:.2f}/{shares}"
          f"   (+{(pt0-T0)*1000:.0f}ms, took {(pt1-pt0)*1000:.0f}ms)")
    print(f"     requested (quoted ask) : {('$%.3f'%p_quote) if p_quote is not None else 'n/a'}"
          f"   limit ≤ ${p_lim:.2f}")
    if p_avg is not None and p_quote is not None:
        sl = p_avg - p_quote
        line_cost = sl * pfilled
        extra += line_cost
        print(f"     actual avg fill        : ${p_avg:.3f}")
        print(f"     SLIPPAGE vs quote      : {sl*100:+.2f}¢/share  →  ${line_cost:+.4f} on {pfilled:.2f}")
    elif p_avg is not None:
        print(f"     actual avg fill        : ${p_avg:.3f}  (no quote to compare)")
    else:
        print(f"     actual avg fill        : n/a")
    print(f"     order id               : {pr.get('order_id')}")
    print(f"     raw response           : {str(pr.get('response'))[:200]}")

    # ── timing + totals + verdict ──
    overlap = min(kt1, pt1) - max(kt0, pt0)
    span    = max(kt1, pt1) - min(kt0, pt0)
    print(f"\n  timing   : span {span*1000:.0f}ms, overlap {overlap*1000:.0f}ms "
          f"({'CONCURRENT' if overlap > 0 else 'sequential gap %.0fms' % (-overlap*1000)})")
    print(f"  SPREAD PAID (both legs, above quoted asks): ${extra:+.4f}")

    both = kfilled >= 1 and pfilled >= 1
    if both:
        print("  VERDICT  : ✓ BOTH legs filled")
    elif kfilled >= 1:
        print(f"  VERDICT  : ✗ only KALSHI filled ({kfilled}) — Poly missed → naked Kalshi")
    elif pfilled >= 1:
        print(f"  VERDICT  : ✗ only POLY filled ({pfilled:.2f}) — Kalshi missed → naked Poly")
    else:
        print("  VERDICT  : — neither filled")
    print("\n(If one leg filled alone, flatten it manually — this harness does not unwind.)\n")


if __name__ == "__main__":
    main()
