# Arbitrage Bot — User Guide

Cross-platform arbitrage between **Polymarket** and **Kalshi** on crypto
**15-minute "up or down"** markets (default: BTC). Reflects the *current* code.

---

## 1. What the bot does

Both platforms list the same recurring bet: *"will BTC be higher 15 minutes from
now?"* — a binary YES/NO that pays **$1** to the winning side. Their prices differ
slightly. The bot exploits that difference.

- **YES** = "up", **NO** = "down". On each platform YES + NO ≈ $1.
- If you buy **YES on the cheaper-YES platform** and **NO on the other**, you hold
  one YES + one NO. When the two markets **agree** on the outcome, exactly one
  side pays $1 — so if the pair cost **< $1**, the difference is profit ("edge").

### Box mode (`ARB_LEAD=box`, the mode you run)
A single pair only profits if the two platforms *agree*. To remove that risk, the
box strategy aims to eventually own **all four quarters**:

| | Poly | Kalshi |
|---|---|---|
| UP   | Poly YES | Kalshi YES |
| DOWN | Poly NO  | Kalshi NO  |

Owning all four pays **$2 guaranteed** (each platform pays its winning side $1).
The bot enters **one diagonal** now (e.g. Poly YES + Kalshi NO = `PY_KN`) and
**completes the opposite** (`PN_KY`) when the price gap reverses — locking a
risk-free box if both pairs together cost < $2.

There are **two directions**:
- `PY_KN` = Poly **YES** + Kalshi **NO**
- `PN_KY` = Poly **NO**  + Kalshi **YES**

---

## 2. How an order actually executes (the flow)

Every ~1s tick, for each coin: `evaluate()` decides if there's a tradeable setup;
if so, `execute()` places it.

### `evaluate()` — the gate (in order)
1. **Direction** by YES mids: buy YES on the lower-YES platform, NO on the other.
2. **Edge gate** — fire only if guaranteed profit per contract ≥ `ARB_EDGE`.
3. **Avoid band** — skip if *either* leg's price is inside `[ARB_AVOID_MIN, ARB_AVOID_MAX]`.
4. **Liquidity** — skip if volumes < `ARB_MIN_POLY_VOLUME` / `ARB_MIN_KALSHI_VOLUME`.
5. **Staleness** — skip if the Poly price is older than `ARB_MAX_STALENESS`.
6. **Timing** — skip the first `ARB_MIN_AGE_SECS` and last `ARB_NEAR_EXPIRY_SECS` of a window.
7. **Box gates** — `box_full` (at `ARB_BOX_MAX_OPEN`), `box_closing` (inside the
   last `ARB_BOX_FORCE_COMPLETE_SECS`, opens stop), `max_orders` (≤ `ARB_MAX_ORDERS` opens/window).

### `execute()` — **parallel** placement + unwind
The two exchanges can't be hit atomically, so the bot fires **both legs at the
same instant** (separate threads) to avoid one leg's price drifting while it waits
on the other:

```
fire Poly  ┐  (same instant)
fire Kalshi┘
        ↓ reconcile
   matched = min(poly_filled, kalshi_filled)
   leftover Poly   → SELL it back  (background retry — Poly needs to settle first)
   leftover Kalshi → SELL it back  (instant)
```

- Both fill → a matched pair (or a completed box quarter).
- One leg under-fills → the unmatched side is **unwound** (sold back) so you're
  never left holding a naked directional leg.
