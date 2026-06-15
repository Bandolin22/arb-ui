"""Typed catalog of every .env setting, grouped for the Settings UI.

Help text is condensed from .env.example. `requires_restart` flags values the bot
reads once at startup (most of them). The frontend renders the form from this list,
so adding a new variable is a one-line change here.
"""

from __future__ import annotations

# (key, group, type, default, help, requires_restart, unit, options/min/max)
# type ∈ number|enum|bool|text|secret|textarea
F = lambda key, group, type, default, help, restart=True, unit="", options=None, mn=None, mx=None, secret=None: {  # noqa: E731
    "key": key,
    "group": group,
    "type": type,
    "value": default,
    "help": help,
    "requires_restart": restart,
    "unit": unit,
    "options": options,
    "min": mn,
    "max": mx,
    "is_secret": (type == "secret") if secret is None else secret,
}

SCHEMA = [
    # ── Credentials ───────────────────────────────────────────────────────────
    F("KALSHI_KEY_ID", "Credentials", "text", "", "Kalshi API key UUID (Settings → API Keys)."),
    F("KALSHI_PRIVATE_KEY_PATH", "Credentials", "text", "", "Path to the Kalshi PKCS#8 RSA private key PEM (recommended over inline)."),
    F("KALSHI_PRIVATE_KEY", "Credentials", "textarea", "", "Inline Kalshi PEM — paste the whole key including the BEGIN/END lines. Or leave blank and use the path above.", secret=True),
    F("PK", "Credentials", "secret", "", "Polygon wallet private key (0x…) holding USDC. Stored as a secret."),
    F("FUNDER_ADDRESS", "Credentials", "text", "", "Funding/proxy address for email/magic wallets; blank for a plain EOA."),
    F("SIGNATURE_TYPE", "Credentials", "enum", "3", "0=EOA, 1=Polymarket proxy, 2=Gnosis safe, 3=EIP-1271 smart-contract wallet.", options=["0", "1", "2", "3"]),
    F("CLOB_API_KEY", "Credentials", "secret", "", "Polymarket CLOB L2 key. Blank = auto-derived from PK on first run."),
    F("CLOB_SECRET", "Credentials", "secret", "", "Polymarket CLOB secret. Blank = auto-derived."),
    F("CLOB_PASS_PHRASE", "Credentials", "secret", "", "Polymarket CLOB passphrase. Blank = auto-derived."),

    # ── Coins & monitor ───────────────────────────────────────────────────────
    F("ARB_COINS", "Coins & monitor", "text", "btc", "Coins to trade (csv). Available: btc,eth,xrp,sol,doge,bnb,hype."),
    F("MARKET_LIMIT", "Coins & monitor", "number", "5", "Max markets shown per platform.", restart=False),
    F("ARB_REFRESH_SECS", "Coins & monitor", "number", "1.0", "Seconds between display redraws.", restart=False, unit="s"),
    F("ARB_DISPLAY", "Coins & monitor", "enum", "auto", "Terminal display mode (cosmetic).", restart=False, options=["auto", "live", "plain"]),
    F("ARB_ALT_SCREEN", "Coins & monitor", "bool", "0", "Use the terminal alternate screen.", restart=False),
    F("ARB_DIVERGENCE_PCT", "Coins & monitor", "number", "4.0", "On-screen divergence alert threshold.", restart=False, unit="%"),

    # ── Core edge & sizing ────────────────────────────────────────────────────
    F("ARB_EDGE", "Core edge & sizing", "number", "0.05", "Min guaranteed profit/contract to fire (1−W).", unit="$", mn=0, mx=1),
    F("ARB_EDGE_GAP_K", "Core edge & sizing", "number", "0.001", "Raise required edge per $ of start-gap (0=fixed)."),
    F("ARB_EDGE_MAX", "Core edge & sizing", "number", "0.15", "Cap on the dynamically-raised edge.", unit="$"),
    F("ARB_EDGE_CAP", "Core edge & sizing", "number", "0.10", "Skip entries whose edge exceeds this (settlement-disagreement signal). 0=off.", unit="$"),
    F("ARB_LEAD", "Core edge & sizing", "enum", "box", "Strategy / lead policy.", options=["auto", "higher", "lower", "both", "box", "poly", "kalshi"]),
    F("ARB_CONTRACTS", "Core edge & sizing", "number", "4", "Fixed hedge size when ARB_BET_USDC=0.", mn=1),
    F("ARB_BET_USDC", "Core edge & sizing", "number", "0", "If >0, size the cover leg by USD (overrides ARB_CONTRACTS).", unit="$"),
    F("ARB_MAX_ORDERS", "Core edge & sizing", "number", "4", "Per-window cap: completed pairs (non-box) or opens (box).", mn=1),

    # ── Execution ─────────────────────────────────────────────────────────────
    F("ARB_ORDER_MODE", "Execution", "enum", "kalshi_first", "How the two legs are placed.", options=["parallel", "kalshi_first", "poly_first"]),
    F("ARB_SLIPPAGE", "Execution", "number", "0.02", "Order price = ask + this buffer (lead leg).", unit="$"),
    F("ARB_COVER_SLIPPAGE", "Execution", "number", "0.04", "Buffer floor for the completing (second) leg.", unit="$"),
    F("ARB_KALSHI_MARKET", "Execution", "bool", "1", "1=marketable limit that fills now & cancels remainder; 0=plain limit."),
    F("ARB_KALSHI_MAX_SLIP", "Execution", "number", "0.05", "Ceiling for the Kalshi market fill = ask + this.", unit="$"),
    F("ARB_UNWIND_NAKED", "Execution", "bool", "1", "Sell back an orphan leg if only one side fills."),
    F("ARB_UNWIND_WAIT_SECS", "Execution", "number", "300", "Watch a resting Kalshi order this long before unwinding the naked Poly.", unit="s"),
    F("ARB_UNWIND_WAIT_POLL", "Execution", "number", "3", "Poll interval while watching for the Kalshi fill.", unit="s"),

    # ── Kalshi maker ──────────────────────────────────────────────────────────
    F("ARB_KALSHI_MAKER", "Kalshi maker", "bool", "0", "Rest a post-only bid inside the spread instead of crossing (kalshi_first only)."),
    F("ARB_MAKER_FEE", "Kalshi maker", "number", "0", "Maker fee used in the edge math.", unit="$"),
    F("ARB_MAKER_WAIT_SECS", "Kalshi maker", "number", "20", "Cancel the resting maker bid after this long.", unit="s"),
    F("ARB_MAKER_IMPROVE", "Kalshi maker", "number", "0.01", "Improvement over best bid (capped 1¢ below ask).", unit="$"),

    # ── Box mode ──────────────────────────────────────────────────────────────
    F("ARB_BOX_MAX_OPEN", "Box mode", "number", "12", "Hard cap on one-sided contracts before the box must complete."),
    F("ARB_BOX_SAFE_MARGIN", "Box mode", "number", "120", "$ distance (at 60s, vol-scaled) BTC must clear the band to raise the cap. 0=off.", unit="$"),
    F("ARB_BOX_SAFE_SECS", "Box mode", "number", "300", "Only apply the safe boost inside this many secs of close.", unit="s"),
    F("ARB_BOX_MAX_OPEN_SAFE", "Box mode", "number", "18", "Raised one-sided cap when the split risk is ~0."),
    F("ARB_BOX_SAFE_YES", "Box mode", "number", "0.80", "Both venues' YES must price the implied outcome ≥ this before boosting. 0=skip.", unit="$"),
    F("ARB_BOX_FORCE_COMPLETE_SECS", "Box mode", "number", "150", "Start defensive hedge / stop new opens this long before close.", unit="s"),
    F("ARB_BOX_HEDGE_MAX_LEG", "Box mode", "number", "0.90", "Skip completing a leg priced above this.", unit="$"),
    F("ARB_BOX_FORCE_MAX_COST", "Box mode", "number", "1.08", "Defensive completion pair must cost ≤ this (owning all 4 pays $2).", unit="$"),
    F("ARB_BOX_HEDGE_MARGIN", "Box mode", "number", "0.15", "Only hedge when outcome in doubt; skip if both YES decisively same side."),
    F("ARB_BOX_EXIT_SELL", "Box mode", "bool", "1", "On gap reversal, SELL the held pair instead of buying the completing one."),
    F("ARB_BOX_EXIT_GIVEUP", "Box mode", "number", "0.02", "Fall back to buy-complete if the sell is worse by more than this $/ct.", unit="$"),
    F("ARB_PANIC_SELL_DIFF", "Box mode", "number", "0.3", "Adverse YES gap that triggers a panic-sell near close. 0=off.", unit="$"),
    F("ARB_PANIC_SELL_SECS", "Box mode", "number", "60", "Only panic-sell inside this many secs of close.", unit="s"),

    # ── Guards & circuit breaker ──────────────────────────────────────────────
    F("ARB_DAY_MAX_DISAGREE", "Guards & circuit breaker", "number", "2", "Halt new entries after this many window-disagreements in an ET day. 0=off."),
    F("ARB_DAY_MAX_LOSS", "Guards & circuit breaker", "number", "15", "Halt new entries when the day's realized P&L hits −$X. 0=off.", unit="$"),
    F("ARB_AVOID_MIN", "Guards & circuit breaker", "number", "0.49", "Skip if either leg price ≥ this (avoid-band low).", unit="$"),
    F("ARB_AVOID_MAX", "Guards & circuit breaker", "number", "0.51", "Skip if either leg price ≤ this (avoid-band high).", unit="$"),
    F("ARB_MAX_STRIKE_DIFF", "Guards & circuit breaker", "number", "30", "Skip when the two start references diverge by more than this $. 0=off.", unit="$"),
    F("ARB_NEAR_EXPIRY_SECS", "Guards & circuit breaker", "number", "40", "No entry within N secs of window close.", unit="s"),
    F("ARB_MIN_AGE_SECS", "Guards & circuit breaker", "number", "40", "No entry in the first N secs of a window.", unit="s"),
    F("ARB_MIN_POLY_VOLUME", "Guards & circuit breaker", "number", "500", "Skip Poly markets thinner than this (USDC, from trade tape).", unit="$"),
    F("ARB_MIN_POLY_LIQUIDITY", "Guards & circuit breaker", "number", "1000", "Poly book-depth floor ($). 0=off.", unit="$"),
    F("ARB_MIN_KALSHI_VOLUME", "Guards & circuit breaker", "number", "300", "Skip Kalshi markets thinner than this (contracts)."),
    F("ARB_MAX_STALENESS", "Guards & circuit breaker", "number", "3", "Skip if the Poly price hasn't updated within N secs.", unit="s"),
    F("ARB_POLY_FEE", "Guards & circuit breaker", "number", "0.0", "Poly fee used in the edge math."),
    F("ARB_KALSHI_FEE", "Guards & circuit breaker", "number", "0.07", "Kalshi taker fee reference."),
]

SECRET_KEYS = {f["key"] for f in SCHEMA if f["is_secret"]}
