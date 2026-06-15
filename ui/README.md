# Arb Bot — Desktop UI

Control panel for the PolyMarket × Kalshi 15-minute arbitrage bot. Implements the
screens and API from [`../UI_DESIGN.md`](../UI_DESIGN.md). One folder, two parts:

```
ui/
├── frontend/   React + TypeScript + Vite + Tailwind v4 + Recharts
└── backend/    FastAPI sidecar (SQLite, bot supervisor, WebSocket)
```

This is **phase 1**: the full UI frame + API surface, running on **live mock data** so
every screen is interactive before the real bot is wired in. The mock generators in
`backend/mock.py` map 1:1 to the SQLite tables in `backend/db.py`; swap them for real
reads to go live (see *Wiring the bot* below).

## Screens
- **Dashboard** — bot status, both account balances (with sparklines), realized P&L, per-coin tiles, recent activity.
- **Order Log** — trades + rejects, filterable, with per-leg fill detail and settled P&L.
- **Bot Status** — process, feed health, clock, guards/circuit breaker.
- **Bot Detail** — per-coin live charts: YES-forward (Poly vs Kalshi) + start-price gap (Pyth vs Kalshi strike vs live BTC).
- **Settings** — every `.env` value, grouped/typed/validated, Save + Apply & Restart, credential test.

## Run (dev)

Two terminals.

**Backend** (port 8787):
```bash
cd ui/backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

**Frontend** (port 5173, proxies /api + /ws to the backend):
```bash
cd ui/frontend
npm install
npm run dev
```
Open http://localhost:5173 and click **Start** (top-right) to bring the mock bot live.

## Run (single process / packaged)
```bash
cd ui/frontend && npm run build      # emits frontend/dist
cd ../backend && python main.py      # serves the built UI at http://127.0.0.1:8787
```
For a true desktop window, wrap that URL with Tauri/Electron (or `pywebview`) — the
backend is already localhost-only. See `../UI_DESIGN.md` §10.

## Deploying to a Linux server

See **[DEPLOY.md](DEPLOY.md)** for full steps. Summary: build the frontend once
(`npm run build`), run the backend (which serves the built UI) under one venv via
systemd, and — since **port 80 is taken** — bind it to `127.0.0.1:8787` (configurable
with `ZB_PORT`) and reach it via an **SSH tunnel** (safest) or an **nginx reverse proxy
on an alternate port/subdomain with TLS + auth**. ⚠️ This UI holds private keys and can
place orders — never expose it on plain HTTP without auth.

## Wiring the real bot (next phase)
1. **Persistence** — add the inserts described in `UI_DESIGN.md` §4.3 to the bot's
   existing write points (`_record_entry`, `_reject`, `_refresh_balances`,
   `SettlementTracker._settle`, plus `price_samples`/`gap_samples` per tick).
2. **Supervisor** — replace the stub in `backend/main.py` (`BotSupervisor`) so
   `start()` spawns `monitor.run(control)` in a daemon thread with a `stop_event`.
3. **Endpoints** — replace each `mock.*` call with a SQLite query / live executor read.
4. **Config apply** — on `PUT /api/config` + restart, regenerate the project `.env`
   from the `config` table so a standalone `python monitor.py` stays consistent.
```
