# Arbitrage Bot — Desktop UI & Database Design

**Status:** Design draft · **Date:** 2026-06-13 · **Scope:** Desktop control panel for the
PolyMarket × Kalshi 15‑minute crypto arbitrage bot.

This document specifies the screens, the SQLite schema, the backend API, and how the
new UI integrates with (and controls) the existing Python bot. It is the single
reference to build from — no code is written yet.

---

## 1. Goals

1. **Desktop app** (not a hosted web service) to run, watch, and tune the bot locally.
2. **SQLite** as the system of record for trades, settlements, balances, rejects,
   live price/gap samples, and configuration.
3. Five screens:
   - **Dashboard** — overall trading status + live balances of both accounts.
   - **Order Log** — every entry / hedge / unwind / settlement, filterable.
   - **Bot Status** — process health, feeds, guards, current config snapshot.
   - **Bot Detail** — per‑coin live charts (the two markets' YES forward + the
     Pyth‑vs‑Kalshi start‑price gap) used to manage a running window.
   - **Settings** — edit *every* `.env` value from the UI (no hand‑editing files).
4. **The UI controls the bot**: start / stop / restart, switch dry‑run ↔ live, and
   apply config — all in‑app.

### Non‑goals (this phase)
- No cloud/multi‑user sync, no auth beyond a local app.
- No change to the *trading logic* — only persistence + a control/observe layer.
- No replacement of the Rich terminal monitor; it stays runnable standalone.

---

## 2. Architecture

**Stack:** Tauri (or Electron) frontend shell ⇄ a bundled **Python FastAPI sidecar**
that imports the existing bot modules in‑process and owns the SQLite database.

```
┌─────────────────────────────────────────────────────────┐
│  Desktop shell  (Tauri / Electron)                       │
│  ┌───────────────────────────────────────────────────┐  │
│  │  Frontend  (React + TypeScript)                    │  │
│  │  Dashboard │ Order Log │ Status │ Detail │ Settings │  │
│  │  charts: Recharts / uPlot                          │  │
│  └───────────────────────────────────────────────────┘  │
│            │ HTTP (REST)        │ WebSocket (live push)   │
└────────────┼────────────────────┼───────────────────────┘
             ▼                    ▼
┌─────────────────────────────────────────────────────────┐
│  Python sidecar  (FastAPI + uvicorn)  — localhost only   │
│  ┌─────────────────────┐   ┌──────────────────────────┐  │
│  │ API layer           │   │ BotSupervisor            │  │
│  │  /api/* REST        │──▶│  start/stop/restart      │  │
│  │  /ws live stream    │   │  owns bot thread         │  │
│  └─────────────────────┘   └────────────┬─────────────┘  │
│  ┌──────────────────────────────────────▼─────────────┐  │
│  │ Existing bot (in‑process import)                    │  │
│  │  monitor.run() · ArbExecutor · feeds · settlement   │  │
│  └──────────────────────────────────────┬─────────────┘  │
│                            writes        ▼                │
│                          ┌──────────────────────────────┐│
│                          │ SQLite  (arb.db, WAL mode)    ││
│                          └──────────────────────────────┘│
└─────────────────────────────────────────────────────────┘
```

### Why this shape
- The bot is Python with live WebSocket feeds and worker threads. Importing it
  **in‑process** in the sidecar (rather than shelling out to `monitor.py`) lets the UI
  read live in‑memory state (current quotes, balances, box tallies) directly and
  control the run loop cleanly.
- Tauri/Electron gives a modern charting UI; the Python sidecar keeps 100% of the
  trading code in its native language with zero rewrite.
- SQLite in **WAL mode** allows the bot thread to write while the API reads
  concurrently without blocking.

### Process lifecycle
- The shell launches the sidecar on app start (bundled Python or a venv path) and
  waits for `GET /api/health` to return ready.
- The sidecar starts with the bot **stopped**; the user starts it from the UI.
- On app quit, the shell sends `POST /api/bot/stop` (graceful) then terminates the
  sidecar. The bot's existing settlement‑pending persistence means in‑flight pairs
  survive a restart.

