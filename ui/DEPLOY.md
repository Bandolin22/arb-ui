# Deploying ZeroBeta to a Linux server

This deploys the ZeroBeta UI (FastAPI backend that also serves the built React UI and
spawns the trader/sampler subprocesses) to a Linux host **without using port 80**
(another FastAPI app already owns it).

> ⚠️ **Read this first — security.** This UI stores **private keys** (Polygon `PK`,
> Kalshi PEM) and can **place real orders** in live mode. Do **not** expose it on the
> open internet without protection. The backend binds to **`127.0.0.1`** by default
> for exactly this reason. The safest way to reach it remotely is an **SSH tunnel**
> (Option A below) — no public port, no exposed keys. Only use a public reverse proxy
> (Option B) if you add **TLS + authentication + an IP allowlist**.

---

## 0. Architecture recap

- **One process** (`ui/backend/main.py`, uvicorn) serves the API **and** the built
  frontend from `ui/frontend/dist` — so you only need one port for the whole UI.
- That process **spawns** `trader.py` / `sampler.py` as subprocesses using a Python
  that has the bot deps. Run the backend under that same venv and it "just works"
  (the subprocesses inherit `sys.executable`).
- Default bind: **`127.0.0.1:8787`** (override with `ZB_HOST` / `ZB_PORT`). 8787 never
  clashes with the `:80` app.

## Prerequisites

- Linux host with **Python 3.11**, **Node 18+** (to build the frontend once), `git`.
- The bot's market/order code (this repo root) + the `ui/` folder on the server.
- For **live Poly orders / authoritative Poly balance**: the `py_clob_client_v2`
  fork (not on PyPI — see Step 2). *Dry-run and monitoring work without it* (Poly
  balance falls back to on-chain, Poly fills are simulated).

---

## Step 1 — Get the code on the server

```bash
sudo mkdir -p /opt/zerobeta && sudo chown "$USER" /opt/zerobeta
# copy this whole repo (project root + ui/) to /opt/zerobeta, e.g.:
rsync -av --exclude node_modules --exclude '.venv' --exclude '*.db*' \
      ./ user@server:/opt/zerobeta/
# (or: git clone <your repo> /opt/zerobeta)
cd /opt/zerobeta
```

## Step 2 — Python venv + dependencies

Use **one venv** for everything (backend + bot), so the spawned trader/sampler use it
automatically.

```bash
cd /opt/zerobeta
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip

# UI backend deps + balance/feed deps:
pip install -r ui/backend/requirements.txt          # fastapi, uvicorn, pydantic
pip install requests cryptography websockets python-dotenv rich

# Bot deps EXCEPT the fork (the fork line in requirements.txt is not on PyPI):
grep -v '^py_clob_client_v2' requirements.txt | pip install -r /dev/stdin || true
```

**The `py_clob_client_v2` fork** (only needed for **live** Poly orders / exact Poly
balance — skip for dry-run/monitoring):

```bash
# Option 1: install from the source you used on your dev machine
pip install /path/to/py_clob_client_v2          # a folder or wheel
# Option 2: vendor the package dir, then install its runtime deps
cp -R /path/to/py_clob_client_v2 .venv/lib/python3.11/site-packages/
pip install "eth-account" "py-order-utils" "httpx[http2]"
```

Verify the bot modules import under this venv:

```bash
PYTHONPATH=/opt/zerobeta python -c "import polymarket_client, kalshi_client, arbitrage; print('bot imports OK')"
```

## Step 3 — Build the frontend (once)

```bash
cd /opt/zerobeta/ui/frontend
npm ci
npm run build            # emits ui/frontend/dist, which the backend serves
```

You don't need Node running after this — `dist/` is static. Rebuild only when the UI
changes.

## Step 4 — Configuration

Credentials are entered through the **Settings** screen (stored in `ui/backend/arb.db`),
so you usually don't need a `.env`. Environment knobs for deployment:

| Var | Purpose | Example |
|---|---|---|
| `ZB_HOST` | bind address (keep `127.0.0.1` unless using Option C) | `127.0.0.1` |
| `ZB_PORT` | UI port (any free port ≠ 80) | `8787` |
| `ARB_UI_DB` | SQLite path (default `ui/backend/arb.db`) | `/opt/zerobeta/ui/backend/arb.db` |
| `ARB_POLY_PYTHON` | Python for trader/sampler if not the backend's own | `/opt/zerobeta/.venv/bin/python` |

Because the backend runs under the all-in-one venv, the trader/sampler inherit it —
`ARB_POLY_PYTHON` is only needed if you run the backend under a *different* interpreter.

