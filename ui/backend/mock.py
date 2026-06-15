"""Mock data so the UI is fully alive before the real bot is wired in.

Everything here is time-derived (sin/cos of the clock) so charts move and balances
drift on their own. Replace these functions with reads from the SQLite tables (and
the live ArbExecutor state) when integrating the bot — the shapes match lib/types.ts.
"""

from __future__ import annotations

import hashlib
import math
import time

WINDOW = 900  # 15 minutes


def _seed(s: str) -> float:
    return int(hashlib.md5(s.encode()).hexdigest(), 16) % 1000 / 1000.0


def window_open(now: float) -> float:
    return math.floor(now / WINDOW) * WINDOW


def secs_to_close(now: float) -> float:
    return window_open(now) + WINDOW - now


def window_id(coin: str, now: float) -> str:
    return f"{coin}-{int(window_open(now))}"


def _yes(coin: str, plat: str, now: float) -> float:
    base = 0.5 + 0.18 * math.sin(now / 90 + _seed(coin) * 6)
    skew = 0.015 if plat == "poly" else -0.015
    wob = 0.01 * math.sin(now / 7 + _seed(coin + plat) * 6)
    return max(0.02, min(0.98, base + skew + wob))


def coin_tile(coin: str, now: float) -> dict:
    py, ky = _yes(coin, "poly", now), _yes(coin, "kalshi", now)
    cover = min(py, 1 - ky)
    edge = max(0.0, 0.5 + 0.5 - (max(py, ky) + min(1 - py, 1 - ky))) if False else round(0.04 + 0.05 * abs(math.sin(now / 60 + _seed(coin) * 3)), 3)
    return {
        "coin": coin,
        "poly_yes": round(py, 3),
        "kalshi_yes": round(ky, 3),
        "edge": edge,
        "secs_to_close": round(secs_to_close(now)),
        "box_open": int(4 + 3 * abs(math.sin(now / 120))),
        "box_cap": 12,
        "entries_this_window": int(2 + 2 * abs(math.cos(now / 200))),
    }


def balance(plat: str, now: float) -> dict:
    base = 540.0 if plat == "poly" else 380.0
    hist = []
    for i in range(40, 0, -1):
        t = now - i * 60
        v = base + 30 * math.sin(t / 800 + _seed(plat) * 6) + 8 * math.sin(t / 120)
        hist.append({"ts": round(t), "usdc": round(v, 2)})
    cur = base + 30 * math.sin(now / 800 + _seed(plat) * 6) + 8 * math.sin(now / 120)
    return {"platform": plat, "usdc": round(cur, 2), "age_s": now % 18, "history": hist}


def status(running: bool, mode: str, started: float | None, coins: list[str]) -> dict:
    now = time.time()
    return {
        "running": running,
        "mode": mode,
        "uptime_s": (now - started) if (running and started) else 0,
        "run_id": 1 if running else None,
        "poly_up": running,
        "kalshi_up": running,
        "poly_age_s": (now % 2) if running else None,
        "kalshi_age_s": (now % 3) if running else None,
        "clock_offset_ms": 12.0,
        "paused": False,
        "day_halted": False,
        "last_error": None,
        "active_coins": coins if running else [],
    }


def dashboard(running: bool, mode: str, started: float | None, coins: list[str]) -> dict:
    now = time.time()
    return {
        "status": status(running, mode, started, coins),
        "balances": [balance("poly", now), balance("kalshi", now)],
        "pnl": {
            "day_pnl": round(6.4 * math.sin(now / 1500), 2),
            "week_pnl": 41.85,
            "win_rate": 0.86,
            "settled": 73,
            "pending": 3,
            "disagreements": 5,
        },
        "coins": [coin_tile(c, now) for c in (coins or ["btc"])],
    }


