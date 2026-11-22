# Batuta Architecture, Execution Flow & Threat Model

## 1. Vision & Goals

**Batuta** (*Portuguese for "conductor's baton"*) is an autonomous multi-agent software engineering platform designed to bridge the gap between **exploratory AI reasoning** and **deterministic, auditable software delivery**.

Most coding agents collapse architectural planning, code editing, test execution, and credential access into a single unconstrained loop. When an agent hallucinates an API, silently weakens a test, leaks a secret, or burns through an API budget, there is no structural boundary to stop it.

Batuta is built around six core goals:

1. **Strict Separation of Deliberation and Execution:** Exploratory multi-agent debate (Architect, QA Strategist, Security Auditor) happens on the host control plane and produces strict, schema-validated contracts (`ImplementationSpec`, `TestPlan`, `AuditVerdict`) *before* any code is written. Code generation runs in an isolated, network-disabled sandbox and is checked deterministically against those contracts.
2. **Provider-Agnostic N-Tier Intelligence:** No vendor lock-in. Every agent requests a relative capability rank (`1..N`) rather than a hardcoded model ID. Batuta routes requests through local open-weight models first when appropriate, fails over horizontally across providers on rate limits/outages, and steps up vertically to stronger reasoning tiers only when verification fails or confidence is low.
3. **Deterministic, Unbypassable Safety Gates:** Every patch must pass a 6-gate verification pipeline (`BUILD → LINTER → GITLEAKS_SECRETS → SEMGREP_SAST → UNIT_TESTS → INTEGRATION_TESTS`), a deterministic diff-vs-spec validator, and a post-implementation peer review. Human `"APPROVE"` decisions **cannot** bypass failed verification gates, leaked secrets, or security vetoes.
4. **Living Codebase Memory:** Rather than rediscovering architectural quirks and past failure modes from scratch on every ticket, Batuta maintains a versioned knowledge store anchored to Git blob SHAs and Python AST symbol hashes, automatically detecting staleness through a 4-state lifecycle (`ACTIVE → SUSPECT → QUARANTINED → PRUNED`).
5. **Dual-Track Autonomy with Lossless Preemption:** Background autonomous bug discovery (`Track B`) continuously hardens the repository, while human-requested features (`Track A`) can immediately preempt in-progress background work at safe graph checkpoints and resume it later without losing state.
6. **Enterprise Governance & Remote Human-in-the-Loop (HITL):** Hard circuit breakers (tokens, USD cost, wall time, daily budget), declarative high-impact policy gates (schema migrations, dependency manifests, security modules), SHA-256 human approval attestations, OpenTelemetry/Langfuse observability, an MCP Control Server, and a Mobile-first PWA dashboard keep humans firmly in command.

---

## 2. System Architecture

Batuta is organized into six cooperating planes:

