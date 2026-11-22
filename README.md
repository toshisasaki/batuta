# Batuta: Autonomous Multi-Agent Software Engineering Platform

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement, backed by a living codebase memory, dual-track autonomous backlog, lossless priority preemption, and continuous retrospective layer.

---

## What Is Implemented

### Phase 1 — Foundation, Pluggable Sandbox & Deterministic Pipeline

#### 1. Provider-Agnostic N-Tier Model Gateway & Sandbox Proxy
- **N-Tier Model Registry** (`src/batuta/gateway/model_registry.py`, `config/models.yaml`):
  - Resolves all LLM calls via relative capability ranks (`1..N`) without hardcoding vendor SDKs.
  - Supports LiteLLM normalization for `google` (`gemini/...`), `openai` (`openai/...`), `anthropic` (`anthropic/...`), and `openai_compatible` (local Ollama/vLLM endpoints with `api_base`).
  - Enforces `agent_overrides` rank clamping (`resolve_rank_for_agent`), error classification (`rate_limit`, `server_error`, `timeout`, `missing_credentials`), horizontal intra-rank failover (`invoke_with_failover`, `invoke_with_failover_async`), and vertical step-up rank promotion (`step_up_rank`).
  - Provides high-level sync/async `chat_completion` and `achat_completion` helpers with `ModelBindingMetadata` telemetry.
- **Local OpenAI-Compatible Sandbox Proxy** (`src/batuta/gateway/proxy.py`):
  - Exposes `POST /v1/chat/completions` (JSON and SSE streaming) and `GET /v1/models` over a host Unix Domain Socket (`gateway.sock`) and/or loopback TCP (`127.0.0.1:<port>`), with automatic loopback TCP fallback on Windows.
  - Authenticates sandbox requests using per-session bearer tokens (`Authorization: Bearer <token>`, rejecting unauthorized requests with HTTP `401`) so raw provider API keys never enter sandboxes.
  - Tracks per-session routing metadata (`get_last_routing_metadata`) for accurate PR and audit telemetry.

