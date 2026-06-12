"""
Settlement-outcome logger.

Records every arbitrage pair the executor fires (dry-run or live), then once
both 15-minute windows have closed it fetches each platform's ACTUAL resolution
and computes realized P&L. This validates the true edge — including the residual
risk from the ~32s window offset + different oracles — before risking capital.

Resolution sources (both public, no auth):
  PolyMarket : Gamma /markets?condition_ids=…  → outcomePrices  ["1","0"]=Up won
  Kalshi     : /markets/{ticker}               → market.result  "yes"=up / "no"=down

A leg pays $1/contract if its side won:
  side "yes" wins if that platform resolved UP
  side "no"  wins if that platform resolved DOWN
realized_pnl = (won contracts × $1) − total cost

Output: settlements.txt (one line per settled pair) + on-screen summary with
hit-rate and cumulative P&L. Pending positions persist to settlement_pending.json
so a restart doesn't lose them (windows settle minutes after entry).
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

import clock
from kalshi_orders import estimate_fee_cents

ET = ZoneInfo("America/New_York")
GAMMA_BASE  = "https://gamma-api.polymarket.com"
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"

PENDING_PATH = "settlement_pending.json"
LOG_PATH     = "settlements.txt"
SETTLE_BUFFER_SECS = 120   # wait this long after window close before resolving
GIVE_UP_SECS       = 1800  # stop trying to resolve a pair after 30 min


class SettlementTracker:
    def __init__(self, poly_fee: float = 0.0, kalshi_fee: float = 0.07) -> None:
        self.poly_fee   = poly_fee
        self.kalshi_fee = kalshi_fee
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "arb-monitor/1.0",
                                       "Accept": "application/json"})
        self._pending: List[Dict] = []
        self._load_pending()
        # Optional callback fired on every settled pair: on_result(pnl, agree).
        # Wired by the monitor to the executor's daily circuit breaker.
        self.on_result = None

        # Running stats
        self.settled       = 0
        self.profitable    = 0
        self.disagreed     = 0     # windows resolved differently (offset risk hit)
        self.total_pnl     = 0.0
        self.log_lines: List[str] = []

    # ------------------------------------------------------------------
    def record_entry(self, poly: Dict, kalshi: Dict, opp,
                     lead_qty: int, cover_qty: int,
                     trade_id: str = "", coin: str = "",
                     poly_status: str = "", kalshi_status: str = "") -> None:
        """Store a fired pair as a pending position to be settled later."""
        def leg_cost(leg, qty):
            c = leg.ask * qty
            if leg.platform == "kalshi":
                c += estimate_fee_cents(int(round(leg.ask * 100)), qty) / 100.0
            return round(c, 4)

        cost = leg_cost(opp.lead, lead_qty) + leg_cost(opp.cover, cover_qty)

        # Resolve once both windows have closed + buffer.
        def _close_ts(m, key):
            try:
                return datetime.fromisoformat(m.get(key, "").replace("Z", "+00:00")).timestamp()
            except Exception:
                return clock.now_utc().timestamp()
        settle_after = max(_close_ts(poly, "end_date"),
                           _close_ts(kalshi, "close_time")) + SETTLE_BUFFER_SECS

        rec = {
            "trade_id":     trade_id,
            "coin":         coin,
            "poly_status":  poly_status,
            "kalshi_status": kalshi_status,
            "entry_ts":     clock.now_utc().timestamp(),
            "settle_after": settle_after,
            "poly_id":      poly.get("id", ""),
            "kalshi_ticker": kalshi.get("ticker", ""),
            "edge":         opp.edge,
            "cost":         round(cost, 4),
            "lead":  {"platform": opp.lead.platform,  "side": opp.lead.side,
                      "price": opp.lead.ask,  "qty": lead_qty},
            "cover": {"platform": opp.cover.platform, "side": opp.cover.side,
                      "price": opp.cover.ask, "qty": cover_qty},
        }
        self._pending.append(rec)
        self._save_pending()

    # ------------------------------------------------------------------
    def poll(self) -> None:
        """Resolve any pending pairs whose windows have settled."""
        if not self._pending:
            return
        now = clock.now_utc().timestamp()
        still: List[Dict] = []

        for rec in self._pending:
            if now < rec["settle_after"]:
                still.append(rec)
                continue

            poly_out   = self._poly_outcome(rec["poly_id"])
            kalshi_out = self._kalshi_outcome(rec["kalshi_ticker"])

            if poly_out is None or kalshi_out is None:
                # Not resolved yet — keep waiting unless we've waited too long.
                if now - rec["entry_ts"] < GIVE_UP_SECS:
                    still.append(rec)
                else:
                    self._log(f"[UNRESOLVED] poly={rec['poly_id'][:10]} "
                              f"kalshi={rec['kalshi_ticker']} (gave up)")
                continue

            self._settle(rec, poly_out, kalshi_out)

        self._pending = still
        self._save_pending()

    # ------------------------------------------------------------------
    def _settle(self, rec: Dict, poly_out: str, kalshi_out: str) -> None:
        outcome = {"poly": poly_out, "kalshi": kalshi_out}

        def leg_payout(leg):
            plat_out = outcome[leg["platform"]]
            won = (leg["side"] == "yes" and plat_out == "up") or \
                  (leg["side"] == "no"  and plat_out == "down")
            return leg["qty"] if won else 0.0

        payout = leg_payout(rec["lead"]) + leg_payout(rec["cover"])
        pnl    = round(payout - rec["cost"], 4)

        self.settled    += 1
        self.total_pnl  += pnl
        if pnl > 0:
            self.profitable += 1
        agree = (poly_out == kalshi_out)
        if not agree:
            self.disagreed += 1
        if self.on_result is not None:
            try:
                self.on_result(pnl, agree)
            except Exception:
                pass

        ts  = clock.now_utc().astimezone(ET).strftime("%m-%d %H:%M ET")
        tag = "WIN " if pnl > 0 else "LOSS"
        tid = rec.get("trade_id", "")
        coin = rec.get("coin", "")
        self._log(
            f"[{tag}] {ts} | {coin} #{tid} | poly={poly_out} kalshi={kalshi_out}"
            f"{'' if agree else '  ⚠ DISAGREE'} | "
            f"cost=${rec['cost']:.2f} payout=${payout:.2f} pnl=${pnl:+.2f} | "
            f"edge was {rec['edge']*100:+.1f}¢"
        )

        # Write the realized result back to the trade ledger, linked by id, so
        # arb_trades.txt shows entry → both order statuses → profit/loss.
        result = "PROFIT" if pnl > 0 else "LOSS"
        verdict = "agree" if agree else "DISAGREE ⚠"
        full = clock.now_utc().astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p ET")
        block = (
            f"[RESULT #{tid}] {full} | {coin} | {result} {pnl:+.2f}\n"
            f"    poly resolved {poly_out.upper()}, kalshi resolved {kalshi_out.upper()}  ({verdict})\n"
            f"    entry orders: poly {rec.get('poly_status','?')} / kalshi {rec.get('kalshi_status','?')}\n"
            f"    cost ${rec['cost']:.2f}  payout ${payout:.2f}  →  P&L ${pnl:+.2f}"
        )
        try:
            with open("arb_trades.txt", "a", encoding="utf-8") as f:
                f.write(block + "\n\n")
        except OSError:
            pass

    # ------------------------------------------------------------------
    def _poly_outcome(self, condition_id: str) -> Optional[str]:
        """Return 'up' / 'down' / None (unresolved) for a PolyMarket market."""
        if not condition_id:
            return None
        try:
            r = self._session.get(f"{GAMMA_BASE}/markets",
                                  params={"condition_ids": condition_id}, timeout=8)
            r.raise_for_status()
            data = r.json()
            if not data:
                return None
            m = data[0]
            prices = m.get("outcomePrices")
            if isinstance(prices, str):
                prices = json.loads(prices)
            if not prices:
                return None
            up = float(prices[0])   # index 0 = "Up"
            if up >= 0.99:
                return "up"
            if up <= 0.01:
                return "down"
            return None             # not yet resolved
        except Exception:
            return None

    def _kalshi_outcome(self, ticker: str) -> Optional[str]:
        """Return 'up' / 'down' / None for a Kalshi market (result field)."""
        if not ticker:
            return None
        try:
            r = self._session.get(f"{KALSHI_BASE}/markets/{ticker}", timeout=8)
            r.raise_for_status()
            m = r.json().get("market", {})
            result = (m.get("result") or "").lower()
            if result == "yes":
                return "up"
            if result == "no":
                return "down"
            return None
        except Exception:
            return None

    # ------------------------------------------------------------------
    def summary_line(self) -> str:
        if self.settled == 0:
            pend = len(self._pending)
            return f"settled 0  |  {pend} pending"
        hit = 100.0 * self.profitable / self.settled
        return (f"settled {self.settled}  win {self.profitable} ({hit:.0f}%)  "
                f"cum P&L ${self.total_pnl:+.2f}  |  "
                f"window-disagreements {self.disagreed}  |  {len(self._pending)} pending")

    def _log(self, line: str) -> None:
        self.log_lines.insert(0, line)
        self.log_lines = self.log_lines[:30]
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _load_pending(self) -> None:
        try:
            if os.path.exists(PENDING_PATH):
                with open(PENDING_PATH, encoding="utf-8") as f:
                    self._pending = json.load(f)
        except Exception:
            self._pending = []

    def _save_pending(self) -> None:
        try:
            with open(PENDING_PATH, "w", encoding="utf-8") as f:
                json.dump(self._pending, f)
        except OSError:
            pass