def trades(limit: int, coin: str | None, kind: str | None) -> list[dict]:
    now = time.time()
    out = []
    dirs = ["PY_KN", "PN_KY"]
    kinds = ["entry", "entry", "hedge", "unwind", "entry"]
    coins = ["btc", "eth", "sol"]
    for i in range(120):
        c = coins[i % len(coins)]
        k = kinds[i % len(kinds)]
        if coin and c != coin:
            continue
        if kind and kind != "all" and k != kind:
            continue
        ts = now - i * 137
        pq, kq = round(0.3 + 0.2 * _seed(f"{i}p"), 3), round(0.4 + 0.2 * _seed(f"{i}k"), 3)
        cost = round((pq + kq) * (3 + i % 4), 2)
        settled = i > 3
        pnl = round((0.5 - _seed(f"{i}pnl")) * 4, 2)
        agree = _seed(f"{i}a") > 0.12
        out.append({
            "id": 10000 - i,
            "trade_id": str(900 - i),
            "ts": round(ts),
            "coin": c,
            "kind": k,
            "direction": dirs[i % 2],
            "qty": 3 + i % 4,
            "edge": round(0.04 + 0.04 * _seed(f"{i}e"), 3),
            "cost": cost,
            "poly_side": "yes" if i % 2 == 0 else "no",
            "poly_quote": pq,
            "poly_fill": round(pq - 0.004, 3),
            "poly_status": "DRY-RUN",
            "kalshi_side": "no" if i % 2 == 0 else "yes",
            "kalshi_quote": kq,
            "kalshi_fill": round(kq - 0.002, 3),
            "kalshi_status": "DRY-RUN" if k != "unwind" else "PLACED",
            "note": "" if k != "hedge" else "box completed PN_KY",
            "outcome": None if not settled else {
                "poly": "up" if agree else "up",
                "kalshi": "up" if agree else "down",
                "agree": agree,
                "pnl": pnl if agree else round(-abs(pnl) - 0.9, 2),
            },
        })
        if len(out) >= limit:
            break
    return out


def rejects(limit: int) -> list[dict]:
    now = time.time()
    reasons = ["sub_edge", "avoid_band", "stale", "near_expiry", "min_age", "poly_volume", "strike_diff", "no_balance"]
    out = []
    for i in range(limit):
        r = reasons[i % len(reasons)]
        out.append({
            "ts": round(now - i * 53),
            "coin": ["btc", "eth", "sol"][i % 3],
            "reason": r,
            "detail": {
                "sub_edge": "edge 3.1¢ < 5.0¢ required",
                "avoid_band": "kalshi yes 0.502 in [0.49,0.51]",
                "stale": "poly quote 4.2s old > 3s",
                "near_expiry": "28s to close < 40s",
                "min_age": "window age 31s < 40s",
                "poly_volume": "$210 < $500 floor",
                "strike_diff": "start gap $44 > $30",
                "no_balance": "kalshi $2.10 short for 4×0.58",
            }[r],
        })
    return out


def window_meta(coin: str) -> dict:
    now = time.time()
    strike = 64000 + 1500 * math.sin(_seed(coin) * 6)
    poly_start = strike - 18 + 30 * math.sin(now / 4000)
    return {
        "coin": coin,
        "window_id": window_id(coin, now),
        "open_ts": round(window_open(now)),
        "close_ts": round(window_open(now) + WINDOW),
        "secs_to_close": round(secs_to_close(now)),
        "poly_start": round(poly_start, 1),
        "poly_start_src": "Pyth",
        "kalshi_strike": round(strike, 1),
        "start_gap": round(abs(strike - poly_start), 1),
        "box": {"py": 4, "pn": 0, "ky": 0, "kn": 4},
    }


def prices(coin: str) -> list[dict]:
    now = time.time()
    open_ts = window_open(now)
    out = []
    t = open_ts
    while t <= now:
        stc = open_ts + WINDOW - t
        out.append({
            "ts": round(t),
            "secs_to_close": round(stc),
            "poly_yes": round(_yes(coin, "poly", t), 3),
            "kalshi_yes": round(_yes(coin, "kalshi", t), 3),
        })
        t += 5
    return out


def gap(coin: str) -> list[dict]:
    now = time.time()
    open_ts = window_open(now)
    m = window_meta(coin)
    out = []
    t = open_ts
    while t <= now:
        stc = open_ts + WINDOW - t
        live = m["poly_start"] + 90 * math.sin((t - open_ts) / 200 + _seed(coin) * 6)
        out.append({
            "ts": round(t),
            "secs_to_close": round(stc),
            "poly_start": m["poly_start"],
            "kalshi_strike": m["kalshi_strike"],
            "live_btc": round(live, 1),
        })
        t += 5
    return out
