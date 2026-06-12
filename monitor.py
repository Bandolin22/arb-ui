"""
BTC 15-minute market monitor — PolyMarket & Kalshi
Usage: python monitor.py
"""

import argparse
import contextlib
import logging
import os
import threading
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
from arbitrage import ArbExecutor
from divergence import DivergenceTracker
from kalshi_orders import KalshiOrderClient
from polymarket_orders import PolyOrderClient

# Route WS feed logs (reconnects, errors) to a file so disconnects are visible.
# The Rich Live display owns the terminal, so logs must NOT go to stdout.
logging.basicConfig(
    filename="monitor.log",
    level=logging.INFO,
    format="%(asctime)s  %(name)-10s %(levelname)-7s %(message)s",
)
from settlement import SettlementTracker

# override=True so the .env is AUTHORITATIVE — otherwise a stale OS-level env var
# (systemd Environment=, a shell export, Docker -e) silently shadows the .env and
# the bot runs old values (e.g. .env says ARB_SLIPPAGE=0.06 but a leftover
# ARB_SLIPPAGE=0.01 in the environment wins).
load_dotenv(override=True)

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


def _kalshi_book_depth(km: Dict) -> Optional[float]:
    """$ value of all resting orders on the live WS book (both sides) — the
    Kalshi equivalent of Poly's `liquidity`. Kalshi's own liquidity_dollars
    field is 0 for the 15m crypto series (verified on a 355k-contract window),
    so we compute it from the book we already maintain in real time."""
    book = km.get("book")
    if not book:
        return None
    total = 0.0
    for side in ("yes", "no"):
        for pc, sz in (book.get(side) or {}).items():
            total += (pc / 100.0) * sz
    return total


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


def _freshness(last_update: float) -> str:
    """Show how long ago the price last ticked, so a static (illiquid) market
    is distinguishable from a frozen (broken) feed."""
    if not last_update:
        return "[dim]no data[/dim]"
    age = time.time() - last_update
    if age < 10:
        return f"[green]● live {age:.0f}s[/green]"
    if age < 60:
        return f"[yellow]● {age:.0f}s ago[/yellow]"
    return f"[red]● stale {age:.0f}s[/red]"


