# Batuta: Autonomous Multi-Agent Software Engineering Platform (`v1.0.0`)

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement—backed by a living codebase memory, dual-track autonomous backlog with lossless priority preemption, enterprise governance & circuit breakers, OpenTelemetry/Langfuse observability, a standalone MCP Control Server, and a mobile-first PWA HITL approval dashboard.

## Documentation

- **[Documentation Hub](docs/README.md)** — Full index & reading path
- **[Quick Guide (HTML Landing Page)](docs/quick-guide.html)** — Self-contained visual guide to install, run, and customize Batuta
- **[Architecture, Execution Flow & Threat Model](docs/architecture.md)** — Vision, goals, 6-plane architecture, tech stack, Mermaid flow/sequence diagrams, and STRIDE threat model
- **[Complete User Guide](docs/user-guide.md)** — Step-by-step installation, sandbox image setup, live & dry-run workflows, HITL resume, MCP & Mobile PWA setup
- **[Configuration Reference](docs/configuration.md)** — Exhaustive schemas for `models.yaml`, `sandbox.yaml`, `governance.yaml`, `benchmarks.yaml`, task JSON, env vars, and API/MCP endpoints
- **[Current Limitations](docs/limitations.md)** — Known `v1.0.0` constraints and workarounds
- **[CLI Manpage (`batuta(1)`)](docs/man/batuta.1)** — View locally with `man docs/man/batuta.1`

---

## What Is Implemented

### Phase 1 — Foundation, Pluggable Sandbox & Deterministic Pipeline

#### 1. Provider-Agnostic N-Tier Model Gateway & Sandbox Proxy
- **N-Tier Model Registry** (`src/batuta/gateway/model_registry.py`, `config/models.yaml`):
  - Resolves all LLM calls via relative capability ranks (`1..N`) without hardcoding vendor SDKs.
  - Supports LiteLLM normalization for `google` (`gemini/...`), `openai` (`openai/...`), `anthropic` (`anthropic/...`), and `openai_compatible` (local Ollama/vLLM endpoints with `api_base`).
  - Enforces `agent_overrides` rank clamping (`resolve_rank_for_agent`), error classification (`rate_limit`, `server_error`, `timeout`, `missing_credentials`), horizontal intra-rank failover (`invoke_with_failover`, `invoke_with_failover_async`), and vertical step-up rank promotion (`step_up_rank`).
  - Supports optional per-1k token cost estimation (`estimate_call_cost_usd`) and zero-overhead `active_telemetry_context` + `attach_telemetry` hooks for telemetry and circuit breakers.
- **Local OpenAI-Compatible Sandbox Proxy** (`src/batuta/gateway/proxy.py`):
  - Exposes `POST /v1/chat/completions` (JSON and SSE streaming) and `GET /v1/models` over a host Unix Domain Socket (`gateway.sock`) and/or loopback TCP (`127.0.0.1:<port>`), with automatic loopback TCP fallback on Windows.
  - Authenticates sandbox requests using per-session bearer tokens (`Authorization: Bearer <token>`, rejecting unauthorized requests with HTTP `401`) so raw provider API keys never enter sandboxes.

