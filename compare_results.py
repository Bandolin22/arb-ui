"""
compare_results.py — historical outcome agreement between PolyMarket & Kalshi.

For each coin it pulls the RESOLVED 15-minute "up/down" markets from both
platforms over the last 7 days and checks, window by window, whether the two
platforms settled the SAME way (both UP or both DOWN).

This is the core arbitrage-feasibility metric: a hedged Poly+Kalshi pair only
pays off cleanly when the two windows resolve together. The ~32s window offset
and the different settlement oracles (Chainlink vs CF Benchmarks BRTI) can make
them disagree — this tool quantifies how often, per coin, over 1 / 3 / 7 days.

Usage:
    python compare_results.py
    python compare_results.py --coins btc,eth,sol --periods 1,3,7

Outcome encoding: "up" = YES/Up resolved, "down" = NO/Down resolved.
Both platforms' market data is public — no auth needed.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

import requests
from dotenv import load_dotenv
from rich.console import Console
from rich import box
from rich.table import Table

load_dotenv()
console = Console()

GAMMA  = "https://gamma-api.polymarket.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
WINDOW = 900   # 15 minutes in seconds

_session = requests.Session()
_session.headers.update({"User-Agent": "arb-compare/1.0", "Accept": "application/json"})


# ---------------------------------------------------------------------------
# Kalshi: settled 15m markets in a time range  →  {window_end_ts: "up"/"down"}
# ---------------------------------------------------------------------------

def fetch_kalshi(coin: str, since_ts: int, now_ts: int) -> Dict[int, dict]:
    """Return {window_end_ts: {"outcome": "up"/"down", "ticker": ...}}."""
    series = f"KX{coin.upper()}15M"
    out: Dict[int, dict] = {}
    cursor = ""
    for _ in range(20):  # safety cap on pages
        params = {"series_ticker": series, "min_close_ts": since_ts,
                  "max_close_ts": now_ts, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        try:
            r = _session.get(f"{KALSHI}/markets", params=params, timeout=15)
            r.raise_for_status()
            data = r.json()
        except Exception:
            break
        for m in data.get("markets", []):
            result = (m.get("result") or "").lower()
            if result not in ("yes", "no"):
                continue
            end_ts = _iso_ts(m.get("close_time", ""))
            if end_ts:
                out[end_ts] = {"outcome": "up" if result == "yes" else "down",
                               "ticker": m.get("ticker", "")}
        cursor = data.get("cursor") or ""
        if not cursor:
            break
    return out


# ---------------------------------------------------------------------------
# PolyMarket: resolved market by deterministic slug  →  outcome
# ---------------------------------------------------------------------------

def _poly_outcome(coin: str, end_ts: int) -> Optional[str]:
    """Resolved outcome for the window ending at end_ts, or None."""
    start_ts = end_ts - WINDOW
    slug = f"{coin}-updown-15m-{start_ts}"
    try:
        r = _session.get(f"{GAMMA}/events", params={"slug": slug}, timeout=10)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return None
    if not data:
        return None
    markets = data[0].get("markets") or []
    if not markets:
        return None
    m = markets[0]
    if not m.get("closed"):
        return None
    prices = m.get("outcomePrices")
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except (json.JSONDecodeError, ValueError):
            return None
    if not prices:
        return None
    try:
        up = float(prices[0])   # index 0 = "Up"
    except (ValueError, TypeError):
        return None
    if up >= 0.99:
        return "up"
    if up <= 0.01:
        return "down"
    return None


def fetch_poly(coin: str, end_tss: List[int]) -> Dict[int, str]:
    out: Dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = pool.map(lambda t: (t, _poly_outcome(coin, t)), end_tss)
    for end_ts, outcome in results:
        if outcome:
            out[end_ts] = outcome
    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_ts(s: str) -> Optional[int]:
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _poly_url(coin: str, end_ts: int) -> str:
    return f"https://polymarket.com/event/{coin}-updown-15m-{end_ts - WINDOW}"


def _kalshi_url(coin: str) -> str:
    return f"https://kalshi.com/markets/kx{coin}15m"


DISAGREE_PATH = "disagreements.txt"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="PolyMarket vs Kalshi 15m outcome agreement")
    ap.add_argument("--coins", default=os.getenv("ARB_COINS", "btc,eth,xrp,sol,doge,bnb,hype"),
                    help="comma-separated coins")
    ap.add_argument("--periods", default="1,3,7", help="comma-separated lookback days")
    args = ap.parse_args()

    coins   = [c.strip().lower() for c in args.coins.split(",") if c.strip()]
    periods = sorted(int(p) for p in args.periods.split(",") if p.strip())
    max_days = max(periods)
    now_ts  = int(time.time())
    since   = now_ts - max_days * 86400

    table = Table(
        title=f" PolyMarket vs Kalshi — 15m outcome agreement  (as of "
              f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}) ",
        box=box.ROUNDED, header_style="bold cyan",
        title_style="bold white on dark_blue", expand=True,
    )
    table.add_column("Coin", no_wrap=True)
    for d in periods:
        table.add_column(f"{d}d windows", justify="right")
        table.add_column(f"{d}d agree%", justify="right")
        table.add_column(f"{d}d disagree", justify="right")

    overall = {d: [0, 0] for d in periods}   # day -> [matched, agreed]
    disagreements: List[dict] = []            # all mismatched windows (full range)

    for coin in coins:
        console.print(f"[dim]Fetching {coin.upper()} … (Kalshi range + Poly per-window)[/dim]")
        kal = fetch_kalshi(coin, since, now_ts)
        poly = fetch_poly(coin, list(kal.keys()))

        row = [coin.upper()]
        for d in periods:
            cutoff = now_ts - d * 86400
            shared = [t for t in kal if t >= cutoff and t in poly]
            agreed = sum(1 for t in shared if kal[t]["outcome"] == poly[t])
            n = len(shared)
            dis = n - agreed
            pct = (100.0 * agreed / n) if n else 0.0
            colour = "green" if pct >= 98 else "yellow" if pct >= 90 else "red"
            row += [str(n),
                    f"[{colour}]{pct:.1f}%[/{colour}]" if n else "[dim]-[/dim]",
                    f"[red]{dis}[/red]" if dis else "0"]
            overall[d][0] += n
            overall[d][1] += agreed
        table.add_row(*row)

        # Collect every disagreement over the full range (for the .txt file).
        for t in kal:
            if t in poly and kal[t]["outcome"] != poly[t]:
                disagreements.append({
                    "coin": coin, "end_ts": t,
                    "poly": poly[t], "kalshi": kal[t]["outcome"],
                    "ticker": kal[t]["ticker"],
                })

    # Totals row
    total_row = ["[bold]ALL[/bold]"]
    for d in periods:
        n, agreed = overall[d]
        pct = (100.0 * agreed / n) if n else 0.0
        colour = "green" if pct >= 98 else "yellow" if pct >= 90 else "red"
        total_row += [f"[bold]{n}[/bold]",
                      f"[bold {colour}]{pct:.1f}%[/bold {colour}]" if n else "[dim]-[/dim]",
                      f"[bold red]{n-agreed}[/bold red]" if (n-agreed) else "[bold]0[/bold]"]
    table.add_section()
    table.add_row(*total_row)

    console.print(table)
    console.print(
        "[dim]agree% = windows where BOTH platforms resolved the same direction. "
        "Lower % = more settlement disagreement = higher residual risk for the hedge.[/dim]"
    )

    # ── Write disagreement URLs to a .txt file ────────────────────────────────
    disagreements.sort(key=lambda d: d["end_ts"], reverse=True)   # newest first
    gen = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"PolyMarket vs Kalshi — outcome DISAGREEMENTS over last {max_days} day(s)",
        f"Generated {gen}   |   coins: {', '.join(c.upper() for c in coins)}",
        f"Total disagreements: {len(disagreements)}",
        "",
    ]
    for d in disagreements:
        when = datetime.fromtimestamp(d["end_ts"], ET).strftime("%Y-%m-%d %I:%M %p ET")
        lines.append(
            f"[{when}] {d['coin'].upper()}  "
            f"Poly={d['poly'].upper()}  Kalshi={d['kalshi'].upper()}"
        )
        lines.append(f"  Poly:   {_poly_url(d['coin'], d['end_ts'])}")
        lines.append(f"  Kalshi: {_kalshi_url(d['coin'])}   (ticker {d['ticker']})")
        lines.append("")

    try:
        with open(DISAGREE_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        console.print(f"[cyan]Saved {len(disagreements)} disagreement URL pairs → {DISAGREE_PATH}[/cyan]")
    except OSError as e:
        console.print(f"[red]Could not write {DISAGREE_PATH}: {e}[/red]")


if __name__ == "__main__":
    main()
