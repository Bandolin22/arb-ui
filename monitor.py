"""
BTC 15-minute market monitor — PolyMarket & Kalshi
Usage: python monitor.py
"""

import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from rich import box
from rich.console import Console
from rich.live import Live
from rich.table import Table

ET = ZoneInfo("America/New_York")

# ---------------------------------------------------------------------------
# Clock synchronisation
# ---------------------------------------------------------------------------
# The local system clock may drift from real UTC. We measure the offset once
# at startup by reading the server Date header, then apply it everywhere we
# compute "time remaining" so the countdown matches the actual market expiry.

_clock_offset_secs: float = 0.0  # local_utc + offset = real_utc


def _sync_clock() -> None:
    """Set _clock_offset_secs by comparing the server Date header to local time."""
    global _clock_offset_secs
    try:
        import requests as _req
        from email.utils import parsedate_to_datetime
        r = _req.get(
            "https://api.elections.kalshi.com/trade-api/v2/markets",
            params={"limit": 1},
            timeout=5,
        )
        server_date = r.headers.get("Date", "")
        if server_date:
            server_utc = parsedate_to_datetime(server_date).astimezone(timezone.utc)
            local_utc  = datetime.now(timezone.utc)
            _clock_offset_secs = (server_utc - local_utc).total_seconds()
            console.print(
                f"Clock sync: local is [bold]{_clock_offset_secs:+.1f}s[/bold] "
                f"vs server — applying correction."
            )
    except Exception:
        pass


def _now_utc() -> datetime:
    """Return the current UTC time corrected for local clock drift."""
    return datetime.now(timezone.utc) + __import__("datetime").timedelta(
        seconds=_clock_offset_secs
    )

import polymarket_client as poly
import kalshi_client as kalshi_mod

load_dotenv()

console = Console()
REFRESH_INTERVAL = int(os.getenv("REFRESH_INTERVAL", "1"))
MARKET_LIMIT     = int(os.getenv("MARKET_LIMIT", "5"))


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _pct(value: Optional[float], *, bold: bool = False) -> str:
    """Format a 0-1 probability as a percentage string with colour."""
    if value is None:
        return "[dim]-[/dim]"
    pct = value * 100
    if pct >= 60:
        colour = "green"
    elif pct <= 40:
        colour = "red"
    else:
        colour = "yellow"
    tag = f"[bold {colour}]" if bold else f"[{colour}]"
    end = f"[/bold {colour}]" if bold else f"[/{colour}]"
    return f"{tag}{pct:.1f}%{end}"


def _spread_str(bid: Optional[float], ask: Optional[float]) -> str:
    if bid is None or ask is None:
        return "[dim]-[/dim]"
    s = (ask - bid) * 100
    colour = "green" if s <= 2 else "yellow" if s <= 5 else "red"
    return f"[{colour}]{s:.1f}¢[/{colour}]"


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
    """Countdown to expiry + ET clock time, e.g. '12m 34s (10:45 PM)'."""
    if not date_str:
        return "[dim]-[/dim]"
    try:
        dt   = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        secs = int((dt - _now_utc()).total_seconds())
        et   = dt.astimezone(ET).strftime("%-I:%M %p")   # e.g. "10:45 PM"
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


def _url_text(url: str, label: str = "link") -> str:
    """Return a Rich-markup clickable hyperlink."""
    if not url:
        return ""
    return f"[link={url}][dim]{label}[/dim][/link]"


# ---------------------------------------------------------------------------
# Table builder
# ---------------------------------------------------------------------------

