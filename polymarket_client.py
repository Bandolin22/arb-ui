"""
PolyMarket API client — BTC 15-minute updown market monitoring.

Price source:
  Gamma API (gamma-api.polymarket.com) is used ONLY for market discovery
  (event slug, condition ID, expiry). Its outcomePrices field is STALE and
  must NOT be used for live price display.

  Real-time prices come from the CLOB API (clob.polymarket.com):
    GET /markets/{condition_id} → tokens[].price  (AMM mid-price, what the
                                                    website shows)

  The CLOB order-book bid/ask is intentionally ignored — PolyMarket routes
  most volume through its AMM, leaving the limit-order book nearly empty with
  extreme bid/ask spreads that do not represent the true market price.

Discovery:
  1. Exact slug:  btc-updown-15m-{window_start_unix}
  2. Fallback:    tag_id=102127 + end_date window ±3 min around 15m boundary
"""

from __future__ import annotations

import json
import requests
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE  = "https://clob.polymarket.com"
POLY_WEB   = "https://polymarket.com/event"

UPDOWN_TAG_ID = 102127

_session = requests.Session()
_session.headers.update({"User-Agent": "arb-monitor/1.0"})
_session.mount("https://", requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_btc_15m_markets(limit: int = 10) -> List[Dict]:
    """Return currently live BTC 15-minute updown markets (no prices yet).

    Prices are populated separately by refresh_clob_prices().
    """
    markets = _fetch_by_exact_slug()
    if not markets:
        markets = _fetch_by_tag_window()
    return markets[:limit]


def refresh_clob_prices(market: Dict) -> None:
    """Fetch real-time UP and DOWN prices from the CLOB and update in-place.

    Uses GET /markets/{condition_id} which returns the AMM mid-price for each
    token — identical to what polymarket.com displays.
    """
    condition_id = market.get("id")
    if not condition_id:
        return

    try:
        resp = _session.get(
            f"{CLOB_BASE}/markets/{condition_id}",
            headers={"Cache-Control": "no-cache"},
            timeout=5,
        )
        resp.raise_for_status()
        tokens: List[Dict] = resp.json().get("tokens", [])
    except Exception:
        return

    up_tok   = next((t for t in tokens if t.get("outcome") == "Up"),   None)
    down_tok = next((t for t in tokens if t.get("outcome") == "Down"), None)

    if up_tok:
        market["yes_price"] = _to_float(up_tok.get("price"))
    if down_tok:
        market["no_price"] = _to_float(down_tok.get("price"))

    market["yes_token_id"]  = up_tok.get("token_id")   if up_tok   else None
    market["no_token_id"]   = down_tok.get("token_id") if down_tok else None


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------

def _next_15m_boundary() -> datetime:
    now    = datetime.now(timezone.utc)
    minute = ((now.minute // 15) + 1) * 15
    base   = now.replace(second=0, microsecond=0)
    if minute >= 60:
        return (base + timedelta(hours=1)).replace(minute=0)
    return base.replace(minute=minute)


def _window_start_ts() -> int:
    boundary = _next_15m_boundary()
    return int((boundary - timedelta(minutes=15)).timestamp())


def _fetch_by_exact_slug() -> List[Dict]:
    ts   = _window_start_ts()
    slug = f"btc-updown-15m-{ts}"
    try:
        resp = _session.get(f"{GAMMA_BASE}/events", params={"slug": slug}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []

    if not isinstance(data, list):
        return []

    markets = []
    for event in data:
        for raw in event.get("markets") or []:
            m_slug = (raw.get("slug") or "").lower()
            if "updown-15m-" not in m_slug or "btc" not in m_slug:
                continue
            if raw.get("active") is not True or raw.get("closed") is not False:
                continue
            markets.append(_parse_market(raw, event))
    return markets


def _fetch_by_tag_window() -> List[Dict]:
    boundary = _next_15m_boundary()
    end_min  = (boundary - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_max  = (boundary + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        resp = _session.get(
            f"{GAMMA_BASE}/events",
            params={
                "tag_id":       UPDOWN_TAG_ID,
                "related_tags": "true",
                "active":       "true",
                "closed":       "false",
                "end_date_min": end_min,
                "end_date_max": end_max,
                "limit":        20,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []

    if not isinstance(data, list):
        return []

    markets = []
    for event in data:
        for raw in event.get("markets") or []:
            m_slug = (raw.get("slug") or "").lower()
            if "updown-15m-" not in m_slug or "btc" not in m_slug:
                continue
            if raw.get("active") is not True or raw.get("closed") is not False:
                continue
            markets.append(_parse_market(raw, event))
    return markets


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _to_float(value) -> Optional[float]:
    try:
        return round(float(value), 4) if value is not None else None
    except (ValueError, TypeError):
        return None


def _parse_market(raw: Dict, event: Dict) -> Dict:
    event_slug = event.get("slug", "")
    return {
        "platform":     "PolyMarket",
        "id":           raw.get("conditionId", ""),
        "question":     raw.get("question", ""),
        "event_slug":   event_slug,
        "market_slug":  raw.get("slug", ""),
        "url":          f"{POLY_WEB}/{event_slug}" if event_slug else "",
        # Prices are NOT read from Gamma (stale). Populated by refresh_clob_prices().
        "yes_price":    None,   # UP  token AMM price
        "no_price":     None,   # DOWN token AMM price
        "yes_token_id": None,
        "no_token_id":  None,
        "volume":       raw.get("volume"),
        "end_date":     raw.get("endDate", ""),
    }
