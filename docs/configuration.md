# Batuta Comprehensive Configuration Reference

Batuta is configured through four YAML files in `config/`, an offline SAST ruleset in `docker/`, task JSON payloads, environment variables, and CLI flags.

---

## 1. `config/models.yaml` — N-Tier Model Registry & Routing

Controls how relative capability ranks (`1..N`) map to LLM providers, horizontal fallbacks, escalation timeouts, and per-agent rank boundaries.

### Schema & Fields

| Section / Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `escalation_policy.max_rank` | `int` | `4` | Upper bound for vertical rank step-up across the platform |
| `escalation_policy.step_up_on_failure` | `bool` | `true` | Automatically increment rank (`N → N+1`) after verification failure or low scanner confidence |
| `escalation_policy.request_timeout_seconds` | `int` | `300` | Per-request LLM timeout (seconds) before classifying as `timeout` and failing over |
| `tiers[].rank` | `int` | *required* | Positive integer rank (`1` = fastest/cheapest, `N` = strongest reasoning) |
| `tiers[].primary.provider` | `enum` | *required* | One of: `openai_compatible`, `google`, `openai`, `anthropic`, `deepseek`, `agy_cli` |
| `tiers[].primary.model` | `str` | *required* | Model identifier (normalized automatically for LiteLLM, or passed to `agy --model`; `"default"` omits `--model`) |
| `tiers[].primary.base_url` | `str \| null` | `null` | Base URL for `openai_compatible` endpoints (e.g., `http://localhost:11434/v1`) |
| `tiers[].primary.api_key_env` | `str \| null` | `null` | Name of the environment variable holding the provider API key |
| `tiers[].primary.effort` | `enum \| null` | `null` | Optional `agy_cli` reasoning effort (`low`, `medium`, `high`, `xhigh`, `max`) |
| `tiers[].primary.agy_binary` | `str \| null` | `null` | Optional per-endpoint override for the local `agy` binary path |
| `tiers[].fallbacks` | `list` | `[]` | Ordered list of intra-rank failover endpoints (same schema as `primary`) |
| `agent_overrides.<role>.min_rank` | `int` | `1` | Minimum rank allowed for this agent role (clamps lower requests upward) |
| `agent_overrides.<role>.max_rank` | `int` | `max_rank` | Maximum rank allowed for this agent role (clamps higher requests downward) |
| `embeddings.provider` | `enum` | `hash` | Semantic embedder for memory retrieval & deduplication: `hash` (offline, forced under `--use-local-agy`) or `litellm` |
| `embeddings.model` | `str` | `text-embedding-3-small` | LiteLLM embedding model used when `embeddings.provider: litellm` |
| `embeddings.dimensions` | `int` | `256` | Vector dimensionality (`>= 16`) |
| `agy.binary` | `str` | `"agy"` | Local Antigravity CLI executable name or path |
| `agy.planning_timeout_seconds` | `int` | `180` | Per-turn timeout for workspace-aware read-only planning/review `agy --mode plan` subagents |
| `agy.coding_timeout_seconds` | `int` | `600` | Per-turn timeout for bounded `AgyWorkerAdapter` coding subagents |
| `agy.max_concurrent_calls` | `int` | `1` | Sequential semaphore ceiling on concurrent `agy` subprocesses (keep `1` on consumer accounts) |
| `agy.cooldown_seconds` | `float` | `2.0` | Minimum cooldown delay between sequential `agy` / `agy acp` turns |
| `agy.max_turns_per_ticket` | `int` | `12` | Hard circuit-breaker cap on total `agy` turns per ticket |
| `agy.max_daily_turns` | `int` | `100` | Rolling 24-hour cap on total `agy` turns for autonomous/unattended safety |
| `agy.max_consecutive_errors` | `int` | `3` | Consecutive error threshold that halts further `agy` turns (403/auth/quota halt immediately) |
| `agy.max_internal_subagents` | `int` | `3` | Prompt cap on internal subagents per `agy` turn |
| `agy.permission_mode` | `enum` | `"accept-edits"` | Coding worker mode: `accept-edits` (with `--sandbox`), `auto`, or `dangerously-skip-permissions` (isolated VMs/containers only) |
| `agy.use_sandbox` | `bool` | `true` | Passes `--sandbox` to `agy` unless `dangerously-skip-permissions` is active |
| `agy.use_json_schema` | `bool` | `true` | Passes `--json-schema <file>` for structured planning/review deliverables |
| `agy.agent_map` | `dict[str, str]` | `{}` | Optional mapping from Batuta role (`lead_architect`, `qa_strategist`, `security_auditor`, `implementer_coder`, `scanner_analyzer`) to custom Antigravity `--agent` names |
| `agy.log_dir` | `str` | `".batuta/logs/agy"` | Directory for unique per-invocation `--log-file` diagnostics |

