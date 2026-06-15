"""Arb Bot UI sidecar — FastAPI.

Phase-1 scaffold: serves the full API surface from UI_DESIGN.md §5 with live mock
data, persists configuration to SQLite, and exposes bot start/stop/restart through a
BotSupervisor stub. Wiring the real bot is the next step — see integrate() notes.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from contextlib import asynccontextmanager
from typing import Dict, List, Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import live
import mock
from config_schema import SCHEMA, SECRET_KEYS
from live import live_balances

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SAMPLER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sampler.py")
TRADER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trader.py")
# Credential / config env keys passed to the sampler & trader subprocesses.
_CRED_KEYS = ("PK", "FUNDER_ADDRESS", "SIGNATURE_TYPE", "CLOB_API_KEY", "CLOB_SECRET",
              "CLOB_PASS_PHRASE", "KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY",
              "KALSHI_PRIVATE_KEY_PATH", "ARB_COINS")

# ── DB ──────────────────────────────────────────────────────────────────────
db.init()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_pump_loop())
    try:
        yield
    finally:
        task.cancel()
        bot._stop_child()


app = FastAPI(title="Arb Bot UI", lifespan=lifespan)


# ── Bot supervisor (stub) ─────────────────────────────────────────────────────
class BotSupervisor:
    """Owns the bot lifecycle. The stub flips state + records a run row; the real
    version spawns `monitor.run(control)` in a daemon thread (see UI_DESIGN.md §3)."""

    def __init__(self) -> None:
        self.running = False
        self.mode = "dry_run"
        self.started_at: Optional[float] = None
        self.run_id: Optional[int] = None
        self._child: Optional[subprocess.Popen] = None  # sampler (monitor) or trader (dry/live)

    def coins(self) -> List[str]:
        return [c.strip() for c in db.get_config().get("ARB_COINS", "btc").split(",") if c.strip()]

    def child_up(self) -> bool:
        return self._child is not None and self._child.poll() is None

    def _spawn(self, script: str, logname: str, extra_env: Dict[str, str]) -> None:
        """Launch a bot subprocess (sampler/trader) under a Python with the bot deps."""
        py = live._find_poly_python()
        if not py or not os.path.exists(script):
            db.log_event("warn", "supervisor", f"{os.path.basename(script)} not started "
                                               f"(no suitable Python/deps found)")
            return
        cfg = db.get_config()
        env = os.environ.copy()
        # Pass the FULL saved config (credentials + every ARB_* tunable) so the
        # trader/sampler honor the user's Settings (edge, lead=box, guards, …).
        for k, v in cfg.items():
            env[k] = v if v is not None else ""
        env["ARB_UI_DB"] = db.DB_PATH
        env["PYTHONPATH"] = PROJECT_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env.update(extra_env)
        try:
            log_f = open(os.path.join(os.path.dirname(script), logname), "a")
            self._child = subprocess.Popen([py, script], env=env, cwd=PROJECT_ROOT,
                                           stdout=log_f, stderr=log_f)
            db.log_event("info", "supervisor",
                         f"{os.path.basename(script)} started (pid {self._child.pid})")
        except Exception as e:  # noqa: BLE001
            db.log_event("error", "supervisor", f"{os.path.basename(script)} failed to start: {e}")

    def _stop_child(self) -> None:
        if self._child is not None:
            try:
                self._child.terminate()
                self._child.wait(timeout=8)
            except Exception:
                try:
                    self._child.kill()
                except Exception:
                    pass
            self._child = None

    def start(self, mode: str) -> None:
        if self.running:
            return
        self.running = True
        self.mode = mode
        self.started_at = time.time()
        cfg = db.get_config()
        safe_cfg = {k: ("***" if k in SECRET_KEYS else v) for k, v in cfg.items()}
        c = db.conn()
        cur = c.execute(
            "INSERT INTO bot_runs(started_at, mode, coins, config_json) VALUES (?,?,?,?)",
            (self.started_at, mode, cfg.get("ARB_COINS", "btc"), json.dumps(safe_cfg)),
        )
        c.commit()
        self.run_id = cur.lastrowid
        db.log_event("info", "supervisor", f"bot started ({mode})")
        # monitor = data only (sampler); dry_run/live = trade loop (trader, which also samples)
        if mode == "monitor":
            self._spawn(SAMPLER, "sampler.log", {})
        else:
            self._spawn(TRADER, "trader.log",
                        {"ARB_RUN_MODE": mode, "ARB_RUN_ID": str(self.run_id or 0)})

    def stop(self, reason: str = "user") -> None:
        self._stop_child()
        if not self.running:
            return
        self.running = False
        if self.run_id is not None:
            c = db.conn()
            c.execute("UPDATE bot_runs SET stopped_at=?, stop_reason=? WHERE id=?",
                      (time.time(), reason, self.run_id))
            c.commit()
        db.log_event("info", "supervisor", "bot stopped")
        self.started_at = None
        self.run_id = None

    def restart(self, mode: str) -> None:
        self.stop("restart")
        self.start(mode)


bot = BotSupervisor()


# ── WebSocket hub ─────────────────────────────────────────────────────────────
class Hub:
    def __init__(self) -> None:
        self.clients: List[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.clients:
            self.clients.remove(ws)

    async def broadcast(self, msg: dict) -> None:
        dead = []
        for ws in self.clients:
            try:
                await ws.send_text(json.dumps(msg))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


hub = Hub()


async def _pump_loop() -> None:
    """Push live updates to connected WebSocket clients once a second."""
    while True:
        try:
            if bot.running and hub.clients:
                now = time.time()
                coins = bot.coins()
                await hub.broadcast({"type": "heartbeat",
                                     "data": mock.status(bot.running, bot.mode, bot.started_at, coins)})
                for c in coins:
                    tile = mock.coin_tile(c, now)
                    await hub.broadcast({"type": "quote", "data": {
                        "coin": c, "poly_yes": tile["poly_yes"], "kalshi_yes": tile["kalshi_yes"],
                        "secs_to_close": tile["secs_to_close"]}})
                    series = mock.gap(c)
                    if series:
                        await hub.broadcast({"type": "gap", "data": {"coin": c, **series[-1]}})
        except Exception:
            pass
        await asyncio.sleep(1.0)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await hub.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(ws)


# ── Control ───────────────────────────────────────────────────────────────────
class ModeBody(BaseModel):
    mode: str = "dry_run"


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "db": True, "bot_running": bot.running}


@app.get("/api/bot/status")
def bot_status() -> dict:
    return mock.status(bot.running, bot.mode, bot.started_at, bot.coins())


@app.post("/api/bot/start")
def bot_start(body: ModeBody) -> dict:
    bot.start(body.mode)
    return {"ok": True, "running": bot.running}


@app.post("/api/bot/stop")
def bot_stop() -> dict:
    bot.stop()
    return {"ok": True, "running": bot.running}


@app.post("/api/bot/restart")
def bot_restart(body: ModeBody) -> dict:
    bot.restart(body.mode)
    return {"ok": True, "running": bot.running}


# ── Data ──────────────────────────────────────────────────────────────────────
def _balances_payload(force: bool = False) -> List[dict]:
    """Real balances from Kalshi + Polymarket using the saved credentials, with a
    persisted sparkline history. Falls back to value=None + an error message when a
    balance can't be read (so the UI explains *why* instead of showing a fake number)."""
    cfg = db.get_config()
    vals, errs = live_balances.get(cfg, force=force)
    c = db.conn()
    now = time.time()
    out = []
    for plat in ("poly", "kalshi"):
        v = vals.get(plat)
        if v is not None:
            c.execute("INSERT OR REPLACE INTO balances(ts, platform, usdc, source) VALUES (?,?,?,?)",
                      (now, plat, v, "live"))
        hist = [{"ts": r["ts"], "usdc": r["usdc"]} for r in c.execute(
            "SELECT ts, usdc FROM balances WHERE platform=? ORDER BY ts DESC LIMIT 60", (plat,))][::-1]
        out.append({
            "platform": plat,
            "usdc": v,
            "age_s": 0 if v is not None else 0,
            "history": hist,
            "source": "live" if v is not None else "error",
            "error": errs.get(plat),
        })
    c.commit()
    return out


