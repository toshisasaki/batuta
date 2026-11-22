# Batuta — Phase 4 Detailed Implementation Plan

> **Target Audience:** Autonomous Coding Agents / Lower-Tier Implementation Models  
> **Scope:** Phase 4 — Enterprise Governance, Token & Execution-Time Circuit Breakers, OpenTelemetry / Langfuse Observability & Token-Savings Telemetry, Standalone MCP Control Server (`stdio` + Authenticated HTTP/SSE), Mobile-First PWA HITL Approval Dashboard with Push/Webhook Notifications, Immutable Gate Attestation, and N-Tier Routing Benchmark & Optimization Suite.  
> **Reference Documents:** `docs/01` through `docs/05` and `docs/System Prompts & Agent Blueprints.md` (Sections 1 & 10).

---

## 0. Strict Implementation Rules & Phase 3 Baseline

Before writing any code, read and enforce every rule below. **Violating any rule is a blocking failure.**

### 0.1 Non-Negotiable Invariants
1. **100% Backward Compatibility with All 14 Existing Phase 1–3 Test Suites:**
   - Every existing test file in `tests/` (`test_phase1_pipeline.py`, `test_gateway_and_proxy.py`, `test_knowledge_lifecycle.py`, `test_workflow_checkpoint.py`, `test_docker_integration.py`, `test_deliberation_group_chat.py`, `test_diff_and_sast_gates.py`, `test_peer_review_gate.py`, `test_phase2_workflow_e2e.py`, `test_scanner_and_analyzer.py`, `test_triage_and_deduplication.py`, `test_dual_track_and_github.py`, `test_preemption_and_phase3_e2e.py`, and `test_post_merge_curator.py`) MUST pass without deleting or weakening a single assertion.
   - Keep `build_phase1_graph(...)`, `build_phase2_graph(...)`, and `build_phase3_graph(...)` in `src/batuta/graph/workflow.py` intact. Add `build_phase4_graph(...)` for the hardened unattended Phase 4 pipeline.
   - Do NOT alter existing `agent_overrides` ranks in `config/models.yaml`.
2. **Code Style & Strict Typing:**
   - Use Python 3.11+ native type annotations (`list[str]`, `dict[str, Any]`, `str | None`, `Self`, `datetime.UTC`, `collections.abc.Callable`).
   - Every new and edited file MUST pass `.venv/bin/ruff check src/ tests/` and `.venv/bin/mypy src/batuta/` with zero errors.
3. **Immutable Gate Verification (`docs/System Prompts & Agent Blueprints.md` Section 10):**
   - External controllers (MCP clients, CLI resume, and the Mobile PWA Dashboard) are **strictly read-and-resume interfaces**.
   - An external `"APPROVE"` decision MUST NEVER bypass a failed `VerificationReport` (`overall_passed == False`), a `GITLEAKS_SECRETS` failure, or a `POST_IMPLEMENTATION_DIFF` `AuditVerdict` with `verdict == "REJECTED_VETO"`. Approving at a pre-execution gate (`TRIAGE_GOVERNANCE`, `BREAKING_CHANGE`) resumes downstream into deliberation/sandbox/verification; attempting to `"APPROVE"` a failed verification or secret-leak interrupt MUST NOT publish a PR (only `"REVISE"` — when zero secrets leaked — or `"ABORT"` can re-enter repair or terminate).
4. **Mandatory Reviewer Attestation & Authentication:**
   - Every HTTP/SSE and PWA mutation endpoint MUST require valid Bearer / session token authentication (`401 Unauthorized` when missing/invalid).
   - Every human decision MUST record `reviewer_identity`, ISO-8601 UTC timestamp, `decision`, `revision_instructions`, and a SHA-256 attestation digest in `GovernanceAuditLog` AND LangGraph checkpoint state BEFORE resuming execution.
5. **Zero External Node/Frontend Build Dependencies:**
   - Implement the MCP Server (`stdio` + HTTP/SSE) and Mobile-First PWA Dashboard using Python's `asyncio` / standard HTTP primitives + `pydantic` + `httpx` (with optional `mcp` SDK adapter extra) and clean, self-contained HTML5/CSS3/ES2022 PWA assets (`index.html`, `manifest.webmanifest`, `sw.js`) so the entire platform runs out-of-the-box in `.venv` with zero npm/Node build steps.

---

## 1. Target Repository Layout (Phase 4 Additions & Updates)