- **Kalshi** can be sold instantly; **Polymarket** shares can't be sold until the
  buy settles on-chain (a few seconds), so a leftover Poly is unwound by a
  **background retry** (logged `UNWIND-POLY … FLAT ✓`, or `FLATTEN MANUALLY` if it
  truly can't).

### Box completion (`_hedge_box`)
Buying the *opposite* direction to finish a box happens two ways:
- **Opportunistic** — the gap reversed and the opposite pair is profitable → complete now.
- **Defensive** (`force_complete_open_boxes`) — within the last
  `ARB_BOX_FORCE_COMPLETE_SECS`, finish a still-one-sided box, but **only if it
  won't lock a loss** (`ARB_BOX_FORCE_MAX_COST`) and **only when the outcome is in
  doubt** (`ARB_BOX_HEDGE_MARGIN`). This path is **Kalshi-first** (Kalshi bought
  first, Poly only up to the Kalshi secured).

---

## 3. `.env` — every variable

### 3.1 Credentials (required for live trading)
| Variable | Meaning | Example |
|---|---|---|
| `KALSHI_KEY_ID` | Kalshi API key UUID | `2c6b4a0e-…` |
| `KALSHI_PRIVATE_KEY` | Kalshi RSA private key (PEM, inline) | `"-----BEGIN RSA PRIVATE KEY-----\n…"` |
| `KALSHI_PRIVATE_KEY_PATH` | …or a path to the PEM file (alternative) | `/path/to/key.pem` |
| `PK` | Polygon wallet private key holding USDC | `0x…` |
| `FUNDER_ADDRESS` | Funding/proxy address (smart-wallet) | `0x0CFE…` |
| `SIGNATURE_TYPE` | `0`=EOA, `1`=proxy, `2`=safe, `3`=EIP-1271 vault | `3` |
| `CLOB_API_KEY` / `CLOB_SECRET` / `CLOB_PASS_PHRASE` | Polymarket CLOB creds; blank = auto-derived from `PK` on first run | (blank) |

> ⚠️ These are secrets. If they've ever been pasted/shared, **rotate them**.

### 3.2 Monitor / display
| Variable | Meaning | Example |
|---|---|---|
| `ARB_COINS` | Coins to trade (15m markets must exist on both) | `btc` |
| `MARKET_LIMIT` | Max markets shown per platform | `10` |
| `REFRESH_INTERVAL` | Display refresh seconds (cosmetic) | `1` |
| `ARB_DIVERGENCE_PCT` | On-screen divergence-alert threshold (%) | `4.0` |

### 3.3 Core arbitrage
| Variable | Meaning | Example & effect |
|---|---|---|
| `ARB_EDGE` | Min guaranteed profit/contract to fire (1 − pair cost, after fees) | `0.05` → pair must cost ≤ ~95¢ |
| `ARB_LEAD` | Strategy: `auto`/`higher`/`lower`/`both`/`poly`/`kalshi`/**`box`** | `box` → two-sided risk-free lock |
| `ARB_CONTRACTS` | Fixed size when `ARB_BET_USDC=0` | `5` (ignored while BET_USDC>0) |
| `ARB_BET_USDC` | If >0, size by $ on the **cheaper (cover)** leg: `ceil(BET_USDC / cover_ask)` | `1` → cover≈30¢ ⇒ ~3–4 contracts |
| `ARB_MAX_ORDERS` | Box opens **per window** (completes/unwinds exempt). Caps churn. | `2` → ≤2 opens per 15m window |

> **Sizing example:** `ARB_BET_USDC=1`, cover leg ask `0.30` → `ceil(1/0.30)=4`
> contracts. Then capped by `ARB_BOX_MAX_OPEN`. If `ARB_BET_USDC=0`, it uses
> `ARB_CONTRACTS` instead.

### 3.4 Order execution
| Variable | Meaning | Example & effect |
|---|---|---|
| `ARB_SLIPPAGE` | Poly limit = ask + this. Keep small (Poly buys are USDC-capped, so a loose limit over-buys). | `0.01` |
| `ARB_KALSHI_MARKET` | `1` = market-style Kalshi fill (marketable limit at the ceiling, sweeps depth); `0` = old plain limit (can rest) | `1` |
| `ARB_KALSHI_MAX_SLIP` | Kalshi limit ceiling = ask + this. Fills through depth up to here; fills at the *best* price (improvement). | `0.10` |
| `ARB_UNWIND_NAKED` | `1` = if one leg fills and the other doesn't, **sell the orphan back**; `0` = keep it and just flag | `1` |

### 3.5 Box mode
| Variable | Meaning | Example & effect |
|---|---|---|
| `ARB_BOX_MAX_OPEN` | Hard cap on one-sided contracts held before the box must complete | `6` |
| `ARB_BOX_FORCE_COMPLETE_SECS` | Start the defensive hedge this many secs before close; also stops new opens inside this window | `150` (last 2.5 min) |
| `ARB_BOX_FORCE_MAX_COST` | Defensive completion must cost ≤ this (owning all 4 pays $2). `1.00` = never lock a loss; `1.05` = allow break-even insurance | `1.00` |
| `ARB_BOX_HEDGE_MAX_LEG` | Skip completing a single leg priced above this (a near-certain leg isn't worth buying) | `0.90` |
| `ARB_BOX_HEDGE_MARGIN` | Only defensively hedge when the outcome is in doubt: skip if both YES are decisively the same side (≥0.5+m or ≤0.5−m) | `0.15` → skip if both ≥0.65 or ≤0.35 |
| `ARB_HOLD_IF_POLY_LOSS` | **INERT** — not read by the current code (the "hold, don't hedge" feature is parked). Leaving it set does nothing. | `1` (no effect) |

### 3.6 Fees & guards
| Variable | Meaning | Example |
|---|---|---|
| `ARB_POLY_FEE` | Poly fee in the edge math (~0) | `0.0` |
| `ARB_KALSHI_FEE` | Kalshi taker fee reference | `0.07` |
| `ARB_AVOID_MIN` / `ARB_AVOID_MAX` | Skip if either leg price is in this band (high Kalshi fees + high disagreement risk near 50/50) | `0.45` / `0.55` |
| `ARB_NEAR_EXPIRY_SECS` | Don't open within N secs of close | `40` |
| `ARB_MIN_AGE_SECS` | Don't open in the first N secs of a window | `60` |
| `ARB_MIN_POLY_VOLUME` | Skip thin Poly markets (USDC) | `0` |
| `ARB_MIN_KALSHI_VOLUME` | Skip thin Kalshi markets (contracts) | `100` |
| `ARB_MAX_STALENESS` | Skip if Poly price hasn't updated within N secs | `15` |

---

## 4. Functions (by module)

### `arbitrage.py` — `ArbExecutor`
| Function | What it does |
|---|---|
| `evaluate(poly, kalshi)` | Runs all the gates above; returns an `Opportunity` or a reject reason |
| `_assign_lead_cover(yes, no)` | Picks lead/cover per `ARB_LEAD` (cover = the $1 sizing anchor) |
| `execute(opp, poly, kalshi)` | **Fires both legs in parallel**, reconciles fills, unwinds any orphan, updates the box tally |
| `force_complete_open_boxes(pby, kby)` | Per-tick: near close, defensively completes a one-sided box (margin + cost-cap guarded) |
| `_hedge_box(...)` | Shared completion path (opportunistic + defensive): Kalshi-first, cost-capped, unwinds leftover Kalshi |
| `_place_leg(leg, qty)` | Places one leg — Poly via `place_fak_buy_shares`, Kalshi via `place_market_buy`; returns actual fill |
| `_unwind_naked_poly(...)` | Background-retry **sell** of a leftover Poly leg (waits for on-chain settlement) |
| `_unwind_naked_kalshi(...)` | Instant **sell** of a leftover Kalshi leg |
| `_kalshi_fillable_now(...)` | (helper) checks WS book depth — used by the completion path |
| `_ensure_balances / _refresh_balances / _hedge_leg_affordable` | Pre-trade balance checks (pause if short) |
| `_base_qty / _gate_qty` | Contract sizing (from `ARB_BET_USDC` or `ARB_CONTRACTS`) |
| `_pair_cost` | Single source of truth for cost (ask + rounded-up Kalshi fee) — used by edge gate, log, P&L |
| `_secs_to_close / _timing_ok` | Window-timing helpers |
| `_record_entry / _record_hedge / _log_event` | Write `[ENTRY]` / `[HEDGE]` / `!!` lines to `arb_trades.txt` + the live panel |
| `_reject` | Records why a setup didn't fire (→ `arb_rejects.txt`) |

### `kalshi_orders.py` — `KalshiOrderClient`
| Function | What it does |
|---|---|
| `place_market_buy(ticker, side, count, max_price_cents)` | Marketable LIMIT at the ceiling; fills at best price, cancels remainder; 429-retry |
| `place_market_sell(ticker, side, count, min_price_cents=1)` | Sell contracts back (unwind) at the bid |
| `place_limit_buy(...)` | Old plain limit (used only if `ARB_KALSHI_MARKET=0`) |
| `_fetch_book / _best_ask_cents / kalshi_fillable` | Live order-book reads (parses `orderbook_fp` dollar prices) |
| `cancel_order / get_balance_cents` | Cancel a resting order / read balance |

### `polymarket_orders.py` — `PolyOrderClient`
| Function | What it does |
|---|---|
| `place_fak_buy_shares(token_id, shares, max_price)` | Size-specified FAK limit BUY (used by the bot) |
| `place_fok_buy(token_id, usdc_amount, max_price)` | USDC-amount FAK BUY (legacy; over-buys on cheap fills) |
| `place_fok_sell(token_id, shares, min_price)` | Sell shares back (unwind) |
| `get_balance_usdc` | Read USDC collateral |

### Market data
- `kalshi_client.py` — `KalshiClient.fetch_15m_markets`, WebSocket `KalshiFeed`
  (streams `ticker` + `orderbook_delta` → live bid/ask + book), `book_fillable`.
- `polymarket_client.py` — `fetch_15m_markets`, WebSocket `PolyMarketFeed`
  (streams live `yes_ask`/`no_ask`).

---

## 5. Files & logs
| File | Contents |
|---|---|
| `arb_trades.txt` | `[ENTRY]` (opens), `[HEDGE]` (completions), `!! UNWIND-*` / `!! NAKED-*` lines |
| `arb_rejects.txt` | `[SKIP]` lines — why setups didn't fire (avoid_band, sub_edge, …) |
| `arb_errors.log` | Full tracebacks of any swallowed loop error (so crashes aren't silent) |

**What to watch after a restart:**
- `[ENTRY …] poly: ✓ PLACED  kalshi: ✓ PLACED` → a matched pair.
- `UNWIND-KALSHI … FLAT ✓` / `UNWIND-POLY … FLAT ✓` → an orphan was cleaned up.
- `UNWIND-POLY … FLATTEN MANUALLY` → rare: a leftover Poly couldn't be sold even
  after settlement; flatten it by hand.

---

## 6. Test harness
`test_simul_buy.py` — fires one Kalshi + one Poly buy on the live market and
reports fills, **slippage vs the quoted price**, and **timing overlap**, to compare
`kalshi_first` / `poly_first` / `parallel`. Places REAL orders (small sizes; it
does not auto-unwind). See its header for usage.

---

## 7. Honest caveats
- **Two exchanges aren't atomic.** Parallel firing buys both far more reliably,
  but if one leg fails, the other is briefly held and then unwound. A leftover
  **Poly** can't be sold until it settles (seconds), so its unwind is a background
  retry — and in the rare case it can't flatten, you must do it manually.
- **Polymarket buys are USDC-capped**, so a too-loose limit over-buys. Keep
  `ARB_SLIPPAGE` small.
- The box is only **risk-free** when *both* directions are bought for a combined
  < $2; most windows that doesn't happen, so the bot holds/▸skips rather than
  forcing a loss (`ARB_BOX_FORCE_MAX_COST=1.00`).
- Start with **small sizes** and **dry-run** before going live.