def _coin_tiles() -> List[dict]:
    """Per-coin tiles from the latest real price samples (empty if the sampler
    hasn't written any yet)."""
    out = []
    for coin in bot.coins():
        wid = _latest_window(coin)
        if not wid:
            continue
        r = db.conn().execute(
            "SELECT poly_yes, kalshi_yes, secs_to_close FROM price_samples "
            "WHERE coin=? ORDER BY ts DESC LIMIT 1", (coin,)).fetchone()
        if not r:
            continue
        py, ky = r["poly_yes"], r["kalshi_yes"]
        edge = None
        if py is not None and ky is not None:
            # rough edge proxy: 1 − (cheaper YES + opposite cover NO)
            edge = round(1 - (min(py, ky) + (1 - max(py, ky))), 3)
        out.append({
            "coin": coin, "poly_yes": py, "kalshi_yes": ky,
            "edge": edge if edge is not None else 0.0,
            "secs_to_close": r["secs_to_close"],
            "box_open": 0, "box_cap": 0, "entries_this_window": 0,
        })
    return out


def _pnl_summary() -> Optional[dict]:
    c = db.conn()
    n = c.execute("SELECT COUNT(*) n FROM settlements").fetchone()["n"]
    entries = c.execute("SELECT COUNT(DISTINCT trade_id) n FROM trades WHERE kind='entry'").fetchone()["n"]
    if n == 0 and entries == 0:
        return None
    import datetime as _dt
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    midnight = _dt.datetime.now(et).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week = time.time() - 7 * 86400
    day_pnl = c.execute("SELECT COALESCE(SUM(pnl),0) s FROM settlements WHERE settled_at>=?", (midnight,)).fetchone()["s"]
    week_pnl = c.execute("SELECT COALESCE(SUM(pnl),0) s FROM settlements WHERE settled_at>=?", (week,)).fetchone()["s"]
    wins = c.execute("SELECT COUNT(*) n FROM settlements WHERE pnl>0").fetchone()["n"]
    dis = c.execute("SELECT COUNT(*) n FROM settlements WHERE agree=0").fetchone()["n"]
    return {
        "day_pnl": round(day_pnl, 2), "week_pnl": round(week_pnl, 2),
        "win_rate": (wins / n) if n else 0.0,
        "settled": n, "pending": max(0, entries - n), "disagreements": dis,
    }


