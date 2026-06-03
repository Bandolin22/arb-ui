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
from rich.text import Text

ET = ZoneInfo("America/New_York")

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
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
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

        name_line = Text(m.get("question", "")[:55], no_wrap=False)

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

    console.print(f"Refresh: [bold]{REFRESH_INTERVAL}s[/bold]   Markets per platform: [bold]{MARKET_LIMIT}[/bold]")
    console.print("Press [bold]Ctrl+C[/bold] to stop.\n")

    # Cache the market list — refresh every ~30s to avoid hammering Gamma
    poly_markets: List[Dict] = []
    kalshi_markets: List[Dict] = []
    discovery_tick = 0
    DISCOVERY_EVERY = 30  # seconds between market list refreshes

    error = ""

    with Live(console=console, refresh_per_second=2, transient=False) as live:
        while True:
            try:
                error = ""

                # Refresh market list every DISCOVERY_EVERY seconds
                if discovery_tick <= 0:
                    poly_markets   = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    kalshi_markets = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    discovery_tick = DISCOVERY_EVERY

                # Refresh prices every tick (real-time CLOB prices)
                for m in poly_markets:
                    poly.refresh_clob_prices(m)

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