### Supported Agent Role Keys

`security_auditor`, `implementer_coder`, `lead_architect`, `qa_strategist`, `triage_router`, `scanner_analyzer`, `knowledge_curator`.

### Provider Normalization Rules

- `google` → `gemini/<model>`
- `openai` → `openai/<model>`
- `anthropic` → `anthropic/<model>`
- `deepseek` → `deepseek/<model>` (defaults `api_key_env` to `DEEPSEEK_API_KEY`)
- `openai_compatible` → `openai/<model>` with `api_base=<base_url>`
- `agy_cli` → local Antigravity CLI (`agy`) headless subagent invoked in the real repository/workspace (`cwd`) with `--input-format text --output-format json --print-timeout`, `--mode plan --sandbox --json-schema` for read-only planning/review/scanning subagents, and `--mode accept-edits --sandbox` (via `AgyWorkerAdapter`) for coding. **Compliance guardrails (Antigravity Terms of Use Section 6):** `agy_cli` is **never** exposed as a raw chat-completion backend (`ModelRegistry.chat_completion()`, `ModelGatewayProxy`, `aider`, and `native_patch` all refuse `agy_cli`), triage & curator stay deterministic, and multi-user deployments (non-loopback `batuta serve`, signed multi-reviewer tokens, shared PostgreSQL clusters, or inbound VCS webhooks) are blocked when local `agy` is active. Pre-authenticate once interactively via `agy` and verify with `agy models`. Enable locally via `--use-local-agy`, `BATUTA_USE_LOCAL_AGY=1`, or the `local-agy` preset in `batuta setup`.

### Example (`config/models.yaml`)

```yaml
escalation_policy:
  max_rank: 4
  step_up_on_failure: true
  request_timeout_seconds: 300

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

agent_overrides:
  security_auditor:   { min_rank: 3, max_rank: 4 }
  implementer_coder:  { min_rank: 2, max_rank: 4 }
  lead_architect:     { min_rank: 3, max_rank: 4 }
  qa_strategist:      { min_rank: 3, max_rank: 4 }
  triage_router:      { min_rank: 1, max_rank: 4 }
  scanner_analyzer:   { min_rank: 1, max_rank: 4 }
  knowledge_curator:  { min_rank: 1, max_rank: 4 }
```

---

## 2. `config/sandbox.yaml` — Ephemeral Sandbox Drivers

Configures the isolation backend, security hardening flags, and resource quotas for sandboxed coding and verification.

### Top-Level Fields

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `default_driver` | `enum` | `docker` | Default sandbox backend: `docker`, `arapuca_vm`, or `arapuca_process` |
| `gvisor_enabled` | `bool` | `true` | Attempt `--runtime=runsc` for Docker; falls back gracefully to host runtime if absent |
| `coding_worker` | `enum` | `auto` | Coding worker backend: `auto` (`agy` for `agy_cli` models, otherwise `aider` with `native_patch` fallback), `agy`, `acp` (opt-in Agent Client Protocol stdio server such as `agy acp`), `aider`, `native_patch`, `custom_cli`, or plugin name |
| `acp.command` | `list[str]` | `["agy", "acp"]` | ACP stdio server command; built-in tools stay enabled via `session/set_mode` (spoofing/endpoint/tool-stripping flags are blocked for `agy`) |
| `acp.session_mode` | `enum` | `"accept-edits"` | Native ACP session mode (`accept-edits`, `auto`, or `default`) applied via `session/set_mode` |
| `acp.use_sandbox` | `bool` | `true` | Passes `--sandbox` to `agy acp` unless `dangerously_skip_permissions: true` |
| `acp.max_concurrent_calls` | `int` | `1` | Sequential turn semaphore (keep `1` on consumer accounts; use `GEMINI_API_KEY` for parallel workers) |
| `acp.cooldown_seconds` | `float` | `2.0` | Inter-turn cooldown between sequential ACP turns |
| `acp.reuse_session_across_retries` | `bool` | `true` | Reuses the warm ACP `sessionId` across verification retries so the ACP agent owns its session history |
| `custom_worker_cli.command_template` | `list[str]` | `[]` | Template argv for `coding_worker: custom_cli` supporting `{prompt}`, `{model}`, `{provider}`, `{files}` |