#### 2. Living Codebase Memory, AST Hashing & Phased Lifecycle
- **Schemas & Store** (`src/batuta/knowledge/schemas.py`, `store.py`, `.batuta/knowledge/`):
  - Pre-flight hydration (`hydrate_for_files`) against `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md`.
  - Git blob SHA (`compute_git_blob_shas`) and canonical Python AST symbol digest (`compute_ast_symbol_hashes`) staleness detection—comment/formatting edits keep entries `ACTIVE`, while structural signature changes transition them to `SUSPECT`.
  - Strict 4-state phased deprecation lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`), unreferenced-run staleness (`unreferenced_runs >= 5 -> SUSPECT`), 30-day quarantine expiration, and atomic JSON persistence (`save()`).
- **Retrospective & Post-Merge Curator** (`src/batuta/knowledge/retrospective.py`, `curator_agent.py`):
  - `RetrospectiveCuratorAgent.curate_post_run()` distills failure diagnostics at Rank 1 and anchors promoted lessons with `git_blob_sha` and `ast_symbol_hash`.
  - `RetrospectiveCuratorAgent.sync_merged_pr()` inspects merged PR diffs, validates unchanged AST entries, deprecates entries for deleted files through the phased lifecycle, and indexes new `src/*.py` modules as `COMPONENT_BOUNDARY` entries.

#### 3. Pluggable Ephemeral Sandbox Runtime & Deterministic Verification Gates
- **Sandbox Manager** (`src/batuta/sandbox/manager.py`, `config/sandbox.yaml`, `docker/`):
  - Supports `docker` (`runsc` gVisor with automatic fallback to host `runc`/`crun`), `arapuca_vm`, and `arapuca_process`.
  - Enforces `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--user=10001:10001`, writable `--tmpfs` mounts, resource quotas, timeouts (`exit_code=124`), secret stripping (`sanitize_env()`), and offline 10-rule OWASP/CWE `docker/semgrep-rules.yaml`.
- **Headless Coding Harness & 6-Gate Verification Runner** (`src/batuta/workers/coding_harness.py`, `src/batuta/verification/gate_runner.py`):
  - Executes headless `aider` inside the sandbox routed through `ModelGatewayProxy`, automatically reverting unauthorized edits outside allowed target/planned files.
  - Runs all 6 mandatory gates in strict sequence (`BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`) with safe allowlisted `TestPlan.required_commands` merging and immediate `ESCALATE_HITL` on any `GITLEAKS_SECRETS` failure.

---

### Phase 2 — Multi-Agent Deliberation Plane & Post-Implementation Peer Review

- **Bounded 6-Turn Deliberation Plane** (`src/batuta/deliberation/`):
  - `LeadArchitectAgent`, `QATestStrategistAgent`, and `SecurityStandardsAuditorAgent` debate up to 6 turns (2 rounds) with Round-1 early exit upon unanimous 3-way sign-off (`ImplementationSpec.consensus_status == "FINALIZED"`, `TestPlan.qa_sign_off == "APPROVED"`, `AuditVerdict.verdict == "APPROVED"`), AST-compressed repo context (`RepoContextExtractor`), breaking-change HITL flagging, and optional `AG2GroupChatAdapter`.
- **Deterministic Diff-vs-Spec Validator & Post-Implementation Peer Review** (`src/batuta/verification/diff_validator.py`, `src/batuta/deliberation/peer_review.py`, `src/batuta/vcs/pr_publisher.py`):
  - Verifies workspace diffs against `ImplementationSpec.file_plans` and required `TestPlan.test_cases`, runs Security `POST_IMPLEMENTATION_DIFF` and QA diff review, supports 1st-rejection rework and 2-strike veto escalation, and renders full deliberation/audit telemetry in draft PR bodies.

---

### Phase 3 — Autonomous Bug Discovery, Dual-Track Backlog & Lossless Preemption

- **Autonomous Repository Scanner & Analyzer** (`src/batuta/scanner/`):
  - Offline Python AST detector (`AST-SEC-EVAL`, `AST-SEC-SHELL-TRUE`, `AST-SEC-UNSAFE-YAML`, `AST-BUG-MUTABLE-DEFAULT`, `AST-BUG-SILENT-EXCEPT`, `AST-PERF-NO-TIMEOUT`, `AST-DEBT-GOD-FUNCTION`), optional `ruff`/`semgrep` JSON collectors, and `ScannerAnalyzerAgent` with vertical rank step-up when `confidence_score < 0.75`.
- **Embeddings, Deduplication & Triage Router** (`src/batuta/backlog/embeddings.py`, `src/batuta/triage/`):
  - Offline `DeterministicHashEmbedder` (+ optional `LiteLLMEmbedder`), exact + semantic deduplication (`>= 0.88` duplicate; `0.72..0.88` ambiguous-band step-up), Track A (`80..100`, `preempt_active_track_b=True`) vs. Track B (`1..79` ordered by severity), and sensitive-module governance detection.
- **Persistent Dual-Track Queue, GitHub Sync & Lossless Preemption** (`src/batuta/backlog/`):
  - WAL-mode SQLite `BacklogStore`, HMAC-SHA256 `GitHubIssueSync` (`issues` & merged `pull_request` webhooks), `PreemptionCoordinator`, and `DualTrackScheduler` coordinating lossless Track-B pause/resume checkpoints when Track-A features arrive.

---

### Phase 4 — Observability, Enterprise Governance, MCP Control Server & Mobile PWA

#### 4. Observability & Token-Savings Telemetry (`src/batuta/telemetry/`)
- **Telemetry Store** (`store.py`, `schemas.py`): WAL-mode SQLite `.batuta/telemetry.db` tracking per-span and per-ticket token usage, USD cost, daily spend, debate average turns & deadlock rate, verification pass rate, per-role breakdowns, and avoided re-investigation token savings (`record_hydration_savings`).
- **Exporters** (`exporters.py`): `JsonlFileExporter`, `OtlpHttpSpanExporter` (OpenTelemetry OTLP `/v1/traces` with `gen_ai.*` & `batuta.*` attributes), and `LangfuseHttpExporter` (`/api/public/ingestion`).

#### 5. Circuit Breakers, High-Impact HITL Policies, Audit Log & Push Alerts (`src/batuta/governance/`, `config/governance.yaml`)
- **Circuit Breakers** (`circuit_breaker.py`): `TicketCircuitBreaker` enforces per-ticket token (`max_tokens_per_ticket`), USD (`max_cost_usd_per_ticket`), wall-time (`max_wall_time_seconds_per_ticket`), and daily spend (`max_daily_cost_usd`) limits—immediately tearing down active sandboxes and pausing at `CIRCUIT_BREAKER` HITL on trip.
- **Policy Engine** (`policies.py`): `GovernancePolicyEngine` checks both pre-flight targets and post-patch diffs (`ALTER TABLE`, `DROP TABLE`, `DROP COLUMN`, `op.drop_table`, dependency manifests, and security/CI paths).
- **Immutable Audit Trail & Notifications** (`audit_log.py`, `notifications.py`):
  - `GovernanceAuditLog` persists every human approval decision in `.batuta/governance_audit.db` with a deterministic SHA-256 attestation digest (`attestation_sha256`).
  - `InterruptNotifier` dispatches signed `X-Batuta-Signature-256` webhooks and `ntfy` mobile push notifications with `?thread=<thread_id>` deep links.

#### 6. Hardened Phase 4 Workflow, Standalone MCP Control Server & Mobile PWA (`src/batuta/graph/`, `mcp_server/`, `dashboard/`)
- **Phase 4 LangGraph Workflow** (`graph/workflow.py` `build_phase4_graph`, default `--phase 4`):
  - Wraps execution in `active_telemetry_context`, enforces circuit breakers, adds `post_patch_policy_gate` before `publish_draft_pr`, persists SHA-256 attestations, and enforces **immutable safety-gate verification** (external `"APPROVE"` never bypasses failed verification, `GITLEAKS_SECRETS`, or peer-review vetoes).
  - Keeps `build_phase1_graph`, `build_phase2_graph`, and `build_phase3_graph` intact.
- **MCP Control Server** (`src/batuta/mcp_server/`):
  - Exposes 5 MCP resources (`workflow://threads/active`, `workflow://interrupts/pending`, `workflow://backlog/queue`, `workflow://tickets/{ticket_id}/audit-bundle`, `knowledge://store/status`), 6 MCP tools (`list_pending_approvals`, `get_interrupt_context`, `submit_human_decision`, `inject_priority_feature`, `pause_or_preempt_worker`, `review_knowledge_entry`), and modality-aware prompts (`cli`, `mobile`, `voice`).
  - Supports both JSON-RPC 2.0 `stdio` (`batuta mcp-stdio`) and authenticated Streamable HTTP + SSE (`batuta serve`, Bearer token enforced with `401 Unauthorized` on unauthenticated calls).
- **Mobile-First PWA Dashboard** (`src/batuta/dashboard/static/{index.html,manifest.webmanifest,sw.js}`):
  - Self-contained installable PWA served at `/` with zero Node/npm build dependencies, featuring Pending Approvals cards, Telemetry & Budget metrics, Knowledge Hygiene review controls, Quick Feature Injection, offline shell caching, and push notification click handling.

#### 7. N-Tier Routing Benchmark & Optimization Suite (`src/batuta/benchmark/`, `config/benchmarks.yaml`)
- `BenchmarkSuiteRunner` evaluates candidate N-tier routing profiles (`local_first_step_up`, `mid_tier_baseline`, `top_rank_only`) across historical benchmark cases and outputs a `RoutingOptimizationReport` with recommended `agent_overrides` optimizing resolution rate and cost per resolved case.

---

## Repository Layout

```text
batuta/
├── .batuta/knowledge/            # Living codebase memory JSON & markdown artifacts
├── .githooks/pre-commit          # Pre-commit secret guard, ruff check & ruff format check
├── config/
│   ├── models.yaml               # Provider-agnostic N-tier ranking, fallbacks & agent overrides
│   ├── sandbox.yaml              # Docker / Arapuca driver & resource quota config
│   ├── governance.yaml           # Circuit breakers, HITL policies, notifications & control server
│   └── benchmarks.yaml           # Historical benchmark cases & candidate routing profiles
├── docker/
│   ├── Dockerfile.sandbox        # Hardened non-root sandbox image
│   ├── entrypoint.sh             # UDS-to-loopback bridge & git branch init
│   └── semgrep-rules.yaml        # Offline 10-rule OWASP/CWE SAST ruleset
├── docs/
│   ├── README.md                 # Documentation index
│   ├── architecture.md           # Vision, architecture, Mermaid diagrams & threat model
│   ├── user-guide.md             # Step-by-step installation & operations guide
│   ├── configuration.md          # Complete YAML, env var, storage & endpoint reference
│   ├── limitations.md            # Known v1.0.0 limitations & workarounds
│   ├── quick-guide.html          # Self-contained HTML landing page quick guide
│   └── man/batuta.1              # UNIX manpage for the `batuta` CLI binary
├── src/batuta/
│   ├── cli.py                    # CLI (run, resume, scan, inject-feature, worker-once, post-merge, mcp-stdio, serve, telemetry, benchmark)
│   ├── backlog/                  # Embeddings, SQLite BacklogStore, GitHubIssueSync & DualTrackScheduler
│   ├── benchmark/                # BenchmarkSuiteRunner & RoutingOptimizationReport
│   ├── dashboard/                # Mobile-first PWA HITL dashboard static assets
│   ├── deliberation/             # Phase 2 schemas, prompts, AST context, personas, group chat & peer review
│   ├── gateway/                  # ModelRegistry (with cost/telemetry hooks) & ModelGatewayProxy
│   ├── governance/               # Circuit breakers, HITL policy engine, SHA-256 audit log & notifier
│   ├── graph/                    # LangGraph state & Phase 1/2/3/4 compiled graphs
│   ├── knowledge/                # Schemas, AST-aware KnowledgeStore, RetrospectiveCurator & CuratorAgent
│   ├── mcp_server/               # Transport-agnostic control service, JSON-RPC 2.0 MCP & HTTP/SSE server
│   ├── sandbox/                  # Pluggable SandboxManager
│   ├── scanner/                  # Static/AST collectors & ScannerAnalyzerAgent
│   ├── telemetry/                # SQLite TelemetryStore & JSONL/OTLP/Langfuse exporters
│   ├── triage/                   # Deduplicator & TriageRouterAgent
│   ├── vcs/                      # DraftPRPublisher
│   ├── verification/             # 6-gate VerificationGateRunner & DiffSpecValidator
│   └── workers/                  # HeadlessCodingHarness
└── tests/                        # 19 test modules covering Phases 1–4 (56 unit/integration tests + live Docker test)
```

---

## Quick Start

### Installation
```bash
pip install -e ".[dev]"
# Optional extras:
pip install -e ".[dev,ag2,mcp,otel]"
```

### Run Governed Phase 4 Pipeline, Benchmark & Telemetry
```bash
batuta benchmark --benchmarks-config config/benchmarks.yaml
batuta telemetry --telemetry-db .batuta/telemetry.db
batuta run --phase 4 --dry-run --task-file task.json
```

### Launch Remote MCP Control Server & Mobile PWA Dashboard
```bash
export BATUTA_CONTROL_TOKEN="replace-with-strong-token"
batuta serve --host 127.0.0.1 --port 8765 --dry-run
# Open http://127.0.0.1:8765/ on desktop or mobile browser

# Or launch stdio MCP server for IDE/CLI agents (Claude Code, Gemini CLI, Codex):
batuta mcp-stdio --dry-run
```

### Autonomous Scan, Priority Feature Injection & Worker Cycle
```bash
batuta scan --repo . --dry-run
batuta inject-feature \
  --ticket-id FEAT-SMOKE-1 \
  --title "Add healthcheck endpoint" \
  --description "Expose deterministic gateway health status" \
  --target-files src/batuta/gateway/model_registry.py \
  --dry-run
batuta worker-once --dry-run
batuta post-merge --ticket-id FEAT-SMOKE-1 --repo . --dry-run
```

---

## Verification & Testing

```bash
# Static lint & format check
ruff check src/ tests/
ruff format --check src/ tests/

# Static type check
mypy src/batuta/

# Full automated test suite (Phases 1–4)
pytest -v tests/
```
