# Batuta Installation & Deployment Guide

This runbook covers the three recommended ways to install and deploy Batuta — from a 60-second local tryout to a TLS-terminated PostgreSQL cluster.

---

## 1. 60-Second Local Installation

Batuta's core package is lightweight and uses zero-setup WAL-mode SQLite out of the box (PostgreSQL drivers are an optional extra).

### Option A: `uv` or `pipx` (Fastest)

```bash
# With uv (recommended)
uv tool install .
# Or with PostgreSQL support:
uv tool install ".[postgres]"

# With pipx
pipx install .
```

### Option B: Cross-Platform Bootstrap Scripts

```bash
# Linux / macOS / WSL2 (auto-detects uv, pipx, or python3 -m venv)
./bootstrap.sh

# Windows PowerShell
.\scripts\install.ps1
```

### Option C: Standard Virtual Environment

```bash
python3 -m venv .venv
source .venv/bin/activate      # Linux / macOS / WSL2
# .venv\Scripts\Activate.ps1   # Windows PowerShell

pip install -e .               # Core (SQLite + local/cloud LLMs + PWA)
pip install -e ".[postgres]"   # Add multi-host PostgreSQL (psycopg + AsyncPostgresSaver)
pip install -e ".[all]"        # Install every optional extra (postgres, ag2, mcp, otel)
```

Verify installation and enable shell tab-completion:

```bash
batuta --version

# Enable tab completion (pick your shell):
eval "$(batuta completion bash)"
# eval "$(batuta completion zsh)"
# batuta completion fish | source
# batuta completion powershell | Out-String | Invoke-Expression
```

---

## 2. Interactive Repository Setup & `.env` Auto-Loading

Inside any Git repository, run the interactive setup wizard:

```bash
cd /path/to/your-repo
batuta setup          # alias for: batuta init --interactive
```

`batuta setup` auto-detects local Ollama, set cloud API keys, Docker/Podman, and your project's language toolchain, then:
1. Writes tailored `.batuta/config/models.yaml`, `sandbox.yaml`, and `governance.yaml`.
2. Generates a random `BATUTA_CONTROL_TOKEN` (and optional provider API key) into `.batuta/.env` with `0600` permissions.
3. Appends `.batuta/*.db*` and `.batuta/.env` to `.gitignore`.
4. Optionally runs `batuta doctor` to confirm readiness.

Every `batuta` command automatically loads `.batuta/.env` (and repo-root `.env`) without overriding shell variables already exported in your environment. Set `BATUTA_NO_DOTENV=1` to disable `.env` auto-loading in locked-down CI environments.

Inspect active resolved configs at any time:

```bash
batuta config show
```

---

## 3. Localhost Control Server & Installable Mobile PWA

Start the control server, background worker pool, and open the PWA dashboard in one command:

```bash
batuta serve --with-worker --open
```

- When binding to loopback (`127.0.0.1`, `localhost`, `::1`) without a configured `BATUTA_CONTROL_TOKEN`, Batuta automatically generates an ephemeral token and prints the Dashboard URL and token to `stderr`.
- When binding to a non-loopback address (e.g. `--host 0.0.0.0`), Batuta **fails closed** (exit code `2`) unless `BATUTA_CONTROL_TOKEN` (in your environment or `.batuta/.env`) or `--auth-token` is explicitly set.
- You can also review and approve paused HITL threads directly from the terminal without leaving your shell:

```bash
batuta approve
```

---

## 4. Production Docker Compose Stack (PostgreSQL 16 + Optional Automatic HTTPS)

The repository ships with a multi-stage non-root [`Dockerfile`](../Dockerfile), [`docker-compose.yml`](../docker-compose.yml), [`.env.example`](../.env.example), and [`deploy/Caddyfile`](../deploy/Caddyfile).

### Step 1: Configure `.env`

```bash
cp .env.example .env
# Edit .env and set at least:
#   BATUTA_CONTROL_TOKEN=<strong-random-secret>
#   GEMINI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY
#   BATUTA_REPO_PATH=/path/to/target-repo
```

### Step 2: Launch PostgreSQL 16 + Batuta

```bash
docker compose up -d
docker compose logs -f batuta
```

### Step 3: Enable Automatic HTTPS via Caddy *(Recommended for Remote/Mobile PWA)*

1. Set `BATUTA_DOMAIN=batuta.example.com` in `.env`.
2. Enable `control_server.trust_proxy_headers: true` in `config/governance.yaml` so per-IP rate limiting and `; Secure` session cookies honor `X-Forwarded-For` / `X-Forwarded-Proto` from Caddy.
3. Start with the `tls` profile:

```bash
docker compose --profile tls up -d
```

[`deploy/Caddyfile`](../deploy/Caddyfile) configures `flush_interval -1` so Server-Sent Events (`/sse`) stream immediately without proxy buffering.

---

## 5. Rootless Podman & `systemd` Service

### Rootless Podman

Batuta automatically detects `podman` as a seamless fallback whenever `docker` is not in `PATH` (`batuta sandbox build`, `batuta sandbox inspect`, `batuta doctor`, `batuta config show`, and live container execution).

```bash
batuta sandbox build --profile polyglot
batuta sandbox inspect --format text
```

### Linux `systemd` Unit Template

Save to `/etc/systemd/system/batuta.service` (or `~/.config/systemd/user/batuta.service`):

```ini
[Unit]
Description=Batuta Autonomous Engineering Control Server & Worker
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=batuta
WorkingDirectory=/srv/my-repo
EnvironmentFile=/srv/my-repo/.batuta/.env
ExecStart=/usr/local/bin/batuta serve --host 127.0.0.1 --port 8765 --with-worker
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now batuta.service
sudo journalctl -u batuta.service -f
```