### Replacing Aider with a Custom Coding CLI (`custom_cli`) or Plugin

Batuta's coding layer is pluggable (`auto`, `aider`, `native_patch`, `custom_cli`, or an entry-point plugin). To replace Aider with another headless coding CLI (such as OpenCode, Codex CLI, Claude Code, or an internal script):

#### Step 1: Configure `coding_worker: custom_cli` in `.batuta/config/sandbox.yaml` (or `config/sandbox.yaml`)

> **Important — How Multi-Provider Routing Works Inside the Sandbox (Gemini, Anthropic, DeepSeek, Ollama, OpenAI):**
> Regardless of which provider (`google`, `anthropic`, `deepseek`, `openai`, or `openai_compatible`) you configure in `models.yaml`, the container runs with `--network=none` and **never receives raw provider API keys**. Instead, Batuta's host-side `ModelGatewayProxy` exposes a single **OpenAI-compatible** endpoint (`http://127.0.0.1:18080/v1` inside Docker, injected as both `OPENAI_API_BASE` and `OPENAI_BASE_URL`, with an ephemeral session token in `OPENAI_API_KEY`).
>
> Your custom CLI (including **OpenCode**) should **always** be configured to talk to that single local OpenAI-compatible proxy — **not** directly to `google`, `anthropic`, or `deepseek` endpoints (which are blocked by `--network=none`). Batuta's host proxy then translates and routes every request to whichever provider/model is active for the current rank in `models.yaml` (with failover, step-up, and cost metering).

```yaml
default_driver: docker
coding_worker: custom_cli

custom_worker_cli:
  name: opencode
  command_template:
    - opencode
    - run
    - --model
    - "batuta/{model}"
    - "{prompt}"
    - "{files}"
```

For **OpenCode**, define a `batuta` OpenAI-compatible provider inside your derived sandbox image (e.g. `/etc/batuta/opencode.json`, exported via `ENV OPENCODE_CONFIG=/etc/batuta/opencode.json` in your `Dockerfile`) so OpenCode routes **every** rank/provider (`gemini`, `deepseek`, `anthropic`, `openai`, `ollama`) through Batuta's local proxy:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "batuta": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Batuta Gateway Proxy",
      "options": {
        "baseURL": "{env:OPENAI_BASE_URL}",
        "apiKey": "{env:OPENAI_API_KEY}"
      },
      "models": {
        "deepseek-chat": { "name": "DeepSeek Chat (via Batuta)" },
        "deepseek-reasoner": { "name": "DeepSeek Reasoner (via Batuta)" },
        "gemini-2.5-flash": { "name": "Gemini 2.5 Flash (via Batuta)" },
        "gemini-2.5-pro": { "name": "Gemini 2.5 Pro (via Batuta)" },
        "claude-3-7-sonnet-20250219": { "name": "Claude 3.7 Sonnet (via Batuta)" },
        "gpt-4o": { "name": "GPT-4o (via Batuta)" }
      }
    }
  }
}
```

*(Any model name listed in `models.yaml` should have a matching key under `provider.batuta.models` — or pass a single fixed alias like `--model batuta/active` and register `"active": { "name": "Active Batuta Rank" }`, because Batuta's host proxy routes by the session's active N-tier rank rather than the client's model string!)*

**Supported template placeholders:**
- `{prompt}` — The full task prompt (spec, test plan, hydrated memory invariants, and previous verification failure diagnostics).
- `{model}` — Resolved model identifier for the current N-tier rank (from `models.yaml`).
- `{provider}` — Resolved provider name (`google`, `openai`, `anthropic`, `deepseek`, `openai_compatible`).
- `{files}` — When placed as a standalone list element (`"{files}"`), expands into **separate argv arguments** (one per target file), avoiding shell-quoting issues.

**Additional `command_template` examples:**

```yaml
# Codex CLI (non-interactive)
custom_worker_cli:
  name: codex
  command_template: ["codex", "exec", "--model", "{model}", "{prompt}"]

# Claude Code (headless print/edit mode)
custom_worker_cli:
  name: claude-code
  command_template: ["claude", "-p", "{prompt}", "--model", "{model}"]

