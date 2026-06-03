"""
BTC 15-minute market monitor — PolyMarket & Kalshi
Usage: python monitor.py
"""

import os
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests as _req
from dotenv import load_dotenv
from rich import box
from rich.console import Console
from rich.live import Live
from rich.table import Table

import btc_price
import kalshi_client as kalshi_mod
import polymarket_client as poly

load_dotenv()

console       = Console()
ET            = ZoneInfo("America/New_York")
REFRESH_INTERVAL = int(os.getenv("REFRESH_INTERVAL", "1"))
MARKET_LIMIT     = int(os.getenv("MARKET_LIMIT", "5"))

# ---------------------------------------------------------------------------
# Clock sync  (re-run every CLOCK_SYNC_EVERY seconds)
# ---------------------------------------------------------------------------
_clock_offset_secs: float = 0.0
CLOCK_SYNC_EVERY = 300   # re-sync every 5 minutes


def _sync_clock() -> None:
    """Measure local-clock drift vs Kalshi server Date header and cache offset."""
    global _clock_offset_secs
    try:
        r = _req.get(
            "https://api.elections.kalshi.com/trade-api/v2/markets",
            params={"limit": 1}, timeout=5,
        )
        server_date = r.headers.get("Date", "")
        if server_date:
            server_utc = parsedate_to_datetime(server_date).astimezone(timezone.utc)
            local_utc  = datetime.now(timezone.utc)
            _clock_offset_secs = (server_utc - local_utc).total_seconds()
    except Exception:
        pass


def _now_utc() -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=_clock_offset_secs)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _pct(value: Optional[float], *, bold: bool = False) -> str:
    if value is None:
        return "[dim]-[/dim]"
    pct = value * 100
    colour = "green" if pct >= 60 else "red" if pct <= 40 else "yellow"
    tag = f"[bold {colour}]" if bold else f"[{colour}]"
    end = f"[/bold {colour}]" if bold else f"[/{colour}]"
    return f"{tag}{pct:.1f}%{end}"


def _spread_str(bid: Optional[float], ask: Optional[float]) -> str:
    if bid is None or ask is None:
        return "[dim]-[/dim]"
    s = (ask - bid) * 100
    colour = "green" if s <= 2 else "yellow" if s <= 5 else "red"
    return f"[{colour}]{s:.1f}¢[/{colour}]"


def _usd(value: Optional[float], decimals: int = 0) -> str:
    if value is None:
        return "[dim]-[/dim]"
    fmt = f"${value:,.{decimals}f}"
    return fmt


def _vol(value) -> str:
    if value is None:
        return "[dim]-[/dim]"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if v >= 1_000_000:
        return f"${v/1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:.0f}"


def _expiry(date_str: str) -> str:
    if not date_str:
        return "[dim]-[/dim]"
    try:
        dt   = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        secs = int((dt - _now_utc()).total_seconds())
        et   = dt.astimezone(ET).strftime("%-I:%M %p")
        if secs < 0:
            return f"[dim]expired ({et} ET)[/dim]"
        if secs < 3600:
            m, s   = divmod(secs, 60)
            colour = "red" if secs < 120 else "yellow" if secs < 300 else "white"
            return f"[{colour}]{m:02d}m {s:02d}s[/{colour}] [dim]({et} ET)[/dim]"
        h, rem = divmod(secs, 3600)
        return f"{h}h {rem//60:02d}m [dim]({et} ET)[/dim]"
    except Exception:
        return date_str[:16]


def _url_text(url: str, label: str) -> str:
    if not url:
        return ""
    return f"[link={url}][dim]{label}[/dim][/link]"


# ---------------------------------------------------------------------------
# Table builder
# ---------------------------------------------------------------------------

