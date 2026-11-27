# Batuta: Autonomous Multi-Agent Software Engineering Platform (`v2.1.0`)

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement—backed by a pluggable coding worker layer (`auto`/`aider`/`native_patch`/`custom_cli`), living codebase memory with file-locked local merging + `PostgresKnowledgeStore` and configurable dense embeddings, dual-track autonomous backlog with heartbeat leases & cross-process preemption, zero-setup SQLite + pooled multi-host PostgreSQL (`psycopg_pool` + `AsyncPostgresSaver` + `LISTEN/NOTIFY`), enterprise governance & revocable HMAC reviewer tokens, GitHub/GitLab/Forgejo webhooks & REST publishing, a hardened MCP Control Server, and a CSP-protected Mobile PWA dashboard.

## Documentation

- **[Documentation Hub](docs/README.md)** — Full index & reading path
- **[Quick Guide (HTML Landing Page)](docs/quick-guide.html)** — Self-contained visual guide to install, run, and customize Batuta
- **[Architecture, Execution Flow & Threat Model](docs/architecture.md)** — Vision, goals, 6-plane architecture, tech stack, Mermaid flow/sequence diagrams, and STRIDE threat model
- **[Complete User Guide](docs/user-guide.md)** — Step-by-step installation, zero-config onboarding (`init`, `doctor`, `fix`, `status`), sandbox profiles, live & dry-run workflows, HITL resume, MCP & Mobile PWA setup
- **[Configuration Reference](docs/configuration.md)** — Exhaustive schemas for `models.yaml`, `sandbox.yaml`, `governance.yaml`, `benchmarks.yaml`, task JSON, env vars, storage backends, and API/MCP endpoints
- **[Current Limitations](docs/limitations.md)** — Known `v2.1.0` constraints and workarounds
- **[CLI Manpage (`batuta(1)`)](docs/man/batuta.1)** — View locally with `man docs/man/batuta.1`

---

## Core Capabilities (`v2.1.0`)

### 1. Provider-Agnostic N-Tier Model Gateway & Metered Streaming Proxy
- **N-Tier Model Registry** (`src/batuta/gateway/model_registry.py`, `config/models.yaml`):
  - Resolves all LLM calls via relative capability ranks (`1..N`) across `google`, `openai`, `anthropic`, and `openai_compatible` (local Ollama/vLLM) with `agent_overrides` clamping, horizontal intra-rank failover, and vertical step-up.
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
- **Auto-Detected Polyglot Verification, Polyglot SAST & Multi-Forge VCS** (`src/batuta/verification/`, `src/batuta/scanner/`, `src/batuta/vcs/`):
  - Auto-detects `Cargo.toml`, `go.mod`, `package.json`/`tsconfig.json`, and `pyproject.toml` toolchains across `BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`.
  - Polyglot SAST rules (Python, TypeScript/JavaScript, Go, Rust) with directory-stratified sampling, `--enable-cli-scanners`, and incremental `--since <git-ref>` scanning.
  - Native REST PR/MR & issue publishing plus inbound signed webhooks (`/webhooks/github`, `/webhooks/gitlab`, `/webhooks/forgejo`) with neutralized host Git flags (`core.hooksPath=/dev/null`, `core.fsmonitor=false`).

### 4. Bounded Multi-Agent Deliberation, Autonomous Discovery & Continuous Worker
- **Bounded 6-Turn Deliberation & Concurrent Peer Review** (`src/batuta/deliberation/`):
  - `LeadArchitectAgent`, `QATestStrategistAgent`, and `SecurityStandardsAuditorAgent` produce signed `ImplementationSpec`, `TestPlan`, and `AuditVerdict` artifacts before coding, followed by concurrent Security + QA post-implementation diff review with 2-strike veto escalation.
- **Unified Async LangGraph Engine, Pooled PostgreSQL & Worker Leases** (`src/batuta/graph/`, `src/batuta/storage/`):
  - Single `build_workflow_graph(deps, checkpointer, options=WorkflowOptions(...))` engine backed by zero-setup WAL-mode `SqliteCheckpointSaver` (`.batuta/checkpoints.db`)—or pooled multi-host PostgreSQL (`psycopg_pool.ConnectionPool`, end-to-end `AsyncPostgresSaver`, `FOR UPDATE SKIP LOCKED` `PostgresBacklogStore` with heartbeat leases & stale zombie reaping, SQL-aggregated `PostgresTelemetryStore`, `PostgresKnowledgeStore`, `PostgresGovernanceAuditLog`, and `LISTEN/NOTIFY` SSE relay).
- **Continuous Worker & Zero-Config CLI UX** (`src/batuta/cli.py`, `src/batuta/cli_diagnostics.py`, `src/batuta/defaults/`):
  - Bundled default YAML configs let you run `batuta init`, `batuta doctor`, `batuta fix "<prompt>"`, `batuta status`, `batuta worker`, and `batuta serve --with-worker` in any external repository without manual YAML copying.

### 5. Enterprise Governance, Cryptographic Reviewer Tokens, MCP & Live Mobile PWA
- **Circuit Breakers, Policies & Signed Reviewer Tokens** (`src/batuta/governance/`):
  - Hard per-ticket token/USD/wall-time and daily spend circuit breakers, pre-flight & post-patch HITL policy gates, `webhook_secret_env` signed alerts + `ntfy` push notifications, immutable SHA-256 audit attestations, and HMAC-SHA256 signed reviewer tokens (`btk.*` via `batuta token issue`) preventing reviewer identity spoofing.
- **MCP Control Server & XSS-Hardened Live Mobile PWA** (`src/batuta/mcp_server/`, `src/batuta/dashboard/`):
  - JSON-RPC 2.0 MCP over `stdio` (`batuta mcp-stdio`) and authenticated HTTP/SSE (`batuta serve`) with non-blocking async HITL resumes (`asyncio.to_thread`), live pub/sub `/sse`, expandable unified Diff & Spec drawer (`/api/v1/tickets/{id}/audit-bundle`), `?thread=` push deep-link focus, and Backlog & Workers preemption controls.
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
│   ├── limitations.md            # Known v2.0.0 limitations & workarounds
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

### Installation
```bash
pip install -e ".[dev]"
# Optional extras:
pip install -e ".[dev,ag2,mcp,otel]"
```

### Zero-Config Onboarding in Any Repository
```bash
cd /path/to/your-repo
batuta init
batuta doctor
batuta fix "Handle whitespace-only bearer tokens in auth middleware" --dry-run
batuta status
```

### Launch Remote Control Server, Mobile PWA & Background Worker
```bash
export BATUTA_CONTROL_TOKEN="replace-with-strong-token"
# Issue a signed per-reviewer token (optional when require_signed_reviewer_tokens is enabled):
batuta token issue --reviewer alice@example.com --role reviewer --ttl-hours 24

# Start HTTP/SSE MCP Server + Mobile PWA + continuous autonomous worker:
batuta serve --host 127.0.0.1 --port 8765 --with-worker --dry-run
# Open http://127.0.0.1:8765/ on desktop or mobile browser
```

### Sandbox Profiles, Telemetry & Live Benchmarks
```bash
batuta sandbox build --profile polyglot --dry-run
batuta benchmark --live --dry-run --benchmarks-config config/benchmarks.yaml
batuta telemetry --telemetry-db .batuta/telemetry.db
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