# Custom wrapper script mounted or baked into the image
custom_worker_cli:
  name: my-coder
  command_template: ["/usr/local/bin/my-coder", "--provider", "{provider}", "--model", "{model}", "--prompt", "{prompt}", "--files", "{files}"]
```

#### Step 2: Make the CLI Binary Available in Your Execution Environment

- **When using `default_driver: docker` (or Podman):** The container runs offline (`--network=none`) from `drivers.docker.image`, so your CLI binary must be installed inside the image. Build a small derived image on top of `batuta-sandbox:latest`:

  ```dockerfile
  FROM batuta-sandbox:latest
  USER root
  # Install your CLI binary (example: Node/npm or static binary)
  RUN npm install -g @openai/codex
  USER batuta
  ```

  Build and point `sandbox.yaml` at it:

  ```bash
  docker build -t batuta-sandbox-custom:latest -f Dockerfile.custom .
  ```

  ```yaml
  drivers:
    docker:
      image: batuta-sandbox-custom:latest
  ```

- **When using `default_driver: arapuca_process`:** Install the CLI binary on your host `PATH`.

#### Step 3: Proxy & Sandbox Environment Rules Your CLI Must Follow

Inside the sandbox, Batuta enforces zero-trust boundaries:
- **No direct internet access (`--network=none`):** Batuta injects `OPENAI_API_BASE` and `OPENAI_BASE_URL` (pointing to Batuta's local metered proxy, `http://127.0.0.1:18080/v1` inside Docker via UDS bridge) and `OPENAI_API_KEY` (an ephemeral per-session token). Configure your CLI to call this OpenAI-compatible proxy rather than direct cloud hosts (Gemini, Anthropic, DeepSeek, OpenAI) — Batuta's host proxy handles the real provider protocol, credentials, and full `tools` / `tool_choice` / `parallel_tool_calls` / streaming `delta.tool_calls` passthrough automatically so raw API keys never enter sandboxes.
- **Read-only root filesystem & read-only `.git` (`/workspace/.git:ro`):** Your CLI must edit files inside `/workspace` without mutating `.git/` (pass `--no-git` / disable auto-commits if your CLI attempts git operations). Write caches/state under `$HOME` (`/home/batuta`, backed by writable tmpfs) or `/tmp` (note `/tmp` is `noexec`).
- **Scope & exit code:** Exit `0` when edits succeed; Batuta automatically reverts edits outside `target_files` (except tests under `tests/`) and captures combined stdout/stderr into `worker_log` for the Execution Inspector.

#### Alternative: Writing a Python Plugin (`batuta.coding_workers`)

For custom logic beyond an argv template, package a `CodingWorkerAdapter` (see `src/batuta/workers/adapters.py`) and register it via Python entry points:

```toml
# In your plugin's pyproject.toml
[project.entry-points."batuta.coding_workers"]
my_agent = "my_pkg.adapter:MyCodingWorkerAdapter"
```

Then select it by name in `sandbox.yaml`:

```yaml
coding_worker: my_agent
```

#### Step 4: Verify Configuration

```bash
batuta config show   # Confirms active sandbox.yaml path & coding_worker mode
batuta doctor        # Verifies container runtime / CLI binary readiness
```

### `drivers.docker`

| Field | Default | Description |
| :--- | :--- | :--- |
| `runtime` | `runsc` | OCI runtime (used when `gvisor_enabled: true` and available) |
| `profile` | `python` | Toolchain build profile (`python`, `node`, `rust`, `go`, `polyglot`) |
| `image` | `batuta-sandbox:latest` | Pre-built image from `docker/Dockerfile.sandbox` |
| `network_mode` | `none` | Disables all outbound/inbound container networking |
| `read_only` | `true` | Mounts root filesystem read-only (with writable `/tmp` tmpfs) |
| `cap_drop` | `[ALL]` | Drops all Linux kernel capabilities |
| `user` | `"10001:10001"` | Unprivileged non-root UID:GID (or `"host"` / `"auto"` to match host POSIX UID:GID) |
| `reuse_container` | `true` | Starts one persistent detached container per ticket (`docker exec`) instead of cold-booting per gate |
| `resources.cpus` | `2.0` | CPU core quota |
| `resources.memory` | `4g` | Memory ceiling |
| `resources.pids_limit` | `256` | Fork-bomb protection |
| `resources.timeout_seconds` | `600` | Command execution timeout (returns `exit_code=124` on expiry) |

