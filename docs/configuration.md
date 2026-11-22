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
| `escalation_policy.request_timeout_seconds` | `int` | `90` | Per-request LLM timeout before classifying as `timeout` and failing over |
| `tiers[].rank` | `int` | *required* | Positive integer rank (`1` = fastest/cheapest, `N` = strongest reasoning) |
| `tiers[].primary.provider` | `enum` | *required* | One of: `openai_compatible`, `google`, `openai`, `anthropic` |
| `tiers[].primary.model` | `str` | *required* | Model identifier (normalized automatically for LiteLLM) |
| `tiers[].primary.base_url` | `str \| null` | `null` | Base URL for `openai_compatible` endpoints (e.g., `http://localhost:11434/v1`) |
| `tiers[].primary.api_key_env` | `str \| null` | `null` | Name of the environment variable holding the provider API key |
| `tiers[].fallbacks` | `list` | `[]` | Ordered list of intra-rank failover endpoints (same schema as `primary`) |
| `agent_overrides.<role>.min_rank` | `int` | `1` | Minimum rank allowed for this agent role (clamps lower requests upward) |
| `agent_overrides.<role>.max_rank` | `int` | `max_rank` | Maximum rank allowed for this agent role (clamps higher requests downward) |

### Supported Agent Role Keys

`security_auditor`, `implementer_coder`, `lead_architect`, `qa_strategist`, `triage_router`, `scanner_analyzer`, `knowledge_curator`.

### Provider Normalization Rules

- `google` → `gemini/<model>`
- `openai` → `openai/<model>`
- `anthropic` → `anthropic/<model>`
- `openai_compatible` → `openai/<model>` with `api_base=<base_url>`

### Example (`config/models.yaml`)

```yaml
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

### `drivers.docker`

| Field | Default | Description |
| :--- | :--- | :--- |
| `runtime` | `runsc` | OCI runtime (used when `gvisor_enabled: true` and available) |
| `image` | `batuta-sandbox:latest` | Pre-built image from `docker/Dockerfile.sandbox` |
| `network_mode` | `none` | Disables all outbound/inbound container networking |
| `read_only` | `true` | Mounts root filesystem read-only (with writable `/tmp` tmpfs) |
| `cap_drop` | `[ALL]` | Drops all Linux kernel capabilities |
| `user` | `"10001:10001"` | Unprivileged non-root UID:GID |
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
| `webhook_urls` | `list[str]` | `[]` | HTTP endpoints receiving JSON alert cards (signed with `X-Batuta-Signature-256` when a secret is provided) |
| `ntfy_topic_url` | `str \| null` | `null` | Optional `ntfy` topic URL (e.g., `https://ntfy.sh/batuta-ops`) for mobile push alerts with `?thread=<id>` click links |
| `timeout_seconds` | `int` | `5` | Non-blocking HTTP dispatch timeout |

### `control_server`

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `host` | `str` | `"127.0.0.1"` | Bind address used for dashboard deep-link generation and default server binding |
| `port` | `int` | `8765` | Default HTTP/SSE & PWA port |
| `auth_token_env` | `str` | `"BATUTA_CONTROL_TOKEN"` | Environment variable supplying the Bearer token |

---

## 4. `config/benchmarks.yaml` — N-Tier Routing Benchmarks

Used by `batuta benchmark` to evaluate cost vs. resolution rate across routing profiles.

