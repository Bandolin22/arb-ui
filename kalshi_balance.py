"""
Kalshi balance checker (READ-ONLY).

Shows your available cash, money tied up in open positions, and how much is
free to withdraw. Reuses the same RSA-PSS auth as the rest of the project
(KALSHI_KEY_ID + KALSHI_PRIVATE_KEY in .env).

This only performs GET requests — it cannot move funds. Kalshi has no
withdrawal API; do the actual withdrawal in the web UI
(Manage funds → Withdraw from Kalshi → Crypto).

Usage:
    python kalshi_balance.py
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

from kalshi_client import KALSHI_BASE
from kalshi_orders import KalshiOrderClient

load_dotenv()


def _fetch_positions(session) -> tuple:
    """Return (open_count, total_contracts, exposure_cents). Best-effort."""
    try:
        r = session.get(f"{KALSHI_BASE}/portfolio/positions", timeout=8)
        if r.status_code != 200:
            return None
        data = r.json()
        mkts = data.get("market_positions") or []
        open_pos = [m for m in mkts if (m.get("position") or 0) != 0]
        contracts = sum(abs(m.get("position") or 0) for m in open_pos)
        exposure  = sum(abs(m.get("market_exposure") or 0) for m in open_pos)
        return len(open_pos), contracts, exposure
    except Exception:
        return None


def main() -> None:
    client = KalshiOrderClient.from_env(dry_run=True)   # dry_run irrelevant for reads
    if not client.ready:
        print("✗ Kalshi auth not ready. Check KALSHI_KEY_ID / KALSHI_PRIVATE_KEY in .env.")
        sys.exit(1)

    cents = client.get_balance_cents()
    if cents is None:
        print("✗ Could not fetch balance (network/auth error).")
        sys.exit(1)

    print("\n──────────  Kalshi account  ──────────")
    print(f"  Available cash (withdrawable):  ${cents/100:,.2f}")

    pos = _fetch_positions(client._session)
    if pos is not None:
        n, contracts, exposure = pos
        if n:
            print(f"  Open positions:                 {n} market(s), "
                  f"{contracts} contracts  (${exposure/100:,.2f} at cost)")
        else:
            print(f"  Open positions:                 none")
        # On Kalshi, buying a contract spends cash up front, so the cash balance
        # above is already what's free to withdraw — positions are held apart.
    print("──────────────────────────────────────")
    print("  To withdraw:  kalshi.com → Manage funds → Withdraw from Kalshi → Crypto")
    print("  (Kalshi has no withdrawal API — the UI step is required.)\n")


if __name__ == "__main__":
    main()
