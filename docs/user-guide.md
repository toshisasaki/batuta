# Batuta Complete User Guide (`v1.2.0`)

This guide walks you step by step from a fresh machine to running zero-config fixes, governed multi-agent workflows, continuous autonomous workers, the MCP Control Server, and the live Mobile PWA dashboard.

---

## 1. Prerequisites

| Requirement | Minimum Version | Notes |
| :--- | :--- | :--- |
| **Python** | 3.11+ | 3.11, 3.12, 3.13, or 3.14 supported |
| **Git** | 2.30+ | Used for branch isolation, diff validation, and blob SHA hashing |
| **Container Runtime** *(for live sandboxes)* | Docker 24+ or Podman 4+ | Optional for `--dry-run`; recommended with gVisor (`runsc`) for production |
| **VCS Auth** *(for live PRs/MRs)* | `GITHUB_TOKEN`, `GITLAB_TOKEN`, `FORGEJO_TOKEN`, or `gh` CLI | Native REST API works headlessly without `gh` CLI installed |
| **LLM Provider Access** | Any of Ollama, Gemini, OpenAI, Anthropic | At least one provider key (or local Ollama) for live runs |
| **PostgreSQL** *(optional)* | 14+ | Optional for multi-host worker clusters (`BATUTA_POSTGRES_DSN`); single-host cross-process HITL resume works out-of-the-box via `.batuta/checkpoints.db` |

> **Windows / WSL2 Note:** Batuta's CLI, tests, and loopback TCP proxy work on Windows, Linux, and macOS. For production sandboxed execution with Docker/Podman and Unix Domain Sockets, **Linux or WSL2** is strongly recommended.

---

## 2. Installation

### Step 1: Clone & Create a Virtual Environment

```bash
git clone https://github.com/<your-org>/batuta.git
cd batuta

python3 -m venv .venv
source .venv/bin/activate      # Linux / macOS / WSL2
# .venv\Scripts\Activate.ps1   # Windows PowerShell
```

### Step 2: Install Batuta

```bash
# Core + development/testing tools (ruff, mypy, pytest)
pip install -e ".[dev]"

# Optional extras: AG2 deliberation adapter, MCP SDK, OpenTelemetry SDK
pip install -e ".[dev,ag2,mcp,otel]"
```

### Step 3: Enable Pre-Commit Safety & Lint Hooks

```bash
git config core.hooksPath .githooks
```

### Step 4: Build a Hardened Sandbox Image *(Required for Live Runs)*

Choose the toolchain profile matching your target repositories (`python`, `node`, `rust`, `go`, or `polyglot`):

```bash
batuta sandbox build --profile python
# Or for multi-language repos (Python + Node/TS + Rust + Go):
batuta sandbox build --profile polyglot

# Verify active sandbox configuration & image presence:
batuta sandbox inspect
```

---

## 3. 60-Second Zero-Config Adoption in Any Repository

Batuta bundles default YAML configs (`src/batuta/defaults/`), so you can adopt it inside **any** external Git repository without copying config files manually:

```bash
cd /path/to/your-project

# 1. Scaffold .batuta/config/ and .batuta/knowledge/ (and update .gitignore)
batuta init

# 2. Run pre-flight diagnostics (Git, LLM keys/Ollama, Docker, VCS, storage)
batuta doctor

# 3. Run an ad-hoc governed fix without writing a task.json (auto-discovers target files!)
batuta fix "Handle whitespace-only bearer tokens in auth middleware" --dry-run

# 4. Inspect pending HITL interrupts, backlog queue, daily budget & memory health
batuta status
```

If `batuta fix` touches a governed path (e.g., `auth`, `migrations/`, `pyproject.toml`), it pauses at an HITL interrupt (exit code `2`), persists the checkpoint in `.batuta/checkpoints.db`, and `batuta status` prints the exact copy-paste `batuta resume` command.

---

## 4. Configure Providers & Credentials

```bash
# Cloud LLM Providers (set the ones you use in config/models.yaml)
export GEMINI_API_KEY="your-gemini-key"
export OPENAI_API_KEY="your-openai-key"
export ANTHROPIC_API_KEY="your-anthropic-key"

# Native REST VCS tokens (no `gh` CLI required; pick the host you use)
export GITHUB_TOKEN="ghp_..."        # or GH_TOKEN (supports GitHub Enterprise via GITHUB_API_URL)
# export GITLAB_TOKEN="glpat-..."    # GitLab Merge Requests & Issues
# export FORGEJO_TOKEN="..."         # Forgejo / Gitea Pull Requests & Issues

# Remote Control Server & PWA signing secret (required for `batuta serve` and `batuta token issue`)
export BATUTA_CONTROL_TOKEN="replace-with-a-long-random-secret"

# Optional: HMAC-SHA256 secret for outbound HITL webhooks (X-Batuta-Signature-256)
export BATUTA_WEBHOOK_SECRET="replace-with-webhook-signing-secret"

# Optional: GitHub inbound webhook HMAC-SHA256 secret (POST /webhooks/github)
export BATUTA_GITHUB_WEBHOOK_SECRET="replace-with-github-webhook-secret"

# Optional: Multi-host PostgreSQL DSN (enables AsyncPostgresSaver + FOR UPDATE SKIP LOCKED queue)
# export BATUTA_POSTGRES_DSN="postgresql://batuta:password@db.internal:5432/batuta"
```

