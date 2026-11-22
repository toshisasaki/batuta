# Batuta Complete User Guide

This guide walks you step by step from a fresh machine to running governed multi-agent workflows, autonomous repository scans, the MCP Control Server, and the Mobile PWA dashboard.

---

## 1. Prerequisites

| Requirement | Minimum Version | Notes |
| :--- | :--- | :--- |
| **Python** | 3.11+ | 3.11, 3.12, 3.13, or 3.14 supported |
| **Git** | 2.30+ | Used for branch isolation, diff validation, and blob SHA hashing |
| **Container Runtime** *(for live sandboxes)* | Docker 24+ or Podman 4+ | Optional for `--dry-run`; recommended with gVisor (`runsc`) for production |
| **GitHub CLI (`gh`)** *(for live PRs/Issues)* | 2.40+ | Authenticate via `gh auth login` before live runs |
| **LLM Provider Access** | Any of Ollama, Gemini, OpenAI, Anthropic | At least one provider key (or local Ollama) for live runs |
| **PostgreSQL** *(optional)* | 14+ | Required only if you want durable cross-process LangGraph checkpoints (`--postgres-dsn`) |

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

Verify the CLI binary is installed:

```bash
batuta --help
```

### Step 3: Enable Pre-Commit Safety & Lint Hooks

Batuta ships with a repository pre-commit hook in `.githooks/pre-commit` that blocks sensitive filenames/private-key headers and runs `ruff check` + `ruff format --check` on staged Python files:

```bash
git config core.hooksPath .githooks
```

### Step 4: Build the Hardened Sandbox Image *(Required for Live Runs)*

```bash
docker build -f docker/Dockerfile.sandbox -t batuta-sandbox:latest docker/
# Or with Podman:
podman build -f docker/Dockerfile.sandbox -t batuta-sandbox:latest docker/
```

The image pre-installs `aider-chat`, `ruff`, `mypy`, `pytest`, `semgrep` (with offline rules at `/etc/batuta/semgrep-rules.yaml`), and `gitleaks` so verification gates run completely offline under `--network=none`.

---

## 3. Configure Providers & Credentials

Set the environment variables for the providers configured in `config/models.yaml`:

```bash
# Cloud LLM Providers (set the ones you use in config/models.yaml)
export GEMINI_API_KEY="your-gemini-key"
export OPENAI_API_KEY="your-openai-key"
export ANTHROPIC_API_KEY="your-anthropic-key"

# Avoid network stalls during LiteLLM import on offline/restricted hosts
export LITELLM_LOCAL_MODEL_COST_MAP="True"

# Remote Control Server & PWA authentication token (required for `batuta serve`)
export BATUTA_CONTROL_TOKEN="replace-with-a-long-random-secret"

# Optional: GitHub Webhook HMAC-SHA256 secret (for POST /webhooks/github)
export BATUTA_GITHUB_WEBHOOK_SECRET="replace-with-github-webhook-secret"

# Optional: PostgreSQL checkpointer for persistent cross-process thread state
export BATUTA_POSTGRES_DSN="postgresql://batuta:password@localhost:5432/batuta"
```

If you use local models at Rank 1/2 via **Ollama**, start Ollama and pull the models referenced in `config/models.yaml`:

```bash
ollama pull qwen2.5-coder:7b
ollama pull qwen2.5-coder:32b
```

*(Update the model names in `config/models.yaml` if your local Ollama tags differ, e.g., `qwen2.5-coder:7b` vs `qwen2.5-coder-7b`.)*

---

## 4. Running Your First Task

### Step 1: Create a Task JSON File

Create `task.json`:

```json
{
  "ticket_id": "FEAT-101",
  "repo_url": ".",
  "base_branch": "main",
  "title": "Add request timeout validation to gateway client",
  "description": "Ensure request_timeout_seconds is validated to be positive and propagate it cleanly to LiteLLM invocations.",
  "target_files": [
    "src/batuta/gateway/model_registry.py"
  ],
  "test_commands": ["pytest", "-q"],
  "lint_commands": ["ruff", "check", "."],
  "initial_rank": 1,
  "max_attempts": 3
}
```

### Step 2: Execute a Dry-Run First

