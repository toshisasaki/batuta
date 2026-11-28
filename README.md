# Batuta: Autonomous Multi-Agent Software Engineering Platform (`v2.4.0`)

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement—backed by a pluggable coding worker layer (`auto`/`aider`/fuzzy self-repairing `native_patch`/`custom_cli`), living codebase memory with polyglot post-merge indexing + `PostgresKnowledgeStore` and configurable dense embeddings, a parallel multi-ticket worker pool (`--concurrency`, default `min(N/2, 4)`) with exponential backoff retries & heartbeat leases, zero-setup LRU-bounded SQLite + `batuta gc` retention + pooled multi-host PostgreSQL (`psycopg_pool` + `AsyncPostgresSaver` + `LISTEN/NOTIFY` verified in live `postgres:16` CI), full-diff enterprise governance + async batched OTLP/Langfuse telemetry, GitHub/GitLab/Forgejo webhooks & REST publishing, per-IP rate-limited MCP Control Server, and an `HttpOnly` cookie-authenticated Mobile PWA dashboard.

## Documentation

- **[Documentation Hub](docs/README.md)** — Full index & reading path
- **[Installation & Deployment Guide](docs/deployment.md)** — 60-second local install, `batuta setup`, Docker Compose + Postgres 16 + Caddy HTTPS, Podman & `systemd`
- **[Quick Guide (HTML Landing Page)](docs/quick-guide.html)** — Self-contained visual guide to install, run, and customize Batuta
- **[Architecture, Execution Flow & Threat Model](docs/architecture.md)** — Vision, goals, 6-plane architecture, tech stack, Mermaid flow/sequence diagrams, and STRIDE threat model
- **[Complete User Guide](docs/user-guide.md)** — Step-by-step installation, zero-config onboarding (`init`, `doctor`, `fix`, `status`), sandbox profiles, live & dry-run workflows, HITL resume, MCP & Mobile PWA setup
- **[Configuration Reference](docs/configuration.md)** — Exhaustive schemas for `models.yaml`, `sandbox.yaml`, `governance.yaml`, `benchmarks.yaml`, task JSON, env vars, storage backends, and API/MCP endpoints
- **[Current Limitations](docs/limitations.md)** — Known `v2.4.0` constraints and workarounds
- **[CLI Manpage (`batuta(1)`)](docs/man/batuta.1)** — View locally with `man docs/man/batuta.1`

---

## Core Capabilities (`v2.4.0`)

### 1. Provider-Agnostic N-Tier Model Gateway & Metered Streaming Proxy
- **N-Tier Model Registry** (`src/batuta/gateway/model_registry.py`, `config/models.yaml`):
  - Resolves all LLM calls via relative capability ranks (`1..N`) across `google`, `openai`, `anthropic`, `deepseek`, and `openai_compatible` (local Ollama/vLLM) with `agent_overrides` clamping, horizontal intra-rank failover, and vertical step-up.
  - Dynamic `litellm.model_cost` pricing lookup (with explicit YAML overrides and `$0.0` local loopback detection) and metered `achat_completion_stream()` SSE token accounting.
- **Local OpenAI-Compatible Sandbox Proxy** (`src/batuta/gateway/proxy.py`):
  - Exposes `POST /v1/chat/completions` (JSON + true incremental SSE streaming) and `GET /v1/models` over UDS (`gateway.sock`) and/or loopback TCP with per-session bearer tokens and ticket-scoped telemetry/circuit-breaker attribution—raw API keys never enter sandboxes.