```mermaid
flowchart TB
    subgraph Remote["Remote Control & Observability Plane"]
        PWA["Mobile-First PWA Dashboard<br/>(HTTP / SSE)"]
        MCP["MCP Control Server<br/>(stdio & Streamable HTTP)"]
        OTEL["Telemetry Store & Exporters<br/>(SQLite WAL, JSONL, OTLP, Langfuse)"]
        NOTIF["Interrupt Notifier<br/>(Signed Webhooks & ntfy)"]
    end

    subgraph Control["Control & Governance Plane (Host)"]
        CLI["batuta CLI"]
        LG["LangGraph State Machine<br/>(Unified Workflow Graph + Checkpointer)"]
        CB["Circuit Breakers & Policy Engine<br/>(governance.yaml + SHA-256 Audit Log)"]
        SCHED["Dual-Track Scheduler & Preemption<br/>(BacklogStore SQLite + GitHub Sync)"]
    end

    subgraph Intel["Deliberation & Gateway Plane (Host)"]
        GW["N-Tier Model Registry<br/>(LiteLLM + Horizontal Failover + Step-Up)"]
        PROXY["Model Gateway Proxy<br/>(UDS / Loopback TCP + Session Bearer Token)"]
        DEB["Bounded 6-Turn Deliberation<br/>(Architect, QA Strategist, Security Auditor)"]
        PRV["Post-Implementation Peer Reviewer"]
        SCAN["Scanner & Triage Router<br/>(AST/Ruff/Semgrep + Semantic Dedup)"]
    end

    subgraph Memory["Living Codebase Memory"]
        KS["KnowledgeStore (.batuta/knowledge/)<br/>(Git Blob SHA + Python AST Hashing)"]
        CUR["Retrospective & Post-Merge Curator"]
    end

    subgraph Sandbox["Ephemeral Execution Sandbox (--network=none)"]
        AIDER["Headless Coding Harness (Aider)<br/>+ Diff-Scope Enforcement"]
        GATES["6-Gate Verification Runner<br/>(Build, Lint, Gitleaks, Semgrep, Unit, Integration)"]
        DIFF["Deterministic Diff-vs-Spec Validator"]
    end

    subgraph VCS["Version Control & External"]
        GH["GitHub Draft PR Publisher (gh CLI)"]
        LLMS["LLM Providers<br/>(Ollama/vLLM, Gemini, OpenAI, Anthropic)"]
    end

    PWA <--> MCP
    MCP <--> LG
    CLI --> LG
    CLI --> SCHED
    SCHED --> LG
    SCAN --> SCHED
    LG <--> CB
    CB --> NOTIF
    LG --> OTEL
    GW --> OTEL
    LG <--> KS
    LG --> CUR --> KS
    LG --> DEB --> GW
    LG --> PRV --> GW
    GW --> LLMS
    PROXY --> GW
    LG --> AIDER
    AIDER -- "Session Token via UDS/Loopback" --> PROXY
    AIDER --> DIFF --> GATES
    LG --> GH
```

### Core Planes Explained

- **Control & Governance Plane (`src/batuta/graph/`, `src/batuta/governance/`, `src/batuta/backlog/`, `src/batuta/storage/`):** Orchestrates durable execution via the unified LangGraph state machine (`build_workflow_graph` with `WorkflowOptions`) backed by zero-setup WAL-mode `SqliteCheckpointSaver` (`.batuta/checkpoints.db`) or multi-host PostgreSQL (`AsyncPostgresSaver` + `FOR UPDATE SKIP LOCKED` `PostgresBacklogStore`, `PostgresTelemetryStore`, and `PostgresGovernanceAuditLog`). Enforces ticket/daily budgets via `TicketCircuitBreaker`, evaluates pre-flight and post-patch policies via `GovernancePolicyEngine`, enforces role-based access control (`operator` / `reviewer` / `admin`) on HMAC-SHA256 signed `btk.*` tokens (`ReviewerTokenManager`), and records SHA-256 human decision attestations.
- **Deliberation & Gateway Plane (`src/batuta/deliberation/`, `src/batuta/gateway/`, `src/batuta/scanner/`, `src/batuta/triage/`):** Routes all LLM calls through `ModelRegistry` (ranks `1..N`) with dynamic `litellm.model_cost` pricing and metered SSE streaming (`achat_completion_stream`). Runs bounded multi-agent design debates and post-implementation diff reviews. Exposes `ModelGatewayProxy` so sandboxed workers stream completions via a session-scoped bearer token (with ticket-level telemetry attribution) without ever seeing raw provider API keys.
- **Ephemeral Execution Sandbox (`src/batuta/sandbox/`, `src/batuta/workers/`, `src/batuta/verification/`, `src/batuta/vcs/`):** Provisions isolated workspaces via pluggable drivers (`docker` with `runsc`/gVisor fallback and persistent detached container reuse `reuse_container: true`, `arapuca_vm`, or `arapuca_process`) and multi-toolchain container profiles (`python`, `node`, `rust`, `go`, `polyglot`). Runs headless `aider` constrained to planned target files, validates the git diff against `ImplementationSpec`, auto-detects polyglot toolchains (`Cargo.toml`, `go.mod`, `package.json`, `pyproject.toml`) across all 6 offline verification gates, and publishes PRs/MRs via native **GitHub**, **GitLab**, or **Forgejo** REST APIs (with `gh` CLI fallback).
- **Living Codebase Memory (`src/batuta/knowledge/`):** Stores `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md` with Git blob SHA + polyglot symbol hashing (Python AST + `.ts/.js/.rs/.go`) and Top-K cross-module semantic lesson retrieval (`retrieve_semantic_entries`).
- **Remote Control & Observability Plane (`src/batuta/mcp_server/`, `src/batuta/dashboard/`, `src/batuta/telemetry/`):** Provides transport-agnostic MCP resources/tools/prompts over `stdio` and authenticated async HTTP/SSE (non-blocking `asyncio.to_thread` HITL resumes and webhooks), serves an XSS-hardened, live-SSE-updating Mobile PWA dashboard with an expandable Diff & Spec drawer, and records structured spans in SQLite/PostgreSQL with JSONL, OTLP, and Langfuse exporters.