```text
batuta/
├── .batuta/
│   └── knowledge/
│       ├── architecture_map.json
│       ├── quirks_and_gotchas.md
│       ├── failure_lessons.json
│       └── quarantine.json
├── config/
│   ├── models.yaml                       # UPDATED: Optional per-1k token cost fields for budget tracking
│   ├── sandbox.yaml
│   ├── governance.yaml                   # NEW: Circuit breakers, HITL policies, webhook/push & auth config
│   └── benchmarks.yaml                   # NEW: Sample historical benchmark issues & routing profiles
├── docker/
│   ├── Dockerfile.sandbox
│   ├── entrypoint.sh
│   └── semgrep-rules.yaml
├── src/batuta/
│   ├── __init__.py                       # UPDATED: Bump __version__ = "1.0.0"
│   ├── cli.py                            # UPDATED: Add mcp-stdio, serve, benchmark, telemetry & --phase 4
│   ├── telemetry/                        # NEW PACKAGE: Observability, Token Cost & OTel/Langfuse Tracing
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── schemas.py                    # NEW: SpanRecord, TokenUsageSummary, TelemetryDashboardMetrics
│   │   ├── store.py                      # NEW: SQLite TelemetryStore + token-savings & pass-rate queries
│   │   └── exporters.py                  # NEW: OpenTelemetry OTLP & Langfuse JSONL/HTTP span exporters
│   ├── governance/                       # NEW PACKAGE: Circuit Breakers, HITL Policies, Audit & Push Alerts
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── config.py                     # NEW: GovernanceConfig loader (config/governance.yaml)
│   │   ├── circuit_breaker.py            # NEW: Per-ticket token/USD/wall-time & daily budget circuit breaker
│   │   ├── policies.py                   # NEW: Schema migration, dependency & security-module diff detector
│   │   ├── audit_log.py                  # NEW: Immutable SQLite GovernanceAuditLog with SHA-256 attestation
│   │   └── notifications.py              # NEW: Webhook / ntfy / Slack / Web-Push InterruptNotifier
│   ├── mcp_server/                       # NEW PACKAGE: Standalone MCP Control Server (stdio + HTTP/SSE)
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── prompts.py                    # NEW: MCP_BRIDGE_SYSTEM_PROMPT & modality formatters (cli/mobile/voice)
│   │   ├── service.py                    # NEW: Core control plane operations (resources, tools, safety checks)
│   │   ├── protocol.py                   # NEW: JSON-RPC 2.0 MCP handler (stdio + HTTP/SSE + optional FastMCP)
│   │   └── http_server.py                # NEW: Authenticated async HTTP/SSE server + PWA & webhook routes
│   ├── dashboard/                        # NEW PACKAGE: Mobile-First PWA HITL Approval Dashboard
│   │   ├── __init__.py                   # NEW: Asset loader helper
│   │   └── static/
│   │       ├── index.html                # NEW: Responsive mobile-first approval & telemetry UI
│   │       ├── manifest.webmanifest      # NEW: Installable PWA manifest
│   │       └── sw.js                     # NEW: Service worker for offline shell & push event handling
│   ├── benchmark/                        # NEW PACKAGE: Historical Issue Benchmarking & Rank Optimizer
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── schemas.py                    # NEW: BenchmarkCase, PolicyProfile, RoutingOptimizationReport
│   │   └── runner.py                     # NEW: BenchmarkSuiteRunner & N-tier cost/accuracy analyzer
│   ├── backlog/                          # EXISTING (Phase 3)
│   ├── scanner/                          # EXISTING (Phase 3)
│   ├── triage/                           # EXISTING (Phase 3)
│   ├── deliberation/                     # EXISTING (Phase 2)
│   ├── gateway/
│   │   ├── __init__.py
│   │   ├── model_registry.py             # UPDATED: Optional telemetry & circuit-breaker hooks on completions
│   │   └── proxy.py
│   ├── knowledge/                        # EXISTING (Phase 1–3)
│   ├── sandbox/                          # EXISTING (Phase 1)
│   ├── workers/                          # EXISTING (Phase 1–2)
│   ├── verification/                     # EXISTING (Phase 1–2)
│   ├── graph/
│   │   ├── __init__.py
│   │   ├── state.py                      # UPDATED: Add CIRCUIT_BREAKER_TRIPPED, POLICY_GATE & token metrics
│   │   └── workflow.py                   # UPDATED: Keep phase 1–3 graphs + add build_phase4_graph
│   └── vcs/                              # EXISTING (Phase 1–2)
├── tests/
│   ├── ... (14 existing Phase 1–3 test files — all must stay 100% green)
│   ├── test_telemetry_and_circuit_breaker.py # NEW: Token/cost tracking, OTel export & runaway loop cutoff
│   ├── test_governance_and_notifications.py  # NEW: Migration/dep diff policies, SHA-256 audit & webhooks
│   ├── test_mcp_control_server.py            # NEW: MCP stdio/HTTP JSON-RPC tools, resources & immutable gates
│   ├── test_mobile_pwa_dashboard.py          # NEW: Auth enforcement, PWA assets & remote HITL resume E2E
│   └── test_benchmark_and_phase4_e2e.py      # NEW: Routing optimizer suite + unattended multi-ticket E2E
└── pyproject.toml                            # UPDATED: Bump version 1.0.0, package-data for PWA static files
```

---

## 2. Step-by-Step Implementation Specification

Implement **Steps 1 through 9** in exact sequential order, running `.venv/bin/pytest -q` after each step.

---

### Step 1: Configuration, Packaging & Cost Metadata

1. **Update `pyproject.toml` & `src/batuta/__init__.py`**:
   - Bump version to `"1.0.0"` in both files.
   - Ensure static PWA assets in `src/batuta/dashboard/static/*` are included when packaged:
     ```toml
     [tool.setuptools.package-data]
     "batuta.dashboard" = ["static/*"]
     ```
   - Under `[project.optional-dependencies]`, add optional `mcp = ["mcp>=1.2.0"]` and `otel = ["opentelemetry-api>=1.24.0", "opentelemetry-sdk>=1.24.0"]` (keep mandatory `dependencies` lean so offline `.venv` runs need zero new downloads).
   - Add `.batuta/telemetry.db*` and `.batuta/governance_audit.db*` to `.gitignore`.

2. **Create `config/governance.yaml`**:
   ```yaml
   circuit_breakers:
     max_tokens_per_ticket: 120000
     max_cost_usd_per_ticket: 2.50
     max_wall_time_seconds_per_ticket: 1800
     max_daily_cost_usd: 50.00

   hitl_policies:
     require_approval_on_schema_migration: true
     require_approval_on_dependency_change: true
     require_approval_on_security_module_change: true
     schema_migration_patterns:
       - "migrations/"
       - "alembic/"
       - "schema.sql"
     dependency_manifest_files:
       - "pyproject.toml"
       - "requirements.txt"
       - "poetry.lock"
       - "uv.lock"
       - "package.json"
       - "Cargo.toml"
       - "Dockerfile"
       - "docker/Dockerfile.sandbox"
     security_module_patterns:
       - "auth"
       - "crypto"
       - "rbac"
       - "jwt"
       - "oauth"
       - "secrets"
       - ".github/workflows/"

   notifications:
     enabled: true
     webhook_urls: []
     ntfy_topic_url: null
     timeout_seconds: 5

   control_server:
     host: "127.0.0.1"
     port: 8765
     auth_token_env: "BATUTA_CONTROL_TOKEN"
   ```