---

## 3. Bot ↔ Supervisor integration

The current entry point is [monitor.py](monitor.py) `main()`, an infinite
`while True` render+trade loop. To make it controllable we introduce a thin
supervisor without rewriting the loop's logic.

### 3.1 Refactor `monitor.main()` into a controllable run
- Extract the loop body into `monitor.run(control: RunControl, db: Database)` where
  `RunControl` carries a `stop_event: threading.Event` and a `mode` (`monitor` /
  `dry_run` / `live`, mapping to today's `--trade` / `--live` flags).
- Replace `while True:` with `while not control.stop_event.is_set():`.
- Keep the Rich rendering **optional** (headless flag) — when driven by the UI the
  loop runs without owning a terminal; the dashboard reads SQLite + WS instead.
- The existing per‑tick objects stay: `ArbExecutor`, `PolyMarketFeed`,
  `KalshiFeed`, `DivergenceTracker`, `SettlementTracker`, `clock` sync.

### 3.2 `BotSupervisor` (new, in the sidecar)
| Method | Behavior |
|---|---|
| `start(mode)` | Spawn the bot in a daemon thread running `monitor.run(...)`. Reject if already running. Persist a `bot_runs` row. |
| `stop()` | Set `stop_event`, join with timeout, flush settlement‑pending, mark run stopped. |
| `restart(mode)` | `stop()` then `start(mode)`. Required after a config change (the bot reads config at startup, like `load_dotenv(override=True)` today). |
| `status()` | Running/stopped, mode, PID/thread id, uptime, last tick time, feed‑connected flags, last error. |
| `health()` | Sidecar liveness + DB reachable + bot heartbeat age. |

> **Config‑apply policy:** changing most `ARB_*` values requires a bot **restart**
> to take effect (they are read once at construction). The Settings screen makes
> this explicit: *"Save"* writes to the DB/`.env`; an *"Apply & Restart"* action
> restarts the bot. A small allow‑list of *hot* values (e.g. `ARB_EDGE`,
> `ARB_CONTRACTS`, `ARB_MAX_ORDERS`, display vars) can be made live‑reloadable in a
> later phase by having `ArbExecutor` re‑read them each tick — documented as a
> follow‑up, not phase 1.

### 3.3 Heartbeat & feed health
The loop writes a `bot_heartbeat` row each tick (ts, mode, coins active, poly/kalshi
feed connected, last poly tick age, last kalshi tick age). The Status screen and the
WS stream surface this so a stalled feed is visible immediately.

---

## 4. Database (SQLite)

**File:** `arb.db` in the app data dir. **Mode:** WAL, `synchronous=NORMAL`,
`busy_timeout=5000`. Single writer (the bot thread) + readers (API). All timestamps
stored as **UTC epoch seconds** (REAL) plus a denormalized ET string where useful for
display. Money stored as REAL dollars (the bot already works in dollars; Kalshi cents
are converted at the edge).

The bot currently writes plain‑text/JSON artifacts (`arb_trades.txt`,
`arb_rejects.txt`, `settlements.txt`, `settlement_pending.json`, `arb_log.txt`,
`monitor.log`). **These tables replace those as the source of truth**; the text files
may continue to be written as a human‑readable backup, but the UI reads SQLite only.

### 4.1 Schema

```sql
-- ── Bot run sessions ──────────────────────────────────────────────
CREATE TABLE bot_runs (
  id            INTEGER PRIMARY KEY,
  started_at    REAL NOT NULL,
  stopped_at    REAL,
  mode          TEXT NOT NULL,            -- 'monitor' | 'dry_run' | 'live'
  coins         TEXT NOT NULL,            -- csv snapshot, e.g. 'btc,eth'
  config_json   TEXT NOT NULL,            -- full effective config at start (audit)
  stop_reason   TEXT                      -- 'user' | 'error' | 'crash'
);

-- ── Per-tick heartbeat (status + feed health) ────────────────────
CREATE TABLE bot_heartbeat (
  ts            REAL PRIMARY KEY,
  run_id        INTEGER REFERENCES bot_runs(id),
  poly_up       INTEGER,                  -- 0/1 feed connected
  kalshi_up     INTEGER,
  poly_age_s    REAL,                     -- secs since last poly tick
  kalshi_age_s  REAL,
  active_coins  TEXT,
  paused        INTEGER,                  -- balance pause banner state
  day_pnl       REAL,                     -- running ET-day realized P&L
  day_halted    INTEGER                   -- circuit breaker tripped
);

-- ── Account balances (sampled) ───────────────────────────────────
CREATE TABLE balances (
  ts            REAL NOT NULL,
  platform      TEXT NOT NULL,            -- 'poly' | 'kalshi'
  usdc          REAL,                     -- dollars (kalshi cents/100)
  source        TEXT,                     -- 'refresh' | 'pre_trade'
  PRIMARY KEY (ts, platform)
);

-- ── Orders / executions (entries, hedges, unwinds) ───────────────
CREATE TABLE trades (
  id            INTEGER PRIMARY KEY,
  trade_id      TEXT,                     -- bot's #id (links to settlement)
  run_id        INTEGER REFERENCES bot_runs(id),
  ts            REAL NOT NULL,
  coin          TEXT NOT NULL,
  kind          TEXT NOT NULL,            -- 'entry' | 'hedge' | 'unwind' | 'panic_sell' | 'exit_sell'
  direction     TEXT,                     -- 'PY_KN' | 'PN_KY'
  qty           INTEGER,
  edge          REAL,                     -- net edge/ct at entry
  cost          REAL,                     -- pair cost ($)
  -- leg detail
  poly_side     TEXT, poly_token  TEXT, poly_quote REAL, poly_sent REAL,
  poly_fill     REAL, poly_status TEXT, poly_filled INTEGER,
  kalshi_side   TEXT, kalshi_ticker TEXT, kalshi_quote REAL, kalshi_sent REAL,
  kalshi_fill   REAL, kalshi_status TEXT, kalshi_filled INTEGER,
  note          TEXT,                     -- box note / unwind note
  raw_json      TEXT                      -- full order responses for debugging
);
CREATE INDEX idx_trades_ts   ON trades(ts);
CREATE INDEX idx_trades_tid  ON trades(trade_id);
CREATE INDEX idx_trades_coin ON trades(coin);

-- ── Settlements (realized outcomes) ──────────────────────────────
CREATE TABLE settlements (
  id            INTEGER PRIMARY KEY,
  trade_id      TEXT,
  settled_at    REAL NOT NULL,
  coin          TEXT,
  poly_outcome  TEXT,                     -- 'up' | 'down'
  kalshi_outcome TEXT,
  agree         INTEGER,                  -- 1 if both resolved same way
  cost          REAL,
  payout        REAL,
  pnl           REAL
);
CREATE INDEX idx_settle_ts ON settlements(settled_at);

-- ── Pending (unsettled) pairs — mirrors settlement_pending.json ──
CREATE TABLE settlement_pending (
  trade_id      TEXT PRIMARY KEY,
  rec_json      TEXT NOT NULL,            -- the existing pending record
  settle_after  REAL
);

-- ── Rejected setups (skip reasons) ───────────────────────────────
CREATE TABLE rejects (
  ts            REAL NOT NULL,
  run_id        INTEGER,
  coin          TEXT,
  reason        TEXT NOT NULL,            -- 'sub_edge' | 'avoid_band' | 'stale' | ...
  detail        TEXT
);
CREATE INDEX idx_rejects_ts     ON rejects(ts);
CREATE INDEX idx_rejects_reason ON rejects(reason);

-- ── Live market price samples (for the YES-forward chart) ────────
CREATE TABLE price_samples (
  ts            REAL NOT NULL,
  coin          TEXT NOT NULL,
  window_id     TEXT NOT NULL,            -- identifies the 15m window (see §7.4)
  poly_yes      REAL, poly_no  REAL,      -- yes/no ASK (executable) from WS
  kalshi_yes    REAL, kalshi_no REAL,
  secs_to_close REAL,
  PRIMARY KEY (ts, coin)
);
CREATE INDEX idx_price_window ON price_samples(coin, window_id);

-- ── Start-price gap samples (Pyth vs Kalshi strike) ──────────────
CREATE TABLE gap_samples (
  ts            REAL NOT NULL,
  coin          TEXT NOT NULL,
  window_id     TEXT NOT NULL,
  poly_start    REAL,                     -- Pyth oracle @ window open ($)
  poly_start_src TEXT,                    -- 'Pyth' | 'Coinbase' | 'Binance'
  kalshi_strike REAL,                     -- floor_strike (exact $)
  start_gap     REAL,                     -- |strike - poly_start|
  live_btc      REAL,                     -- real-time Pyth price (this tick)
  PRIMARY KEY (ts, coin)
);
CREATE INDEX idx_gap_window ON gap_samples(coin, window_id);

-- ── Configuration (UI-managed mirror of .env) ────────────────────
CREATE TABLE config (
  key           TEXT PRIMARY KEY,         -- 'ARB_EDGE', 'KALSHI_KEY_ID', ...
  value         TEXT,
  is_secret     INTEGER DEFAULT 0,
  updated_at    REAL
);

-- ── App event log (supervisor/UI actions, errors) ────────────────
CREATE TABLE app_events (
  ts            REAL NOT NULL,
  level         TEXT,                     -- 'info' | 'warn' | 'error'
  source        TEXT,                     -- 'supervisor' | 'api' | 'bot'
  message       TEXT
);
```

### 4.2 Retention
`price_samples` and `gap_samples` are high‑frequency (~1/s/coin). Keep raw rows for
N days (configurable, default 7) and let a nightly job downsample older data or drop
it. `trades`, `settlements`, `rejects` are low‑volume and kept indefinitely.

### 4.3 Mapping from today's artifacts
| Today | Becomes |
|---|---|
| `arb_trades.txt` `[ENTRY]`/`[HEDGE]` | `trades` rows (kind=entry/hedge) — written from `_record_entry` / `_record_hedge` |
| `arb_trades.txt` `!! UNWIND/NAKED` | `trades` rows (kind=unwind) + `app_events` |
| `arb_trades.txt` `[RESULT]` | `settlements` rows — written from `SettlementTracker._settle` |
| `settlements.txt` | `settlements` table |
| `settlement_pending.json` | `settlement_pending` table |
| `arb_rejects.txt` | `rejects` table — from `ArbExecutor._reject` |
| `arb_log.txt` (divergence) | (optional) a `divergences` table or fold into `price_samples` |
| balances (in‑memory) | `balances` table — from `_refresh_balances` |

Implementation note: add a small `db.py` module and call it from the existing write
points (`_record_entry`, `_record_hedge`, `_reject`, `_refresh_balances`,
`SettlementTracker._settle/_save_pending`) rather than parsing text after the fact.

---

## 5. Backend API (FastAPI, localhost)

REST for queries/commands; one WebSocket for live push. JSON throughout. All bound
to `127.0.0.1` only.

### 5.1 Control
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Sidecar + DB + bot heartbeat age |
| `GET` | `/api/bot/status` | Running state, mode, uptime, feeds, last error |
| `POST` | `/api/bot/start` | Body `{mode}` — start the bot |
| `POST` | `/api/bot/stop` | Graceful stop |
| `POST` | `/api/bot/restart` | Stop + start (used after config apply) |

### 5.2 Data
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/dashboard` | Aggregated dashboard payload (see §7.1) |
| `GET` | `/api/balances?platform=&from=&to=` | Balance history + latest |
| `GET` | `/api/trades?coin=&kind=&from=&to=&limit=&offset=` | Order log, paginated |
| `GET` | `/api/trades/{trade_id}` | One trade + its settlement, joined |
| `GET` | `/api/settlements?from=&to=` | Realized P&L list + summary |
| `GET` | `/api/rejects?reason=&from=&to=` | Skip‑reason log |
| `GET` | `/api/coins/{coin}/window` | Current window meta (id, open/close, secs_to_close) |
| `GET` | `/api/coins/{coin}/prices?window_id=` | YES‑forward series for the chart |
| `GET` | `/api/coins/{coin}/gap?window_id=` | Start‑gap + live‑BTC series for the chart |
| `GET` | `/api/stats?period=1d|3d|7d` | Agreement rate, hit rate, P&L (mirrors `compare_results.py`) |

### 5.3 Config
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/config` | All config (secrets masked) + metadata/schema for the form |
| `PUT` | `/api/config` | Bulk update `{key:value,...}`; validates; writes DB + `.env` |
| `POST` | `/api/config/validate` | Dry validation (ranges/types) without saving |
| `POST` | `/api/config/test-credentials` | Probe Kalshi auth + Poly balance fetch to confirm keys work |

### 5.4 WebSocket `/ws`
Server pushes typed messages so screens update without polling:
```jsonc
{ "type": "heartbeat", "data": { /* bot_heartbeat row */ } }
{ "type": "quote",     "data": { "coin":"btc", "poly_yes":..., "kalshi_yes":..., "secs_to_close":... } }
{ "type": "gap",       "data": { "coin":"btc", "poly_start":..., "kalshi_strike":..., "live_btc":..., "start_gap":... } }
{ "type": "balance",   "data": { "platform":"poly", "usdc":... } }
{ "type": "trade",     "data": { /* new trades row */ } }
{ "type": "settlement","data": { /* new settlements row */ } }
{ "type": "reject",    "data": { "coin":..., "reason":..., "detail":... } }
{ "type": "event",     "data": { "level":..., "message":... } }
```
The bot thread publishes to an in‑process pub/sub (e.g. `asyncio.Queue` bridged from
the worker thread); the WS handler fans out to connected clients.

---

## 6. Configuration management

Every `.env` variable becomes a typed, validated form field. Source of truth is the
`config` table; on **Apply** the sidecar regenerates `.env` (so a standalone
`python monitor.py` run stays consistent) and restarts the bot.

### 6.1 Form structure (grouped to match the bot's own grouping)

**A. Credentials** *(secret — see §9)*
`KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY` / `KALSHI_PRIVATE_KEY_PATH`, `PK`,
`FUNDER_ADDRESS`, `SIGNATURE_TYPE` (enum 0–3), `CLOB_API_KEY`, `CLOB_SECRET`,
`CLOB_PASS_PHRASE`. Includes a **Test credentials** button (→ `/api/config/test-credentials`).

**B. Coins & monitor**
`ARB_COINS` (multi‑select: btc,eth,xrp,sol,doge,bnb,hype), `MARKET_LIMIT`,
`REFRESH_INTERVAL`/`ARB_REFRESH_SECS`, `ARB_DISPLAY` (enum auto/live/plain),
`ARB_ALT_SCREEN`, `ARB_DIVERGENCE_PCT`.

**C. Core edge & sizing**
`ARB_EDGE`, `ARB_EDGE_GAP_K`, `ARB_EDGE_MAX`, `ARB_EDGE_CAP`, `ARB_LEAD`
(enum auto/higher/lower/both/box/poly/kalshi), `ARB_CONTRACTS`, `ARB_BET_USDC`,
`ARB_MAX_ORDERS`.

**D. Execution**
`ARB_ORDER_MODE` (enum parallel/kalshi_first/poly_first), `ARB_SLIPPAGE`,
`ARB_COVER_SLIPPAGE`, `ARB_KALSHI_MARKET`, `ARB_KALSHI_MAX_SLIP`,
`ARB_UNWIND_NAKED`, `ARB_UNWIND_WAIT_SECS`, `ARB_UNWIND_WAIT_POLL`.

**E. Kalshi maker mode**
`ARB_KALSHI_MAKER`, `ARB_MAKER_FEE`, `ARB_MAKER_WAIT_SECS`, `ARB_MAKER_IMPROVE`.

**F. Box mode**
`ARB_BOX_MAX_OPEN`, `ARB_BOX_SAFE_MARGIN`, `ARB_BOX_SAFE_SECS`,
`ARB_BOX_MAX_OPEN_SAFE`, `ARB_BOX_SAFE_YES`, `ARB_BOX_FORCE_COMPLETE_SECS`,
`ARB_BOX_HEDGE_MAX_LEG`, `ARB_BOX_FORCE_MAX_COST`, `ARB_BOX_HEDGE_MARGIN`,
`ARB_BOX_EXIT_SELL`, `ARB_BOX_EXIT_GIVEUP`, `ARB_PANIC_SELL_DIFF`,
`ARB_PANIC_SELL_SECS`.

**G. Circuit breaker & guards**
`ARB_DAY_MAX_DISAGREE`, `ARB_DAY_MAX_LOSS`, `ARB_AVOID_MIN`, `ARB_AVOID_MAX`,
`ARB_MAX_STRIKE_DIFF`, `ARB_NEAR_EXPIRY_SECS`, `ARB_MIN_AGE_SECS`,
`ARB_MIN_POLY_VOLUME`, `ARB_MIN_POLY_LIQUIDITY`, `ARB_MIN_KALSHI_VOLUME`,
`ARB_MAX_STALENESS`, `ARB_POLY_FEE`, `ARB_KALSHI_FEE`.

> `ARB_HOLD_IF_POLY_LOSS` is documented as **inert** in the current code — surface it
> read‑only/disabled with a "no effect" note, or omit it.

### 6.2 Field metadata
Each field carries: type (number/enum/bool/text/secret), unit (¢, $, s, %),
min/max, default, the help text (lift verbatim from `.env.example` comments), and a
`requires_restart` flag. The frontend renders the form from this metadata so adding a
new var later is a one‑line schema change, not a UI rewrite.

### 6.3 Validation rules (examples)
- `ARB_AVOID_MIN ≤ ARB_AVOID_MAX`; `ARB_EDGE ≤ ARB_EDGE_MAX`.
- `ARB_BOX_MAX_OPEN_SAFE ≥ ARB_BOX_MAX_OPEN`.
- Exactly one of `KALSHI_PRIVATE_KEY` / `KALSHI_PRIVATE_KEY_PATH` set.
- `ARB_LEAD=box` ⇒ box‑group fields apply (others greyed).
- Switching to **live** mode requires a confirmation modal + a passing
  **Test credentials** check.

---

## 7. Screens

### 7.1 Dashboard
Purpose: "is it making money, is it healthy, what does each account hold?"

- **Status strip:** bot state (Running/Stopped + mode badge: MONITOR / DRY‑RUN /
  **LIVE**), uptime, ET‑day P&L, circuit‑breaker state, PAUSED banner if balance‑short.
- **Account balances (the requested feature):** two cards — **Polymarket USDC**
  (`get_balance_usdc`) and **Kalshi** (`get_balance_cents`/100), each with current
  value, a sparkline from `balances`, and last‑refresh age. A manual **Refresh** button.
- **P&L summary:** today / 7‑day realized P&L, win rate, settled vs pending count,
  window‑disagreement count (from `settlements`, mirrors `SettlementTracker.summary_line`).
- **Per‑coin tiles:** for each active coin — current poly/kalshi YES, current edge,
  secs to window close, open box exposure, entries this window.
- **Recent activity:** last ~10 trades + last settlement (live via WS).
- **Quick controls:** Start / Stop / Restart; mode switch.

### 7.2 Order Log
Purpose: full auditable history.
- Table over `trades` joined to `settlements` by `trade_id`: time (ET), coin, kind
  (entry/hedge/unwind/…), direction, qty, both legs (side · quote · sent · fill ·
  status ✓/✗), cost, edge, and — once settled — outcome (poly/kalshi up/down,
  AGREE/⚠DISAGREE), payout, realized P&L.
- Filters: coin, kind, mode, date range, status (filled / under‑filled / unwound),
  win/loss. Sort by time/P&L. CSV export.
- Row expand → full order responses (`raw_json`) for debugging a fill.
- A second tab for **Rejects** (`rejects` table): time, coin, reason, detail —
  the "why didn't it fire" view.

### 7.3 Bot Status
Purpose: operational health.
- Process: sidecar up, bot thread state, current `run_id`, start time, mode.
- Feeds: PolyMarket WS + Kalshi WS connected? last‑tick age per coin (red if
  > `ARB_MAX_STALENESS`). Clock‑drift offset from `clock`.
- Guards snapshot: current effective edge requirement (`_eff_edge` after the dynamic
  gap bump), avoid band, timing windows, liquidity floors, circuit‑breaker counters
  (day disagreements, day loss vs limits).
- Effective config: the exact values the *running* bot started with (`bot_runs.config_json`),
  with a diff vs the currently‑saved config so "you changed X, restart to apply" is obvious.
- Error feed: recent `app_events` (warn/error), tracebacks (today's `arb_errors.log`).

### 7.4 Bot Detail (per coin) — the management charts
Purpose: watch a live 15‑minute window and decide/understand box behavior.

**Window identity (`window_id`):** derive from the Kalshi `close_time` (or
`{coin}-updown-15m-{window_start}`) so all samples for one 15‑minute window group
together and the chart resets cleanly each window.

**Chart 1 — YES forward (the two markets):** time on X (window open → close), Y =
YES price 0–1. Two lines: PolyMarket YES ask and Kalshi YES ask, from
`price_samples`. Overlays: a 0.50 reference line, the `[ARB_AVOID_MIN, ARB_AVOID_MAX]`
band, and markers where entries/hedges fired (from `trades`). This is the spread the
arb feeds on, shown live.

**Chart 2 — start‑price gap (Pyth vs Kalshi):** Y = price ($). Lines: Kalshi
`floor_strike` (flat, the exact start), Poly start = Pyth‑at‑open (flat), and **live
BTC** (real‑time Pyth, `_pyth_now`) moving across. Shade the `[poly_start,
kalshi_start]` split band — the danger zone where the close landing between the two
references causes a settlement disagreement. A secondary readout shows `start_gap`
vs `ARB_MAX_STRIKE_DIFF` (whether the disagreement guard is suppressing entries) and
whether live BTC has moved decisively outside the band (the `ARB_BOX_SAFE_MARGIN`
"safe boost" condition from `_box_cap`).

**Below the charts:** this window's box state — which quarters are owned (Poly YES/NO,
Kalshi YES/NO), one‑sided exposure vs the effective cap, secs to close, and the live
edge for opening / completing.

> Data sources already exist in the bot: `price_samples` from the WS feeds'
> `yes_ask`; `gap_samples` from `_strike_gap` (cached Pyth/Coinbase/Binance @ open),
> `floor_strike`, and `_pyth_now` (live Pyth via Hermes). The only new work is
> *persisting* these per tick into the two sample tables.

### 7.5 Settings
The config form from §6 — grouped accordion, inline validation, masked secrets,
Test‑credentials, Save (writes DB + `.env`), and Apply & Restart. A LIVE‑mode toggle
guarded by a confirmation modal.

---

## 8. Real‑time data flow

```
bot tick (every ~1s, per coin)
   ├─ feeds give poly/kalshi yes/no ask ─▶ db.insert(price_samples) ─▶ pub('quote')
   ├─ _strike_gap / _pyth_now           ─▶ db.insert(gap_samples)   ─▶ pub('gap')
   ├─ _refresh_balances (throttled)     ─▶ db.insert(balances)      ─▶ pub('balance')
   ├─ heartbeat                          ─▶ db.insert(bot_heartbeat) ─▶ pub('heartbeat')
   ├─ on entry/hedge/unwind             ─▶ db.insert(trades)        ─▶ pub('trade')
   └─ on reject                          ─▶ db.insert(rejects)       ─▶ pub('reject')

settlement poll (separate cadence)
   └─ _settle                            ─▶ db.insert(settlements)   ─▶ pub('settlement')
```
The WS layer subscribes to `pub(...)` and forwards to the frontend; REST endpoints
serve history/aggregations from the same tables. The frontend keeps a short in‑memory
buffer for smooth chart updates and backfills from REST on screen open.

---

## 9. Security & secrets

- The DB holds **private keys** (`PK`, Kalshi PEM) and CLOB creds. Options, in
  preference order: (a) keep secrets in `.env`/PEM files referenced by path and store
  only non‑secret config in SQLite; (b) store secrets in the OS keychain via the
  desktop shell; (c) if stored in SQLite, encrypt the `config` rows where
  `is_secret=1`. **Recommended:** secrets stay in files (path‑referenced), SQLite
  holds only `is_secret=0` config — the UI edits secret *paths*, not raw key
  material, and masks any inline value.
- API binds to `127.0.0.1` only; the WS/REST server is never exposed externally.
- LIVE mode is gated: explicit toggle + confirmation + credential test. The mode is
  always visible (badge) so dry‑run vs live is never ambiguous.
- `app_events` records who/when started live, applied config, etc. (local audit).

---

## 10. Packaging & build

- **Sidecar:** ship the existing venv (incl. the vendored `py_clob_client_v2` fork)
  or freeze with PyInstaller into a single binary the shell spawns. Document the
  fork‑copy step from the README so packaging reproduces it.
- **Shell:** Tauri (smaller, Rust) preferred; Electron acceptable if the team is
  JS‑first. The shell finds/launches the sidecar, health‑checks it, then loads the UI.
- **Dev mode:** `uvicorn` + Vite dev server; **prod:** static frontend served by the
  shell, sidecar as bundled process.
- Targets: macOS first (dev machine is darwin), then Windows.

---

## 11. Phased implementation plan

1. **Persistence layer** — add `db.py`, create the schema, wire writes into
   `_record_entry`, `_record_hedge`, `_reject`, `_refresh_balances`,
   `SettlementTracker`, and add `price_samples` / `gap_samples` / `bot_heartbeat`
   inserts to the tick loop. Bot still runs from the terminal; verify the DB fills.
2. **Supervisor + headless run** — refactor `monitor.main()` → `monitor.run(control)`
   with a `stop_event` and headless flag; build `BotSupervisor`.
3. **FastAPI sidecar** — REST (status/data/config) + `/ws` pub/sub; `127.0.0.1`.
4. **Frontend skeleton** — shell + routing + WS client; Dashboard + Status first.
5. **Order Log + Settings** — tables/filters; config form from metadata; validation;
   Apply & Restart; credential test.
6. **Bot Detail charts** — YES‑forward + start‑gap charts wired to the sample tables
   and WS; box‑state panel.
7. **Packaging** — bundle sidecar + shell; LIVE‑mode guard; macOS build.

Each phase is independently testable; phase 1 alone is useful (structured history).

---

## 12. Open questions / risks

- **Config hot‑reload scope:** which `ARB_*` are safe to apply without a restart?
  Phase 1 = restart‑only; revisit per‑value later.
- **Sample volume:** ~1 row/s/coin in two tables — confirm retention/downsampling is
  enough; consider only sampling when a window is open and a coin is active.
- **Single‑writer discipline:** only the bot thread writes; the API must not write
  trading tables (it may write `config`/`app_events`). Enforce via a thin DB API.
- **`window_id` exactness:** lock the derivation so Poly and Kalshi samples for the
  "same" 15‑minute window align despite the ~32s platform offset (group by Kalshi
  close_time; store both platforms' open/close in the window meta).
- **Two settlement oracles** remain the core trading risk; the UI surfaces the
  agreement rate (§7.1 / `compare_results.py`) but does not change it.
```