### 2. Living Codebase Memory, Polyglot Symbol Hashing & Semantic Retrieval
- **Schemas & Store** (`src/batuta/knowledge/`):
  - Tracks `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md` through a strict 4-state lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`).
  - Comment-insensitive structural symbol hashing for Python AST plus TypeScript/JavaScript (`.ts/.tsx/.js/.jsx`), Rust (`.rs`), and Go (`.go`).
  - **Top-K Cross-Module Semantic Lesson Retrieval** (`retrieve_semantic_entries`) surfaces relevant `FAILURE_LESSON` entries into deliberation and coding prompts even for newly created files with zero exact path overlap.

### 3. Pluggable Polyglot Sandboxes, Persistent Container Reuse & 6-Gate Verification
- **Sandbox Manager, Read-Only `.git` Isolation & Pluggable Coding Workers** (`src/batuta/sandbox/`, `src/batuta/workers/`, `docker/Dockerfile.sandbox`):
  - Supports `docker` (gVisor `runsc` with automatic fallback, read-only `/workspace/.git:ro` mount, host-UID alignment, `GOTMPDIR`/`CARGO_TARGET_DIR` inside `/home/batuta` tmpfs while keeping `/tmp:noexec`), `arapuca_vm`, and `arapuca_process` with `--network=none`, `--read-only`, `--cap-drop=ALL`, and persistent container reuse.
  - Pluggable `CodingWorkerAdapter` (`coding_worker: auto` defaults to `aider` with automatic `native_patch` fallback, plus `custom_cli` YAML templates for OpenCode/Claude/Codex and `batuta.coding_workers` entry-point plugins).
  - Multi-toolchain build profiles (`python`, `node`, `rust`, `go`, `polyglot`) managed via `batuta sandbox build` and `batuta sandbox inspect`.
- **Auto-Detected Polyglot Monorepo Verification, Polyglot SAST & Multi-Forge VCS** (`src/batuta/verification/`, `src/batuta/scanner/`, `src/batuta/vcs/`):
  - Target-aware monorepo detection (`Cargo.toml`, `go.mod`, `package.json`/`tsconfig.json` with `pnpm`/`yarn`/`bun`/`npm`, and `pyproject.toml`/`setup.py`/`requirements.txt`) across `BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`.
  - Multi-arch (`amd64`/`arm64`) SHA-256 checksummed & pinned `Dockerfile.sandbox`, polyglot SAST rules with `--since <git-ref>` scanning, native GitHub/GitLab/Forgejo REST publishing + webhooks, and universal `safe_host_git_cmd` isolation.

### 4. Bounded Multi-Agent Deliberation, Autonomous Discovery & Continuous Worker
- **Bounded 6-Turn Deliberation & Concurrent Peer Review** (`src/batuta/deliberation/`):
  - `LeadArchitectAgent`, `QATestStrategistAgent`, and `SecurityStandardsAuditorAgent` produce signed `ImplementationSpec`, `TestPlan`, and `AuditVerdict` artifacts before coding, followed by concurrent Security + QA post-implementation diff review with 2-strike veto escalation.
- **Unified Async LangGraph Engine, Pooled PostgreSQL & Worker Leases** (`src/batuta/graph/`, `src/batuta/storage/`):
  - Single `build_workflow_graph(deps, checkpointer, options=WorkflowOptions(...))` engine backed by zero-setup WAL-mode `SqliteCheckpointSaver` (`.batuta/checkpoints.db`)—or pooled multi-host PostgreSQL (`psycopg_pool.ConnectionPool`, end-to-end `AsyncPostgresSaver`, `FOR UPDATE SKIP LOCKED` `PostgresBacklogStore` with heartbeat leases & stale zombie reaping, SQL-aggregated `PostgresTelemetryStore`, `PostgresKnowledgeStore`, `PostgresGovernanceAuditLog`, and `LISTEN/NOTIFY` SSE relay).
- **Continuous Parallel Worker, Storage Retention & Zero-Config CLI UX** (`src/batuta/cli.py`, `src/batuta/cli_diagnostics.py`, `src/batuta/logging_config.py`):
  - Bundled default YAML configs let you run `batuta init`, `batuta doctor` (checking configured sandbox image, `coding_worker`, multi-VCS tokens & live PostgreSQL `SELECT 1`), `batuta fix "<prompt>"` (with live stderr step streaming & `--verbose`/`--quiet`), `batuta status`, `batuta gc --older-than-days 30`, `batuta worker --concurrency N` (default `min(N/2, 4)` with exponential backoff retries), and `batuta serve --with-worker` in any external repository.

### 5. Enterprise Governance, Async OTLP/Langfuse Telemetry, MCP & Cookie-Auth Mobile PWA
- **Full-Diff Policies, Circuit Breakers & Async Exporters** (`src/batuta/governance/`, `src/batuta/telemetry/`):
  - Evaluates HITL policies and SHA-256 `diff_sha256` attestations over complete untruncated diffs + all workspace changed files (detecting `ALTER TABLE`, `DROP TABLE`, `TRUNCATE TABLE`, `DROP INDEX`, `op.drop_column`), enforces daily spend breakers across scanner & triage, and exports spans off-thread via batched `OtlpHttpSpanExporter`, `LangfuseHttpExporter`, and `JsonlFileExporter`.
- **Rate-Limited MCP Control Server & Cookie-Auth Live Mobile PWA** (`src/batuta/mcp_server/`, `src/batuta/dashboard/`):
  - JSON-RPC 2.0 MCP over `stdio` (`batuta mcp-stdio`) and per-IP rate-limited HTTP/SSE (`batuta serve`) with `HttpOnly; SameSite=Strict` cookie sessions (`; Secure` behind HTTPS proxies), live SSE status badge + `worker_cycle_complete` refresh, per-role telemetry breakdown, Service Worker `/sse` bypass, and expandable unified Diff & Spec drawer.
- **Routing Benchmarks (`batuta benchmark --live`)** (`src/batuta/benchmark/`):
  - Evaluates N-tier routing profiles in simulated or live sandbox replay mode and exports recommended `agent_overrides` YAML (`--write-overrides`).

---

## Repository Layout

```text
batuta/
├── .batuta/knowledge/            # Living codebase memory JSON & markdown artifacts
├── .githooks/pre-commit          # Pre-commit secret guard, ruff check & ruff format check
├── config/
│   ├── models.yaml               # Provider-agnostic N-tier ranking, fallbacks & agent overrides
│   ├── sandbox.yaml              # Docker / Arapuca driver, profile, container reuse & quotas
│   ├── governance.yaml           # Circuit breakers, HITL policies, signed auth & notifications
│   └── benchmarks.yaml           # Benchmark cases & candidate routing profiles
├── docker/
│   ├── Dockerfile.sandbox        # Hardened non-root sandbox image (ARG PROFILE=python|node|rust|go|polyglot)
│   ├── entrypoint.sh             # UDS-to-loopback bridge & git branch init
│   └── semgrep-rules.yaml        # Offline 10-rule OWASP/CWE SAST ruleset
├── docs/
│   ├── README.md                 # Documentation index
│   ├── architecture.md           # Vision, architecture, Mermaid diagrams & threat model
│   ├── user-guide.md             # Step-by-step installation & operations guide
│   ├── configuration.md          # Complete YAML, env var, storage & endpoint reference
│   ├── limitations.md            # Known v2.4.0 limitations & workarounds
│   ├── quick-guide.html          # Self-contained HTML landing page quick guide
│   └── man/batuta.1              # UNIX manpage for the `batuta` CLI binary
├── src/batuta/
│   ├── cli.py                    # CLI (init, doctor, status, fix, run, resume, scan, inject-feature, worker, worker-once, post-merge, telemetry, benchmark, token, sandbox, mcp-stdio, serve)
│   ├── cli_diagnostics.py        # Onboarding scaffolding, pre-flight doctor & operator status
│   ├── defaults/                 # Bundled fallback YAML configs & offline semgrep rules
│   ├── backlog/                  # Embeddings, SQLite BacklogStore, GitHubIssueSync & DualTrackScheduler
│   ├── benchmark/                # Simulated & live sandbox BenchmarkSuiteRunner
│   ├── dashboard/                # XSS-hardened Mobile-first PWA HITL dashboard static assets
│   ├── deliberation/             # Schemas, prompts, polyglot RepoContextExtractor, personas & peer review
│   ├── gateway/                  # ModelRegistry (dynamic cost + SSE stream) & ModelGatewayProxy
│   ├── governance/               # Circuit breakers, policies, HMAC reviewer tokens, audit log & notifier
│   ├── graph/                    # TaskInput, BatutaWorkflowState, SqliteCheckpointSaver & build_workflow_graph
│   ├── knowledge/                # Polyglot AST hashing, semantic retrieval & post-merge curator
│   ├── mcp_server/               # Transport-agnostic control service, JSON-RPC 2.0 MCP & async HTTP/SSE server
│   ├── sandbox/                  # Pluggable SandboxManager & multi-toolchain profiles
│   ├── scanner/                  # Static/AST collectors & ScannerAnalyzerAgent
│   ├── storage/                  # Multi-host PostgreSQL backends (FOR UPDATE SKIP LOCKED) & store factories
│   ├── telemetry/                # SQLite TelemetryStore & JSONL/OTLP/Langfuse exporters
│   ├── triage/                   # Auto target-file finder, Deduplicator & TriageRouterAgent
│   ├── vcs/                      # DraftPRPublisher & native GitHub/GitLab/Forgejo REST clients
│   ├── verification/             # Polyglot project detector, 6-gate VerificationGateRunner & DiffSpecValidator
│   └── workers/                  # HeadlessCodingHarness
└── tests/                        # 31 test modules (81 unit/integration tests + live Docker test)
```

---

## Quick Start

### 1. Install (Lightweight Core, Optional `[postgres]` / `[all]` Extras)
```bash
# Fast local install via bootstrap script (or `uv tool install .` / `pipx install .`)
./bootstrap.sh                   # Linux / macOS / WSL2
# .\scripts\install.ps1          # Windows PowerShell

