# **05 \- Batuta: Phase 1 Technical Specification**

# **1\. Phase 1 Scope & Architecture Overview**

Phase 1 establishes Batuta's deterministic execution foundation: a pluggable sandbox runtime (Docker runc/gVisor and Arapuca microVM/process drivers), a checkpointed LangGraph state machine (Ingest \-\> HydrateContext \-\> ProvisionSandbox \-\> Implement \-\> Verify \-\> OpenDraftPR \-\> Retrospective), a headless coding worker harness, deterministic verification gates with N-tier vertical step-up escalation, and a provider-agnostic N-tier model registry.

## **Repository & Directory Layout**

```
batuta/
├── .batuta/
│   └── knowledge/
│       ├── architecture_map.json     # Invariant rules, component boundaries & blob SHAs
│       ├── quirks_and_gotchas.md      # Human and agent repository gotchas & patterns
│       ├── failure_lessons.json      # Structured historical failure lessons & resolutions
│       └── quarantine.json           # Quarantined entries pending human prune/restoration
├── config/
│   ├── models.yaml               # Provider-agnostic N-tier ranking & fallback config
│   └── sandbox.yaml              # Resource quotas, image tags, allowed toolchains
├── docker/
│   ├── Dockerfile.sandbox        # Hardened non-root sandbox image with pre-cached deps
│   └── entrypoint.sh             # Workspace initialization & git branch setup
├── src/batuta/
│   ├── gateway/
│   │   └── model_registry.py     # N-tier router (LiteLLM / OpenAI-compatible adapters)
│   ├── knowledge/
│   │   ├── schemas.py            # Knowledge entry, insight & retrospective schemas
│   │   ├── store.py              # Knowledge store hydration & lifecycle transition engine
│   │   └── retrospective.py      # Post-run annotation consolidation & retrospective runner
│   ├── sandbox/
│   ├── workers/
│   │   └── coding_harness.py     # Headless Aider / OpenHands CLI wrapper
│   ├── verification/
│   │   └── gate_runner.py        # Build, lint, gitleaks, semgrep, and test gates
│   ├── graph/
│   │   ├── state.py              # Typed LangGraph state schema & Pydantic contracts
│   │   └── workflow.py           # State machine nodes, retry routing & HITL interrupts
│   └── vcs/
│       └── pr_publisher.py       # Branch push & draft PR creation via gh CLI
└── tests/
    └── test_phase1_pipeline.py   # End-to-end sandbox & step-up escalation tests
```

# **2\. Pluggable Ephemeral Sandbox Environment (Docker / gVisor & Arapuca)**

## **Isolation & Security Controls**

To ensure untrusted code generation and test execution cannot compromise the host or exfiltrate secrets, every task executes inside an ephemeral container or microVM destroyed immediately upon completion or timeout (supporting standard Docker runc, optional gVisor runsc kernel isolation, or Arapuca microVM/process execution):

* **Network Isolation:** Containers launch with `--network none` during patch application and test execution. Dependency resolution occurs strictly at image build time or via a read-only local package cache volume.  
* **Filesystem & Privilege Hardening:**  
  * Runs as unprivileged user `batuta` (`UID 10001`, `GID 10001`) with `--cap-drop ALL` and `--security-opt no-new-privileges:true`.  
  * Root filesystem mounted read-only (`--read-only`), with writable `tmpfs` mounts for `/tmp` and `/home/batuta/.cache`, and a dedicated ephemeral workspace volume `/workspace` cloned from a clean git commit.  
  * Zero host API keys (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) are injected into the sandbox environment; the headless coding worker communicates exclusively via an internal Unix domain socket or local loopback proxy exposed by the Model Gateway.  
* **Resource Quotas:** Enforced per container via Docker daemon flags (`--cpus=2.0`, `--memory=4g`, `--memory-swap=4g`, `--pids-limit=256`, execution timeout `600s`).

## **Reference `Dockerfile.sandbox`**