def _build_table(
    poly_markets: List[Dict],
    kalshi_markets: List[Dict],
    error: str = "",
) -> Table:
    now = datetime.now(ET).strftime("%I:%M:%S %p ET")
    table = Table(
        title=f" BTC 15-Minute Monitor   {now}   refresh {REFRESH_INTERVAL}s ",
        box=box.ROUNDED,
        header_style="bold cyan",
        title_style="bold white on dark_blue",
        expand=True,
        show_lines=False,
    )

    table.add_column("Platform",   min_width=10, no_wrap=True)
    table.add_column("Market",     min_width=36)
    table.add_column("YES (UP)%",  justify="right", min_width=9)
    table.add_column("NO (DOWN)%", justify="right", min_width=10)
    table.add_column("Bid / Ask",  justify="right", min_width=14)
    table.add_column("Spread",     justify="right", min_width=8)
    table.add_column("Volume",     justify="right", min_width=9)
    table.add_column("Expires In", justify="right", min_width=12)

    # ── PolyMarket rows ───────────────────────────────────────────────────────
    for m in poly_markets:
        yes_p = m.get("yes_price")
        no_p  = m.get("no_price")

        # PolyMarket uses AMM mid-price; no real bid/ask to show
        bid_ask = "[dim]AMM[/dim]"
        spread  = "[dim]-[/dim]"

        url = m.get("url", "")
        url_line = _url_text(url, "polymarket.com ↗") if url else ""

        cell = f"{m.get('question','')[:55]}\n{url_line}" if url_line else m.get("question", "")[:55]

        table.add_row(
            "[blue]PolyMarket[/blue]",
            cell,
            _pct(yes_p, bold=True),
            _pct(no_p),
            bid_ask,
            spread,
            _vol(m.get("volume")),
            _expiry(m.get("end_date", "")),
        )

    if poly_markets and kalshi_markets:
        table.add_section()

    # ── Kalshi rows ───────────────────────────────────────────────────────────
    for m in kalshi_markets:
        yes_p   = m.get("yes_mid")
        no_p    = (1 - yes_p) if yes_p is not None else None
        bid     = m.get("yes_bid")
        ask     = m.get("yes_ask")

        ticker = m.get("ticker", "")
        series = ticker.split("-")[0] if ticker else ""
        kalshi_url = f"https://kalshi.com/markets/{series.lower()}" if series else ""

        title_str = m.get("title", "")[:55]
        url_line  = _url_text(kalshi_url, "kalshi.com ↗") if kalshi_url else ""
        cell = f"{title_str}\n{url_line}" if url_line else title_str

        bid_ask_str = (
            f"[green]{bid*100:.1f}¢[/green] / [red]{ask*100:.1f}¢[/red]"
            if bid is not None and ask is not None
            else "[dim]-[/dim]"
        )

        table.add_row(
            "[magenta]Kalshi[/magenta]",
            cell,
            _pct(yes_p, bold=True),
            _pct(no_p),
            bid_ask_str,
            _spread_str(bid, ask),
            _vol(m.get("volume")),
            _expiry(m.get("close_time", "")),
        )

    if not poly_markets and not kalshi_markets:
        table.add_row(
            "[dim]No live 15m markets found[/dim]",
            "[dim]Check back at the next 15-minute boundary[/dim]",
            "", "", "", "", "", "",
        )

    if error:
        table.caption = f"[red]{error}[/red]"

    return table


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main() -> None:
    console.rule("[bold]BTC 15-Minute Arbitrage Monitor[/bold]")

    kalshi = kalshi_mod.KalshiClient.from_env()
    if kalshi.key_loaded:
        console.print("Kalshi key loaded  [green]OK[/green]")
    else:
        console.print("[dim]Kalshi key not configured — market data fetched publicly[/dim]")

    _sync_clock()
    console.print(f"Refresh: [bold]{REFRESH_INTERVAL}s[/bold]   Markets per platform: [bold]{MARKET_LIMIT}[/bold]")
    console.print("Press [bold]Ctrl+C[/bold] to stop.\n")

    # Market metadata (slugs, tickers, expiry) — only changes at each 15m window.
    # Re-discover every 60 s so a new window is picked up quickly after rollover.
    poly_markets:   List[Dict] = []
    kalshi_markets: List[Dict] = []
    discovery_tick = 0
    DISCOVERY_EVERY = 60

    error = ""

    with Live(console=console, refresh_per_second=4, transient=False) as live:
        while True:
            try:
                error = ""

                # ── Discovery (metadata) ──────────────────────────────────────
                if discovery_tick <= 0:
                    new_poly   = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    new_kalshi = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    if new_poly:
                        poly_markets = new_poly
                    if new_kalshi:
                        kalshi_markets = new_kalshi
                    discovery_tick = DISCOVERY_EVERY

                # ── Price refresh (every tick, no HTTP cache) ─────────────────
                for m in poly_markets:
                    poly.refresh_clob_prices(m)

                kalshi.refresh_prices(kalshi_markets)

                live.update(_build_table(poly_markets, kalshi_markets, error))

            except KeyboardInterrupt:
                break
            except Exception as exc:
                error = str(exc)
                live.update(_build_table(poly_markets, kalshi_markets, error))

            time.sleep(REFRESH_INTERVAL)
            discovery_tick -= REFRESH_INTERVAL

    console.print("\n[bold]Monitor stopped.[/bold]")


if __name__ == "__main__":
    main()