def _poly_bidask(m: Dict) -> str:
    yb, ya = m.get("yes_bid"), m.get("yes_ask")
    if yb is None or ya is None:
        return "[dim]-[/dim]"
    return f"{yb*100:.0f}¢ / {ya*100:.0f}¢"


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
        title=f" Crypto 15-Minute Monitor   {now}   WebSocket ",
        box=box.ROUNDED,
        header_style="bold cyan",
        title_style="bold white on dark_blue",
        expand=True,
        show_lines=False,
    )

    table.add_column("Coin",       min_width=5,  no_wrap=True)
    table.add_column("Platform",   min_width=10, no_wrap=True)
    table.add_column("YES (UP)%",  justify="right", min_width=9)
    table.add_column("NO (DOWN)%", justify="right", min_width=10)
    table.add_column("Bid / Ask",  justify="right", min_width=14)
    table.add_column("Spread",     justify="right", min_width=7)
    table.add_column("Ref / Fresh",justify="right", min_width=12)
    table.add_column("Volume",     justify="right", min_width=9)
    table.add_column("Liquidity",  justify="right", min_width=9)
    table.add_column("Expires In", min_width=20)

    # Order coins by the order they appear in poly_markets; pair with Kalshi.
    kby = {m.get("coin"): m for m in kalshi_markets}
    pby = {m.get("coin"): m for m in poly_markets}
    coins = list(dict.fromkeys([m.get("coin") for m in poly_markets]
                               + [m.get("coin") for m in kalshi_markets]))

    if not coins:
        table.add_row("[dim]—[/dim]", "[dim]No live 15m markets[/dim]",
                      "", "", "", "", "", "", "", "")

    for i, coin in enumerate(coins):
        if i:
            table.add_section()
        pm = pby.get(coin)
        km = kby.get(coin)
        label = (coin or "?").upper()

        if pm:
            table.add_row(
                f"[bold]{label}[/bold]",
                "[blue]PolyMarket[/blue]",
                _pct(pm.get("yes_price"), bold=True),
                _pct(pm.get("no_price")),
                _poly_bidask(pm),
                _spread_str(pm.get("yes_bid"), pm.get("yes_ask")),
                _freshness(pm.get("last_update", 0)),
                _vol(pm.get("volume")),
                _vol(pm.get("liquidity")),   # resting book depth $ (live)
                _expiry(pm.get("end_date", "")),
            )
        if km:
            yes_p = km.get("yes_mid")
            no_p  = (1 - yes_p) if yes_p is not None else None
            bid, ask = km.get("yes_bid"), km.get("yes_ask")
            bid_ask = (f"[green]{bid*100:.1f}¢[/green] / [red]{ask*100:.1f}¢[/red]"
                       if bid is not None and ask is not None else "[dim]-[/dim]")
            table.add_row(
                "" if pm else f"[bold]{label}[/bold]",
                "[magenta]Kalshi[/magenta]",
                _pct(yes_p, bold=True),
                _pct(no_p),
                bid_ask,
                _spread_str(bid, ask),
                _usd(km.get("floor_strike"), 2),
                _vol(km.get("volume")),
                _vol(_kalshi_book_depth(km)),   # live WS book depth $
                _expiry(km.get("close_time", "")),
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
    trackers:       Dict[str, "DivergenceTracker"],
    executor=None,
    settlement=None,
    error:          str = "",
) -> Group:
    table = _build_table(poly_markets, kalshi_markets, error)
    parts = [table]

    # ── PolyMarket Gamma API outage banner ───────────────────────────────────
    if getattr(poly, "GAMMA_DOWN", False):
        banner = Text("⚠  PolyMarket Gamma API unreachable — discovery degraded "
                      "(CLOB/orders still up). Current markets kept alive; new "
                      "windows pause until it recovers.",
                      style="bold white on dark_red")
        parts.append(Panel(banner, border_style="red", padding=(0, 1)))

    # ── Trading status banner: PAUSED (no balance) ───────────────────────────
    if executor is not None and getattr(executor, "paused", False):
        bal = ""
        if executor._bal_poly_usdc is not None or executor._bal_kalshi_cents is not None:
            pv = f"${executor._bal_poly_usdc:.2f}" if executor._bal_poly_usdc is not None else "?"
            kv = f"${executor._bal_kalshi_cents/100:.2f}" if executor._bal_kalshi_cents is not None else "?"
            bal = f"   balances → poly {pv} / kalshi {kv}"
        banner = Text(f"⏸  PAUSED (insufficient balance) — {executor.pause_reason}. "
                      f"Top up to resume.{bal}",
                      style="bold black on yellow")
        parts.append(Panel(banner, border_style="yellow", padding=(0, 1)))

    # ── Active divergences across coins (compact, one line each) ──────────────
    active = [(c, t) for c, t in trackers.items() if t.is_active]
    if active:
        alert = Text()
        for c, t in sorted(active, key=lambda x: -x[1].current_diff_pct):
            alert.append(f"  ⚡ {c.upper()}: {t.current_diff_pct:.1f}% ", style="bold yellow")
            alert.append(f"{t.direction} ({t.elapsed_secs}s)   ", style="yellow")
        parts.append(Panel(alert, title="[bold]Divergences Active[/bold]",
                           border_style="yellow", padding=(0, 1)))

    # ── Recent divergence log (merged across coins, newest first) ─────────────
    merged: List[str] = []
    for t in trackers.values():
        merged.extend(t.log_lines)
    # Both "[OPEN]  " and "[CLOSE] " are 8 chars; sort by the timestamp after.
    merged.sort(key=lambda l: l[8:], reverse=True)
    if merged:
        log_text = Text()
        for line in merged[:8]:
            style = "bold white" if "[OPEN]" in line else "dim white"
            log_text.append(line + "\n", style=style)
        parts.append(Panel(log_text, title="[bold]Divergence Log[/bold]",
                           border_style="dim", padding=(0, 1)))

    # ── Arbitrage trades + why-skipped ───────────────────────────────────────
    if executor is not None:
        arb_text = Text()
        arb_text.append(
            f"completed pairs: {executor._completed_pairs} this session  "
            f"(cap {executor.max_orders}/market·window)\n",
            style="cyan")
        if executor.log_lines:
            for line in executor.log_lines[:6]:
                arb_text.append(line + "\n", style="bold green")
        else:
            arb_text.append("No trades fired yet.\n", style="dim")

        # Show WHY nothing is firing: last reason + a count summary.
        if executor.last_reject:
            arb_text.append(f"last skip: {executor.last_reject}\n", style="yellow")
        if executor.reject_counts:
            top = sorted(executor.reject_counts.items(), key=lambda x: -x[1])[:5]
            summary = "   ".join(f"{r}:{n}" for r, n in top)
            arb_text.append(f"skips → {summary}", style="dim")

        parts.append(Panel(
            arb_text,
            title="[bold]Arbitrage Trades[/bold]  →  arb_trades.txt  (skips → arb_rejects.txt)",
            border_style="green",
            padding=(0, 1),
        ))

    # ── Settlement outcomes (realized P&L of fired pairs) ────────────────────
    if settlement is not None and (settlement.log_lines or settlement.settled or settlement._pending):
        s_text = Text()
        s_text.append(settlement.summary_line() + "\n", style="bold cyan")
        for line in settlement.log_lines[:6]:
            style = "green" if "[WIN" in line else "red" if "[LOSS" in line else "dim"
            s_text.append(line + "\n", style=style)
        parts.append(Panel(
            s_text,
            title="[bold]Settlement Outcomes[/bold]  →  settlements.txt",
            border_style="cyan",
            padding=(0, 1),
        ))

    return Group(*parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="BTC 15m PolyMarket/Kalshi arbitrage monitor")
    parser.add_argument("--live", action="store_true",
                        help="Place REAL orders when arbitrage criteria are met "
                             "(default: dry-run, no real money)")
    parser.add_argument("--trade", action="store_true",
                        help="Enable arbitrage execution (dry-run unless --live is also set)")
    args = parser.parse_args()

    console.rule("[bold]Crypto 15-Minute Arbitrage Monitor[/bold]")

    coins = [c.strip().lower() for c in os.getenv("ARB_COINS", "btc").split(",") if c.strip()]
    console.print(f"Coins: [bold]{', '.join(c.upper() for c in coins)}[/bold]")

    # Clock sync (runs every CLOCK_SYNC_EVERY seconds in the loop too)
    console.print("Syncing clock...", end=" ")
    _sync_clock()
    console.print(f"[green]OK[/green]  (local offset vs server: {clock.get_offset():+.1f}s)")

    kalshi = kalshi_mod.KalshiClient.from_env()
    if kalshi.key_loaded:
        console.print("Kalshi key [green]OK[/green]")
    else:
        console.print("[dim]Kalshi key not set — public data only[/dim]")

    # ── Order execution setup ─────────────────────────────────────────────────
    executor = None
    settlement = None
    if args.trade or args.live:
        dry = not args.live
        poly_orders   = PolyOrderClient.from_env(dry_run=dry)
        kalshi_orders = KalshiOrderClient.from_env(dry_run=dry)
        settlement = SettlementTracker(
            poly_fee=float(os.getenv("ARB_POLY_FEE", "0.0")),
            kalshi_fee=float(os.getenv("ARB_KALSHI_FEE", "0.07")),
        )
        executor = ArbExecutor(poly_orders, kalshi_orders, dry_run=dry,
                               settlement=settlement)
        # Feed realized results to the executor's daily circuit breaker.
        settlement.on_result = executor.note_result
        mode = "[bold red]LIVE — real orders[/bold red]" if args.live else "[yellow]DRY-RUN (simulated)[/yellow]"
        size = (f"${executor.bet_usdc:.0f}/leg" if executor.bet_usdc > 0
                else f"{executor.contracts} ct/leg")
        console.print(f"Arbitrage execution: {mode}  "
                      f"(edge≥{executor.edge*100:.0f}¢/ct, {size}, "
                      f"max {executor.max_orders} pairs/market, "
                      f"avoid {executor.avoid_min*100:.0f}–{executor.avoid_max*100:.0f}¢)")
    else:
        console.print("[dim]Arbitrage execution: OFF (monitor only). Use --trade to arm (dry-run), --live for real.[/dim]")

    # Market discovery (one market per coin per platform)
    console.print("Fetching markets...", end=" ")
    poly_markets   = poly.fetch_15m_markets(coins)
    kalshi_markets = kalshi.fetch_15m_markets(coins)
    console.print(f"[green]OK[/green]  (PolyMarket: {len(poly_markets)}, Kalshi: {len(kalshi_markets)})")

    # Start WebSocket feeds (each subscribes to ALL coins' tokens/tickers)
    poly_feed   = poly.PolyMarketFeed(poly_markets)
    kalshi_feed = kalshi.make_feed(kalshi_markets)

    poly_feed.start()
    console.print(f"PolyMarket WebSocket [green]started[/green]")

    if kalshi_feed:
        kalshi_feed.start()
        console.print(f"Kalshi     WebSocket [green]started[/green]")
    else:
        console.print(f"Kalshi     WebSocket [yellow]skipped[/yellow] (no key — using REST)")

    # One divergence tracker per coin — logs gaps ≥4% to arb_log.txt
    DIV_THRESHOLD = float(os.getenv("ARB_DIVERGENCE_PCT", "4.0"))
    trackers = {c: DivergenceTracker(log_path="arb_log.txt",
                                     threshold_pct=DIV_THRESHOLD, label=c) for c in coins}
    console.print(f"Divergence threshold: [bold]{DIV_THRESHOLD:.1f}%[/bold]  →  arb_log.txt")
    console.print("Press [bold]Ctrl+C[/bold] to stop.\n")

    # Tick interval: how fast the background loop runs (timers/data). The DISPLAY
    # is rendered far less often (REFRESH_SECS) so a remote console over SSH
    # doesn't flicker — WebSocket prices update async in memory regardless.
    TICK             = 0.1
    DISCOVERY_EVERY  = 60
    VOL_EVERY        = 30   # refresh PolyMarket volume from Gamma REST
    SETTLE_EVERY     = 30   # poll platform resolutions for fired pairs

    # ── Display mode (matters a lot over SSH) ─────────────────────────────────
    #   ARB_DISPLAY = auto (default) | live | plain
    #     live  : Rich in-place redraw (smooth on a real local terminal)
    #     plain : clear + reprint once per REFRESH_SECS (calm over SSH / no TTY)
    #     auto  : live if stdout is an interactive terminal, else plain
    #   ARB_REFRESH_SECS : seconds between screen redraws (default 1.0; raise to
    #                      2–3 on a laggy link for an even calmer console)
    #   ARB_ALT_SCREEN=1 : use the terminal's alternate screen (no scrollback spam)
    REFRESH_SECS = max(0.2, float(os.getenv("ARB_REFRESH_SECS", "1.0")))
    disp_mode    = os.getenv("ARB_DISPLAY", "auto").strip().lower()
    use_live     = console.is_terminal if disp_mode == "auto" else (disp_mode == "live")
    use_screen   = os.getenv("ARB_ALT_SCREEN", "0").strip() in ("1", "true", "yes")
    if not use_live:
        console.print(f"[dim]Display: plain mode (redraw every {REFRESH_SECS:.0f}s) — "
                      f"set ARB_DISPLAY=live to force in-place redraw.[/dim]")

    # Initial fetch already done above — start timers at max so the loop
    # doesn't immediately re-fetch and overwrite the WebSocket dict references.
    discovery_secs  = float(DISCOVERY_EVERY)
    clock_sync_secs = float(CLOCK_SYNC_EVERY)
    vol_secs        = 0.0   # refresh immediately on first tick
    settle_secs     = float(SETTLE_EVERY)

    # True while the current window has expired and we are polling for the
    # next one. Prevents the expiry check from re-triggering a fetch every
    # tick (which would hammer the API until the new window is published).
    rollover_pending = False
    ROLLOVER_RETRY   = 3.0   # seconds between polls while waiting for new window

    error = ""
    render_secs = 0.0   # render immediately on the first tick

    # In live mode Rich owns the screen; in plain mode we clear+print ourselves.
    live_cm = (Live(console=console, refresh_per_second=4, transient=False,
                    screen=use_screen)
               if use_live else contextlib.nullcontext())

    def _render(disp) -> None:
        if use_live:
            live.update(disp)
        else:
            # Calm, low-frequency repaint for a remote console.
            console.clear()
            console.print(disp)

    with live_cm as live:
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
                        # rolled to the new window (all coins roll together).
                        for t in trackers.values():
                            t.reset_warmup()   # also closes any open divergence

                # Market re-discovery (every 60s normally; immediately on expiry)
                if discovery_secs <= 0:
                    new_poly   = poly.fetch_15m_markets(coins)
                    new_kalshi = kalshi.fetch_15m_markets(coins)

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
                        still_expired = (_any_expired(poly_markets,   "end_date") or
                                         _any_expired(kalshi_markets, "close_time"))
                        if not still_expired:
                            rollover_pending = False
                            discovery_secs   = DISCOVERY_EVERY
                            for t in trackers.values():
                                t.reset_warmup()   # fresh warmup for new window
                        else:
                            discovery_secs = ROLLOVER_RETRY
                    else:
                        discovery_secs = DISCOVERY_EVERY

                # Kalshi REST fallback (only if WebSocket unavailable)
                if not kalshi_feed:
                    kalshi.refresh_prices(kalshi_markets)

                # PolyMarket volume/liquidity refresh (every VOL_EVERY seconds).
                # Backgrounded: it now also sums the data-api trade tape (the
                # only LIVE volume source — Gamma's field lags minutes), and a
                # slow API must not stall the trade loop (edges live ~1s).
                # In-place dict writes + the max() ratchet make overlap safe.
                if vol_secs <= 0:
                    threading.Thread(target=poly.refresh_volumes,
                                     args=(poly_markets,), daemon=True).start()
                    vol_secs = VOL_EVERY

                # Settle fired pairs whose windows have closed (every SETTLE_EVERY s)
                if settlement is not None and settle_secs <= 0:
                    settlement.poll()
                    settle_secs = SETTLE_EVERY

                # Per-coin divergence + arbitrage — skip during rollover.
                if not rollover_pending:
                    pby = {m.get("coin"): m for m in poly_markets}
                    kby = {m.get("coin"): m for m in kalshi_markets}
                    # Balance check + strike-gap decision ONCE per 15m-window
                    # rollover (not per order) — keeps the order path fast.
                    if executor is not None:
                        executor.refresh_balance_if_new_window(pby, kby)
                        executor.prewarm(pby, kby)
                    for coin, tracker in trackers.items():
                        poly_m   = pby.get(coin)
                        kalshi_m = kby.get(coin)
                        tracker.update(
                            poly_m.get("yes_price") if poly_m else None,
                            kalshi_m.get("yes_mid") if kalshi_m else None,
                        )
                        if executor is not None and not tracker.warming_up:
                            opp = executor.evaluate(poly_m, kalshi_m)
                            if opp is not None:
                                executor.execute(opp, poly_m, kalshi_m)

                    # Defensive: complete any one-sided box before its window
                    # closes (box mode only) so it can't take the full
                    # disagreement loss.
                    if executor is not None:
                        executor.force_complete_open_boxes(pby, kby)

                # Render only every REFRESH_SECS so a remote console stays calm.
                if render_secs <= 0:
                    _render(_build_display(poly_markets, kalshi_markets,
                                           trackers, executor, settlement, error))
                    render_secs = REFRESH_SECS

                time.sleep(TICK)
                discovery_secs  -= TICK
                clock_sync_secs -= TICK
                vol_secs        -= TICK
                settle_secs     -= TICK
                render_secs     -= TICK

            except KeyboardInterrupt:
                break
            except Exception as exc:
                error = str(exc)
                # Persist the full traceback so a swallowed loop error (e.g. a bug
                # in execute() after a leg filled) is VISIBLE, not silent.
                try:
                    import traceback, datetime as _dt
                    with open("arb_errors.log", "a", encoding="utf-8") as _f:
                        _f.write(f"\n=== {_dt.datetime.now().isoformat()} ===\n")
                        _f.write(traceback.format_exc())
                except OSError:
                    pass
                _render(_build_display(poly_markets, kalshi_markets, trackers, executor, settlement, error))
                render_secs = REFRESH_SECS
                time.sleep(TICK)

    poly_feed.stop()
    if kalshi_feed:
        kalshi_feed.stop()
    console.print("\n[bold]Monitor stopped.[/bold]")


if __name__ == "__main__":
    main()
