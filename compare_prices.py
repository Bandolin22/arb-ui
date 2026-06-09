#!/usr/bin/env python3
"""
compare_prices.py — live BTC price from every candidate source, side by side.

Purpose: decide which FREE source best matches the price Polymarket shows in its
UI (Poly settles on Chainlink Data Streams, which isn't freely accessible — so we
need the closest free proxy for the disagreement gate's "Poly start price").

Run it, open the Polymarket BTC market in your browser, and watch which column
tracks Poly's number most closely:

    python compare_prices.py            # loop every 5s
    python compare_prices.py 2          # loop every 2s
    python compare_prices.py once       # print one row and exit

Columns:
  Binance / Coinbase / Kraken  — real-time spot (one exchange each)
  MEDIAN                       — median of the three (≈ Chainlink's multi-source style)
  Chainlink(feed)              — on-chain Data FEED via CHAINLINK_RPC (STALE: only
                                 updates on a ~0.5% move/heartbeat — shown to prove
                                 why it diverges from Poly's real-time Stream)
  spread                       — max−min across the exchanges (the proxy uncertainty)
"""

import os
import sys
import time
import statistics as st
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()
_s = requests.Session()
_s.headers.update({"User-Agent": "cmp/1.0", "Accept": "application/json"})


def binance():
    try:
        return float(_s.get("https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", timeout=8).json()["price"])
    except Exception:
        return None


def coinbase():
    try:
        return float(_s.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout=8).json()["price"])
    except Exception:
        return None


def kraken():
    try:
        return float(_s.get("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", timeout=8).json()["result"]["XXBTZUSD"]["c"][0])
    except Exception:
        return None


def chainlink_feed():
    """On-chain Chainlink BTC/USD via CHAINLINK_RPC (Eth mainnet or Polygon).
    This is the deviation-gated FEED (stale) — NOT Poly's Data Stream."""
    rpc = (os.getenv("CHAINLINK_RPC") or os.getenv("POLYGON_RPC") or "").strip()
    if not rpc:
        return None
    # chainId → BTC/USD aggregator
    try:
        cid = int((_s.post(rpc, timeout=6, json={"jsonrpc": "2.0", "id": 1,
                   "method": "eth_chainId", "params": []}).json() or {}).get("result"), 16)
    except Exception:
        return None
    agg = {1: "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c",
           137: "0xc907E116054Ad103354f2D350FD2514433D57F6f"}.get(cid)
    if not agg:
        return None
    try:
        res = (_s.post(rpc, timeout=6, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
               "params": [{"to": agg, "data": "0xfeaf968c"}, "latest"]}).json() or {}).get("result")
        if not res or res == "0x":
            return None
        h = res[2:]
        ans = int(h[64:128], 16)
        if ans >= 2 ** 255:
            ans -= 2 ** 256
        updated = int(h[192:256], 16)
        age = int(time.time()) - updated
        return ans / 1e8, age
    except Exception:
        return None


def _fmt(v):
    return f"${v:,.2f}" if v is not None else "    n/a   "


def row():
    bn, cb, kr = binance(), coinbase(), kraken()
    vals = [x for x in (bn, cb, kr) if x]
    med = st.median(vals) if vals else None
    spread = (max(vals) - min(vals)) if len(vals) >= 2 else None
    cl = chainlink_feed()
    now = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")

    line = (f"[{now}]  Binance {_fmt(bn)}   Coinbase {_fmt(cb)}   Kraken {_fmt(kr)}"
            f"   |  MEDIAN {_fmt(med)}   spread {('$%.2f' % spread) if spread else 'n/a'}")
    if cl:
        line += f"   |  Chainlink(feed) ${cl[0]:,.2f} (age {cl[1]}s = {'STALE' if cl[1] > 60 else 'fresh'})"
    print(line)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "5"
    print("Compare each column to Polymarket's BTC price in the browser. "
          "Ctrl-C to stop.\n")
    if arg == "once":
        row()
        return
    interval = float(arg) if arg.replace(".", "", 1).isdigit() else 5.0
    try:
        while True:
            row()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
