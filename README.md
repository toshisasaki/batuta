# Batuta: Autonomous Multi-Agent Software Engineering Platform

Batuta separates exploratory multi-agent architectural debate from deterministic, sandboxed code execution, testing, and security enforcement, backed by a living codebase memory and continuous retrospective layer.

---

## What Is Implemented (Phase 1)

### 1. Provider-Agnostic N-Tier Model Gateway & Sandbox Proxy
- **N-Tier Model Registry** (`src/batuta/gateway/model_registry.py`, `config/models.yaml`):
  - Resolves all LLM calls via relative capability ranks (`1..N`) without hardcoding vendor SDKs.
  - Supports LiteLLM normalization for `google` (`gemini/...`), `openai` (`openai/...`), `anthropic` (`anthropic/...`), and `openai_compatible` (local Ollama/vLLM endpoints with `api_base`).
  - Enforces `agent_overrides` rank clamping (`resolve_rank_for_agent`), error classification (`rate_limit`, `server_error`, `timeout`, `missing_credentials`), horizontal intra-rank failover (`invoke_with_failover`, `invoke_with_failover_async`), and vertical step-up rank promotion (`step_up_rank`).
  - Provides high-level sync/async `chat_completion` and `achat_completion` helpers with `ModelBindingMetadata` telemetry.
- **Local OpenAI-Compatible Sandbox Proxy** (`src/batuta/gateway/proxy.py`):
  - Exposes `POST /v1/chat/completions` (JSON and SSE streaming) and `GET /v1/models` over a host Unix Domain Socket (`gateway.sock`) and/or loopback TCP (`127.0.0.1:<port>`), with automatic loopback TCP fallback on Windows.
  - Authenticates sandbox requests using per-session bearer tokens (`Authorization: Bearer <token>`, rejecting unauthorized requests with HTTP `401`) so raw provider API keys never enter sandboxes.
  - Tracks per-session routing metadata (`get_last_routing_metadata`) for accurate PR and audit telemetry.