### `drivers.arapuca_vm` & `drivers.arapuca_process`

- **`arapuca_vm`:** Runs workloads inside a `libkrun` microVM (`rootfs`, `mount_type: virtiofs`, `vsock_auth: true`, `fail_closed: true`, `agent_proxy`, `cpus`, `memory_mb`).
- **`arapuca_process`:** Lightweight OS-native process sandbox (`isolation: OS_NATIVE`, `strip_env: ["ARAPUCA_*", "*API_KEY*"]`, `audit_logging: true`, `startup_timeout_ms: 100`).

---

## 3. `config/governance.yaml` — Circuit Breakers, HITL Policies & Control Server

Validated by `GovernanceConfig` (`src/batuta/governance/config.py`). If the file is missing, Batuta falls back to the safe defaults below.

### `circuit_breakers`

| Field | Type | Default | Validation | Description |
| :--- | :--- | :--- | :--- | :--- |
| `max_tokens_per_ticket` | `int` | `120000` | `>= 1` | Hard ceiling on total prompt + completion tokens per ticket |
| `max_cost_usd_per_ticket` | `float` | `2.50` | `> 0.0` | Hard USD spend ceiling per ticket |
| `max_wall_time_seconds_per_ticket` | `float` | `1800` | `> 0.0` | Maximum elapsed execution wall time (30 minutes default) |
| `max_daily_cost_usd` | `float` | `50.00` | `> 0.0` | Rolling daily USD spend limit across all tickets |

### `hitl_policies`

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `require_approval_on_schema_migration` | `bool` | `true` | Pause for HITL when targets or diffs match migration patterns or SQL DDL (`ALTER TABLE`, `DROP TABLE`, `DROP COLUMN`, `op.drop_table`) |
| `require_approval_on_dependency_change` | `bool` | `true` | Pause for HITL when dependency/container manifests are modified |
| `require_approval_on_security_module_change` | `bool` | `true` | Pause for HITL when security-sensitive modules or CI workflows are touched |
| `schema_migration_patterns` | `list[str]` | `["migrations/", "alembic/", "schema.sql"]` | Path substrings identifying database migrations |
| `dependency_manifest_files` | `list[str]` | `["pyproject.toml", "requirements.txt", "poetry.lock", "uv.lock", "package.json", "Cargo.toml", "Dockerfile", "docker/Dockerfile.sandbox"]` | Manifest filenames triggering dependency-change HITL |
| `security_module_patterns` | `list[str]` | `["auth", "crypto", "rbac", "jwt", "oauth", "secrets", ".github/workflows/"]` | Path substrings identifying security-critical code |

### `notifications`

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `enabled` | `bool` | `true` | Master toggle for outbound HITL notifications |
| `webhook_urls` | `list[str]` | `[]` | HTTP endpoints receiving JSON alert cards (signed with `X-Batuta-Signature-256`) |
| `ntfy_topic_url` | `str \| null` | `null` | Optional `ntfy` topic URL for mobile push alerts with `?thread=<id>` click links |
| `timeout_seconds` | `int` | `5` | Non-blocking HTTP dispatch timeout |
| `webhook_secret_env` | `str \| null` | `"BATUTA_WEBHOOK_SECRET"` | Environment variable holding the HMAC-SHA256 signing secret for outbound webhooks |

### `control_server`

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `host` | `str` | `"127.0.0.1"` | Bind address used for dashboard deep-link generation and default server binding |
| `port` | `int` | `8765` | Default HTTP/SSE & PWA port |
| `auth_token_env` | `str` | `"BATUTA_CONTROL_TOKEN"` | Environment variable supplying the master Bearer token / HMAC signing secret |
| `require_signed_reviewer_tokens` | `bool` | `false` | When `true`, rejects static master tokens and requires HMAC-SHA256 signed `btk.*` tokens (binding `reviewer_identity = claims.sub`) |
| `trust_proxy_headers` | `bool` | `false` | When `true`, honors `X-Forwarded-For` for per-IP auth rate limiting behind a trusted reverse proxy; defaults to direct peer IP |