def _build_table(
    poly_markets:   List[Dict],
    kalshi_markets: List[Dict],
    btc_start:      Optional[float],
    error:          str = "",
) -> Table:
    now    = datetime.now(ET).strftime("%I:%M:%S %p ET")
    btc_now = btc_price.get()

    table = Table(
        title=f" BTC 15-Minute Monitor   {now}   refresh {REFRESH_INTERVAL}s ",
        box=box.ROUNDED,
        header_style="bold cyan",
        title_style="bold white on dark_blue",
        expand=True,
        show_lines=False,
    )

    table.add_column("Platform",   min_width=10, no_wrap=True)
    table.add_column("Market",     min_width=34)
    table.add_column("YES (UP)%",  justify="right", min_width=9)
    table.add_column("NO (DOWN)%", justify="right", min_width=10)
    table.add_column("Bid / Ask",  justify="right", min_width=14)
    table.add_column("Spread",     justify="right", min_width=7)
    table.add_column("BTC Start",  justify="right", min_width=12)
    table.add_column("BTC Now",    justify="right", min_width=12)
    table.add_column("Volume",     justify="right", min_width=8)
    table.add_column("Expires In", min_width=20)

    # ── PolyMarket ────────────────────────────────────────────────────────────
    for m in poly_markets:
        yes_p = m.get("yes_price")
        no_p  = m.get("no_price")
        url   = m.get("url", "")
        cell  = f"{m.get('question','')[:50]}\n{_url_text(url, 'polymarket.com ↗')}" if url else m.get("question", "")[:50]

        table.add_row(
            "[blue]PolyMarket[/blue]",
            cell,
            _pct(yes_p, bold=True),
            _pct(no_p),
            "[dim]AMM[/dim]",
            "[dim]-[/dim]",
            _usd(btc_start, 2),
            _usd(btc_now, 2),
            _vol(m.get("volume")),
            _expiry(m.get("end_date", "")),
        )

    if poly_markets and kalshi_markets:
        table.add_section()

    # ── Kalshi ────────────────────────────────────────────────────────────────
    for m in kalshi_markets:
        yes_p  = m.get("yes_mid")
        no_p   = (1 - yes_p) if yes_p is not None else None
        bid    = m.get("yes_bid")
        ask    = m.get("yes_ask")
        ticker = m.get("ticker", "")
        series = ticker.split("-")[0].lower() if ticker else ""
        url    = f"https://kalshi.com/markets/{series}" if series else ""
        title  = m.get("title", "")[:50]
        cell   = f"{title}\n{_url_text(url, 'kalshi.com ↗')}" if url else title

        bid_ask_str = (
            f"[green]{bid*100:.1f}¢[/green] / [red]{ask*100:.1f}¢[/red]"
            if bid is not None and ask is not None else "[dim]-[/dim]"
        )

        table.add_row(
            "[magenta]Kalshi[/magenta]",
            cell,
            _pct(yes_p, bold=True),
            _pct(no_p),
            bid_ask_str,
            _spread_str(bid, ask),
            _usd(m.get("floor_strike"), 2),
            _usd(btc_now, 2),
            _vol(m.get("volume")),
            _expiry(m.get("close_time", "")),
        )

    if not poly_markets and not kalshi_markets:
        table.add_row(
            "[dim]No live 15m markets[/dim]",
            "[dim]Waiting for next 15-minute boundary[/dim]",
            "", "", "", "", "", "", "", "",
        )

    if error:
        table.caption = f"[red]{error}[/red]"

    return table


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    console.rule("[bold]BTC 15-Minute Arbitrage Monitor[/bold]")

    # Clock sync (runs every CLOCK_SYNC_EVERY seconds in the loop too)
    console.print("Syncing clock...", end=" ")
    _sync_clock()
    offset_str = f"{_clock_offset_secs:+.1f}s" if _clock_offset_secs else "0.0s"
    console.print(f"[green]OK[/green]  (local offset vs server: {offset_str})")

    kalshi = kalshi_mod.KalshiClient.from_env()
    if kalshi.key_loaded:
        console.print("Kalshi key [green]OK[/green]")
    else:
        console.print("[dim]Kalshi key not set — public data only[/dim]")

    # Initial BTC price
    btc_price.refresh()

    # Market discovery
    console.print("Fetching markets...", end=" ")
    poly_markets   = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
    kalshi_markets = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)
    console.print(f"[green]OK[/green]  (PolyMarket: {len(poly_markets)}, Kalshi: {len(kalshi_markets)})")

    # BTC start price = Kalshi floor_strike (BRTI at window open)
    btc_start: Optional[float] = next(
        (m.get("floor_strike") for m in kalshi_markets if m.get("floor_strike")), None
    )

    # Start WebSocket feeds
    poly_feed   = poly.PolyMarketFeed(poly_markets)
    kalshi_feed = kalshi.make_feed(kalshi_markets)

    poly_feed.start()
    console.print(f"PolyMarket WebSocket [green]started[/green]")

    if kalshi_feed:
        kalshi_feed.start()
        console.print(f"Kalshi     WebSocket [green]started[/green]")
    else:
        console.print(f"Kalshi     WebSocket [yellow]skipped[/yellow] (no key — using REST)")

    console.print(f"Refresh: [bold]{REFRESH_INTERVAL}s[/bold]   Press [bold]Ctrl+C[/bold] to stop.\n")

    discovery_tick  = 0
    clock_sync_tick = 0
    DISCOVERY_EVERY = 60

    error = ""

    with Live(console=console, refresh_per_second=4, transient=False) as live:
        while True:
            try:
                error = ""

                # Periodic clock re-sync (handles server time changes)
                if clock_sync_tick <= 0:
                    _sync_clock()
                    clock_sync_tick = CLOCK_SYNC_EVERY

                # Re-discover markets when window rolls over
                if discovery_tick <= 0:
                    new_poly = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    if new_poly:
                        if [m["id"] for m in new_poly] != [m["id"] for m in poly_markets]:
                            poly_markets = new_poly
                            feed.update_markets(poly_markets)

                    new_kalshi = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    if new_kalshi:
                        kalshi_markets = new_kalshi
                        btc_start = next(
                            (m.get("floor_strike") for m in kalshi_markets if m.get("floor_strike")), btc_start
                        )
                        if kalshi_feed:
                            kalshi_feed.update_markets(kalshi_markets)

                    discovery_tick = DISCOVERY_EVERY

                # Kalshi: WebSocket feed updates prices automatically;
                # fall back to REST polling only if feed unavailable
                if not kalshi_feed:
                    kalshi.refresh_prices(kalshi_markets)

                # BTC spot price: refresh every tick
                btc_price.refresh()

                live.update(_build_table(poly_markets, kalshi_markets, btc_start, error))

            except KeyboardInterrupt:
                break
            except Exception as exc:
                error = str(exc)
                live.update(_build_table(poly_markets, kalshi_markets, btc_start, error))

            time.sleep(REFRESH_INTERVAL)
            discovery_tick  -= REFRESH_INTERVAL
            clock_sync_tick -= REFRESH_INTERVAL

    poly_feed.stop()
    if kalshi_feed:
        kalshi_feed.stop()
    console.print("\n[bold]Monitor stopped.[/bold]")


if __name__ == "__main__":
    main()
