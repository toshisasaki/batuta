# Batuta — Phase 1 Detailed Implementation Plan

> **Target Audience:** Autonomous Coding Agents / Lower-Tier Implementation Models  
> **Scope:** Phase 1 — Foundation, Pluggable Sandbox, Checkpointed LangGraph Pipeline, N-Tier Model Gateway, Deterministic Verification Gates, Draft PR Publisher, and Living Codebase Memory Baseline.  
> **Reference Documents:** `docs/01` through `docs/05` and `docs/System Prompts & Agent Blueprints.md`.

---

## 0. Strict Implementation Rules & Current Codebase Audit

Before writing any code, read these invariants carefully. **Violating any rule below is a blocking failure.**

### 0.1 Non-Negotiable Invariants
1. **Backward Compatibility with Existing Tests:** All 4 existing unit tests in `tests/test_phase1_pipeline.py` MUST continue to pass without removing their assertions. Keep existing class/function signatures (`ModelRegistry`, `SandboxManager`, `HeadlessCodingHarness`, `VerificationGateRunner`, `DraftPRPublisher`, `KnowledgeStore`, `RetrospectiveCurator`, `route_after_verification`, `apply_retry_transition`) intact while extending them with full runtime execution.
2. **Provider-Agnostic N-Tier Routing:** Never hardcode vendor SDKs (`openai`, `anthropic`, `google-generativeai`) inside agent, worker, verification, or graph modules. Every model invocation MUST resolve through `ModelRegistry` (`src/batuta/gateway/model_registry.py`) using integer capability ranks (`1..N`) from `config/models.yaml`.
3. **Zero Raw API Keys in Sandboxes:** Never pass `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or any `*API_KEY*` / `ARAPUCA_*` environment variables into sandbox containers or processes. Coding workers inside sandboxes MUST talk exclusively to Batuta's local `ModelGatewayProxy` (`src/batuta/gateway/proxy.py`).
4. **Immediate HITL Escalation on Secrets:** If the `GITLEAKS_SECRETS` gate fails on ANY attempt (even `attempt_number == 1`), execution MUST immediately route to `hitl_escalation` (`interrupt()`), NEVER retry code repair, and NEVER push a git branch.
5. **Phased Knowledge Deprecation Only:** Never delete a `KnowledgeEntry` directly from `ACTIVE`. Entries MUST transition strictly through `ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`.

### 0.2 Gap Audit of Existing Scaffold (`v0.2.0`)
The repository currently contains a lightweight scaffold. You are upgrading it from command-building stubs to a complete, executable Phase 1 pipeline:

| File | What Exists Today | What Is Missing & Must Be Implemented |
| :--- | :--- | :--- |
| `pyproject.toml` | Basic deps (`pydantic`, `pyyaml`, `langgraph`, `langgraph-checkpoint-postgres`, `litellm`, `httpx`) | Add `psycopg[binary,pool]>=3.1.0` (required by `AsyncPostgresSaver`), CLI script entrypoint `batuta = "batuta.cli:main"`, and strict mypy/ruff config. |
| `docker/Dockerfile.sandbox` & `docker/entrypoint.sh` | Installs `aider-chat`, `ruff`, `mypy`, `pytest`, `semgrep`, `gitleaks`; user `batuta` (`10001:10001`) | Pre-cache offline Semgrep rules (`/etc/batuta/semgrep-rules.yaml`) because `--network=none` blocks `semgrep --config auto` internet downloads; add Unix-socket-to-localhost TCP bridge in `entrypoint.sh` so `aider` inside `--network=none` can reach the host `ModelGatewayProxy`. |
| `src/batuta/gateway/model_registry.py` | Config models + `invoke_with_failover(requested_rank, caller)` | Add real `litellm` sync/async completion callers, `agent_overrides` rank clamping, HTTP 429/5xx/timeout error classification, and create `src/batuta/gateway/proxy.py` (OpenAI-compatible UDS + HTTP loopback proxy). |
| `src/batuta/knowledge/{schemas,store,retrospective}.py` | In-memory load, `hydrate_for_files`, `transition_entry`, `RetrospectiveCurator` | Add disk persistence (`save()`), `quirks_and_gotchas.md` loading, real `git rev-parse HEAD:<file>` / `git hash-object` blob SHA computation, `unreferenced_runs >= 5` -> `SUSPECT` tracking, `quarantined_at` timestamp & 30-day prune check, and `record_annotation` helper. |
| `src/batuta/sandbox/manager.py` | Stateless `build_command()` + one-shot `subprocess.run` | Add workspace git clone & branch checkout, persistent container lifecycle (`docker run -d ...` + `docker exec`), resource quota flags (`--cpus`, `--memory`, `--memory-swap`, `--pids-limit`), writable `tmpfs` mounts (`/tmp`, `/home/batuta`) required by `--read-only`, automatic `runsc` -> `runc` detection fallback, env secret stripping, UDS proxy mount, and execution timeouts. |
| `src/batuta/workers/coding_harness.py` | `build_aider_command()` + `validate_diff_scope()` | Add hydrated prompt builder, end-to-end `execute_patch()` running `aider` via `SandboxManager` + `ModelGatewayProxy`, git diff inspection, automatic revert of unauthorized files outside `target_files`, and `PatchExecutionResult` construction. |
| `src/batuta/verification/gate_runner.py` | `evaluate_gates()` with callback | Add concrete sandbox gate executor for all 6 gates (`BUILD`, `LINTER`, `GITLEAKS_SECRETS`, `SEMGREP_SAST`, `UNIT_TESTS`, `INTEGRATION_TESTS`) and token-optimized error log stripper/extractor. |
| `src/batuta/vcs/pr_publisher.py` | `build_gh_pr_command()` | Add concrete host-side git commit, `git push -u origin <branch>`, `gh pr create --draft` execution, PR URL parsing, and rich telemetry PR body formatting. |
| `src/batuta/graph/{state,workflow}.py` | `Phase1TaskInput`, `BatutaPhase1State`, `route_after_verification`, `apply_retry_transition` | Build full compiled LangGraph `StateGraph(BatutaPhase1State)` with all 9 nodes, `AsyncPostgresSaver` + `MemorySaver` checkpointer factory, `langgraph.types.interrupt()` HITL node & resume logic, and fix `current_rank < max_configured_rank` boundary handling. |
| `src/batuta/cli.py` | *(Does not exist)* | Implement CLI entrypoint (`batuta run`, `batuta resume`) accepting JSON task files. |

---

## 1. Target Repository Layout

After completing Phase 1, the repository MUST match this exact file structure:

```text
batuta/
├── .batuta/
│   └── knowledge/
│       ├── architecture_map.json
│       ├── quirks_and_gotchas.md
│       ├── failure_lessons.json
│       └── quarantine.json
├── config/
│   ├── models.yaml
│   └── sandbox.yaml
├── docker/
│   ├── Dockerfile.sandbox
│   ├── entrypoint.sh
│   └── semgrep-rules.yaml            # NEW: Offline SAST ruleset for --network=none sandboxes
├── src/batuta/
│   ├── __init__.py
│   ├── cli.py                        # NEW: CLI runner & HITL resume commands
│   ├── gateway/
│   │   ├── __init__.py
│   │   ├── model_registry.py         # UPDATED: Real LiteLLM adapter + agent_overrides
│   │   └── proxy.py                  # NEW: Local HTTP + Unix Domain Socket proxy bridge
│   ├── knowledge/
│   │   ├── __init__.py
│   │   ├── schemas.py                # UPDATED: Add quarantined_at & annotation schemas
│   │   ├── store.py                  # UPDATED: Disk save(), git blob SHAs, quirks loader
│   │   └── retrospective.py          # UPDATED: Persist store & handle session_annotations
│   ├── sandbox/
│   │   ├── __init__.py
│   │   └── manager.py                # UPDATED: Stateful container/VM/process lifecycle
│   ├── workers/
│   │   ├── __init__.py
│   │   └── coding_harness.py         # UPDATED: Hydrated prompt + sandbox execution + revert
│   ├── verification/
│   │   ├── __init__.py
│   │   └── gate_runner.py            # UPDATED: Concrete 6-gate runner + log compressor
│   ├── graph/
│   │   ├── __init__.py
│   │   ├── state.py                  # UPDATED: Add optional fields for build/integration cmds & HITL
│   │   └── workflow.py               # UPDATED: Full StateGraph + AsyncPostgresSaver + interrupt()
│   └── vcs/
│       ├── __init__.py
│       └── pr_publisher.py           # UPDATED: Host git commit, push & gh draft PR execution
├── tests/
│   ├── test_phase1_pipeline.py       # EXISTING + EXTENDED: Core unit & regression tests
│   ├── test_gateway_and_proxy.py     # NEW: Failover, overrides, and UDS/HTTP proxy tests
│   ├── test_knowledge_lifecycle.py   # NEW: Disk persistence, blob SHA, 4-state lifecycle tests
│   ├── test_workflow_checkpoint.py   # NEW: Full LangGraph E2E, crash-resume & HITL interrupt tests
│   └── test_docker_integration.py    # NEW: Container build & docker inspect security verification
└── pyproject.toml
```

---

## 2. Step-by-Step Implementation Specification

Implement the modules in the exact dependency order below (**Steps 1 through 9**), running `pytest` after each step.

---

### Step 1: Project Packaging & Dependencies (`pyproject.toml`)

Update `pyproject.toml` so all Phase 1 runtime and testing libraries are installed cleanly:

1. Keep `requires-python = ">=3.11"`.
2. Set `dependencies`:
   ```toml
   dependencies = [
       "pydantic>=2.7.0",
       "pyyaml>=6.0.1",
       "langgraph>=0.2.28",
       "langgraph-checkpoint-postgres>=2.0.0",
       "psycopg[binary,pool]>=3.1.18",
       "litellm>=1.40.0",
       "httpx>=0.27.0",
   ]
   ```
3. Add CLI entrypoint:
   ```toml
   [project.scripts]
   batuta = "batuta.cli:main"
   ```
4. Add tool configurations at the bottom of `pyproject.toml`:
   ```toml
   [tool.ruff]
   line-length = 100
   target-version = "py311"

   [tool.mypy]
   python_version = "3.11"
   ignore_missing_imports = true
   check_untyped_defs = true
   ```

---

### Step 2: Provider-Agnostic N-Tier Model Gateway & Sandbox Proxy (`src/batuta/gateway/`)

#### 2.1 Upgrade `src/batuta/gateway/model_registry.py`
Preserve `ProviderType`, `ModelBindingMetadata`, `ModelEndpointConfig`, `TierConfig`, `EscalationPolicyConfig`, `ModelGatewayConfig`, and `ModelRegistry` with all existing methods (`max_rank`, `step_up_rank`, `get_candidates`, `invoke_with_failover`). Add the following methods and behaviors:

1. **Agent Rank Overrides (`resolve_rank_for_agent`)**:
   ```python
   def resolve_rank_for_agent(self, requested_rank: int, agent_name: Optional[str] = None) -> int:
       rank = max(1, min(requested_rank, self.max_rank))
       if agent_name and agent_name in self.config.agent_overrides:
           override = self.config.agent_overrides[agent_name]
           min_r = override.get("min_rank", 1)
           max_r = min(override.get("max_rank", self.max_rank), self.max_rank)
           rank = max(min_r, min(rank, max_r))
       return rank
   ```
2. **LiteLLM Model Name Normalization (`format_litellm_params`)**:
   Map `ModelEndpointConfig` to `litellm.completion` / `litellm.acompletion` kwargs without vendor lock-in:
   - `provider == "google"` -> `model = f"gemini/{endpoint.model}"`
   - `provider == "openai"` -> `model = f"openai/{endpoint.model}"`
   - `provider == "anthropic"` -> `model = f"anthropic/{endpoint.model}"`
   - `provider == "openai_compatible"` -> `model = f"openai/{endpoint.model}"`, `api_base = endpoint.base_url`, `api_key = os.environ.get(endpoint.api_key_env, "local-no-key") if endpoint.api_key_env else "local-no-key"`
   - For cloud providers (`google`, `openai`, `anthropic`), read `api_key = os.environ.get(endpoint.api_key_env or "")`. If `api_key` is empty/missing, raise `RuntimeError(f"Missing API key env var {endpoint.api_key_env} for {endpoint.provider}/{endpoint.model}")` so `invoke_with_failover` immediately falls over to the next candidate in the tier!
   - Always pass `timeout=self.config.escalation_policy.request_timeout_seconds`.
3. **High-Level Chat Completion Helpers (`chat_completion` and `achat_completion`)**:
   - Signature:
     ```python
     def chat_completion(
         self,
         requested_rank: int,
         messages: List[Dict[str, Any]],
         agent_name: Optional[str] = None,
         escalated_from_rank: Optional[int] = None,
         temperature: float = 0.0,
         response_format: Optional[Dict[str, Any]] = None,
     ) -> Tuple[Dict[str, Any], ModelBindingMetadata]:
     ```
   - Internally resolves `effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)` and calls `self.invoke_with_failover(requested_rank=effective_rank, caller=..., escalated_from_rank=escalated_from_rank)`.
   - Also implement `async def invoke_with_failover_async(...)` and `async def achat_completion(...)` so async LangGraph nodes and the async proxy bridge never block the event loop.

#### 2.2 Create `src/batuta/gateway/proxy.py` (`ModelGatewayProxy`)
**Why this exists:** Containers run with `--network=none` and zero host API keys. To let `aider` inside a `--network=none` container invoke models through `ModelRegistry`:
1. Implement `ModelGatewayProxy` using Python's built-in `asyncio` streams (`asyncio.start_unix_server` + `asyncio.start_server` on `127.0.0.1`) or `aiohttp`/`httpx` ASGI so zero heavyweight web server dependencies are needed:
   - Listens simultaneously on:
     - A host Unix Domain Socket: `<socket_dir>/gateway.sock` (mounted into Docker containers at `/run/batuta/gateway.sock` with `chmod 0666`).
     - Optional loopback TCP port `127.0.0.1:<port>` (default `0` for OS-assigned ephemeral port, or `8080` per `config/sandbox.yaml` for `arapuca_vm` / `arapuca_process` `AGENT_NETWORK_PROXY`).
   - Exposes `POST /v1/chat/completions` and `GET /v1/models` (OpenAI-compatible JSON protocol):
     - Authenticates requests via header `Authorization: Bearer <ephemeral_session_token>` generated per `SandboxSession` (rejects unauthorized local requests with HTTP `401`).
     - Reads the active session's `current_rank`, `agent_name="implementer_coder"`, and `escalated_from_rank` registered via `proxy.set_session_routing(session_id, token, rank, escalated_from_rank)`.
     - Forwards `messages`, `temperature`, `stream=False` to `ModelRegistry.achat_completion(...)`.
     - Records the resulting `ModelBindingMetadata` in `proxy.get_last_routing_metadata(session_id) -> Optional[ModelBindingMetadata]` so `HeadlessCodingHarness` retrieves exact `resolved_provider`, `resolved_model`, and `fallback_index` after `aider` exits!
     - Returns a valid OpenAI ChatCompletion JSON response (`id`, `object="chat.completion"`, `choices=[{"index": 0, "message": {"role": "assistant", "content": ...}, "finish_reason": "stop"}]`, `usage`).

---

### Step 3: Living Codebase Memory & Phased Lifecycle (`src/batuta/knowledge/`)

#### 3.1 Upgrade `src/batuta/knowledge/schemas.py`
Keep `LifecycleState`, `EntryCategory`, `KnowledgeEntry`, `CandidateInsight`, `RetrospectiveAction`, and `RetrospectiveReport` backward-compatible with existing fields and defaults. Add optional lifecycle tracking fields to `KnowledgeEntry`:
```python
class KnowledgeEntry(BaseModel):
    entry_id: str
    category: EntryCategory
    target_files: List[str]
    git_blob_sha: Optional[str] = None
    content: str
    state: LifecycleState = "ACTIVE"
    verification_count: int = 0
    failure_count: int = 0
    unreferenced_runs: int = 0
    created_at_commit: str = "HEAD"
    last_validated_commit: str = "HEAD"
    quarantined_at: Optional[str] = None  # ISO-8601 UTC timestamp when moved to QUARANTINED
