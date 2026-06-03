"""
BTC 15-minute market monitor — PolyMarket & Kalshi
Usage: python monitor.py
"""

import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests as _req
from dotenv import load_dotenv
from rich import box
from rich.console import Console
from rich.console import Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

import clock
import kalshi_client as kalshi_mod
import polymarket_client as poly
from divergence import DivergenceTracker

load_dotenv()

console      = Console()
ET           = ZoneInfo("America/New_York")
MARKET_LIMIT = int(os.getenv("MARKET_LIMIT", "5"))

# ---------------------------------------------------------------------------
# Clock sync  (re-run every CLOCK_SYNC_EVERY seconds)
# ---------------------------------------------------------------------------
CLOCK_SYNC_EVERY = 300   # re-sync every 5 minutes


def _sync_clock() -> None:
    """Measure local-clock drift vs Kalshi server Date header; share via clock module.

    The offset is applied to Kalshi auth timestamps and 15m window math so the
    app keeps working even when the host system clock is wrong.
    """
    try:
        r = _req.get(
            "https://api.elections.kalshi.com/trade-api/v2/markets",
            params={"limit": 1}, timeout=5,
        )
        server_date = r.headers.get("Date", "")
        if server_date:
            server_utc = parsedate_to_datetime(server_date).astimezone(timezone.utc)
            local_utc  = datetime.now(timezone.utc)
            clock.set_offset((server_utc - local_utc).total_seconds())
    except Exception:
        pass


def _now_utc() -> datetime:
    return clock.now_utc()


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
    error:          str = "",
) -> Table:
    now = clock.now_utc().astimezone(ET).strftime("%I:%M:%S %p ET")

    table = Table(
        title=f" BTC 15-Minute Monitor   {now}   WebSocket ",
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
    table.add_column("BTC Ref",    justify="right", min_width=12)
    table.add_column("Volume",     justify="right", min_width=9)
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
            "[dim]-[/dim]",   # PolyMarket API does not expose the reference price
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
            _usd(m.get("floor_strike"), 2),   # Kalshi floor_strike = BRTI at window open
            _vol(m.get("volume")),
            _expiry(m.get("close_time", "")),
        )

    if not poly_markets and not kalshi_markets:
        table.add_row(
            "[dim]No live 15m markets[/dim]",
            "[dim]Waiting for next 15-minute boundary[/dim]",
            "", "", "", "", "", "", "",
        )

    if error:
        table.caption = f"[red]{error}[/red]"

    return table


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _any_expired(markets: List[Dict], time_key: str) -> bool:
    """Return True if every market in the list has passed its expiry time."""
    if not markets:
        return True
    now = _now_utc()
    for m in markets:
        t = m.get(time_key, "")
        if not t:
            continue
        try:
            dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
            if dt >= now:
                return False   # at least one market still live
        except Exception:
            pass
    return True   # all expired (or no valid times)


# ---------------------------------------------------------------------------
# Display builder  (table + divergence alert + log)
# ---------------------------------------------------------------------------

