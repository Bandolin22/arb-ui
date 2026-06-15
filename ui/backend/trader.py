"""Headless arbitrage runner for the UI.

Replicates monitor.py's trade loop WITHOUT the Rich dashboard, and persists every
entry / hedge / reject / settlement into the UI's SQLite DB so the Order Log shows
real activity. Also writes price/gap samples (so the Detail charts work in this mode
without a separate sampler).

Run with a Python that has the bot deps, project root on PYTHONPATH. Credentials,
coins, mode (ARB_RUN_MODE=dry_run|live) and ARB_UI_DB come from the environment, set
by the backend supervisor. dry_run is the default — live places REAL orders.

NOTE: does NOT import monitor.py (that calls load_dotenv(override=True), which would
clobber the credentials the supervisor passes via env).
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests as _req

import clock
import polymarket_client as poly
import kalshi_client as kalshi_mod
import settlement as settlement_mod
from arbitrage import ArbExecutor, _poly_fill_price, _kalshi_fill_price
from divergence import DivergenceTracker
from kalshi_orders import KalshiOrderClient
from polymarket_orders import PolyOrderClient
from settlement import SettlementTracker

# Platform resolutions for 15m markets can finalize well after window close (Kalshi
# BRTI finalization, Poly oracle). The bot's default 30-min give-up drops them before
# they resolve → stuck "pending" in the UI. Retry for hours instead so dry-run
# results actually settle. Override with ARB_SETTLE_GIVEUP_SECS.
settlement_mod.GIVE_UP_SECS = int(os.environ.get("ARB_SETTLE_GIVEUP_SECS", str(6 * 3600)))

from sampler import prep_kalshi_key, open_price, pyth_now, close_ts

DB_PATH = os.environ["ARB_UI_DB"]
COINS = [c.strip().lower() for c in os.environ.get("ARB_COINS", "btc").split(",") if c.strip()]
MODE = os.environ.get("ARB_RUN_MODE", "dry_run").strip().lower()
DRY = MODE != "live"
RUN_ID = int(os.environ.get("ARB_RUN_ID", "0") or 0)

TICK = 0.3
SAMPLE_EVERY = 1.5
SETTLE_EVERY = 30
VOL_EVERY = 30
DISCOVERY_EVERY = 60
CLOCK_EVERY = 300
ROLLOVER_RETRY = 3.0

_stop = threading.Event()


def log(*a):
    print("[trader]", *a, file=sys.stderr, flush=True)


def db_write(sql: str, params=()):
    """Thread-safe one-shot write (execute() may call writers from worker threads)."""
    try:
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.execute("PRAGMA busy_timeout=5000")
        c.execute(sql, params)
        c.commit()
        c.close()
    except Exception as e:  # noqa: BLE001
        log("db_write error:", repr(e)[:160])


def sync_clock():
    try:
        r = _req.get("https://api.elections.kalshi.com/trade-api/v2/markets",
                     params={"limit": 1}, timeout=5)
        d = r.headers.get("Date", "")
        if d:
            server = parsedate_to_datetime(d).astimezone(timezone.utc)
            clock.set_offset((server - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        pass


def any_expired(markets, key) -> bool:
    if not markets:
        return True
    now = clock.now_utc()
    for m in markets:
        t = m.get(key, "")
        if not t:
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= now:
                return False
        except Exception:
            continue
    return True


# ── Executor + settlement that also persist to the UI DB ──────────────────────
class DbExecutor(ArbExecutor):
    cur_coin = ""
    _rej_ts: dict = {}

    def _record_entry(self, trade_id, coin, opp, qty, poly_res, kalshi_res, box_note=""):
        super()._record_entry(trade_id, coin, opp, qty, poly_res, kalshi_res, box_note)
        try:
            pl = opp.lead if opp.lead.platform == "poly" else opp.cover
            kl = opp.lead if opp.lead.platform == "kalshi" else opp.cover
            cost = self._pair_cost(opp.lead, opp.cover, qty)
            edge = (qty - cost) / qty if qty else opp.edge
            db_write(
                "INSERT INTO trades(trade_id,run_id,ts,coin,kind,direction,qty,edge,cost,"
                "poly_side,poly_quote,poly_fill,poly_status,kalshi_side,kalshi_quote,"
                "kalshi_fill,kalshi_status,note,raw_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (trade_id, RUN_ID, time.time(), coin, "entry", opp.direction, qty, edge, cost,
                 pl.side, pl.ask, _poly_fill_price(poly_res), poly_res.get("status", "?"),
                 kl.side, kl.ask, _kalshi_fill_price(kalshi_res), kalshi_res.get("status", "?"),
                 box_note, json.dumps({"poly": poly_res, "kalshi": kalshi_res}, default=str)[:4000]))
        except Exception as e:  # noqa: BLE001
            log("entry persist error:", repr(e)[:160])

    def _record_hedge(self, coin, need, locked, placed, secs_left):
        super()._record_hedge(coin, need, locked, placed, secs_left)
        try:
            legs = ", ".join(f"{p}.{leg.side}x{f}@{leg.ask:.2f}" for p, leg, f, _ in placed)
            db_write(
                "INSERT INTO trades(trade_id,run_id,ts,coin,kind,direction,qty,note) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("", RUN_ID, time.time(), coin, "hedge", "", need,
                 f"locked poly {locked['poly']}/{need} kalshi {locked['kalshi']}/{need} | {legs}"))
        except Exception as e:  # noqa: BLE001
            log("hedge persist error:", repr(e)[:160])

    def _reject(self, reason, detail=""):
        super()._reject(reason, detail)
        now = time.time()
        if now - self._rej_ts.get(reason, 0) >= 15:  # throttle: one row per reason / 15s
            self._rej_ts[reason] = now
            db_write("INSERT INTO rejects(ts,run_id,coin,reason,detail) VALUES (?,?,?,?,?)",
                     (now, RUN_ID, self.cur_coin, reason, detail))


class DbSettlement(SettlementTracker):
    def _settle(self, rec, poly_out, kalshi_out):
        super()._settle(rec, poly_out, kalshi_out)
        try:
            outcome = {"poly": poly_out, "kalshi": kalshi_out}

            def pay(leg):
                o = outcome[leg["platform"]]
                won = (leg["side"] == "yes" and o == "up") or (leg["side"] == "no" and o == "down")
                return leg["qty"] if won else 0.0

            payout = pay(rec["lead"]) + pay(rec["cover"])
            cost = rec["cost"]
            db_write(
                "INSERT INTO settlements(trade_id,settled_at,coin,poly_outcome,kalshi_outcome,"
                "agree,cost,payout,pnl) VALUES (?,?,?,?,?,?,?,?,?)",
                (rec.get("trade_id", ""), time.time(), rec.get("coin", ""), poly_out, kalshi_out,
                 1 if poly_out == kalshi_out else 0, cost, payout, round(payout - cost, 4)))
        except Exception as e:  # noqa: BLE001
            log("settle persist error:", repr(e)[:160])


def write_samples(conn, poly_markets, kalshi_markets, open_cache, executor=None):
    now = time.time()
    pby = {m.get("coin"): m for m in poly_markets}
    kby = {m.get("coin"): m for m in kalshi_markets}
    rows_p, meta, rows_b = [], [], []
    for coin in COINS:
        pm, km = pby.get(coin), kby.get(coin)
        ct = close_ts(km) if km else (close_ts(pm) if pm else None)
        if ct is None:
            continue
        open_ts = int(ct) - 900
        wid = f"{coin}-{open_ts}"
        rows_p.append((now, coin, wid, (pm or {}).get("yes_ask"), (pm or {}).get("no_ask"),
                       (km or {}).get("yes_ask"), (km or {}).get("no_ask"), ct - now))
        meta.append((coin, km, wid, open_ts))
        if executor is not None and pm and km:
            try:
                box = executor._box.get(executor._key(pm, km), {"PY_KN": 0, "PN_KY": 0})
                rows_b.append((coin, wid, int(box.get("PY_KN", 0)), int(box.get("PN_KY", 0)), now))
            except Exception as e:  # noqa: BLE001
                log("box persist error:", repr(e)[:160])
    if rows_b:
        conn.executemany(
            "INSERT OR REPLACE INTO box_state(coin,window_id,py_kn,pn_ky,updated_at)"
            " VALUES (?,?,?,?,?)", rows_b)
        conn.commit()
    if rows_p:
        conn.executemany(
            "INSERT OR REPLACE INTO price_samples"
            "(ts,coin,window_id,poly_yes,poly_no,kalshi_yes,kalshi_no,secs_to_close)"
            " VALUES (?,?,?,?,?,?,?,?)", rows_p)
        conn.commit()
    rows_g = []
    for coin, km, wid, open_ts in meta:
        if wid not in open_cache:
            open_cache[wid] = open_price(coin, open_ts)
        ps, src = open_cache[wid]
        strike = (km or {}).get("floor_strike")
        try:
            strike = float(strike) if strike is not None else None
        except (TypeError, ValueError):
            strike = None
        gap = abs(strike - ps) if (strike is not None and ps is not None) else None
        rows_g.append((now, coin, wid, ps, src, strike, gap, pyth_now(coin)))
    if rows_g:
        conn.executemany(
            "INSERT OR REPLACE INTO gap_samples"
            "(ts,coin,window_id,poly_start,poly_start_src,kalshi_strike,start_gap,live_btc)"
            " VALUES (?,?,?,?,?,?,?,?)", rows_g)
        conn.commit()


def main():
    log(f"start mode={MODE} dry={DRY} coins={COINS} run_id={RUN_ID}")
    prep_kalshi_key()
    sync_clock()

    kalshi = kalshi_mod.KalshiClient.from_env()
    poly_orders = PolyOrderClient.from_env(dry_run=DRY)
    kalshi_orders = KalshiOrderClient.from_env(dry_run=DRY)
    settlement = DbSettlement(poly_fee=float(os.getenv("ARB_POLY_FEE", "0.0")),
                              kalshi_fee=float(os.getenv("ARB_KALSHI_FEE", "0.07")))
    executor = DbExecutor(poly_orders, kalshi_orders, dry_run=DRY, settlement=settlement)
    settlement.on_result = executor.note_result
    log(f"executor armed: edge>={executor.edge*100:.0f}c lead={executor.lead_mode} "
        f"max_orders={executor.max_orders}")

    poly_markets = poly.fetch_15m_markets(COINS)
    kalshi_markets = kalshi.fetch_15m_markets(COINS)
    poly_feed = poly.PolyMarketFeed(poly_markets)
    kalshi_feed = kalshi.make_feed(kalshi_markets)
    poly_feed.start()
    if kalshi_feed:
        kalshi_feed.start()
    else:
        log("WARNING: Kalshi WS feed not started (key issue) — kalshi prices via REST only")
    log(f"discovered poly={len(poly_markets)} kalshi={len(kalshi_markets)}")

    trackers = {c: DivergenceTracker(log_path="arb_log.txt",
                                     threshold_pct=float(os.getenv("ARB_DIVERGENCE_PCT", "4.0")),
                                     label=c) for c in COINS}
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    open_cache: dict = {}

    discovery_secs = float(DISCOVERY_EVERY)
    clock_secs = float(CLOCK_EVERY)
    settle_secs = float(SETTLE_EVERY)
    vol_secs = 0.0
    sample_secs = 0.0
    rollover = False

    while not _stop.is_set():
        try:
            if clock_secs <= 0:
                sync_clock()
                clock_secs = CLOCK_EVERY

            if not rollover and (any_expired(poly_markets, "end_date") or
                                 any_expired(kalshi_markets, "close_time")):
                rollover = True
                discovery_secs = 0
                for t in trackers.values():
                    t.reset_warmup()

            if discovery_secs <= 0:
                np_, nk_ = poly.fetch_15m_markets(COINS), kalshi.fetch_15m_markets(COINS)
                if np_ and [m["id"] for m in np_] != [m["id"] for m in poly_markets]:
                    poly_markets = np_
                    poly_feed.update_markets(poly_markets)
                if nk_ and [m["ticker"] for m in nk_] != [m["ticker"] for m in kalshi_markets]:
                    kalshi_markets = nk_
                    if kalshi_feed:
                        kalshi_feed.update_markets(kalshi_markets)
                if rollover:
                    if not (any_expired(poly_markets, "end_date") or
                            any_expired(kalshi_markets, "close_time")):
                        rollover = False
                        discovery_secs = DISCOVERY_EVERY
                        for t in trackers.values():
                            t.reset_warmup()
                    else:
                        discovery_secs = ROLLOVER_RETRY
                else:
                    discovery_secs = DISCOVERY_EVERY

            if not kalshi_feed:
                kalshi.refresh_prices(kalshi_markets)

            if vol_secs <= 0:
                threading.Thread(target=poly.refresh_volumes, args=(poly_markets,),
                                 daemon=True).start()
                vol_secs = VOL_EVERY

            if settle_secs <= 0:
                settlement.poll()
                settle_secs = SETTLE_EVERY

            if not rollover:
                pby = {m.get("coin"): m for m in poly_markets}
                kby = {m.get("coin"): m for m in kalshi_markets}
                executor.refresh_balance_if_new_window(pby, kby)
                executor.prewarm(pby, kby)
                for coin, tracker in trackers.items():
                    pm, km = pby.get(coin), kby.get(coin)
                    tracker.update(pm.get("yes_price") if pm else None,
                                   km.get("yes_mid") if km else None)
                    if not tracker.warming_up:
                        executor.cur_coin = coin
                        opp = executor.evaluate(pm, km)
                        if opp is not None:
                            executor.execute(opp, pm, km)
                executor.force_complete_open_boxes(pby, kby)

            if sample_secs <= 0:
                write_samples(conn, poly_markets, kalshi_markets, open_cache, executor)
                sample_secs = SAMPLE_EVERY

            _stop.wait(TICK)
            discovery_secs -= TICK
            clock_secs -= TICK
            vol_secs -= TICK
            settle_secs -= TICK
            sample_secs -= TICK
        except Exception as exc:  # noqa: BLE001
            log("loop error:", repr(exc)[:200])
            try:
                import traceback
                with open(os.path.join(os.path.dirname(__file__), "trader_errors.log"), "a") as f:
                    f.write(f"\n=== {datetime.now().isoformat()} ===\n{traceback.format_exc()}")
            except OSError:
                pass
            _stop.wait(TICK)

    log("stopping — feeds down")
    try:
        poly_feed.stop()
        if kalshi_feed:
            kalshi_feed.stop()
    except Exception:
        pass


def _handle_term(*_):
    _stop.set()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGINT, _handle_term)
    main()
