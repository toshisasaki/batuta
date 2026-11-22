# Batuta: Autonomous Multi-Agent Software Engineering Platform

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement, backed by a living codebase memory and continuous retrospective layer.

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

#### 2. Living Codebase Memory & Phased Lifecycle
- **Schemas** (`src/batuta/knowledge/schemas.py`): `KnowledgeEntry` (with `git_blob_sha`, `unreferenced_runs`, and `quarantined_at`), `CandidateInsight` (with blueprint alias normalization), `SessionAnnotation` (`HYDRATE`, `DEBATE`, `IMPLEMENT`, `VERIFY`, `CODE_REVIEW`, `HITL`), `RetrospectiveAction`, and `RetrospectiveReport`.
- **Knowledge Store** (`src/batuta/knowledge/store.py`, `.batuta/knowledge/`):
  - Pre-flight hydration (`hydrate_for_files`) against `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md`.
  - Git blob SHA staleness detection (`compute_git_blob_shas`) using `git rev-parse HEAD:<file>` with `git hash-object` fallback.
  - Strict 4-state phased deprecation lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`), including unreferenced-run staleness tracking (`unreferenced_runs >= 5 -> SUSPECT`) and 30-day quarantine expiration (`prune_expired_quarantine`).
  - Atomic JSON persistence (`save()`) using temp-file write + `os.replace`.
- **Retrospective Curator** (`src/batuta/knowledge/retrospective.py`): Consolidates in-run discoveries, session annotations, validations, invalidations, and quarantine pruning across deliberation, implementation, verification, and peer review.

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

#### 7. Checkpointed LangGraph Control Plane, Draft PR Publisher & CLI
- **LangGraph Workflows** (`src/batuta/graph/state.py`, `workflow.py`):
  - `build_phase2_graph` (default): `ingest_task -> hydrate_context -> run_deliberation -> provision_sandbox -> run_implementer -> run_verification -> run_peer_review -> publish_draft_pr -> run_retrospective -> END`.
  - Supports stage-aware HITL `interrupt()` & `Command(resume=...)` across `DEBATE_DEADLOCK`, `BREAKING_CHANGE`, `VERIFICATION`, and `PEER_REVIEW` (including sandbox-preserving `peer_review_rework` on 1st rejection and automatic HITL escalation on 2 consecutive peer-review vetoes).
  - Keeps `build_phase1_graph` fully intact for `--phase 1` and backward compatibility.
  - Durable checkpointing via `create_checkpointer()` using `AsyncPostgresSaver` (`BATUTA_POSTGRES_DSN`) with `MemorySaver` fallback.
- **Draft PR Publisher** (`src/batuta/vcs/pr_publisher.py`):
  - Blocks publishing unless verification passed, `GITLEAKS_SECRETS` explicitly passed, and post-implementation peer review approved the diff; renders deliberation, test plan, verification table, and security/QA diff audit summaries in the PR body.
- **CLI Entrypoint** (`src/batuta/cli.py`, `batuta` console script):
  - `batuta run --phase {1,2} --task-file <path>` (defaults to `--phase 2`, exits `0` on completion and `2` on HITL interrupt).
  - `batuta resume --phase {1,2} --thread-id <id> --decision {APPROVE,REVISE,ABORT} --reviewer <id>` resumes interrupted HITL threads.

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
│   ├── cli.py                    # CLI runner (batuta run / batuta resume, --phase 1|2)
│   ├── deliberation/             # Phase 2 schemas, prompts, AST context, personas, group chat & peer review
│   ├── gateway/                  # ModelRegistry & ModelGatewayProxy
│   ├── graph/                    # LangGraph state, Phase 1 & Phase 2 graphs, checkpointer & HITL
│   ├── knowledge/                # Schemas, KnowledgeStore & RetrospectiveCurator
│   ├── sandbox/                  # Pluggable SandboxManager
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
    └── test_phase2_workflow_e2e.py   # Phase 2 E2E, deadlock/breaking-change HITL & rework/veto tests
```

---

## Quick Start

### Installation
```bash
pip install -e ".[dev]"
# Optional AutoGen / AG2 group chat adapter:
pip install -e ".[dev,ag2]"
```

### Run a Task (Phase 2 Dry-Run Smoke Test)
```bash
batuta run --phase 2 --dry-run --task-file task.json
# or
python -m batuta.cli run --phase 2 --dry-run --task-file task.json
```

Example `task.json`:
```json
{
  "ticket_id": "SMOKE-P2-001",
  "repo_url": ".",
  "base_branch": "main",
  "title": "Verify Phase 2 multi-agent deliberation & peer review pipeline",
  "description": "Ensure bounded 6-turn debate, spec/test-plan handoff, verification, and diff audit execute cleanly.",
  "target_files": ["src/batuta/gateway/model_registry.py"],
  "test_commands": ["pytest -q"],
  "lint_commands": ["ruff check ."]
}
```

### Resume an Interrupted HITL Thread
```bash
batuta resume \
  --phase 2 \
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

# Full automated test suite (Phase 1 + Phase 2)
pytest -v tests/
```
