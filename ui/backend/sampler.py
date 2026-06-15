"""Live market-data sampler.

Runs the bot's REAL PolyMarket + Kalshi feeds (the same code monitor.py uses) and
writes price_samples + gap_samples into the UI's SQLite DB once per interval, so the
Bot Detail charts show actual live YES asks and the Pyth-vs-Kalshi start gap.

Run with a Python that has the bot deps (websockets, cryptography, py_clob_client_v2),
with the project root on PYTHONPATH. Credentials + coins come from environment vars
set by the backend supervisor. Writes to $ARB_UI_DB. Logs go to stderr.

This is the "bot writes to SQLite directly" path from UI_DESIGN.md §4, scoped to the
market-data tables.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone

import requests

import polymarket_client as poly
import kalshi_client as kalshi_mod
from arbitrage import _pyth_spot, _coinbase_spot, _binance_spot, _PYTH_ID

DB_PATH = os.environ["ARB_UI_DB"]
COINS = [c.strip().lower() for c in os.environ.get("ARB_COINS", "btc").split(",") if c.strip()]
INTERVAL = float(os.environ.get("ARB_SAMPLE_SECS", "1.5"))
REDISCOVER_EVERY = 120.0

_live_px: dict = {}


def log(*a):
    print("[sampler]", *a, file=sys.stderr, flush=True)


def _normalize_pem(s: str) -> str:
    s = s.strip()
    if "\\n" in s:
        s = s.replace("\\n", "\n")
    if "\n" in s and "-----BEGIN" in s:
        return s
    m = re.match(r"(-----BEGIN [A-Z0-9 ]+-----)(.*?)(-----END [A-Z0-9 ]+-----)", s.replace("\n", " "))
    if not m:
        return s
    header, body, footer = m.group(1), re.sub(r"\s+", "", m.group(2)), m.group(3)
    wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"{header}\n{wrapped}\n{footer}\n"


def prep_kalshi_key() -> None:
    """Ensure the bot's KalshiClient can load the key: if only an inline PEM is set
    (possibly single-line), normalize it to a temp .pem file and point the path env
    at it. KalshiClient.from_env reads KALSHI_PRIVATE_KEY_PATH / KALSHI_PRIVATE_KEY."""
    path = (os.environ.get("KALSHI_PRIVATE_KEY_PATH") or "").strip()
    if path and os.path.exists(path):
        return  # a real key file already
    inline = (os.environ.get("KALSHI_PRIVATE_KEY") or "").strip()
    if not inline:
        return
    pem = _normalize_pem(inline)
    fd, tmp = tempfile.mkstemp(prefix="kalshi_", suffix=".pem")
    with os.fdopen(fd, "w") as f:
        f.write(pem)
    os.chmod(tmp, 0o600)
    os.environ["KALSHI_PRIVATE_KEY_PATH"] = tmp
    os.environ.pop("KALSHI_PRIVATE_KEY", None)  # force the loader to use the clean file
    log("normalized inline Kalshi PEM ->", tmp)


def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def close_ts(m: dict) -> float | None:
    s = (m.get("close_time") or m.get("end_date") or "").replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def pyth_now(coin: str) -> float | None:
    fid = _PYTH_ID.get(coin)
    if not fid:
        return None
    px, ts = _live_px.get(coin, (None, 0.0))
    if px is not None and time.time() - ts < 2.0:
        return px
    try:
        r = requests.get("https://hermes.pyth.network/v2/updates/price/latest",
                         params={"ids[]": fid}, timeout=4)
        if r.status_code == 200:
            parsed = r.json().get("parsed") or []
            if parsed:
                pr = parsed[0]["price"]
                px = int(pr["price"]) * (10 ** int(pr["expo"]))
                _live_px[coin] = (px, time.time())
                return px
    except Exception:
        pass
    return px


def open_price(coin: str, open_ts: int):
    for fn, src in ((_pyth_spot, "Pyth"), (_coinbase_spot, "Coinbase"), (_binance_spot, "Binance")):
        v = fn(coin, open_ts)
        if v is not None:
            return v, src
    return None, None


def discover():
    pm = poly.fetch_15m_markets(COINS)
    kc = kalshi_mod.KalshiClient.from_env()
    km = kc.fetch_15m_markets(COINS)
    pfeed = poly.PolyMarketFeed(pm)
    kfeed = kc.make_feed(km)
    pfeed.start()
    if kfeed:
        kfeed.start()
    else:
        log("Kalshi feed not started (no key) — kalshi_yes will be from REST snapshot only")
    by_coin = {}
    for m in pm:
        by_coin.setdefault(m.get("coin", ""), {})["poly"] = m
    for m in km:
        by_coin.setdefault(m.get("coin", ""), {})["kalshi"] = m
    log(f"discovered: poly={len(pm)} kalshi={len(km)} coins={list(by_coin)}")
    return pfeed, kfeed, by_coin


def main():
    log(f"start db={DB_PATH} coins={COINS} interval={INTERVAL}s")
    prep_kalshi_key()
    conn = db()
    pfeed = kfeed = None
    by_coin = {}
    last_discover = 0.0
    open_cache: dict = {}  # window_id -> (poly_start, src)

    while True:
        try:
            now = time.time()
            need = (now - last_discover > REDISCOVER_EVERY) or not by_coin
            if not need:
                # rediscover early if any window has closed
                for pair in by_coin.values():
                    km = pair.get("kalshi") or pair.get("poly")
                    ct = close_ts(km) if km else None
                    if ct is not None and ct - now < 1:
                        need = True
                        break
            if need:
                try:
                    if pfeed:
                        pfeed.stop()
                    if kfeed:
                        kfeed.stop()
                except Exception:
                    pass
                pfeed, kfeed, by_coin = discover()
                last_discover = now
                time.sleep(2.0)  # let feeds populate first quotes
                continue

            # 1) Prices first — fast (in-memory feed reads) so the chart fills quickly.
            rows_p, meta = [], []
            for coin, pair in by_coin.items():
                if not coin:
                    continue
                pm = pair.get("poly")
                km = pair.get("kalshi")
                ct = close_ts(km) if km else (close_ts(pm) if pm else None)
                if ct is None:
                    continue
                open_ts = int(ct) - 900
                wid = f"{coin}-{open_ts}"
                rows_p.append((now, coin, wid, (pm or {}).get("yes_ask"), (pm or {}).get("no_ask"),
                               (km or {}).get("yes_ask"), (km or {}).get("no_ask"), ct - now))
                meta.append((coin, km, wid, open_ts))
            if rows_p:
                conn.executemany(
                    "INSERT OR REPLACE INTO price_samples"
                    "(ts,coin,window_id,poly_yes,poly_no,kalshi_yes,kalshi_no,secs_to_close)"
                    " VALUES (?,?,?,?,?,?,?,?)", rows_p)
                conn.commit()

            # 2) Gap second — may hit the network (Pyth open price / live BTC); cached.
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
        except Exception as e:  # noqa: BLE001
            log("loop error:", repr(e)[:200])
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
