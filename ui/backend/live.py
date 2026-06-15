"""Real account balances for the dashboard.

Kalshi  : signed GET /portfolio/balance (replicates the bot's RSA-PSS auth scheme
          from kalshi_client._KalshiRSAAuth).
Poly    : on-chain USDC.e balanceOf(FUNDER_ADDRESS) via a public Polygon RPC — the
          collateral token Polymarket uses. (Reading on-chain avoids pulling the
          heavy py_clob_client_v2 fork into this sidecar; it matches the spendable
          collateral for proxy / smart-contract wallets.)

Results are cached briefly so hitting the dashboard doesn't hammer the APIs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Dict, Optional, Tuple

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

# Project root (where polymarket_orders.py lives) = ui/backend/../..
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PROBE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poly_balance_probe.py")
# Python interpreters to try for the authoritative Poly balance (need py_clob_client_v2).
_PY_CANDIDATES = [
    os.environ.get("ARB_POLY_PYTHON", ""),
    sys.executable,
    "/Users/a1/Desktop/arb/.venv/bin/python",
    "/Users/a1/Desktop/risk_bot/.venv/bin/python",
]
_poly_python: object = "uninit"  # cached interpreter path, None if none found


def _find_poly_python() -> Optional[str]:
    global _poly_python
    if _poly_python != "uninit":
        return _poly_python  # type: ignore[return-value]
    _poly_python = None
    for py in _PY_CANDIDATES:
        if not py or not os.path.exists(py):
            continue
        try:
            r = subprocess.run([py, "-c", "import py_clob_client_v2"],
                               capture_output=True, timeout=20)
            if r.returncode == 0:
                _poly_python = py
                break
        except Exception:
            continue
    return _poly_python  # type: ignore[return-value]

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
# Public Polygon JSON-RPC endpoints, tried in order (polygon-rpc.com now 401s default
# clients). First that answers wins.
POLYGON_RPCS = [
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon.llamarpc.com",
    "https://1rpc.io/matic",
    "https://polygon-rpc.com",
]
# Polymarket collateral on Polygon: bridged USDC.e (primary) + native USDC (fallback).
USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_NATIVE = "0x3c499c542cEF5E3811e1192ce70d8cc03d5c3359"
_UA = "arb-bot-ui/1.0"

CACHE_SECS = 20.0


def _normalize_pem(s: str) -> bytes:
    """Accept a PEM whether multi-line, '\\n'-escaped, or pasted as a single line
    (a single-line input strips the real newlines). Re-wrap the base64 body so
    cryptography can load it."""
    s = s.strip()
    if "\\n" in s:
        s = s.replace("\\n", "\n")
    if "\n" in s and "-----BEGIN" in s:
        return s.encode("utf-8")  # already well-formed
    m = re.match(r"(-----BEGIN [A-Z0-9 ]+-----)(.*?)(-----END [A-Z0-9 ]+-----)",
                 s.replace("\n", " "))
    if not m:
        return s.encode("utf-8")
    header, body, footer = m.group(1), re.sub(r"\s+", "", m.group(2)), m.group(3)
    wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"{header}\n{wrapped}\n{footer}\n".encode("utf-8")


class LiveBalances:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session = requests.Session()
        self._cache: Dict[str, Optional[float]] = {"poly": None, "kalshi": None}
        self._err: Dict[str, Optional[str]] = {"poly": None, "kalshi": None}
        self._last = 0.0

    # ── Kalshi ────────────────────────────────────────────────────────────────
    def _kalshi(self, cfg: Dict[str, str]) -> Tuple[Optional[float], Optional[str]]:
        key_id = (cfg.get("KALSHI_KEY_ID") or "").strip()
        pem = (cfg.get("KALSHI_PRIVATE_KEY") or "").strip()
        path = (cfg.get("KALSHI_PRIVATE_KEY_PATH") or "").strip()
        if not key_id:
            return None, "no KALSHI_KEY_ID set"
        if not pem and not path:
            return None, "no Kalshi private key set"
        try:
            if pem:
                pem_bytes = _normalize_pem(pem)
            else:
                with open(path, "rb") as f:
                    pem_bytes = f.read()
            pk = serialization.load_pem_private_key(pem_bytes, password=None)
            ts = str(int(time.time() * 1000))
            req_path = "/trade-api/v2/portfolio/balance"
            msg = f"{ts}GET{req_path}".encode("utf-8")
            sig = pk.sign(
                msg,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
                hashes.SHA256(),
            )
            headers = {
                "KALSHI-ACCESS-KEY": key_id,
                "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            }
            r = self._session.get(f"{KALSHI_BASE}/portfolio/balance", headers=headers, timeout=8)
            if r.status_code == 401:
                return None, "401 unauthorized — check key id / private key"
            r.raise_for_status()
            cents = r.json().get("balance")
            return (cents / 100.0 if cents is not None else None), None
        except FileNotFoundError:
            return None, f"key file not found: {path}"
        except Exception as e:  # noqa: BLE001
            return None, str(e)[:160]

    # ── Polymarket ────────────────────────────────────────────────────────────
    def _balance_of(self, token: str, addr: str) -> Tuple[Optional[int], Optional[str]]:
        """eth_call balanceOf(addr) on `token`, trying each RPC until one answers."""
        data = "0x70a08231" + addr[2:].lower().rjust(64, "0")
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                   "params": [{"to": token, "data": data}, "latest"]}
        last_err = None
        for rpc in POLYGON_RPCS:
            try:
                r = self._session.post(rpc, json=payload, timeout=8,
                                       headers={"User-Agent": _UA, "Content-Type": "application/json"})
                if r.status_code != 200:
                    last_err = f"{r.status_code} from {rpc.split('//')[1]}"
                    continue
                res = r.json().get("result")
                if res and res != "0x":
                    return int(res, 16), None
                last_err = "empty result"
            except Exception as e:  # noqa: BLE001
                last_err = str(e)[:80]
        return None, last_err

    def _poly_via_client(self, cfg: Dict[str, str]) -> Tuple[Optional[float], Optional[str], bool]:
        """Authoritative balance from the bot's PolyOrderClient (CLOB collateral),
        run in a subprocess against a venv that has py_clob_client_v2.
        Returns (usdc, error, available) — available=False means fall back to on-chain."""
        py = _find_poly_python()
        if not py or not os.path.exists(_PROBE):
            return None, None, False
        env = os.environ.copy()
        for k in ("PK", "FUNDER_ADDRESS", "SIGNATURE_TYPE",
                  "CLOB_API_KEY", "CLOB_SECRET", "CLOB_PASS_PHRASE"):
            env[k] = cfg.get(k, "") or ""
        env["PYTHONPATH"] = _PROJECT_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        try:
            r = subprocess.run([py, _PROBE], env=env, cwd=_PROJECT_ROOT,
                               capture_output=True, text=True, timeout=45)
        except subprocess.TimeoutExpired:
            return None, "poly client timed out (45s)", True
        except Exception as e:  # noqa: BLE001
            return None, str(e)[:160], True
        jline = next((l for l in reversed(r.stdout.splitlines()) if l.strip().startswith("{")), None)
        if not jline:
            return None, (r.stderr.strip()[-180:] or "no output from poly client"), True
        try:
            d = json.loads(jline)
        except Exception:
            return None, "could not parse poly client output", True
        if d.get("ok"):
            return d.get("usdc"), None, True
        return None, d.get("error", "poly client error"), True

    def _poly(self, cfg: Dict[str, str]) -> Tuple[Optional[float], Optional[str]]:
        addr = (cfg.get("FUNDER_ADDRESS") or "").strip()
        if not (cfg.get("PK") or addr):
            return None, "set PK / FUNDER_ADDRESS to read the Poly balance"

        # 1) Authoritative: the bot's CLOB client (matches what the bot trades with).
        usdc, err, available = self._poly_via_client(cfg)
        if available:
            return usdc, err

        # 2) Fallback: on-chain USDC.e (then native) balanceOf(FUNDER_ADDRESS).
        if not addr:
            return None, "poly client unavailable; set FUNDER_ADDRESS for the on-chain fallback"
        if not addr.startswith("0x") or len(addr) != 42:
            return None, "FUNDER_ADDRESS is not a valid 0x address"
        raw, rerr = self._balance_of(USDC_E, addr)
        if raw is None:
            return None, rerr or "no balance from any Polygon RPC"
        if raw == 0:
            raw_n, _ = self._balance_of(USDC_NATIVE, addr)
            if raw_n:
                raw = raw_n
        return raw / 1_000_000.0, None

    # ── Public ────────────────────────────────────────────────────────────────
    def get(self, cfg: Dict[str, str], force: bool = False) -> Tuple[Dict[str, Optional[float]], Dict[str, Optional[str]]]:
        with self._lock:
            now = time.time()
            if not force and (now - self._last) < CACHE_SECS and self._last > 0:
                return dict(self._cache), dict(self._err)
            pv, pe = self._poly(cfg)
            kv, ke = self._kalshi(cfg)
            self._cache = {"poly": pv, "kalshi": kv}
            self._err = {"poly": pe, "kalshi": ke}
            self._last = now
            return dict(self._cache), dict(self._err)


live_balances = LiveBalances()