```
Also add a structured `SessionAnnotation` model for `state["session_annotations"]`:
```python
class SessionAnnotation(BaseModel):
    phase: Literal["HYDRATE", "IMPLEMENT", "VERIFY", "HITL"]
    attempt: int
    target_files: List[str] = Field(default_factory=list)
    message: str
    suspect_entry_ids: List[str] = Field(default_factory=list)
```

#### 3.2 Upgrade `src/batuta/knowledge/store.py`
Keep `__init__`, `_load`, `hydrate_for_files`, `transition_entry`, and `add_insight` signatures compatible, and implement:

1. **`quirks_and_gotchas.md` Loader (`load_quirks_markdown() -> str`)**:
   - Reads `.batuta/knowledge/quirks_and_gotchas.md` if present and returns trimmed markdown content so `hydrate_context` includes human/agent gotchas alongside structured JSON entries.
2. **Git Blob SHA Helper (`compute_git_blob_shas(repo_path: str | Path, target_files: List[str]) -> Dict[str, str]`)**:
   - For each `rel_path` in `target_files`:
     - If `repo_path` contains `.git`, run `git -C <repo_path> rev-parse HEAD:<rel_path>` (falling back to `git hash-object <repo_path>/<rel_path>` if untracked/unstaged).
     - Return `{rel_path: sha}` for existing files. Never crash if `.git` or a newly planned target file does not exist yet.
3. **Unreferenced Run Staleness Rule (`record_file_touch(touched_files: List[str], referenced_entry_ids: List[str])`)**:
   - Per `docs/04` Section 7: For any `ACTIVE` entry matching `touched_files` whose `entry_id` was NOT referenced/validated during the run, increment `entry.unreferenced_runs += 1`. When `entry.unreferenced_runs >= 5`, call `self.transition_entry(entry.entry_id, mark_suspect=True)`.
4. **Quarantine Timestamp & 30-Day Expiration (`prune_expired_quarantine(now: Optional[datetime] = None, retention_days: int = 30) -> List[RetrospectiveAction]`)**:
   - When `transition_entry` moves an entry to `QUARANTINED`, set `entry.quarantined_at = datetime.now(timezone.utc).isoformat()`.
   - `prune_expired_quarantine` checks all entries in `self.quarantined`; if `now - quarantined_at >= timedelta(days=retention_days)`, invokes `self.transition_entry(entry_id, prune_confirmed=True)` and returns the resulting `PRUNE` actions.
5. **Runtime Annotation Helper (`record_annotation(...) -> Dict[str, Any]`)**:
   - Formats a `SessionAnnotation` dict ready to append to `state["session_annotations"]`.
6. **Atomic Disk Persistence (`save() -> None`)**:
   - Ensures `self.knowledge_dir.mkdir(parents=True, exist_ok=True)`.
   - Writes `INVARIANT`, `GOTCHA`, and `COMPONENT_BOUNDARY` entries from `self.entries` into `architecture_map.json` (`{"entries": [...]}`).
   - Writes `FAILURE_LESSON` entries from `self.entries` into `failure_lessons.json` (`{"entries": [...]}`).
   - Writes all `self.quarantined` entries into `quarantine.json` (`{"quarantined_entries": [...]}`).
   - Uses atomic temp-file write + `os.replace` with `indent=2` JSON formatting so interrupted processes never corrupt `.batuta/knowledge/*.json`.
   - Note: Do NOT auto-call `save()` inside `hydrate_for_files()` or `transition_entry()` by default if `auto_persist: bool = False` (default `False` so existing unit tests running against `.batuta/knowledge` in the working tree do not mutate git-tracked fixtures during `pytest`!), and explicitly call `store.save()` inside `RetrospectiveCurator.run_retrospective(..., persist: bool = False)` when invoked from the production LangGraph `run_retrospective` node (`persist=True`).

#### 3.3 Upgrade `src/batuta/knowledge/retrospective.py`
Update `RetrospectiveCurator.run_retrospective` to:
1. Accept optional `persist: bool = False`, `session_annotations: Optional[List[dict]] = None`, and `current_blob_shas: Optional[Dict[str, str]] = None`.
2. Attach `git_blob_sha` to newly created `KnowledgeEntry` items when `len(insight.target_files) == 1` and its blob SHA is known.
3. Run `self.store.prune_expired_quarantine()` and append any `PRUNE` actions to `actions_taken`.
4. Call `self.store.save()` when `persist=True`.

---

### Step 4: Pluggable Ephemeral Sandbox Environment (`docker/` & `src/batuta/sandbox/`)

#### 4.1 Add Offline Semgrep Rules & Update `docker/`
Because Docker sandboxes run with `--network=none`, `semgrep --config auto` will fail trying to reach `semgrep.dev`. Fix this deterministically:

1. **Create `docker/semgrep-rules.yaml`**:
   Include core Python/general OWASP & CWE high-severity rules (`subprocess-shell-true`, `eval-exec-injection`, `hardcoded-temp-file`, `unsafe-yaml-load`, `unsafe-pickle-loads`, `sql-string-formatting`) with `severity: ERROR`.
2. **Update `docker/Dockerfile.sandbox`**:
   - Install `socat` alongside `git curl ca-certificates build-essential ripgrep` so `entrypoint.sh` can bridge `127.0.0.1:18080` to `/run/batuta/gateway.sock` when mounted.
   - Copy `semgrep-rules.yaml` to `/etc/batuta/semgrep-rules.yaml` (`chmod 0644`).
   - Copy `entrypoint.sh` to `/usr/local/bin/entrypoint.sh` (`chmod 0755`).
   - Keep `UID 10001` / `GID 10001` (`batuta`), `WORKDIR /workspace`, `USER batuta`, `ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]`.
3. **Update `docker/entrypoint.sh`**:
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail

   # Bridge mounted ModelGatewayProxy Unix Domain Socket to container loopback
   if [ -S "/run/batuta/gateway.sock" ] && command -v socat >/dev/null 2>&1; then
       socat TCP-LISTEN:18080,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/batuta/gateway.sock &
   fi

   BRANCH_NAME="${BATUTA_BRANCH:-batuta/task}"
   if [ -d "/workspace/.git" ]; then
       git checkout -B "$BRANCH_NAME" >/dev/null 2>&1 || true
   fi

   exec "$@"
   ```

#### 4.2 Upgrade `src/batuta/sandbox/manager.py`
Keep `DriverKind`, `CommandResult`, `SandboxSession`, and `SandboxManager` (`provision`, `build_command`, `exec_in_sandbox`, `destroy`) backward-compatible with `tests/test_phase1_pipeline.py`, while adding full sandbox lifecycle management:

1. **Extend `SandboxSession` dataclass (with default values for backward compatibility)**:
   ```python
   @dataclass
   class SandboxSession:
       sandbox_id: str
       driver: DriverKind
       workspace_path: str
       branch_name: str
       network_mode: str = "none"
       container_running: bool = False
       proxy_socket_dir: Optional[str] = None
       proxy_token: Optional[str] = None
       ephemeral_workspace: bool = False
   ```
2. **Secret-Free Environment Sanitizer (`sanitize_env(extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]`)**:
   - Strips any host environment variable matching `ARAPUCA_*`, `*API_KEY*`, `*SECRET*`, `*TOKEN*` (including `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GITHUB_TOKEN`, `GH_TOKEN`).
   - Preserves safe `PATH`, `LANG`, `HOME`, and explicit `AGENT_NETWORK_PROXY` / sandbox proxy variables.
3. **Docker Runtime Probing (`_resolve_docker_runtime() -> str`)**:
   - If `gvisor_enabled` is `True` and `driver_cfg.get("runtime") == "runsc"`:
     - In `dry_run=True`, keep returning `"runsc"` (matching existing unit tests).
     - In live mode (`dry_run=False`), run `docker info --format '{{json .Runtimes}}'` once and cache whether `"runsc"` is registered; if unavailable on the host, log a warning and fall back to `"runc"` per `docs/05` Section 2.
4. **Harden `build_command(session, cmd)`**:
   - For `docker`: keep `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--user=10001:10001`, `-v <workspace>:/workspace:rw`, and add:
     - `--cpus=2.0`, `--memory=4g`, `--memory-swap=4g`, `--pids-limit=256` (reading from `driver_cfg["resources"]`).
     - `--tmpfs=/tmp:rw,noexec,nosuid,size=512m`
     - `--tmpfs=/home/batuta:rw,nosuid,size=512m,uid=10001,gid=10001`
     - `-e`, `HOME=/home/batuta`, `-e`, `BATUTA_BRANCH={session.branch_name}`
     - If `session.proxy_socket_dir`: `-v`, f"{session.proxy_socket_dir}:/run/batuta:rw"
   - For `arapuca_vm`: include `--cpus`, `--memory`, `--rootfs`, `--mount <workspace>:/workspace:virtiofs`, `--proxy <agent_proxy>`, and `--vsock-auth` / `--fail-closed` flags from `config/sandbox.yaml`.
   - For `arapuca_process`: include `--fail-closed`, `--workdir <workspace>`, env stripping, and audit logging flag.
5. **Workspace Preparation (`prepare_workspace(repo_url: str, base_branch: str, branch_name: str, ticket_id: str) -> str`)**:
   - Creates `/tmp/opencode/batuta-workspaces/<ticket_id>-<uuid8>` (falling back to `tempfile.mkdtemp(prefix=f"batuta-ws-{ticket_id}-")`).
   - Runs `git clone --branch <base_branch> --single-branch <repo_url> <ws_path>` (supports both local repo paths and remote git URLs) and `git -C <ws_path> checkout -B <branch_name>`.
6. **Stateful Container Execution & Timeout Enforcement**:
   - Add `start_container(session_id: str)` / `exec_in_sandbox(session_id: str, cmd: List[str], env: Optional[Dict[str, str]] = None, timeout_seconds: Optional[int] = None) -> CommandResult`:
     - Enforces `timeout = timeout_seconds or driver_cfg.get("resources", {}).get("timeout_seconds", 600)` via `subprocess.run(..., timeout=timeout, env=self.sanitize_env(env))`.
     - If `subprocess.TimeoutExpired` occurs, returns `CommandResult(command=wrapped_cmd, exit_code=124, stdout="", stderr=f"Command timed out after {timeout}s")`.
   - In `destroy(session_id)`:
     - If a background container was started (`session.container_running`), run `docker rm -f <session.sandbox_id>` (ignoring non-existent errors).
     - If `session.ephemeral_workspace` is `True` and `cleanup_workspace=True`, `shutil.rmtree(session.workspace_path, ignore_errors=True)`.

---

### Step 5: Headless Coding Worker Integration (`src/batuta/workers/coding_harness.py`)

Upgrade `HeadlessCodingHarness` while keeping `PatchExecutionResult`, `build_aider_command`, and `validate_diff_scope` intact:

1. **Hydrated Prompt Builder (`build_implementer_prompt`)**:
   ```python
   def build_implementer_prompt(
       self,
       title: str,
       description: str,
       target_files: List[str],
       hydrated_context: Optional[Dict[str, Any]] = None,
       failure_diagnostics: Optional[List[str]] = None,
   ) -> str:
   ```
   - Formats a structured, token-disciplined prompt containing:
     1. Ticket Title & Specification (`description`).
     2. Strict Scope Constraint: *"Modify ONLY these target files (plus corresponding unit test files under `tests/`): `<target_files>`"*.
     3. Pre-Hydrated `[ACTIVE]` Knowledge Invariants & Failure Lessons (from `hydrated_context["active"]`) and `quirks_and_gotchas` markdown excerpt.
     4. `[SUSPECT - RE-VERIFY AGAINST CODE]` entries (from `hydrated_context["suspect"]`).
     5. If `failure_diagnostics` is non-empty: exact concise verification errors from the previous attempt with instructions to fix root causes without weakening tests.
2. **Update `build_aider_command`**:
   - Keep existing flags (`"aider"`, `"--yes-always"`, `"--no-auto-commits"`, `"--map-tokens"`, `"2048"`, `"--message"`, `full_message`, `*target_files`), and optionally accept `model_name: Optional[str] = None` (appending `["--model", f"openai/{model_name}"]` when routing via the local OpenAI-compatible `ModelGatewayProxy` while keeping default signature unchanged so existing calls don't change).
3. **End-to-End Sandbox Execution & Unauthorized File Revert (`execute_patch`)**:
   ```python
   def execute_patch(
       self,
       ticket_id: str,
       title: str,
       description: str,
       target_files: List[str],
       current_rank: int,
       attempt_number: int,
       sandbox_manager: SandboxManager,
       session_id: str,
       model_registry: ModelRegistry,
       proxy: Optional[ModelGatewayProxy] = None,
       hydrated_context: Optional[Dict[str, Any]] = None,
       failure_diagnostics: Optional[List[str]] = None,
       escalated_from_rank: Optional[int] = None,
   ) -> PatchExecutionResult:
   ```
   - Execution sequence:
     1. Register `current_rank` and `escalated_from_rank` on `proxy` for `session_id` (if `proxy` is active).
     2. Build prompt via `build_implementer_prompt(...)` and command via `build_aider_command(...)`.
     3. Execute command via `sandbox_manager.exec_in_sandbox(session_id, cmd, env={"OPENAI_API_BASE": proxy_url, "OPENAI_API_KEY": session_token})`.
     4. Inspect workspace git status via `git -C <workspace_path> status --porcelain` (or inside sandbox) to collect `modified_files` and newly created files.
     5. Call `unauthorized = self.validate_diff_scope(all_changed_files, target_files)`.
     6. **Mandatory Scope Enforcement:** For every `path` in `unauthorized`:
        - Revert tracked modifications: `git -C <workspace_path> checkout -- <path>`
        - Remove unauthorized untracked files: `Path(workspace_path, path).unlink(missing_ok=True)`
        - Record a note in `spec_adherence_checklist`: `f"Reverted unauthorized edit outside target_files: {path}"`.
     7. Partition remaining authorized changed files into `added_test_files` (`path.startswith("tests/") or "test_" in path`) and `modified_files`.
     8. Retrieve `ModelBindingMetadata` from `proxy.get_last_routing_metadata(session_id)` (or construct fallback metadata from `model_registry.get_candidates(current_rank)[0]` in `dry_run` mode).
     9. Return `PatchExecutionResult(...)` with `ready_for_verification=(cmd_result.exit_code == 0)`.

---

### Step 6: Deterministic Verification Gates (`src/batuta/verification/gate_runner.py`)

Keep `GateName`, `MANDATORY_GATE_SEQUENCE`, `GateCheckResult`, `VerificationReport`, and `VerificationGateRunner.evaluate_gates(...)` intact, and add concrete sandbox execution and log extraction:

1. **Token-Optimized Diagnostic Extractor (`extract_concise_error_summary(gate_name: GateName, stdout: str, stderr: str, max_lines: int = 25, max_chars: int = 1500) -> str`)**:
   - Strip ANSI color escape codes (`\x1b\[[0-9;]*m`), progress bars, `==== test session starts ====`, passing `PASSED` lines, and `platform linux -- Python ...` headers.
   - Keep lines matching `FAILED`, `ERROR`, `AssertionError`, `E   `, `SyntaxError`, `TypeError`, `NameError`, `ImportError`, `error:`, `Rule ID`, `Secret Detected`, `Finding`, or file:line references (`r"^[^:\s]+:\d+:"`).
   - If no pattern matches on a non-zero exit code, take the last `max_lines` non-empty lines of combined `stderr + stdout`.
   - Truncate cleanly to `max_chars` so token budgets are strictly protected.

2. **Default & Task-Driven Gate Command Resolver (`resolve_gate_commands(gate: GateName, task: Dict[str, Any]) -> List[List[str]]`)**:
   Map each of the 6 mandatory gates in exact sequence (`BUILD -> LINTER -> GITLEAKS_SECRETS -> SEMGREP_SAST -> UNIT_TESTS -> INTEGRATION_TESTS`):
   - `BUILD`: `shlex.split` each command in `task.get("build_commands")` if provided; otherwise default to `[["python", "-m", "compileall", "-q", "."]]` (plus `["mypy", *task["target_files"]]` if `mypy` is configured).
   - `LINTER`: `shlex.split` each command in `task.get("lint_commands")` (default `[["ruff", "check", "."]]` if empty).
   - `GITLEAKS_SECRETS`: Always `[["gitleaks", "detect", "--source", ".", "--no-git", "--redact"]]` (non-overridable security gate!).
   - `SEMGREP_SAST`: `[["semgrep", "scan", "--config", "/etc/batuta/semgrep-rules.yaml", "--error", "--quiet", "."]]` when `/etc/batuta/semgrep-rules.yaml` exists inside the sandbox (falling back to local `docker/semgrep-rules.yaml` for `arapuca_process`).
   - `UNIT_TESTS`: `shlex.split` each command in `task.get("test_commands")` (default `[["pytest", "-q"]]` if empty).
   - `INTEGRATION_TESTS`: `shlex.split` each command in `task.get("integration_test_commands", [])`; if empty, return `[]` (no-op pass with `exit_code=0`, `concise_error_summary=""`).

3. **Concrete Sandbox Gate Runner (`run_in_sandbox`)**:
   ```python
   def run_in_sandbox(
       self,
       ticket_id: str,
       attempt_number: int,
       current_rank: int,
       task: Dict[str, Any],
       sandbox_manager: SandboxManager,
       session_id: str,
       model_registry: ModelRegistry,
   ) -> VerificationReport:
   ```
   - Defines `executor(gate: GateName) -> GateCheckResult` that runs each resolved command via `sandbox_manager.exec_in_sandbox(session_id, cmd)`:
     - A gate passes if and only if ALL commands for that gate return `exit_code == 0`.
     - Never skip later gates in `MANDATORY_GATE_SEQUENCE` (per Verification Runner Rule 1: *"Never skip a security or linting gate even if unit tests pass"*).
   - Resolves `model_routing` metadata for Rank 1 (`verification_runner` baseline tier). If `overall_passed` is `False` and an LLM endpoint is reachable (not offline/dry-run), optionally invokes Rank 1 to distill `discovered_insights` from `actionable_fix_diagnostics`; if unreachable, gracefully uses deterministic `actionable_fix_diagnostics` without failing the verification node.
   - Delegates final report assembly and `recommended_next_step` calculation to `self.evaluate_gates(...)`.

---

### Step 7: Draft PR Publisher & VCS Operations (`src/batuta/vcs/pr_publisher.py`)

Upgrade `DraftPRPublisher` while keeping `build_gh_pr_command(...)` backward-compatible:

1. **Rich PR Body Builder (`build_pr_body`)**:
   Include:
   - Ticket ID, Title, Attempt Count (`attempt_number / max_attempts`).
   - Model Routing Telemetry (`requested_rank`, `resolved_rank`, `resolved_provider/resolved_model`, `fallback_index`, `escalated_from_rank`).
   - Markdown table of all 6 `VerificationReport.gate_results` (`BUILD`, `LINTER`, `GITLEAKS_SECRETS`, `SEMGREP_SAST`, `UNIT_TESTS`, `INTEGRATION_TESTS` with PASS/FAIL & exit codes).
   - Modified & added test files list.
2. **Host-Side Commit, Push & Draft PR Creation (`publish`)**:
   ```python
   def publish(
       self,
       workspace_path: str,
       branch_name: str,
       base_branch: str,
       ticket_id: str,
       title: str,
       routing: ModelBindingMetadata,
       attempt_number: int,
       verification_report: Optional[Dict[str, Any]] = None,
       dry_run: bool = False,
   ) -> str:
   ```
   - **Hard Safety Pre-Checks:**
     1. Assert `verification_report` has `overall_passed == True`. Raise `PermissionError("Cannot publish PR when verification gates have not passed")` otherwise.
     2. Assert `GITLEAKS_SECRETS` gate explicitly passed.
   - **Git & GitHub CLI Sequence (executed on host inside `workspace_path`):**
     1. `git -C <workspace_path> checkout -B <branch_name>`
     2. `git -C <workspace_path> add -A`
     3. Check `git -C <workspace_path> status --porcelain`; if non-empty, commit with local git identity fallback (`-c user.name="Batuta Bot" -c user.email="batuta@noreply.local"`):
        `git -C <workspace_path> -c user.name="Batuta Bot" -c user.email="batuta@noreply.local" commit -m "[<ticket_id>] <title>"`
     4. If `dry_run=True`: return `f"https://github.com/dry-run/repo/pull/{ticket_id}"`.
     5. Run `git -C <workspace_path> push -u origin <branch_name>` (`check=True`).
     6. Run `self.build_gh_pr_command(...)` in `cwd=workspace_path` (`check=True`) and return `proc.stdout.strip()` (the created draft PR URL).

---

### Step 8: LangGraph Control Plane, PostgreSQL Checkpointing & HITL (`src/batuta/graph/`)

#### 8.1 Upgrade `src/batuta/graph/state.py`
1. Extend `Phase1TaskInput` with optional fields (defaulted so existing inputs remain 100% valid):
   ```python
   class Phase1TaskInput(BaseModel):
       ticket_id: str
       repo_url: str
       base_branch: str = "main"
       title: str
       description: str
       target_files: List[str]
       test_commands: List[str] = Field(default_factory=lambda: ["pytest", "-q"])
       lint_commands: List[str] = Field(default_factory=lambda: ["ruff", "check", "."])
       build_commands: List[str] = Field(default_factory=list)
       integration_test_commands: List[str] = Field(default_factory=list)
       initial_rank: int = 1
       max_attempts: int = 3
   ```
2. Add HITL schemas from `docs/System Prompts & Agent Blueprints.md` Section 10:
   ```python
   class InterruptReviewPayload(BaseModel):
       thread_id: str
       ticket_id: str
       trigger_reason: str
       risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
       architectural_summary: str
       security_verdict_summary: str
       diff_stat_summary: str
       available_actions: List[Literal["APPROVE", "REVISE", "ABORT"]] = Field(
           default_factory=lambda: ["APPROVE", "REVISE", "ABORT"]
       )

   class HumanApprovalDecision(BaseModel):
       thread_id: str
       decision: Literal["APPROVE", "REVISE", "ABORT"]
       reviewer_identity: str
       revision_instructions: Optional[str] = None
   ```
3. Extend `BatutaPhase1State` (`total=False` or `NotRequired` on newly added keys while keeping all 14 existing keys from `docs/05` Section 3):
   - Keep: `task`, `thread_id`, `sandbox_id`, `branch_name`, `current_rank`, `attempt_number`, `hydrated_context`, `patch_result`, `verification_report`, `failure_diagnostics`, `session_annotations`, `retrospective_report`, `status`, `pr_url`.
   - Add `NotRequired` keys: `workspace_path: Optional[str]`, `escalated_from_rank: Optional[int]`, `hitl_decision: Optional[dict]`.

#### 8.2 Upgrade `src/batuta/graph/workflow.py`
Keep `route_after_verification` and `apply_retry_transition` as top-level functions (fixing line 27 to check `if state["current_rank"] < max_configured_rank: return "step_up_next_rank"` so exhausting Rank N escalates to HITL instead of looping indefinitely at Rank N; verify `test_vertical_step_up_and_secret_escalation` still passes since `current_rank=1 < 4`!).

Now implement `BatutaPhase1Workflow` and `build_phase1_graph(...)`:

1. **Dependency Injection Container (`WorkflowDependencies`)**:
   ```python
   @dataclass
   class WorkflowDependencies:
       model_registry: ModelRegistry
       knowledge_store: KnowledgeStore
       sandbox_manager: SandboxManager
       coding_harness: HeadlessCodingHarness
       gate_runner: VerificationGateRunner
       pr_publisher: DraftPRPublisher
       proxy: Optional[ModelGatewayProxy] = None
       persist_knowledge: bool = True
       dry_run_vcs: bool = False
   ```
   Injecting `WorkflowDependencies` makes deterministic unit/integration testing effortless without monkeypatching globals.

2. **Exact Node Definitions (9 Nodes)**:
   - **Node 1: `ingest_task(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Validates `task_obj = Phase1TaskInput(**state["task"])`.
     - Initializes:
       - `thread_id = state.get("thread_id") or f"batuta-{task_obj.ticket_id}"`
       - `branch_name = f"batuta/{task_obj.ticket_id}"`
       - `current_rank = deps.model_registry.resolve_rank_for_agent(task_obj.initial_rank, "implementer_coder")` (NOTE: only apply `agent_overrides` if `task_obj.initial_rank` is not explicitly pinned lower, OR provide `respect_task_initial_rank=True` default in Phase 1 so `initial_rank=1` starts at Rank 1 as required by `docs/05` Section 3.2 & Acceptance Check #4: *"Simulated consecutive test failures on Rank 1 automatically step up the Implementer to Rank 2 (`escalated_from_rank == 1`)"*! Specifically: set `current_rank = task_obj.initial_rank`).
       - `attempt_number = 1`
       - `failure_diagnostics = []`
       - `session_annotations = []`
       - `status = "INGESTED"`

   - **Node 2: `hydrate_context(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Computes `blob_shas = deps.knowledge_store.compute_git_blob_shas(repo_path, task["target_files"])` if `repo_url` is a local path.
     - Calls `hydrated = deps.knowledge_store.hydrate_for_files(task["target_files"], current_blob_shas=blob_shas)`.
     - Loads `quirks = deps.knowledge_store.load_quirks_markdown()`.
     - Records a `HYDRATE` annotation if any entries transitioned to `SUSPECT`.
     - Returns `{"hydrated_context": {"active": [e.model_dump() for e in hydrated["active"]], "suspect": [e.model_dump() for e in hydrated["suspect"]], "quirks_markdown": quirks}, "session_annotations": annotations, "status": "CONTEXT_HYDRATED"}`.

   - **Node 3: `provision_sandbox(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Prepares isolated workspace directory (`workspace_path = deps.sandbox_manager.prepare_workspace(...)` unless `dry_run=True` where a temp dir is created).
     - Calls `session = deps.sandbox_manager.provision(ticket_id=task["ticket_id"], workspace_path=workspace_path, branch_name=state["branch_name"])`.
     - Returns `{"sandbox_id": session.sandbox_id, "workspace_path": session.workspace_path, "status": "SANDBOX_READY"}`.

   - **Node 4: `run_implementer(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Calls `deps.coding_harness.execute_patch(...)` at `state["current_rank"]` with `state.get("hydrated_context")`, `state.get("failure_diagnostics")`, and `state.get("escalated_from_rank")`.
     - Appends any `patch_result.discovered_insights` into `session_annotations`.
     - Returns `{"patch_result": patch_result.model_dump(), "session_annotations": annotations, "status": "IMPLEMENTING"}`.

   - **Node 5: `run_verification(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Calls `report = deps.gate_runner.run_in_sandbox(...)`.
     - Returns `{"verification_report": report.model_dump(), "status": "VERIFYING"}`.

   - **Node 6a & 6b: `retry_same_rank_node` and `step_up_next_rank_node`**
     - `retry_same_rank_node`: calls `apply_retry_transition(state, step_up=False, max_configured_rank=deps.model_registry.max_rank)` and sets `"escalated_from_rank": None`.
     - `step_up_next_rank_node`: records `prev_rank = state["current_rank"]`, calls `apply_retry_transition(state, step_up=True, max_configured_rank=deps.model_registry.max_rank)`, and sets `"escalated_from_rank": prev_rank`.
     - Both transition unconditionally back to `run_implementer`.

   - **Node 7: `publish_draft_pr(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Extracts `ModelBindingMetadata(**state["patch_result"]["model_routing"])`.
     - Calls `pr_url = deps.pr_publisher.publish(...)`.
     - Calls `deps.sandbox_manager.destroy(state["sandbox_id"])`.
     - Returns `{"pr_url": pr_url, "status": "PR_CREATED"}` and transitions to `run_retrospective`.

   - **Node 8: `hitl_escalation(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Determines `trigger_reason` and `risk_level`:
       - If `GITLEAKS_SECRETS` failed -> `risk_level = "CRITICAL"`, `trigger_reason = "GITLEAKS_SECRETS detected exposed secret in workspace; branch push blocked."`
       - Otherwise -> `risk_level = "HIGH"`, `trigger_reason = f"Verification failed after {state['attempt_number']} attempts (rank={state['current_rank']})."`
     - Destroys active sandbox container (`deps.sandbox_manager.destroy(state["sandbox_id"])`) BEFORE pausing if secrets leaked or container resources are held, while preserving diagnostic state in checkpoint.
     - Builds `payload = InterruptReviewPayload(...)`.
     - Calls `human_response = langgraph.types.interrupt(payload.model_dump())`!
       - When first reached, LangGraph halts execution immediately and persists the exact state + interrupt payload in the checkpointer.
       - When resumed via `Command(resume=decision_dict)`: validates `HumanApprovalDecision(**human_response)`, sets `status = "ESCALATED_HITL"` (or `"FAILED"` on `"ABORT"`), stores `"hitl_decision": decision.model_dump()`, and proceeds to `run_retrospective` (or loops back to `provision_sandbox` with `revision_instructions` appended to `failure_diagnostics` if `decision.decision == "REVISE"` and secrets did NOT leak!).

   - **Node 9: `run_retrospective(state: BatutaPhase1State) -> Dict[str, Any]`**
     - Collects `discovered_insights` and `invalidated_knowledge_ids` from `patch_result` and `verification_report`.
     - If `verification_report` failed repeatedly, synthesizes a `FAILURE_LESSON` `CandidateInsight` summarizing the failing gates and `target_files`.
     - If `pr_url` was created (`overall_passed == True`), marks hydrated `ACTIVE` and `SUSPECT` entries that weren't invalidated as `validated_entry_ids`, and records file touches via `store.record_file_touch(...)`.
     - Invokes `RetrospectiveCurator(deps.knowledge_store).run_retrospective(..., persist=deps.persist_knowledge)`.
     - Preserves terminal `status` if `"ESCALATED_HITL"` or `"FAILED"`, otherwise sets `status = "RETROSPECTIVE_COMPLETE"` (while keeping `pr_url` populated!).
     - Transitions to `END`.

3. **Graph Wiring Diagram**:
   ```text
   START
     │
     ▼
   ingest_task ──► hydrate_context ──► provision_sandbox ──► run_implementer ──► run_verification
                                             ▲                      ▲                    │
                                             │ (REVISE)             │                    ├─ overall_passed == True ──────────► publish_draft_pr ──► run_retrospective ──► END
                                             │                      ├── retry_same_rank ─┤ (attempt == 1 & no secrets)                                       ▲
                                             │                      └── step_up_rank ────┤ (attempt >= 2 & rank < max_rank)                                  │
                                             └──────────────────── hitl_escalation ◄─────┴─ (GITLEAKS failed OR max_attempts OR rank exhausted) ─────────────┘
   ```

4. **Checkpointer Context Manager (`checkpointer_context(postgres_dsn: Optional[str] = None)`)**:
   - Provide an async context manager:
     ```python
     @asynccontextmanager
     async def create_checkpointer(postgres_dsn: Optional[str] = None):
         dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
         if dsn:
             from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
             async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
                 await saver.setup()
                 yield saver
         else:
             from langgraph.checkpoint.memory import MemorySaver
             yield MemorySaver()
     ```
   - This ensures production runs use durable PostgreSQL (`AsyncPostgresSaver`) keyed by `configurable={"thread_id": f"batuta-{ticket_id}"}`, while local offline runs without a Postgres daemon still work seamlessly and tests can test both `MemorySaver` AND `AsyncPostgresSaver`!

---

### Step 9: CLI Runner & Human Resume Entrypoint (`src/batuta/cli.py`)

Create `src/batuta/cli.py` using Python's standard `argparse` and `asyncio` so operators can meet Phase 1's Exit Criteria (*"A manually submitted JSON task triggers an isolated container run, successfully passes all local tests and linters, and produces a clean draft Pull Request accompanied by full execution logs"*):

1. **Subcommand 1: `batuta run`**
   - Arguments:
     - `--task-file <path>` (required): Path to a JSON file conforming to `Phase1TaskInput`.
     - `--models-config <path>` (default: `config/models.yaml`)
     - `--sandbox-config <path>` (default: `config/sandbox.yaml`)
     - `--knowledge-dir <path>` (default: `.batuta/knowledge`)
     - `--driver {docker,arapuca_vm,arapuca_process}` (optional override)
     - `--postgres-dsn <dsn>` (optional; falls back to `BATUTA_POSTGRES_DSN`)
     - `--dry-run` (flag: runs sandbox & VCS in dry-run mode for smoke testing)
   - Behavior:
     - Starts `ModelGatewayProxy` context manager on an ephemeral Unix Domain Socket directory (`/tmp/opencode/batuta-proxy-<uuid>`).
     - Opens `create_checkpointer(args.postgres_dsn)`.
     - Compiles `build_phase1_graph(deps, checkpointer=saver)`.
     - Streams node transitions (`async for event in graph.astream(initial_state, config={"configurable": {"thread_id": f"batuta-{task.ticket_id}"}})`), logging structured JSON lines per node completion.
     - Inspects final `graph.aget_state(config)`:
       - If interrupted at `hitl_escalation`, prints the `InterruptReviewPayload` JSON and exits with exit code `2` (indicating HITL pending).
       - If `pr_url` is set, prints final summary JSON (`status`, `pr_url`, `attempt_number`, `current_rank`, `retrospective_report`) and exits `0`.

2. **Subcommand 2: `batuta resume`**
   - Arguments:
     - `--thread-id <str>` (required, e.g. `batuta-TICKET-1`)
     - `--decision {APPROVE,REVISE,ABORT}` (required)
     - `--reviewer <str>` (required, e.g. `alice@example.com`)
     - `--instructions <str>` (required when `--decision REVISE`)
     - `--postgres-dsn <dsn>` (optional)
   - Behavior:
     - Validates `HumanApprovalDecision`, resumes the paused LangGraph thread via `Command(resume=decision.model_dump())`, and prints final state JSON.

---

## 3. Comprehensive Verification & Acceptance Test Plan (`tests/`)

Every single item in `docs/05 - Phase 1 Technical Specification.md` Section 8 (**Phase 1 Acceptance & Verification Checklist**) MUST be covered by automated `pytest` tests.

### 3.1 Keep Existing Tests Passing (`tests/test_phase1_pipeline.py`)
Do not delete or weaken:
- `test_sandbox_isolation_and_pluggable_drivers`
- `test_horizontal_failover_on_primary_timeout`
- `test_vertical_step_up_and_secret_escalation`
- `test_knowledge_hydration_and_phased_deprecation`

### 3.2 New Test File 1: `tests/test_gateway_and_proxy.py`
1. `test_litellm_provider_normalization_and_missing_key_failover`:
   - Mock `litellm.completion` / `litellm.acompletion`; verify `google` -> `gemini/...`, `openai_compatible` -> `openai/...` with `api_base`, and verify missing `OPENAI_API_KEY` or HTTP 429 on primary triggers horizontal failover (`fallback_index == 1`).
2. `test_agent_overrides_clamping`:
   - Verify `resolve_rank_for_agent(1, "security_auditor") == 3` and `resolve_rank_for_agent(99, "implementer_coder") == 4`.
3. `test_sandbox_proxy_bridge_uds_and_token_auth`:
   - Start `ModelGatewayProxy` in an async test with a mocked `ModelRegistry`.
   - Send an unauthenticated `POST /v1/chat/completions` -> assert HTTP `401`.
   - Register session token for `rank=2, escalated_from_rank=1`; send authenticated OpenAI-format `POST /v1/chat/completions` over Unix Domain Socket (using `httpx.AsyncHTTPTransport(uds=...)`) -> assert HTTP `200`, valid OpenAI `choices[0].message.content`, and `proxy.get_last_routing_metadata(session_id).escalated_from_rank == 1`.

### 3.3 New Test File 2: `tests/test_knowledge_lifecycle.py`
1. `test_knowledge_store_atomic_save_and_reload(tmp_path)`:
   - Populate `INVARIANT`, `FAILURE_LESSON`, and `QUARANTINED` entries, call `store.save()`, instantiate a fresh `KnowledgeStore(tmp_path)`, and assert all entries round-trip across `architecture_map.json`, `failure_lessons.json`, and `quarantine.json`.
2. `test_real_git_blob_sha_staleness_check(tmp_path)`:
   - Initialize a temporary git repo in `tmp_path`, commit `app.py`, compute `blob_sha` via `compute_git_blob_shas`, store an `ACTIVE` entry with that SHA, verify `hydrate_for_files` keeps it `ACTIVE`; modify `app.py`, re-compute blob SHAs, and verify `hydrate_for_files` transitions it to `SUSPECT`.
3. `test_unreferenced_runs_and_30_day_quarantine_prune(tmp_path)`:
   - Touch a file 5 times without referencing `INV-001` -> assert `ACTIVE -> SUSPECT`.
   - Invalidate `INV-001` -> assert `SUSPECT -> QUARANTINED` with `quarantined_at` populated.
   - Call `prune_expired_quarantine(now=future_plus_31_days)` -> assert `QUARANTINED -> PRUNED` and removed from `quarantine.json`.

### 3.4 New Test File 3: `tests/test_workflow_checkpoint.py`
1. `test_e2e_rank_step_up_and_draft_pr(tmp_path)`:
   - Run the full compiled LangGraph workflow (`build_phase1_graph`) on a temporary git repo where:
     - Attempt 1 (Rank 1): `UNIT_TESTS` fails.
     - Attempt 2 (Rank 1, `RETRY_SAME_RANK`): `UNIT_TESTS` fails again.
     - Attempt 3 (Rank 2, `STEP_UP_NEXT_RANK`, `escalated_from_rank == 1`): all 6 gates pass!
   - Assert `final_state["current_rank"] == 2`, `final_state["attempt_number"] == 3`, `final_state["pr_url"]` is created, sandbox session is destroyed, and `final_state["retrospective_report"]` is recorded.
2. `test_gitleaks_secret_triggers_immediate_hitl_interrupt_without_pr(tmp_path)`:
   - Simulate `GITLEAKS_SECRETS` failing on Attempt 1.
   - Assert graph pauses via `interrupt()` at `hitl_escalation` with `attempt_number == 1` (zero repair retries!), `pr_url is None`, `pr_publisher` was NEVER called, and resuming with `Command(resume={"thread_id": ..., "decision": "ABORT", "reviewer_identity": "sec@ops"})` completes retrospective cleanly.
3. `test_unauthorized_diff_scope_reverted_before_verification(tmp_path)`:
   - Simulate coding worker modifying both `src/allowed.py` and `src/forbidden.py` in a temp git workspace.
   - Assert `HeadlessCodingHarness.execute_patch` reverts `src/forbidden.py` to `HEAD` while preserving `src/allowed.py` and `tests/test_allowed.py`.
4. `test_checkpoint_crash_recovery_resumes_from_interrupted_node(tmp_path)`:
   - Use a shared checkpointer instance (testing `MemorySaver` always, and `AsyncPostgresSaver` automatically whenever `BATUTA_TEST_POSTGRES_DSN` is set or via mocked `AsyncPostgresSaver` adapter).
   - Inject an exception inside `run_verification` on the first invocation (simulating worker process termination after `run_implementer` checkpointed).
   - Re-invoke graph with `None` input and the SAME `thread_id`: assert `ingest_task`, `hydrate_context`, `provision_sandbox`, and `run_implementer` are NOT re-executed, and execution resumes directly at `run_verification` through `publish_draft_pr`!

### 3.5 New Test File 4: `tests/test_docker_integration.py`
1. `test_sandbox_env_strips_all_api_keys_and_enforces_quotas`:
   - Set dummy `OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `ARAPUCA_SECRET` in `os.environ` (`monkeypatch.setenv`).
   - Verify `SandboxManager.sanitize_env()` strips all four keys, and `SandboxManager.build_command()` includes `--cpus=2.0`, `--memory=4g`, `--memory-swap=4g`, `--pids-limit=256`, `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--user=10001:10001`, and `--tmpfs` mounts.
2. `test_live_docker_build_and_inspect_if_daemon_available` (marked `@pytest.mark.skipif(shutil.which("docker") is None, ...)` and gracefully skipped if Docker daemon is unreachable):
   - Builds `docker/Dockerfile.sandbox` as `batuta-sandbox:test`.
   - Starts a container via `SandboxManager` and inspects via `docker inspect`: asserts `HostConfig.NetworkMode == "none"`, `HostConfig.ReadonlyRootfs is True`, `HostConfig.CapDrop == ["ALL"]`, and `whoami` inside container outputs `batuta`.

---

## 4. Final Definition of Done (Verification Commands)

Before declaring Phase 1 complete, the implementing agent MUST run all four verification commands below from the repository root and confirm **zero errors**:

```bash
# 1. Install package in editable mode with dev dependencies
pip install -e ".[dev]"

# 2. Static lint check
ruff check src/ tests/

# 3. Static type check
mypy src/batuta/

# 4. Full automated test suite
pytest -v tests/

# 5. CLI end-to-end dry-run smoke test
python -m batuta.cli run --dry-run --task-file <(cat << 'JSON'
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
JSON
)
```
