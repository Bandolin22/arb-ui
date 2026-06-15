"""Standalone Polymarket balance probe.

Run with a Python that has the `py_clob_client_v2` fork (e.g. the bot's venv) and the
project root on PYTHONPATH. Credentials come from environment variables (set by the
caller). Prints exactly one JSON line to stdout: {"ok", "usdc", "error", "creds"}.

The PolyOrderClient prints derived CLOB creds to stdout on first run, so we redirect
its stdout into a buffer and emit only our JSON on the real stdout.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys


def main() -> None:
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            from polymarket_orders import PolyOrderClient

            # The bot builds the client via from_env() (derives CLOB creds from PK);
            # the bare constructor leaves it unbuilt (ready=False).
            client = PolyOrderClient.from_env(dry_run=True)
            bal = client.get_balance_usdc()
            # Surface derived CLOB creds so the caller can cache them (skip re-deriving).
            creds = {}
            for attr in ("api_key", "_api_key"):
                v = getattr(client, attr, None)
                if v:
                    creds["CLOB_API_KEY"] = str(v)
                    break
        if bal is None:
            print(json.dumps({"ok": False, "usdc": None,
                              "error": "client returned no balance — check PK / FUNDER_ADDRESS / "
                                       "SIGNATURE_TYPE / CLOB creds", "creds": {}}))
        else:
            print(json.dumps({"ok": True, "usdc": bal, "error": None, "creds": creds}))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "usdc": None, "error": (str(e) or repr(e))[:240], "creds": {}}))


if __name__ == "__main__":
    main()
