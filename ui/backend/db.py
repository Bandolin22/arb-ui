"""SQLite layer for the UI sidecar. Creates the schema (matching UI_DESIGN.md §4)
and seeds the config table from config_schema.SCHEMA on first run.

Connections are **thread-local**: FastAPI runs sync endpoints in a threadpool, and a
single sqlite3 connection is NOT safe to use from multiple threads at once (it
segfaults inside libsqlite3). Each thread gets its own connection via conn()."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Dict

from config_schema import SCHEMA

DB_PATH = os.environ.get("ARB_UI_DB", os.path.join(os.path.dirname(__file__), "arb.db"))

_local = threading.local()

DDL = """
CREATE TABLE IF NOT EXISTS bot_runs (
  id INTEGER PRIMARY KEY, started_at REAL NOT NULL, stopped_at REAL,
  mode TEXT NOT NULL, coins TEXT NOT NULL, config_json TEXT NOT NULL, stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS bot_heartbeat (
  ts REAL PRIMARY KEY, run_id INTEGER, poly_up INTEGER, kalshi_up INTEGER,
  poly_age_s REAL, kalshi_age_s REAL, active_coins TEXT, paused INTEGER,
  day_pnl REAL, day_halted INTEGER
);
CREATE TABLE IF NOT EXISTS balances (
  ts REAL NOT NULL, platform TEXT NOT NULL, usdc REAL, source TEXT,
  PRIMARY KEY (ts, platform)
);
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY, trade_id TEXT, run_id INTEGER, ts REAL NOT NULL,
  coin TEXT NOT NULL, kind TEXT NOT NULL, direction TEXT, qty INTEGER,
  edge REAL, cost REAL,
  poly_side TEXT, poly_token TEXT, poly_quote REAL, poly_sent REAL,
  poly_fill REAL, poly_status TEXT, poly_filled INTEGER,
  kalshi_side TEXT, kalshi_ticker TEXT, kalshi_quote REAL, kalshi_sent REAL,
  kalshi_fill REAL, kalshi_status TEXT, kalshi_filled INTEGER,
  note TEXT, raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts);
CREATE INDEX IF NOT EXISTS idx_trades_tid ON trades(trade_id);
CREATE TABLE IF NOT EXISTS settlements (
  id INTEGER PRIMARY KEY, trade_id TEXT, settled_at REAL NOT NULL, coin TEXT,
  poly_outcome TEXT, kalshi_outcome TEXT, agree INTEGER, cost REAL, payout REAL, pnl REAL
);
CREATE TABLE IF NOT EXISTS settlement_pending (
  trade_id TEXT PRIMARY KEY, rec_json TEXT NOT NULL, settle_after REAL
);
CREATE TABLE IF NOT EXISTS rejects (
  ts REAL NOT NULL, run_id INTEGER, coin TEXT, reason TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_rejects_ts ON rejects(ts);
CREATE TABLE IF NOT EXISTS price_samples (
  ts REAL NOT NULL, coin TEXT NOT NULL, window_id TEXT NOT NULL,
  poly_yes REAL, poly_no REAL, kalshi_yes REAL, kalshi_no REAL, secs_to_close REAL,
  PRIMARY KEY (ts, coin)
);
CREATE TABLE IF NOT EXISTS gap_samples (
  ts REAL NOT NULL, coin TEXT NOT NULL, window_id TEXT NOT NULL,
  poly_start REAL, poly_start_src TEXT, kalshi_strike REAL, start_gap REAL, live_btc REAL,
  PRIMARY KEY (ts, coin)
);
CREATE TABLE IF NOT EXISTS box_state (
  coin TEXT NOT NULL, window_id TEXT NOT NULL,
  py_kn INTEGER, pn_ky INTEGER, updated_at REAL,
  PRIMARY KEY (coin, window_id)
);
CREATE TABLE IF NOT EXISTS config (
  key TEXT PRIMARY KEY, value TEXT, is_secret INTEGER DEFAULT 0, updated_at REAL
);
CREATE TABLE IF NOT EXISTS app_events (
  ts REAL NOT NULL, level TEXT, source TEXT, message TEXT
);
"""


def _new_conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def conn() -> sqlite3.Connection:
    """The current thread's connection (created on first use)."""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _new_conn()
        _local.conn = c
    return c


def init() -> None:
    """Create schema + seed config on the calling thread's connection,
    auto-recovering from a corrupted database file."""
    c = conn()
    try:
        c.execute("PRAGMA quick_check").fetchone()
    except sqlite3.DatabaseError:
        try:
            c.close()
        except Exception:
            pass
        _local.conn = None
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB_PATH + suffix)
            except OSError:
                pass
        c = conn()
        c.executescript(DDL)
        _seed(c)
        log_event("warn", "db", "recovered from a corrupted database (recreated)")
        return
    c.executescript(DDL)
    _seed(c)


def _seed(c: sqlite3.Connection) -> None:
    existing = {r["key"] for r in c.execute("SELECT key FROM config")}
    now = time.time()
    for f in SCHEMA:
        if f["key"] not in existing:
            c.execute(
                "INSERT INTO config(key, value, is_secret, updated_at) VALUES (?,?,?,?)",
                (f["key"], f["value"], 1 if f["is_secret"] else 0, now),
            )
    c.commit()


def get_config() -> Dict[str, str]:
    return {r["key"]: r["value"] for r in conn().execute("SELECT key, value FROM config")}


def set_config(changes: Dict[str, str]) -> None:
    c = conn()
    now = time.time()
    for k, v in changes.items():
        c.execute(
            "INSERT INTO config(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (k, v, now),
        )
    c.commit()


def log_event(level: str, source: str, message: str) -> None:
    c = conn()
    c.execute(
        "INSERT INTO app_events(ts, level, source, message) VALUES (?,?,?,?)",
        (time.time(), level, source, message),
    )
    c.commit()