## Step 5 — Run it as a service (systemd)

`/etc/systemd/system/zerobeta.service`:

```ini
[Unit]
Description=ZeroBeta UI
After=network.target

[Service]
User=YOUR_USER
WorkingDirectory=/opt/zerobeta/ui/backend
Environment=ZB_HOST=127.0.0.1
Environment=ZB_PORT=8787
Environment=ARB_UI_DB=/opt/zerobeta/ui/backend/arb.db
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/zerobeta/.venv/bin/python /opt/zerobeta/ui/backend/main.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now zerobeta
sudo systemctl status zerobeta          # should be active (running)
curl -s http://127.0.0.1:8787/api/health   # {"ok":true,...}
journalctl -u zerobeta -f                # live logs
```

The UI is now running on `127.0.0.1:8787`. Pick how to reach it:

---

## Step 6 — Access (choose ONE)

### Option A — SSH tunnel (recommended, nothing exposed)

Leave the backend bound to localhost. From your laptop:

```bash
ssh -N -L 8787:127.0.0.1:8787 user@server
# now open http://localhost:8787 in your browser
```

No public port, no TLS to manage, keys never leave the box. Best for a single operator.

### Option B — Public via nginx (alt port or subdomain, coexists with the :80 app)

nginx serves new server blocks alongside whatever holds `:80`. Reverse-proxy to the
local UI **with TLS + auth + an IP allowlist**. Example on a dedicated HTTPS port
(`8443`) — or use `listen 443` with a `server_name` subdomain instead.

```nginx
# /etc/nginx/sites-available/zerobeta
server {
    listen 8443 ssl;                       # or: listen 443 ssl;  server_name zb.example.com;
    server_name _;

    ssl_certificate     /etc/letsencrypt/live/zb.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/zb.example.com/privkey.pem;

    # lock down: allow only your IPs
    allow 203.0.113.10;                    # your office/home IP
    deny all;

    # HTTP basic auth (extra layer)
    auth_basic "ZeroBeta";
    auth_basic_user_file /etc/nginx/.htpasswd;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        # WebSocket upgrade (the live charts/heartbeat use /ws)
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 86400;
    }
}
```

```bash
sudo apt install apache2-utils                      # for htpasswd
sudo htpasswd -c /etc/nginx/.htpasswd youruser
sudo ln -s /etc/nginx/sites-available/zerobeta /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo ufw allow 8443/tcp                              # open ONLY the chosen port
```

Get a cert with `certbot` (it can issue without touching the `:80` app via DNS or the
`--nginx`/`--webroot` of the existing site). Access at `https://server:8443` (or your
subdomain). **Serve at the root of a port/subdomain, not a sub-path** — the frontend
assets are referenced from `/`.

### Option C — Direct port (quick, NOT recommended)

```bash
# set ZB_HOST=0.0.0.0 in the service, then:
sudo ufw allow 8787/tcp
```

This exposes the UI — **including the key-editing Settings page and order placement** —
over **plain HTTP with no auth**. Only acceptable on a trusted private network behind a
VPN. Prefer A or B.

---

## Updating

```bash
cd /opt/zerobeta && git pull            # or rsync new files
source .venv/bin/activate
pip install -r ui/backend/requirements.txt
cd ui/frontend && npm ci && npm run build
sudo systemctl restart zerobeta
```

## Logs & troubleshooting

- Backend: `journalctl -u zerobeta -f`
- Trader / sampler: `ui/backend/trader.log`, `ui/backend/sampler.log`
- Trader tracebacks: `ui/backend/trader_errors.log`
- App events (start/stop/config): the **Terminal** screen → *App events*
- **Balances/charts empty?** The trader/sampler need the bot deps. Check `trader.log`
  for import errors; confirm `ARB_POLY_PYTHON` (or the backend's venv) has them.
- **Port already in use:** change `ZB_PORT`; never use 80 (the other app owns it).
- **DB locked / corrupt:** the app self-heals a corrupt `arb.db` on start; stop the
  service with `systemctl stop` (graceful), not `kill -9`.

## Hardening checklist (before live mode)

- [ ] Reachable only via SSH tunnel **or** TLS + auth + IP allowlist (never plain `0.0.0.0:port`).
- [ ] `arb.db` file perms locked down (`chmod 600`, owned by the service user) — it holds keys.
- [ ] Live mode left OFF until you've validated in dry-run.
- [ ] Server firewall (`ufw`) allows only the one chosen port (and SSH).