```
FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl ca-certificates build-essential ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Install deterministic verification & coding tools at build time
RUN pip install --no-cache-dir \
    aider-chat ruff mypy pytest semgrep

# Install gitleaks binary for offline secret scanning
ARG GITLEAKS_VERSION=8.21.2
RUN curl -sSfL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" \
    | tar -xz -C /usr/local/bin gitleaks

RUN groupadd -g 10001 batuta && useradd -u 10001 -g batuta -m -s /bin/bash batuta
WORKDIR /workspace
RUN chown batuta:batuta /workspace

USER batuta
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
Arapuca Integration & Sandbox Driver Configuration (config/sandbox.yaml)
Batuta supports pluggable execution engines via SandboxDriver adapters configured in config/sandbox.yaml:
Arapuca MicroVM Driver (arapuca_vm): Uses arapuca vm (libkrun KVM microVMs) to boot the pre-cached rootfs with full hardware virtualization isolation, virtiofs workspace volume mounting, a guest agent communicating over vsock with nonce authentication, fail-closed policy enforcement, and AGENT_NETWORK_PROXY forwarding to Batuta's Model Gateway proxy without exposing raw API keys.
Arapuca Process Driver (arapuca_process): Uses daemonless native OS sandbox primitives (Linux Landlock LSM + seccomp-bpf + cgroups v2, macOS Seatbelt, Windows AppContainer) with <5ms startup, automatic ARAPUCA_* env variable stripping, and structured compliance audit logging for ultra-fast local verification and Phase 3 background scanning.
default_driver: docker
gvisor_enabled: true

drivers:
  docker:
    runtime: runsc  # Optional gVisor sandboxing; falls back to runc
    image: batuta-sandbox:latest
    network_mode: none
    read_only: true
    cap_drop: [ALL]
    user: "10001:10001"
    resources:
      cpus: 2.0
      memory: 4g
      pids_limit: 256

  arapuca_vm:
    binary: arapuca
    backend: libkrun
    rootfs: /var/lib/batuta/images/sandbox-rootfs.ext4
    mount_type: virtiofs
    vsock_auth: true
    fail_closed: true
    agent_proxy: http://127.0.0.1:8080
    resources:
      cpus: 2
      memory_mb: 4096

  arapuca_process:
    binary: arapuca
    isolation: OS_NATIVE  # Landlock/seccomp (Linux), Seatbelt (macOS), AppContainer (Win)
    strip_env: ["ARAPUCA_*", "*API_KEY*"]
    audit_logging: true
    startup_timeout_ms: 100
```

# **3\. LangGraph Control Plane & PostgreSQL Checkpointing**

## **Workflow State Schema (`src/batuta/graph/state.py`)**

```py
from typing import TypedDict, Optional, List, Literal
from pydantic import BaseModel

class Phase1TaskInput(BaseModel):
    ticket_id: str
    repo_url: str
    base_branch: str = "main"
    title: str
    description: str
    target_files: List[str]
    test_commands: List[str]
    lint_commands: List[str]
    initial_rank: int = 1
    max_attempts: int = 3

class BatutaPhase1State(TypedDict):
    task: dict
    thread_id: str
    sandbox_id: Optional[str]
    branch_name: str
    current_rank: int
    attempt_number: int
    hydrated_context: Optional[dict]
    patch_result: Optional[dict]
    verification_report: Optional[dict]
    failure_diagnostics: List[str]
    session_annotations: List[dict]
    retrospective_report: Optional[dict]
    status: Literal[
        "INGESTED",
        "CONTEXT_HYDRATED",
        "SANDBOX_READY",
        "IMPLEMENTING",
        "VERIFYING",
        "PR_CREATED",
        "ESCALATED_HITL",
        "RETROSPECTIVE_COMPLETE",
        "FAILED"
    ]
    pr_url: Optional[str]
```

## **State Machine Graph & Durability (`src/batuta/graph/workflow.py`)**