---

## 3. Technology Stack

| Layer | Technology | Role in Batuta |
| :--- | :--- | :--- |
| **Runtime** | Python 3.11+ (`asyncio`, `typing`) | Core platform, CLI, async proxy, and HTTP/SSE control server |
| **Workflow Engine** | LangGraph (`langgraph`, `langgraph-checkpoint-postgres`) | Stateful DAG execution, HITL `interrupt()` / `Command(resume=...)`, durable checkpoints |
| **Data Validation** | Pydantic v2 (`pydantic>=2.7`) | Strict typed schemas for specs, test plans, verdicts, telemetry, configs, and MCP payloads |
| **LLM Abstraction** | LiteLLM (`litellm>=1.40`) | Unified provider routing (`openai_compatible`, `google`, `openai`, `anthropic`) & token accounting |
| **Multi-Agent Debate** | Native Orchestrator + optional AG2 (`ag2>=0.3`) | Bounded 6-turn Architect / QA / Security deliberation with structured JSON outputs |
| **Coding Harness** | Aider (`aider-chat` inside sandbox) | Headless patch generation routed strictly through `ModelGatewayProxy` |
| **Sandbox Isolation** | Docker / Podman + gVisor (`runsc`), Arapuca VM (`libkrun`), Arapuca Process | `--network=none`, `--read-only`, `--cap-drop=ALL`, non-root UID `10001`, resource quotas |
| **Static Verification** | `ruff`, `mypy`, `pytest`, `semgrep` (offline OWASP/CWE rules), `gitleaks` | 6-gate deterministic verification pipeline and pre-commit enforcement |
| **Persistence** | WAL-mode SQLite (`SqliteCheckpointSaver`, backlog, telemetry, audit) & Multi-Host PostgreSQL (`psycopg`, `FOR UPDATE SKIP LOCKED`) | Zero-setup local cross-process durability and horizontal multi-worker cluster scaling |
| **Observability** | SQLite/Postgres TelemetryStore, JSONL, OTLP HTTP (`/v1/traces`), Langfuse HTTP | Metered SSE token/USD tracking, dynamic LiteLLM cost sync, debate/verification KPIs, hydration savings |
| **Remote Control** | JSON-RPC 2.0 MCP (`stdio` + live pub/sub HTTP/SSE), HMAC-SHA256 `btk.*` tokens, XSS-hardened Vanilla PWA | IDE/CLI agent integration, anti-spoofing reviewer auth, and installable mobile diff-review dashboard |
| **VCS Integration** | Git + Native REST API (`GITHUB_TOKEN`, `GITLAB_TOKEN`, `FORGEJO_TOKEN`) + `gh` CLI fallback + HMAC-SHA256 Webhooks | Automated PR/MR creation, issue sync, and post-merge knowledge curation |

---

## 4. Execution Flow Diagrams

### 4.1 Governed Workflow (`build_workflow_graph`)