### `telemetry`

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `jsonl_path` | `str \| null` | `null` | Optional local JSONL trace export path (overridable via `BATUTA_TELEMETRY_JSONL`) |
| `otlp_endpoint` | `str \| null` | `null` | OTLP HTTP base URL for async batched `/v1/traces` export (or `OTEL_EXPORTER_OTLP_ENDPOINT`) |
| `otlp_headers_env` | `str \| null` | `"OTEL_EXPORTER_OTLP_HEADERS"` | Environment variable containing comma-separated `k=v` OTLP auth headers |
| `langfuse_host` | `str \| null` | `null` | Langfuse host URL for async batched ingestion (or `LANGFUSE_HOST`) |
| `langfuse_public_key_env` | `str` | `"LANGFUSE_PUBLIC_KEY"` | Env var name holding the Langfuse public key |
| `langfuse_secret_key_env` | `str` | `"LANGFUSE_SECRET_KEY"` | Env var name holding the Langfuse secret key |
| `batch_size` | `int` | `32` | Maximum spans per async background HTTP export batch |
| `flush_interval_seconds` | `float` | `2.0` | Maximum delay before flushing partial async telemetry batches |
| `timeout_seconds` | `float` | `3.0` | HTTP request timeout for OTLP and Langfuse export calls |

---

## 4. `config/benchmarks.yaml` — N-Tier Routing Benchmarks

Used by `batuta benchmark` to evaluate cost vs. resolution rate across routing profiles.