# Or editable developer install:
pip install -e ".[dev]"
pip install -e ".[dev,postgres]" # Add multi-host PostgreSQL support
pip install -e ".[all]"          # All optional extras (postgres, ag2, mcp, otel)
```

### 2. Guided Onboarding & Localhost Dashboard (60 Seconds)
```bash
cd /path/to/your-repo
batuta setup                     # Interactive wizard (.batuta/config/ + .batuta/.env + doctor)
batuta config show               # Inspect resolved config files, ranks & runtime
batuta fix "Handle whitespace-only bearer tokens in auth middleware" --dry-run
batuta approve                   # Interactively inspect diffs & approve/revise/abort HITL interrupts
```

### 3. Launch Control Server, Installable Mobile PWA & Background Worker
```bash
# Loopback auto-generates an ephemeral token if BATUTA_CONTROL_TOKEN is unset and opens the browser:
batuta serve --with-worker --open --dry-run

# Production Docker Compose (PostgreSQL 16 + optional Caddy automatic HTTPS):
cp .env.example .env
docker compose up -d
# Or with automatic HTTPS: docker compose --profile tls up -d
```

### 4. Shell Completions, Sandbox Profiles & Benchmarks
```bash
eval "$(batuta completion bash)" # Supports bash, zsh, fish, powershell
batuta sandbox build --profile polyglot --dry-run
batuta benchmark --format text --benchmarks-config config/benchmarks.yaml
batuta telemetry --format text --telemetry-db .batuta/telemetry.db
```

---

## Verification & Testing

```bash
# Static lint & format check
ruff check src/ tests/
ruff format --check src/ tests/

# Static type check
mypy src/batuta/

# Full automated test suite (31 test modules)
pytest -v tests/
```