@app.get("/api/dashboard")
def dashboard() -> dict:
    payload = mock.dashboard(bot.running, bot.mode, bot.started_at, bot.coins())
    payload["balances"] = _balances_payload()
    tiles = _coin_tiles()
    if tiles:
        payload["coins"] = tiles
    pnl = _pnl_summary()
    if pnl is not None:
        payload["pnl"] = pnl
    return payload


@app.get("/api/balances")
def balances() -> List[dict]:
    return _balances_payload(force=True)


@app.get("/api/trades")
def trades(coin: Optional[str] = None, kind: Optional[str] = None, limit: int = 100) -> List[dict]:
    where, params = [], []
    if coin:
        where.append("t.coin=?")
        params.append(coin)
    if kind and kind != "all":
        where.append("t.kind=?")
        params.append(kind)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(min(limit, 500))
    rows = db.conn().execute(
        f"SELECT t.* FROM trades t {clause} ORDER BY t.ts DESC LIMIT ?", params).fetchall()
    # join settlements by trade_id
    setts = {r["trade_id"]: r for r in db.conn().execute("SELECT * FROM settlements")}
    out = []
    for r in rows:
        d = dict(r)
        s = setts.get(r["trade_id"])
        d["outcome"] = ({"poly": s["poly_outcome"], "kalshi": s["kalshi_outcome"],
                         "agree": bool(s["agree"]), "pnl": s["pnl"]} if s else None)
        out.append(d)
    return out


@app.get("/api/rejects")
def rejects(limit: int = 100) -> List[dict]:
    rows = db.conn().execute(
        "SELECT ts, coin, reason, detail FROM rejects ORDER BY ts DESC LIMIT ?",
        (min(limit, 500),)).fetchall()
    return [dict(r) for r in rows]


LOG_FILES = {
    "monitor": "monitor.log",
    "trades": "arb_trades.txt",
    "rejects": "arb_rejects.txt",
    "errors": "arb_errors.log",
}


def _tail(path: str, limit: int) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-limit:]]
    except FileNotFoundError:
        return [f"(no file yet: {os.path.basename(path)})"]
    except OSError as e:
        return [f"(cannot read {os.path.basename(path)}: {e})"]


@app.get("/api/logs")
def logs(source: str = "events", limit: int = 400) -> dict:
    available = ["events"] + list(LOG_FILES)
    if source == "events":
        rows = db.conn().execute(
            "SELECT ts, level, source, message FROM app_events ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        lines = [
            f"{time.strftime('%H:%M:%S', time.localtime(r['ts']))}  [{r['level']:<5}] {r['source']}: {r['message']}"
            for r in reversed(rows)
        ]
        if not lines:
            lines = ["(no app events yet — start/stop the bot or change config to generate some)"]
    else:
        fname = LOG_FILES.get(source)
        if not fname:
            return {"source": source, "lines": [f"(unknown source: {source})"], "available": available}
        lines = _tail(os.path.join(PROJECT_ROOT, fname), limit)
    return {"source": source, "lines": lines, "available": available}


def _latest_window(coin: str) -> Optional[str]:
    row = db.conn().execute(
        "SELECT window_id FROM price_samples WHERE coin=? ORDER BY ts DESC LIMIT 1", (coin,)
    ).fetchone()
    return row["window_id"] if row else None