* **Checkpointer:** Uses `AsyncPostgresSaver` (`langgraph-checkpoint-postgres`) keyed by `thread_id = f"batuta-{ticket_id}"` so interrupted runs resume cleanly from the last completed node.  
* **Node Topology:**  
  1. `ingest_task`: Validates `Phase1TaskInput`, initializes `current_rank = task.initial_rank`, `attempt_number = 1`, and `branch_name = f"batuta/{ticket_id}"`.  
  2. `hydrate_context`: Queries `.batuta/knowledge/` for `target_files`, verifies `git_blob_sha` against `HEAD` to avoid redundant codebase investigation, injects active architectural invariants and historical failure lessons, and flags `SUSPECT` entries for verification.  
  3. `provision_sandbox`: Clones target repository into an ephemeral workspace volume, checks out `branch_name`, and starts the isolated container.  
  4. `run_implementer`: Invokes the headless coding worker at `current_rank`, passing `description`, `target_files`, and any `failure_diagnostics` from prior attempts.  
  5. `run_verification`: Executes the deterministic verification pipeline inside the sandbox and produces `VerificationReport`.  
  6. `route_after_verification` (Conditional Edge):  
     * `overall_passed == True` \-\> `publish_draft_pr`  
     * `GITLEAKS_SECRETS` failed OR `attempt_number >= max_attempts` \-\> `hitl_escalation` (invokes LangGraph `interrupt()`)  
     * `attempt_number == 1` \-\> increment `attempt_number`, keep `current_rank` (`RETRY_SAME_RANK`), loop to `run_implementer`  
     * `attempt_number >= 2` \-\> increment `attempt_number`, promote `current_rank = min(current_rank + 1, max_configured_rank)` (`STEP_UP_NEXT_RANK`), loop to `run_implementer`  
  7. `publish_draft_pr` & `cleanup_sandbox`: Extracts verified git diff, pushes `branch_name`, opens a draft PR via `gh pr create --draft` with execution/routing telemetry, and destroys the sandbox container.  
  8. `run_retrospective`: Executes at the end of the run (after `publish_draft_pr` or `hitl_escalation` / post-merge webhook) to consolidate `session_annotations` and `failure_diagnostics` into `.batuta/knowledge/` and transition stale/contradicted entries through the phased lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`).

# **4\. Headless Coding Worker Integration (`src/batuta/workers/coding_harness.py`)**

* **Execution Mode:** Runs inside the sandbox via `docker exec` as user `batuta` with `--yes-always`, `--no-auto-commits`, and `--map-tokens 2048` (repository map compression).  
* **Prompt & Diff Discipline:**  
  * Receives a structured task prompt containing the ticket specification, allowed `target_files`, and concise `failure_diagnostics` (on retry attempts).  
  * Constrained via post-execution diff check: any modifications outside `target_files` (excluding corresponding test files) are flagged and reverted before verification.  
  * Emits structured `PatchExecutionResult` JSON including `ModelBindingMetadata` (`requested_rank`, `resolved_rank`, `resolved_provider`, `resolved_model`, `fallback_index`).

# **5\. Deterministic Verification Gates & N-Tier Step-Up Policy**

| Gate Order | Gate Name | Tool / Command | Blocking Failure Condition |
| :---- | :---- | :---- | :---- |
| 1 | `BUILD` | Language compiler / typechecker (`mypy`, `tsc`, `cargo check`) | Non-zero exit code |
| 2 | `LINTER` | Static style & lint check (`ruff check`, `eslint`, `clippy`) | Non-zero exit code |
| 3 | `GITLEAKS_SECRETS` | `gitleaks detect --source . --no-git --redact` | Any secret detected (immediate HITL escalation) |
| 4 | `SEMGREP_SAST` | `semgrep --config auto --error` | High/error severity SAST rule match |
| 5 | `UNIT_TESTS` | Project unit test runner (`pytest`, `npm test`, `cargo test`) | Any failing or errored test case |
| 6 | `INTEGRATION_TESTS` | Project integration test suite | Any failing or errored test case |

## **Retry & N-Tier Escalation Matrix**

* **Attempt 1 (`current_rank = k`):** Executes with baseline rank `k`. If any gate fails, `VerificationRunner` strips passing logs and extracts concise error lines into `failure_diagnostics`.  
* **Attempt 2 (`RETRY_SAME_RANK` or `STEP_UP_NEXT_RANK`):** If attempt 1 fails due to syntax/minor test error, retries at rank `k` (or steps up immediately if configured); if attempt 2 fails, promotes `current_rank` to `k + 1` (up to `max_rank = N`).  
* **Attempt 3 (`current_rank = min(k + 1, N)`):** Executes with higher-reasoning model and full diagnostic diff context. If attempt 3 fails, LangGraph triggers `interrupt()` to halt execution and await human review.

# **6\. Provider-Agnostic N-Tier Model Gateway (`src/batuta/gateway/model_registry.py`)**

## **Configuration Schema (`config/models.yaml`)**

```
escalation_policy:
  max_rank: 4
  step_up_on_failure: true
  request_timeout_seconds: 90

tiers:
  - rank: 1
    primary:
      provider: openai_compatible
      model: qwen2.5-coder-7b
      base_url: http://localhost:11434/v1
    fallbacks:
      - provider: google
        model: gemini-2.5-flash-lite
        api_key_env: GEMINI_API_KEY
  - rank: 2
    primary:
      provider: google
      model: gemini-2.5-flash
      api_key_env: GEMINI_API_KEY
    fallbacks:
      - provider: openai_compatible
        model: qwen2.5-coder-32b
        base_url: http://localhost:11434/v1
  - rank: 3
    primary:
      provider: openai
      model: gpt-4o
      api_key_env: OPENAI_API_KEY
    fallbacks:
      - provider: anthropic
        model: claude-3-5-sonnet-20241022
        api_key_env: ANTHROPIC_API_KEY
  - rank: 4
    primary:
      provider: anthropic
      model: claude-3-7-sonnet-20250219
      api_key_env: ANTHROPIC_API_KEY
    fallbacks:
      - provider: openai
        model: o3-mini
        api_key_env: OPENAI_API_KEY