- **`cases[]`:** Historical or synthetic tasks with `case_id`, `title`, `complexity` (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`), `min_capable_rank`, `simulated_tokens_per_attempt`, and `target_files`.
- **`profiles[]`:** Candidate strategies with `profile_name`, `initial_implementer_rank`, `step_up_on_first_failure`, and `max_attempts`.

---

## 5. Task Input JSON Schema (`TaskInput`)

Passed to `batuta run --task-file <path>`:

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `ticket_id` | `str` | *required* | Unique ticket identifier (forms branch `batuta/<ticket_id>` and thread `batuta-<ticket_id>`) |
| `repo_url` | `str` | *required* | Local repository path or Git remote URL |
| `base_branch` | `str` | `"main"` | Target base branch for PR creation |
| `title` | `str` | *required* | Short summary of the engineering task |
| `description` | `str` | *required* | Detailed requirements, acceptance criteria, or bug report |
| `target_files` | `list[str]` | `[]` | Permitted files for planning/scoping (auto-discovered via `discover_relevant_files` if omitted) |
| `test_commands` | `list[str]` | `[]` | Command array for `UNIT_TESTS` (auto-detected from `Cargo.toml`/`go.mod`/`package.json`/`pyproject.toml` if omitted) |
| `lint_commands` | `list[str]` | `[]` | Command array for `LINTER` (auto-detected from project manifest if omitted) |
| `build_commands` | `list[str]` | `[]` | Optional command array for the `BUILD` gate |
| `integration_test_commands` | `list[str]` | `[]` | Optional command array for the `INTEGRATION_TESTS` gate |
| `initial_rank` | `int` | `1` | Starting N-tier rank (clamped by `agent_overrides`) |
| `max_attempts` | `int` | `3` | Maximum implementation/verification retry attempts before HITL |

---

## 6. Environment Variables

| Variable | Used By | Purpose |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | `ModelRegistry` | Google Gemini API key (if referenced by `api_key_env`) |
| `OPENAI_API_KEY` | `ModelRegistry` | OpenAI API key (if referenced by `api_key_env`) |
| `ANTHROPIC_API_KEY` | `ModelRegistry` | Anthropic API key (if referenced by `api_key_env`) |
| `DEEPSEEK_API_KEY` | `ModelRegistry` | DeepSeek API key (default for `provider: deepseek`) |
| `BATUTA_USE_LOCAL_AGY` | `cli` & `cli_diagnostics` | Set to `1` to delegate planning, coding, and review to local `agy` headless subagents (single-user sequential workstation only; use `GEMINI_API_KEY` for parallel fleets) |
| `BATUTA_AGY_MODEL` | `cli` & `cli_diagnostics` | Optional single `agy` model override across all ranks (overrides rank-tiered model defaults) |
| `BATUTA_AGY_CODING_MODE` | `cli` & `cli_diagnostics` | Optional coding worker override when using local `agy`: `agy` (default one-shot) or `acp` (opt-in `agy acp` stdio session) |
| `BATUTA_AGY_PERMISSION_MODE` | `cli` & `cli_diagnostics` | Optional permission mode for `AgyWorkerAdapter` / `AcpWorkerAdapter`: `accept-edits` (default), `auto`, or `dangerously-skip-permissions` |
| `BATUTA_AGY_BINARY` | `cli` & `cli_diagnostics` | Optional override for the local `agy` executable path |
| `LITELLM_LOCAL_MODEL_COST_MAP` | `ModelRegistry` | Automatically defaulted to `"True"` to avoid network calls on import |
| `BATUTA_POSTGRES_DSN` | `create_checkpointer` & `batuta.storage` | PostgreSQL DSN enabling pooled (`psycopg_pool`) `AsyncPostgresSaver`, `PostgresBacklogStore`, `PostgresTelemetryStore`, `PostgresKnowledgeStore`, `PostgresGovernanceAuditLog`, and `LISTEN/NOTIFY` SSE relay |
| `BATUTA_CONTROL_TOKEN` | `BatutaControlHttpServer` & `ReviewerTokenManager` | Master Bearer token / HMAC-SHA256 signing secret for `btk.*` reviewer tokens |
| `BATUTA_CONTROL_PREVIOUS_TOKEN` | `BatutaControlHttpServer` | Optional comma-separated prior signing secrets for zero-downtime key rotation |
| `BATUTA_WEBHOOK_SECRET` | `InterruptNotifier` | HMAC-SHA256 secret for `X-Batuta-Signature-256` outbound HITL webhook signatures |
| `BATUTA_GITHUB_WEBHOOK_SECRET` | `BatutaControlHttpServer` | HMAC-SHA256 shared secret for validating `POST /webhooks/github` |
| `BATUTA_GITLAB_WEBHOOK_SECRET` | `BatutaControlHttpServer` | Shared `X-Gitlab-Token` secret for validating `POST /webhooks/gitlab` |
| `BATUTA_FORGEJO_WEBHOOK_SECRET` | `BatutaControlHttpServer` | HMAC-SHA256 shared secret for validating `POST /webhooks/forgejo` |
| `GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_API_URL` | `rest_clients` | Native GitHub / GitHub Enterprise REST API authentication for PRs & issues |
| `GITLAB_TOKEN` | `rest_clients` | Native GitLab REST API authentication for Merge Requests & issues |
| `FORGEJO_TOKEN` / `GITEA_TOKEN` | `rest_clients` | Native Forgejo / Gitea REST API authentication for Pull Requests & issues |
| `BATUTA_LOG_LEVEL` | `logging_config` | Default stderr log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) when neither `--verbose` nor `--quiet` is passed |
| `BATUTA_TELEMETRY_JSONL` | `telemetry.exporters` | Optional path to append OTLP-shaped JSONL span records automatically |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_HEADERS` | `telemetry.exporters` | Auto-enables async batched OTLP `/v1/traces` HTTP export with custom headers |
| `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | `telemetry.exporters` | Auto-enables async batched Langfuse generation ingestion |
| `BATUTA_TEST_POSTGRES_DSN` | `tests/test_postgres_live_integration.py` | Enables live PostgreSQL integration tests (automatically run in CI against `postgres:16`) |
| `BATUTA_NO_DOTENV` | `env_loader` | Set to `1` to disable automatic `.batuta/.env` and `.env` loading at CLI startup |
| `BATUTA_REVIEWER` | `cli_diagnostics` | Default reviewer identity for `batuta approve` when `git config user.email` is unset |
| `NO_COLOR` / `FORCE_COLOR` | `cli_style` | Standard terminal color controls (`NO_COLOR=1` disables ANSI colors; `FORCE_COLOR=1` forces them) |

---

## 7. Persistent State & Storage Layout

| Path | Format | Purpose |
| :--- | :--- | :--- |
| `.batuta/knowledge/architecture_map.json` | JSON | Active component boundaries & architectural invariants (with Git blob & AST symbol hashes) |
| `.batuta/knowledge/failure_lessons.json` | JSON | Distilled failure diagnostics & anti-patterns promoted by `RetrospectiveCuratorAgent` |
| `.batuta/knowledge/quarantine.json` | JSON | Deprecated entries awaiting human restoration or 30-day automatic pruning |
| `.batuta/knowledge/quirks_and_gotchas.md` | Markdown | Human-readable repository quirks hydrated into agent context |
| `.batuta/checkpoints.db` | SQLite (WAL) | Zero-setup durable LangGraph checkpoints enabling cross-process `batuta run` → `batuta resume` |
| `.batuta/backlog.db` | SQLite (WAL) | Dual-track ticket queue, semantic embeddings, and preemption checkpoints (or Postgres `batuta_backlog_tickets`) |
| `.batuta/telemetry.db` | SQLite (WAL) | Per-span and per-ticket token, cost, debate, verification, and savings ledger (or Postgres `batuta_telemetry_spans`) |
| `.batuta/governance_audit.db` | SQLite (WAL) | Immutable human approval ledger with `attestation_sha256` digests (or Postgres `batuta_governance_audit_events`) |

---

## 8. Control Server HTTP, Webhook & MCP Endpoints

When running `batuta serve`:

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /`, `/manifest.webmanifest`, `/sw.js`, `/icon.svg` | Public | Mobile-first PWA shell, vector app icon & service worker |
| `GET /healthz` | Public | Liveness probe (`{"status": "ok", "service": "batuta-control"}`) |
| `POST /api/v1/auth/session` | Public (Token body, rate-limited) | Exchange a valid Bearer/`btk.*` token for an `HttpOnly; SameSite=Strict` session cookie (adds `; Secure` behind `X-Forwarded-Proto: https`; returns `429` + `Retry-After` after repeated failures) |
| `POST /api/v1/auth/logout` | Public | Clear `batuta_session` cookie |
| `POST /webhooks/github` | `X-Hub-Signature-256` | Receives GitHub `issues` and merged `pull_request` webhooks |
| `POST /webhooks/gitlab` | `X-Gitlab-Token` | Receives GitLab `Issue Hook` and merged `Merge Request Hook` webhooks |
| `POST /webhooks/forgejo` | `X-Forgejo-Signature` | Receives Forgejo/Gitea `issues` and merged `pull_request` webhooks |
| `POST /mcp` | `Bearer <token>` | JSON-RPC 2.0 MCP endpoint (resources, tools, prompts) |
| `GET /sse` | `Bearer <token>` | Live pub/sub Server-Sent Events stream (`hitl_interrupt`, `node_progress`, `execution_log`, `decision_submitted`, `worker_cycle_complete`; `?once=1` for snapshot) |
| `GET /api/v1/overview` | `Bearer <token>` | Unread tab counts, worker pool slot summary, active executions, and daily budget snapshot |
| `GET /api/v1/decisions` | `Bearer <token>` | Recent HITL & governance decisions with reviewer identity, stage, feedback, ticket status & PR links |
| `GET /api/v1/activity` | `Bearer <token>` | Live worker executions (with active workflow node) and recent workflow activity |
| `GET /api/v1/executions` | `Bearer <token>` | List active and recent inspectable worker executions |
| `GET /api/v1/executions/{thread_id}` | `Bearer <token>` | Per-step execution timeline, bounded live sub-step logs (`?since_seq=N`), and step artifacts (`worker_log`, per-gate verification output, deliberation spec, diff, peer review) |
| `GET /api/v1/executions/{thread_id}/diff` | `Bearer <token>` | Live workspace `git diff` & changed files (falling back to checkpoint diff after cleanup) |
| `GET /api/v1/approvals` | `Bearer <token>` | List pending HITL approval interrupts |
| `GET /api/v1/tickets/{ticket_id}/audit-bundle` | `Bearer <token>` | Full audit bundle including snapshotted unified `git_diff`, `ImplementationSpec`, `TestPlan`, and attestations |
| `GET /api/v1/interrupts/{thread_id}` | `Bearer <token>` | Modality-formatted (`mobile`) interrupt context |
| `POST /api/v1/approvals/{thread_id}/decide` | `Bearer <token>` | Submit `APPROVE`, `REVISE`, or `ABORT` decision |
| `POST /api/v1/features` | `Bearer <token>` | Inject a priority Track A feature request |
| `POST /api/v1/workers/preempt` | `Bearer <token>` | Request pause/preemption of active Track B worker |
| `GET /api/v1/backlog` | `Bearer <token>` | Inspect dual-track backlog queue |
| `GET /api/v1/knowledge/status` | `Bearer <token>` | Inspect living codebase memory health & suspect/quarantined entries |
| `POST /api/v1/knowledge/{entry_id}/review` | `Bearer <token>` | Approve/restore or reject/prune a knowledge entry |
| `GET /api/v1/telemetry/summary` | `Bearer <token>` | Aggregated telemetry, budget, and token-savings metrics |