3. **Extend `ModelEndpointConfig` in `src/batuta/gateway/model_registry.py` (100% Backward-Compatible)**:
   - Add optional default cost rates on `ModelEndpointConfig`:
     ```python
     cost_per_1k_input_tokens: float | None = None
     cost_per_1k_output_tokens: float | None = None
     ```
   - Provide a helper `estimate_call_cost_usd(endpoint: ModelEndpointConfig, rank: int, prompt_tokens: int, completion_tokens: int) -> float`:
     - Uses `endpoint.cost_per_1k_input_tokens` / `cost_per_1k_output_tokens` if configured; otherwise uses sensible tier defaults (`Rank 1` local = `$0.0` for `openai_compatible` localhost else `$0.00015 / $0.0006` per 1k; `Rank 2` = `$0.0003 / $0.0012`; `Rank 3` = `$0.0025 / $0.010`; `Rank 4` = `$0.003 / $0.015`).

---

### Step 2: Observability, Token Telemetry & OpenTelemetry/Langfuse Exporters (`src/batuta/telemetry/`)

Create `src/batuta/telemetry/` (`schemas.py`, `store.py`, `exporters.py`, `__init__.py`):

#### 2.1 `src/batuta/telemetry/schemas.py`
```python
class SpanRecord(BaseModel):
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    ticket_id: str
    thread_id: str
    agent_role: str
    phase: str
    requested_rank: int | None = None
    resolved_rank: int | None = None
    provider: str | None = None
    model: str | None = None
    fallback_index: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    hydrated_entries_used: int = 0
    estimated_tokens_saved: int = 0
    duration_ms: float = 0.0
    status: Literal["OK", "ERROR", "CIRCUIT_TRIPPED", "HITL_PAUSED"] = "OK"
    error_message: str | None = None
    started_at: str
    ended_at: str


class TicketBudgetSnapshot(BaseModel):
    ticket_id: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    span_count: int = 0


class TelemetryDashboardMetrics(BaseModel):
    total_tickets_tracked: int
    total_spans: int
    total_tokens: int
    total_cost_usd: float
    daily_cost_usd: float
    estimated_tokens_saved_by_hydration: int
    debate_average_turns: float
    debate_deadlock_rate: float
    verification_pass_rate: float
    by_agent_role: dict[str, dict[str, float | int]]
```

#### 2.2 `src/batuta/telemetry/store.py` (`TelemetryStore`)
- Durable WAL-mode SQLite store (`.batuta/telemetry.db`):
  1. `record_span(span: SpanRecord) -> None`: inserts into `telemetry_spans` and forwards asynchronously/non-blockingly to any registered `SpanExporter`.
  2. `get_ticket_usage(ticket_id: str) -> TicketBudgetSnapshot`: aggregates `SUM(prompt_tokens)`, `SUM(completion_tokens)`, `SUM(total_tokens)`, `SUM(estimated_cost_usd)` for `ticket_id`.
  3. `get_daily_cost_usd(day_utc: str | None = None) -> float`: sums `estimated_cost_usd` for the current UTC date (`YYYY-MM-DD`).
  4. `record_hydration_savings(ticket_id: str, thread_id: str, active_entries_count: int, tokens_saved_per_entry: int = 650) -> None`: records avoided re-investigation token savings whenever `hydrate_context` injects verified `ACTIVE` `.batuta/knowledge/` entries (`docs/02` line 92)!
  5. `get_dashboard_metrics() -> TelemetryDashboardMetrics`: computes global totals, per-role pass/fail & token breakdowns, average debate turns, deadlock rate, and hydration token savings.

