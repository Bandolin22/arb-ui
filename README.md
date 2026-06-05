# Crypto 15-Minute Arbitrage Monitor — PolyMarket × Kalshi

A proof-of-concept that monitors the **15-minute "price up or down"** crypto
markets on **PolyMarket** and **Kalshi** in real time, detects cross-platform
pricing arbitrage, and (optionally) places hedged paired orders.

Both platforms list a binary YES/NO market on *"will this coin be higher at the
end of the 15-minute window than at the start?"* When the two platforms price
that question differently, you can buy YES on the cheaper side and NO on the
other so that — if both windows resolve the same way — you collect ~\$1 for a
combined cost under \$1. This tool finds, sizes, executes, and validates those
opportunities.

> ⚠️ **This places real money orders when run with `--live`.** Read the
> [Safety](#safety) and [Caveats](#important-caveats) sections first. Default
> mode is monitor-only; trading is opt-in and dry-run by default.

---

## Supported coins

`btc`, `eth`, `xrp`, `sol`, `doge`, `bnb`, `hype` — all have 15-minute markets on
both platforms. Choose any subset via `ARB_COINS` in `.env`.

---

## How it works

| Concept | PolyMarket | Kalshi |
|---|---|---|
| Market | `{coin}-updown-15m-{window_start}` (Gamma/CLOB) | series `KX{COIN}15M` |
| Live prices | CLOB **WebSocket** (book + price ticks) | ticker **WebSocket** |
| Outcome | `outcomePrices` (Up/Down) | `result` (yes/no) |
| Order | FOK market buy (`py_clob_client_v2`, V2 exchange) | marketable limit (`POST /portfolio/orders`) |
| Auth | wallet private key (Polygon) | RSA **PSS** key (`KALSHI_KEY_ID` + PEM) |

**Arbitrage logic** (see `arb_calculator.py`): for each coin the platform with
the **lower YES price** is the *lead* (buy YES there); the higher-YES platform
is the *cover* (buy NO). The fee-weighted cost `W = w(lead_yes) + w(cover_no)`
where `w(p,f)=p·(1+f·(1−p))`. The **edge** is `1 − W` (guaranteed profit per
contract). An order fires only when `edge ≥ ARB_EDGE` and all liquidity /
freshness / timing guards pass.

**Execution is balance-checked, then PolyMarket-first**: before placing
*anything*, both wallet balances are checked — if either side can't fund its
leg, nothing is placed and the bot **pauses** (banner + auto-resume when topped
up). Otherwise the Poly leg (the thin, fail-prone book) is placed first via
**fill-and-kill** (takes whatever liquidity exists, like the web one-tap Market
button); the Kalshi leg is then placed **sized to the actual Poly fill**. If
Poly fills nothing, nothing is placed on Kalshi — you are never left with a
naked one-sided position.

**`ARB_MAX_ORDERS` is a per-market cap**: at most that many *completed* pairs
(both legs filled) per 15-minute window. A killed attempt never counts, and the
count resets when the window rolls over — so the next market can trade again.

---

## Project layout

| File | Purpose |
|---|---|
| `monitor.py` | Main entry point — live multi-coin monitor + arbitrage loop |
| `polymarket_client.py` | PolyMarket market data (Gamma discovery + CLOB WebSocket feed) |
| `kalshi_client.py` | Kalshi market data (REST discovery + WebSocket feed, RSA-PSS auth) |
| `polymarket_orders.py` | PolyMarket FOK order placement |
| `kalshi_orders.py` | Kalshi order placement + fee estimate |
| `arbitrage.py` | Arb detection, sizing, Poly-first paired execution, skip-reason tracking |
| `arb_calculator.py` | Fee-weighted profit / break-even math (reference model) |
| `divergence.py` | Per-coin YES%-gap tracker → `arb_log.txt` |
| `settlement.py` | Records fired pairs, fetches real resolutions, computes realized P&L → `settlements.txt` |
| `compare_results.py` | **Standalone** historical outcome-agreement analysis (1/3/7 days) |
| `clock.py` | Clock-drift correction (anchors to server time) |

**Runtime output files** (git-ignored): `arb_trades.txt` (orders fired),
`arb_rejects.txt` (skipped setups + reason), `arb_log.txt` (divergences),
`settlements.txt` (realized P&L), `settlement_pending.json` (unsettled pairs).

---

## Setup

Requires **Python ≥ 3.9.10** (this project was built on Python 3.11).

```bash
cd arb
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Vendor the V2 CLOB fork (not on PyPI — see requirements.txt note):
cp -R /Users/a1/Desktop/risk_bot/.venv/lib/python3.11/site-packages/py_clob_client_v2 \
      .venv/lib/python3.11/site-packages/
cp .env.example .env        # then fill in credentials (see below)
```

> **PolyMarket V2 exchange:** Polymarket migrated its CLOB to a new V2 exchange
> contract (fee-free). The public `py-clob-client` only signs V1 orders, which
> the server now rejects with `order_version_mismatch`. This project uses the
> `py_clob_client_v2` fork, which signs V2 orders and supports `SIGNATURE_TYPE=3`
> (EIP-1271 smart-contract wallets).

### Credentials (`.env`)

**Kalshi (required for prices' WebSocket + orders):**
- `KALSHI_KEY_ID` — UUID from Kalshi → Settings → API Keys
- `KALSHI_PRIVATE_KEY` — the PKCS#1/PKCS#8 PEM, inline with `\n` for newlines
  (or `KALSHI_PRIVATE_KEY_PATH` pointing at a `.pem` file)

> Market *data* is public; the key enables the Kalshi WebSocket and order placement.

**PolyMarket wallet (required only for order placement):**
- `PK` — Polygon wallet private key holding USDC
- `FUNDER_ADDRESS` — funding/proxy address (email/magic wallets); blank for a plain EOA
- `SIGNATURE_TYPE` — `0` EOA, `1` Polymarket proxy, `2` Gnosis safe, `3` EIP-1271 smart-contract wallet/vault
- `CLOB_API_KEY` / `CLOB_SECRET` / `CLOB_PASS_PHRASE` — optional; auto-derived from `PK` on first run (printed to console — paste them back in to skip re-deriving)

---

## Usage

```bash
source .venv/bin/activate

# 1) Monitor only — live prices, divergences, no trading
python monitor.py

# 2) Arbitrage armed, DRY-RUN — simulates orders, logs them, settles for real
python monitor.py --trade

# 3) LIVE — places real orders (real money)
python monitor.py --trade --live
```

`--trade` alone never spends money: it simulates fills, writes to
`arb_trades.txt`, and still validates outcomes via the settlement logger.
`--live` is required for real orders.

### Running over SSH / on a server

The live dashboard redraws in place, which is smooth locally but can flicker —
or scroll endlessly when stdout isn't a real terminal (`nohup`, `systemd`,
`docker`) — over a remote connection. Control it with these `.env` vars:

| Variable | Effect |
|---|---|
| `ARB_DISPLAY` | `auto` (default — calm plain redraw when not a TTY), `live` (force in-place), `plain` (always calm reprint) |
| `ARB_REFRESH_SECS` | seconds between redraws (default `1.0`; raise to `2`–`3` on a laggy link) |
| `ARB_ALT_SCREEN` | `1` = use the terminal's alternate screen (no scrollback spam) |

For a server, the default `auto` already drops to a 1 s calm reprint. Best
results: run inside `tmux` (so the session survives disconnects) with
`ARB_DISPLAY=plain` and `ARB_REFRESH_SECS=2`:

```bash
tmux new -s arb
ARB_DISPLAY=plain ARB_REFRESH_SECS=2 python monitor.py --trade
#   detach with Ctrl-b d, reattach later with: tmux attach -t arb
```

### Historical agreement analysis

```bash
python compare_results.py                                 # all coins, 1/3/7 days
python compare_results.py --coins btc,eth --periods 1,3,7
```
Reports, per coin, the % of 15-minute windows where **both platforms resolved
the same direction** — the single most important feasibility metric (see below).

---

## Configuration (`.env`)

| Variable | Meaning | Example |
|---|---|---|
| `ARB_COINS` | Coins to monitor/trade | `btc,eth,sol` |
| `ARB_DIVERGENCE_PCT` | YES%-gap to log a divergence | `4.0` |
| `ARB_LEAD` | Lead policy: `higher`/`auto`, `lower`, `both`/`symmetric` (equal legs), `box` (two-sided lock), `poly`, `kalshi` | `auto` |
| `ARB_BOX_MAX_OPEN` | `box` mode: max one-sided contracts before the box must complete (caps directional risk) | `5` |
| `ARB_BOX_FORCE_COMPLETE_SECS` | `box` mode: start hedging a one-sided box this many seconds before close (done early — the last ~60s is often unfillable) | `150` |
| `ARB_BOX_HEDGE_MARGIN` | `box` mode: only hedge when still in doubt — skip if both YES are decisively same-side of 0.5 by this margin (keep profit) | `0.15` |
| `ARB_BOX_HEDGE_MAX_LEG` | `box` mode: don't buy a completing leg priced above this | `0.90` |
| `ARB_EDGE` | Min guaranteed profit per contract to fire (1−W) | `0.05` (=5¢) |
| `ARB_CONTRACTS` | Hedge size in contracts | `5` |
| `ARB_BET_USDC` | If > 0, size the **cover (hedge)** leg by USD; lead matches the contract count | `10` |
| `ARB_SLIPPAGE` | Pay up to `ask + this` to cross the book | `0.01` |
| `ARB_MAX_ORDERS` | Max **completed** pairs per market (per 15m window; resets each window) | `1` |
| `ARB_AVOID_MIN/MAX` | Skip when **either** leg's price is in this high-fee band | `0.50` / `0.75` |
| `ARB_POLY_FEE` / `ARB_KALSHI_FEE` | Fees used in the math | `0.0` / `0.07` |
| `ARB_NEAR_EXPIRY_SECS` | No entry within N s of window close | `40` |
| `ARB_MIN_AGE_SECS` | No entry in first N s of a window | `40` |
| `ARB_MIN_POLY_VOLUME` | Skip PolyMarket markets thinner than this (USDC) | `500` |
| `ARB_MIN_KALSHI_VOLUME` | Skip Kalshi markets thinner than this (contracts) | `100` |
| `ARB_MAX_STALENESS` | Skip if Poly price hasn't ticked in N s | `15` |

---

## Safety

- **Dry-run by default.** Real orders require `--live`.
- **PolyMarket-first execution** prevents naked one-sided fills.
- **Liquidity guards** (`ARB_MIN_*_VOLUME`) skip markets too thin to fill —
  set `ARB_MIN_POLY_VOLUME` to a realistic value (e.g. `500`) for live trading.
- **Freshness guard** skips a PolyMarket price that hasn't updated recently.
- **Timing guards** avoid the first/last ~40 s of a window (price instability
  and the settlement-offset danger zone).
- **Skip-reason logging** (`arb_rejects.txt` + on-screen) shows exactly why a
  setup didn't fire.

---

## Important caveats

This is **not risk-free arbitrage.** Two structural facts create residual risk:

1. **~32-second window offset** — Kalshi's 15-minute window starts/ends ~32 s
   after PolyMarket's, so the two contracts cover slightly different intervals.
2. **Different settlement oracles** — PolyMarket uses Chainlink; Kalshi uses CF
   Benchmarks BRTI (60-second average). They can resolve differently.

Run `compare_results.py` to quantify this: in sampling, **BTC's two platforms
agreed only ~93%** of the time over 15-minute windows (≈7 disagreements per
day), while ETH was ~98%. A hedged pair only pays cleanly when both windows
agree, so your captured edge must exceed what the disagreements cost. **Use the
agreement rate as your coin-selection filter**, and validate with the settlement
logger (`--trade` dry-run) across many windows before going live.

Also note: PolyMarket's 15-minute books are often **thin/illiquid**, so genuine
fillable opportunities may be rare — the liquidity guards will (correctly) skip
most of them.

---

## Disclaimer

For research and educational use on your own authorized accounts. Trading
prediction markets risks loss of capital. Validate thoroughly in dry-run; you
are responsible for any live orders this software places.