Dry-run mode exercises the entire Phase 4 LangGraph state machine (hydration, governance gates, 3-turn deliberation, sandbox provisioning, implementation, 6-gate verification, peer review, draft PR formatting, and retrospective) without making external API calls or pushing to GitHub:

```bash
batuta run --phase 4 --dry-run --task-file task.json
```

You will see NDJSON node-completion events followed by a final summary JSON:

```json
{
  "event": "workflow_complete",
  "thread_id": "batuta-FEAT-101",
  "status": "RETROSPECTIVE_COMPLETE",
  "pr_url": "https://github.com/dry-run/repo/pull/FEAT-101",
  "attempt_number": 1,
  "current_rank": 1,
  "deliberation_turns": 3,
  "peer_review_approved": true
}
```

### Step 3: Run Live

Once your sandbox image, provider keys, and `gh auth status` are ready, remove `--dry-run`:

```bash
batuta run --phase 4 --task-file task.json --postgres-dsn "$BATUTA_POSTGRES_DSN"
```

### Step 4: Handling Human-in-the-Loop (HITL) Interrupts

If a task touches a governed path (e.g., `migrations/`, `pyproject.toml`, `auth/`), hits a debate deadlock, triggers a breaking change, or trips a circuit breaker, `batuta run` exits with **code `2`** and prints an `hitl_interrupt` JSON payload containing the `thread_id`.

To approve, revise, or abort from the CLI:

```bash
# Approve (records a SHA-256 attestation in .batuta/governance_audit.db)
batuta resume \
  --thread-id batuta-FEAT-101 \
  --decision APPROVE \
  --reviewer "alice@example.com" \
  --postgres-dsn "$BATUTA_POSTGRES_DSN"

# Or request revisions with explicit guidance
batuta resume \
  --thread-id batuta-FEAT-101 \
  --decision REVISE \
  --reviewer "alice@example.com" \
  --instructions "Keep backward compatibility with legacy timeout=0 callers." \
  --postgres-dsn "$BATUTA_POSTGRES_DSN"

# Or abort cleanly
batuta resume \
  --thread-id batuta-FEAT-101 \
  --decision ABORT \
  --reviewer "alice@example.com" \
  --postgres-dsn "$BATUTA_POSTGRES_DSN"
```

> **Note:** Resuming across separate CLI invocations requires `--postgres-dsn` (or `BATUTA_POSTGRES_DSN`). Without PostgreSQL, LangGraph uses an in-memory checkpointer (`MemorySaver`), which is ideal for single-process `batuta serve` or testing but does not survive process exit.

---

## 5. Autonomous Bug Discovery & Dual-Track Backlog

Batuta can autonomously scan your repository for security/reliability issues (`Track B`) while still letting you inject urgent features (`Track A`) that preempt background work.

### 1. Scan the Repository

```bash
batuta scan --repo . --dry-run
# Live scan + auto-publish GitHub issues for vetted findings:
batuta scan --repo . --publish-github-issues
```

Findings are analyzed by `ScannerAnalyzerAgent` (stepping up rank if `confidence_score < 0.75`), semantically deduplicated, and queued in `.batuta/backlog.db` under `TRACK_B_BUG`.

### 2. Inject a Priority Feature (Track A)

```bash
batuta inject-feature \
  --ticket-id FEAT-202 \
  --title "Add deterministic healthcheck endpoint" \
  --description "Expose /healthz telemetry status" \
  --target-files src/batuta/mcp_server/http_server.py \
  --dry-run
```

Track A tickets receive priority scores `80–100` and set `preempt_active_track_b: true`.

### 3. Execute One Worker Cycle

```bash
batuta worker-once --dry-run
```

The `DualTrackScheduler` claims the highest-priority item (Track A before Track B), runs the workflow, and resumes any previously preempted Track B ticket from its exact checkpoint once Track A completes.

### 4. Post-Merge Knowledge Synchronization

After a Batuta PR is merged into `main`, run `post-merge` (or wire up the GitHub webhook) so the curator validates unchanged AST entries, deprecates deleted files, and indexes new modules:

```bash
batuta post-merge --ticket-id FEAT-202 --repo . --merge-sha HEAD --dry-run
```

---

## 6. Remote Control: MCP Server & Mobile PWA Dashboard

### Option A: HTTP/SSE Control Server + Mobile PWA