#### 2. Living Codebase Memory, AST Hashing & Phased Lifecycle
- **Schemas** (`src/batuta/knowledge/schemas.py`): `KnowledgeEntry` (with `git_blob_sha`, `ast_symbol_hash`, `unreferenced_runs`, and `quarantined_at`), `CandidateInsight` (with blueprint alias normalization), `SessionAnnotation` (`SCAN`, `TRIAGE`, `HYDRATE`, `DEBATE`, `IMPLEMENT`, `VERIFY`, `CODE_REVIEW`, `POST_MERGE`, `HITL`), `RetrospectiveAction`, and `RetrospectiveReport`.
- **Knowledge Store** (`src/batuta/knowledge/store.py`, `.batuta/knowledge/`):
  - Pre-flight hydration (`hydrate_for_files`) against `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md`.
  - Git blob SHA (`compute_git_blob_shas`) and canonical Python AST symbol digest (`compute_ast_symbol_hashes`) staleness detection—comment/formatting edits keep entries `ACTIVE`, while structural signature changes transition them to `SUSPECT`.
  - Strict 4-state phased deprecation lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`), including unreferenced-run staleness tracking (`unreferenced_runs >= 5 -> SUSPECT`) and 30-day quarantine expiration (`prune_expired_quarantine`).
  - Atomic JSON persistence (`save()`) using temp-file write + `os.replace`.
- **Retrospective & Post-Merge Curator** (`src/batuta/knowledge/retrospective.py`, `curator_agent.py`):
  - `RetrospectiveCuratorAgent.curate_post_run()` distills failure diagnostics at Rank 1 and anchors promoted lessons with `git_blob_sha` and `ast_symbol_hash`.
  - `RetrospectiveCuratorAgent.sync_merged_pr()` inspects merged PR diffs, validates unchanged AST entries, deprecates entries for deleted files through the phased lifecycle, and indexes new `src/*.py` modules as `COMPONENT_BOUNDARY` entries in `architecture_map.json`.

#### 3. Pluggable Ephemeral Sandbox Runtime
- **Sandbox Manager** (`src/batuta/sandbox/manager.py`, `config/sandbox.yaml`):
  - Supports `docker` (`runsc` gVisor with automatic fallback to host `runc`/`crun`), `arapuca_vm` (libkrun microVM flags), and `arapuca_process` (OS-native fail-closed process isolation).
  - Enforces hardened container controls: `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--user=10001:10001`, writable `--tmpfs` mounts (`/tmp`, `/home/batuta`), resource quotas (`--cpus`, `--memory`, `--memory-swap`, `--pids-limit`), and execution timeouts (`exit_code=124`).
  - Strips host secrets (`ARAPUCA_*`, `*API_KEY*`, `*SECRET*`, `*TOKEN*`) via `sanitize_env()`.
  - Supports isolated git workspace cloning (`prepare_workspace`), both one-shot (`docker run --rm`) and persistent detached container execution (`start_container` + `docker exec`), and full cleanup (`destroy`).
- **Offline Container Toolchain** (`docker/`):
  - `docker/Dockerfile.sandbox`: Non-root `batuta` (`10001:10001`) image pre-installed with `aider-chat`, `ruff`, `mypy`, `pytest`, `semgrep`, `gitleaks`, and `socat`.
  - `docker/entrypoint.sh`: Bridges `/run/batuta/gateway.sock` to `127.0.0.1:18080` inside `--network=none` containers, configures git `safe.directory`, and checks out the task branch.
  - `docker/semgrep-rules.yaml`: Pre-cached offline 10-rule OWASP/CWE SAST ruleset (`subprocess-shell-true`, `eval-injection`, `unsafe-yaml-load`, `unsafe-pickle-loads`, `sql-string-format`, `hardcoded-temp-file`, `tls-verify-disabled`, `weak-crypto-hash`, `unsafe-tar-extractall`, `unsafe-xml-etree`).

#### 4. Headless Coding Worker Harness & Deterministic Verification Gates
- **Coding Harness** (`src/batuta/workers/coding_harness.py`):
  - Builds token-disciplined prompts (`build_implementer_prompt`) with ticket specs, signed-off `ImplementationSpec` and `TestPlan`, strict file scope constraints, `[ACTIVE]`/`[SUSPECT]` hydrated knowledge, repository quirks, and prior failure diagnostics.
  - Executes headless `aider` inside the sandbox routed through `ModelGatewayProxy` (`execute_patch`) and automatically reverts unauthorized edits outside allowed target/planned files.
- **6-Gate Verification Runner** (`src/batuta/verification/gate_runner.py`):
  - Executes all 6 mandatory gates in strict sequence: `BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`.
  - Safely merges allowlisted `TestPlan.required_commands` into `UNIT_TESTS` (`DiffSpecValidator.sanitize_test_plan_commands`) while blocking shell metacharacters and arbitrary executables.
  - Compresses noisy terminal output into token-bounded diagnostics (`extract_concise_error_summary`) and computes deterministic retry/escalation routing (immediate `ESCALATE_HITL` on any `GITLEAKS_SECRETS` failure).

---

### Phase 2 — Multi-Agent Deliberation Plane & Post-Implementation Peer Review

#### 5. Bounded 6-Turn Deliberation Plane & Unanimous 3-Way Consensus Gate
- **Structured Contracts & Prompts** (`src/batuta/deliberation/schemas.py`, `prompts.py`):
  - Defines Pydantic v2 contracts for `ImplementationSpec`, `FileModificationPlan`, `TestPlan`, `TestCaseSpec`, `AuditVerdict`, `SecurityFinding`, `QADiffReviewVerdict`, `DebateTurnRecord`, `DeliberationResult`, and `PeerReviewResult`.
  - Enforces the hard `is_unanimous_consensus` predicate requiring `ImplementationSpec.consensus_status == "FINALIZED"`, `TestPlan.qa_sign_off == "APPROVED"`, and `AuditVerdict.verdict == "APPROVED"` (`PRE_IMPLEMENTATION_DESIGN`).
- **Repository Map & AST Compression** (`src/batuta/deliberation/repo_context.py`):
  - `RepoContextExtractor` builds compact tracked file trees, Python `ast` symbol outlines, bounded target file slices, and pre-hydrated `[ACTIVE]`/`[SUSPECT]` knowledge sections.
- **Provider-Agnostic Personas & Bounded Group Chat** (`src/batuta/deliberation/personas.py`, `group_chat.py`):
  - `LeadArchitectAgent`, `QATestStrategistAgent`, and `SecurityStandardsAuditorAgent` run at Top Rank (`max_rank`) via `ModelRegistry` with code-fence JSON extraction and 1 inline self-repair retry.
  - `BatutaGroupChatOrchestrator` enforces the strict 6-turn (2-round) cap with Round-1 early exit upon unanimous 3-way sign-off, breaking-change HITL flagging, deadlock diagnostics, and offline `--dry-run` mode.
  - `AG2GroupChatAdapter` provides optional AutoGen / AG2 (`pip install -e ".[ag2]"`) group-chat execution with seamless native fallback.

#### 6. Deterministic Diff-vs-Spec Validator & Post-Implementation Peer Critique Gate
- **Diff & Test Validator** (`src/batuta/verification/diff_validator.py`):
  - `DiffSpecValidator` extracts full workspace git diffs (including newly created untracked files), verifies all modified/created/deleted files against `ImplementationSpec.file_plans`, verifies required `TestPlan.test_cases` files and test functions exist, and sanitizes `TestPlan.required_commands`.
- **Post-Implementation Peer Reviewer** (`src/batuta/deliberation/peer_review.py`):
  - `PostImplementationPeerReviewer` gates PR creation on deterministic spec/test diff checks, Security `POST_IMPLEMENTATION_DIFF` audit (`APPROVED` vs `CHANGES_REQUIRED` / `REJECTED_VETO`), and QA diff sign-off.

---

### Phase 3 — Autonomous Bug Discovery, Dual-Track Backlog & Lossless Preemption

#### 7. Autonomous Repository Scanner & Analyzer (`src/batuta/scanner/`)
- **Static & AST Collectors** (`static_collectors.py`): Offline Python AST detector (`AST-SEC-EVAL`, `AST-SEC-SHELL-TRUE`, `AST-SEC-UNSAFE-YAML`, `AST-BUG-MUTABLE-DEFAULT`, `AST-BUG-SILENT-EXCEPT`, `AST-PERF-NO-TIMEOUT`, `AST-DEBT-GOD-FUNCTION`) plus optional sanitized `ruff` and `semgrep` JSON collectors.
- **Scanner Analyzer Agent** (`analyzer.py`, `schemas.py`, `prompts.py`): Evaluates findings on numbered code slices starting at Rank 1, automatically stepping up (`rank + 1`) with expanded local call-graph context when `confidence_score < 0.75` or `escalated_to_next_rank=True`, and filtering low-confidence false positives (`< 0.60`).

#### 8. Embedding-Based Deduplication & Triage Router (`src/batuta/triage/`, `src/batuta/backlog/embeddings.py`)
- **Offline Embeddings** (`embeddings.py`): Deterministic 256-dim feature-hashing embedder (`DeterministicHashEmbedder`) with `cosine_similarity` and optional `LiteLLMEmbedder` fallback.
- **Deduplicator** (`deduplicator.py`): Combines exact title/file-set matching with semantic similarity thresholds (`>= 0.88` automatic duplicate; `0.72..0.88` ambiguous band triggering rank step-up adjudication).
- **Triage Router** (`router.py`, `schemas.py`, `prompts.py`): Enforces `TRACK_A_FEATURE` (`priority_score` `80..100`, `preempt_active_track_b=True`) vs. `TRACK_B_BUG` (`priority_score` `1..79` ordered `CRITICAL SECURITY > HIGH BUG > MEDIUM PERFORMANCE > LOW TECH_DEBT`) and triggers `requires_hitl_gate=True` on sensitive targets (auth, crypto, billing, migrations, schemas, CI/Dockerfiles).

#### 9. Persistent Dual-Track Backlog, GitHub Sync & Lossless Preemption (`src/batuta/backlog/`, `src/batuta/graph/`)
- **Durable SQLite Queue** (`backlog/store.py`): WAL-mode `BacklogStore` with atomic `claim_next_runnable()` ordering `TRACK_A_FEATURE` ahead of all `TRACK_B_BUG` severities and tracking `PAUSED_PREEMPTED` state.
- **GitHub Webhook & Issue Sync** (`backlog/github_sync.py`): Constant-time HMAC-SHA256 `verify_github_signature()`, `issues` (`type:feature` / `type:bug` + `agent:queued`) and merged `pull_request` webhook dispatcher, and `publish_finding_issue()`.
- **Preemption Coordinator & Dual-Track Scheduler** (`backlog/scheduler.py`) + **Phase 3 LangGraph Workflow** (`graph/workflow.py` `build_phase3_graph`):
  - Adds `triage_governance_gate`, cooperative lossless preemption interrupts (`PREEMPTED_BY_TRACK_A`) that destroy active ephemeral containers while preserving checkpointed deliberation state, and `RetrospectiveCuratorAgent` consolidation.
  - Keeps `build_phase1_graph` and `build_phase2_graph` intact for `--phase 1` / `--phase 2`.
- **Draft PR Publisher** (`src/batuta/vcs/pr_publisher.py`): Blocks publishing unless verification passed, `GITLEAKS_SECRETS` explicitly passed, and post-implementation peer review approved the diff; renders deliberation, test plan, verification table, and security/QA diff audit summaries.
- **CLI Entrypoint** (`src/batuta/cli.py`, `batuta` console script):
  - `batuta run --phase {1,2,3} --task-file <path>` (defaults to `--phase 3`).
  - `batuta resume --phase {1,2,3} --thread-id <id> --decision {APPROVE,REVISE,ABORT} --reviewer <id>`.
  - `batuta scan --repo <path>` — scans repository and enqueues deduplicated `TRACK_B_BUG` items.
  - `batuta inject-feature --title <t> --description <d> --target-files ...` — injects a priority `TRACK_A_FEATURE` item.
  - `batuta worker-once` — claims and executes (or resumes) the highest-priority queued ticket.
  - `batuta post-merge --ticket-id <id> --repo <path>` — marks ticket `MERGED` and synchronizes `.batuta/knowledge/`.

---

## Repository Layout

```text
batuta/
├── .batuta/knowledge/            # Living codebase memory JSON & markdown artifacts
├── .githooks/pre-commit          # Pre-commit secret guard, ruff check & ruff format check
├── config/
│   ├── models.yaml               # Provider-agnostic N-tier ranking, fallbacks & agent overrides
│   └── sandbox.yaml              # Docker / Arapuca driver & resource quota config
├── docker/
│   ├── Dockerfile.sandbox        # Hardened non-root sandbox image
│   ├── entrypoint.sh             # UDS-to-loopback bridge & git branch init
│   └── semgrep-rules.yaml        # Offline 10-rule OWASP/CWE SAST ruleset
├── src/batuta/
│   ├── cli.py                    # CLI runner (run, resume, scan, inject-feature, worker-once, post-merge)
│   ├── backlog/                  # Embeddings, SQLite BacklogStore, GitHubIssueSync & DualTrackScheduler
│   ├── deliberation/             # Phase 2 schemas, prompts, AST context, personas, group chat & peer review
│   ├── gateway/                  # ModelRegistry & ModelGatewayProxy
│   ├── graph/                    # LangGraph state, Phase 1/2/3 graphs, checkpointer, preemption & HITL
│   ├── knowledge/                # Schemas, AST-aware KnowledgeStore, RetrospectiveCurator & CuratorAgent
│   ├── sandbox/                  # Pluggable SandboxManager
│   ├── scanner/                  # Static/AST collectors & ScannerAnalyzerAgent
│   ├── triage/                   # Deduplicator & TriageRouterAgent
│   ├── vcs/                      # DraftPRPublisher
│   ├── verification/             # 6-gate VerificationGateRunner & DiffSpecValidator
│   └── workers/                  # HeadlessCodingHarness
└── tests/
    ├── test_phase1_pipeline.py       # Phase 1 core unit & regression tests
    ├── test_gateway_and_proxy.py     # Failover, overrides, UDS/TCP & SSE proxy tests
    ├── test_knowledge_lifecycle.py   # Atomic save, git blob SHA & 4-state lifecycle tests
    ├── test_workflow_checkpoint.py   # Phase 1 LangGraph E2E, crash-resume & HITL tests
    ├── test_docker_integration.py    # Env secret stripping, quotas & Docker inspect tests
    ├── test_deliberation_group_chat.py # 6-turn debate, Round-1 exit, deadlock & AST context tests
    ├── test_diff_and_sast_gates.py   # DiffSpecValidator, command sanitizer & 10-rule Semgrep tests
    ├── test_peer_review_gate.py      # Post-implementation peer review & PR gating tests
    ├── test_phase2_workflow_e2e.py   # Phase 2 E2E, deadlock/breaking-change HITL & rework/veto tests
    ├── test_scanner_and_analyzer.py  # AST collector, confidence step-up & false-positive filtering tests
    ├── test_triage_and_deduplication.py # Semantic dedup, 0.72..0.88 step-up & priority/governance tests
    ├── test_dual_track_and_github.py # Track A/B queue ordering, GitHub webhooks & HMAC tests
    ├── test_preemption_and_phase3_e2e.py # Lossless Track-B preemption & sensitive-module governance tests
    └── test_post_merge_curator.py    # AST symbol hash hydration & post-merge architecture sync tests
```

---

## Quick Start

### Installation
```bash
pip install -e ".[dev]"
# Optional AutoGen / AG2 group chat adapter:
pip install -e ".[dev,ag2]"
```

### Autonomous Scan, Priority Feature Injection & Worker Cycle (Dry-Run)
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

### Run a Single Task Directly
```bash
batuta run --phase 3 --dry-run --task-file task.json
```

### Resume an Interrupted HITL Thread
```bash
batuta resume \
  --phase 3 \
  --thread-id batuta-TICKET-1 \
  --decision REVISE \
  --reviewer dev@example.com \
  --instructions "Handle empty input edge case" \
  --postgres-dsn "$BATUTA_POSTGRES_DSN"
```

---

## Verification & Testing

```bash
# Static lint & format check
ruff check src/ tests/
ruff format --check src/ tests/

# Static type check
mypy src/batuta/

# Full automated test suite (Phase 1 + Phase 2 + Phase 3)
pytest -v tests/
```