@app.get("/api/coins/{coin}/window")
def coin_window(coin: str) -> dict:
    wid = _latest_window(coin)
    if not wid:
        return {"coin": coin, "window_id": "", "open_ts": 0, "close_ts": 0,
                "secs_to_close": None, "poly_start": None, "poly_start_src": None,
                "kalshi_strike": None, "start_gap": None,
                "box": {"py": 0, "pn": 0, "ky": 0, "kn": 0}}
    open_ts = int(wid.rsplit("-", 1)[-1])
    pr = db.conn().execute(
        "SELECT secs_to_close FROM price_samples WHERE coin=? AND window_id=? ORDER BY ts DESC LIMIT 1",
        (coin, wid)).fetchone()
    g = db.conn().execute(
        "SELECT poly_start, poly_start_src, kalshi_strike, start_gap FROM gap_samples "
        "WHERE coin=? AND window_id=? ORDER BY ts DESC LIMIT 1", (coin, wid)).fetchone()
    b = db.conn().execute(
        "SELECT py_kn, pn_ky FROM box_state WHERE coin=? AND window_id=?", (coin, wid)).fetchone()
    pykn = b["py_kn"] if b else 0
    pnky = b["pn_ky"] if b else 0
    return {
        "coin": coin, "window_id": wid, "open_ts": open_ts, "close_ts": open_ts + 900,
        "secs_to_close": pr["secs_to_close"] if pr else None,
        "poly_start": g["poly_start"] if g else None,
        "poly_start_src": g["poly_start_src"] if g else None,
        "kalshi_strike": g["kalshi_strike"] if g else None,
        "start_gap": g["start_gap"] if g else None,
        # PY_KN pairs own Poly-YES + Kalshi-NO; PN_KY own Poly-NO + Kalshi-YES.
        "box": {"py": pykn, "kn": pykn, "pn": pnky, "ky": pnky},
    }


@app.get("/api/coins/{coin}/prices")
def coin_prices(coin: str) -> List[dict]:
    wid = _latest_window(coin)
    if not wid:
        return []
    rows = db.conn().execute(
        "SELECT ts, secs_to_close, poly_yes, kalshi_yes FROM price_samples "
        "WHERE coin=? AND window_id=? ORDER BY ts ASC", (coin, wid)).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/coins/{coin}/gap")
def coin_gap(coin: str) -> List[dict]:
    wid = _latest_window(coin)
    if not wid:
        return []
    close_ts = int(wid.rsplit("-", 1)[-1]) + 900  # gap_samples has no secs_to_close col
    rows = db.conn().execute(
        "SELECT ts, poly_start, kalshi_strike, live_btc FROM gap_samples "
        "WHERE coin=? AND window_id=? ORDER BY ts ASC", (coin, wid)).fetchall()
    return [{**dict(r), "secs_to_close": close_ts - r["ts"]} for r in rows]


# ── Config ────────────────────────────────────────────────────────────────────
@app.get("/api/config")
def get_config() -> List[dict]:
    stored = db.get_config()
    out = []
    for f in SCHEMA:
        val = stored.get(f["key"], f["value"])
        if f["is_secret"] and val:
            val = ""  # never send secret material to the client
        out.append({**f, "value": val})
    return out


@app.put("/api/config")
def put_config(changes: Dict[str, str]) -> dict:
    # Don't overwrite a secret with an empty string (means "unchanged" from the UI).
    clean = {k: v for k, v in changes.items() if not (k in SECRET_KEYS and v == "")}
    db.set_config(clean)
    db.log_event("info", "api", f"config updated: {', '.join(clean) or '(secrets only/none)'}")
    return {"ok": True, "updated": list(clean)}


@app.post("/api/config/test-credentials")
def test_credentials() -> dict:
    """Actually probe both venues: fetch live balances with the saved creds."""
    cfg = db.get_config()
    vals, errs = live_balances.get(cfg, force=True)
    kalshi_ok = vals.get("kalshi") is not None
    poly_ok = vals.get("poly") is not None
    parts = []
    parts.append(f"Kalshi: ${vals['kalshi']:.2f}" if kalshi_ok else f"Kalshi: {errs.get('kalshi')}")
    parts.append(f"Poly: ${vals['poly']:.2f}" if poly_ok else f"Poly: {errs.get('poly')}")
    return {"kalshi": kalshi_ok, "poly": poly_ok, "detail": " | ".join(parts)}


# ── Serve built frontend (prod) ───────────────────────────────────────────────
DIST = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
if os.path.isdir(DIST):
    app.mount("/", StaticFiles(directory=DIST, html=True), name="static")
else:
    @app.get("/")
    def _no_dist() -> JSONResponse:
        return JSONResponse(
            {"msg": "Frontend not built. Run `npm run dev` in ui/frontend (proxied), "
                    "or `npm run build` to serve it from here."},
        )


if __name__ == "__main__":
    import uvicorn

    # Configurable for deployment. Keep the default bound to localhost — this app
    # holds private keys and can place orders, so never expose it directly without
    # a reverse proxy + auth + TLS (see ui/DEPLOY.md). Port 8787 avoids clashing
    # with anything on :80.
    host = os.environ.get("ZB_HOST", "127.0.0.1")
    port = int(os.environ.get("ZB_PORT", "8787"))
    uvicorn.run(app, host=host, port=port)