```bash
export BATUTA_CONTROL_TOKEN="my-strong-secret-token"
batuta serve --host 127.0.0.1 --port 8765 --dry-run
```

- Open `http://127.0.0.1:8765/` in any desktop or mobile browser.
- Enter your `BATUTA_CONTROL_TOKEN` in the dashboard header to unlock:
  - **Pending Approvals:** Inspect risk level, architectural/security summaries, and submit `APPROVE`, `REVISE`, or `ABORT`.
  - **Telemetry & Budget:** Monitor total tokens, USD spend, daily budget, debate turn averages, verification pass rates, and avoided re-investigation token savings.
  - **Knowledge Hygiene:** Review `SUSPECT` or `QUARANTINED` memory entries (`APPROVE` to restore, `REJECT` to quarantine/prune).
  - **Quick Feature Injection:** Queue a Track A feature directly from your phone.
- On iOS/Android, tap **"Add to Home Screen"** to install Batuta as a standalone PWA.

### Option B: Stdio MCP Server (Claude Code, Gemini CLI, Codex, IDE Agents)

Add Batuta to your MCP client configuration (e.g., Claude Desktop / Claude Code / Gemini CLI):

```json
{
  "mcpServers": {
    "batuta": {
      "command": "batuta",
      "args": ["mcp-stdio", "--postgres-dsn", "postgresql://batuta:pass@localhost:5432/batuta"]
    }
  }
}
```

Your AI assistant immediately gains access to Batuta's 5 MCP resources, 6 control tools (`list_pending_approvals`, `get_interrupt_context`, `submit_human_decision`, `inject_priority_feature`, `pause_or_preempt_worker`, `review_knowledge_entry`), and modality-aware review prompts (`cli`, `mobile`, `voice`).

### Option C: GitHub Webhooks & Push Notifications

1. Point your repository's GitHub Webhook to `https://<your-batuta-host>/webhooks/github` with content type `application/json`, events `Issues` and `Pull requests`, and secret matching `BATUTA_GITHUB_WEBHOOK_SECRET`.
2. In `config/governance.yaml`, configure `notifications.ntfy_topic_url` (e.g., `https://ntfy.sh/your-private-batuta-topic`) and/or `notifications.webhook_urls` to receive instant mobile push notifications with `?thread=<thread_id>` deep links whenever HITL approval is required.

---

## 7. Observability & N-Tier Routing Benchmarks

### Inspect Telemetry & Export Traces

```bash
# Print aggregated dashboard metrics
batuta telemetry --telemetry-db .batuta/telemetry.db

# Export OpenTelemetry-shaped spans to JSONL for offline analysis
batuta telemetry --telemetry-db .batuta/telemetry.db --export-jsonl traces.jsonl
```

### Optimize Model Routing Costs

Run the N-tier benchmark suite against `config/benchmarks.yaml` to compare routing profiles (`local_first_step_up`, `mid_tier_baseline`, `top_rank_only`) and generate recommended `agent_overrides`:

```bash
batuta benchmark --benchmarks-config config/benchmarks.yaml --models-config config/models.yaml
```

---

## 8. Troubleshooting & Tips

- **`mypy` seems slow or hangs on WSL2:** Walking `.venv/site-packages` over `/mnt/c` (9p filesystem) is very slow. Run:
  ```bash
  mypy --no-site-packages --cache-dir=/tmp/mypy_cache src/batuta/
  ```
- **Slow startup or network error on `import litellm`:** Set `export LITELLM_LOCAL_MODEL_COST_MAP=True` (Batuta also sets this automatically when `batuta.gateway.model_registry` is imported).
- **`401 Unauthorized` on `batuta serve`:** `BATUTA_CONTROL_TOKEN` (or `--auth-token`) is mandatory and fail-closed. If unset, all `/mcp`, `/sse`, and `/api/v1/*` routes reject requests with `401`.
- **Docker `runsc` runtime not installed:** Batuta automatically detects missing gVisor and falls back to the host's default OCI runtime (`runc`/`crun`) while retaining `--network=none`, `--read-only`, `--cap-drop=ALL`, and non-root execution.
- **Windows Unix Domain Socket error:** `ModelGatewayProxy` automatically falls back to loopback TCP (`127.0.0.1:<ephemeral-port>`) when `asyncio.start_unix_server` is unavailable on Windows.