def _build_display(
    poly_markets:   List[Dict],
    kalshi_markets: List[Dict],
    tracker:        "DivergenceTracker",
    error:          str = "",
) -> Group:
    table = _build_table(poly_markets, kalshi_markets, error)
    parts = [table]

    # ── Warmup notice ────────────────────────────────────────────────────────
    if tracker.warming_up:
        parts.append(Panel(
            Text("  Warming up — waiting for WebSocket prices to stabilise before tracking divergences…",
                 style="dim"),
            border_style="dim", padding=(0, 1),
        ))

    # ── Active alert ─────────────────────────────────────────────────────────
    elif tracker.is_active:
        diff  = tracker.current_diff_pct
        elap  = tracker.elapsed_secs
        alert = Text()
        alert.append("  ⚡ DIVERGENCE ACTIVE  ", style="bold black on yellow")
        alert.append(f"  YES gap: {diff:.1f}%   ", style="bold yellow")
        alert.append(f"  {tracker.direction}   ", style="yellow")
        alert.append(f"  elapsed: {elap}s   ", style="yellow")
        alert.append(f"  since: {tracker.start_str}", style="dim yellow")
        parts.append(Panel(alert, border_style="yellow", padding=(0, 1)))

    # ── Recent log ───────────────────────────────────────────────────────────
    if tracker.log_lines:
        log_text = Text()
        for line in tracker.log_lines[:8]:
            style = "bold white" if line.startswith("[OPEN]") else "dim white"
            log_text.append(line + "\n", style=style)
        parts.append(Panel(
            log_text,
            title="[bold]Divergence Log[/bold]",
            border_style="dim",
            padding=(0, 1),
        ))

    return Group(*parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    console.rule("[bold]BTC 15-Minute Arbitrage Monitor[/bold]")

    # Clock sync (runs every CLOCK_SYNC_EVERY seconds in the loop too)
    console.print("Syncing clock...", end=" ")
    _sync_clock()
    console.print(f"[green]OK[/green]  (local offset vs server: {clock.get_offset():+.1f}s)")

    kalshi = kalshi_mod.KalshiClient.from_env()
    if kalshi.key_loaded:
        console.print("Kalshi key [green]OK[/green]")
    else:
        console.print("[dim]Kalshi key not set — public data only[/dim]")

    # Market discovery
    console.print("Fetching markets...", end=" ")
    poly_markets   = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
    kalshi_markets = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)
    console.print(f"[green]OK[/green]  (PolyMarket: {len(poly_markets)}, Kalshi: {len(kalshi_markets)})")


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

    # Divergence tracker — logs gaps ≥4% to arb_log.txt and shows on screen
    tracker = DivergenceTracker(log_path="arb_log.txt", threshold_pct=4.0)
    console.print(f"Divergence threshold: [bold]4.0%[/bold]  →  arb_log.txt")
    console.print("Press [bold]Ctrl+C[/bold] to stop.\n")

    # Tick interval: how fast the display loop runs.
    # WebSocket prices update async in background — display just re-renders memory.
    # 0.1s = 10 fps display.
    TICK             = 0.1
    DISCOVERY_EVERY  = 60
    VOL_EVERY        = 30   # refresh PolyMarket volume from Gamma REST

    # Initial fetch already done above — start timers at max so the loop
    # doesn't immediately re-fetch and overwrite the WebSocket dict references.
    discovery_secs  = float(DISCOVERY_EVERY)
    clock_sync_secs = float(CLOCK_SYNC_EVERY)
    vol_secs        = 0.0   # refresh immediately on first tick

    # True while the current window has expired and we are polling for the
    # next one. Prevents the expiry check from re-triggering a fetch every
    # tick (which would hammer the API until the new window is published).
    rollover_pending = False
    ROLLOVER_RETRY   = 3.0   # seconds between polls while waiting for new window

    error = ""

    with Live(console=console, refresh_per_second=10, transient=False) as live:
        while True:
            try:
                error = ""

                # Clock re-sync (every CLOCK_SYNC_EVERY seconds)
                if clock_sync_secs <= 0:
                    _sync_clock()
                    clock_sync_secs = CLOCK_SYNC_EVERY

                # Detect window expiry. On the first tick after a window closes,
                # trigger an immediate re-discovery. The rollover_pending flag
                # stops this from re-firing every tick while we wait for the new
                # window — the retry cadence below handles that instead.
                if not rollover_pending:
                    if (_any_expired(poly_markets,   "end_date") or
                            _any_expired(kalshi_markets, "close_time")):
                        rollover_pending = True
                        discovery_secs   = 0
                        # Pause divergence tracking until BOTH platforms have
                        # rolled to the new window — comparing a new window's
                        # price against the old window's would be a false signal.
                        tracker.reset_warmup()   # also closes any open divergence

                # Market re-discovery (every 60s normally; immediately on expiry)
                if discovery_secs <= 0:
                    new_poly   = poly.fetch_btc_15m_markets(limit=MARKET_LIMIT)
                    new_kalshi = kalshi.fetch_btc_15m_markets(limit=MARKET_LIMIT)

                    poly_changed = bool(new_poly) and \
                        [m["id"] for m in new_poly] != [m["id"] for m in poly_markets]
                    kalshi_changed = bool(new_kalshi) and \
                        [m["ticker"] for m in new_kalshi] != [m["ticker"] for m in kalshi_markets]

                    if poly_changed:
                        poly_markets = new_poly
                        poly_feed.update_markets(poly_markets)
                    if kalshi_changed:
                        kalshi_markets = new_kalshi
                        if kalshi_feed:
                            kalshi_feed.update_markets(kalshi_markets)

                    if rollover_pending:
                        # We only leave rollover mode once the live window is no
                        # longer expired (i.e. a genuinely new window is loaded).
                        still_expired = (_any_expired(poly_markets,   "end_date") or
                                         _any_expired(kalshi_markets, "close_time"))
                        if not still_expired:
                            rollover_pending = False
                            discovery_secs   = DISCOVERY_EVERY
                            tracker.reset_warmup()   # fresh warmup for new window
                        else:
                            discovery_secs = ROLLOVER_RETRY   # poll again shortly
                    else:
                        discovery_secs = DISCOVERY_EVERY

                # Kalshi REST fallback (only if WebSocket unavailable)
                if not kalshi_feed:
                    kalshi.refresh_prices(kalshi_markets)

                # PolyMarket volume from Gamma REST (every VOL_EVERY seconds)
                if vol_secs <= 0:
                    poly.refresh_volumes(poly_markets)
                    vol_secs = VOL_EVERY

                # Divergence detection — skip while a window rollover is in
                # progress so we never compare mismatched windows.
                if not rollover_pending:
                    poly_yes   = poly_markets[0].get("yes_price") if poly_markets   else None
                    kalshi_yes = kalshi_markets[0].get("yes_mid") if kalshi_markets else None
                    tracker.update(poly_yes, kalshi_yes)

                live.update(_build_display(poly_markets, kalshi_markets, tracker, error))

            except KeyboardInterrupt:
                break
            except Exception as exc:
                error = str(exc)
                live.update(_build_display(poly_markets, kalshi_markets, tracker, error))

            time.sleep(TICK)
            discovery_secs  -= TICK
            clock_sync_secs -= TICK
            vol_secs        -= TICK

    poly_feed.stop()
    if kalshi_feed:
        kalshi_feed.stop()
    console.print("\n[bold]Monitor stopped.[/bold]")


if __name__ == "__main__":
    main()
