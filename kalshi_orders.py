"""
Kalshi order placement.

Separate from kalshi_client.py (market data) so execution logic is isolated.
Reuses the same RSA-PSS auth (KALSHI_KEY_ID + KALSHI_PRIVATE_KEY).

Order endpoint: POST /trade-api/v2/portfolio/orders
  Body: ticker, client_order_id, action(buy/sell), side(yes/no),
        count(contracts), type(limit/market),
        yes_price/no_price (cents, limit) | buy_max_cost (cents, market buy).

Two buy paths (Kalshi has NO price-less market order — every order needs a
price, so both are limits; the difference is how aggressively they're priced
and what happens to an unfilled remainder):
  • place_market_buy — one-tap fill: a marketable LIMIT priced at the worst
    acceptable price. Crosses the book and fills NOW at the best price ≤ the
    ceiling; any remainder is canceled immediately, so it never rests and can't
    strand the paired leg. This is the Kalshi equivalent of Poly's one-tap FAK.
  • place_limit_buy  — a marketable LIMIT priced at/above the ask. Fast and
    takes a known max price, but RESTS unfilled if the price ticks past it.

Safety: dry_run=True by default. Real orders only when explicitly armed.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Dict, Optional

import requests

# Reuse the proven PSS auth + PEM loading from the market-data client.
from kalshi_client import KALSHI_BASE, _KalshiRSAAuth, book_fillable, _level_cents
from cryptography.hazmat.primitives.serialization import load_pem_private_key

ORDERS_PATH = "/trade-api/v2/portfolio/orders"

# Cents added above the live best ask so the limit is sure to cross (covers a
# one-tick move between reading the book and the order landing).
KALSHI_CROSS_BUFFER_C = 2

# How many times to retry an order POST that returns 429 (rate limit). A 429 means
# the order was NOT placed and the same client_order_id is reused, so retrying is
# idempotent (can't double-fill) — it just recovers a transient rate-limit.
KALSHI_429_RETRIES = 3


class KalshiOrderClient:
    def __init__(self, dry_run: bool = True) -> None:
        self.dry_run = dry_run
        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.ready = False

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, dry_run: bool = True) -> "KalshiOrderClient":
        client = cls(dry_run=dry_run)
        key_id = os.getenv("KALSHI_KEY_ID", "").strip()
        if not key_id:
            print("[kalshi-orders] KALSHI_KEY_ID not set — ordering disabled")
            return client

        pem: Optional[bytes] = None
        key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "").strip()
        if key_path:
            try:
                with open(key_path, "rb") as f:
                    pem = f.read()
            except OSError as e:
                print(f"[kalshi-orders] cannot read key file: {e}")
        else:
            raw = os.getenv("KALSHI_PRIVATE_KEY", "").strip()
            if raw:
                pem = raw.replace("\\n", "\n").encode("utf-8")

        if pem:
            try:
                pk = load_pem_private_key(pem, password=None)
                client._session.auth = _KalshiRSAAuth(key_id, pk)
                client.ready = True
            except Exception as e:
                print(f"[kalshi-orders] failed to load key: {e}")
        return client

    # ------------------------------------------------------------------
    def get_balance_cents(self) -> Optional[int]:
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/balance", timeout=8)
            if r.status_code == 200:
                return r.json().get("balance")
        except requests.RequestException:
            pass
        return None

    # ------------------------------------------------------------------
    def place_limit_buy(
        self,
        ticker: str,
        side: str,            # "yes" or "no"
        count: int,           # number of contracts
        price_cents: int,     # limit price in cents (0–100)
        label: str = "",
        post_only: bool = False,   # maker-only: reject instead of crossing
    ) -> Dict:
        """Place a marketable limit BUY. Returns a result dict with status.
        With post_only=True the order can only REST (maker, no taker fee) —
        the exchange rejects it if it would match immediately."""
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        price_cents = max(1, min(99, int(round(price_cents))))

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "buy",
            "side": side,
            "count": int(count),
            "type": "limit",
        }
        if post_only:
            body["post_only"] = True
        body["yes_price" if side == "yes" else "no_price"] = price_cents

        tag = f"[kalshi {label}]".strip()
        if self.dry_run:
            print(f"{tag} [DRY-RUN] BUY {count} {side.upper()} @ {price_cents}¢  ({ticker})")
            return {"status": "DRY-RUN", "filled": int(count), "order": body}

        if not self.ready:
            return {"status": "FAILED", "filled": 0, "error": "auth not ready"}

        try:
            r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            if r.status_code in (200, 201):
                data = r.json()
                order = data.get("order") or {}
                oid = order.get("order_id") or data.get("order_id")
                filled = _fill_count(order)
                # A 200 only means ACCEPTED — a stale-priced limit is accepted but
                # RESTS unfilled. Report the ACTUAL fill so the caller never treats
                # a resting order as a completed hedge (that left a naked Poly leg).
                if filled >= count:
                    print(f"{tag} FILLED {filled}/{count} {side.upper()} @ ≤{price_cents}¢ → {oid}")
                    return {"status": "PLACED", "filled": filled, "order_id": oid, "response": data}
                st = (order.get("status") or "").lower()
                print(f"{tag} ONLY {filled}/{count} FILLED — rest RESTING @ {price_cents}¢ "
                      f"(status={st}) → {oid}")
                return {"status": "PARTIAL" if filled > 0 else "RESTING",
                        "filled": filled, "order_id": oid, "response": data}
            print(f"{tag} REJECTED {r.status_code}: {r.text[:160]}")
            return {"status": "REJECTED", "filled": 0, "code": r.status_code, "error": r.text[:200]}
        except requests.RequestException as e:
            print(f"{tag} ERROR: {e} — reconciling (the POST may have landed)")
            # A timed-out POST may have LANDED: without this, a live resting
            # order (e.g. the maker lead) would be orphaned — unwatched,
            # uncanceled, filling later as an untracked naked leg.
            rec = self._recover_timed_out_order(ticker, body["client_order_id"],
                                                int(count), cancel_remainder=False,
                                                tag=tag)
            if rec is not None:
                return rec
            return {"status": "FAILED", "filled": 0, "error": str(e)}

    # ------------------------------------------------------------------
    def _fetch_book(self, ticker: str) -> dict:
        """REST-fetch the live order book → {"yes":{price¢:size}, "no":{…}}.

        The live API returns it under `orderbook_fp` with `yes_dollars` /
        `no_dollars` arrays of ["price$","size"] (e.g. ["0.2700","15.0"]).
        Returns {} on error (callers fail closed)."""
        try:
            r = self._session.get(f"{KALSHI_BASE}/markets/{ticker}/orderbook", timeout=6)
            if not r.ok:
                return {}
            body = r.json()
        except (requests.RequestException, ValueError, TypeError):
            return {}
        ob = body.get("orderbook_fp") or body.get("orderbook") or {}
        book = {"yes": {}, "no": {}}
        for sd in ("yes", "no"):
            for lvl in (ob.get(f"{sd}_dollars") or ob.get(sd) or []):
                try:
                    book[sd][_level_cents(lvl[0])] = float(lvl[1])
                except (TypeError, ValueError, IndexError):
                    continue
        return book

    def _best_ask_cents(self, ticker: str, side: str) -> Optional[int]:
        """Live executable ask (cents) to BUY `side`. None if that side is empty."""
        book = self._fetch_book(ticker)
        opp = book.get("yes" if side.lower() == "no" else "no") or {}
        if not opp:
            return None
        return int(round(100 - max(opp)))

    def kalshi_fillable(self, ticker: str, side: str, qty: int,
                        max_price_cents: int) -> tuple:
        """Can we BUY `qty` of `side` now at avg ≤ max_price_cents? (REST fallback
        for the gate; the live path uses the WS book.) Returns
        (ok, available_qty, best_ask_cents); fails CLOSED on an empty book/error."""
        return book_fillable(self._fetch_book(ticker), side, qty, max_price_cents)

    def place_market_buy(
        self,
        ticker: str,
        side: str,              # "yes" or "no"
        count: int,             # number of contracts
        max_price_cents: int,   # hard ceiling — never pay more than this/contract
        label: str = "",
        book_ask_cents: Optional[int] = None,  # caller-supplied live ask (WS gate)
        cancel_remainder: bool = True,         # False = leave the unfilled part RESTING
    ) -> Dict:
        """One-tap market-style BUY: a marketable LIMIT at the FULL ceiling
        (max_price_cents = ask + ARB_KALSHI_MAX_SLIP).

        We DON'T pre-check a (possibly stale/shallow) book and pre-skip — that was
        causing missed fills. Instead the ORDER ITSELF is the test: a Kalshi limit
        fills against the BEST resting asks first (price improvement), sweeping ALL
        depth up to the ceiling. So it fills as much as the live book actually
        allows right now — you pay the real (cheaper) prices; the ceiling only lets
        it reach deeper levels if needed. Anything unfilled is canceled (never
        rests). Returns the ACTUAL fill so the caller hedges to reality.

        (Safe under Kalshi-first: Poly is only bought after this returns a fill, so
        even a 0-fill here can't strand a leg.)
        """
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        price = max(1, min(99, int(round(max_price_cents))))   # ceiling = ask + max_slip
        tag = f"[kalshi {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] MARKET(buy) {count} {side.upper()} @ ≤{price}¢  ({ticker})")
            return {"status": "DRY-RUN", "filled": int(count),
                    "order": {"ticker": ticker, "side": side, "count": int(count),
                              "type": "limit",
                              ("yes_price" if side == "yes" else "no_price"): price}}

        if not self.ready:
            return {"status": "FAILED", "filled": 0, "error": "auth not ready"}

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "buy",
            "side": side,
            "count": int(count),
            "type": "limit",
            ("yes_price" if side == "yes" else "no_price"): price,
        }
        # Retry on 429 (rate limit). A 429 means the order was NOT placed, and the
        # SAME client_order_id is reused, so this is idempotent — it can never
        # double-fill, only recover a transient rate-limit that would otherwise
        # strand the Poly leg. Short backoff lets the budget refill.
        for attempt in range(KALSHI_429_RETRIES + 1):
            try:
                r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            except requests.RequestException as e:
                # TIMEOUT / network error — the order MAY have reached Kalshi and
                # could fill seconds later. DON'T assume it failed: that makes the
                # bot re-order next tick → DOUBLE position when the slow one lands.
                # Reconcile by our client_order_id; only report FAILED if it's truly
                # absent after a few seconds.
                rec = self._recover_timed_out_order(
                    ticker, body["client_order_id"], count, cancel_remainder, tag)
                if rec is not None:
                    return rec
                print(f"{tag} ERROR (timeout; order not found on reconcile): {e}")
                return {"status": "FAILED", "filled": 0, "error": str(e)}
            if r.status_code == 429 and attempt < KALSHI_429_RETRIES:
                wait = 0.4 * (attempt + 1)
                print(f"{tag} 429 rate-limited — retry {attempt+1}/{KALSHI_429_RETRIES} in {wait:.1f}s")
                time.sleep(wait)
                continue
            break

        if r.status_code in (200, 201):
            data = r.json()
            order = data.get("order") or {}
            oid = order.get("order_id") or data.get("order_id")
            filled = _filled_from_order(order, count)
            if filled >= count:
                print(f"{tag} FILLED {filled}/{count} {side.upper()} @ ≤{price}¢ → {oid}")
                return {"status": "PLACED", "filled": filled, "order_id": oid, "response": data}
            # Not all of it was available at/under the ceiling. By default cancel the
            # remainder so it can't rest and fill later at a bad time (unwind mode —
            # "both or neither"). When cancel_remainder=False (non-unwind mode) we
            # LEAVE it resting so it can still fill later and complete the pair.
            if oid and cancel_remainder:
                self.cancel_order(oid)
                note = "remainder canceled"
            else:
                note = "remainder LEFT RESTING" if oid else "no remainder"
            print(f"{tag} ONLY {filled}/{count} FILLED @ ≤{price}¢ — {note} → {oid}")
            if filled > 0:
                status = "PARTIAL"
            else:
                status = "RESTING" if (oid and not cancel_remainder) else "UNFILLED"
            return {"status": status, "filled": filled, "order_id": oid, "response": data}
        print(f"{tag} REJECTED {r.status_code}: {r.text[:160]}")
        return {"status": "REJECTED", "filled": 0, "code": r.status_code, "error": r.text[:200]}

    # ------------------------------------------------------------------
    def _find_order_by_client_id(self, ticker: str, client_order_id: str) -> Optional[Dict]:
        """Find an order WE placed, matched by our client_order_id (across all
        statuses), or None. Used to recover from a timed-out POST."""
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/orders",
                                  params={"ticker": ticker, "limit": 100}, timeout=10)
            orders = r.json().get("orders", []) if r.status_code == 200 else []
        except requests.RequestException:
            return None
        for o in orders:
            if o.get("client_order_id") == client_order_id:
                return o
        return None

    def order_filled_count(self, ticker: str, order_id: str, count: int) -> Optional[int]:
        """Contracts ACTUALLY filled so far for `order_id`. None = unknown (API
        error / not found) — the caller must never assume filled.

        Trusts only EXPLICIT evidence: a fill_count field, or unambiguous
        status semantics (executed = all; resting = initial − remaining).
        NEVER infers fills from remaining_count on any other status: a
        CANCELED order reports remaining 0, and `requested − remaining` would
        fabricate a full fill — that exact inference made the maker watcher
        buy a Poly hedge against a maker order that never filled."""
        o = None
        try:
            # By-id endpoint first — returns the order in EVERY status
            # (resting, executed, canceled), unlike the resting-orders list.
            r = self._session.get(f"{KALSHI_BASE}/portfolio/orders/{order_id}",
                                  timeout=10)
            if r.status_code == 200:
                o = (r.json() or {}).get("order") or {}
        except requests.RequestException:
            o = None
        if not o:
            try:
                r = self._session.get(f"{KALSHI_BASE}/portfolio/orders",
                                      params={"ticker": ticker, "limit": 100}, timeout=10)
                for cand in (r.json().get("orders", []) if r.status_code == 200 else []):
                    if cand.get("order_id") == order_id:
                        o = cand
                        break
            except requests.RequestException:
                return None
        if not o:
            return None
        fc = _fill_count(o)
        if fc:
            return min(int(count), fc)
        status = (o.get("status") or "").lower()
        if status == "executed":
            return int(count)
        if status == "resting":
            for ik, rk in (("initial_count", "remaining_count"),
                           ("initial_count_fp", "remaining_count_fp")):
                ic, rc = o.get(ik), o.get(rk)
                if ic is not None and rc is not None:
                    try:
                        return max(0, min(int(count),
                                          int(round(float(ic))) - int(round(float(rc)))))
                    except (TypeError, ValueError):
                        pass
            return 0
        return 0    # canceled/other with no explicit fill evidence → 0 filled

    def order_remaining(self, ticker: str, order_id: str) -> Optional[int]:
        """Contracts STILL resting (unfilled) for `order_id`. 0 = fully filled,
        None = couldn't read (API error / not found). Uses the by-id endpoint
        (returns the order even after it fills), falling back to the list."""
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/orders/{order_id}", timeout=10)
            if r.status_code == 200:
                o = (r.json() or {}).get("order") or {}
                if (o.get("status") or "").lower() == "executed":
                    return 0
                rc = o.get("remaining_count", o.get("remaining_count_fp"))
                if rc is not None:
                    return int(rc)
        except requests.RequestException:
            pass
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/orders",
                                  params={"ticker": ticker, "limit": 100}, timeout=10)
            for o in (r.json().get("orders", []) if r.status_code == 200 else []):
                if o.get("order_id") == order_id:
                    if (o.get("status") or "").lower() == "executed":
                        return 0
                    rc = o.get("remaining_count", o.get("remaining_count_fp"))
                    return int(rc) if rc is not None else None
        except requests.RequestException:
            pass
        return None

    def _recover_timed_out_order(self, ticker: str, client_order_id: str, count: int,
                                 cancel_remainder: bool, tag: str) -> Optional[Dict]:
        """After a timed-out POST, poll Kalshi (by our client_order_id) for a few
        seconds to learn whether the order ACTUALLY landed — so the bot doesn't
        re-order and double up. Returns a normal result dict if found, else None
        (treated as truly-not-placed)."""
        for _ in range(5):                      # ~5s reconcile window
            time.sleep(1.0)
            o = self._find_order_by_client_id(ticker, client_order_id)
            if o is None:
                continue
            oid = o.get("order_id")
            filled = _filled_from_order(o, count)
            if filled >= count:
                print(f"{tag} RECOVERED: timed-out order DID land — FILLED {filled}/{count} → {oid}")
                return {"status": "PLACED", "filled": filled, "order_id": oid,
                        "response": {"order": o}}
            # Landed but resting/partial — handle the remainder per mode.
            if oid and cancel_remainder:
                self.cancel_order(oid)
            print(f"{tag} RECOVERED: timed-out order landed, {filled}/{count} (resting) → {oid}")
            status = "PARTIAL" if filled > 0 else ("RESTING" if (oid and not cancel_remainder) else "UNFILLED")
            return {"status": status, "filled": filled, "order_id": oid, "response": {"order": o}}
        return None

    # ------------------------------------------------------------------
    def place_market_sell(self, ticker: str, side: str, count: int,
                          min_price_cents: int = 1, label: str = "") -> Dict:
        """SELL `count` of `side` we already hold, via a marketable limit at
        ≥ min_price (default 1¢ → crosses all resting bids and fills at the best
        bid). Used to UNWIND a naked Kalshi leg when the paired Poly leg failed.
        Returns filled_size = contracts sold."""
        side = side.lower()
        assert side in ("yes", "no"), "side must be 'yes' or 'no'"
        price = max(1, min(99, int(round(min_price_cents))))
        tag = f"[kalshi {label}]".strip()

        if self.dry_run:
            print(f"{tag} [DRY-RUN] SELL {count} {side.upper()} @ ≥{price}¢  ({ticker})")
            return {"status": "DRY-RUN", "filled": int(count)}
        if not self.ready:
            return {"status": "FAILED", "filled": 0, "error": "auth not ready"}

        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "action": "sell",
            "side": side,
            "count": int(count),
            "type": "limit",
            ("yes_price" if side == "yes" else "no_price"): price,
        }
        for attempt in range(KALSHI_429_RETRIES + 1):
            try:
                r = self._session.post(f"{KALSHI_BASE}/portfolio/orders", json=body, timeout=8)
            except requests.RequestException as e:
                print(f"{tag} SELL ERROR: {e}")
                return {"status": "FAILED", "filled": 0, "error": str(e)}
            if r.status_code == 429 and attempt < KALSHI_429_RETRIES:
                time.sleep(0.4 * (attempt + 1))
                continue
            break

        if r.status_code in (200, 201):
            data = r.json()
            order = data.get("order") or {}
            oid = order.get("order_id") or data.get("order_id")
            sold = _filled_from_order(order, count)
            if sold < count and oid:
                self.cancel_order(oid)
            print(f"{tag} SOLD {sold}/{count} {side.upper()} (unwind, ≥{price}¢) → {oid}")
            return {"status": "PLACED" if sold >= count else ("PARTIAL" if sold > 0 else "UNFILLED"),
                    "filled": sold, "order_id": oid, "response": data}
        print(f"{tag} SELL REJECTED {r.status_code}: {r.text[:160]}")
        return {"status": "REJECTED", "filled": 0, "code": r.status_code, "error": r.text[:200]}

    # ------------------------------------------------------------------
    def cancel_order(self, order_id: str) -> bool:
        """Cancel a resting order so an unfilled hedge can't fill later at a bad
        time. Returns True on success."""
        if not order_id or self.dry_run or not self.ready:
            return False
        try:
            r = self._session.delete(f"{KALSHI_BASE}/portfolio/orders/{order_id}", timeout=8)
            ok = r.status_code in (200, 201, 202, 204)
            print(f"[kalshi cancel] {order_id} → {'OK' if ok else r.status_code}")
            return ok
        except requests.RequestException:
            return False

    def cancel_resting(self, ticker: str) -> int:
        """Cancel EVERY still-resting (unfilled) order for `ticker` so none can
        fill later and strand a leg. Returns how many were canceled.

        Used as a backstop after a leg fails/under-fills: place_market_buy already
        cancels its OWN remainder, but if that cancel timed out — or the order id
        was lost to a request error (the order reached Kalshi but the response
        didn't) — this sweeps the book clean by ticker regardless."""
        if self.dry_run or not self.ready:
            return 0
        try:
            r = self._session.get(f"{KALSHI_BASE}/portfolio/orders",
                                  params={"ticker": ticker, "status": "resting", "limit": 100},
                                  timeout=8)
            orders = r.json().get("orders", []) if r.status_code == 200 else []
        except requests.RequestException:
            return 0
        canceled = 0
        for o in orders:
            oid = o.get("order_id")
            if oid and self.cancel_order(oid):
                canceled += 1
        if canceled:
            print(f"[kalshi cancel-resting] {ticker} → canceled {canceled} resting order(s)")
        return canceled


# ---------------------------------------------------------------------------
# Fee estimate (Kalshi trading fee schedule)
# ---------------------------------------------------------------------------

import math


def _fill_count(order: Dict) -> int:
    """Contracts actually filled, from a Kalshi order object. A resting (unfilled)
    limit reports 0 even though the POST returned 200."""
    for k in ("fill_count", "fill_count_fp"):
        v = order.get(k)
        if v is not None:
            try:
                return int(round(float(v)))
            except (TypeError, ValueError):
                pass
    return 0


def _filled_from_order(order: Dict, requested: int) -> int:
    """Contracts filled by a marketable order, from the create response.

    A fully-matched order comes back with status "executed" (and often no
    fill_count field); a resting/partial one carries fill_count or a
    remaining_count. Read whichever is present, conservatively."""
    status = (order.get("status") or "").lower()
    if status == "executed":
        return int(requested)
    fc = _fill_count(order)
    if fc:
        return min(int(requested), fc)
    for k in ("remaining_count", "remaining_count_fp"):
        v = order.get(k)
        if v is not None:
            try:
                return max(0, int(requested) - int(round(float(v))))
            except (TypeError, ValueError):
                pass
    return 0


def estimate_fee_cents(price_cents: int, count: int) -> int:
    """Kalshi trading fee ≈ ceil(0.07 × count × P × (1−P)) in cents, P in dollars."""
    p = max(0, min(100, price_cents)) / 100.0
    return math.ceil(0.07 * count * p * (1 - p) * 100)