### 2. Living Codebase Memory & Phased Lifecycle
- **Schemas** (`src/batuta/knowledge/schemas.py`): `KnowledgeEntry` (with `git_blob_sha`, `unreferenced_runs`, and `quarantined_at`), `CandidateInsight`, `SessionAnnotation`, `RetrospectiveAction`, and `RetrospectiveReport`.
- **Knowledge Store** (`src/batuta/knowledge/store.py`, `.batuta/knowledge/`):
  - Pre-flight hydration (`hydrate_for_files`) against `architecture_map.json`, `failure_lessons.json`, `quarantine.json`, and `quirks_and_gotchas.md`.
  - Git blob SHA staleness detection (`compute_git_blob_shas`) using `git rev-parse HEAD:<file>` with `git hash-object` fallback.
  - Strict 4-state phased deprecation lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`), including unreferenced-run staleness tracking (`unreferenced_runs >= 5 -> SUSPECT`) and 30-day quarantine expiration (`prune_expired_quarantine`).
  - Atomic JSON persistence (`save()`) using temp-file write + `os.replace`.
- **Retrospective Curator** (`src/batuta/knowledge/retrospective.py`): Consolidates in-run discoveries, session annotations, validations, invalidations, and quarantine pruning at the end of every workflow run.

### 3. Pluggable Ephemeral Sandbox Runtime
- **Sandbox Manager** (`src/batuta/sandbox/manager.py`, `config/sandbox.yaml`):
  - Supports `docker` (`runsc` gVisor with automatic fallback to host `runc`/`crun`), `arapuca_vm` (libkrun microVM flags), and `arapuca_process` (OS-native fail-closed process isolation).
  - Enforces hardened container controls: `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--user=10001:10001`, writable `--tmpfs` mounts (`/tmp`, `/home/batuta`), resource quotas (`--cpus`, `--memory`, `--memory-swap`, `--pids-limit`), and execution timeouts (`exit_code=124`).
  - Strips host secrets (`ARAPUCA_*`, `*API_KEY*`, `*SECRET*`, `*TOKEN*`) via `sanitize_env()`.
  - Supports isolated git workspace cloning (`prepare_workspace`), both one-shot (`docker run --rm`) and persistent detached container execution (`start_container` + `docker exec`), and full cleanup (`destroy`).
- **Offline Container Toolchain** (`docker/`):
  - `docker/Dockerfile.sandbox`: Non-root `batuta` (`10001:10001`) image pre-installed with `aider-chat`, `ruff`, `mypy`, `pytest`, `semgrep`, `gitleaks`, and `socat`.
  - `docker/entrypoint.sh`: Bridges `/run/batuta/gateway.sock` to `127.0.0.1:18080` inside `--network=none` containers, configures git `safe.directory`, and checks out the task branch.
  - `docker/semgrep-rules.yaml`: Pre-cached offline SAST ruleset (`subprocess-shell-true`, `eval-injection`, `unsafe-yaml-load`, `unsafe-pickle-loads`, `sql-string-format`, `hardcoded-temp-file`).

### 4. Headless Coding Worker Harness
- **Coding Harness** (`src/batuta/workers/coding_harness.py`):
  - Builds token-disciplined prompts (`build_implementer_prompt`) with ticket specs, strict file scope constraints, `[ACTIVE]`/`[SUSPECT]` hydrated knowledge, repository quirks, and prior verification failure diagnostics.
  - Executes headless `aider` inside the sandbox routed through `ModelGatewayProxy` (`execute_patch`).
  - Inspects `git status --porcelain -uall` after execution and automatically reverts or removes any unauthorized modifications outside `target_files` (while allowing corresponding test files under `tests/` or `test_*`).

### 5. Deterministic Verification Gates
- **6-Gate Verification Runner** (`src/batuta/verification/gate_runner.py`):
  - Executes all 6 mandatory gates in strict sequence without skipping security/lint gates: `BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`.
  - Compresses noisy terminal output into token-bounded diagnostics (`extract_concise_error_summary`).
  - Computes deterministic escalation routing: `PROCEED_TO_SECURITY_DIFF_AUDIT`, `RETRY_SAME_RANK` (attempt 1), `STEP_UP_NEXT_RANK` (attempt 2+ when `current_rank < max_configured_rank`), or immediate `ESCALATE_HITL` (on any `GITLEAKS_SECRETS` failure, max attempts reached, or max rank exhausted).

### 6. Checkpointed LangGraph Control Plane & HITL
- **Typed State & HITL Schemas** (`src/batuta/graph/state.py`): `Phase1TaskInput`, `BatutaPhase1State`, `InterruptReviewPayload`, and `HumanApprovalDecision`.
- **StateGraph Workflow** (`src/batuta/graph/workflow.py`):
  - Full compiled LangGraph pipeline: `ingest_task -> hydrate_context -> provision_sandbox -> run_implementer -> run_verification -> {publish_draft_pr | retry_same_rank | step_up_next_rank | hitl_escalation} -> run_retrospective -> END`.
  - Durable checkpointing via `create_checkpointer()` using `AsyncPostgresSaver` (`BATUTA_POSTGRES_DSN`) with automatic `MemorySaver` fallback for local/offline runs.
  - Human-in-the-Loop (`hitl_escalation`) pauses via `langgraph.types.interrupt()` (destroying active sandboxes before pausing) and resumes via `Command(resume=...)` supporting `APPROVE`, `REVISE` (looping back to `provision_sandbox` when no secrets leaked), and `ABORT`.

### 7. Draft PR Publisher & CLI
- **Draft PR Publisher** (`src/batuta/vcs/pr_publisher.py`):
  - Enforces hard safety pre-checks requiring `overall_passed == True` and explicit `GITLEAKS_SECRETS` pass before committing, pushing, or opening a draft PR via `gh pr create --draft`.
  - Formats PR descriptions with ticket metadata, attempt count, model routing telemetry, modified/test files, and the 6-gate verification results table.
- **CLI Entrypoint** (`src/batuta/cli.py`, `batuta` console script):
  - `batuta run --task-file <path>` executes the full checkpointed pipeline with an ephemeral `ModelGatewayProxy` (exits `0` on completion, `2` on HITL interrupt).
  - `batuta resume --thread-id <id> --decision {APPROVE,REVISE,ABORT} --reviewer <id>` resumes an interrupted HITL workflow thread.

---

## Repository Layout

```text
batuta/
├── .batuta/knowledge/            # Living codebase memory JSON & markdown artifacts
├── config/
│   ├── models.yaml               # Provider-agnostic N-tier ranking & fallback chains
│   └── sandbox.yaml              # Docker / Arapuca driver & resource quota config
├── docker/
│   ├── Dockerfile.sandbox        # Hardened non-root sandbox image
│   ├── entrypoint.sh             # UDS-to-loopback bridge & git branch init
│   └── semgrep-rules.yaml        # Offline SAST ruleset for --network=none
├── src/batuta/
│   ├── cli.py                    # CLI runner (batuta run / batuta resume)
│   ├── gateway/                  # ModelRegistry & ModelGatewayProxy
│   ├── graph/                    # LangGraph state, nodes, checkpointer & HITL
│   ├── knowledge/                # Schemas, KnowledgeStore & RetrospectiveCurator
│   ├── sandbox/                  # Pluggable SandboxManager
│   ├── vcs/                      # DraftPRPublisher
│   ├── verification/             # 6-gate VerificationGateRunner
│   └── workers/                  # HeadlessCodingHarness
└── tests/
    ├── test_phase1_pipeline.py       # Core unit & regression tests
    ├── test_gateway_and_proxy.py     # Failover, overrides, UDS/TCP & SSE proxy tests
    ├── test_knowledge_lifecycle.py   # Atomic save, git blob SHA & 4-state lifecycle tests
    ├── test_workflow_checkpoint.py   # LangGraph E2E, crash-resume & HITL interrupt tests
    └── test_docker_integration.py    # Env secret stripping, quotas & Docker inspect tests
```

---

## Quick Start

### Installation
```bash
pip install -e ".[dev]"
```

### Run a Task (Dry-Run Smoke Test)
```bash
batuta run --dry-run --task-file task.json
# or
python -m batuta.cli run --dry-run --task-file task.json
```

Example `task.json`:
```json
{
  "ticket_id": "SMOKE-001",
  "repo_url": ".",
  "base_branch": "main",
  "title": "Verify Phase 1 smoke pipeline",
  "description": "Ensure end-to-end LangGraph workflow executes cleanly.",
  "target_files": ["src/batuta/gateway/model_registry.py"],
  "test_commands": ["pytest -q"],
  "lint_commands": ["ruff check ."]
}
```

### Resume an Interrupted HITL Thread
```bash
batuta resume \
  --thread-id batuta-TICKET-1 \
  --decision REVISE \
  --reviewer dev@example.com \
  --instructions "Handle empty input edge case" \
  --postgres-dsn "$BATUTA_POSTGRES_DSN"
```

---

## Verification & Testing

```bash
# Static lint check
ruff check src/ tests/

# Static type check
mypy src/batuta/

# Full automated test suite
pytest -v tests/
```