#### 2.3 `src/batuta/telemetry/exporters.py`
- Define `SpanExporter` protocol (`export_span(span: SpanRecord) -> None`):
  1. `JsonlFileExporter(path: str | Path)`: appends OpenTelemetry-shaped JSON lines locally for offline trace inspection.
  2. `OtlpHttpSpanExporter(endpoint_url: str, headers: dict[str, str] | None = None)`: formats OTLP `/v1/traces` JSON (`resourceSpans -> scopeSpans -> spans` with `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `batuta.rank`, `batuta.ticket_id` attributes) and posts via `httpx.Client(timeout=3.0)` (catching network errors safely so tracing never crashes worker runs!).
  3. `LangfuseHttpExporter(host: str, public_key: str, secret_key: str)`: posts generation/span ingestion events to `/api/public/ingestion` using Basic Auth when `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` are set.

---

### Step 3: Circuit Breakers, HITL Governance Policies, Audit Log & Notifications (`src/batuta/governance/`)

Create `src/batuta/governance/` (`config.py`, `circuit_breaker.py`, `policies.py`, `audit_log.py`, `notifications.py`, `__init__.py`):

#### 3.1 `src/batuta/governance/circuit_breaker.py` (`TicketCircuitBreaker` & `CircuitBreakerTrippedError`)
```python
class CircuitBreakerTrippedError(RuntimeError):
    def __init__(
        self,
        ticket_id: str,
        reason: Literal["MAX_TOKENS", "MAX_COST_USD", "MAX_WALL_TIME", "MAX_DAILY_COST_USD"],
        observed_value: float,
        limit_value: float,
    ) -> None: ...
```
- `TicketCircuitBreaker(config: CircuitBreakerConfig, telemetry_store: TelemetryStore)`:
  - Tracks per-ticket start monotonic timestamp (`start_ticket_timer(ticket_id)`).
  - `check_before_step(ticket_id: str) -> None`:
    1. Checks elapsed wall time (`time.monotonic() - started > max_wall_time_seconds_per_ticket`) -> raises `CircuitBreakerTrippedError(..., reason="MAX_WALL_TIME", ...)`.
    2. Queries `usage = telemetry_store.get_ticket_usage(ticket_id)`:
       - `usage.total_tokens >= config.max_tokens_per_ticket` -> raises `CircuitBreakerTrippedError(..., reason="MAX_TOKENS", ...)`.
       - `usage.total_cost_usd >= config.max_cost_usd_per_ticket` -> raises `CircuitBreakerTrippedError(..., reason="MAX_COST_USD", ...)`.
    3. Queries `daily = telemetry_store.get_daily_cost_usd()`:
       - `daily >= config.max_daily_cost_usd` -> raises `CircuitBreakerTrippedError(..., reason="MAX_DAILY_COST_USD", ...)`.
- **Wire Optional Telemetry & Circuit Breaker Context into `ModelRegistry` (`src/batuta/gateway/model_registry.py`):**
  - Add optional `attach_telemetry(telemetry_store: TelemetryStore | None, circuit_breaker: TicketCircuitBreaker | None = None)` and contextvar `active_telemetry_context(ticket_id, thread_id, phase)` (using standard-library `contextvars.ContextVar`, default `None` so all Phase 1–3 callers have zero overhead and zero behavior change!).
  - Whenever `active_telemetry_context` is set during `chat_completion` / `achat_completion`:
    1. Calls `circuit_breaker.check_before_step(ticket_id)` BEFORE invoking the LLM.
    2. Extracts `usage.prompt_tokens` and `usage.completion_tokens` (falling back to `len(text) // 4` estimation when mocked/local endpoints omit usage), computes `estimate_call_cost_usd(...)`, and writes a `SpanRecord` into `telemetry_store`!
    3. Calls `circuit_breaker.check_before_step(ticket_id)` AFTER recording usage so runaway token spikes trip immediately!

#### 3.2 `src/batuta/governance/policies.py` (`GovernancePolicyEngine`)
Per `docs/04` Phase 4 (*"Configure HITL interrupts in LangGraph for high-impact actions, including database schema migrations, dependency upgrades, or modifications touching sensitive security modules"*):
- `evaluate_pre_flight_targets(target_files: list[str]) -> list[str]`: returns human-readable policy trigger reasons if any target file matches schema migrations, dependency manifests, or security modules in `config/governance.yaml`.
- `evaluate_post_patch_diff(modified_files: list[str], git_diff: str) -> list[str]`:
  - Inspects actual modified files AND diff lines (`+...`) AFTER `run_implementer` to catch **undeclared** high-impact changes even if `target_files` looked benign:
    - SQL DDL keywords in added diff lines (`ALTER TABLE`, `DROP TABLE`, `DROP COLUMN`, `CREATE INDEX CONCURRENTLY`, `op.drop_table`, `op.alter_column`).
    - Edits to dependency manifests (`pyproject.toml`, `requirements.txt`, `package.json`, `Cargo.toml`, `Dockerfile*`).
    - Edits touching security/CI paths (`auth`, `crypto`, `jwt`, `.github/workflows/`).

#### 3.3 `src/batuta/governance/audit_log.py` (`GovernanceAuditLog`)
- Durable SQLite table `governance_audit_events` (`.batuta/governance_audit.db`):
  - Fields: `audit_event_id`, `thread_id`, `ticket_id`, `hitl_stage`, `decision`, `reviewer_identity`, `revision_instructions`, `diff_sha256`, `attestation_sha256`, `created_at`.
  - `attestation_sha256 = hashlib.sha256(f"{thread_id}|{ticket_id}|{hitl_stage}|{decision}|{reviewer_identity}|{revision_instructions or ''}|{diff_sha256}|{created_at}".encode("utf-8")).hexdigest()`.
  - Provides `record_decision(...) -> AuditAttestationRecord` and `list_events(ticket_id: str | None = None) -> list[AuditAttestationRecord]`.

#### 3.4 `src/batuta/governance/notifications.py` (`InterruptNotifier`)
- Dispatches instant mobile/remote alerts whenever a workflow pauses at an HITL interrupt (`docs/02` Section 6 & `docs/03` Section 1.2):
  - Formats concise mobile card payload (`thread_id`, `ticket_id`, `risk_level`, `trigger_reason`, `dashboard_url = f"{base_url}/?thread={thread_id}"`).
  - Supports:
    1. Generic signed JSON webhooks (`webhook_urls` in `config/governance.yaml`, signed with optional `X-Batuta-Signature-256` HMAC header).
    2. `ntfy` push notifications (`POST <ntfy_topic_url>` with `Title`, `Priority: urgent` on `CRITICAL`/`HIGH`, and `Click` action URL).
    3. In-memory / SQLite recent notifications buffer (`list_recent_notifications()`) so PWA clients and unit tests can inspect dispatched alerts deterministically.

---

### Step 4: Hardened Phase 4 LangGraph Workflow (`src/batuta/graph/state.py` & `workflow.py`)

#### 4.1 Upgrade `src/batuta/graph/state.py`
1. Expand `HitlStage` and `BatutaPhase1State["status"]` (preserving all Phase 1–3 literals untouched):
   - Add `"POST_PATCH_POLICY"` and `"CIRCUIT_BREAKER"` to `HitlStage`.
   - Add `"CIRCUIT_BREAKER_TRIPPED"` to `BatutaPhase1State["status"]`.
2. Add `NotRequired` Phase 4 state fields on `BatutaPhase1State`:
   ```python
   policy_gate_approved: NotRequired[bool]
   circuit_breaker_error: NotRequired[str | None]
   attestation_records: NotRequired[list[dict]]
   ```

#### 4.2 Add `build_phase4_graph` in `src/batuta/graph/workflow.py`
**IMPORTANT:** Keep `build_phase1_graph`, `build_phase2_graph`, and `build_phase3_graph` 100% untouched!

1. Extend `WorkflowDependencies` with optional Phase 4 dependencies (defaulting to `None` so existing callers never break):
   ```python
   telemetry_store: TelemetryStore | None = None
   circuit_breaker: TicketCircuitBreaker | None = None
   governance_policy: GovernancePolicyEngine | None = None
   audit_log: GovernanceAuditLog | None = None
   notifier: InterruptNotifier | None = None
   ```
2. Implement `build_phase4_graph(deps: WorkflowDependencies, checkpointer: Any | None = None) -> Any`:
   - Wraps every node execution inside `active_telemetry_context(ticket_id=..., thread_id=..., phase=...)` and catches `CircuitBreakerTrippedError`:
     - If `CircuitBreakerTrippedError` is raised in ANY node (`run_deliberation`, `run_implementer`, `run_verification`, `run_peer_review`):
       1. Immediately destroys any active sandbox container (`deps.sandbox_manager.destroy(sandbox_id)`).
       2. Records `"CIRCUIT_TRIPPED"` span in `TelemetryStore`.
       3. Sets `status = "CIRCUIT_BREAKER_TRIPPED"`, `hitl_stage = "CIRCUIT_BREAKER"`, `circuit_breaker_error = str(exc)`, and routes directly to `hitl_escalation` (which fires `InterruptNotifier` and halts via `interrupt()`)!
   - Records `telemetry_store.record_hydration_savings(...)` inside `hydrate_context` whenever `len(hydrated["active"]) > 0`.
   - **Post-Patch High-Impact Policy Gate (`post_patch_policy_gate` after `run_peer_review` approves, BEFORE `publish_draft_pr`):**
     - Runs `policy_triggers = governance_policy.evaluate_post_patch_diff(modified_files, git_diff)`.
     - If `policy_triggers` is non-empty and `not state.get("policy_gate_approved")`:
       - Sets `hitl_stage = "POST_PATCH_POLICY"` and pauses at `hitl_escalation` (presenting the exact schema migration / dependency / security module diff summary to the human operator and firing push/webhook alerts via `InterruptNotifier`!).
       - When approved (`decision == "APPROVE"`), sets `policy_gate_approved = True` and proceeds to `publish_draft_pr` (re-committing from the preserved workspace or branch)!
   - **Immutable Safety-Gate Resume Enforcement (`hitl_escalation`):**
     - Records every `HumanApprovalDecision` in `deps.audit_log.record_decision(...)` and appends the `AuditAttestationRecord` to `state["attestation_records"]` BEFORE resuming.
     - **Hard Safety Guard:** If `stage in ("VERIFICATION", "PEER_REVIEW", "CIRCUIT_BREAKER")` and `decision == "APPROVE"`:
       - NEVER jump to `publish_draft_pr`! Because verification failed, peer review vetoed, or the circuit breaker tripped, `"APPROVE"` at those stages ONLY acknowledges escalation and routes cleanly to `run_retrospective` with `status = "ESCALATED_HITL"` (whereas `"REVISE"` — when `not gitleaks_failed` — resets the ticket retry counter/timer and routes back through `provision_sandbox -> run_implementer -> run_verification -> run_peer_review`!). Thus, **zero unverified or vetoed diffs can ever reach `publish_draft_pr`**.

---

### Step 5: Standalone MCP Control Server (`stdio` + Authenticated HTTP/SSE) (`src/batuta/mcp_server/`)

Implement `docs/02` Section 6, `docs/03` Section 1.2, `docs/04` Phase 4, and `docs/System Prompts & Agent Blueprints.md` Section 10:

#### 5.1 `src/batuta/mcp_server/prompts.py`
- Define `MCP_BRIDGE_SYSTEM_PROMPT` verbatim-aligned with `docs/System Prompts & Agent Blueprints.md` Section 10.
- Implement `format_interrupt_for_modality(payload: InterruptReviewPayload, modality: Literal["cli", "mobile", "voice"] = "cli") -> str`:
  - `"voice"`: ultra-concise 2–3 sentence spoken summary suitable for TTS/voice assistants.
  - `"mobile"`: compact Markdown summary card optimized for narrow mobile viewports.
  - `"cli"`: detailed Markdown review card with bulleted architectural, security, and diff stats.

#### 5.2 `src/batuta/mcp_server/service.py` (`BatutaControlService`)
Central transport-agnostic control service shared by MCP `stdio`, MCP HTTP/SSE, and the Mobile PWA REST API:
- Maintains a registry of active/interrupted `thread_id`s persisted in `BacklogStore` + LangGraph `checkpointer`:
- **5 MCP Resources (`read_resource(uri: str) -> dict[str, Any]`):**
  1. `workflow://threads/active`: lists `IN_PROGRESS`, `PAUSED_PREEMPTED`, and `ESCALATED_HITL` tickets/threads.
  2. `workflow://interrupts/pending`: lists all paused threads with their active `InterruptReviewPayload` from `graph.get_state(config)`.
  3. `workflow://backlog/queue`: lists queued `TRACK_A_FEATURE` and `TRACK_B_BUG` tickets ordered by priority.
  4. `workflow://tickets/{ticket_id}/audit-bundle`: returns condensed `ImplementationSpec`, `TestPlan`, `AuditVerdict` (design + diff), `VerificationReport`, `pr_url`, and `GovernanceAuditLog` attestations for `{ticket_id}`.
  5. `knowledge://store/status`: returns `.batuta/knowledge/` counts & entries grouped by `ACTIVE`, `SUSPECT`, and `QUARANTINED`, plus `estimated_tokens_saved_by_hydration` from `TelemetryStore`!
- **6 MCP Tools (`call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]`):**
  1. `list_pending_approvals()` -> list of pending `InterruptReviewPayload` dicts.
  2. `get_interrupt_context(thread_id: str, modality: str = "cli")` -> full `InterruptReviewPayload` + formatted summary string.
  3. `submit_human_decision(thread_id: str, action: Literal["APPROVE", "REVISE", "ABORT"], reviewer_identity: str, feedback: str | None = None)`:
     - Validates `reviewer_identity` is non-empty; requires non-empty `feedback` when `action == "REVISE"`.
     - Resumes the LangGraph `thread_id` via `Command(resume=HumanApprovalDecision(...).model_dump())` (which enforces immutable gate verification and writes `GovernanceAuditLog` attestation!), updates `BacklogStore` status accordingly, and returns the updated workflow status & attestation hash!
  4. `inject_priority_feature(title: str, spec: str, target_files: list[str], priority: int = 90)`:
     - Clamps `priority` to `[80, 100]`, submits `TRACK_A_FEATURE` via `DualTrackScheduler` (triggering immediate Track B preemption!), and returns the created `BacklogTicket`.
  5. `pause_or_preempt_worker(thread_id: str | None = None)`:
     - Signals `PreemptionCoordinator.trigger_track_a_preemption(thread_id)` so active background workers pause cleanly at the next node boundary.
  6. `review_knowledge_entry(entry_id: str, action: Literal["VALIDATE", "QUARANTINE", "PRUNE"], reviewer_identity: str)`:
     - Executes the requested lifecycle transition on `KnowledgeStore` (`validated=True`, `validated=False`, or `prune_confirmed=True`), saves `.batuta/knowledge/`, logs an audit event in `GovernanceAuditLog`, and returns the `RetrospectiveAction`.

#### 5.3 `src/batuta/mcp_server/protocol.py` (`McpJsonRpcHandler`)
Implement complete Model Context Protocol JSON-RPC 2.0 request/response handling:
- Supports methods:
  - `initialize` (returns `protocolVersion: "2024-11-05"`, `capabilities: {"tools": {}, "resources": {}, "prompts": {}}`, `serverInfo: {"name": "batuta-mcp-control", "version": "1.0.0"}`)
  - `notifications/initialized` & `ping`
  - `tools/list` (JSON Schema input definitions for all 6 tools) & `tools/call`
  - `resources/list`, `resources/templates/list` (for `workflow://tickets/{ticket_id}/audit-bundle`), & `resources/read`
  - `prompts/list` & `prompts/get` (`present_hitl_interrupt`)
- Include `run_stdio_server(handler: McpJsonRpcHandler)` reading newline-delimited JSON-RPC messages from `sys.stdin` and writing responses to `sys.stdout` (flushing immediately), plus an optional `build_fastmcp_server(service)` helper if the `mcp` package is installed.

#### 5.4 `src/batuta/mcp_server/http_server.py` (`BatutaControlHttpServer`)
Asyncio HTTP/1.1 + SSE server (`asyncio.start_server` on `host:port`, supporting `port=0` ephemeral binding for tests!):
1. **Authentication Middleware:**
   - Reads expected control token from explicit `auth_token` parameter or `os.environ.get("BATUTA_CONTROL_TOKEN")`.
   - Public routes (no token required so browsers can install & render the login shell): `GET /`, `GET /manifest.webmanifest`, `GET /sw.js`, `GET /healthz`, and `POST /webhooks/github` (which authenticates via GitHub `X-Hub-Signature-256`!).
   - Protected routes (`/mcp`, `/sse`, and all `/api/v1/*` endpoints): require `Authorization: Bearer <token>` (constant-time `hmac.compare_digest`); return HTTP `401 {"error": "Unauthorized"}` if missing or invalid!
2. **Endpoints:**
   - `POST /mcp`: Streamable HTTP MCP JSON-RPC 2.0 endpoint delegating to `McpJsonRpcHandler`.
   - `GET /sse`: Authenticated Server-Sent Events stream (`Content-Type: text/event-stream`) emittingMCP endpoint metadata and live `hitl_interrupt` events!
   - `GET /api/v1/approvals`: calls `service.call_tool("list_pending_approvals", {})`.
   - `GET /api/v1/interrupts/{thread_id}`: calls `service.call_tool("get_interrupt_context", {"thread_id": thread_id, "modality": "mobile"})`.
   - `POST /api/v1/approvals/{thread_id}/decide`: calls `service.call_tool("submit_human_decision", ...)`.
   - `POST /api/v1/features`: calls `service.call_tool("inject_priority_feature", ...)`.
   - `POST /api/v1/workers/preempt`: calls `service.call_tool("pause_or_preempt_worker", ...)`.
   - `GET /api/v1/backlog`: reads `workflow://backlog/queue`.
   - `GET /api/v1/knowledge/status`: reads `knowledge://store/status`.
   - `POST /api/v1/knowledge/{entry_id}/review`: calls `service.call_tool("review_knowledge_entry", ...)`.
   - `GET /api/v1/telemetry/summary`: returns `TelemetryStore.get_dashboard_metrics().model_dump()`.
   - `POST /webhooks/github`: verifies `X-Hub-Signature-256` and dispatches to `GitHubIssueSync.handle_webhook_event(...)`.

---

### Step 6: Mobile-First PWA Approval Dashboard (`src/batuta/dashboard/`)

Create `src/batuta/dashboard/__init__.py` and `src/batuta/dashboard/static/{index.html, manifest.webmanifest, sw.js}`:

1. **`manifest.webmanifest`**:
   - Valid PWA manifest (`name: "Batuta HITL Control"`, `short_name: "Batuta"`, `display: "standalone"`, `start_url: "/"`, dark theme colors).
2. **`sw.js` (Service Worker)**:
   - Caches the app shell (`/`, `/manifest.webmanifest`) for instant mobile loading and handles `push` + `notificationclick` events to focus/open the interrupted `?thread=<thread_id>` card!
3. **`index.html` (Mobile-First Responsive Single-Page UI)**:
   - Clean, touch-friendly mobile layout (`<meta name="viewport" content="width=device-width, initial-scale=1">`) with:
     - Bearer Token / Passkey session bar (stored only in `sessionStorage`, sent as `Authorization: Bearer ...`).
     - **Pending Approvals Tab:** Renders condensed mobile cards (`ticket_id`, color-coded `risk_level` badge, `trigger_reason`, architectural summary, security verdict, diff stats), reviewer identity input, optional revision notes textarea, and one-tap **Approve**, **Request Revision**, and **Abort** buttons wired to `POST /api/v1/approvals/{thread_id}/decide`.
     - **Telemetry & Budget Tab:** Displays total tokens, daily USD spend vs. cap, hydration token savings, verification pass rate, and debate average turns from `GET /api/v1/telemetry/summary`.
     - **Knowledge Hygiene Tab:** Lists `SUSPECT` and `QUARANTINED` entries from `GET /api/v1/knowledge/status` with **Validate / Quarantine / Prune** buttons wired to `POST /api/v1/knowledge/{entry_id}/review`.
     - **Quick Feature Inject Modal:** Submits high-priority Track A features to `POST /api/v1/features`.

---

### Step 7: Benchmarking & N-Tier Routing Evaluation Suite (`src/batuta/benchmark/` & `config/benchmarks.yaml`)

Implement `docs/04` Phase 4 (*"Establish evaluation benchmarks using historical repository issues to tune agent prompts and optimize provider-agnostic N-tier capability rankings, step-up escalation thresholds, and ordered fallback chains across Google AI, OpenAI, Anthropic, and local models"*):

#### 7.1 Create `config/benchmarks.yaml`
Define 5 representative historical benchmark issues spanning difficulty levels (`SIMPLE_LINT_BUG`, `SINGLE_FILE_LOGIC_BUG`, `MULTI_MODULE_CONCURRENCY_BUG`, `SECURITY_INJECTION_FIX`, `CROSS_CUTTING_FEATURE`) and 3 candidate routing profiles (`local_first_step_up`, `mid_tier_baseline`, `top_rank_only`).

#### 7.2 Create `src/batuta/benchmark/schemas.py` & `runner.py`
```python
class BenchmarkCase(BaseModel):
    case_id: str
    title: str
    complexity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    min_capable_rank: int = Field(ge=1)
    simulated_tokens_per_attempt: int = 3500
    target_files: list[str]


class RoutingProfileConfig(BaseModel):
    profile_name: str
    initial_implementer_rank: int = Field(ge=1)
    step_up_on_first_failure: bool = False
    max_attempts: int = 3


class ProfileEvaluationResult(BaseModel):
    profile_name: str
    cases_total: int
    cases_resolved: int
    resolution_rate: float
    average_attempts: float
    step_up_escalations: int
    total_tokens: int
    total_estimated_cost_usd: float
    cost_per_resolved_case_usd: float


class RoutingOptimizationReport(BaseModel):
    evaluated_profiles: list[ProfileEvaluationResult]
    recommended_profile: str
    recommended_agent_overrides: dict[str, dict[str, int]]
    rationale: str
```
- `BenchmarkSuiteRunner`:
  - Evaluates each `RoutingProfileConfig` across all `BenchmarkCase` items using `ModelRegistry` cost/tier metadata (and optional live workflow replay or deterministic rank-capability simulation).
  - Selects `recommended_profile` maximizing `resolution_rate` first and minimizing `cost_per_resolved_case_usd` second (demonstrating why `local_first_step_up` / `mid_tier_baseline` achieves top-tier resolution rates at a fraction of `top_rank_only` cost!).

---

### Step 8: CLI Phase 4 Subcommands (`src/batuta/cli.py`)

Extend `src/batuta/cli.py` while keeping all existing Phase 1–3 subcommands (`run`, `resume`, `scan`, `inject-feature`, `worker-once`, `post-merge`) 100% backward-compatible:

1. Update `--phase` on `run` and `resume` to `choices=[1, 2, 3, 4], default=4` (wiring `TelemetryStore`, `TicketCircuitBreaker`, `GovernancePolicyEngine`, `GovernanceAuditLog`, and `InterruptNotifier` into `_build_deps` when `phase == 4`).
2. Add four new Phase 4 subcommands:
   - **`batuta mcp-stdio`**:
     - Args: `--backlog-db`, `--telemetry-db`, `--audit-db`, `--models-config`, `--sandbox-config`, `--governance-config`, `--knowledge-dir`, `--postgres-dsn`, `--dry-run`.
     - Launches the JSON-RPC 2.0 MCP server over `stdin`/`stdout` for Claude Code, Gemini CLI, Codex, and IDE clients.
   - **`batuta serve`**:
     - Args: `--host` (default `"127.0.0.1"`), `--port` (default `8765`), `--auth-token` (falls back to `BATUTA_CONTROL_TOKEN`), `--backlog-db`, `--telemetry-db`, `--audit-db`, `--models-config`, `--sandbox-config`, `--governance-config`, `--knowledge-dir`, `--postgres-dsn`, `--dry-run`.
     - Runs `BatutaControlHttpServer` serving `/mcp`, `/sse`, `/api/v1/*`, `/webhooks/github`, and the Mobile-First PWA Approval Dashboard at `/`.
   - **`batuta telemetry`**:
     - Args: `--telemetry-db` (default `".batuta/telemetry.db"`), `--export-jsonl` (optional path).
     - Prints `TelemetryStore.get_dashboard_metrics()` JSON (and optionally exports spans to JSONL).
   - **`batuta benchmark`**:
     - Args: `--benchmarks-config` (default `"config/benchmarks.yaml"`), `--models-config` (default `"config/models.yaml"`).
     - Executes `BenchmarkSuiteRunner` and prints `RoutingOptimizationReport` JSON.

---

## 3. Comprehensive Phase 4 Verification & Test Plan (`tests/`)

All **14 existing Phase 1–3 test files** MUST pass unchanged, plus you MUST create 5 new test files covering every Phase 4 exit criterion from `docs/02`, `docs/03`, `docs/04`, and `docs/System Prompts & Agent Blueprints.md`:

### 3.1 New Test File 1: `tests/test_telemetry_and_circuit_breaker.py`
1. `test_telemetry_tracks_tokens_cost_hydration_savings_and_otel_export(tmp_path, monkeypatch)`:
   - Attach `TelemetryStore` + `JsonlFileExporter` to `ModelRegistry`, run completions inside `active_telemetry_context`, record hydration savings, and assert `get_dashboard_metrics()` accurately reports `total_tokens`, `total_cost_usd`, `estimated_tokens_saved_by_hydration`, and writes valid JSONL trace spans.
2. `test_token_and_wall_time_circuit_breakers_halt_runaway_workflow(tmp_path)`:
   - Configure `max_tokens_per_ticket=500` (and separately `max_wall_time_seconds_per_ticket=0.01`).
   - Run `build_phase4_graph` where an agent exceeds the token cap -> assert `CircuitBreakerTrippedError` is caught cleanly, active sandbox container is destroyed immediately, `status == "CIRCUIT_BREAKER_TRIPPED"`, and workflow pauses at `hitl_escalation` (`hitl_stage == "CIRCUIT_BREAKER"`).

### 3.2 New Test File 2: `tests/test_governance_and_notifications.py`
1. `test_post_patch_policy_engine_catches_schema_migration_and_dependency_edits(tmp_path)`:
   - Verify `GovernancePolicyEngine.evaluate_post_patch_diff(...)` flags diffs containing `+ALTER TABLE users DROP COLUMN ...`, edits to `pyproject.toml`, and edits to `src/auth/rbac.py`.
2. `test_interrupt_notifier_dispatches_signed_webhooks_and_records_alert(tmp_path)`:
   - Mock `httpx.Client.post` (or local async receiver) and verify `InterruptNotifier` sends signed `X-Batuta-Signature-256` mobile alert payloads with `?thread=<thread_id>` deep links when `hitl_escalation` triggers.
3. `test_governance_audit_log_computes_deterministic_sha256_attestation(tmp_path)`:
   - Record an approval decision in `GovernanceAuditLog` and verify `attestation_sha256` round-trips from SQLite and changes if any field is tampered with.

### 3.3 New Test File 3: `tests/test_mcp_control_server.py`
1. `test_mcp_jsonrpc_initialize_list_and_read_all_resources_and_tools(tmp_path)`:
   - Exercise `McpJsonRpcHandler` across `initialize`, `tools/list` (assert all 6 tools exist), `resources/list` & `resources/read` (`workflow://threads/active`, `workflow://interrupts/pending`, `workflow://backlog/queue`, `workflow://tickets/{id}/audit-bundle`, `knowledge://store/status`), and `prompts/get` (`cli`, `mobile`, `voice` modalities).
2. `test_mcp_submit_human_decision_resumes_breaking_change_and_blocks_unsafe_bypass(tmp_path)`:
   - **Subtest A (Legitimate Resume):** Pause a `build_phase4_graph` thread at `BREAKING_CHANGE` HITL -> inspect via `list_pending_approvals` & `get_interrupt_context` -> call `submit_human_decision(..., action="APPROVE", reviewer_identity="cto@org")` -> assert thread resumes through sandbox, verification, peer review, and `PR_READY`, with `GovernanceAuditLog` attestation persisted!
   - **Subtest B (Immutable Safety Gate Enforcement):** Pause a thread on `GITLEAKS_SECRETS` / failed `VERIFICATION` -> call `submit_human_decision(..., action="APPROVE", reviewer_identity="rogue@org")` -> assert `pr_url is None` and `DraftPRPublisher.publish` is NEVER called!

### 3.4 New Test File 4: `tests/test_mobile_pwa_dashboard.py`
1. `test_http_server_serves_pwa_shell_and_enforces_bearer_auth_on_control_apis(tmp_path)`:
   - Start `BatutaControlHttpServer(port=0, auth_token="secret-tok")` and query with `httpx.AsyncClient`:
     - `GET /`, `GET /manifest.webmanifest`, `GET /sw.js` -> HTTP `200` with valid HTML/JSON/JS.
     - `GET /api/v1/approvals` & `POST /mcp` WITHOUT token -> HTTP `401`.
     - `GET /api/v1/approvals`, `GET /api/v1/telemetry/summary`, `POST /api/v1/features`, `POST /api/v1/knowledge/{id}/review`, and `POST /mcp` WITH `Authorization: Bearer secret-tok` -> HTTP `200`!
2. `test_mobile_dashboard_remote_hitl_approval_end_to_end(tmp_path)`:
   - Trigger a high-impact `POST_PATCH_POLICY` interrupt on `build_phase4_graph` -> verify `InterruptNotifier` recorded mobile push alert -> fetch pending card via `GET /api/v1/interrupts/{thread_id}` -> submit `POST /api/v1/approvals/{thread_id}/decide` (`{"action": "APPROVE", "reviewer_identity": "mobile@ops"}`) -> assert PR is published and thread completes!

### 3.5 New Test File 5: `tests/test_benchmark_and_phase4_e2e.py`
1. `test_benchmark_suite_runner_evaluates_profiles_and_recommends_optimal_routing`:
   - Run `BenchmarkSuiteRunner` against `config/benchmarks.yaml` and `config/models.yaml`.
   - Assert `RoutingOptimizationReport` evaluates all 3 profiles, computes non-zero resolution rates and cost metrics, and recommends a cost-efficient step-up profile over `top_rank_only`.
2. `test_unattended_multi_ticket_operation_within_budget_zero_unapproved_high_risk_merges(tmp_path)`:
   - Queue a mix of autonomous `TRACK_B_BUG` tickets (including 1 touching `migrations/001.sql`) and a `TRACK_A_FEATURE` ticket.
   - Run consecutive `DualTrackScheduler.run_next_ticket(graph)` cycles on `build_phase4_graph`:
     - Assert `TRACK_A_FEATURE` executes first within token budget (`PR_READY`).
     - Assert low-risk `TRACK_B_BUG` resolves end-to-end (`PR_READY`).
     - Assert high-risk `migrations/001.sql` ticket halts at HITL (`ESCALATED_HITL`, zero unapproved PRs!) and emits a push notification.

---

## 4. Final Definition of Done (Verification Commands)

Before declaring Phase 4 (and Batuta v1.0) complete, the implementing agent MUST execute all six commands below from the repository root and confirm **zero errors and 100% green tests**:

```bash
# 1. Editable install check (registers static PWA package-data)
.venv/bin/pip install --no-deps -e .

# 2. Static lint check (zero warnings/errors across entire codebase)
.venv/bin/ruff check src/ tests/

# 3. Static type check (zero errors across all packages)
.venv/bin/mypy src/batuta/

# 4. Full Phase 1 + Phase 2 + Phase 3 + Phase 4 test suite (all 19 test modules)
.venv/bin/pytest -v tests/

# 5. CLI Routing Benchmark & Telemetry Smoke Test
.venv/bin/python -m batuta.cli benchmark --benchmarks-config config/benchmarks.yaml
.venv/bin/python -m batuta.cli telemetry --telemetry-db /tmp/opencode/smoke-telemetry.db

# 6. CLI Phase 4 End-to-End Dry-Run Smoke Test
.venv/bin/python -m batuta.cli run --phase 4 --dry-run --task-file <(cat << 'JSON'
{
  "ticket_id": "SMOKE-P4-001",
  "repo_url": ".",
  "base_branch": "main",
  "title": "Verify Phase 4 governed pipeline with circuit breakers & telemetry",
  "description": "Ensure Phase 4 execution records telemetry, enforces governance policies, and completes cleanly.",
  "target_files": ["src/batuta/gateway/model_registry.py"],
  "test_commands": ["pytest -q"],
  "lint_commands": ["ruff check ."]
}
JSON
)
```