- **`cases[]`:** Historical or synthetic tasks with `case_id`, `title`, `complexity` (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`), `min_capable_rank`, `simulated_tokens_per_attempt`, and `target_files`.
- **`profiles[]`:** Candidate strategies with `profile_name`, `initial_implementer_rank`, `step_up_on_first_failure`, and `max_attempts`.

---

## 5. Task Input JSON Schema (`Phase1TaskInput`)

Passed to `batuta run --task-file <path>`:

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `ticket_id` | `str` | *required* | Unique ticket identifier (forms branch `batuta/<ticket_id>` and thread `batuta-<ticket_id>`) |
| `repo_url` | `str` | *required* | Local repository path or Git remote URL |
| `base_branch` | `str` | `"main"` | Target base branch for PR creation |
| `title` | `str` | *required* | Short summary of the engineering task |
| `description` | `str` | *required* | Detailed requirements, acceptance criteria, or bug report |
| `target_files` | `list[str]` | *required* | Explicitly permitted files for initial planning/scoping |
| `test_commands` | `list[str]` | `["pytest", "-q"]` | Command array for the `UNIT_TESTS` verification gate |
| `lint_commands` | `list[str]` | `["ruff", "check", "."]` | Command array for the `LINTER` verification gate |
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
| `LITELLM_LOCAL_MODEL_COST_MAP` | `ModelRegistry` | Automatically defaulted to `"True"` to avoid network calls on import |
| `BATUTA_POSTGRES_DSN` | `create_checkpointer` | PostgreSQL connection string for durable LangGraph checkpoints (fallback when `--postgres-dsn` is omitted) |
| `BATUTA_CONTROL_TOKEN` | `BatutaControlHttpServer` | Bearer token required for `/mcp`, `/sse`, and `/api/v1/*` routes |
| `BATUTA_GITHUB_WEBHOOK_SECRET` | `BatutaControlHttpServer` | HMAC-SHA256 shared secret for validating `POST /webhooks/github` |

---

## 7. Persistent State & Storage Layout

| Path | Format | Purpose |
| :--- | :--- | :--- |
| `.batuta/knowledge/architecture_map.json` | JSON | Active component boundaries & architectural invariants (with Git blob & AST symbol hashes) |
| `.batuta/knowledge/failure_lessons.json` | JSON | Distilled failure diagnostics & anti-patterns promoted by `RetrospectiveCuratorAgent` |
| `.batuta/knowledge/quarantine.json` | JSON | Deprecated entries awaiting human restoration or 30-day automatic pruning |
| `.batuta/knowledge/quirks_and_gotchas.md` | Markdown | Human-readable repository quirks hydrated into agent context |
| `.batuta/backlog.db` | SQLite (WAL) | Dual-track ticket queue, semantic embeddings, and preemption checkpoints |
| `.batuta/telemetry.db` | SQLite (WAL) | Per-span and per-ticket token, cost, debate, verification, and savings ledger |
| `.batuta/governance_audit.db` | SQLite (WAL) | Immutable human approval ledger with `attestation_sha256` digests |

---

## 8. Control Server HTTP, Webhook & MCP Endpoints

When running `batuta serve`:

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /`, `/manifest.webmanifest`, `/sw.js` | Public | Mobile-first PWA shell & service worker |
| `GET /healthz` | Public | Liveness probe (`{"status": "ok", "service": "batuta-control"}`) |
| `POST /webhooks/github` | `X-Hub-Signature-256` | Receives GitHub `issues` and merged `pull_request` webhooks |
| `POST /mcp` | `Bearer <token>` | JSON-RPC 2.0 MCP endpoint (resources, tools, prompts) |
| `GET /sse` | `Bearer <token>` | Server-Sent Events stream for MCP endpoint discovery & pending interrupts |
| `GET /api/v1/approvals` | `Bearer <token>` | List pending HITL approval interrupts |
| `GET /api/v1/interrupts/{thread_id}` | `Bearer <token>` | Modality-formatted (`mobile`) interrupt context |
| `POST /api/v1/approvals/{thread_id}/decide` | `Bearer <token>` | Submit `APPROVE`, `REVISE`, or `ABORT` decision |
| `POST /api/v1/features` | `Bearer <token>` | Inject a priority Track A feature request |
| `POST /api/v1/workers/preempt` | `Bearer <token>` | Request pause/preemption of active Track B worker |
| `GET /api/v1/backlog` | `Bearer <token>` | Inspect dual-track backlog queue |
| `GET /api/v1/knowledge/status` | `Bearer <token>` | Inspect living codebase memory health & suspect/quarantined entries |
| `POST /api/v1/knowledge/{entry_id}/review` | `Bearer <token>` | Approve/restore or reject/prune a knowledge entry |
| `GET /api/v1/telemetry/summary` | `Bearer <token>` | Aggregated telemetry, budget, and token-savings metrics |