```

## **Gateway Resolution Mechanics**

* **Horizontal Failover (Intra-Rank):** On HTTP 429 (rate limit), 5xx, or timeout from `primary`, `ModelRegistry.invoke(rank=k)` iterates sequentially through `tiers[k].fallbacks`, incrementing `fallback_index` in `ModelBindingMetadata`.  
* **Vertical Step-Up (Inter-Rank):** When a node requests `step_up=True` after verification failure, the gateway resolves `min(k + 1, escalation_policy.max_rank)` and records `escalated_from_rank = k`.  
* **Sandbox Proxy Bridge:** Exposes an OpenAI-compatible local HTTP endpoint on the container's isolated internal bridge interface so coding workers inside `--network none` containers invoke models without direct internet access or raw API key exposure.

# **7\. Codebase Context Management & Retrospective Layer (`src/batuta/knowledge/`)**

## **Data Contracts & Pydantic Schemas (`src/batuta/knowledge/schemas.py`)**

```py
from typing import List, Optional, Literal
from pydantic import BaseModel, Field

LifecycleState = Literal["ACTIVE", "SUSPECT", "QUARANTINED", "PRUNED"]
EntryCategory = Literal["INVARIANT", "GOTCHA", "FAILURE_LESSON", "COMPONENT_BOUNDARY"]

class KnowledgeEntry(BaseModel):
    entry_id: str
    category: EntryCategory
    target_files: List[str]
    git_blob_sha: Optional[str] = None
    content: str
    state: LifecycleState = "ACTIVE"
    verification_count: int = 0
    failure_count: int = 0
    created_at_commit: str
    last_validated_commit: str

class CandidateInsight(BaseModel):
    category: EntryCategory
    target_files: List[str]
    summary: str
    evidence: str
    confidence_score: float = Field(ge=0.0, le=1.0)

class RetrospectiveAction(BaseModel):
    action_type: Literal["CREATE", "VALIDATE", "MARK_SUSPECT", "QUARANTINE", "PRUNE"]
    entry_id: str
    reasoning: str

class RetrospectiveReport(BaseModel):
    ticket_id: str
    candidate_insights: List[CandidateInsight]
    actions_taken: List[RetrospectiveAction]
    summary: str
```

## **KnowledgeStore Mechanics & Phased Lifecycle Engine (`src/batuta/knowledge/store.py`)**

* **Context Hydration (**`hydrate_for_files`): When a task begins, `KnowledgeStore` matches target files against `.batuta/knowledge/` entries. If `git_blob_sha` matches current `HEAD`, cached architectural patterns and gotchas are injected directly into the coding harness prompt, eliminating redundant re-investigation.  
* **Runtime Session Annotations (**`record_annotation`): Gate failures, retry diagnostics, and model work logs emit runtime annotations during execution into `state["session_annotations"]`.  
* **Lifecycle State Machine (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`):**  
  * `ACTIVE`: Validated entry actively injected into prompt contexts during hydration.  
  * `SUSPECT`: Triggered when `git_blob_sha` mismatches or a verification attempt fails while using the entry. Entry is still available but flagged for explicit verification.  
  * `QUARANTINED`: Moved to `.batuta/knowledge/quarantine.json` after repeated verification failures (`failure_count >= 2`). Excluded from context hydration pending retrospective review.  
  * `PRUNED`: Permanently removed during continuous retrospective after human confirmation or explicit contradiction proof.

# **8\. Phase 1 Acceptance & Verification Checklist**

- [ ] Container builds reproducibly with non-root user `batuta` and passes `docker inspect` capability/network isolation checks (`NetworkMode == "none"`).  
- [ ] PostgreSQL checkpointer persists state across simulated worker process termination and resumes from the exact interrupted LangGraph node.  
- [ ] Simulated intra-rank provider timeout triggers horizontal failover (`fallback_index == 1`) without failing the workflow run.  
- [ ] Simulated consecutive test failures on Rank 1 automatically step up the Implementer to Rank 2 (`escalated_from_rank == 1`) and open a clean draft PR once tests pass.  
- [ ] Deliberate secret insertion triggers `GITLEAKS_SECRETS` failure and immediate LangGraph `interrupt()` escalation without pushing a branch.  
- [ ] SandboxManager executes verification test suites seamlessly across Docker (`runc`/`runsc`) and Arapuca (`arapuca_vm`/`arapuca_process`) drivers with fail-closed policy enforcement and `AGENT_NETWORK_PROXY` routing.  
- [ ] `KnowledgeStore` hydrates matching entries for unchanged `git_blob_sha` files, records new failure lessons during verification retries, and enforces the `ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED` lifecycle without immediate unverified deletion.