```mermaid
flowchart TD
    START([Start Task]) --> INGEST[1. ingest_task<br/>Initialize state & trace]
    INGEST --> HYDRATE[2. hydrate_context<br/>AST/Git SHA check + knowledge hydration]
    HYDRATE --> TGATE{3. triage_governance_gate<br/>Sensitive target or policy hit?}

    TGATE -- "Policy Triggered" --> HITL_T[HITL Interrupt:<br/>TRIAGE_GOVERNANCE]
    HITL_T -- "APPROVE + SHA-256 Attestation" --> DELIB
    HITL_T -- "ABORT" --> RETRO
    TGATE -- "Clear" --> DELIB

    DELIB[4. run_deliberation<br/>Architect / QA / Security ≤ 6 turns] --> DELIB_CHK{Consensus &<br/>No Breaking Change?}
    DELIB_CHK -- "Deadlock / Breaking Change" --> HITL_D[HITL Interrupt:<br/>DEBATE_DEADLOCK / BREAKING_CHANGE]
    HITL_D -- "APPROVE / REVISE" --> PROV
    HITL_D -- "ABORT" --> RETRO
    DELIB_CHK -- "Unanimous Sign-Off" --> PROV

    PROV[5. provision_sandbox<br/>Isolated workspace + proxy token] --> IMPL[6. run_implementer<br/>Headless Aider + diff-scope guard]
    IMPL --> VERIFY[7. run_verification<br/>Diff-vs-Spec + 6 Mandatory Gates]

    VERIFY --> VER_CHK{All 6 Gates<br/>Passed?}
    VER_CHK -- "GITLEAKS_SECRETS Failed" --> HITL_V[HITL Interrupt:<br/>VERIFICATION - Unbypassable]
    VER_CHK -- "Failed & Attempts Left" --> STEPUP[Vertical Rank Step-Up<br/>+ Re-implement]
    STEPUP --> IMPL
    VER_CHK -- "Exhausted / Circuit Breaker" --> HITL_V
    VER_CHK -- "All Passed" --> PEER[8. run_peer_review<br/>Security Diff Audit + QA Diff Sign-Off]

    PEER --> PEER_CHK{Peer Review<br/>Approved?}
    PEER_CHK -- "1st Rejection" --> IMPL
    PEER_CHK -- "2nd Rejection (2-Strike Veto)" --> HITL_P[HITL Interrupt:<br/>PEER_REVIEW - Unbypassable]
    PEER_CHK -- "Approved" --> PPGATE{9. post_patch_policy_gate<br/>Migrations / Deps / Security diff?}

    PPGATE -- "High-Impact Diff" --> HITL_PP[HITL Interrupt:<br/>POST_PATCH_POLICY]
    HITL_PP -- "APPROVE + SHA-256 Attestation" --> PR
    HITL_PP -- "REVISE" --> IMPL
    HITL_PP -- "ABORT" --> RETRO
    PPGATE -- "Clear" --> PR

    PR[10. publish_draft_pr<br/>Enforce Immutable Safety Gates + gh pr create --draft] --> RETRO[11. run_retrospective<br/>Curate failure lessons & metrics]
    RETRO --> END([RETROSPECTIVE_COMPLETE])
```

> **Circuit Breaker Enforcement:** At every node boundary and LLM invocation inside `active_telemetry_context`, `TicketCircuitBreaker` checks `max_tokens_per_ticket`, `max_cost_usd_per_ticket`, `max_wall_time_seconds_per_ticket`, and `max_daily_cost_usd`. Tripping any limit immediately tears down active sandboxes and pauses the thread at `CIRCUIT_BREAKER` HITL.

### 4.2 Multi-Agent Deliberation & Peer Review Sequence

```mermaid
sequenceDiagram
    autonumber
    participant G as LangGraph Orchestrator
    participant A as Lead Architect (Rank 3–4)
    participant Q as QA Test Strategist (Rank 3–4)
    participant S as Security Auditor (Rank 3–4)
    participant W as Sandboxed Implementer (Rank 2–4)

    G->>A: Hydrated Context + AST Repo Map + Task
    A-->>G: ImplementationSpec (file_plans, patterns, breaking_changes)
    G->>Q: ImplementationSpec + Repo Context
    Q-->>G: TestPlan (test_cases, required_commands, qa_sign_off)
    G->>S: ImplementationSpec + TestPlan
    S-->>G: AuditVerdict (DESIGN_REVIEW: APPROVED / REVISE / REJECT)

    alt Unanimous 3-Way Sign-Off in Round 1
        G->>W: Proceed immediately (Early Exit at Turn 3)
    else Revision Needed (up to Turn 6)
        G->>A: Incorporate QA & Security findings (Round 2)
        A-->>G: Finalized ImplementationSpec
        G->>Q: Re-verify TestPlan
        G->>S: Re-verify AuditVerdict
    end

    W-->>G: Git Diff + 6-Gate VerificationReport (ALL PASS)
    G->>S: Post-Implementation Diff Audit
    S-->>G: AuditVerdict (POST_IMPLEMENTATION_DIFF)
    G->>Q: Post-Implementation QA Diff Review
    Q-->>G: QADiffReviewVerdict
```

