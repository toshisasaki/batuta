# Batuta Complete User Guide (`v2.4.0`)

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
# Lightweight core + development/testing tools (SQLite built-in; no Postgres C build required)
pip install -e ".[dev]"

# Add PostgreSQL multi-host support:
pip install -e ".[dev,postgres]"

# Or install all optional extras (postgres, ag2, mcp, otel):
pip install -e ".[dev,all]"
```

> **Tip:** For one-command setup with `uv` / `pipx` / Docker Compose + Caddy HTTPS, see the dedicated [Installation & Deployment Guide](deployment.md).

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

# 1. Guided interactive setup (writes .batuta/config/, .batuta/.env with 0600 perms, updates .gitignore)
batuta setup          # or non-interactive: batuta init

# 2. Verify environment & inspect resolved configs
batuta doctor
batuta config show

# 3. Run an ad-hoc governed fix without writing a task.json (auto-discovers target files!)
batuta fix "Handle whitespace-only bearer tokens in auth middleware" --dry-run

# 4. Inspect pending HITL interrupts and approve/revise/abort interactively in your terminal
batuta status
batuta approve

# 5. Optional: enable shell tab-completion (bash, zsh, fish, powershell)
eval "$(batuta completion bash)"
```

If `batuta fix` touches a governed path (e.g., `auth`, `migrations/`, `pyproject.toml`), it pauses at an HITL interrupt (exit code `2`), persists the checkpoint in `.batuta/checkpoints.db`, and you can review the diff interactively with `batuta approve` (or non-interactively via `batuta resume`).

---

## 4. Configure Providers & Credentials

```bash
# Cloud LLM Providers (set the ones you use in config/models.yaml)
export GEMINI_API_KEY="your-gemini-key"
export OPENAI_API_KEY="your-openai-key"
export ANTHROPIC_API_KEY="your-anthropic-key"
export DEEPSEEK_API_KEY="your-deepseek-key"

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
batuta run --dry-run --task-file task.json

# If paused on HITL (exit code 2):
batuta resume \
  --thread-id batuta-FEAT-101 \
  --decision APPROVE \
  --reviewer "alice@example.com"
```

---

## 6. Autonomous Discovery & Continuous Worker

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

# 3. Drain one ticket or run a continuous autonomous worker daemon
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
# Auto-generates an ephemeral localhost token if BATUTA_CONTROL_TOKEN is unset and opens the browser:
batuta serve --host 127.0.0.1 --port 8765 --with-worker --open --dry-run
```

- Open `http://127.0.0.1:8765/` in any desktop or mobile browser (or install it as a PWA via the browser's "Add to Home Screen" / install prompt).
- Connect with your `BATUTA_CONTROL_TOKEN` (or ephemeral localhost token / signed `btk.*` token) to use:
  - **Live SSE Auto-Refresh & Global Execution Banner:** Incoming HITL interrupts, decisions, live node progress (`node_progress`), and sub-step logs (`execution_log`) stream automatically over `/sse`.
  - **Pending Approvals + Previous Decisions:** Expand any approval card to inspect color-coded unified `git diff`, coding blockers, verification diagnostics, `ImplementationSpec`, and `TestPlan`, and browse the searchable **Previous Decisions** table (with reviewer identity, outcome, and one-click **Inspect**).
  - **Backlog, Workers & Live Execution Inspector:** View live worker pool slots (`Online · N slots · X busy, Y idle`), click **Inspect** on up to **3 workers** (with desktop **Split Side-by-Side** view), click any of the 10 workflow stages (`Hydrate` → `Retro`) to inspect step artifacts (`worker_log`, per-gate verification commands & output, deliberation spec, peer review), follow the real-time **Live Log** stream, and refresh live workspace **File Changes** (`git diff`).
  - **Telemetry & Budget / Knowledge Hygiene Search / Inject Feature / Light & Dark Theme Toggle.**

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

---

## 10. Using a Custom Coding CLI Instead of Aider

By default (`coding_worker: auto`), Batuta uses headless Aider inside the sandbox and automatically falls back to the built-in `native_patch` adapter if Aider is unavailable or crashes.

You can swap in any other headless coding CLI (e.g., OpenCode, Codex CLI, Claude Code, or your own script) in three steps:

1. **Install the CLI binary into a derived sandbox image** (for `docker`/Podman) or on host `PATH` (for `arapuca_process`):
   ```dockerfile
   FROM batuta-sandbox:latest
   USER root
   RUN npm install -g opencode-ai
   USER batuta
   ```
   ```bash
   docker build -t batuta-sandbox-opencode:latest -f Dockerfile.opencode .
   ```
2. **Set `coding_worker: custom_cli` in `.batuta/config/sandbox.yaml`** using `{prompt}`, `{model}`, `{provider}`, and `{files}` placeholders:
   ```yaml
   coding_worker: custom_cli
   custom_worker_cli:
     name: opencode
     command_template: ["opencode", "run", "--model", "batuta/active", "{prompt}", "{files}"]
   drivers:
     docker:
       image: batuta-sandbox-opencode:latest
   ```
   **How other providers (Gemini, Anthropic, DeepSeek, Ollama) work with OpenCode:** Batuta never injects `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or `DEEPSEEK_API_KEY` into the air-gapped sandbox. Instead, it injects `OPENAI_BASE_URL` / `OPENAI_API_BASE` (`http://127.0.0.1:18080/v1`) and an ephemeral `OPENAI_API_KEY`. Point OpenCode at a single OpenAI-compatible `batuta` provider (see the copy-paste `opencode.json` snippet in [docs/configuration.md](configuration.md#replacing-aider-with-a-custom-coding-cli-custom_cli-or-plugin)), and Batuta's host proxy automatically forwards messages, `tools` / `tool_choice`, and streaming `delta.tool_calls` to whichever provider (`google`, `anthropic`, `deepseek`, `openai`, or `ollama`) is configured for the current rank in `models.yaml`.
3. **Verify and test:**
   ```bash
   batuta config show
   batuta doctor
   batuta fix "Describe a small change" --dry-run
   ```

For more examples (Codex CLI, Claude Code, wrapper scripts) and the Python `batuta.coding_workers` plugin entry-point API, see [Configuration Reference — Replacing Aider with a Custom Coding CLI](configuration.md#replacing-aider-with-a-custom-coding-cli-custom_cli-or-plugin).