---

## 5. Running & Resuming Structured Tasks

Create `task.json` (only `ticket_id`, `repo_url`, `title`, and `description` are required; `target_files`, `lint_commands`, and `test_commands` are auto-discovered if omitted):

```json
{
  "ticket_id": "FEAT-101",
  "repo_url": ".",
  "base_branch": "main",
  "title": "Add request timeout validation to gateway client",
  "description": "Validate request_timeout_seconds > 0 and propagate it cleanly."
}
```

Execute and resume across separate CLI processes (persisted automatically in `.batuta/checkpoints.db`):

```bash
batuta run --phase 4 --dry-run --task-file task.json

# If paused on HITL (exit code 2):
batuta resume \
  --thread-id batuta-FEAT-101 \
  --decision APPROVE \
  --reviewer "alice@example.com"
```

---

## 6. Autonomous Discovery & Continuous Phase-4 Worker

```bash
# 1. Scan repository and enqueue Track B bug tickets
batuta scan --repo . --dry-run

# 2. Inject a priority Track A feature (preempts active Track B work losslessly)
batuta inject-feature \
  --ticket-id FEAT-202 \
  --title "Add deterministic healthcheck endpoint" \
  --description "Expose /healthz telemetry status" \
  --target-files src/batuta/mcp_server/http_server.py \
  --dry-run

# 3. Drain one ticket or run a continuous autonomous Phase-4 worker daemon
batuta worker-once --dry-run
batuta worker --poll-interval 2.0 --dry-run

# 4. Synchronize living memory after PR merge
batuta post-merge --ticket-id FEAT-202 --repo . --merge-sha HEAD --dry-run
```

---

## 7. Remote Control: Signed Tokens, MCP Server & Live Mobile PWA

### Issue Per-Reviewer Signed Tokens (`btk.*`)

When `control_server.require_signed_reviewer_tokens: true` is enabled in `config/governance.yaml`, Batuta cryptographically binds every HITL decision and knowledge review to `claims.sub` so no client can spoof another reviewer's identity:

```bash
export BATUTA_CONTROL_TOKEN="my-strong-signing-secret"
batuta token issue --reviewer alice@example.com --role reviewer --ttl-hours 24
```

### Launch HTTP/SSE Control Server + Mobile PWA (+ Optional Embedded Worker)

```bash
batuta serve --host 127.0.0.1 --port 8765 --with-worker --dry-run
```

- Open `http://127.0.0.1:8765/` in any desktop or mobile browser.
- Connect with your `BATUTA_CONTROL_TOKEN` (or signed `btk.*` token) to use:
  - **Live SSE Auto-Refresh:** Incoming HITL interrupts, decisions, and injected features stream automatically over `/sse`.
  - **Pending Approvals + Diff & Spec Drawer:** Expand any card to inspect color-coded unified `git diff`, `ImplementationSpec`, and `TestPlan` before approving. Push alerts with `?thread=<id>` automatically scroll to and open the matching card.
  - **Backlog & Workers:** Inspect Track A / Track B queue order and dispatch a Track B preemption signal.
  - **Telemetry & Budget / Knowledge Hygiene / Inject Feature.**

### Stdio MCP Server (Claude Code, Gemini CLI, Codex, IDE Agents)

```json
{
  "mcpServers": {
    "batuta": {
      "command": "batuta",
      "args": ["mcp-stdio"]
    }
  }
}
```

---

## 8. Observability & Live Routing Benchmarks

```bash
# Inspect telemetry & export OpenTelemetry-shaped JSONL spans
batuta telemetry --telemetry-db .batuta/telemetry.db --export-jsonl traces.jsonl

# Run simulated or live sandbox replay benchmarks and export recommended agent_overrides YAML
batuta benchmark --benchmarks-config config/benchmarks.yaml
batuta benchmark --live --dry-run --benchmarks-config config/benchmarks.yaml \
  --write-overrides recommended_overrides.yaml
```

---

## 9. Multi-Host Scaling with PostgreSQL

Export `BATUTA_POSTGRES_DSN` on every worker host and `batuta serve` instance:

```bash
export BATUTA_POSTGRES_DSN="postgresql://batuta:password@db.internal:5432/batuta"
batuta worker --poll-interval 2.0
```

All workers automatically switch from local SQLite to `AsyncPostgresSaver`, `PostgresBacklogStore` (`FOR UPDATE SKIP LOCKED`), `PostgresTelemetryStore` (cluster-wide daily spend circuit breaker), and `PostgresGovernanceAuditLog`.