### 4.3 Autonomous Discovery & Lossless Dual-Track Preemption

```mermaid
flowchart LR
    SCAN["batuta scan<br/>(AST + Ruff + Semgrep)"] --> ANALYZE["ScannerAnalyzerAgent<br/>(Step-up if confidence < 0.75)"]
    ANALYZE --> DEDUP["Exact + Semantic Deduplicator<br/>(≥0.88 dup; 0.72–0.88 step-up)"]
    DEDUP --> TRIAGE["TriageRouterAgent<br/>Track B (Score 1–79)"]

    FEAT["Human Feature Request<br/>(CLI / MCP / GitHub Webhook)"] --> TRIAGE_A["TriageRouterAgent<br/>Track A (Score 80–100)"]

    TRIAGE --> QUEUE[("SQLite BacklogStore<br/>(WAL Mode)")]
    TRIAGE_A --> QUEUE
    TRIAGE_A -- "preempt_active_track_b=True" --> PREEMPT["PreemptionCoordinator<br/>Checkpoint Track B at safe node"]
    PREEMPT --> QUEUE
    QUEUE --> WORKER["DualTrackScheduler<br/>(batuta worker-once)"]
    WORKER -- "Executes Track A first,<br/>then resumes Track B losslessly" --> GRAPH["LangGraph Workflow"]
```

### 4.4 Sandbox Secret Isolation & Proxy Dataflow

```mermaid
flowchart LR
    subgraph Host["Host Process (Trusted)"]
        ENV["Host Env<br/>GEMINI_API_KEY<br/>OPENAI_API_KEY<br/>ANTHROPIC_API_KEY"]
        REG["ModelRegistry"]
        PRX["ModelGatewayProxy<br/>(Session Bearer Token)"]
        ENV --> REG --> PRX
    end

    subgraph Box["Sandbox Container (--network=none, UID 10001)"]
        SOC["entrypoint.sh<br/>(UDS ↔ 127.0.0.1 bridge)"]
        AID["Headless Aider<br/>OPENAI_API_KEY=<session-token>"]
        AID --> SOC
    end

    SOC -- "Mounted Unix Socket<br/>(gateway.sock)" --> PRX
    PRX -- "Outbound HTTPS<br/>(Host Network Only)" --> API["External LLM APIs"]
```

---

## 5. Threat Model & Security Boundaries

### 5.1 Trust Boundaries

1. **Boundary A — Host Control Plane vs. Ephemeral Sandbox:** Untrusted or LLM-generated code executes exclusively inside the sandbox. The sandbox has **no internet access** (`--network=none`), a read-only root filesystem (`--read-only`), dropped Linux capabilities (`--cap-drop=ALL`), `no-new-privileges:true`, non-root UID `10001:10001`, and resource quotas (CPU, RAM, PIDs, execution timeout).
2. **Boundary B — Provider Credentials vs. Sandbox Environment:** `SandboxManager.sanitize_env()` strips all `*API_KEY*`, `*SECRET*`, `*TOKEN*`, `AWS_*`, and `ARAPUCA_*` variables before launching containers/processes. The sandbox only receives a short-lived, per-session bearer token valid exclusively against `ModelGatewayProxy`.
3. **Boundary C — Remote Control Plane vs. External Callers:** `BatutaControlHttpServer` enforces constant-time (`hmac.compare_digest`) Bearer token authentication on `/mcp`, `/sse`, and all `/api/v1/*` routes, and HMAC-SHA256 signature verification (`X-Hub-Signature-256`) on `/webhooks/github`.
4. **Boundary D — Human Decisions vs. Immutable Safety Gates:** Even an authenticated human reviewer submitting `"APPROVE"` cannot force PR publication if any mandatory verification gate failed, `GITLEAKS_SECRETS` flagged a secret, or a post-implementation peer review veto is active.

