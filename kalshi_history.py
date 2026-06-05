"""
Kalshi account history (READ-ONLY): withdrawals, deposits, trade fills, settlements.

Reuses the project's RSA-PSS auth (KALSHI_KEY_ID + KALSHI_PRIVATE_KEY in .env)
and only performs GET requests — it cannot move funds.

Usage:
    python kalshi_history.py                  # all sections, 20 rows each
    python kalshi_history.py --withdrawals    # just withdrawal history
    python kalshi_history.py --fills --limit 50
    python kalshi_history.py --withdrawals --deposits

Endpoints:
    GET /portfolio/withdrawals   GET /portfolio/deposits
    GET /portfolio/fills         GET /portfolio/settlements
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from rich import box

from kalshi_client import KALSHI_BASE
from kalshi_orders import KalshiOrderClient

load_dotenv()
console = Console()
ET = ZoneInfo("America/New_York")


# ── time / money helpers ───────────────────────────────────────────────────
def _ts(unix) -> str:
    if not unix:
        return "-"
    try:
        return datetime.fromtimestamp(int(unix), tz=timezone.utc)\
            .astimezone(ET).strftime("%Y-%m-%d %I:%M %p")
    except Exception:
        return str(unix)


def _iso(s: str) -> str:
    if not s:
        return "-"
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))\
            .astimezone(ET).strftime("%Y-%m-%d %I:%M %p")
    except Exception:
        return s[:16]


def _usd_c(cents) -> str:
    try:
        return f"${int(cents)/100:,.2f}"
    except Exception:
        return str(cents)


def _get(session, path, params):
    r = session.get(f"{KALSHI_BASE}{path}", params=params, timeout=12)
    if r.status_code != 200:
        console.print(f"[red]✗ {path} → {r.status_code}: {r.text[:160]}[/red]")
        return None
    return r.json()


# ── sections ───────────────────────────────────────────────────────────────
def _transfers(session, path, key, title, limit):
    data = _get(session, path, {"limit": limit})
    if data is None:
        return
    rows = data.get(key) or []
    t = Table(title=f"{title}  ({len(rows)})", box=box.ROUNDED, header_style="bold cyan",
              title_style="bold white", expand=False)
    for col in ("When (ET)", "Type", "Amount", "Fee", "Status"):
        t.add_column(col)
    total = 0
    for row in rows:
        total += int(row.get("amount_cents") or 0)
        status = str(row.get("status", ""))
        scol = "green" if status == "applied" else "yellow"
        t.add_row(_ts(row.get("created_ts")), str(row.get("type", "")),
                  _usd_c(row.get("amount_cents")), _usd_c(row.get("fee_cents")),
                  f"[{scol}]{status}[/{scol}]")
    if not rows:
        t.add_row("[dim]none[/dim]", "", "", "", "")
    else:
        t.caption = f"total: {_usd_c(total)}"
    console.print(t)
    console.print()


def _fills(session, limit):
    data = _get(session, "/portfolio/fills", {"limit": limit})
    if data is None:
        return
    rows = data.get("fills") or []
    t = Table(title=f"Trade Activity (fills)  ({len(rows)})", box=box.ROUNDED,
              header_style="bold cyan", title_style="bold white", expand=False)
    for col in ("When (ET)", "Market", "Action", "Side", "Qty", "Price", "Fee", "Role"):
        t.add_column(col)
    for f in rows:
        side = str(f.get("side", "")).lower()
        price = f.get("yes_price_dollars") if side == "yes" else f.get("no_price_dollars")
        try:
            price = f"{float(price):.2f}"
        except Exception:
            pass
        try:
            fee = f"${float(f.get('fee_cost') or 0):.2f}"
        except Exception:
            fee = str(f.get("fee_cost"))
        act = str(f.get("action", ""))
        acol = "green" if act == "buy" else "red"
        t.add_row(_iso(f.get("created_time")), str(f.get("market_ticker", "")),
                  f"[{acol}]{act}[/{acol}]", side.upper(),
                  str(f.get("count_fp", "")), str(price), fee,
                  "taker" if f.get("is_taker") else "maker")
    if not rows:
        t.add_row("[dim]none[/dim]", "", "", "", "", "", "", "")
    console.print(t)
    console.print()


def _settlements(session, limit):
    data = _get(session, "/portfolio/settlements", {"limit": limit})
    if data is None:
        return
    rows = data.get("settlements") or []
    t = Table(title=f"Settlements  ({len(rows)})", box=box.ROUNDED,
              header_style="bold cyan", title_style="bold white", expand=False)
    for col in ("Settled (ET)", "Market", "Result", "YES qty", "NO qty", "Cost", "Payout"):
        t.add_column(col)
    for s in rows:
        cost = 0.0
        try:
            cost = float(s.get("yes_total_cost_dollars") or 0) + float(s.get("no_total_cost_dollars") or 0)
        except Exception:
            pass
        res = str(s.get("market_result", ""))
        t.add_row(_iso(s.get("settled_time")), str(s.get("ticker", "")), res,
                  str(s.get("yes_count_fp", "")), str(s.get("no_count_fp", "")),
                  f"${cost:.2f}", _usd_c(s.get("value")))
    if not rows:
        t.add_row("[dim]none[/dim]", "", "", "", "", "", "")
    console.print(t)
    console.print()


def main() -> None:
    ap = argparse.ArgumentParser(description="Kalshi account history (read-only)")
    ap.add_argument("--withdrawals", action="store_true")
    ap.add_argument("--deposits", action="store_true")
    ap.add_argument("--fills", action="store_true", help="trade activity")
    ap.add_argument("--settlements", action="store_true")
    ap.add_argument("--limit", type=int, default=20, help="rows per section (default 20)")
    args = ap.parse_args()

    # No section flags → show everything.
    show_all = not (args.withdrawals or args.deposits or args.fills or args.settlements)

    client = KalshiOrderClient.from_env(dry_run=True)
    if not client.ready:
        console.print("[red]✗ Kalshi auth not ready. Check KALSHI_KEY_ID / KALSHI_PRIVATE_KEY in .env.[/red]")
        raise SystemExit(1)
    s = client._session

    console.rule("[bold]Kalshi Account History[/bold]")
    if show_all or args.withdrawals:
        _transfers(s, "/portfolio/withdrawals", "withdrawals", "Withdrawal History", args.limit)
    if show_all or args.deposits:
        _transfers(s, "/portfolio/deposits", "deposits", "Deposit History", args.limit)
    if show_all or args.fills:
        _fills(s, args.limit)
    if show_all or args.settlements:
        _settlements(s, args.limit)


if __name__ == "__main__":
    main()