### 5.2 Threat Matrix & Mitigations

| Threat (STRIDE) | Attack Vector | Batuta Mitigation |
| :--- | :--- | :--- |
| **Information Disclosure (Secrets Exfiltration)** | Malicious test/code inside sandbox reads env vars or curls secrets to an external host | `--network=none`, `sanitize_env()`, session-scoped proxy token, offline `GITLEAKS_SECRETS` gate, pre-commit secret guard |
| **Tampering (Unauthorized Scope / Supply Chain)** | Agent modifies CI workflows, `pyproject.toml`, auth modules, or unrelated files | `HeadlessCodingHarness` reverts out-of-scope edits; `DiffSpecValidator` checks file plans; `GovernancePolicyEngine` triggers HITL on migrations, manifests, and security paths |
| **Elevation of Privilege (Container Escape)** | Untrusted code exploits kernel or root privileges inside sandbox | Non-root UID `10001`, `--cap-drop=ALL`, `--read-only`, `no-new-privileges`, gVisor (`runsc`) or `arapuca_vm` (`libkrun`) microVM isolation |
| **Denial of Service (Runaway Spend / Infinite Loops)** | Agent loops endlessly on failing tests or spawns fork bombs | Bounded 6-turn deliberation, `max_attempts`, `pids_limit: 256`, container timeout (`exit_code=124`), `TicketCircuitBreaker` (token/USD/wall-time/daily limits) |
| **Spoofing / Unauthorized Remote Control** | Unauthenticated actor invokes MCP tools, forges GitHub webhooks, or spoofs another reviewer's identity | Mandatory `BATUTA_CONTROL_TOKEN` (fail-closed), HMAC-SHA256 signed `btk.*` reviewer tokens overwriting `reviewer_identity = claims.sub`, HMAC-SHA256 verification on `/webhooks/github`, and `webhook_secret_env` signed `X-Batuta-Signature-256` outbound alerts |
| **Cross-Site Scripting (Stored XSS in PWA)** | Malicious repository text or issue descriptions inject `<script>` into mobile approval cards | All dynamic fields in `dashboard/static/index.html` pass through `esc()` DOM text-node escaping before rendering |
| **Repudiation (Unaccountable Approvals)** | Disputed high-impact merge or approval without audit trail | `GovernanceAuditLog` writes an immutable SQLite record with reviewer identity, timestamp, decision, and deterministic `attestation_sha256` digest |
| **Prompt Injection via Repository Files** | Malicious comments in repo attempt to override agent instructions or bypass checks | Deliberation outputs are validated by strict Pydantic schemas; verification gates and diff-vs-spec checks are 100% deterministic (non-LLM); `TestPlan.required_commands` are strictly allowlisted |

### 5.3 Residual Risks & Operator Responsibilities

- **Host-side `batuta serve` exposure:** By default, `batuta serve` binds to `127.0.0.1:8765` over plaintext HTTP. For remote/mobile access, place it behind a TLS-terminating reverse proxy (Caddy, Nginx, Cloudflare Tunnel, or Tailscale) and use a high-entropy `BATUTA_CONTROL_TOKEN`.
- **Fallback from `runsc` to `runc`/`crun`:** If gVisor (`runsc`) is unavailable on the host, the Docker driver logs a warning and falls back to the host's default OCI runtime. For multi-tenant or untrusted third-party repos, ensure gVisor (`runsc`) or `arapuca_vm` (`libkrun`) is active.
- **Draft PRs Still Require Human Merge:** Batuta intentionally creates **draft** Pull Requests (`gh pr create --draft`). Final merge authority remains protected by your repository's branch protection rules and human code owners.
